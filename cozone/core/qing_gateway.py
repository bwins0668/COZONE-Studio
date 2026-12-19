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

APP_ID = "qingmusic-desktop"
SIGN_SECRET = "qm-gw-7c1f4e9a2b8d5360e1a7c4f9b2d8036c"
APP_VERSION = "1.0.3"
BASES = ("https://qt.haitangw.net/v1", "https://musicserver.haitangw.cc/v1")
MAX_BODY = 64 * 1024
FAST_TIMEOUT_S = 1.8
DEFAULT_TIMEOUT = FAST_TIMEOUT_S
CIRCUIT_BREAKER_COOLDOWN_S = 60.0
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
)
_TRIP_ASCII_TOKENS = ("timed out", "timeout")
_TRIP_STATUS_RE = re.compile(r"(?<!\d)(?:403|500|502|503|504)(?!\d)")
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
_SHARED = {}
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
        client.reset_circuit()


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
    return normalized


def shared_gateway(proxy=None):
    """One anonymous ticket/session for all music providers in this process."""
    key = proxy or ""
    with _SHARED_LOCK:
        client = _SHARED.get(key)
        if client is None:
            client = _SHARED[key] = QingGateway(proxy=proxy)
        return client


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


class QingGateway:
    """One process-local anonymous gateway session; construction never fetches."""

    def __init__(self, *, proxy=None, opener=None, cooldown_s=CIRCUIT_BREAKER_COOLDOWN_S):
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
        self._base_cooldown_until: dict[str, float] = {}
        self._all_bases_cooldown_until: float = 0.0
        self._opener = opener or self._build_opener(self.proxy)

    def is_circuit_open(self, base: str | None = None) -> bool:
        """Return True when this gateway (or *base*) is inside its 60s circuit-breaker cooldown."""
        now = time.monotonic()
        with self._lock:
            if self._all_bases_cooldown_until > 0.0:
                if now < self._all_bases_cooldown_until:
                    return True
                self._all_bases_cooldown_until = 0.0
            key = _normalize_base_key(base)
            if key:
                until = self._base_cooldown_until.get(key)
                if until is not None:
                    if now < until:
                        return True
                    self._base_cooldown_until.pop(key, None)
        if not self._custom_opener:
            return is_gateway_tripped(base)
        return False

    def trip_circuit(self, base: str | None = None, *, cooldown_s: float | None = None) -> None:
        """Open the circuit breaker for *base* (or all bases when None) for *cooldown_s*."""
        dur = self._cooldown_s if cooldown_s is None else max(0.0, float(cooldown_s))
        now = time.monotonic()
        key = _normalize_base_key(base)
        with self._lock:
            if not key:
                self._all_bases_cooldown_until = (now + dur) if dur > 0.0 else 0.0
            elif dur <= 0.0:
                self._base_cooldown_until.pop(key, None)
            else:
                self._base_cooldown_until[key] = now + dur
        if not self._custom_opener:
            trip_gateway(base, cooldown_s=dur)

    def _clear_base_cooldown(self, base: str) -> None:
        key = _normalize_base_key(base)
        if not key:
            return
        with self._lock:
            self._base_cooldown_until.pop(key, None)
            self._all_bases_cooldown_until = 0.0

    def reset_circuit(self) -> None:
        """Reset all per-base and global cooldown timers on this gateway instance."""
        with self._lock:
            self._base_cooldown_until.clear()
            self._all_bases_cooldown_until = 0.0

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

    def _post(self, base, path, payload, *, ticket, cancel, deadline):
        url = base + path
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        remaining = self._remaining(deadline, cancel)
        # The signature covers the full request path, including the /v1 prefix;
        # it is not the gateway-relative "/gateway/ticket" segment.
        signed_path = urlsplit(url).path or "/"
        headers = signed_headers("POST", signed_path, body, ticket)
        headers["X-Qing-Device-Id"] = self.device_id
        request = Request(url, data=body, headers=headers, method="POST")
        try:
            response = self._opener.open(request, timeout=remaining)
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

    def _refresh_ticket(self, *, cancel, deadline):
        if self.is_circuit_open():
            raise QingGatewayError("青听音乐网关暂时不可用（熔断冷却中）")
        payload = {"deviceId": self.device_id, "appVersion": APP_VERSION, "platform": "win32"}
        eligible_bases = [base for base in BASES if not self.is_circuit_open(base)]
        if not eligible_bases:
            self.trip_circuit()
            raise QingGatewayError("青听音乐网关暂时不可用（熔断冷却中）")
        last = None
        outage_bases = 0
        for base in eligible_bases:
            try:
                status, value = self._post(base, "/gateway/ticket", payload, ticket="",
                                           cancel=cancel, deadline=deadline)
            except QingGatewayError as error:
                if "已取消" in str(error):
                    raise
                last = error
                if should_trip_gateway_error(error):
                    self.trip_circuit(base)
                    outage_bases += 1
                if time.monotonic() >= deadline:
                    self.trip_circuit()
                    raise
                continue
            ticket = value.get("ticket") if isinstance(value, dict) else None
            expires = value.get("expiresAt") if isinstance(value, dict) else None
            if status in (200, 201) and isinstance(ticket, str) and ticket:
                self._clear_base_cooldown(base)
                with self._lock:
                    self._ticket = ticket
                    self._ticket_expiry = (expires / 1000 if isinstance(expires, (int, float)) and expires > 0
                                           else time.time() + 3600)
                return ticket
            if status == 403 or status >= 500:
                self.trip_circuit(base)
                outage_bases += 1
                last = QingGatewayError("青听音乐网关未发放访问券（HTTP %d）" % status)
            else:
                last = QingGatewayError("青听音乐网关未发放访问券")
        if outage_bases >= len(eligible_bases):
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
        for _attempt in range(2):
            ticket = self.ticket(cancel=cancel, deadline=deadline)
            eligible_bases = [base for base in BASES if not self.is_circuit_open(base)]
            if not eligible_bases:
                self.trip_circuit()
                raise QingGatewayError("青听音乐网关暂时不可用（熔断冷却中）")
            outage_bases = 0
            for base in eligible_bases:
                try:
                    status, value = self._post(base, "/music/resolve-url", payload, ticket=ticket,
                                               cancel=cancel, deadline=deadline)
                except QingGatewayError as error:
                    if "已取消" in str(error):
                        raise
                    last = error
                    if should_trip_gateway_error(error):
                        self.trip_circuit(base)
                        outage_bases += 1
                    if time.monotonic() >= deadline:
                        self.trip_circuit()
                        raise
                    continue
                code = value.get("code")
                if status in (200, 201) and code in (0, "0"):
                    data = value.get("data")
                    if not isinstance(data, dict) or not isinstance(data.get("url"), str):
                        raise QingGatewayError("青听音乐网关没有返回播放地址")
                    self._clear_base_cooldown(base)
                    normalized = normalize_gateway_metadata(data, level)
                    with self._lock:
                        if len(self._cache) > 512:
                            self._cache.clear()
                        self._cache[cache_key] = (time.time() + CACHE_TTL_S, normalized)
                    return dict(normalized)
                if status in (401, 403) or code in ("APP_UPGRADE_REQUIRED", "TICKET_EXPIRED"):
                    last = QingGatewayError("青听音乐网关访问券已失效")
                    with self._lock:
                        self._ticket = ""
                    break
                if code == "UPSTREAM_NO_RESOURCE":
                    raise QingGatewayError("该曲目在青听音乐网关没有可用完整文件")
                if status >= 500 or code in ("NETWORK_UNREACHABLE", "UPSTREAM_TIMEOUT",
                                             "UPSTREAM_NETWORK_ERROR", "UPSTREAM_UNAVAILABLE"):
                    self.trip_circuit(base)
                    outage_bases += 1
                    if status >= 500:
                        last = QingGatewayError("青听音乐网关暂时不可用（HTTP %d）" % status)
                    else:
                        last = QingGatewayError("青听音乐网关暂时不可用")
                    continue
                message = value.get("message")
                raise QingGatewayError(str(message)[:120] if isinstance(message, str) and message
                                       else "青听音乐网关解析失败")
            else:
                if outage_bases >= len(eligible_bases):
                    self.trip_circuit()
                break
            continue
        raise last or QingGatewayError("青听音乐网关解析失败")


__all__ = [
    "APP_ID",
    "BASES",
    "CACHE_TTL_S",
    "CIRCUIT_BREAKER_COOLDOWN_S",
    "DEFAULT_TIMEOUT",
    "FAST_TIMEOUT_S",
    "LEVELS",
    "MASTER_LEVELS",
    "QingGateway",
    "QingGatewayError",
    "SOURCES",
    "SUPPORTED_LEVELS",
    "is_gateway_tripped",
    "normalize_gateway_metadata",
    "reset_gateway_circuit_breaker",
    "shared_gateway",
    "should_trip_gateway_error",
    "signed_headers",
    "trip_gateway",
]
