"""Anonymous QingTing PC music-gateway client.

The shipped QingMusicPC desktop application does not call the streaming
platforms directly for playback/download addresses. It asks its own gateway:

1. ``POST /gateway/ticket`` with a device identity, signed with the application
   HMAC key, returns a short-lived anonymous ticket.
2. ``POST /music/resolve-url`` with ``{source, rid, level}`` and that ticket
   returns a resolved public media address for the requested quality level.

This module reproduces that protocol with its own random device id and no
account, cookie or access token. It is an optional resolver: callers still
verify the returned bytes through the ordinary media transport, and a gateway
error must fall back to another resolver rather than fabricate a file.
"""
from __future__ import annotations

import atexit
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import hmac
import json
import math
from pathlib import PurePosixPath
import re
import secrets
import ssl
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (HTTPRedirectHandler, HTTPSHandler, ProxyHandler,
                            Request, build_opener)

import requests
from requests.adapters import HTTPAdapter

APP_ID = "qingmusic-desktop"
SIGN_SECRET = "qm-gw-7c1f4e9a2b8d5360e1a7c4f9b2d8036c"
APP_VERSION = "1.0.3"
BASES = ("https://qt.haitangw.net/v1", "https://musicserver.haitangw.cc/v1")
PRIMARY_BASE = BASES[0]
MAX_BODY = 64 * 1024
FAST_TIMEOUT_S = 1.8
DEFAULT_TIMEOUT = FAST_TIMEOUT_S
CIRCUIT_BREAKER_COOLDOWN_S = 60.0
SOFT_BREAKER_COOLDOWN_S = 45.0
EWMA_ALPHA = 0.3
DEFAULT_UNMEASURED_EWMA_MS = 180.0
PRIMARY_PREFERENCE_BONUS_MS = 40.0
GATEWAY_POOL_CONNECTIONS = 96
GATEWAY_POOL_MAXSIZE = 96
KUWO_SYCDN_SUFFIX = "sycdn.kuwo.cn"
# 直链缓存只保 60 秒：CDN 地址过期很快，播放失败重解析时还要能绕过它。
CACHE_TTL_S = 60
SOURCES = ("wy", "qq", "kw", "kg", "mg", "bili")
LEVELS = ("hires", "lossless", "exhigh", "standard")
MASTER_LEVELS = ("jymaster", "sky", "jyeffect", "hires", "lossless", "exhigh", "standard")
SUPPORTED_LEVELS = frozenset((
    *MASTER_LEVELS,
    "atmos",
    "atmos_plus",
    "clear",
    "sur",
    "master",
    "dolby",
    "vinyl",
))
_TRIP_TEXT_TOKENS = (
    "网关请求超时",
    "访问券已失效",
    "未发放访问券",
    "暂时不可用",
    "无法连接青听音乐网关",
    "返回的数据无法解析",
    "响应超过大小上限",
)
_TRIP_ASCII_TOKENS = ("timed out", "timeout")
_TRIP_STATUS_RE = re.compile(r"(?<!\d)(?:403|500|502|503|504)(?!\d)")
_SAN_MISMATCH_TOKENS = (
    "hostname",
    "doesn't match",
    "does not match",
    "not valid for",
    "ip address mismatch",
    "subjectaltname",
    "certificate_verify_failed",
    "certificate verify failed",
    "wrong_host",
    "san mismatch",
)
_SAN_MISMATCH_EXCLUDE_TOKENS = (
    "certificate has expired",
    "certificate revoked",
    "not yet valid",
    "self-signed certificate",
    "self signed certificate",
)
_OPENSSL_SAN_VERIFY_CODES = frozenset((62, 64))
_SIZE_TEXT_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(GB|MB|KB|B)\b", re.IGNORECASE)
_SR_VALUE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(khz|hz)?\s*$", re.IGNORECASE)
_SR_DESC_KHZ_RE = re.compile(r"\b(44\.1|48|88\.2|96|176\.4|192|352\.8|384)\s*khz\b", re.IGNORECASE)
_SR_DESC_HZ_RE = re.compile(r"\b(44100|48000|88200|96000|176400|192000|352800|384000)\s*hz\b", re.IGNORECASE)
_BIT_VALUE_RE = re.compile(r"^\s*([0-9]{1,2})\s*(?:-?\s*bits?)?\s*$", re.IGNORECASE)
_BIT_DESC_RE = re.compile(r"\b(16|24|32)\s*-?\s*bit\b", re.IGNORECASE)
_BR_VALUE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(kbps|kb/s|k|bps|b/s)?\s*$", re.IGNORECASE)
_MIME_TO_ENCODE = {
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/aac": "aac",
    "audio/aacp": "aac",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/ogg": "ogg",
    "audio/opus": "opus",
    "audio/alac": "alac",
    "audio/ape": "ape",
    "audio/x-ape": "ape",
}
_KNOWN_ENCODE_TYPES = frozenset((
    "flac", "mp3", "m4a", "aac", "wav", "ogg", "opus", "alac", "ape", "wv", "dsf", "dff", "eac3", "ac3",
))
_MAX_AUDIO_BYTES = 64 * 1024 ** 3
_MAX_SHARED_GATEWAYS = 8
_SHARED: OrderedDict[str, QingGateway] = OrderedDict()
_SHARED_LOCK = threading.Lock()
_GATEWAY_BREAKER_LOCK = threading.Lock()
_GATEWAY_BASE_COOLDOWN_UNTIL: dict[str, float] = {}
_GATEWAY_GLOBAL_COOLDOWN_UNTIL: float = 0.0


def _normalize_base_key(base: str | None) -> str:
    raw = str(base or "").strip().lower()
    if not raw:
        return ""
    if "://" in raw:
        raw = (urlsplit(raw).hostname or raw).lower()
    return raw.rstrip(".")


def is_kuwo_sycdn_host(host_or_url: str | None) -> bool:
    """Return True strictly for ``sycdn.kuwo.cn`` or multi-level ``*.sycdn.kuwo.cn`` hosts.

    Kuwo's wildcard TLS certificate covers single-label ``*.kuwo.cn`` only (RFC 6125),
    so multi-level ``*.sycdn.kuwo.cn`` hosts deterministically trigger TLS SAN mismatch.
    Single-label ``*.kuwo.cn`` (e.g. ``car-lv.kuwo.cn``) and lookalike domains return False.
    """
    raw = str(host_or_url or "").strip()
    if not raw:
        return False
    if "://" in raw:
        try:
            host = (urlsplit(raw).hostname or "").strip().lower().rstrip(".")
        except ValueError:
            return False
    else:
        head = raw.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        if "@" in head:
            head = head.rsplit("@", 1)[-1]
        if ":" in head and not head.startswith("["):
            head = head.split(":", 1)[0]
        host = head.strip().lower().rstrip(".")
    if not host:
        return False
    return host == KUWO_SYCDN_SUFFIX or host.endswith("." + KUWO_SYCDN_SUFFIX)


def is_tls_san_mismatch_error(exc: BaseException | str | None) -> bool:
    """Return True if *exc* (or its causal chain) indicates a TLS SAN / hostname mismatch."""
    if exc is None:
        return False
    if isinstance(exc, str):
        low = exc.lower()
        if any(ex in low for ex in _SAN_MISMATCH_EXCLUDE_TOKENS):
            return False
        return any(tok in low for tok in _SAN_MISMATCH_TOKENS)
    queue: list[BaseException] = [exc]
    seen: set[int] = set()
    while queue and len(seen) < 16:
        cur = queue.pop(0)
        if not isinstance(cur, BaseException) or id(cur) in seen:
            continue
        seen.add(id(cur))
        low = str(cur).lower()
        excluded = any(ex in low for ex in _SAN_MISMATCH_EXCLUDE_TOKENS)
        verify_code = getattr(cur, "verify_code", None)
        if verify_code in _OPENSSL_SAN_VERIFY_CODES:
            return True
        if isinstance(cur, ssl.CertificateError):
            if not excluded:
                return True
        elif isinstance(cur, ssl.SSLCertVerificationError):
            if not excluded and (verify_code is None or verify_code in (1, 62, 64) or any(tok in low for tok in _SAN_MISMATCH_TOKENS)):
                return True
        elif isinstance(cur, (ssl.SSLError, requests.exceptions.SSLError)):
            if not excluded and any(tok in low for tok in _SAN_MISMATCH_TOKENS):
                return True
        for nxt in (
            getattr(cur, "__cause__", None),
            getattr(cur, "__context__", None),
            getattr(cur, "reason", None),
        ):
            if isinstance(nxt, BaseException) and id(nxt) not in seen:
                queue.append(nxt)
        for arg in getattr(cur, "args", ()) or ():
            if isinstance(arg, BaseException) and id(arg) not in seen:
                queue.append(arg)
    return False


def is_kuwo_sycdn_san_error(url: str | None, exc: BaseException | str | None) -> bool:
    """Return True strictly when *url* targets ``*.sycdn.kuwo.cn`` and *exc* is a TLS SAN mismatch."""
    return is_kuwo_sycdn_host(url) and is_tls_san_mismatch_error(exc)


def kuwo_sycdn_http_fallback_url(url: str | None) -> str:
    """Return a safe plain-HTTP fallback URL strictly for ``https://*.sycdn.kuwo.cn`` default-port URLs.

    Returns ``""`` for all non-``*.sycdn.kuwo.cn`` hosts, non-HTTPS URLs, custom ports,
    or URLs carrying credentials — never downgrades verified TLS hosts.
    """
    raw = str(url or "").strip()
    if not raw or not raw.lower().startswith("https://"):
        return ""
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return ""
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return ""
    if parsed.username is not None or parsed.password is not None or port not in (None, 443):
        return ""
    if not is_kuwo_sycdn_host(parsed.hostname):
        return ""
    rest = raw[8:]
    if port == 443 and parsed.netloc.lower().endswith(":443"):
        rest = parsed.netloc[:-4] + raw[8 + len(parsed.netloc):]
    return "http://" + rest


def guard_kuwo_sycdn_url(url: str | None) -> tuple[str, bool]:
    """Return ``(safe_url, san_fallback_applied)`` guarding ``https://*.sycdn.kuwo.cn`` SAN mismatches."""
    raw = str(url or "").strip()
    fallback = kuwo_sycdn_http_fallback_url(raw)
    if fallback:
        return fallback, True
    return raw, False


def build_gateway_session(
    proxy: str | None = None,
    *,
    pool_connections: int = GATEWAY_POOL_CONNECTIONS,
    pool_maxsize: int = GATEWAY_POOL_MAXSIZE,
) -> requests.Session:
    """Build a TLS-verified ``requests.Session`` with a 96-slot ``HTTPAdapter`` pool."""
    sess = requests.Session()
    clean_proxy = str(proxy or "").strip() or None
    if clean_proxy:
        sess.trust_env = False
        sess.proxies = {"http": clean_proxy, "https": clean_proxy}
    else:
        sess.trust_env = True
    try:
        import certifi
        sess.verify = certifi.where()
    except Exception:
        sess.verify = True
    adapter = HTTPAdapter(
        pool_connections=max(1, int(pool_connections)),
        pool_maxsize=max(1, int(pool_maxsize)),
    )
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    return sess


def is_gateway_tripped(base: str | None = None) -> bool:
    """Return True if the shared Qing gateway (or specific *base*) is in 60s cooldown."""
    now = time.monotonic()
    with _GATEWAY_BREAKER_LOCK:
        global _GATEWAY_GLOBAL_COOLDOWN_UNTIL
        if _GATEWAY_GLOBAL_COOLDOWN_UNTIL > 0.0:
            if now < _GATEWAY_GLOBAL_COOLDOWN_UNTIL:
                return True
            _GATEWAY_GLOBAL_COOLDOWN_UNTIL = 0.0
        key = _normalize_base_key(base)
        if not key:
            return False
        until = _GATEWAY_BASE_COOLDOWN_UNTIL.get(key)
        if until is None:
            return False
        if now >= until:
            _GATEWAY_BASE_COOLDOWN_UNTIL.pop(key, None)
            return False
        return True


def trip_gateway(base: str | None = None, *, cooldown_s: float = CIRCUIT_BREAKER_COOLDOWN_S) -> None:
    """Place the shared Qing gateway (or specific *base*) into cooldown (default 60s)."""
    dur = max(0.0, float(cooldown_s))
    now = time.monotonic()
    with _GATEWAY_BREAKER_LOCK:
        global _GATEWAY_GLOBAL_COOLDOWN_UNTIL
        key = _normalize_base_key(base)
        if not key:
            _GATEWAY_GLOBAL_COOLDOWN_UNTIL = (now + dur) if dur > 0.0 else 0.0
        elif dur <= 0.0:
            _GATEWAY_BASE_COOLDOWN_UNTIL.pop(key, None)
        else:
            _GATEWAY_BASE_COOLDOWN_UNTIL[key] = now + dur


def reset_gateway_circuit_breaker() -> None:
    """Clear shared and cached-singleton QingGateway circuit-breaker cooldowns."""
    with _GATEWAY_BREAKER_LOCK:
        global _GATEWAY_GLOBAL_COOLDOWN_UNTIL
        _GATEWAY_GLOBAL_COOLDOWN_UNTIL = 0.0
        _GATEWAY_BASE_COOLDOWN_UNTIL.clear()
    with _SHARED_LOCK:
        shared_clients = list(_SHARED.values())
    for client in shared_clients:
        client.reset_circuit(clear_stats=True)


def should_trip_gateway_error(error_msg: str | BaseException | None) -> bool:
    """Return True when a gateway error indicates outage, auth block, or timeout.

    Used by fast circuit-breakers so unreachable ``HAITANGW_HOST`` nodes trip
    immediately (<= 2.0s) instead of stalling across quality-ladder retries.
    """
    if error_msg is None:
        return False
    text = str(error_msg).strip()
    if not text:
        return False
    if any(token in text for token in _TRIP_TEXT_TOKENS):
        return True
    lower = text.lower()
    if any(token in lower for token in _TRIP_ASCII_TOKENS):
        return True
    return _TRIP_STATUS_RE.search(text) is not None


def _parse_sample_rate(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value <= 0:
            return None
        hz = int(round(value * 1000.0)) if value <= 1000 else int(round(value))
        return hz if 8000 <= hz <= 1_048_575 else None
    if isinstance(value, str):
        match = _SR_VALUE_RE.match(value)
        if match:
            amount = float(match.group(1))
            unit = (match.group(2) or "").lower()
            if not math.isfinite(amount) or amount <= 0:
                return None
            if unit == "khz":
                hz = int(round(amount * 1000.0))
            elif unit == "hz":
                hz = int(round(amount))
            else:
                hz = int(round(amount * 1000.0)) if amount <= 1000 else int(round(amount))
            return hz if 8000 <= hz <= 1_048_575 else None
        khz_match = _SR_DESC_KHZ_RE.search(value)
        if khz_match:
            hz = int(round(float(khz_match.group(1)) * 1000.0))
            return hz if 8000 <= hz <= 1_048_575 else None
        hz_match = _SR_DESC_HZ_RE.search(value)
        if hz_match:
            hz = int(hz_match.group(1))
            return hz if 8000 <= hz <= 1_048_575 else None
    return None


def _parse_bit_depth(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if 1 <= value <= 64 else None
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            depth = int(value)
            return depth if 1 <= depth <= 64 else None
        return None
    if isinstance(value, str):
        match = _BIT_VALUE_RE.match(value)
        if match:
            depth = int(match.group(1))
            return depth if 1 <= depth <= 64 else None
        desc_match = _BIT_DESC_RE.search(value)
        if desc_match:
            depth = int(desc_match.group(1))
            return depth if 1 <= depth <= 64 else None
    return None


def _parse_bitrate_kbps(value, *, force_kbps: bool = False) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value <= 0:
            return None
        kbps = int(round(value)) if (force_kbps or value < 16000) else max(1, int(round(value / 1000.0)))
        return kbps if 1 <= kbps <= 100_000 else None
    if isinstance(value, str):
        match = _BR_VALUE_RE.match(value)
        if not match:
            return None
        amount = float(match.group(1))
        unit = (match.group(2) or "").lower()
        if not math.isfinite(amount) or amount <= 0:
            return None
        if unit in ("bps", "b/s"):
            kbps = max(1, int(round(amount / 1000.0)))
        elif unit in ("kbps", "kb/s", "k") or force_kbps:
            kbps = int(round(amount))
        else:
            kbps = int(round(amount)) if amount < 16000 else max(1, int(round(amount / 1000.0)))
        return kbps if 1 <= kbps <= 100_000 else None
    return None


def _parse_size_bytes(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if 1 <= value <= _MAX_AUDIO_BYTES else None
    if isinstance(value, float):
        if math.isfinite(value) and 1 <= value <= _MAX_AUDIO_BYTES:
            return int(round(value))
        return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.isascii() and raw.isdecimal() and len(raw) <= 18:
            parsed = int(raw)
            return parsed if 1 <= parsed <= _MAX_AUDIO_BYTES else None
        match = _SIZE_TEXT_RE.search(raw)
        if match:
            amount = float(match.group(1))
            unit = match.group(2).upper()
            factor = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3}[unit]
            parsed = int(round(amount * factor))
            return parsed if 1 <= parsed <= _MAX_AUDIO_BYTES else None
    return None


def _parse_encode_type(data: dict) -> str:
    for key in ("encode_type", "encodeType", "type", "format", "ext", "codec"):
        raw = data.get(key)
        if not isinstance(raw, str):
            continue
        cleaned = raw.partition(";")[0].strip().lower().lstrip(".")
        if not cleaned:
            continue
        if cleaned in _MIME_TO_ENCODE:
            return _MIME_TO_ENCODE[cleaned]
        if cleaned in _KNOWN_ENCODE_TYPES:
            return cleaned
        if len(cleaned) <= 16 and re.fullmatch(r"[a-z0-9_+.-]+", cleaned):
            return cleaned
    url = data.get("url")
    if isinstance(url, str) and url:
        try:
            suffix = PurePosixPath(urlsplit(url).path).suffix.lower().lstrip(".")
        except ValueError:
            suffix = ""
        if suffix in _KNOWN_ENCODE_TYPES:
            return suffix
    return ""


def normalize_gateway_metadata(data: dict, requested_level: str) -> dict:
    """Return a copy of gateway ``data`` preserving legacy keys and adding normalized quality metadata."""
    normalized = dict(data)

    sample_rate = None
    for key in ("sample_rate", "sampleRate", "samplerate", "sr", "hz"):
        sample_rate = _parse_sample_rate(data.get(key))
        if sample_rate is not None:
            break
    if sample_rate is None:
        for key in ("quality", "spec", "desc", "level_desc"):
            sample_rate = _parse_sample_rate(data.get(key))
            if sample_rate is not None:
                break

    bit_depth = None
    for key in ("bit_depth", "bitDepth", "bits_per_sample", "bitsPerSample", "bit", "bits", "depth"):
        bit_depth = _parse_bit_depth(data.get(key))
        if bit_depth is not None:
            break
    if bit_depth is None:
        for key in ("quality", "spec", "desc", "level_desc"):
            bit_depth = _parse_bit_depth(data.get(key))
            if bit_depth is not None:
                break

    bitrate_kbps = None
    for key, force_kbps in (
        ("bitrate_kbps", True),
        ("bitrateKbps", True),
        ("kbps", True),
        ("br", False),
        ("bitrate", False),
        ("bitRate", False),
    ):
        bitrate_kbps = _parse_bitrate_kbps(data.get(key), force_kbps=force_kbps)
        if bitrate_kbps is not None:
            break

    size_bytes = None
    for key in ("size_bytes", "sizeBytes", "size", "fileSize", "file_size", "filesize"):
        size_bytes = _parse_size_bytes(data.get(key))
        if size_bytes is not None:
            break

    encode_type = _parse_encode_type(data)

    resolved_level = ""
    for key in ("resolved_level", "resolvedLevel", "actual_level", "actualLevel", "level"):
        raw = data.get(key)
        if isinstance(raw, str) and raw.strip():
            resolved_level = raw.strip().lower()
            break
    if not resolved_level:
        resolved_level = str(requested_level or "").strip().lower()

    normalized["sample_rate"] = sample_rate
    normalized["bit_depth"] = bit_depth
    normalized["bitrate_kbps"] = bitrate_kbps
    normalized["encode_type"] = encode_type
    normalized["size_bytes"] = size_bytes
    normalized["resolved_level"] = resolved_level
    raw_url = normalized.get("url")
    if isinstance(raw_url, str) and raw_url.strip():
        is_sycdn = is_kuwo_sycdn_host(raw_url)
        normalized["tls_san_mismatch_host"] = is_sycdn
        if is_sycdn:
            safe_url, downgraded = guard_kuwo_sycdn_url(raw_url)
            normalized["san_fallback_applied"] = downgraded
            normalized["san_fallback_url"] = safe_url
            if downgraded:
                normalized["original_https_url"] = raw_url
                normalized["url"] = safe_url
    else:
        normalized["tls_san_mismatch_host"] = False
    return normalized


def shared_gateway(proxy=None):
    """One anonymous ticket/session for all music providers in this process."""
    if proxy is not None and not isinstance(proxy, str):
        return QingGateway(proxy=proxy)
    key = (proxy or "").strip()
    evicted: list[QingGateway] = []
    with _SHARED_LOCK:
        client = _SHARED.get(key)
        if client is not None:
            _SHARED.move_to_end(key)
            return client
        client = QingGateway(proxy=proxy)
        _SHARED[key] = client
        _SHARED.move_to_end(key)
        while len(_SHARED) > _MAX_SHARED_GATEWAYS:
            _old_key, old_client = _SHARED.popitem(last=False)
            evicted.append(old_client)
    for old_client in evicted:
        try:
            old_client.close()
        except Exception:
            pass
    return client


def close_shared_gateways() -> int:
    """Close and drain all cached process-local QingGateway instances."""
    with _SHARED_LOCK:
        clients = list(_SHARED.values())
        _SHARED.clear()
    for client in clients:
        try:
            client.close()
        except Exception:
            pass
    return len(clients)


atexit.register(close_shared_gateways)


class QingGatewayError(ValueError):
    """A bounded gateway failure with a user-readable reason."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def signed_headers(method, path, body, ticket="", *, timestamp=None, nonce=None):
    """Deterministic HMAC headers; exposed for a local signature contract test."""
    timestamp = str(int(time.time() * 1000) if timestamp is None else timestamp)
    nonce = secrets.token_hex(16) if nonce is None else nonce
    body_hash = hashlib.sha256(body).hexdigest()
    message = "\n".join((APP_ID, timestamp, nonce, str(method).upper(), path or "/", body_hash))
    signature = hmac.new(SIGN_SECRET.encode("ascii"), message.encode("utf-8"),
                         hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "QingMusicPC/" + APP_VERSION,
        "X-Qing-App-Id": APP_ID,
        "X-Qing-App-Version": APP_VERSION,
        "X-Qing-Device-Id": "",
        "X-Qing-Ts": timestamp,
        "X-Qing-Nonce": nonce,
        "X-Qing-Sign": signature,
    }
    if ticket:
        headers["Authorization"] = "Bearer " + ticket
    return headers


def _json(raw):
    try:
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        return None
    return value if isinstance(value, dict) else None


@dataclass(frozen=True)
class GatewayNodeHealth:
    """Immutable snapshot of one QingMusic gateway node's EWMA & soft-breaker state."""

    base: str
    state: str
    ewma_ms: float | None
    samples: int
    failures: int
    consecutive_failures: int
    open_until: float
    remaining_cooldown_s: float
    last_error: str
    is_primary: bool


class _GatewayNodeState:
    __slots__ = (
        "base",
        "key",
        "ewma_ms",
        "samples",
        "failures",
        "consecutive_failures",
        "open_until",
        "last_error",
        "probe_in_flight",
    )

    def __init__(self, base: str):
        self.base = base
        self.key = _normalize_base_key(base)
        self.ewma_ms: float | None = None
        self.samples: int = 0
        self.failures: int = 0
        self.consecutive_failures: int = 0
        self.open_until: float = 0.0
        self.last_error: str = ""
        self.probe_in_flight: bool = False

    def state_at(self, now: float) -> str:
        if self.open_until > 0.0:
            if now < self.open_until:
                return "open"
            return "half_open"
        return "closed"


def _clear_shared_base_cooldown(base: str) -> None:
    key = _normalize_base_key(base)
    if not key:
        return
    with _GATEWAY_BREAKER_LOCK:
        global _GATEWAY_GLOBAL_COOLDOWN_UNTIL
        _GATEWAY_BASE_COOLDOWN_UNTIL.pop(key, None)
        _GATEWAY_GLOBAL_COOLDOWN_UNTIL = 0.0


class QingGateway:
    """One process-local anonymous gateway session; construction never fetches."""

    def __init__(
        self,
        *,
        proxy=None,
        opener=None,
        cooldown_s=CIRCUIT_BREAKER_COOLDOWN_S,
        soft_cooldown_s=SOFT_BREAKER_COOLDOWN_S,
        bases=None,
        ewma_alpha=EWMA_ALPHA,
    ):
        if proxy is not None and (not isinstance(proxy, str) or len(proxy) > 2048):
            raise QingGatewayError("网关代理设置无效")
        self.proxy = (proxy or "").strip() or None
        if self.proxy and not self.proxy.lower().startswith(("http://", "https://")):
            # urllib cannot carry SOCKS here; the gateway then uses its direct
            # HTTPS connection rather than a silently broken proxy route.
            self.proxy = None
        self.device_id = secrets.token_hex(16)
        self._ticket = ""
        self._ticket_expiry = 0.0
        self._lock = threading.RLock()
        self._cache = {}
        self._custom_opener = opener is not None
        self._cooldown_s = max(0.0, float(cooldown_s))
        self._soft_cooldown_s = max(0.0, float(soft_cooldown_s))
        alpha = float(ewma_alpha)
        if not math.isfinite(alpha) or not 0.0 < alpha <= 1.0:
            alpha = EWMA_ALPHA
        self._ewma_alpha = alpha
        raw_bases = BASES if bases is None else tuple(str(b).strip().rstrip("/") for b in bases if str(b).strip())
        if not raw_bases:
            raw_bases = BASES
        self._bases: tuple[str, ...] = tuple(dict.fromkeys(raw_bases))
        primary_key = _normalize_base_key(PRIMARY_BASE)
        has_qt = any(_normalize_base_key(b) == primary_key for b in self._bases)
        self._primary_key = primary_key if has_qt else _normalize_base_key(self._bases[0])
        self._nodes: dict[str, _GatewayNodeState] = {
            _normalize_base_key(base): _GatewayNodeState(base) for base in self._bases
        }
        self._base_cooldown_until: dict[str, float] = {}
        self._all_bases_cooldown_until: float = 0.0
        self._session = self._build_session(self.proxy)
        self._opener = opener or self._build_opener(self.proxy)

    def close(self) -> None:
        """Close the pooled HTTP session cleanly."""
        sess = getattr(self, "_session", None)
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass

    def _node_for(self, base: str) -> _GatewayNodeState | None:
        key = _normalize_base_key(base)
        if not key:
            return None
        node = self._nodes.get(key)
        if node is None:
            node = _GatewayNodeState(base)
            self._nodes[key] = node
        return node

    def _is_primary_key(self, key: str) -> bool:
        return bool(key) and key == self._primary_key

    def node_state(self, base: str, *, now: float | None = None) -> str:
        """Return soft circuit-breaker state (``closed``, ``open``, or ``half_open``) for *base*."""
        ts = time.monotonic() if now is None else float(now)
        key = _normalize_base_key(base)
        if not key:
            return "closed"
        with self._lock:
            node = self._nodes.get(key)
            if node is not None:
                state = node.state_at(ts)
                if state == "open":
                    return "open"
                if state == "half_open":
                    return "half_open"
            until = self._base_cooldown_until.get(key)
            if until is not None and ts < until:
                return "open"
        if not self._custom_opener and is_gateway_tripped(base):
            return "open"
        return "closed"

    def ewma_latency_ms(self, base: str) -> float | None:
        """Return the EWMA response latency in milliseconds for *base*, or ``None`` if unmeasured."""
        key = _normalize_base_key(base)
        if not key:
            return None
        with self._lock:
            node = self._nodes.get(key)
            return None if node is None else node.ewma_ms

    def node_health(
        self,
        base: str | None = None,
        *,
        now: float | None = None,
    ) -> GatewayNodeHealth | dict[str, GatewayNodeHealth]:
        """Return an immutable health/EWMA snapshot for one node or all configured nodes."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            def _snapshot(node: _GatewayNodeState) -> GatewayNodeHealth:
                state = node.state_at(ts)
                rem = max(0.0, node.open_until - ts) if state == "open" else 0.0
                return GatewayNodeHealth(
                    base=node.base,
                    state=state,
                    ewma_ms=node.ewma_ms,
                    samples=node.samples,
                    failures=node.failures,
                    consecutive_failures=node.consecutive_failures,
                    open_until=node.open_until if state == "open" else 0.0,
                    remaining_cooldown_s=rem,
                    last_error=node.last_error,
                    is_primary=self._is_primary_key(node.key),
                )

            if base is not None:
                node = self._node_for(base)
                if node is None:
                    raise QingGatewayError("无效的网关节点地址")
                return _snapshot(node)
            return {b: _snapshot(self._nodes[_normalize_base_key(b)]) for b in self._bases}

    def record_node_latency(self, base: str, latency_ms: float) -> float:
        """Record a healthy response latency sample for *base*, closing any half-open/open breaker."""
        sample = max(0.0, float(latency_ms))
        if not math.isfinite(sample):
            sample = DEFAULT_UNMEASURED_EWMA_MS
        with self._lock:
            node = self._node_for(base)
            if node is None:
                return sample
            if node.ewma_ms is None:
                node.ewma_ms = sample
            else:
                node.ewma_ms = (self._ewma_alpha * sample) + ((1.0 - self._ewma_alpha) * node.ewma_ms)
            node.samples += 1
            node.consecutive_failures = 0
            node.open_until = 0.0
            node.probe_in_flight = False
            self._base_cooldown_until.pop(node.key, None)
            self._all_bases_cooldown_until = 0.0
            ewma = node.ewma_ms
        if not self._custom_opener:
            _clear_shared_base_cooldown(base)
        return ewma

    def record_node_failure(
        self,
        base: str,
        reason: str = "",
        *,
        cooldown_s: float | None = None,
    ) -> None:
        """Record a timeout/HTTP/JSON failure on *base* and open its 45s soft circuit breaker."""
        dur = self._soft_cooldown_s if cooldown_s is None else max(0.0, float(cooldown_s))
        now = time.monotonic()
        with self._lock:
            node = self._node_for(base)
            if node is not None:
                node.failures += 1
                node.consecutive_failures += 1
                node.last_error = str(reason or "")[:160]
                node.probe_in_flight = False
                if dur > 0.0:
                    node.open_until = now + dur
                    self._base_cooldown_until[node.key] = node.open_until
                else:
                    node.open_until = 0.0
                    self._base_cooldown_until.pop(node.key, None)
        if not self._custom_opener:
            trip_gateway(base, cooldown_s=dur)

    def _effective_ewma_score(self, node: _GatewayNodeState) -> float:
        base_score = DEFAULT_UNMEASURED_EWMA_MS if node.ewma_ms is None else node.ewma_ms
        if self._is_primary_key(node.key):
            return max(0.0, base_score - PRIMARY_PREFERENCE_BONUS_MS)
        return base_score

    def ranked_bases(self, *, now: float | None = None) -> tuple[str, ...]:
        """Return eligible gateway bases ordered by primary preference, EWMA latency, and breaker state.

        - Nodes whose 45s soft breaker is ``open`` are excluded immediately (zero stall).
        - When ``qt.haitangw.net`` (primary) enters ``half_open`` after 45s, it is placed first
          for a single recovery probe so it can seamlessly reclaim priority once healthy.
        - Among healthy (``closed``) nodes, ``qt.haitangw.net`` is prioritized when healthy and
          within ``PRIMARY_PREFERENCE_BONUS_MS``; substantially faster nodes win via EWMA ranking.
        """
        ts = time.monotonic() if now is None else float(now)
        eligible: list[tuple[tuple[int, float, int], str]] = []
        with self._lock:
            for idx, base in enumerate(self._bases):
                node = self._nodes[_normalize_base_key(base)]
                state = node.state_at(ts)
                if state == "open":
                    continue
                if not self._custom_opener and state == "closed" and is_gateway_tripped(base):
                    continue
                if state == "half_open" and node.probe_in_flight:
                    continue
                is_primary = self._is_primary_key(node.key)
                if state == "half_open":
                    # Give primary half-open nodes first recovery probe; keep secondary half-open
                    # nodes behind healthy closed nodes unless they are the only option.
                    tier = 0 if is_primary else 2
                else:
                    tier = 1
                score = self._effective_ewma_score(node)
                eligible.append(((tier, score, idx), base))
        eligible.sort(key=lambda item: item[0])
        return tuple(base for _, base in eligible)

    def _acquire_candidate_bases(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return ``(candidates, half_open_probed)`` while marking any half-open probes in flight."""
        ts = time.monotonic()
        with self._lock:
            candidates = self.ranked_bases(now=ts)
            probed: list[str] = []
            for base in candidates:
                node = self._nodes[_normalize_base_key(base)]
                if node.state_at(ts) == "half_open" and not node.probe_in_flight:
                    node.probe_in_flight = True
                    probed.append(base)
            return candidates, tuple(probed)

    def _release_probes(self, probed: tuple[str, ...]) -> None:
        if not probed:
            return
        with self._lock:
            for base in probed:
                node = self._nodes.get(_normalize_base_key(base))
                if node is not None:
                    node.probe_in_flight = False

    def _all_nodes_open(self, *, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            return bool(self._nodes) and all(node.state_at(ts) == "open" for node in self._nodes.values())

    def is_circuit_open(self, base: str | None = None) -> bool:
        """Return True when this gateway (global 60s) or *base* (per-node 45s soft) is open."""
        now = time.monotonic()
        with self._lock:
            if self._all_bases_cooldown_until > 0.0:
                if now < self._all_bases_cooldown_until:
                    return True
                self._all_bases_cooldown_until = 0.0
            key = _normalize_base_key(base)
            if key:
                node = self._nodes.get(key)
                if node is not None and node.open_until > 0.0:
                    if now < node.open_until:
                        return True
                    self._base_cooldown_until.pop(key, None)
                    return False
                until = self._base_cooldown_until.get(key)
                if until is not None:
                    if now < until:
                        return True
                    self._base_cooldown_until.pop(key, None)
        if not self._custom_opener:
            return is_gateway_tripped(base)
        return False

    def trip_circuit(self, base: str | None = None, *, cooldown_s: float | None = None) -> None:
        """Open the circuit breaker for *base* (default 45s soft) or all bases when None (default 60s)."""
        key = _normalize_base_key(base)
        if key:
            self.record_node_failure(base, cooldown_s=cooldown_s)
            return
        dur = self._cooldown_s if cooldown_s is None else max(0.0, float(cooldown_s))
        now = time.monotonic()
        with self._lock:
            self._all_bases_cooldown_until = (now + dur) if dur > 0.0 else 0.0
        if not self._custom_opener:
            trip_gateway(None, cooldown_s=dur)

    def _clear_base_cooldown(self, base: str) -> None:
        key = _normalize_base_key(base)
        if not key:
            return
        with self._lock:
            node = self._nodes.get(key)
            if node is not None:
                node.open_until = 0.0
                node.consecutive_failures = 0
                node.probe_in_flight = False
            self._base_cooldown_until.pop(key, None)
            self._all_bases_cooldown_until = 0.0
        if not self._custom_opener:
            _clear_shared_base_cooldown(base)

    def reset_circuit(self, *, clear_stats: bool = False) -> None:
        """Reset all per-base and global cooldown timers (and optionally EWMA stats)."""
        with self._lock:
            self._base_cooldown_until.clear()
            self._all_bases_cooldown_until = 0.0
            for node in self._nodes.values():
                node.open_until = 0.0
                node.consecutive_failures = 0
                node.probe_in_flight = False
                if clear_stats:
                    node.ewma_ms = None
                    node.samples = 0
                    node.failures = 0
                    node.last_error = ""

    @staticmethod
    def _build_session(proxy):
        return build_gateway_session(
            proxy,
            pool_connections=GATEWAY_POOL_CONNECTIONS,
            pool_maxsize=GATEWAY_POOL_MAXSIZE,
        )

    @staticmethod
    def _build_opener(proxy):
        handlers = [HTTPSHandler(context=QingGateway._ssl_context()), _NoRedirect()]
        if proxy:
            handlers.append(ProxyHandler({"http": proxy, "https": proxy}))
        # An explicit empty ProxyHandler would disable environment proxies; only
        # add one for a caller-provided proxy.
        return build_opener(*handlers)

    @staticmethod
    def _ssl_context():
        # The frozen build must not depend on OpenSSL's default CA path. certifi
        # is already bundled for the application's other HTTPS clients.
        try:
            import certifi
            return ssl.create_default_context(cafile=certifi.where())
        except Exception:
            return ssl.create_default_context()

    def _deadline(self, timeout):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 60:
            raise QingGatewayError("网关请求时间范围无效")
        return time.monotonic() + float(timeout)

    @staticmethod
    def _remaining(deadline, cancel):
        if cancel is not None and callable(cancel) and cancel():
            raise QingGatewayError("网关请求已取消")
        left = deadline - time.monotonic()
        if left <= 0:
            raise QingGatewayError("网关请求超时")
        return left

    @staticmethod
    def _node_timeout_slice(remaining: float, remaining_nodes: int) -> float:
        if remaining_nodes <= 1:
            return remaining
        return min(remaining, max(0.15, remaining / float(remaining_nodes)))

    def _post(self, base, path, payload, *, ticket, cancel, deadline, attempt_timeout=None):
        url = base + path
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        remaining = self._remaining(deadline, cancel)
        req_timeout = remaining if attempt_timeout is None else min(remaining, max(0.05, float(attempt_timeout)))
        # The signature covers the full request path, including the /v1 prefix;
        # it is not the gateway-relative "/gateway/ticket" segment.
        signed_path = urlsplit(url).path or "/"
        headers = signed_headers("POST", signed_path, body, ticket)
        headers["X-Qing-Device-Id"] = self.device_id
        if not self._custom_opener:
            return self._post_via_session(url, body, headers, req_timeout, cancel=cancel, deadline=deadline)
        request = Request(url, data=body, headers=headers, method="POST")
        try:
            response = self._opener.open(request, timeout=req_timeout)
        except HTTPError as error:
            raw = b""
            try:
                raw = error.read(MAX_BODY)
            except OSError:
                pass
            value = _json(raw)
            if isinstance(value, dict):
                return error.code, value
            return error.code, {}
        except TimeoutError:
            raise QingGatewayError("网关请求超时") from None
        except (URLError, OSError, ssl.SSLError) as error:
            reason = getattr(error, "reason", None)
            err_lower = str(error).lower()
            if isinstance(reason, TimeoutError) or "timed out" in err_lower or "timeout" in err_lower:
                raise QingGatewayError("网关请求超时") from None
            raise QingGatewayError("无法连接青听音乐网关（%s）" % type(error).__name__) from None
        try:
            raw = response.read(MAX_BODY + 1)
        finally:
            response.close()
        if len(raw) > MAX_BODY:
            raise QingGatewayError("青听音乐网关响应超过大小上限")
        self._remaining(deadline, cancel)
        value = _json(raw)
        if value is None:
            raise QingGatewayError("青听音乐网关返回的数据无法解析")
        return getattr(response, "status", 200), value

    def _post_via_session(self, url, body, headers, req_timeout, *, cancel, deadline):
        """Execute POST over the pooled 96-slot TLS-verified requests.Session."""
        resp = None
        try:
            resp = self._session.post(
                url,
                data=body,
                headers=headers,
                timeout=(min(req_timeout, FAST_TIMEOUT_S), req_timeout),
                allow_redirects=False,
                stream=True,
            )
            status = int(getattr(resp, "status_code", 200))
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=16 * 1024):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > MAX_BODY:
                    if status >= 400 or 300 <= status < 400:
                        del buf[MAX_BODY:]
                        break
                    raise QingGatewayError("青听音乐网关响应超过大小上限")
            raw = bytes(buf)
        except QingGatewayError:
            raise
        except (TimeoutError, requests.exceptions.Timeout):
            raise QingGatewayError("网关请求超时") from None
        except (requests.exceptions.SSLError, ssl.SSLError) as error:
            raise QingGatewayError("无法连接青听音乐网关（%s）" % type(error).__name__) from None
        except (requests.exceptions.RequestException, OSError) as error:
            err_lower = str(error).lower()
            if "timed out" in err_lower or "timeout" in err_lower:
                raise QingGatewayError("网关请求超时") from None
            raise QingGatewayError("无法连接青听音乐网关（%s）" % type(error).__name__) from None
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
        if status >= 300:
            value = _json(raw)
            return status, (value if isinstance(value, dict) else {})
        self._remaining(deadline, cancel)
        value = _json(raw)
        if value is None:
            raise QingGatewayError("青听音乐网关返回的数据无法解析")
        return status, value

    def _refresh_ticket(self, *, cancel, deadline):
        if self.is_circuit_open():
            raise QingGatewayError("青听音乐网关暂时不可用（熔断冷却中）")
        payload = {"deviceId": self.device_id, "appVersion": APP_VERSION, "platform": "win32"}
        eligible_bases, probed = self._acquire_candidate_bases()
        if not eligible_bases:
            self.trip_circuit()
            raise QingGatewayError("青听音乐网关暂时不可用（熔断冷却中）")
        last = None
        outage_bases = 0
        try:
            for idx, base in enumerate(eligible_bases):
                remaining = self._remaining(deadline, cancel)
                node_timeout = self._node_timeout_slice(remaining, len(eligible_bases) - idx)
                t0 = time.monotonic()
                try:
                    status, value = self._post(
                        base,
                        "/gateway/ticket",
                        payload,
                        ticket="",
                        cancel=cancel,
                        deadline=deadline,
                        attempt_timeout=node_timeout,
                    )
                except QingGatewayError as error:
                    if "已取消" in str(error):
                        raise
                    last = error
                    self.record_node_failure(base, str(error))
                    outage_bases += 1
                    if time.monotonic() >= deadline:
                        if self._all_nodes_open():
                            self.trip_circuit()
                        raise
                    continue
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                ticket = value.get("ticket") if isinstance(value, dict) else None
                expires = value.get("expiresAt") if isinstance(value, dict) else None
                if status in (200, 201) and isinstance(ticket, str) and ticket:
                    self.record_node_latency(base, elapsed_ms)
                    with self._lock:
                        self._ticket = ticket
                        self._ticket_expiry = (
                            expires / 1000
                            if isinstance(expires, (int, float)) and expires > 0
                            else time.time() + 3600
                        )
                    return ticket
                if status == 403 or status >= 500:
                    err_msg = "青听音乐网关未发放访问券（HTTP %d）" % status
                else:
                    err_msg = "青听音乐网关未发放访问券"
                self.record_node_failure(base, err_msg)
                outage_bases += 1
                last = QingGatewayError(err_msg)
        finally:
            self._release_probes(probed)
        if outage_bases >= len(eligible_bases) and self._all_nodes_open():
            self.trip_circuit()
        raise last or QingGatewayError("青听音乐网关未发放访问券")

    def ticket(self, *, cancel=None, deadline):
        with self._lock:
            if self._ticket and time.time() < self._ticket_expiry - 60:
                return self._ticket
            return self._refresh_ticket(cancel=cancel, deadline=deadline)

    def invalidate(self, source, rid, level=None):
        """丢弃缓存的解析结果；``level`` 为 None 时清掉该曲目全部档位。"""
        with self._lock:
            if level is None:
                for key in [key for key in self._cache if key[0] == source and key[1] == rid]:
                    self._cache.pop(key, None)
            else:
                self._cache.pop((source, rid, level), None)

    def resolve(self, source, rid, level, *, cancel=None, timeout=DEFAULT_TIMEOUT, fresh=False):
        """Return the gateway's ``data`` object for one quality level.

        ``fresh=True`` 绕过（并清掉）缓存，强制向网关重新解析；播放地址失效
        后的重解析用它，避免把同一个过期直链再交给播放器。
        """
        if source not in SOURCES:
            raise QingGatewayError("该来源没有音乐网关线路")
        if not isinstance(rid, str) or not rid or len(rid) > 256 or not rid.isascii():
            raise QingGatewayError("歌曲标识无效")
        if not isinstance(level, str) or level not in SUPPORTED_LEVELS:
            raise QingGatewayError("音质档位无效")
        deadline = self._deadline(timeout)
        cache_key = (source, rid, level)
        if fresh:
            self.invalidate(source, rid, level)
        else:
            with self._lock:
                cached = self._cache.get(cache_key)
            if cached is not None and cached[0] > time.time():
                return dict(cached[1])
        if self.is_circuit_open():
            raise QingGatewayError("青听音乐网关暂时不可用（熔断冷却中）")
        payload = {"source": source, "rid": rid, "level": level}
        last = None
        for attempt in range(2):
            ticket = self.ticket(cancel=cancel, deadline=deadline)
            eligible_bases, probed = self._acquire_candidate_bases()
            if not eligible_bases:
                self.trip_circuit()
                raise QingGatewayError("青听音乐网关暂时不可用（熔断冷却中）")
            outage_bases = 0
            retry_ticket = False
            try:
                for idx, base in enumerate(eligible_bases):
                    remaining = self._remaining(deadline, cancel)
                    node_timeout = self._node_timeout_slice(remaining, len(eligible_bases) - idx)
                    t0 = time.monotonic()
                    try:
                        status, value = self._post(
                            base,
                            "/music/resolve-url",
                            payload,
                            ticket=ticket,
                            cancel=cancel,
                            deadline=deadline,
                            attempt_timeout=node_timeout,
                        )
                    except QingGatewayError as error:
                        if "已取消" in str(error):
                            raise
                        last = error
                        self.record_node_failure(base, str(error))
                        outage_bases += 1
                        if time.monotonic() >= deadline:
                            if self._all_nodes_open():
                                self.trip_circuit()
                            raise
                        continue
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    code = value.get("code")
                    if status in (200, 201) and code in (0, "0"):
                        data = value.get("data")
                        if not isinstance(data, dict) or not isinstance(data.get("url"), str) or not data.get("url").strip():
                            err_msg = "青听音乐网关没有返回播放地址"
                            self.record_node_failure(base, err_msg)
                            outage_bases += 1
                            last = QingGatewayError(err_msg)
                            continue
                        self.record_node_latency(base, elapsed_ms)
                        normalized = normalize_gateway_metadata(data, level)
                        with self._lock:
                            if len(self._cache) > 512:
                                self._cache.clear()
                            self._cache[cache_key] = (time.time() + CACHE_TTL_S, normalized)
                        return dict(normalized)
                    if status in (401, 403) or code in ("APP_UPGRADE_REQUIRED", "TICKET_EXPIRED"):
                        last = QingGatewayError("青听音乐网关访问券已失效")
                        if attempt == 0:
                            with self._lock:
                                self._ticket = ""
                            retry_ticket = True
                            break
                        self.record_node_failure(base, str(last))
                        outage_bases += 1
                        continue
                    if code == "UPSTREAM_NO_RESOURCE":
                        self.record_node_latency(base, elapsed_ms)
                        raise QingGatewayError("该曲目在青听音乐网关没有可用完整文件")
                    if (
                        status >= 500
                        or code in ("NETWORK_UNREACHABLE", "UPSTREAM_TIMEOUT",
                                    "UPSTREAM_NETWORK_ERROR", "UPSTREAM_UNAVAILABLE")
                        or code is None
                    ):
                        if status >= 500:
                            err_msg = "青听音乐网关暂时不可用（HTTP %d）" % status
                        elif code is None:
                            err_msg = "青听音乐网关返回的数据无法解析"
                        else:
                            err_msg = "青听音乐网关暂时不可用"
                        self.record_node_failure(base, err_msg)
                        outage_bases += 1
                        last = QingGatewayError(err_msg)
                        continue
                    message = value.get("message")
                    raise QingGatewayError(
                        str(message)[:120] if isinstance(message, str) and message else "青听音乐网关解析失败"
                    )
            finally:
                self._release_probes(probed)
            if retry_ticket:
                continue
            if outage_bases >= len(eligible_bases) and self._all_nodes_open():
                self.trip_circuit()
            break
        raise last or QingGatewayError("青听音乐网关解析失败")


__all__ = [
    "APP_ID",
    "BASES",
    "CACHE_TTL_S",
    "CIRCUIT_BREAKER_COOLDOWN_S",
    "DEFAULT_TIMEOUT",
    "DEFAULT_UNMEASURED_EWMA_MS",
    "EWMA_ALPHA",
    "FAST_TIMEOUT_S",
    "GATEWAY_POOL_CONNECTIONS",
    "GATEWAY_POOL_MAXSIZE",
    "GatewayNodeHealth",
    "KUWO_SYCDN_SUFFIX",
    "LEVELS",
    "MASTER_LEVELS",
    "PRIMARY_BASE",
    "PRIMARY_PREFERENCE_BONUS_MS",
    "QingGateway",
    "QingGatewayError",
    "SOFT_BREAKER_COOLDOWN_S",
    "SOURCES",
    "SUPPORTED_LEVELS",
    "build_gateway_session",
    "close_shared_gateways",
    "guard_kuwo_sycdn_url",
    "is_gateway_tripped",
    "is_kuwo_sycdn_host",
    "is_kuwo_sycdn_san_error",
    "is_tls_san_mismatch_error",
    "kuwo_sycdn_http_fallback_url",
    "normalize_gateway_metadata",
    "reset_gateway_circuit_breaker",
    "shared_gateway",
    "should_trip_gateway_error",
    "signed_headers",
    "trip_gateway",
]
