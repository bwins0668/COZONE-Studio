"""1-click auto-code netdisk download bundle & direct Hi-Res lossless audio stream bridge.

Bridges HiResAlbumDetail (from cnhires / HiResSiteTemplate) into:
1. ``prepare_auto_download(...)``: selects the best netdisk mirror (preferring logged-in
   accounts or login-free platforms) and builds a ready-to-queue ``admit_line`` carrying
   both access code (提取码) and archive unpack password (解压密码).
2. ``resolve_direct_hires_stream(...)``: resolves unpacked lossless tracks (.flac/.wav/
   .dsf/.dff/.ape/.m4a/.mp3) directly through netdisk CDN + optional LocalCinemaProxy
   (``mode="direct_lossless"``), or inspects remote .zip EOCD via HTTP Range and
   progressively unpacks the first track into ``%LOCALAPPDATA%\\Temp\\og\\hires_cache\\``
   (``mode="cached_lossless"``), falling back cleanly to ``detail.audition_url``
   (``mode="audition_fallback"``) with a ``login_hint`` when netdisk auth is missing.
"""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass
import base64
import errno
import hashlib
import inspect
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import struct
import tempfile
import threading
import time
from typing import Callable, Iterable, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit
import zipfile

import requests

from ..engines.netdisk import NetdiskFile, NetdiskHttp, pwd_from_query, text_unpack_pwd
from . import archive_extract, cue_sheet, netdisk_preview, router
from .audio_quality import AudioQuality, MAX_BIT_DEPTH, MAX_SAMPLE_RATE
from .hires_site_template import HiResAlbumDetail, HiResNetdiskMirror

LOSSLESS_AUDIO_EXTS: frozenset[str] = frozenset(
    ("dsf", "dff", "flac", "wav", "ape", "wv", "tta", "tak", "alac", "aiff", "aif")
)
LOSSY_AUDIO_EXTS: frozenset[str] = frozenset(("m4a", "mp3", "aac", "ogg", "opus"))
ALL_AUDIO_EXTS: frozenset[str] = LOSSLESS_AUDIO_EXTS | LOSSY_AUDIO_EXTS
FFMPEG_WAV_TRANSCODE_EXTS: frozenset[str] = frozenset(("dsf", "dff", "ape", "wv", "tta", "tak"))
ARCHIVE_EXTS: frozenset[str] = frozenset(("zip", "rar", "7z"))

AUDIO_MIME_BY_EXT: dict[str, str] = {
    "dsf": "audio/x-dsf",
    "dff": "audio/x-dff",
    "wv": "audio/wavpack",
    "tta": "audio/x-tta",
    "tak": "audio/x-tak",
    "aiff": "audio/aiff",
    "aif": "audio/aiff",
    "flac": "audio/flac",
    "wav": "audio/wav",
    "ape": "audio/x-ape",
    "alac": "audio/mp4",
    "m4a": "audio/mp4",
    "mp3": "audio/mpeg",
    "aac": "audio/aac",
    "ogg": "audio/ogg",
    "opus": "audio/opus",
}
_WAVPACK_SAMPLE_RATES: tuple[int, ...] = (
    6000,
    8000,
    9600,
    11025,
    12000,
    16000,
    22050,
    24000,
    32000,
    44100,
    48000,
    64000,
    88200,
    96000,
    192000,
)

DEFAULT_PLATFORM_ORDER: tuple[str, ...] = (
    "pan123",
    "quark",
    "baidu",
    "aliyun",
    "uc",
    "xunlei",
    "cloud189",
    "cloud139",
    "lanzou",
    "ctfile",
)
LOGIN_FREE_PLATFORMS: frozenset[str] = frozenset(("pan123", "lanzou", "ctfile"))
_DOMESTIC_NETDISK_PLATFORMS: frozenset[str] = frozenset((
    "baidu",
    "quark",
    "pan123",
    "aliyun",
    "uc",
    "xunlei",
    "cloud189",
    "cloud139",
    "lanzou",
    "ctfile",
))

_EOCD_SIG = b"PK\x05\x06"
_CDFH_SIG = b"PK\x01\x02"
_LFH_SIG = b"PK\x03\x04"
_MAX_EOCD_TAIL = 65536
_MAX_CD_BYTES = 4 * 1024 * 1024
_MAX_ARCHIVE_BYTES = 2 * 1024 ** 3
_MAX_SLICE_BYTES = 512 * 1024 * 1024
MAX_ROLLING_CACHE_BYTES = 384 * 1024 * 1024
MAX_ROLLING_CACHE_TRACKS = 12
MAX_INMEM_CHUNK_BUFFER_BYTES = 16 * 1024 * 1024
MAX_INMEM_SINGLE_CHUNK_BYTES = 4 * 1024 * 1024
MAX_PROBE_BUFFER_BYTES = 512 * 1024
MAX_ZIP_MEMBER_READ_BYTES = 8 * 1024 * 1024
_DEFAULT_UNPACK_PASSWORDS: tuple[str, ...] = ("cndsd.com", "cnhires.com", "cnhifi.net", "cnhifi")
_NAT_SPLIT_RE = re.compile(r"(\d+)")
_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.I)
_LEADING_TRACK_NO_RE = re.compile(r"^\s*(?:(?:cd|disc)\s*\d+\s*[-_.]?\s*)?0*\d{1,3}\s*(?:[\.、:：\)\]\-_]+|\s+)", re.I)
_NON_WORD_RE = re.compile(r"[\W_]+", re.UNICODE)

_CACHE_LOCK = threading.RLock()
_ACTIVE_TEMP_PATHS: set[Path] = set()
_log = logging.getLogger("cozone.music_stream_bridge")
_BUSY_WINERRORS = (5, 32, 33)
_FULL_WINERRORS = (39, 112)
_CUE_FILE_LINE_RE = re.compile(r'^\s*FILE\s+(?:"([^"]+)"|(\S+))\s+.*$', re.I)
_CUE_INDEX_LINE_RE = re.compile(r"^\s*INDEX\s+(\d{1,2})\s+(\d{1,4}):(\d{1,2}):(\d{1,2})\s*$", re.I)
_CUE_TRACK_LINE_RE = re.compile(r"^\s*TRACK\s+(\d{1,3})\s+([A-Z0-9/_-]+)\s*$", re.I)
_BINARY_MAGIC_PREFIXES: tuple[bytes, ...] = (
    b"\x89PNG\r\n\x1a\n",
    b"PK\x03\x04",
    b"fLaC",
    b"Rar!",
    b"7z\xbc\xaf\x27\x1c",
    b"RIFF",
    b"FORM",
    b"DSD ",
    b"FRM8",
    b"MAC ",
    b"wvpk",
    b"TTA1",
    b"tBaK",
    b"\xff\xd8\xff",
    b"GIF8",
    b"ID3",
)
_CORRUPT_AUDIO_TEXT_PREFIXES: tuple[bytes, ...] = (
    b"<!doctype html",
    b"<html",
    b"<?xml",
    b'{"error"',
    b'{"errno"',
    b'{"code"',
)

# ---------------------------------------------------------------------------
# Netdisk Anti-Ban Governor: Single-Connection Policy, Pacing, 10m Session
# Cache, Atomic Completion Markers & Instant 60s Circuit Breaker
# ---------------------------------------------------------------------------

NETDISK_COOLDOWN_DEFAULT_S: float = 60.0
NETDISK_SESSION_CACHE_TTL_S: float = 600.0
DEFAULT_NETDISK_API_PACING_S: float = 0.65
NETDISK_GENTLE_MIN_SEG_BYTES: int = 2 * 1024 * 1024
NETDISK_GENTLE_MAX_SEG_BYTES: int = 4 * 1024 * 1024
NETDISK_SINGLE_CONN_PROVIDERS: frozenset[str] = frozenset(
    ("baidu", "quark", "115", "aliyun", "pan123", "uc", "xunlei", "cloud189", "cloud139")
)
BAIDU_RATE_LIMIT_ERRNOS: frozenset[int] = frozenset((-6, 110, 31045, 31326, 31360, 9019))
NETDISK_RATE_LIMIT_HTTP_STATUSES: frozenset[int] = frozenset((403, 429))

_MAX_SHARE_LIST_CACHE_ENTRIES: int = 256
_MAX_DLINK_CACHE_ENTRIES: int = 512

_NETDISK_PROVIDER_LABELS: dict[str, str] = {
    "baidu": "百度网盘",
    "quark": "夸克网盘",
    "115": "115网盘",
    "aliyun": "阿里云盘",
    "pan123": "123云盘",
    "uc": "UC网盘",
    "xunlei": "迅雷云盘",
    "cloud189": "天翼云盘",
    "cloud139": "移动云盘",
    "lanzou": "蓝奏云",
    "ctfile": "城通网盘",
}

_NETDISK_HOST_PROVIDER_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("baidupcs.com", "baidu"),
    ("pcs.baidu.com", "baidu"),
    ("pan.baidu.com", "baidu"),
    ("yun.baidu.com", "baidu"),
    ("baidu.com", "baidu"),
    ("quark.cn", "quark"),
    ("quarker.cn", "quark"),
    ("115.com", "115"),
    ("115cdn.com", "115"),
    ("115cdn.net", "115"),
    ("anxia.com", "115"),
    ("aliyundrive.com", "aliyun"),
    ("aliyundrive.net", "aliyun"),
    ("alipan.com", "aliyun"),
    ("123pan.com", "pan123"),
    ("123pan.cn", "pan123"),
    ("123684.com", "pan123"),
    ("123865.com", "pan123"),
    ("123912.com", "pan123"),
    ("123pan.com.cn", "pan123"),
    ("uc.cn", "uc"),
    ("ucweb.com", "uc"),
    ("xunlei.com", "xunlei"),
    ("189.cn", "cloud189"),
    ("139.com", "cloud139"),
)

_RATE_LIMIT_TEXT_RE = re.compile(
    r"频繁|受限|风控|验证码|rate[\s_-]*limit|too\s+many\s+requests|anti[\s_-]*leech",
    re.I,
)
_HTTP_403_429_RE = re.compile(
    r"(?:\bhttp(?:\s+status)?\s*[:=]?\s*(403|429)\b|\b(403)\s+forbidden\b|\b(429)\s+too\s+many\b)",
    re.I,
)
_ERRNO_KV_RE = re.compile(
    r'(?:"?(?:errno|error_code|err_no)"?\s*[:=]\s*)(-?\d+)',
    re.I,
)

_COOLDOWN_LOCK = threading.RLock()
_NETDISK_COOLDOWNS: dict[str, dict[str, object]] = {}

_SESSION_CACHE_LOCK = threading.RLock()


@dataclass
class _ShareListCacheEntry:
    preview: object
    expires_at: float
    hook_fn: object


@dataclass
class _DlinkCacheEntry:
    cdn_url: str
    cdn_headers: dict[str, str]
    mirrors: tuple[str, ...]
    expires_at: float
    hook_fn: object


_SHARE_LIST_CACHE: OrderedDict[tuple[str, ...], _ShareListCacheEntry] = OrderedDict()
_DLINK_CACHE: OrderedDict[tuple[str, ...], _DlinkCacheEntry] = OrderedDict()
_SESSION_CACHE_STATS: dict[str, int] = {
    "list_hits": 0,
    "list_misses": 0,
    "dlink_hits": 0,
    "dlink_misses": 0,
}


def _norm_provider(provider: str) -> str:
    return str(provider or "").strip().lower()


def infer_netdisk_provider_from_url(url: str) -> str:
    """Infer normalized netdisk provider id from a share or CDN URL hostname."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        host = (urlsplit(raw).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""
    if not host:
        return ""
    for suffix, prov in _NETDISK_HOST_PROVIDER_SUFFIXES:
        if host == suffix or host.endswith("." + suffix):
            return prov
    return ""


def _detect_netdisk_provider(urls: Sequence[str] = (), *, provider: str = "") -> str:
    explicit = _norm_provider(provider)
    if explicit:
        return explicit
    for u in urls:
        found = infer_netdisk_provider_from_url(str(u or ""))
        if found:
            return found
    return ""


def effective_netdisk_max_workers(
    urls: Sequence[str] = (),
    *,
    provider: str = "",
    requested_workers: int = 16,
) -> int:
    """Force single-connection streaming (``1``) for netdisk providers to avoid anti-leech bans."""
    prov = _detect_netdisk_provider(urls, provider=provider)
    if prov in NETDISK_SINGLE_CONN_PROVIDERS:
        return 1
    return max(1, min(int(requested_workers or 16), 16))


def format_netdisk_rate_limit_message(
    provider: str,
    cooldown_s: float = NETDISK_COOLDOWN_DEFAULT_S,
) -> str:
    """Build user-friendly Chinese rate-limit cooldown message."""
    prov = _norm_provider(provider)
    label = _NETDISK_PROVIDER_LABELS.get(prov, "网盘" if not prov else prov)
    secs = max(1, int(math.ceil(max(0.0, float(cooldown_s or NETDISK_COOLDOWN_DEFAULT_S)))))
    return f"{label}触发频率保护（已暂停直连 {secs} 秒），将自动切换在线无损播放或使用本地缓存"


class NetdiskRateLimitError(RuntimeError):
    """Structured anti-ban rate-limit error raised immediately with zero retry storm."""

    def __init__(
        self,
        provider: str,
        remaining_s: float = NETDISK_COOLDOWN_DEFAULT_S,
        *,
        cooldown_s: float | None = None,
        reason: str = "",
        status_code: int = 0,
        baidu_errno: int | None = None,
    ) -> None:
        self.provider = _norm_provider(provider) or "netdisk"
        self.remaining_s = max(0.0, float(remaining_s or 0.0))
        self.cooldown_s = max(1.0, float(cooldown_s if cooldown_s is not None else (self.remaining_s or NETDISK_COOLDOWN_DEFAULT_S)))
        self.reason = str(reason or "").strip()
        self.status_code = int(status_code or 0)
        self.baidu_errno = baidu_errno
        self.rate_limited = True
        self.friendly_message = format_netdisk_rate_limit_message(self.provider, self.cooldown_s)
        super().__init__(self.friendly_message)


def is_netdisk_provider_cooled_down(provider: str) -> tuple[bool, float]:
    """Return ``(cooled_down, remaining_seconds)`` for *provider* (thread-safe)."""
    prov = _norm_provider(provider)
    if not prov:
        return False, 0.0
    now = time.monotonic()
    with _COOLDOWN_LOCK:
        entry = _NETDISK_COOLDOWNS.get(prov)
        if not entry:
            return False, 0.0
        remaining = float(entry.get("until") or 0.0) - now
        if remaining <= 0.0:
            _NETDISK_COOLDOWNS.pop(prov, None)
            return False, 0.0
        return True, float(remaining)


def get_netdisk_cooldown_reason(provider: str) -> str:
    """Return active cooldown reason string for *provider*, or empty string if not cooled down."""
    prov = _norm_provider(provider)
    if not prov:
        return ""
    now = time.monotonic()
    with _COOLDOWN_LOCK:
        entry = _NETDISK_COOLDOWNS.get(prov)
        if not entry:
            return ""
        if float(entry.get("until") or 0.0) <= now:
            _NETDISK_COOLDOWNS.pop(prov, None)
            return ""
        return str(entry.get("reason") or "")


def _get_netdisk_cooldown_duration(provider: str) -> float:
    prov = _norm_provider(provider)
    if not prov:
        return NETDISK_COOLDOWN_DEFAULT_S
    now = time.monotonic()
    with _COOLDOWN_LOCK:
        entry = _NETDISK_COOLDOWNS.get(prov)
        if not entry or float(entry.get("until") or 0.0) <= now:
            return NETDISK_COOLDOWN_DEFAULT_S
        return max(1.0, float(entry.get("duration_s") or NETDISK_COOLDOWN_DEFAULT_S))


def _evict_provider_dlinks(provider: str) -> None:
    prov = _norm_provider(provider)
    if not prov:
        return
    with _SESSION_CACHE_LOCK:
        for key in [k for k in _DLINK_CACHE if k and k[0] == prov]:
            _DLINK_CACHE.pop(key, None)


def trip_netdisk_provider_cooldown(
    provider: str,
    seconds: float = NETDISK_COOLDOWN_DEFAULT_S,
    reason: str = "",
) -> None:
    """Immediately trip the anti-ban circuit breaker for *provider* (thread-safe)."""
    prov = _norm_provider(provider)
    if not prov:
        return
    dur = max(0.0, float(seconds))
    now = time.monotonic()
    with _COOLDOWN_LOCK:
        if dur <= 0.0:
            _NETDISK_COOLDOWNS.pop(prov, None)
            return
        new_until = now + dur
        existing = _NETDISK_COOLDOWNS.get(prov)
        if existing and float(existing.get("until") or 0.0) > new_until:
            until_val = float(existing["until"])
            dur_val = max(float(existing.get("duration_s") or dur), dur)
        else:
            until_val = new_until
            dur_val = dur
        _NETDISK_COOLDOWNS[prov] = {
            "until": until_val,
            "duration_s": dur_val,
            "reason": str(reason or "").strip(),
            "tripped_at": now,
        }
    _evict_provider_dlinks(prov)
    _log.warning(
        "Netdisk anti-ban circuit breaker tripped for %s (%.1fs): %s",
        prov,
        dur,
        reason or "rate_limited",
    )


def reset_netdisk_cooldowns() -> None:
    """Clear all active netdisk provider cooldowns (primarily for tests)."""
    with _COOLDOWN_LOCK:
        _NETDISK_COOLDOWNS.clear()


def _looks_like_text_error_payload(raw: bytes) -> bool:
    if not raw or len(raw) > 8192:
        return False
    if raw.startswith(_BINARY_MAGIC_PREFIXES):
        return False
    stripped = raw.lstrip()[:128]
    if stripped.startswith((b"{", b"[", b"<")):
        return True
    low = raw[:2048].lower()
    if b"errno" in low or b"error_code" in low or b"rate" in low or b"forbidden" in low:
        return True
    if b"\x00" not in raw:
        try:
            text = raw.decode("utf-8")
            return bool(_RATE_LIMIT_TEXT_RE.search(text))
        except UnicodeDecodeError:
            return False
    return False


def _read_error_sample(resp, max_bytes: int = 4096) -> bytes:
    """Safely read at most *max_bytes* from an HTTP error response body."""
    buf = bytearray()
    try:
        for chunk in resp.iter_content(chunk_size=1024):
            if not chunk:
                continue
            need = max_bytes - len(buf)
            if need <= 0:
                break
            buf.extend(chunk[:need])
            if len(buf) >= max_bytes:
                break
    except Exception:  # noqa: BLE001
        pass
    return bytes(buf)


def detect_netdisk_rate_limit(
    *,
    status_code: int | None = None,
    body: bytes | str | None = None,
    exc: BaseException | None = None,
    baidu_errno: int | None = None,
) -> tuple[bool, str]:
    """Detect HTTP 403/429, Baidu anti-ban errnos (-6/110/31045/31326/31360/9019), or risk-control text."""
    if isinstance(exc, NetdiskRateLimitError):
        return True, exc.reason or f"rate_limited ({exc.provider})"

    if status_code is not None and int(status_code) in NETDISK_RATE_LIMIT_HTTP_STATUSES:
        return True, f"HTTP {int(status_code)}"

    if baidu_errno is not None and int(baidu_errno) in BAIDU_RATE_LIMIT_ERRNOS:
        return True, f"Baidu errno={int(baidu_errno)}"

    if exc is not None:
        exc_name = type(exc).__name__
        if exc_name in ("RateLimitedError", "NetdiskVerifyRequired", "NeedVerifyError"):
            return True, str(exc).strip() or exc_name
        resp_obj = getattr(exc, "response", None)
        if resp_obj is not None:
            resp_sc = getattr(resp_obj, "status_code", None)
            if resp_sc is not None and int(resp_sc) in NETDISK_RATE_LIMIT_HTTP_STATUSES:
                return True, f"HTTP {int(resp_sc)}"
            if body is None:
                try:
                    raw_content = getattr(resp_obj, "content", None)
                    if isinstance(raw_content, (bytes, bytearray)) and raw_content:
                        body = bytes(raw_content[:4096])
                except Exception:  # noqa: BLE001
                    pass
        if not isinstance(exc, OSError):
            for attr in ("baidu_errno", "errno", "error_code"):
                val = getattr(exc, attr, None)
                if isinstance(val, int) and val in BAIDU_RATE_LIMIT_ERRNOS:
                    return True, f"Baidu errno={val}"

    texts: list[str] = []
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            raw_b = bytes(body[:4096])
            try:
                texts.append(raw_b.decode("utf-8", "ignore"))
            except Exception:  # noqa: BLE001
                pass
        else:
            texts.append(str(body)[:4096])
    if exc is not None:
        msg = str(exc).strip()
        if msg:
            texts.append(msg[:4096])

    for txt in texts:
        stripped = txt.strip()
        if not stripped:
            continue
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    for key in ("errno", "error_code", "err_no", "code"):
                        val = parsed.get(key)
                        if isinstance(val, int) and val in BAIDU_RATE_LIMIT_ERRNOS:
                            return True, f"Baidu errno={val}"
                        if isinstance(val, str) and val.lstrip("-").isdigit():
                            iv = int(val)
                            if iv in BAIDU_RATE_LIMIT_ERRNOS:
                                return True, f"Baidu errno={iv}"
            except ValueError:
                pass
        m_http = _HTTP_403_429_RE.search(stripped)
        if m_http:
            sc = m_http.group(1) or m_http.group(2) or m_http.group(3)
            return True, f"HTTP {sc}"
        for m_err in _ERRNO_KV_RE.finditer(stripped):
            try:
                iv = int(m_err.group(1))
            except ValueError:
                continue
            if iv in BAIDU_RATE_LIMIT_ERRNOS:
                return True, f"Baidu errno={iv}"
        if _RATE_LIMIT_TEXT_RE.search(stripped):
            return True, stripped[:120]

    return False, ""


class _ProviderTokenBucket:
    """Thread-safe per-provider minimum-interval pacing governor for metadata/dlink APIs."""

    def __init__(self, default_interval_s: float = DEFAULT_NETDISK_API_PACING_S) -> None:
        self._lock = threading.Lock()
        self._default_interval_s = max(0.0, float(default_interval_s))
        self._provider_intervals: dict[str, float] = {}
        self._next_allowed_at: dict[str, float] = {}

    def get_interval(self, provider: str = "") -> float:
        prov = _norm_provider(provider)
        with self._lock:
            if prov and prov in self._provider_intervals:
                return self._provider_intervals[prov]
            return self._default_interval_s

    def set_interval(self, seconds: float, provider: str = "") -> None:
        val = max(0.0, float(seconds))
        prov = _norm_provider(provider)
        with self._lock:
            if prov:
                self._provider_intervals[prov] = val
                self._next_allowed_at.pop(prov, None)
            else:
                self._default_interval_s = val
                self._next_allowed_at.clear()

    def reset(self) -> None:
        with self._lock:
            self._default_interval_s = DEFAULT_NETDISK_API_PACING_S
            self._provider_intervals.clear()
            self._next_allowed_at.clear()

    def acquire(self, provider: str, *, stop=None, min_interval_s: float | None = None) -> float:
        prov = _norm_provider(provider)
        if not prov:
            return 0.0
        cooled, rem = is_netdisk_provider_cooled_down(prov)
        if cooled:
            raise NetdiskRateLimitError(
                prov,
                rem,
                cooldown_s=_get_netdisk_cooldown_duration(prov),
                reason=get_netdisk_cooldown_reason(prov),
            )
        with self._lock:
            interval = (
                max(0.0, float(min_interval_s))
                if min_interval_s is not None
                else self._provider_intervals.get(prov, self._default_interval_s)
            )
            now = time.monotonic()
            ready_at = self._next_allowed_at.get(prov, 0.0)
            scheduled = now if now >= ready_at else ready_at
            wait_s = max(0.0, scheduled - now)
            self._next_allowed_at[prov] = scheduled + interval
        if wait_s > 0.0:
            while True:
                _check_stop(stop)
                cooled_now, rem_now = is_netdisk_provider_cooled_down(prov)
                if cooled_now:
                    raise NetdiskRateLimitError(
                        prov,
                        rem_now,
                        cooldown_s=_get_netdisk_cooldown_duration(prov),
                        reason=get_netdisk_cooldown_reason(prov),
                    )
                left = scheduled - time.monotonic()
                if left <= 0.0:
                    break
                time.sleep(min(0.02, left))
        return wait_s


_NETDISK_PACER = _ProviderTokenBucket(DEFAULT_NETDISK_API_PACING_S)


def get_netdisk_api_pacing_interval(provider: str = "") -> float:
    """Return configured minimum token-bucket pacing interval (seconds) for netdisk API calls."""
    return _NETDISK_PACER.get_interval(provider)


def set_netdisk_api_pacing_interval(seconds: float, provider: str = "") -> None:
    """Configure minimum pacing interval (seconds) between netdisk metadata/dlink API calls."""
    _NETDISK_PACER.set_interval(seconds, provider=provider)


def reset_netdisk_pacing() -> None:
    """Reset per-provider pacing timers and restore the default 0.65s interval."""
    _NETDISK_PACER.reset()


def _normalize_share_cache_key(platform: str, share_url: str, pwd: str = "") -> tuple[str, str, str]:
    plat = _norm_provider(platform)
    clean_url = router.unwrap_share_url(str(share_url or "").strip())
    code = str(pwd or "").strip() or pwd_from_query(clean_url)
    try:
        sp = urlsplit(clean_url)
        if sp.scheme and sp.hostname:
            kept_q = [
                (k, v)
                for k, v in parse_qsl(sp.query, keep_blank_values=False)
                if k.lower() not in ("pwd", "code", "password", "pass", "passcode")
            ]
            kept_q.sort()
            port_part = f":{sp.port}" if sp.port else ""
            q_part = f"?{urlencode(kept_q)}" if kept_q else ""
            base_url = f"{sp.scheme.lower()}://{sp.hostname.lower()}{port_part}{sp.path}{q_part}"
        else:
            base_url = clean_url.split("?", 1)[0]
    except ValueError:
        base_url = clean_url.split("?", 1)[0]
    return plat, base_url, code


def _cookie_spec_fingerprint(cookie_spec) -> str:
    if not cookie_spec:
        return ""
    try:
        raw = json.dumps(cookie_spec, sort_keys=True, default=str, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        raw = repr(cookie_spec)
    return hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()[:12]


def _netdisk_file_identity(target_file) -> str:
    if target_file is None:
        return ""
    fid = str(getattr(target_file, "fid", "") or "").strip()
    token = str(getattr(target_file, "token", "") or "").strip()
    path = str(getattr(target_file, "path", "") or "").strip()
    name = str(getattr(target_file, "name", "") or "").strip()
    size = int(getattr(target_file, "size", 0) or 0)
    return f"{fid}|{token}|{path}|{name}|{size}"


def _get_cached_share_listing(cache_key: tuple[str, ...], hook_fn: object) -> object | None:
    now = time.monotonic()
    with _SESSION_CACHE_LOCK:
        entry = _SHARE_LIST_CACHE.get(cache_key)
        if entry is None:
            _SESSION_CACHE_STATS["list_misses"] += 1
            return None
        if now >= entry.expires_at:
            _SHARE_LIST_CACHE.pop(cache_key, None)
            _SESSION_CACHE_STATS["list_misses"] += 1
            return None
        if entry.hook_fn is not hook_fn:
            _SESSION_CACHE_STATS["list_misses"] += 1
            return None
        _SHARE_LIST_CACHE.move_to_end(cache_key)
        _SESSION_CACHE_STATS["list_hits"] += 1
        return entry.preview


def _put_cached_share_listing(
    cache_key: tuple[str, ...],
    preview: object,
    hook_fn: object,
    *,
    ttl_s: float = NETDISK_SESSION_CACHE_TTL_S,
) -> None:
    ttl = max(0.0, float(ttl_s or 0.0))
    if ttl <= 0.0:
        return
    files = getattr(preview, "files", None)
    if not files:
        return
    with _SESSION_CACHE_LOCK:
        _SHARE_LIST_CACHE[cache_key] = _ShareListCacheEntry(
            preview=preview,
            expires_at=time.monotonic() + ttl,
            hook_fn=hook_fn,
        )
        _SHARE_LIST_CACHE.move_to_end(cache_key)
        while len(_SHARE_LIST_CACHE) > _MAX_SHARE_LIST_CACHE_ENTRIES:
            _SHARE_LIST_CACHE.popitem(last=False)


def _get_cached_dlink(
    cache_key: tuple[str, ...],
    hook_fn: object,
) -> tuple[str, dict[str, str], tuple[str, ...]] | None:
    now = time.monotonic()
    with _SESSION_CACHE_LOCK:
        entry = _DLINK_CACHE.get(cache_key)
        if entry is None:
            _SESSION_CACHE_STATS["dlink_misses"] += 1
            return None
        if now >= entry.expires_at:
            _DLINK_CACHE.pop(cache_key, None)
            _SESSION_CACHE_STATS["dlink_misses"] += 1
            return None
        if entry.hook_fn is not hook_fn:
            _SESSION_CACHE_STATS["dlink_misses"] += 1
            return None
        _DLINK_CACHE.move_to_end(cache_key)
        _SESSION_CACHE_STATS["dlink_hits"] += 1
        return entry.cdn_url, dict(entry.cdn_headers), entry.mirrors


def _put_cached_dlink(
    cache_key: tuple[str, ...],
    cdn_url: str,
    cdn_headers: dict[str, str],
    mirrors: tuple[str, ...],
    hook_fn: object,
    *,
    ttl_s: float = NETDISK_SESSION_CACHE_TTL_S,
) -> None:
    ttl = max(0.0, float(ttl_s or 0.0))
    if ttl <= 0.0 or not cdn_url:
        return
    with _SESSION_CACHE_LOCK:
        _DLINK_CACHE[cache_key] = _DlinkCacheEntry(
            cdn_url=str(cdn_url),
            cdn_headers=dict(cdn_headers or {}),
            mirrors=tuple(mirrors or ()),
            expires_at=time.monotonic() + ttl,
            hook_fn=hook_fn,
        )
        _DLINK_CACHE.move_to_end(cache_key)
        while len(_DLINK_CACHE) > _MAX_DLINK_CACHE_ENTRIES:
            _DLINK_CACHE.popitem(last=False)


def clear_netdisk_session_cache() -> None:
    """Clear 10-minute share file listing and signed dlink caches."""
    with _SESSION_CACHE_LOCK:
        _SHARE_LIST_CACHE.clear()
        _DLINK_CACHE.clear()
        for k in _SESSION_CACHE_STATS:
            _SESSION_CACHE_STATS[k] = 0


def get_netdisk_session_cache_stats() -> dict[str, int]:
    """Return telemetry counters for the 10-minute share listing & dlink session cache."""
    with _SESSION_CACHE_LOCK:
        return {
            "share_list_entries": len(_SHARE_LIST_CACHE),
            "dlink_entries": len(_DLINK_CACHE),
            **dict(_SESSION_CACHE_STATS),
        }


def reset_netdisk_antiban_state() -> None:
    """Reset cooldowns, 10-minute session cache, and pacing state (primarily for tests)."""
    reset_netdisk_cooldowns()
    clear_netdisk_session_cache()
    reset_netdisk_pacing()


def _complete_marker_path(audio_path: Path | str) -> Path:
    p = Path(audio_path)
    return p.with_name(p.name + ".complete.json")


def mark_local_cache_complete(
    audio_path: Path | str,
    *,
    source_key: str = "",
    expected_size: int | None = None,
    metadata: dict[str, object] | None = None,
) -> Path:
    """Atomically mark a finished local cached audio file as complete so replays never re-hit netdisk."""
    target = Path(audio_path)
    bad = _is_corrupt_cached_audio_file(target)
    if bad:
        raise ValueError(f"无法标记损坏或不完整的缓存音频：{bad}")
    actual_size = int(target.stat().st_size)
    if expected_size is not None and int(expected_size) > 0 and actual_size != int(expected_size):
        raise ValueError(f"缓存音频体积校验不一致（{actual_size} != {int(expected_size)}）")
    marker = _complete_marker_path(target)
    payload: dict[str, object] = {
        "schema": 1,
        "complete": True,
        "filename": target.name,
        "size": actual_size,
        "source_key": str(source_key or ""),
        "completed_at": round(time.time(), 3),
    }
    if metadata:
        payload["meta"] = {str(k): str(v) for k, v in metadata.items()}
    _atomic_write_json(
        marker,
        payload,
        validate=lambda d: isinstance(d, dict) and d.get("schema") == 1 and d.get("complete") is True and int(d.get("size") or 0) == actual_size,
        temp_prefix=f"{target.name}.complete",
    )
    return marker


def is_local_cache_complete(audio_path: Path | str) -> bool:
    """Return True iff *audio_path* exists, is intact, and carries a valid atomic completion marker."""
    target = Path(audio_path)
    if not target.is_file():
        return False
    marker = _complete_marker_path(target)
    if not marker.is_file():
        return False
    try:
        raw = marker.read_bytes()
        if not raw or not raw.strip(b"\x00 \t\r\n"):
            _quarantine_corrupt_cache_file(marker, "empty completion marker")
            return False
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("schema") != 1 or data.get("complete") is not True:
            _quarantine_corrupt_cache_file(marker, "invalid completion marker schema")
            return False
        rec_size = int(data.get("size") or 0)
        if rec_size <= 0 or int(target.stat().st_size) != rec_size:
            return False
    except (ValueError, TypeError) as exc:
        _quarantine_corrupt_cache_file(marker, f"invalid completion marker JSON: {exc}")
        return False
    except OSError:
        return False
    return _is_corrupt_cached_audio_file(target) == ""


def _share_index_path(base_dir: Path, platform: str, share_url: str) -> Path:
    plat, base_url, _code = _normalize_share_cache_key(platform, share_url, "")
    digest = hashlib.sha256(f"{plat}|{base_url}".encode("utf-8", "ignore")).hexdigest()[:16]
    return Path(base_dir) / f"share_idx_{digest}.json"


def _record_share_local_cache_entry(
    base_dir: Path,
    platform: str,
    share_url: str,
    *,
    cache_identity: str,
    filename: str,
    job_key: str = "",
) -> None:
    if not platform or not share_url or not cache_identity:
        return
    idx_path = _share_index_path(base_dir, platform, share_url)
    with _CACHE_LOCK:
        entries: list[dict[str, str]] = []
        if idx_path.is_file():
            try:
                old = json.loads(idx_path.read_bytes().decode("utf-8"))
                if isinstance(old, dict) and isinstance(old.get("entries"), list):
                    for row in old["entries"]:
                        if isinstance(row, dict) and str(row.get("cache_identity") or ""):
                            entries.append(
                                {
                                    "cache_identity": str(row.get("cache_identity") or ""),
                                    "filename": str(row.get("filename") or ""),
                                    "job_key": str(row.get("job_key") or ""),
                                }
                            )
            except (ValueError, OSError):
                _quarantine_corrupt_cache_file(idx_path, "corrupt share cache index")
                entries = []
        new_row = {
            "cache_identity": str(cache_identity),
            "filename": str(filename or ""),
            "job_key": str(job_key or _stable_cache_key("", filename, cache_identity=cache_identity)),
        }
        entries = [new_row, *[r for r in entries if r.get("cache_identity") != new_row["cache_identity"]]][:8]
        payload = {"schema": 1, "platform": _norm_provider(platform), "entries": entries}
        try:
            _atomic_write_json(
                idx_path,
                payload,
                validate=lambda d: isinstance(d, dict) and d.get("schema") == 1 and isinstance(d.get("entries"), list),
                temp_prefix=idx_path.stem,
            )
        except (OSError, ValueError) as exc:
            _log.debug("Failed to update share local cache index %s: %s", idx_path.name, exc)


def _load_share_completed_track_hit(
    base_dir: Path,
    platform: str,
    share_url: str,
    detail,
    track_index: int,
    *,
    cinema_proxy=None,
    extra_keep_paths: Iterable[Path | str] = (),
) -> dict[str, object] | None:
    """Check local atomically-completed cache for *(platform, share_url)* with ZERO netdisk API calls."""
    idx_path = _share_index_path(base_dir, platform, share_url)
    if not idx_path.is_file():
        return None
    try:
        raw = idx_path.read_bytes()
        if not raw or not raw.strip(b"\x00 \t\r\n"):
            _quarantine_corrupt_cache_file(idx_path, "empty share cache index")
            return None
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("schema") != 1 or not isinstance(data.get("entries"), list):
            _quarantine_corrupt_cache_file(idx_path, "invalid share cache index schema")
            return None
    except (ValueError, TypeError) as exc:
        _quarantine_corrupt_cache_file(idx_path, f"invalid share cache index JSON: {exc}")
        return None
    except OSError:
        return None

    for row in data["entries"]:
        if not isinstance(row, dict):
            continue
        cache_ident = str(row.get("cache_identity") or "").strip()
        filename = str(row.get("filename") or "").strip()
        if not cache_ident:
            continue
        hit = _load_cached_track_hit(
            base_dir,
            cache_ident,
            filename,
            detail,
            track_index,
            cinema_proxy=cinema_proxy,
            extra_keep_paths=extra_keep_paths,
            require_complete=True,
        )
        if hit is not None:
            hit["complete"] = True
            return hit
    return None


class BoundedChunkBuffer:
    """Thread-safe in-memory chunk buffer with a strict LRU byte cap.

    Guarantees ``total_bytes <= max_bytes`` across arbitrarily long lossless
    listening sessions by rejecting oversized chunks and evicting least-recently
    used entries on insertion or cap resize.
    """

    def __init__(
        self,
        max_bytes: int = MAX_INMEM_CHUNK_BUFFER_BYTES,
        *,
        max_entry_bytes: int = MAX_INMEM_SINGLE_CHUNK_BYTES,
    ) -> None:
        self._lock = threading.RLock()
        self._max_bytes = max(0, int(max_bytes))
        self._max_entry_bytes = max(0, min(self._max_bytes, int(max_entry_bytes)))
        self._entries: OrderedDict[str, tuple[bytes, dict[str, str]]] = OrderedDict()
        self._total_bytes: int = 0
        self._hits: int = 0
        self._misses: int = 0
        self._evictions: int = 0
        self._oversize_rejects: int = 0

    @property
    def max_bytes(self) -> int:
        with self._lock:
            return self._max_bytes

    @property
    def max_entry_bytes(self) -> int:
        with self._lock:
            return self._max_entry_bytes

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    @property
    def entry_count(self) -> int:
        with self._lock:
            return len(self._entries)

    def __len__(self) -> int:
        return self.entry_count

    def get(self, key: str) -> tuple[bytes, dict[str, str]] | None:
        if not key:
            return None
        with self._lock:
            hit = self._entries.get(key)
            if hit is None:
                self._misses += 1
                return None
            self._entries.move_to_end(key)
            self._hits += 1
            data, meta = hit
            return data, dict(meta)

    def put(self, key: str, data: bytes | bytearray, meta: dict[str, str] | None = None) -> bool:
        if not key:
            return False
        raw = bytes(data)
        size = len(raw)
        clean_meta = {str(k): str(v) for k, v in (meta or {}).items()}
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._total_bytes = max(0, self._total_bytes - len(old[0]))
            if self._max_bytes <= 0 or size > self._max_bytes or size > self._max_entry_bytes:
                self._oversize_rejects += 1
                return False
            self._entries[key] = (raw, clean_meta)
            self._total_bytes += size
            while self._total_bytes > self._max_bytes and self._entries:
                _ev_k, (ev_data, _ev_meta) = self._entries.popitem(last=False)
                self._total_bytes = max(0, self._total_bytes - len(ev_data))
                self._evictions += 1
            return True

    def remove(self, key: str) -> bool:
        if not key:
            return False
        with self._lock:
            old = self._entries.pop(key, None)
            if old is None:
                return False
            self._total_bytes = max(0, self._total_bytes - len(old[0]))
            return True

    def resize(self, max_bytes: int, *, max_entry_bytes: int | None = None) -> int:
        with self._lock:
            self._max_bytes = max(0, int(max_bytes))
            if max_entry_bytes is None:
                self._max_entry_bytes = min(self._max_entry_bytes, self._max_bytes)
            else:
                self._max_entry_bytes = max(0, min(self._max_bytes, int(max_entry_bytes)))
            evicted = 0
            for k in list(self._entries.keys()):
                if len(self._entries[k][0]) > self._max_entry_bytes:
                    ev_data, _ = self._entries.pop(k)
                    self._total_bytes = max(0, self._total_bytes - len(ev_data))
                    self._evictions += 1
                    evicted += 1
            while self._total_bytes > self._max_bytes and self._entries:
                _ev_k, (ev_data, _ev_meta) = self._entries.popitem(last=False)
                self._total_bytes = max(0, self._total_bytes - len(ev_data))
                self._evictions += 1
                evicted += 1
            return evicted

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._total_bytes = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "total_bytes": self._total_bytes,
                "max_bytes": self._max_bytes,
                "max_entry_bytes": self._max_entry_bytes,
                "entry_count": len(self._entries),
                "hits": self._hits,
                "misses": self._misses,
                "evictions": self._evictions,
                "oversize_rejects": self._oversize_rejects,
            }


_CHUNK_BUFFER_CACHE = BoundedChunkBuffer()


def get_chunk_buffer_stats() -> dict[str, int]:
    """Return current telemetry for the shared bounded in-memory chunk buffer."""
    return _CHUNK_BUFFER_CACHE.stats()


def clear_chunk_buffer_cache() -> None:
    """Release all cached in-memory range chunks immediately."""
    _CHUNK_BUFFER_CACHE.clear()


class ArchiveParseError(ValueError):
    """Structured parse error for CNHiFi archive/CUE inspection with actionable retry metadata."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        action_hint: str = "",
        missing_volumes: Sequence[str] = (),
        encoding: str = "",
        retryable: bool = True,
    ) -> None:
        self.code = str(code or "parse_failed")
        self.detail = str(message or "")
        self.action_hint = str(action_hint or "")
        self.missing_volumes = tuple(str(v) for v in missing_volumes if str(v))
        self.encoding = str(encoding or "")
        self.retryable = bool(retryable)
        super().__init__(self.detail)


def _is_busy_oserror(exc: BaseException) -> bool:
    return isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in _BUSY_WINERRORS


def _is_full_oserror(exc: BaseException) -> bool:
    return (
        getattr(exc, "errno", None) in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC))
        or getattr(exc, "winerror", None) in _FULL_WINERRORS
    )


def _fsync_best_effort(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        if _is_full_oserror(exc):
            raise
        _log.debug("fsync unavailable for stream cache file: %s", exc)


def _same_dir_temp_path(target: Path, prefix: str = "") -> Path:
    stem = prefix or target.name
    return target.parent / f".{stem}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"


def _atomic_replace_with_retry(tmp: Path, dst: Path, *, retries: int = 3) -> None:
    waits = (0.02, 0.04, 0.08)[: max(0, int(retries))]
    for idx in range(len(waits) + 1):
        try:
            os.replace(tmp, dst)
            return
        except OSError as exc:
            if idx >= len(waits) or not _is_busy_oserror(exc):
                raise
            time.sleep(waits[idx])


def _atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    expect_sig: bytes = b"",
    min_bytes: int = 0,
    temp_prefix: str = "",
) -> None:
    """Atomically validate and persist bytes via same-dir temp file + fsync + os.replace."""
    raw = bytes(data)
    if len(raw) < int(min_bytes):
        raise ValueError(f"缓存写入数据不完整（{len(raw)} < {min_bytes}）")
    if expect_sig and not raw.startswith(expect_sig):
        raise ValueError("缓存写入数据签名校验失败")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = _same_dir_temp_path(target, prefix=temp_prefix)
    with _track_active_temp(tmp):
        try:
            with open(tmp, "wb") as fh:
                fh.write(raw)
                fh.flush()
                _fsync_best_effort(fh.fileno())
            if tmp.stat().st_size != len(raw):
                raise OSError("缓存临时文件写入长度不一致")
            _atomic_replace_with_retry(tmp, target)
        except BaseException:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise


def _atomic_write_json(
    path: Path,
    payload: object,
    *,
    validate: Callable[[object], bool] | None = None,
    temp_prefix: str = "",
) -> None:
    """Serialize, validate round-trip JSON, and atomically replace target file."""
    text = json.dumps(payload, ensure_ascii=False)
    raw = text.encode("utf-8")
    parsed = json.loads(raw.decode("utf-8"))
    if callable(validate) and not validate(parsed):
        raise ValueError("缓存元数据校验失败")
    _atomic_write_bytes(path, raw, min_bytes=2, temp_prefix=temp_prefix)


def _quarantine_corrupt_cache_file(path: Path, reason: str = "") -> Path | None:
    """Rename a corrupt cache file aside to ``<name>.corrupt.<ts>.bak`` without deadlocking or raising."""
    target = Path(path)
    if not os.path.lexists(target):
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for idx in range(1, 100):
        suffix = f".corrupt.{stamp}.bak" if idx == 1 else f".corrupt.{stamp}-{idx}.bak"
        dest = target.with_name(target.name + suffix)
        if os.path.lexists(dest):
            continue
        try:
            os.rename(target, dest)
            _log.warning("Quarantined corrupt stream cache %s -> %s (%s)", target.name, dest.name, reason or "corrupt")
            return dest
        except FileExistsError:
            continue
        except FileNotFoundError:
            return None
        except OSError as exc:
            _log.warning("Failed to quarantine corrupt stream cache %s: %s", target.name, exc)
            return None
    return None


def _is_corrupt_cached_audio_file(path: Path) -> str:
    """Return empty string when cached audio file looks healthy, else a short corruption reason."""
    try:
        st = path.stat()
    except OSError as exc:
        return f"stat failed: {exc}"
    if st.st_size <= 0:
        return "0-byte audio file"
    try:
        with open(path, "rb") as fh:
            head = fh.read(512)
    except OSError as exc:
        return f"read failed: {exc}"
    if not head:
        return "empty audio payload"
    if not head.strip(b"\x00"):
        return "zero-filled audio payload"
    low_head = head.lstrip()[:64].lower()
    if low_head.startswith(_CORRUPT_AUDIO_TEXT_PREFIXES):
        return "non-audio error payload"
    return ""


_SIMPLIFIED_CUE_CHARS = frozenset("发烧专辑国语华选乐风爱时梦东声听见这们会个来过说还让给从对开问间现后经典录试")
_TRADITIONAL_CUE_CHARS = frozenset("發燒專輯國語華選樂風愛時夢東聲聽見這們會個來過說還讓給從對開問間現後臺灣粵遺錄試")


def _score_cjk_cue_candidates(
    raw: bytes,
    *,
    sjis_text: str | None,
    big5_text: str | None,
    big5_strict: bool,
    gb_text: str | None,
) -> tuple[str, str]:
    """Select the highest-confidence legacy CJK CUE encoding among Shift-JIS, Big5, and GB18030."""
    n = len(raw)

    def _char_plausibility(txt: str, kind: str) -> int:
        sc = 0
        for ch in txt:
            cp = ord(ch)
            if cp < 0x20 and ch not in ("\r", "\n", "\t"):
                sc -= 25
            elif cp == 0xFFFD or (0xE000 <= cp <= 0xF8FF):
                sc -= 25
            elif 0xFF61 <= cp <= 0xFF9F:
                sc -= 14
            elif (0x0370 <= cp <= 0x04FF) or (0x2500 <= cp <= 0x259F):
                sc -= 8
            elif (0x3041 <= cp <= 0x3096) or (0x30A1 <= cp <= 0x30FA) or cp == 0x30FC:
                sc += 8 if kind == "shift_jis" else -3
            elif 0x3400 <= cp <= 0x4DBF:
                sc -= 5
            elif 0x4E00 <= cp <= 0x9FFF:
                sc += 1
                if kind == "gb18030" and ch in _SIMPLIFIED_CUE_CHARS and ch not in _TRADITIONAL_CUE_CHARS:
                    sc += 6
                elif kind == "big5" and ch in _TRADITIONAL_CUE_CHARS and ch not in _SIMPLIFIED_CUE_CHARS:
                    sc += 6
        return sc

    candidates: list[tuple[int, int, str, str]] = []

    if sjis_text is not None:
        s_bytes = 0
        i = 0
        while i < n:
            b0 = raw[i]
            if b0 < 0x80:
                i += 1
            elif 0xA1 <= b0 <= 0xDF:
                s_bytes -= 10
                i += 1
            elif i + 1 < n and ((0x81 <= b0 <= 0x9F) or (0xE0 <= b0 <= 0xFC)):
                b1 = raw[i + 1]
                if b0 in (0x82, 0x83):
                    s_bytes += 14
                elif b0 == 0x81 and 0x40 <= b1 <= 0xAC:
                    s_bytes += 8
                elif 0x88 <= b0 <= 0x9F:
                    s_bytes += 6
                else:
                    s_bytes += 1
                i += 2
            else:
                i += 1
        candidates.append((s_bytes + _char_plausibility(sjis_text, "shift_jis"), 1, sjis_text, "shift_jis"))

    if big5_text is not None:
        b_bytes = 8 if big5_strict else 0
        i = 0
        while i < n:
            b0 = raw[i]
            if b0 < 0x80:
                i += 1
            elif i + 1 < n and 0x81 <= b0 <= 0xFE:
                b1 = raw[i + 1]
                if 0xA1 <= b0 <= 0xA3 and ((0x40 <= b1 <= 0x7E) or (0xA1 <= b1 <= 0xFE)):
                    b_bytes += 5
                elif 0xA4 <= b0 <= 0xC6:
                    if 0x40 <= b1 <= 0x7E:
                        b_bytes += 12
                    elif b0 <= 0xAF:
                        b_bytes += 7
                    else:
                        b_bytes += 4
                elif 0xC9 <= b0 <= 0xF9:
                    b_bytes -= 5
                else:
                    b_bytes -= 6
                i += 2
            else:
                i += 1
        candidates.append((b_bytes + _char_plausibility(big5_text, "big5"), 2, big5_text, "big5"))

    if gb_text is not None:
        g_bytes = 0
        i = 0
        while i < n:
            b0 = raw[i]
            if b0 < 0x80:
                i += 1
            elif i + 1 < n and 0x81 <= b0 <= 0xFE:
                b1 = raw[i + 1]
                if 0x30 <= b1 <= 0x39 and i + 3 < n:
                    g_bytes -= 16
                    i += 4
                    continue
                if 0xA1 <= b0 <= 0xA3 and 0xA1 <= b1 <= 0xFE:
                    g_bytes += 5
                elif 0xB0 <= b0 <= 0xD7 and 0xA1 <= b1 <= 0xFE:
                    g_bytes += 9 if b0 >= 0xC7 else 6
                elif 0xD8 <= b0 <= 0xF7 and 0xA1 <= b1 <= 0xFE:
                    g_bytes += 3
                elif 0xA4 <= b0 <= 0xAF and 0xA1 <= b1 <= 0xFE:
                    g_bytes -= 8
                else:
                    g_bytes -= 3
                i += 2
            else:
                i += 1
        candidates.append((g_bytes + _char_plausibility(gb_text, "gb18030"), 3, gb_text, "gb18030"))

    candidates.sort(key=lambda row: (row[0], row[1]), reverse=True)
    best = candidates[0]
    return best[2], best[3]


def _score_sjis_vs_gb18030(raw: bytes, sjis_text: str, gb_text: str) -> int:
    """Return positive score when Shift-JIS (cp932) fits better than GB18030, else <= 0."""
    _txt, winner = _score_cjk_cue_candidates(
        raw,
        sjis_text=sjis_text,
        big5_text=None,
        big5_strict=False,
        gb_text=gb_text,
    )
    return 1 if winner == "shift_jis" else -1


def decode_cue_bytes_detected(raw: bytes) -> tuple[str, str]:
    """Decode raw ``.cue`` bytes with UTF-16 / UTF-8-SIG / UTF-8 / GB18030 / Big5 / Shift-JIS detection."""
    if not raw:
        raise ArchiveParseError("malformed_cue", "CUE 文件为空", action_hint="请检查 .cue 文件是否完整后重试")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16"), "utf-16"
        except UnicodeDecodeError as exc:
            raise ArchiveParseError("malformed_cue", f"UTF-16 CUE 解码失败：{exc}") from exc
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig"), "utf-8-sig"
        except UnicodeDecodeError:
            pass
    sample = raw[:256]
    if b"\x00" in sample:
        even_zeros = sum(1 for b in sample[0::2] if b == 0)
        odd_zeros = sum(1 for b in sample[1::2] if b == 0)
        for enc in (("utf-16-le", "utf-16-be") if odd_zeros >= even_zeros else ("utf-16-be", "utf-16-le")):
            try:
                decoded = raw.decode(enc)
                if "TRACK" in decoded.upper() or "FILE" in decoded.upper():
                    return decoded, enc
            except UnicodeDecodeError:
                continue
        raise ArchiveParseError("malformed_cue", "CUE 文件包含异常二进制空字节，格式已损坏")

    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass

    sjis_text: str | None = None
    big5_text: str | None = None
    big5_strict = False
    gb_text: str | None = None
    try:
        sjis_text = raw.decode("cp932")
    except UnicodeDecodeError:
        sjis_text = None
    try:
        big5_text = raw.decode("big5")
        big5_strict = True
    except UnicodeDecodeError:
        try:
            big5_text = raw.decode("big5hkscs")
        except UnicodeDecodeError:
            big5_text = None
    try:
        gb_text = raw.decode("gb18030")
    except UnicodeDecodeError:
        gb_text = None

    if sjis_text is not None or big5_text is not None or gb_text is not None:
        return _score_cjk_cue_candidates(
            raw,
            sjis_text=sjis_text,
            big5_text=big5_text,
            big5_strict=big5_strict,
            gb_text=gb_text,
        )

    raise ArchiveParseError(
        "malformed_cue",
        "无法识别 CUE 文件编码（支持 UTF-8-SIG / GB18030 / Big5 / Shift-JIS / UTF-16）",
        action_hint="请检查 .cue 文件编码或重新下载后重试",
    )


def _extract_ext(ext_or_name: str) -> str:
    raw = str(ext_or_name or "").strip()
    if not raw:
        return ""
    if "/" in raw or "\\" in raw:
        raw = Path(raw).name
    if "." in raw:
        if raw.startswith(".") and raw.count(".") == 1:
            return raw[1:].lower()
        return Path(raw).suffix.lower().lstrip(".")
    return raw.lower()


def mime_type_for_audio_ext(ext_or_name: str) -> str:
    """Return canonical audio MIME type for a filename, path, or extension."""
    ext = _extract_ext(ext_or_name)
    return AUDIO_MIME_BY_EXT.get(ext, "application/octet-stream")


def is_lossless_audio_ext(ext_or_name: str) -> bool:
    """Return True if *ext_or_name* refers to a recognized lossless or DSD master audio format."""
    return _extract_ext(ext_or_name) in LOSSLESS_AUDIO_EXTS


def is_supported_audio_ext(ext_or_name: str) -> bool:
    """Return True if *ext_or_name* refers to any recognized lossless or lossy audio format."""
    return _extract_ext(ext_or_name) in ALL_AUDIO_EXTS


def _normalize_audio_codec_from_ext(ext_or_name: str) -> str:
    ext = _extract_ext(ext_or_name)
    if ext in ("dsf", "dff", "dsd"):
        return "dsd"
    if ext in ("aif", "aiff"):
        return "aiff"
    if ext in ("wv", "wavpack"):
        return "wavpack"
    if ext in ("tta", "tak"):
        return ext
    return ext


def _extract_cue_file_codec(text: str) -> str:
    for raw_line in str(text or "").splitlines():
        m = _CUE_FILE_LINE_RE.match(raw_line)
        if m:
            fname = str(m.group(1) or m.group(2) or "").strip()
            codec = _normalize_audio_codec_from_ext(fname)
            if codec:
                return codec
    return ""


def _probe_audio_bytes_info(head: bytes, *, ext_hint: str = "") -> dict[str, object]:
    """Extract codec, sample_rate, bit_depth, channels and duration_ms from lossless headers.

    Supports FLAC STREAMINFO, WAV RIFF/WAVE, DSF, DFF (DSDIFF), and APE (Monkey's Audio).
    """
    info: dict[str, object] = {
        "codec": _normalize_audio_codec_from_ext(ext_hint),
        "sample_rate": 0,
        "bit_depth": 0,
        "channels": 0,
        "duration_ms": 0,
    }
    if not head or len(head) < 16:
        if info["codec"] == "dsd":
            info["bit_depth"] = 1
        return info

    pos = 0
    if head[:3] == b"ID3" and len(head) >= 10:
        sz = (
            ((head[6] & 0x7F) << 21)
            | ((head[7] & 0x7F) << 14)
            | ((head[8] & 0x7F) << 7)
            | (head[9] & 0x7F)
        )
        pos = 10 + sz

    # 1. FLAC STREAMINFO
    if pos + 42 <= len(head) and head[pos : pos + 4] == b"fLaC":
        info["codec"] = "flac"
        bpos = pos + 4
        for _ in range(8):
            if bpos + 4 > len(head):
                break
            is_last = bool(head[bpos] & 0x80)
            btype = head[bpos] & 0x7F
            blen = (head[bpos + 1] << 16) | (head[bpos + 2] << 8) | head[bpos + 3]
            if btype == 0 and blen >= 18 and bpos + 22 <= len(head):
                packed = int.from_bytes(head[bpos + 14 : bpos + 22], "big")
                sample_rate = (packed >> 44) & 0xFFFFF
                channels = ((packed >> 41) & 0x7) + 1
                bit_depth = ((packed >> 36) & 0x1F) + 1
                total_samples = packed & 0xFFFFFFFFF
                info["sample_rate"] = int(sample_rate)
                info["channels"] = int(channels)
                info["bit_depth"] = int(bit_depth)
                if sample_rate > 0 and total_samples > 0:
                    info["duration_ms"] = int(round((total_samples * 1000.0) / float(sample_rate)))
                return info
            bpos += 4 + blen
            if is_last:
                break
        return info

    # 2. WAV RIFF/WAVE
    if len(head) >= 44 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        info["codec"] = "wav"
        cpos = 12
        byte_rate = 0
        data_size = 0
        while cpos + 8 <= len(head):
            cid = head[cpos : cpos + 4]
            csz = struct.unpack_from("<I", head, cpos + 4)[0]
            if cid == b"fmt " and csz >= 16 and cpos + 24 <= len(head):
                _fmt, ch, sr, br, block_align, bps = struct.unpack_from("<HHIIHH", head, cpos + 8)
                info["channels"] = int(ch)
                info["sample_rate"] = int(sr)
                info["bit_depth"] = int(bps)
                byte_rate = int(br) if br > 0 else int(sr * block_align)
            elif cid == b"data" and csz > 0:
                data_size = int(csz)
            if byte_rate > 0 and data_size > 0:
                info["duration_ms"] = int(round((data_size * 1000.0) / float(byte_rate)))
                return info
            if csz <= 0:
                break
            cpos += 8 + csz + (csz & 1)
        return info

    # 3. DSF (DSD Stream File)
    if len(head) >= 72 and head[:4] == b"DSD " and head[28:32] == b"fmt ":
        ch = int(struct.unpack_from("<I", head, 52)[0])
        sr = int(struct.unpack_from("<I", head, 56)[0])
        bps = int(struct.unpack_from("<I", head, 60)[0]) or 1
        sample_count = int(struct.unpack_from("<Q", head, 64)[0])
        info["codec"] = "dsd"
        info["channels"] = ch
        info["sample_rate"] = sr
        info["bit_depth"] = bps
        if sr > 0 and sample_count > 0:
            info["duration_ms"] = int(round((sample_count * 1000.0) / float(sr)))
        return info

    # 4. DFF (DSDIFF)
    if len(head) >= 24 and head[:4] == b"FRM8" and head[12:16] == b"DSD ":
        info["codec"] = "dsd"
        info["bit_depth"] = 1
        fs_idx = head.find(b"FS  ", 16)
        if fs_idx >= 0 and fs_idx + 16 <= len(head):
            info["sample_rate"] = int(struct.unpack_from(">I", head, fs_idx + 12)[0])
        return info

    # 5. APE (Monkey's Audio)
    if len(head) >= 32 and head[:4] == b"MAC ":
        info["codec"] = "ape"
        ver = int(struct.unpack_from("<H", head, 4)[0])
        if ver >= 3980 and len(head) >= 52:
            desc_bytes = int(struct.unpack_from("<I", head, 8)[0])
            hdr_off = desc_bytes if (32 <= desc_bytes <= len(head) - 24) else 52
            if hdr_off + 24 <= len(head):
                _comp, _flags, blocks_per_frame, final_blocks, total_frames, bps, ch, sr = struct.unpack_from(
                    "<HHIIIHHI", head, hdr_off
                )
                info["bit_depth"] = int(bps)
                info["channels"] = int(ch)
                info["sample_rate"] = int(sr)
                if sr > 0 and total_frames > 0:
                    total_samples = (total_frames - 1) * blocks_per_frame + final_blocks
                    if total_samples > 0:
                        info["duration_ms"] = int(round((total_samples * 1000.0) / float(sr)))
        else:
            _comp, flags, ch, sr = struct.unpack_from("<HHHI", head, 6)
            info["channels"] = int(ch)
            info["sample_rate"] = int(sr)
            info["bit_depth"] = 24 if (flags & 0x08) else (8 if (flags & 0x01) else 16)
        return info

    # 6. AIFF / AIFC (IFF FORM)
    if len(head) >= 38 and head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        info["codec"] = "aiff"
        cpos = 12
        while cpos + 8 <= len(head):
            cid = head[cpos : cpos + 4]
            csz = struct.unpack_from(">I", head, cpos + 4)[0]
            if cid == b"COMM" and csz >= 18 and cpos + 26 <= len(head):
                ch, num_frames, bps, exp_raw, mantissa = struct.unpack_from(">HIHHQ", head, cpos + 8)
                exp_bits = exp_raw & 0x7FFF
                sr = 0
                if exp_bits not in (0, 0x7FFF):
                    exp = exp_bits - 16383
                    if -30 <= exp <= 30:
                        sr = int(round(mantissa * (2.0 ** (exp - 63))))
                info["channels"] = int(ch)
                info["bit_depth"] = int(bps)
                info["sample_rate"] = int(sr)
                if sr > 0 and num_frames > 0:
                    info["duration_ms"] = int(round((num_frames * 1000.0) / float(sr)))
                return info
            if csz <= 0:
                break
            cpos += 8 + csz + (csz & 1)
        return info

    # 7. WavPack (.wv)
    if len(head) >= 32 and head[:4] == b"wvpk":
        total_samples = int(struct.unpack_from("<I", head, 12)[0])
        flags = int(struct.unpack_from("<I", head, 24)[0])
        is_dsd_wv = bool(flags & 0x80000000)
        sr_idx = (flags >> 23) & 0x0F
        sr = _WAVPACK_SAMPLE_RATES[sr_idx] if sr_idx < len(_WAVPACK_SAMPLE_RATES) else 0
        ch = 1 if (flags & 0x04) else 2
        bps = 1 if is_dsd_wv else (((flags & 0x03) + 1) * 8)
        info["codec"] = "dsd" if is_dsd_wv else "wavpack"
        info["channels"] = ch
        info["bit_depth"] = bps
        info["sample_rate"] = sr
        if sr > 0 and total_samples > 0 and total_samples != 0xFFFFFFFF:
            info["duration_ms"] = int(round((total_samples * 1000.0) / float(sr)))
        return info

    # 8. TTA (True Audio)
    if len(head) >= 22 and head[:4] == b"TTA1":
        _fmt, ch, bps, sr, samples = struct.unpack_from("<HHHII", head, 4)
        info["codec"] = "tta"
        info["channels"] = int(ch)
        info["bit_depth"] = int(bps)
        info["sample_rate"] = int(sr)
        if sr > 0 and samples > 0:
            info["duration_ms"] = int(round((samples * 1000.0) / float(sr)))
        return info

    # 9. TAK (Tom's lossless Audio Kompressor)
    if len(head) >= 8 and head[:4] == b"tBaK":
        info["codec"] = "tak"
        return info

    if info["codec"] == "dsd" and not info["bit_depth"]:
        info["bit_depth"] = 1
    return info


def probe_audio_header_info(audio_path: Path | str | None) -> dict[str, object]:
    """Fast stdlib header probe returning codec/sample_rate/bit_depth/channels/duration_ms."""
    if not audio_path:
        return {"codec": "", "sample_rate": 0, "bit_depth": 0, "channels": 0, "duration_ms": 0}
    p = Path(audio_path)
    ext_hint = _ext_of(p.name)
    if not p.is_file():
        return _probe_audio_bytes_info(b"", ext_hint=ext_hint)
    try:
        with open(p, "rb") as fh:
            head = fh.read(16384)
    except OSError:
        return _probe_audio_bytes_info(b"", ext_hint=ext_hint)
    return _probe_audio_bytes_info(head, ext_hint=ext_hint)


def _probe_audio_bytes_duration_ms(head: bytes) -> int:
    """Extract exact PCM/DSD duration in milliseconds from a lossless audio header."""
    return int(_probe_audio_bytes_info(head).get("duration_ms") or 0)


def probe_audio_duration_ms(audio_path: Path | str | None) -> int:
    """Fast stdlib header probe returning exact duration in ms for lossless images (0 if unknown)."""
    return int(probe_audio_header_info(audio_path).get("duration_ms") or 0)


def cue_timecode_to_ms(mm: int | str, ss: int | str | None = None, ff: int | str | None = None) -> int:
    """Convert CUE ``INDEX 01 MM:SS:FF`` (75 CD frames/second) into exact integer milliseconds."""
    if ss is None and ff is None:
        raw = str(mm or "").strip()
        parts = raw.split(":")
        if len(parts) != 3 or not all(p.strip().isdigit() for p in parts):
            raise ArchiveParseError("malformed_cue", f"无效的 CUE 时间码：{raw!r}")
        m_i, s_i, f_i = int(parts[0]), int(parts[1]), int(parts[2])
    else:
        m_i, s_i, f_i = int(mm), int(ss or 0), int(ff or 0)
    if m_i < 0 or not (0 <= s_i < 60) or not (0 <= f_i < 75):
        raise ArchiveParseError("malformed_cue", f"CUE 时间码超出 75fps 有效范围：{m_i:02d}:{s_i:02d}:{f_i:02d}")
    return cue_sheet.cue_timestamp_to_ms(m_i, s_i, f_i)


def parse_cue_bytes_strict(
    raw: bytes,
    *,
    cue_path: Path | str | None = None,
    total_duration_ms: int | None = None,
) -> tuple[cue_sheet.CueSheet, str]:
    """Strictly decode and validate ``.cue`` bytes, raising :class:`ArchiveParseError` on malformed input."""
    if not raw or not raw.strip():
        raise ArchiveParseError("malformed_cue", "CUE 分轨表为空", action_hint="请检查 .cue 文件内容后重试")
    if raw.startswith(_BINARY_MAGIC_PREFIXES):
        raise ArchiveParseError("malformed_cue", "目标文件为二进制媒体或压缩包，不是有效的 CUE 文本")
    text, enc = decode_cue_bytes_detected(raw)
    bad_ctrl = sum(1 for ch in text[:2048] if ord(ch) < 0x20 and ch not in ("\r", "\n", "\t"))
    if bad_ctrl > 0:
        raise ArchiveParseError("malformed_cue", "CUE 文件包含非法控制字符，可能已损坏", encoding=enc)

    for lineno, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        upper = line.upper()
        if upper.startswith("INDEX ") or upper == "INDEX":
            m_idx = _CUE_INDEX_LINE_RE.match(line)
            if not m_idx:
                raise ArchiveParseError(
                    "malformed_cue",
                    f"第 {lineno} 行 CUE INDEX 时间码格式错误：{line[:48]}",
                    action_hint="请修复 .cue 中的 INDEX MM:SS:FF 时间码后重试",
                    encoding=enc,
                )
            ss = int(m_idx.group(3))
            ff = int(m_idx.group(4))
            if ss >= 60 or ff >= 75:
                raise ArchiveParseError(
                    "malformed_cue",
                    f"第 {lineno} 行 CUE 时间码超出范围（{m_idx.group(2)}:{ss:02d}:{ff:02d}）",
                    action_hint="请修复 .cue 中的秒/帧时间码后重试",
                    encoding=enc,
                )
        elif upper.startswith("TRACK ") or upper == "TRACK":
            if not _CUE_TRACK_LINE_RE.match(line):
                raise ArchiveParseError(
                    "malformed_cue",
                    f"第 {lineno} 行 CUE TRACK 指令格式错误：{line[:48]}",
                    encoding=enc,
                )

    sheet = cue_sheet.parse_cue_text(text, cue_path=cue_path, total_duration_ms=total_duration_ms)
    if not sheet.tracks:
        raise ArchiveParseError(
            "malformed_cue",
            "CUE 分轨表中未找到有效音轨（缺少 TRACK AUDIO 或 INDEX 01）",
            action_hint="请检查 .cue 分轨定义是否完整后重试",
            encoding=enc,
        )
    if total_duration_ms is None and sheet.audio_path is not None and sheet.tracks[-1].end_ms is None:
        probed_ms = probe_audio_duration_ms(sheet.audio_path)
        if probed_ms > sheet.tracks[-1].start_ms:
            sheet = cue_sheet.parse_cue_text(text, cue_path=cue_path, total_duration_ms=probed_ms)
    return sheet, enc


def parse_virtual_cue_tracks(
    raw_cue: bytes | str,
    *,
    cue_path: Path | str | None = None,
    audio_path: Path | str | None = None,
    total_duration_ms: int | None = None,
) -> dict[str, object]:
    """Parse a multi-encoding CUE sheet into sample-accurate 75fps virtual track ranges without splitting."""
    raw_bytes = raw_cue.encode("utf-8") if isinstance(raw_cue, str) else bytes(raw_cue)
    eff_audio: Path | None = None
    if audio_path is not None:
        cand_a = Path(audio_path)
        if cand_a.is_file():
            eff_audio = cand_a.resolve()
    eff_total_ms = int(total_duration_ms) if (total_duration_ms is not None and int(total_duration_ms) > 0) else None
    if eff_total_ms is None and eff_audio is not None:
        probed = probe_audio_duration_ms(eff_audio)
        if probed > 0:
            eff_total_ms = probed

    sheet, enc = parse_cue_bytes_strict(raw_bytes, cue_path=cue_path, total_duration_ms=eff_total_ms)
    if eff_audio is None and sheet.audio_path is not None and sheet.audio_path.is_file():
        eff_audio = sheet.audio_path.resolve()
    audio_info = probe_audio_header_info(eff_audio) if eff_audio is not None else {
        "codec": "",
        "sample_rate": 0,
        "bit_depth": 0,
        "channels": 0,
        "duration_ms": 0,
    }
    if eff_total_ms is None and eff_audio is not None and sheet.tracks and sheet.tracks[-1].end_ms is None:
        probed = int(audio_info.get("duration_ms") or 0)
        if probed > sheet.tracks[-1].start_ms:
            eff_total_ms = probed
            text_decoded, _ = decode_cue_bytes_detected(raw_bytes)
            sheet = cue_sheet.parse_cue_text(text_decoded, cue_path=cue_path, total_duration_ms=eff_total_ms)
    if not audio_info.get("codec"):
        try:
            text_for_codec, _ = decode_cue_bytes_detected(raw_bytes)
            audio_info["codec"] = _extract_cue_file_codec(text_for_codec)
        except ArchiveParseError:
            pass

    cue_str = str(sheet.cue_path) if sheet.cue_path is not None else (str(cue_path) if cue_path is not None else "")
    tracks_out: list[dict[str, object]] = []
    for tr in sheet.tracks:
        tr_audio = tr.audio_path if (tr.audio_path is not None and tr.audio_path.is_file()) else eff_audio
        s_ms = int(tr.start_ms)
        e_ms = int(tr.end_ms) if tr.end_ms is not None else 0
        d_ms = int(e_ms - s_ms) if e_ms > s_ms else 0
        d_sec = int(round(d_ms / 1000.0)) if d_ms > 0 else 0
        tracks_out.append(
            {
                "index": int(tr.index),
                "title": tr.title,
                "performer": tr.performer or sheet.performer,
                "album": tr.album or sheet.title,
                "start_ms": s_ms,
                "end_ms": e_ms,
                "duration_ms": d_ms,
                "duration_sec": d_sec,
                "duration_s": d_sec,
                "local_path": str(tr_audio) if tr_audio is not None else "",
                "cue_path": cue_str,
                "encoding": enc,
            }
        )
    return {
        "kind": "cue",
        "encoding": enc,
        "album": sheet.title,
        "artist": sheet.performer,
        "performer": sheet.performer,
        "cue_path": cue_str,
        "audio_path": str(eff_audio) if eff_audio is not None else "",
        "codec": str(audio_info.get("codec") or ""),
        "sample_rate": int(audio_info.get("sample_rate") or 0),
        "bit_depth": int(audio_info.get("bit_depth") or 0),
        "total_duration_ms": int(eff_total_ms or (tracks_out[-1]["end_ms"] if tracks_out else 0) or 0),
        "tracks": tracks_out,
    }


def classify_parse_failure(exc_or_msg: BaseException | str) -> dict[str, object]:
    """Classify an archive/CUE/stream parse error into an explicit user-actionable retry state."""
    if isinstance(exc_or_msg, NetdiskRateLimitError):
        return {
            "code": "rate_limited",
            "title": "网盘触发频率保护",
            "detail": exc_or_msg.friendly_message,
            "action_hint": exc_or_msg.friendly_message,
            "missing_volumes": (),
            "retryable": False,
            "rate_limited": True,
            "provider": exc_or_msg.provider,
            "cooldown_remaining_s": round(exc_or_msg.remaining_s, 2),
        }
    if isinstance(exc_or_msg, ArchiveParseError):
        code = exc_or_msg.code
        detail = exc_or_msg.detail
        missing = exc_or_msg.missing_volumes
        hint = exc_or_msg.action_hint
    elif isinstance(exc_or_msg, archive_extract.SplitArchiveIncompleteError):
        code = "missing_split_volume"
        detail = str(exc_or_msg)
        missing = tuple(exc_or_msg.missing_volumes)
        hint = "请补齐缺失分卷文件后点击「重试解析」"
    else:
        detail = str(exc_or_msg or "解析失败").strip()
        low = detail.lower()
        missing = ()
        hint = ""
        rl_hit, _rl_why = detect_netdisk_rate_limit(
            exc=exc_or_msg if isinstance(exc_or_msg, BaseException) else None,
            body=detail if isinstance(exc_or_msg, str) else None,
        )
        if rl_hit:
            code = "rate_limited"
        elif any(tok in low for tok in ("缺失分卷", "分卷压缩包不完整", "missing volume", "split archive")):
            code = "missing_split_volume"
        elif any(tok in low for tok in ("密码", "password", "decrypt", "hmac", "加密")):
            code = "wrong_password"
        elif any(tok in low for tok in ("cue", "时间码", "分轨表")):
            code = "malformed_cue"
        elif any(tok in low for tok in ("badzip", "zip", "压缩包", "损坏", "中央目录")):
            code = "corrupt_archive"
        else:
            code = "parse_failed"

    titles = {
        "rate_limited": "网盘触发频率保护",
        "wrong_password": "解压密码错误或需要密码",
        "missing_split_volume": "分卷压缩包缺失分卷",
        "malformed_cue": "CUE 分轨表格式异常",
        "corrupt_archive": "压缩包结构损坏或暂不可读",
        "parse_failed": "专辑资源解析失败",
    }
    default_hints = {
        "rate_limited": "已暂停直连 60 秒，将自动切换在线无损播放或使用本地缓存",
        "wrong_password": "请核对专辑解压密码或网盘说明后点击「重试解析」",
        "missing_split_volume": "请补齐缺失的分卷文件后点击「重试解析」",
        "malformed_cue": "请检查 .cue 文件格式及编码（UTF-8/GB18030/Shift-JIS）后重试",
        "corrupt_archive": "可点击「重试解析」重新拉取缓存，或改用取码下载完整原盘",
        "parse_failed": "请检查网络或账号状态后点击「重试解析」",
    }
    return {
        "code": code,
        "title": titles.get(code, titles["parse_failed"]),
        "detail": detail or titles.get(code, "解析失败"),
        "action_hint": hint or default_hints.get(code, default_hints["parse_failed"]),
        "missing_volumes": tuple(missing),
        "retryable": code != "rate_limited",
    }


def _read_zip_member_bytes(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    passwords: Sequence[str],
    *,
    max_bytes: int = MAX_ZIP_MEMBER_READ_BYTES,
) -> bytes:
    """Read a ZIP member supporting plain, ZipCrypto, and WinZip AES-128/192/256 with a strict byte cap."""
    cap = max(4096, int(max_bytes or MAX_ZIP_MEMBER_READ_BYTES))
    if int(getattr(info, "file_size", 0) or 0) > cap:
        raise ArchiveParseError("corrupt_archive", f"压缩包条目体积超过安全读取上限（{info.filename}）")

    def _bounded_open_read(pwd_bytes: bytes | None = None) -> bytes:
        with zf.open(info, "r", pwd=pwd_bytes) as fh:
            data = fh.read(cap + 1)
        if len(data) > cap:
            raise ArchiveParseError("corrupt_archive", f"压缩包条目解压后超出安全读取上限（{info.filename}）")
        return data

    encrypted = bool(info.flag_bits & 0x1)
    if not encrypted:
        return _bounded_open_read(None)
    if info.compress_type == 99:
        for pwd in passwords:
            try:
                with tempfile.TemporaryDirectory(prefix="og_cue_aes_") as td:
                    out_dir = Path(td)
                    archive_extract.extract_zip_safely(
                        Path(zf.filename),
                        out_dir,
                        password=pwd,
                        max_files=64,
                        max_total_bytes=64 * 1024 * 1024,
                    )
                    target = out_dir / Path(info.filename).name
                    if target.is_file():
                        with open(target, "rb") as fh:
                            return fh.read(cap)
                    for cand in out_dir.rglob("*"):
                        if cand.is_file() and cand.name.casefold() == Path(info.filename).name.casefold():
                            with open(cand, "rb") as fh:
                                return fh.read(cap)
            except ValueError as exc:
                if "密码" in str(exc) or "HMAC" in str(exc) or "加密" in str(exc):
                    continue
                raise
        raise ArchiveParseError(
            "wrong_password",
            "压缩包解压密码错误或需要密码，无法读取内部音轨",
            action_hint="请核对专辑解压密码后点击「重试解析」",
        )
    for pwd in passwords:
        try:
            return _bounded_open_read(pwd.encode("utf-8"))
        except (RuntimeError, zipfile.BadZipFile):
            continue
    raise ArchiveParseError(
        "wrong_password",
        "压缩包解压密码错误或需要密码，无法读取内部音轨",
        action_hint="请核对专辑解压密码后点击「重试解析」",
    )


def inspect_local_archive_or_cue(
    source_path: Path | str,
    *,
    passwords: Iterable[str] = (),
    stop=None,
) -> dict[str, object]:
    """Inspect a local ``.cue`` sheet, split archive, ZIP archive, or folder with strict failure diagnostics."""
    _check_stop(stop)
    path = Path(source_path)
    if not path.exists():
        raise ArchiveParseError("parse_failed", f"找不到待解析的文件或目录：{path.name}")

    # 1) Direct .cue file
    if path.is_file() and path.suffix.lower() == ".cue":
        raw = path.read_bytes()[: 2 * 1024 * 1024]
        return parse_virtual_cue_tracks(raw, cue_path=path)

    # 2) Directory containing split archives or CUE sheets
    if path.is_dir():
        split_grp = archive_extract.detect_split_archive_group(path)
        if split_grp is not None and split_grp.missing_volumes:
            raise ArchiveParseError(
                "missing_split_volume",
                f"分卷压缩包不完整，缺失分卷：{', '.join(split_grp.missing_volumes)}",
                action_hint="请补齐缺失分卷后点击「重试解析」",
                missing_volumes=split_grp.missing_volumes,
            )
        cue_files = sorted((p for p in path.rglob("*.cue") if p.is_file()), key=lambda p: str(p).casefold())
        if cue_files:
            return inspect_local_archive_or_cue(cue_files[0], passwords=passwords, stop=stop)
        audios = _scan_extracted_audio(path)
        if audios:
            first_info = probe_audio_header_info(audios[0])
            return {
                "kind": "directory",
                "encoding": "",
                "audio_path": str(audios[0]),
                "codec": str(first_info.get("codec") or _normalize_audio_codec_from_ext(audios[0].name)),
                "sample_rate": int(first_info.get("sample_rate") or 0),
                "bit_depth": int(first_info.get("bit_depth") or 0),
                "tracks": [
                    {
                        "index": i + 1,
                        "title": p.stem,
                        "name": p.name,
                        "ext": _ext_of(p.name),
                        "local_path": str(p),
                        "duration_sec": int(round(probe_audio_duration_ms(p) / 1000.0)),
                    }
                    for i, p in enumerate(audios)
                ],
            }
        raise ArchiveParseError("parse_failed", "目录中未找到可解析的 CUE 分轨或音频文件")

    # 3) Split archive continuity check BEFORE extraction/inspection
    split_grp = archive_extract.detect_split_archive_group(path)
    if split_grp is not None and split_grp.missing_volumes:
        raise ArchiveParseError(
            "missing_split_volume",
            f"分卷压缩包不完整，缺失分卷：{', '.join(split_grp.missing_volumes)}",
            action_hint="请补齐缺失分卷后点击「重试解析」",
            missing_volumes=split_grp.missing_volumes,
        )

    # 4) ZIP archive inspection (password validation + embedded UTF-8/GB18030/Shift-JIS CUE parse)
    cand_pwds: list[str] = []
    for raw_p in (*passwords, text_unpack_pwd(path.name)):
        val = str(raw_p or "").strip()
        if val and val not in cand_pwds:
            cand_pwds.append(val)
    if not passwords:
        for default_p in _DEFAULT_UNPACK_PASSWORDS:
            if default_p not in cand_pwds:
                cand_pwds.append(default_p)

    if path.suffix.lower() == ".zip":
        try:
            zf = zipfile.ZipFile(path, "r")
        except (zipfile.BadZipFile, OSError) as exc:
            raise ArchiveParseError("corrupt_archive", f"ZIP 压缩包无法读取或已损坏：{exc}") from exc
        with zf:
            infos = [info for info in zf.infolist() if not info.is_dir()]
            if not infos:
                raise ArchiveParseError("corrupt_archive", "ZIP 压缩包内无任何有效文件")
            cue_infos = [i for i in infos if i.filename.lower().endswith(".cue")]
            audio_infos = [i for i in infos if _ext_of(i.filename) in ALL_AUDIO_EXTS]

            # Validate password on encrypted entries (prefer CUE or smallest audio entry)
            probe_info = cue_infos[0] if cue_infos else (audio_infos[0] if audio_infos else infos[0])
            if probe_info.flag_bits & 0x1:
                _read_zip_member_bytes(zf, probe_info, cand_pwds)

            if cue_infos:
                cue_raw = _read_zip_member_bytes(zf, cue_infos[0], cand_pwds)
                probed_zip_ms: int | None = None
                zip_audio_info: dict[str, object] = {}
                if audio_infos:
                    primary_audio = audio_infos[0]
                    zip_audio_info = _probe_audio_bytes_info(b"", ext_hint=_ext_of(primary_audio.filename))
                    if not (primary_audio.flag_bits & 0x1):
                        try:
                            with zf.open(primary_audio, "r") as afh:
                                zip_audio_info = _probe_audio_bytes_info(
                                    afh.read(16384),
                                    ext_hint=_ext_of(primary_audio.filename),
                                )
                                dur_cand = int(zip_audio_info.get("duration_ms") or 0)
                                if len(audio_infos) == 1 and dur_cand > 0:
                                    probed_zip_ms = dur_cand
                        except (OSError, RuntimeError, zipfile.BadZipFile):
                            probed_zip_ms = None
                parsed_cue = parse_virtual_cue_tracks(cue_raw, total_duration_ms=probed_zip_ms)
                parsed_cue["kind"] = "zip_cue"
                parsed_cue["archive_path"] = str(path)
                if zip_audio_info.get("codec"):
                    parsed_cue["codec"] = str(zip_audio_info["codec"])
                if int(zip_audio_info.get("sample_rate") or 0) > 0:
                    parsed_cue["sample_rate"] = int(zip_audio_info["sample_rate"])
                if int(zip_audio_info.get("bit_depth") or 0) > 0:
                    parsed_cue["bit_depth"] = int(zip_audio_info["bit_depth"])
                return parsed_cue

            if audio_infos:
                audio_infos.sort(key=lambda i: _natural_key(i.filename))
                first_ai = audio_infos[0]
                zip_audio_info = _probe_audio_bytes_info(b"", ext_hint=_ext_of(first_ai.filename))
                if not (first_ai.flag_bits & 0x1):
                    try:
                        with zf.open(first_ai, "r") as afh:
                            zip_audio_info = _probe_audio_bytes_info(
                                afh.read(16384),
                                ext_hint=_ext_of(first_ai.filename),
                            )
                    except (OSError, RuntimeError, zipfile.BadZipFile):
                        pass
                return {
                    "kind": "zip_audio",
                    "encoding": "",
                    "archive_path": str(path),
                    "codec": str(zip_audio_info.get("codec") or _normalize_audio_codec_from_ext(first_ai.filename)),
                    "sample_rate": int(zip_audio_info.get("sample_rate") or 0),
                    "bit_depth": int(zip_audio_info.get("bit_depth") or 0),
                    "tracks": [
                        {
                            "index": idx + 1,
                            "title": Path(info.filename).stem,
                            "name": Path(info.filename).name,
                            "ext": _ext_of(info.filename),
                            "size": int(info.file_size),
                            "duration_sec": 0,
                        }
                        for idx, info in enumerate(audio_infos)
                    ],
                }
            raise ArchiveParseError("corrupt_archive", "ZIP 压缩包中未发现可播放的音频或 CUE 分轨表")

    raise ArchiveParseError("parse_failed", f"暂不支持直接解析此文件类型：{path.suffix or path.name}")


def _norm_temp_path(path: Path | str) -> Path:
    try:
        return Path(path).resolve()
    except OSError:
        return Path(path).absolute()


@contextmanager
def _track_active_temp(path: Path | str):
    """Register an in-flight temp slice/archive path so LRU pruning never deletes it mid-write."""
    norm = _norm_temp_path(path)
    with _CACHE_LOCK:
        _ACTIVE_TEMP_PATHS.add(norm)
    try:
        yield norm
    finally:
        with _CACHE_LOCK:
            _ACTIVE_TEMP_PATHS.discard(norm)


def default_hires_cache_dir() -> Path:
    """Return %LOCALAPPDATA%\\Temp\\og\\hires_cache\\ (created lazily on write)."""
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / "Temp" / "og" / "hires_cache"
    return Path(tempfile.gettempdir()) / "og" / "hires_cache"


def _natural_key(text: str) -> list[object]:
    return [int(part) if part.isdigit() else part.lower() for part in _NAT_SPLIT_RE.split(str(text or ""))]


def _ext_of(name: str) -> str:
    return Path(str(name or "")).suffix.lower().lstrip(".")


def _audio_quality_rank(ext: str) -> int:
    order = {
        "dsf": 100,
        "dff": 99,
        "flac": 95,
        "wav": 94,
        "aiff": 92,
        "aif": 91,
        "alac": 90,
        "wv": 89,
        "ape": 88,
        "tta": 87,
        "tak": 86,
        "m4a": 50,
        "opus": 45,
        "ogg": 42,
        "aac": 40,
        "mp3": 35,
    }
    return order.get(_extract_ext(ext), 0)


def _quality_for_ext(ext: str, *, fallback: AudioQuality | None = None) -> AudioQuality:
    clean = _extract_ext(ext)
    if fallback is not None:
        return fallback
    lossless = clean in LOSSLESS_AUDIO_EXTS
    codec = _normalize_audio_codec_from_ext(clean) or "flac"
    label = f"{codec.upper()} 无损原盘" if lossless else f"{codec.upper()} 音频"
    return AudioQuality(
        codec=codec,
        container=clean or codec,
        lossless=lossless,
        label=label,
        verified=False,
    )


def _safe_cookie_spec(settings, platform: str):
    if settings is None:
        return None
    fn = getattr(settings, "cookie_spec", None)
    if callable(fn):
        try:
            return fn(platform)
        except Exception:  # noqa: BLE001
            return None
    return None


def _safe_proxy_for(settings, platform: str) -> str | None:
    if settings is None:
        return None
    fn = getattr(settings, "proxy_for", None)
    if callable(fn):
        try:
            return fn(platform)
        except Exception:  # noqa: BLE001
            return None
    return None


def _candidate_proxies_for(settings, platform: str) -> list[str | None]:
    """Return ordered proxy candidates; domestic netdisks prefer direct first under 'global' policy."""
    plat = str(platform or "").strip().lower()
    configured = _safe_proxy_for(settings, plat)
    policy_map = getattr(settings, "proxy_policy", None) if settings is not None else None
    policy = str(policy_map.get(plat, "global") if isinstance(policy_map, dict) else "global").strip().lower()
    if policy == "direct":
        return [None]
    if policy == "custom":
        return [configured, None] if configured else [None]
    if plat in _DOMESTIC_NETDISK_PLATFORMS:
        return [None, configured] if configured else [None]
    return [configured]


def _make_http_session(proxy: str | None = None) -> requests.Session:
    """Build an isolated requests.Session with trust_env=False (never leaks to system proxy)."""
    sess = requests.Session()
    sess.trust_env = False
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    return sess


def _fmt_speed(bps: float) -> str:
    val = max(0.0, float(bps or 0.0))
    if val >= 1024.0 * 1024.0:
        return f"{val / (1024.0 * 1024.0):.1f} MB/s"
    if val >= 1024.0:
        return f"{val / 1024.0:.0f} KB/s"
    return f"{val:.0f} B/s"


def _emit_status(on_status: Callable[[str], None] | None, message: str) -> None:
    if not callable(on_status) or not message:
        return
    try:
        on_status(message)
    except Exception:  # noqa: BLE001
        pass


def has_netdisk_auth(settings, platform: str) -> bool:
    """Return True if *platform* has a configured cookie login or saved token login."""
    plat = str(platform or "").strip().lower()
    if not plat:
        return False
    if _safe_cookie_spec(settings, plat) is not None:
        return True
    try:
        from . import cookies as _ck

        if _ck.has_token_login(plat):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _rank_mirrors(
    mirrors: Iterable[HiResNetdiskMirror],
    *,
    preferred_platforms: Iterable[str] = (),
    settings=None,
) -> list[HiResNetdiskMirror]:
    pref = [str(p).strip().lower() for p in preferred_platforms if str(p).strip()]
    pref_idx = {p: i for i, p in enumerate(pref)}
    default_idx = {p: i for i, p in enumerate(DEFAULT_PLATFORM_ORDER)}

    def _score(m: HiResNetdiskMirror) -> tuple[int, int, int, int]:
        plat = m.platform.lower()
        # 1. Explicit caller preference
        p_rank = pref_idx.get(plat, 999)
        # 2. Logged-in netdisk in settings (0 = has cookie/token, 1 = login-free, 2 = needs login)
        has_auth = has_netdisk_auth(settings, plat)
        if has_auth:
            auth_rank = 0
        elif plat in LOGIN_FREE_PLATFORMS:
            auth_rank = 1
        else:
            auth_rank = 2
        # 3. Built-in platform preference order
        d_rank = default_idx.get(plat, 999)
        # 4. Prefer mirrors that already carry an access_code when available
        code_rank = 0 if m.access_code else 1
        return (p_rank, auth_rank, d_rank, code_rank)

    return sorted(mirrors, key=_score)


def prepare_auto_download(
    detail: HiResAlbumDetail,
    *,
    preferred_platforms: Iterable[str] = (),
    settings=None,
) -> dict[str, object]:
    """Pick the best netdisk mirror and construct a ready-to-queue admit_line with access & unpack codes."""
    if not isinstance(detail, HiResAlbumDetail):
        raise ValueError("detail 必须为 HiResAlbumDetail 实例")
    ranked = _rank_mirrors(detail.mirrors, preferred_platforms=preferred_platforms, settings=settings)
    if not ranked:
        raise ValueError("该专辑暂无可用的网盘原盘下载镜像")

    mirror = ranked[0]
    access_code = str(mirror.access_code or "").strip() or pwd_from_query(mirror.url)
    unzip_password = str(mirror.unzip_password or "").strip()

    parts = [mirror.url.strip()]
    if access_code:
        parts.append(f"提取码：{access_code}")
    if unzip_password:
        parts.append(f"解压密码：{unzip_password}")
    admit_line = " ".join(parts)

    return {
        "ok": True,
        "admit_line": admit_line,
        "access_code": access_code,
        "unzip_password": unzip_password,
        "auto_unpack_password": unzip_password,
        "platform": mirror.platform,
        "platform_label": mirror.platform_label,
        "url": mirror.url,
        "title": detail.title,
        "spec_badge": detail.spec_badge,
        "mirror": mirror,
    }


def _decode_zip_filename(raw_name: bytes, flags: int) -> str:
    if flags & 0x800:
        return raw_name.decode("utf-8", "replace")
    try:
        return raw_name.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return raw_name.decode("gb18030")
    except UnicodeDecodeError:
        return raw_name.decode("cp437", "replace")


def _parse_central_directory(cd_bytes: bytes, *, cd_offset: int = 0) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    all_offsets: list[int] = []
    pos = 0
    total = len(cd_bytes)
    while pos + 46 <= total:
        if cd_bytes[pos : pos + 4] != _CDFH_SIG:
            break
        entry_start = pos
        (
            _ver_made,
            _ver_need,
            flags,
            method,
            _mtime,
            _mdate,
            _crc32,
            comp_size,
            uncomp_size,
            name_len,
            extra_len,
            comment_len,
            _disk_no,
            _int_attr,
            _ext_attr,
            rel_off,
        ) = struct.unpack_from("<HHHHHHIIIHHHHHII", cd_bytes, pos + 4)
        name_start = pos + 46
        name_end = name_start + name_len
        entry_end = name_end + extra_len + comment_len
        if name_end > total or entry_end > total:
            break
        raw_name = cd_bytes[name_start:name_end]
        raw_cdfh = cd_bytes[entry_start:entry_end]
        name = _decode_zip_filename(raw_name, flags)
        pos = entry_end
        rel_off_i = int(rel_off)
        if rel_off_i != 0xFFFFFFFF:
            all_offsets.append(rel_off_i)
        if not name or name.endswith("/"):
            continue
        basename = Path(name).name
        ext = _ext_of(basename)
        entries.append(
            {
                "name": name,
                "basename": basename,
                "ext": ext,
                "mime": mime_type_for_audio_ext(ext) if ext in ALL_AUDIO_EXTS else "",
                "size": int(uncomp_size),
                "compressed_size": int(comp_size),
                "encrypted": bool(flags & 0x1),
                "is_audio": ext in ALL_AUDIO_EXTS,
                "is_lossless": ext in LOSSLESS_AUDIO_EXTS,
                "method": int(method),
                "flags": int(flags),
                "local_header_offset": rel_off_i,
                "end_offset": 0,
                "raw_cdfh": raw_cdfh,
            }
        )
    uniq_offsets = sorted(set(all_offsets))
    for entry in entries:
        start = int(entry["local_header_offset"])
        if start == 0xFFFFFFFF:
            continue
        next_off = 0
        for cand in uniq_offsets:
            if cand > start:
                next_off = cand
                break
        if next_off == 0 and cd_offset > start:
            next_off = int(cd_offset)
        entry["end_offset"] = next_off
    entries.sort(key=lambda e: (not e["is_lossless"], not e["is_audio"], _natural_key(str(e["name"]))))
    return entries


def _default_range_get(
    url: str,
    range_header: str,
    headers: dict[str, str],
    *,
    timeout: float = 10.0,
    proxy: str | None = None,
    stop=None,
    max_bytes: int = _MAX_CD_BYTES,
    use_chunk_cache: bool = True,
    chunk_buffer: BoundedChunkBuffer | None = None,
    provider: str = "",
) -> tuple[bytes, dict[str, str]]:
    req_headers = dict(headers)
    req_headers["Range"] = range_header
    read_to = max(2.0, min(float(timeout or 10.0), 10.0))
    deadline = time.monotonic() + max(4.0, min(read_to + 4.0, 14.0))
    cap = max(1024, int(max_bytes or _MAX_CD_BYTES))
    detected_prov = _detect_netdisk_provider([url], provider=provider)
    buf_cache = chunk_buffer if chunk_buffer is not None else _CHUNK_BUFFER_CACHE
    cache_key = ""
    if use_chunk_cache and buf_cache.max_bytes > 0:
        auth_sig = f"{req_headers.get('Cookie', '')}|{req_headers.get('Authorization', '')}"
        cache_key = hashlib.sha256(f"{url}|{range_header}|{proxy or ''}|{auth_sig}".encode("utf-8", "ignore")).hexdigest()
        cached = buf_cache.get(cache_key)
        if cached is not None:
            c_bytes, c_hdrs = cached
            if len(c_bytes) <= cap:
                return c_bytes, c_hdrs
    if detected_prov:
        cooled, rem = is_netdisk_provider_cooled_down(detected_prov)
        if cooled:
            raise NetdiskRateLimitError(
                detected_prov,
                rem,
                cooldown_s=_get_netdisk_cooldown_duration(detected_prov),
                reason=get_netdisk_cooldown_reason(detected_prov),
            )
    sess = _make_http_session(proxy)
    try:
        with sess.get(url, headers=req_headers, stream=True, timeout=(5.0, read_to)) as resp:
            if resp.status_code not in (200, 206):
                err_sample = _read_error_sample(resp, 4096)
                rl_hit, rl_reason = detect_netdisk_rate_limit(
                    status_code=resp.status_code,
                    body=err_sample,
                )
                if rl_hit:
                    if detected_prov:
                        trip_netdisk_provider_cooldown(
                            detected_prov,
                            NETDISK_COOLDOWN_DEFAULT_S,
                            reason=rl_reason,
                        )
                    raise NetdiskRateLimitError(
                        detected_prov or "netdisk",
                        NETDISK_COOLDOWN_DEFAULT_S,
                        cooldown_s=NETDISK_COOLDOWN_DEFAULT_S,
                        reason=rl_reason,
                        status_code=resp.status_code,
                    )
                raise RuntimeError(f"HTTP {resp.status_code} while reading remote ZIP range")
            norm_hdrs = {k.lower(): v for k, v in resp.headers.items()}
            if resp.status_code == 200:
                try:
                    cl = int(norm_hdrs.get("content-length") or 0)
                except ValueError:
                    cl = 0
                if cl > cap:
                    raise ValueError("上游服务器忽略 Range 且返回整包体积过大")
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=64 * 1024):
                _check_stop(stop)
                if time.monotonic() > deadline:
                    raise TimeoutError("读取远程 ZIP 索引超时")
                if not chunk:
                    continue
                if len(buf) + len(chunk) > cap:
                    buf.clear()
                    raise ValueError("远程 ZIP Range 响应体积超过安全上限")
                buf.extend(chunk)
            payload = bytes(buf)
            buf.clear()
            if detected_prov and _looks_like_text_error_payload(payload):
                rl_hit, rl_reason = detect_netdisk_rate_limit(body=payload)
                if rl_hit:
                    trip_netdisk_provider_cooldown(
                        detected_prov,
                        NETDISK_COOLDOWN_DEFAULT_S,
                        reason=rl_reason,
                    )
                    raise NetdiskRateLimitError(
                        detected_prov,
                        NETDISK_COOLDOWN_DEFAULT_S,
                        cooldown_s=NETDISK_COOLDOWN_DEFAULT_S,
                        reason=rl_reason,
                        status_code=resp.status_code,
                    )
            if cache_key and resp.status_code == 206 and payload:
                buf_cache.put(cache_key, payload, norm_hdrs)
            return payload, norm_hdrs
    finally:
        sess.close()


def _call_range_get(
    http_range_get: Callable | None,
    url: str,
    range_header: str,
    headers: dict[str, str],
    *,
    timeout: float = 10.0,
    proxy: str | None = None,
    stop=None,
    max_bytes: int = _MAX_CD_BYTES,
    provider: str = "",
) -> tuple[bytes, dict[str, str]]:
    if http_range_get is None:
        return _default_range_get(
            url,
            range_header,
            headers,
            timeout=timeout,
            proxy=proxy,
            stop=stop,
            max_bytes=max_bytes,
            provider=provider,
        )
    detected_prov = _detect_netdisk_provider([url], provider=provider)
    if detected_prov:
        cooled, rem = is_netdisk_provider_cooled_down(detected_prov)
        if cooled:
            raise NetdiskRateLimitError(
                detected_prov,
                rem,
                cooldown_s=_get_netdisk_cooldown_duration(detected_prov),
                reason=get_netdisk_cooldown_reason(detected_prov),
            )
    try:
        res = http_range_get(url, range_header, headers)
    except NetdiskRateLimitError:
        raise
    except Exception as exc:
        rl_hit, rl_reason = detect_netdisk_rate_limit(exc=exc)
        if rl_hit and detected_prov:
            trip_netdisk_provider_cooldown(detected_prov, NETDISK_COOLDOWN_DEFAULT_S, reason=rl_reason)
            raise NetdiskRateLimitError(
                detected_prov,
                NETDISK_COOLDOWN_DEFAULT_S,
                cooldown_s=NETDISK_COOLDOWN_DEFAULT_S,
                reason=rl_reason,
            ) from exc
        raise
    if isinstance(res, tuple) and len(res) == 2:
        data, resp_headers = res
        norm_headers = {str(k).lower(): str(v) for k, v in (resp_headers or {}).items()}
        payload = bytes(data)
    else:
        payload, norm_headers = bytes(res), {}
    if detected_prov and _looks_like_text_error_payload(payload):
        rl_hit, rl_reason = detect_netdisk_rate_limit(body=payload)
        if rl_hit:
            trip_netdisk_provider_cooldown(detected_prov, NETDISK_COOLDOWN_DEFAULT_S, reason=rl_reason)
            raise NetdiskRateLimitError(
                detected_prov,
                NETDISK_COOLDOWN_DEFAULT_S,
                cooldown_s=NETDISK_COOLDOWN_DEFAULT_S,
                reason=rl_reason,
            )
    return payload, norm_headers


def inspect_remote_zip_tracks(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    http_range_get: Callable | None = None,
    timeout: float = 10.0,
    proxy: str | None = None,
    file_size: int = 0,
    stop=None,
    provider: str = "",
) -> list[dict[str, object]]:
    """Inspect a remote .zip archive's contents via HTTP Range tail without full download."""
    req_headers = dict(headers or {})
    known_size = max(0, int(file_size or 0))
    if known_size > 0:
        req_start = max(0, known_size - _MAX_EOCD_TAIL)
        primary_range = f"bytes={req_start}-{known_size - 1}"
        try:
            tail, resp_headers = _call_range_get(
                http_range_get,
                url,
                primary_range,
                req_headers,
                timeout=timeout,
                proxy=proxy,
                stop=stop,
                provider=provider,
            )
        except NetdiskRateLimitError:
            raise
        except (RuntimeError, requests.RequestException):
            tail, resp_headers = _call_range_get(
                http_range_get,
                url,
                f"bytes=-{_MAX_EOCD_TAIL}",
                req_headers,
                timeout=timeout,
                proxy=proxy,
                stop=stop,
                provider=provider,
            )
    else:
        tail, resp_headers = _call_range_get(
            http_range_get,
            url,
            f"bytes=-{_MAX_EOCD_TAIL}",
            req_headers,
            timeout=timeout,
            proxy=proxy,
            stop=stop,
            provider=provider,
        )
    eocd_pos = tail.rfind(_EOCD_SIG)
    if eocd_pos < 0 or eocd_pos + 22 > len(tail):
        return []

    _disk, _cd_disk, _entries_disk, _entries_total, cd_size, cd_offset, _comment_len = struct.unpack_from(
        "<HHHHIIH", tail, eocd_pos + 4
    )
    if cd_size == 0 or cd_size > _MAX_CD_BYTES:
        return []

    # Determine where `tail` starts in the remote file
    tail_start: int | None = None
    content_range = resp_headers.get("content-range", "")
    m_cr = _CONTENT_RANGE_RE.search(content_range)
    if m_cr:
        tail_start = int(m_cr.group(1))
    elif known_size > 0 and len(tail) <= known_size:
        tail_start = known_size - len(tail)
    elif cd_offset + cd_size <= eocd_pos:
        # Whole archive fit inside the single tail buffer
        tail_start = 0

    if tail_start is not None and cd_offset >= tail_start and (cd_offset - tail_start + cd_size) <= len(tail):
        rel = cd_offset - tail_start
        return _parse_central_directory(tail[rel : rel + cd_size], cd_offset=cd_offset)

    # Fetch the exact Central Directory byte range in a second small request
    cd_bytes, _ = _call_range_get(
        http_range_get,
        url,
        f"bytes={cd_offset}-{cd_offset + cd_size - 1}",
        req_headers,
        timeout=timeout,
        proxy=proxy,
        stop=stop,
        max_bytes=max(_MAX_CD_BYTES, cd_size + 1024),
        provider=provider,
    )
    return _parse_central_directory(cd_bytes, cd_offset=cd_offset)


def _check_stop(stop) -> None:
    if stop is not None and (stop() if callable(stop) else stop.is_set()):
        raise RuntimeError("已取消音频流解析")


def _scan_extracted_audio(root: Path) -> list[Path]:
    found: list[Path] = []
    if not root.is_dir():
        return found
    for entry in root.rglob("*"):
        if not entry.is_file():
            continue
        if _ext_of(entry.name) in ALL_AUDIO_EXTS:
            found.append(entry)
    found.sort(key=lambda p: (_ext_of(p.name) not in LOSSLESS_AUDIO_EXTS, _natural_key(str(p.relative_to(root)))))
    return found


def _normalize_track_key(text: str) -> str:
    """Normalize track titles/filenames so punctuation differences like '23:59' vs '23_59' match."""
    cleaned = _LEADING_TRACK_NO_RE.sub("", str(text or "").strip())
    return _NON_WORD_RE.sub("", cleaned).casefold()


def _candidate_passwords(unzip_password: str = "", filename: str = "") -> tuple[str, ...]:
    out: list[str] = []
    for raw in (unzip_password, text_unpack_pwd(filename), *_DEFAULT_UNPACK_PASSWORDS):
        val = str(raw or "").strip()
        if val and val not in out:
            out.append(val)
    return tuple(out)


def _stable_cache_key(url: str, filename: str, cache_identity: str = "") -> str:
    if cache_identity and str(cache_identity).strip():
        ident = str(cache_identity).strip()
    else:
        sp = urlsplit(str(url or ""))
        ident = f"{(sp.hostname or '').lower()}{sp.path}|{filename}"
    return hashlib.sha256(ident.encode("utf-8", "ignore")).hexdigest()[:16]


def _detail_track_title(detail, track_index: int) -> str:
    tracks = getattr(detail, "tracks", None) or ()
    if 0 <= track_index < len(tracks):
        return str(getattr(tracks[track_index], "title", "") or "").strip()
    return ""


def _title_matches(want_raw: str, candidate_stem: str) -> bool:
    if not want_raw:
        return False
    low_want = want_raw.strip().casefold()
    low_stem = candidate_stem.strip().casefold()
    if low_want and low_want in low_stem:
        return True
    nw = _normalize_track_key(want_raw)
    ns = _normalize_track_key(candidate_stem)
    if len(nw) >= 3 and len(ns) >= 3 and (nw == ns or nw in ns or ns in nw):
        return True
    return False


def _select_zip_audio_entry(
    zip_tracks: list[dict[str, object]],
    detail,
    track_index: int,
) -> tuple[int, dict[str, object]]:
    audio_entries = [e for e in zip_tracks if e.get("is_audio")]
    if not audio_entries:
        raise ValueError("压缩包中央目录中未发现可播放音频条目")
    lossless = [e for e in audio_entries if e.get("is_lossless")]
    pool = list(lossless if lossless else audio_entries)
    pool.sort(
        key=lambda e: (
            _natural_key(str(e.get("name") or "")),
            -_audio_quality_rank(str(e.get("ext") or "")),
            -int(e.get("size") or 0),
        )
    )
    want_title = _detail_track_title(detail, track_index)
    if want_title:
        for idx, entry in enumerate(pool):
            stem = Path(str(entry.get("basename") or entry.get("name") or "")).stem
            if _title_matches(want_title, stem):
                return idx, entry
    idx = min(max(0, int(track_index)), len(pool) - 1)
    return idx, pool[idx]


def _select_extracted_path(paths: list[Path], detail, track_index: int, *, want_basename: str = "") -> tuple[int, Path]:
    if want_basename:
        wb = want_basename.casefold()
        for idx, p in enumerate(paths):
            if p.name.casefold() == wb:
                return idx, p
    want_title = _detail_track_title(detail, track_index)
    if want_title:
        for idx, p in enumerate(paths):
            if _title_matches(want_title, p.stem):
                return idx, p
    idx = min(max(0, int(track_index)), len(paths) - 1)
    return idx, paths[idx]


def prune_hires_rolling_cache(
    base_dir: Path | None = None,
    *,
    keep_paths: Iterable[Path | str] = (),
    max_bytes: int = MAX_ROLLING_CACHE_BYTES,
    max_tracks: int = MAX_ROLLING_CACHE_TRACKS,
    prune_stale_temps_after_s: float = 600.0,
) -> int:
    """Enforce bounded LRU rolling disk cache for unpacked Hi-Res tracks (protects active temp writes)."""
    root = Path(base_dir) if base_dir is not None else default_hires_cache_dir()
    if not root.is_dir():
        return 0
    keep: set[Path] = set()
    for kp in keep_paths:
        if not kp:
            continue
        try:
            keep.add(Path(kp).resolve())
        except OSError:
            continue

    now = time.time()
    stale_cutoff = float(prune_stale_temps_after_s)
    removed = 0

    with _CACHE_LOCK:
        active_temps = set(_ACTIVE_TEMP_PATHS)
        active_dirs: set[Path] = set()
        for ap in active_temps:
            active_dirs.add(ap.parent)
            active_dirs.update(ap.parents)

        audio_items: list[tuple[float, int, Path]] = []
        try:
            for entry in list(root.rglob("*")):
                if not entry.is_file():
                    continue
                name_low = entry.name.lower()
                if name_low.endswith((".slice.zip", ".tmp", ".part")):
                    resolved_tmp = _norm_temp_path(entry)
                    if resolved_tmp in active_temps or resolved_tmp in keep:
                        continue
                    try:
                        age = now - float(entry.stat().st_mtime)
                    except OSError:
                        continue
                    if stale_cutoff <= 0.0 or age >= stale_cutoff:
                        try:
                            entry.unlink(missing_ok=True)
                            removed += 1
                        except OSError:
                            pass
                    continue
                if _ext_of(entry.name) in ALL_AUDIO_EXTS:
                    try:
                        st = entry.stat()
                        audio_items.append((float(st.st_mtime), int(st.st_size), entry))
                    except OSError:
                        continue
        except OSError:
            return removed

        # Account for pinned tracks FIRST so unpinned tracks cannot consume budget ahead of pinned ones,
        # then newest-first among unpinned tracks so oldest unpinned tracks get evicted first.
        def _sort_key(row: tuple[float, int, Path]) -> tuple[bool, float]:
            try:
                res = row[2].resolve()
            except OSError:
                res = row[2]
            return (res in keep, row[0])

        audio_items.sort(key=_sort_key, reverse=True)
        kept_count = 0
        kept_bytes = 0
        for _mtime, size, path in audio_items:
            try:
                resolved = path.resolve()
            except OSError:
                resolved = path
            is_pinned = resolved in keep
            over_tracks = max_tracks >= 0 and kept_count >= max_tracks
            over_bytes = max_bytes >= 0 and (kept_bytes + size) > max_bytes
            if not is_pinned and (over_tracks or over_bytes):
                try:
                    path.unlink(missing_ok=True)
                    try:
                        _complete_marker_path(path).unlink(missing_ok=True)
                    except OSError:
                        pass
                    removed += 1
                    continue
                except OSError:
                    pass
            kept_count += 1
            kept_bytes += size

        # Reclaim empty nested cache folders without deleting root itself or active worker dirs
        try:
            dirs = sorted(
                (p for p in root.rglob("*") if p.is_dir()),
                key=lambda p: len(p.parts),
                reverse=True,
            )
            for d in dirs:
                try:
                    d_res = d.resolve()
                except OSError:
                    d_res = d
                if d_res in active_dirs:
                    continue
                try:
                    if not any(d.iterdir()):
                        d.rmdir()
                except OSError:
                    pass
        except OSError:
            pass
    return removed


def _save_zip_manifest(job_dir: Path, zip_tracks: list[dict[str, object]]) -> None:
    try:
        audio_names = [
            {
                "name": str(e.get("name") or ""),
                "basename": str(e.get("basename") or ""),
                "ext": str(e.get("ext") or ""),
                "size": int(e.get("size") or 0),
                "is_audio": bool(e.get("is_audio")),
                "is_lossless": bool(e.get("is_lossless")),
            }
            for e in zip_tracks
            if e.get("is_audio")
        ]
        if audio_names:
            _atomic_write_json(
                job_dir / "tracks_manifest.json",
                audio_names,
                validate=lambda d: isinstance(d, list) and bool(d),
                temp_prefix="tracks_manifest",
            )
    except (OSError, ValueError) as exc:
        _log.warning("Failed to persist tracks_manifest.json in %s: %s", job_dir, exc)


def _load_zip_manifest(job_dir: Path) -> list[dict[str, object]] | None:
    """Load validated tracks_manifest.json; quarantine corrupt files cleanly."""
    manifest_path = job_dir / "tracks_manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        raw = manifest_path.read_bytes()
        if not raw or not raw.strip(b"\x00 \t\r\n"):
            _quarantine_corrupt_cache_file(manifest_path, "empty or zero-filled manifest")
            return None
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, list) or not data:
            _quarantine_corrupt_cache_file(manifest_path, "non-list or empty manifest")
            return None
        valid_rows: list[dict[str, object]] = []
        for row in data:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()
            basename = str(row.get("basename") or Path(name).name).strip()
            if not name or not basename:
                continue
            valid_rows.append(row)
        if not valid_rows:
            _quarantine_corrupt_cache_file(manifest_path, "manifest missing valid track entries")
            return None
        return valid_rows
    except (ValueError, TypeError) as exc:
        _quarantine_corrupt_cache_file(manifest_path, f"invalid manifest JSON: {exc}")
        return None
    except OSError as exc:
        _log.debug("Could not read tracks_manifest.json: %s", exc)
        return None


def _save_zip_cd_cache(
    job_dir: Path,
    filename: str,
    file_size: int,
    zip_tracks: list[dict[str, object]],
) -> None:
    """Persist parsed remote ZIP central-directory entries so tracks 2..N skip Range EOCD+CD roundtrips."""
    if not zip_tracks:
        return
    try:
        job_dir.mkdir(parents=True, exist_ok=True)
        encoded: list[dict[str, object]] = []
        for entry in zip_tracks:
            raw_cdfh = entry.get("raw_cdfh")
            if not isinstance(raw_cdfh, (bytes, bytearray)) or len(raw_cdfh) < 46:
                continue
            item = {k: v for k, v in entry.items() if k != "raw_cdfh"}
            item["raw_cdfh_b64"] = base64.b64encode(bytes(raw_cdfh)).decode("ascii")
            encoded.append(item)
        if not encoded:
            return
        payload = {
            "schema": 1,
            "filename": str(filename or ""),
            "file_size": int(file_size or 0),
            "entries": encoded,
        }
        _atomic_write_json(
            job_dir / "zip_cd_cache.json",
            payload,
            validate=lambda d: isinstance(d, dict) and d.get("schema") == 1 and isinstance(d.get("entries"), list) and bool(d["entries"]),
            temp_prefix="zip_cd_cache",
        )
    except (OSError, ValueError) as exc:
        _log.warning("Failed to persist zip_cd_cache.json in %s: %s", job_dir, exc)


def _load_zip_cd_cache(job_dir: Path, filename: str, file_size: int) -> list[dict[str, object]] | None:
    """Load cached remote ZIP central-directory entries matching ``filename`` and ``file_size``."""
    cache_path = job_dir / "zip_cd_cache.json"
    if not cache_path.is_file():
        return None
    try:
        raw = cache_path.read_bytes()
        if not raw or not raw.strip(b"\x00 \t\r\n"):
            _quarantine_corrupt_cache_file(cache_path, "empty or zero-filled CD cache")
            return None
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("schema") != 1:
            _quarantine_corrupt_cache_file(cache_path, "invalid CD cache schema")
            return None
        raw_entries = data.get("entries")
        if not isinstance(raw_entries, list) or not raw_entries:
            _quarantine_corrupt_cache_file(cache_path, "empty CD cache entries")
            return None
        out: list[dict[str, object]] = []
        for row in raw_entries:
            if not isinstance(row, dict):
                continue
            b64 = row.get("raw_cdfh_b64")
            if not isinstance(b64, str) or not b64:
                continue
            raw_cdfh = base64.b64decode(b64.encode("ascii"))
            if len(raw_cdfh) < 46 or raw_cdfh[:4] != _CDFH_SIG:
                continue
            item = {k: v for k, v in row.items() if k != "raw_cdfh_b64"}
            item["raw_cdfh"] = raw_cdfh
            out.append(item)
        if not out:
            _quarantine_corrupt_cache_file(cache_path, "no valid CDFH entries in CD cache")
            return None
        if str(data.get("filename") or "") != str(filename or ""):
            return None
        if int(data.get("file_size") or 0) != int(file_size or 0):
            return None
        return out
    except (ValueError, TypeError) as exc:
        _quarantine_corrupt_cache_file(cache_path, f"invalid CD cache JSON/base64: {exc}")
        return None
    except OSError as exc:
        _log.debug("Could not read zip_cd_cache.json: %s", exc)
        return None


def _save_extracted_manifest(job_dir: Path, paths: list[Path]) -> None:
    """Record full extracted track list for whole-archive unpacks so evicted tracks trigger re-extraction."""
    if not paths:
        return
    try:
        payload = {"names": [p.name for p in paths], "count": len(paths)}
        _atomic_write_json(
            job_dir / "extracted_manifest.json",
            payload,
            validate=lambda d: isinstance(d, dict) and isinstance(d.get("names"), list) and bool(d["names"]),
            temp_prefix="extracted_manifest",
        )
    except (OSError, ValueError) as exc:
        _log.warning("Failed to persist extracted_manifest.json in %s: %s", job_dir, exc)


def _load_extracted_manifest(job_dir: Path) -> list[str] | None:
    manifest_path = job_dir / "extracted_manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        raw = manifest_path.read_bytes()
        if not raw or not raw.strip(b"\x00 \t\r\n"):
            _quarantine_corrupt_cache_file(manifest_path, "empty or zero-filled extracted manifest")
            return None
        data = json.loads(raw.decode("utf-8"))
        if isinstance(data, dict) and isinstance(data.get("names"), list) and data["names"]:
            names = [str(n) for n in data["names"] if str(n or "").strip()]
            if names:
                return names
        _quarantine_corrupt_cache_file(manifest_path, "invalid extracted manifest schema")
        return None
    except (ValueError, TypeError) as exc:
        _quarantine_corrupt_cache_file(manifest_path, f"invalid extracted manifest JSON: {exc}")
        return None
    except OSError as exc:
        _log.debug("Could not read extracted_manifest.json: %s", exc)
        return None


def _expected_manifest_basename(names: list[str], detail, track_index: int) -> str:
    if not names:
        return ""
    want_title = _detail_track_title(detail, track_index)
    if want_title:
        for name in names:
            if _title_matches(want_title, Path(name).stem):
                return name
    idx = min(max(0, int(track_index)), len(names) - 1)
    return names[idx]


def expand_extracted_cue_chapters(extract_dir: Path, *, strict: bool = False) -> list[dict[str, object]]:
    """Expand any ``.cue`` sheet inside an unpacked Hi-Res directory into virtual chapters (UTF-8/GB18030/Shift-JIS)."""
    base = Path(extract_dir)
    if not base.is_dir():
        return []
    chapters: list[dict[str, object]] = []
    for entry in sorted(base.rglob("*.cue"), key=lambda p: str(p).casefold()):
        if not entry.is_file():
            continue
        try:
            raw = entry.read_bytes()[: 2 * 1024 * 1024]
            sheet, enc = parse_cue_bytes_strict(raw, cue_path=entry)
        except (ArchiveParseError, OSError, ValueError) as exc:
            if strict:
                if isinstance(exc, ArchiveParseError):
                    raise
                raise ArchiveParseError("malformed_cue", f"CUE 解析失败（{entry.name}）：{exc}") from exc
            _log.warning("Skipping unreadable CUE sheet %s: %s", entry.name, exc)
            continue
        for tr in sheet.tracks:
            if tr.audio_path is None or not tr.audio_path.is_file():
                continue
            chapters.append(
                {
                    "index": int(tr.index),
                    "title": tr.title,
                    "performer": tr.performer or sheet.performer,
                    "album": tr.album or sheet.title,
                    "start_ms": int(tr.start_ms),
                    "end_ms": int(tr.end_ms) if tr.end_ms is not None else 0,
                    "duration_s": int(round(tr.duration_sec)) if tr.duration_sec > 0 else 0,
                    "local_path": str(tr.audio_path),
                    "cue_path": str(sheet.cue_path) if sheet.cue_path is not None else "",
                    "encoding": enc,
                }
            )
    return chapters


def _merge_keep_paths(primary: Path, extra_keep_paths: Iterable[Path | str] = ()) -> set[Path]:
    keep: set[Path] = {primary}
    for kp in extra_keep_paths:
        if kp:
            try:
                keep.add(Path(kp))
            except (TypeError, ValueError):
                continue
    return keep


def _load_cached_track_hit(
    base_dir: Path,
    cache_identity: str,
    filename: str,
    detail,
    track_index: int,
    *,
    cinema_proxy=None,
    extra_keep_paths: Iterable[Path | str] = (),
    require_complete: bool = False,
) -> dict[str, object] | None:
    key = _stable_cache_key("", filename, cache_identity=cache_identity)
    job_dir = base_dir / key
    extract_dir = job_dir / "extracted"
    existing = _scan_extracted_audio(extract_dir)
    if not existing:
        return None
    want_basename = ""
    manifest = _load_zip_manifest(job_dir)
    if manifest:
        try:
            _mi, me = _select_zip_audio_entry(manifest, detail, track_index)
            want_basename = str(me.get("basename") or "")
        except (ValueError, TypeError) as exc:
            _quarantine_corrupt_cache_file(job_dir / "tracks_manifest.json", f"unselectable manifest: {exc}")
            want_basename = ""
    if not want_basename:
        ext_names = _load_extracted_manifest(job_dir)
        if ext_names:
            want_basename = _expected_manifest_basename(ext_names, detail, track_index)
    matched: Path | None = None
    if want_basename:
        wb = want_basename.casefold()
        matched = next((p for p in existing if p.name.casefold() == wb), None)
        if matched is None:
            # Track expected by manifest was evicted from disk — force re-fetch/re-extract
            return None
    if matched is None:
        want_title = _detail_track_title(detail, track_index)
        if want_title:
            matched = next((p for p in existing if _title_matches(want_title, p.stem)), None)
    if matched is None and require_complete and len(existing) == 1 and int(track_index) == 0:
        matched = existing[0]
    if matched is None or not matched.is_file():
        return None
    bad_reason = _is_corrupt_cached_audio_file(matched)
    if bad_reason:
        _quarantine_corrupt_cache_file(matched, bad_reason)
        return None
    is_complete = is_local_cache_complete(matched)
    if require_complete and not is_complete:
        return None
    try:
        os.utime(matched, None)
    except OSError:
        pass
    prune_hires_rolling_cache(base_dir, keep_paths=_merge_keep_paths(matched, extra_keep_paths))
    ext = _ext_of(matched.name)
    force_wav = ext in FFMPEG_WAV_TRANSCODE_EXTS
    stream_url = (
        _register_with_cinema_proxy(cinema_proxy, str(matched), headers={}, force_ffmpeg_wav=True, ext=ext)
        if (force_wav and cinema_proxy is not None)
        else matched.resolve().as_uri()
    )
    tr_title = _detail_track_title(detail, track_index) or matched.stem
    result: dict[str, object] = {
        "mode": "cached_lossless",
        "rolling": True,
        "cache_hit": True,
        "complete": is_complete,
        "local_path": str(matched),
        "stream_url": stream_url,
        "mime": mime_type_for_audio_ext(ext),
        "headers": {},
        "track": {
            "index": max(1, int(track_index) + 1),
            "title": tr_title,
            "name": matched.name,
            "ext": ext,
            "mime": mime_type_for_audio_ext(ext),
            "size": matched.stat().st_size,
        },
        "quality": _quality_for_ext(ext, fallback=getattr(detail, "quality", None)),
        "cache_dir": str(extract_dir),
        "force_ffmpeg_wav": force_wav,
    }
    cue_chapters = expand_extracted_cue_chapters(extract_dir)
    if cue_chapters:
        result["cue_tracks"] = cue_chapters
        c_idx = min(max(0, int(track_index)), len(cue_chapters) - 1)
        result["cue_start_ms"] = int(cue_chapters[c_idx]["start_ms"])
        result["cue_end_ms"] = int(cue_chapters[c_idx]["end_ms"])
        result["cue_path"] = str(cue_chapters[c_idx]["cue_path"])
    return result


_DEFAULT_PARALLEL_WORKERS = 16
_FIRST_PROBE_BYTES = 256 * 1024
_MIN_SEG_BYTES = 512 * 1024
_MAX_SEG_BYTES = 2 * 1024 * 1024


def _download_range_parallel(
    urls: Sequence[str],
    start: int,
    end: int,
    out_path: Path,
    *,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    stop=None,
    on_status: Callable[[str], None] | None = None,
    status_prefix: str = "正在高速并发切片",
    expect_sig: bytes = b"",
    timeout: float = 15.0,
    max_workers: int = _DEFAULT_PARALLEL_WORKERS,
    max_wait_s: float = 240.0,
    eta_probe_delay_s: float = 12.0,
    min_stall_bps: float = 32 * 1024.0,
    slow_reason_fn: Callable[[float, float, int], str] | None = None,
    max_total_bytes: int = _MAX_SLICE_BYTES,
    provider: str = "",
) -> int:
    """Download ``[start, end)`` via HTTP Range.

    For netdisk providers (Baidu, Quark, 115, Aliyun, 123Pan, etc.), strictly enforces
    single-connection gentle sequential streaming (``max_workers = 1``, 2–4 MiB sequential reads)
    with instant 60s circuit-breaker tripping on 403/429/anti-ban responses (zero retry storm).
    Non-netdisk mirrors retain multi-worker Range striping up to 16 workers.
    """
    clean_urls = list(dict.fromkeys(str(u or "").strip() for u in urls if str(u or "").strip()))
    if not clean_urls:
        raise ValueError("缺少可用的网盘直链地址")
    detected_provider = _detect_netdisk_provider(clean_urls, provider=provider)
    is_single_conn_netdisk = detected_provider in NETDISK_SINGLE_CONN_PROVIDERS
    if detected_provider:
        cooled, rem = is_netdisk_provider_cooled_down(detected_provider)
        if cooled:
            raise NetdiskRateLimitError(
                detected_provider,
                rem,
                cooldown_s=_get_netdisk_cooldown_duration(detected_provider),
                reason=get_netdisk_cooldown_reason(detected_provider),
            )

    base_hdrs = dict(headers or {})
    read_to = max(3.0, min(float(timeout or 15.0), 20.0))
    budget = max(2.0, float(max_wait_s or 240.0))
    probe_delay = max(0.05, float(eta_probe_delay_s))
    known_slice = max(0, int(end) - int(start)) if end > start else 0
    first_len = min(known_slice, _FIRST_PROBE_BYTES) if known_slice > 0 else _FIRST_PROBE_BYTES
    first_end = start + first_len - 1
    want_workers = effective_netdisk_max_workers(
        clean_urls,
        provider=detected_provider,
        requested_workers=max_workers,
    )

    started_at = time.monotonic()
    last_emit_box = [started_at]
    written_box = [0]
    state_lock = threading.Lock()
    write_lock = threading.Lock()
    cancel_ev = threading.Event()
    fatal_err: list[BaseException] = []

    def _is_stopped() -> bool:
        if cancel_ev.is_set():
            return True
        if stop is not None and (stop() if callable(stop) else stop.is_set()):
            cancel_ev.set()
            return True
        return False

    def _raise_if_rate_limited(status_code: int, body_sample: bytes = b"") -> None:
        rl_hit, rl_reason = detect_netdisk_rate_limit(status_code=status_code, body=body_sample)
        if rl_hit:
            if detected_provider:
                trip_netdisk_provider_cooldown(
                    detected_provider,
                    NETDISK_COOLDOWN_DEFAULT_S,
                    reason=rl_reason,
                )
            cancel_ev.set()
            raise NetdiskRateLimitError(
                detected_provider or "netdisk",
                NETDISK_COOLDOWN_DEFAULT_S,
                cooldown_s=NETDISK_COOLDOWN_DEFAULT_S,
                reason=rl_reason,
                status_code=status_code,
            )

    def _check_budget(total_bytes: int, done: int, label: str, *, force_emit: bool = False) -> None:
        now = time.monotonic()
        elapsed = now - started_at
        bps = done / max(0.05, elapsed)
        if force_emit or (now - last_emit_box[0]) >= 0.2:
            last_emit_box[0] = now
            if total_bytes > 0:
                tot_txt = f" / {total_bytes / 1048576.0:.1f} MB"
            else:
                tot_txt = " MB"
            _emit_status(
                on_status,
                f"{status_prefix}：{done / 1048576.0:.1f}{tot_txt}（{_fmt_speed(bps)}{label}）…",
            )
        if total_bytes > 0 and elapsed >= probe_delay and done < total_bytes:
            eta = (total_bytes - done) / max(1.0, bps)
            stalled = bps < min_stall_bps and eta > budget
            if stalled or eta > budget or elapsed > (budget + 15.0):
                if callable(slow_reason_fn):
                    msg = slow_reason_fn(bps, eta, total_bytes)
                else:
                    msg = (
                        f"网盘当前速度较慢（{_fmt_speed(bps)}，单曲预计还需 {int(eta)} 秒），"
                        "请点右侧「取码下载」加入后台队列"
                    )
                err = TimeoutError(msg)
                cancel_ev.set()
                raise err

    # Step 1: Initial Range request validates 206 support, optional signature, and total size
    probe_hdrs = {**base_hdrs, "Range": f"bytes={start}-{first_end}"}
    total_len = known_slice
    sess0 = _make_http_session(proxy)
    try:
        with sess0.get(clean_urls[0], headers=probe_hdrs, stream=True, timeout=(6.0, read_to)) as resp:
            if resp.status_code == 200 and start > 0:
                err_sample = _read_error_sample(resp, 4096)
                _raise_if_rate_limited(resp.status_code, err_sample)
                raise ValueError("上游服务器忽略 Range 请求，无法执行单曲切片")
            if resp.status_code not in (200, 206):
                err_sample = _read_error_sample(resp, 4096)
                _raise_if_rate_limited(resp.status_code, err_sample)
                raise RuntimeError(f"HTTP {resp.status_code} while slicing remote track")

            if resp.status_code == 200:
                # Server ignored Range on start==0 -> stream sequentially into same-dir temp, then os.replace
                try:
                    cl = int(resp.headers.get("Content-Length") or 0)
                except ValueError:
                    cl = 0
                seq_total = cl or known_slice
                first_checked = not expect_sig
                first_chunk_seen = False
                out_path.parent.mkdir(parents=True, exist_ok=True)
                stage_path = _same_dir_temp_path(out_path)
                with _track_active_temp(stage_path):
                    try:
                        with open(stage_path, "wb") as fh:
                            for chunk in resp.iter_content(chunk_size=32 * 1024):
                                _check_stop(stop)
                                if not chunk:
                                    continue
                                if not first_chunk_seen:
                                    first_chunk_seen = True
                                    if detected_provider and _looks_like_text_error_payload(chunk[:4096]):
                                        _raise_if_rate_limited(resp.status_code, chunk[:4096])
                                if not first_checked:
                                    first_checked = True
                                    if not chunk.startswith(expect_sig):
                                        raise ValueError("远程 ZIP 单曲切片缺少本地文件头签名")
                                written_box[0] += len(chunk)
                                if written_box[0] > max_total_bytes:
                                    raise ValueError("下载体积超过安全上限，请改用下载队列完整下载")
                                fh.write(chunk)
                                _check_budget(seq_total, written_box[0], "")
                            fh.flush()
                            _fsync_best_effort(fh.fileno())
                        if expect_sig and not first_checked:
                            raise ValueError("远程 ZIP 单曲切片缺少本地文件头签名")
                        _atomic_replace_with_retry(stage_path, out_path)
                    except BaseException:
                        try:
                            stage_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise
                return written_box[0]

            # HTTP 206 Partial Content — strictly validate Content-Range start offset
            cr = resp.headers.get("Content-Range") or ""
            m_cr = _CONTENT_RANGE_RE.search(cr)
            if m_cr:
                cr_start = int(m_cr.group(1))
                if cr_start != start:
                    raise ValueError("上游服务器返回的 Range 起始偏移不匹配")
                if total_len <= 0 and m_cr.group(3) != "*":
                    total_len = max(0, int(m_cr.group(3)) - start)
            first_buf = bytearray()
            probe_mem_cap = min(max_total_bytes, max(first_len + 65536, MAX_PROBE_BUFFER_BYTES))
            for chunk in resp.iter_content(chunk_size=32 * 1024):
                _check_stop(stop)
                if not chunk:
                    continue
                if len(first_buf) + len(chunk) > probe_mem_cap:
                    first_buf.clear()
                    raise ValueError("远程 Range 分片体积异常")
                first_buf.extend(chunk)
            if detected_provider and _looks_like_text_error_payload(bytes(first_buf[:4096])):
                _raise_if_rate_limited(resp.status_code, bytes(first_buf[:4096]))
            if expect_sig and not bytes(first_buf).startswith(expect_sig):
                first_buf.clear()
                raise ValueError("远程 ZIP 单曲切片缺少本地文件头签名")
            if known_slice > 0 and len(first_buf) > known_slice:
                del first_buf[known_slice:]
            written_box[0] = len(first_buf)

        if total_len <= 0:
            if len(first_buf) < first_len:
                raw_small = bytes(first_buf)
                first_buf.clear()
                _atomic_write_bytes(out_path, raw_small, expect_sig=expect_sig)
                return written_box[0]
            # Server returned 206 with unknown total length (bytes 0-262143/* or missing Content-Range)
            # AND filled the entire 256 KB probe window -> stream remainder sequentially on the same session.
            out_path.parent.mkdir(parents=True, exist_ok=True)
            stage_path = _same_dir_temp_path(out_path)
            with _track_active_temp(stage_path):
                try:
                    with open(stage_path, "wb") as out_fh:
                        out_fh.write(first_buf)
                        first_buf.clear()
                        _check_budget(0, written_box[0], " · 单线续传", force_emit=True)
                        seq_total = 0
                        while True:
                            _check_stop(stop)
                            next_off = start + written_box[0]
                            rem_hdrs = {**base_hdrs, "Range": f"bytes={next_off}-"}
                            with sess0.get(
                                clean_urls[0],
                                headers=rem_hdrs,
                                stream=True,
                                timeout=(6.0, read_to),
                            ) as rem_resp:
                                if rem_resp.status_code == 416:
                                    break
                                if rem_resp.status_code == 200:
                                    err_sample = _read_error_sample(rem_resp, 4096)
                                    _raise_if_rate_limited(rem_resp.status_code, err_sample)
                                    raise ValueError("上游服务器忽略 Range 请求，无法执行续传")
                                if rem_resp.status_code != 206:
                                    err_sample = _read_error_sample(rem_resp, 4096)
                                    _raise_if_rate_limited(rem_resp.status_code, err_sample)
                                    raise RuntimeError(f"HTTP {rem_resp.status_code} while streaming remote remainder")
                                rem_cr = rem_resp.headers.get("Content-Range") or ""
                                m_rem_cr = _CONTENT_RANGE_RE.search(rem_cr)
                                if m_rem_cr:
                                    if int(m_rem_cr.group(1)) != next_off:
                                        raise ValueError("上游服务器返回的 Range 起始偏移不匹配")
                                    if m_rem_cr.group(3) != "*":
                                        seq_total = max(0, int(m_rem_cr.group(3)) - start)
                                        if seq_total > max_total_bytes:
                                            raise ValueError("下载体积超过安全上限，请改用下载队列完整下载")
                                try:
                                    resp_cl = int(rem_resp.headers.get("Content-Length") or 0)
                                except ValueError:
                                    resp_cl = 0
                                got_this = 0
                                for chunk in rem_resp.iter_content(chunk_size=32 * 1024):
                                    _check_stop(stop)
                                    if not chunk:
                                        continue
                                    written_box[0] += len(chunk)
                                    got_this += len(chunk)
                                    if written_box[0] > max_total_bytes:
                                        raise ValueError("下载体积超过安全上限，请改用下载队列完整下载")
                                    out_fh.write(chunk)
                                    _check_budget(seq_total, written_box[0], " · 单线续传")
                                if got_this == 0:
                                    break
                                if seq_total > 0 and written_box[0] >= seq_total:
                                    break
                                # Open-ended Range returns to EOF unless response ended short of Content-Length or known total
                                if seq_total == 0 and (resp_cl <= 0 or got_this >= resp_cl):
                                    break
                        out_fh.flush()
                        _fsync_best_effort(out_fh.fileno())
                    _atomic_replace_with_retry(stage_path, out_path)
                except BaseException:
                    try:
                        stage_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
            return written_box[0]

        if written_box[0] >= total_len:
            raw_fit = bytes(first_buf[:total_len])
            first_buf.clear()
            _atomic_write_bytes(out_path, raw_fit, expect_sig=expect_sig)
            return written_box[0]
        if total_len > max_total_bytes:
            first_buf.clear()
            raise ValueError("下载体积超过安全上限，请改用下载队列完整下载")

        # Step 2: Build remaining segments (gentle 2-4 MiB sequential reads for netdisk; multi-worker for others)
        rem_start = start + written_box[0]
        rem_end = start + total_len - 1
        rem_bytes = rem_end - rem_start + 1
        if is_single_conn_netdisk:
            want_workers = 1
            if rem_bytes <= NETDISK_GENTLE_MAX_SEG_BYTES:
                segments = [(rem_start, rem_end)]
            else:
                seg_size = max(
                    NETDISK_GENTLE_MIN_SEG_BYTES,
                    min(NETDISK_GENTLE_MAX_SEG_BYTES, (rem_bytes + 3) // 4),
                )
                segments = []
                cur = rem_start
                while cur <= rem_end:
                    seg_e = min(rem_end, cur + seg_size - 1)
                    segments.append((cur, seg_e))
                    cur = seg_e + 1
        elif rem_bytes < _MIN_SEG_BYTES:
            segments = [(rem_start, rem_end)]
        else:
            seg_size = max(_MIN_SEG_BYTES, min(_MAX_SEG_BYTES, (rem_bytes + want_workers - 1) // want_workers))
            segments = []
            cur = rem_start
            while cur <= rem_end:
                seg_e = min(rem_end, cur + seg_size - 1)
                segments.append((cur, seg_e))
                cur = seg_e + 1

        active_workers = min(want_workers, len(segments))
        worker_tag = f" · {active_workers}线程" if active_workers > 1 else ""
        _check_budget(total_len, written_box[0], worker_tag, force_emit=True)

        out_path.parent.mkdir(parents=True, exist_ok=True)
        stage_path = _same_dir_temp_path(out_path)
        with _track_active_temp(stage_path):
            try:
                with open(stage_path, "w+b") as out_fh:
                    out_fh.write(first_buf)
                    first_buf.clear()
                    out_fh.truncate(total_len)

                    def _fetch_segment(
                        seg_idx: int,
                        s_off: int,
                        e_off: int,
                        sess_reuse: requests.Session | None = None,
                    ) -> tuple[bool, bool]:
                        """Return (ok, concurrency_refused)."""
                        expected = e_off - s_off + 1
                        max_attempts = 1 if is_single_conn_netdisk else 3
                        for attempt in range(max_attempts):
                            if _is_stopped():
                                return False, False
                            if detected_provider:
                                c_down, c_rem = is_netdisk_provider_cooled_down(detected_provider)
                                if c_down:
                                    with state_lock:
                                        fatal_err.append(
                                            NetdiskRateLimitError(
                                                detected_provider,
                                                c_rem,
                                                cooldown_s=_get_netdisk_cooldown_duration(detected_provider),
                                                reason=get_netdisk_cooldown_reason(detected_provider),
                                            )
                                        )
                                    cancel_ev.set()
                                    return False, True
                            target_url = (
                                clean_urls[0]
                                if is_single_conn_netdisk
                                else clean_urls[(seg_idx + attempt) % len(clean_urls)]
                            )
                            seg_hdrs = {**base_hdrs, "Range": f"bytes={s_off}-{e_off}"}
                            sess = sess_reuse if sess_reuse is not None else _make_http_session(proxy)
                            got = 0
                            try:
                                with sess.get(target_url, headers=seg_hdrs, stream=True, timeout=(6.0, read_to)) as resp:
                                    if resp.status_code in NETDISK_RATE_LIMIT_HTTP_STATUSES:
                                        err_sample = _read_error_sample(resp, 4096)
                                        _hit, rl_reason = detect_netdisk_rate_limit(
                                            status_code=resp.status_code,
                                            body=err_sample,
                                        )
                                        if detected_provider:
                                            trip_netdisk_provider_cooldown(
                                                detected_provider,
                                                NETDISK_COOLDOWN_DEFAULT_S,
                                                reason=rl_reason,
                                            )
                                        with state_lock:
                                            fatal_err.append(
                                                NetdiskRateLimitError(
                                                    detected_provider or "netdisk",
                                                    NETDISK_COOLDOWN_DEFAULT_S,
                                                    cooldown_s=NETDISK_COOLDOWN_DEFAULT_S,
                                                    reason=rl_reason,
                                                    status_code=resp.status_code,
                                                )
                                            )
                                        cancel_ev.set()
                                        return False, True
                                    if resp.status_code != 206:
                                        err_sample = _read_error_sample(resp, 4096)
                                        rl_hit, rl_reason = detect_netdisk_rate_limit(
                                            status_code=resp.status_code,
                                            body=err_sample,
                                        )
                                        if rl_hit:
                                            if detected_provider:
                                                trip_netdisk_provider_cooldown(
                                                    detected_provider,
                                                    NETDISK_COOLDOWN_DEFAULT_S,
                                                    reason=rl_reason,
                                                )
                                            with state_lock:
                                                fatal_err.append(
                                                    NetdiskRateLimitError(
                                                        detected_provider or "netdisk",
                                                        NETDISK_COOLDOWN_DEFAULT_S,
                                                        cooldown_s=NETDISK_COOLDOWN_DEFAULT_S,
                                                        reason=rl_reason,
                                                        status_code=resp.status_code,
                                                    )
                                                )
                                            cancel_ev.set()
                                            return False, True
                                        if resp.status_code == 503:
                                            return False, True
                                        if attempt >= max_attempts - 1:
                                            return False, resp.status_code in (403, 429, 503)
                                        continue
                                    seg_cr = resp.headers.get("Content-Range") or ""
                                    m_seg_cr = _CONTENT_RANGE_RE.search(seg_cr)
                                    if m_seg_cr and int(m_seg_cr.group(1)) != s_off:
                                        with state_lock:
                                            fatal_err.append(ValueError("上游服务器返回的 Range 起始偏移不匹配"))
                                        cancel_ev.set()
                                        return False, False
                                    rel_pos = s_off - start
                                    for chunk in resp.iter_content(chunk_size=32 * 1024):
                                        if _is_stopped():
                                            return False, False
                                        if not chunk:
                                            continue
                                        if got == 0 and detected_provider and _looks_like_text_error_payload(chunk[:4096]):
                                            rl_hit, rl_reason = detect_netdisk_rate_limit(body=chunk[:4096])
                                            if rl_hit:
                                                trip_netdisk_provider_cooldown(
                                                    detected_provider,
                                                    NETDISK_COOLDOWN_DEFAULT_S,
                                                    reason=rl_reason,
                                                )
                                                with state_lock:
                                                    fatal_err.append(
                                                        NetdiskRateLimitError(
                                                            detected_provider,
                                                            NETDISK_COOLDOWN_DEFAULT_S,
                                                            cooldown_s=NETDISK_COOLDOWN_DEFAULT_S,
                                                            reason=rl_reason,
                                                            status_code=resp.status_code,
                                                        )
                                                    )
                                                cancel_ev.set()
                                                return False, True
                                        take = chunk[: expected - got]
                                        if not take:
                                            break
                                        with write_lock:
                                            out_fh.seek(rel_pos + got)
                                            out_fh.write(take)
                                        got += len(take)
                                        with state_lock:
                                            written_box[0] += len(take)
                                            try:
                                                _check_budget(total_len, written_box[0], worker_tag)
                                            except TimeoutError as te:
                                                fatal_err.append(te)
                                                return False, False
                                        if got >= expected:
                                            break
                                if got == expected:
                                    return True, False
                                # Roll back partial segment count before retry
                                with state_lock:
                                    written_box[0] = max(0, written_box[0] - got)
                            except (requests.RequestException, OSError):
                                with state_lock:
                                    written_box[0] = max(0, written_box[0] - got)
                                if attempt >= max_attempts - 1:
                                    return False, False
                            finally:
                                if sess_reuse is None:
                                    sess.close()
                        return False, False

                    unfinished: list[tuple[int, int, int]] = []
                    if active_workers <= 1:
                        for idx, (s_off, e_off) in enumerate(segments):
                            ok, _refused = _fetch_segment(idx, s_off, e_off, sess_reuse=sess0)
                            if not ok:
                                unfinished.append((idx, s_off, e_off))
                                break
                    else:
                        sess0.close()
                        with ThreadPoolExecutor(max_workers=active_workers) as pool:
                            futs = {
                                pool.submit(_fetch_segment, idx, s_off, e_off): (idx, s_off, e_off)
                                for idx, (s_off, e_off) in enumerate(segments)
                            }
                            for fut in as_completed(futs):
                                seg = futs[fut]
                                try:
                                    ok, _refused = fut.result()
                                except Exception:  # noqa: BLE001
                                    ok = False
                                if not ok:
                                    unfinished.append(seg)

                    if fatal_err:
                        raise fatal_err[0]
                    _check_stop(stop)

                    # Graceful sequential recovery ONLY when not rate-limited / cancelled
                    if unfinished and not cancel_ev.is_set():
                        worker_tag = " · 单线续传"
                        unfinished.sort(key=lambda row: row[1])
                        sess_rec = _make_http_session(proxy)
                        try:
                            for idx, s_off, e_off in unfinished:
                                _check_stop(stop)
                                ok, _ = _fetch_segment(idx, s_off, e_off, sess_reuse=sess_rec)
                                if fatal_err:
                                    raise fatal_err[0]
                                if not ok:
                                    raise RuntimeError(f"远程 Range 分片 {s_off}-{e_off} 下载失败")
                        finally:
                            sess_rec.close()
                    out_fh.flush()
                    _fsync_best_effort(out_fh.fileno())
                if stage_path.stat().st_size != total_len:
                    raise ValueError("远程分片聚合大小校验不一致")
                _atomic_replace_with_retry(stage_path, out_path)
            except BaseException:
                try:
                    stage_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        return total_len
    finally:
        sess0.close()


def unpack_single_zip_track_via_range(
    url: str,
    zip_tracks: list[dict[str, object]],
    *,
    detail=None,
    track_index: int = 0,
    filename: str = "album.zip",
    headers: dict[str, str] | None = None,
    mirror_urls: Sequence[str] = (),
    unzip_password: str = "",
    cache_identity: str = "",
    staging_dir: Path | None = None,
    cinema_proxy=None,
    stop=None,
    http_range_get: Callable | None = None,
    timeout: float = 15.0,
    proxy: str | None = None,
    max_cache_bytes: int = MAX_ROLLING_CACHE_BYTES,
    max_cache_tracks: int = MAX_ROLLING_CACHE_TRACKS,
    on_status: Callable[[str], None] | None = None,
    max_wait_s: float = 240.0,
    max_workers: int = _DEFAULT_PARALLEL_WORKERS,
    extra_keep_paths: Iterable[Path | str] = (),
    provider: str = "",
) -> dict[str, object]:
    """Slice and unpack ONLY the requested audio track from a remote .zip using HTTP Range."""
    _check_stop(stop)
    base_dir = Path(staging_dir) if staging_dir is not None else default_hires_cache_dir()
    key = _stable_cache_key(url, filename, cache_identity=cache_identity)
    job_dir = base_dir / key
    extract_dir = job_dir / "extracted"
    job_dir.mkdir(parents=True, exist_ok=True)
    _save_zip_manifest(job_dir, zip_tracks)

    chosen_idx, entry = _select_zip_audio_entry(zip_tracks, detail, track_index)
    want_basename = str(entry.get("basename") or Path(str(entry.get("name") or "")).name)
    display_title = _detail_track_title(detail, track_index) or Path(want_basename).stem
    eff_workers = effective_netdisk_max_workers(
        [url, *mirror_urls],
        provider=provider,
        requested_workers=max_workers,
    )

    # Instant hit when this exact track is already in the rolling cache
    existing = _scan_extracted_audio(extract_dir)
    cached_match = next(
        (p for p in existing if p.name.casefold() == want_basename.casefold()),
        None,
    )
    if cached_match is not None:
        bad_reason = _is_corrupt_cached_audio_file(cached_match)
        if bad_reason:
            _quarantine_corrupt_cache_file(cached_match, bad_reason)
            cached_match = None
    used_pwd = ""
    cache_hit = cached_match is not None
    if cached_match is None:
        start = int(entry.get("local_header_offset", -1))
        end = int(entry.get("end_offset", 0))
        comp_size = int(entry.get("compressed_size", 0))
        uncomp_size = int(entry.get("size", 0))
        raw_cdfh = entry.get("raw_cdfh")
        if (
            start < 0
            or end <= start
            or start == 0xFFFFFFFF
            or comp_size == 0xFFFFFFFF
            or uncomp_size == 0xFFFFFFFF
            or not isinstance(raw_cdfh, (bytes, bytearray))
            or len(raw_cdfh) < 46
            or raw_cdfh[:4] != _CDFH_SIG
        ):
            raise ValueError("远程 ZIP 条目不支持单曲 Range 切片（可能为 ZIP64 或缺少偏移）")
        slice_len = end - start
        if slice_len > _MAX_SLICE_BYTES:
            raise ValueError("单曲切片体积超过 512 MB 安全上限")

        range_header = f"bytes={start}-{end - 1}"
        req_headers = dict(headers or {})
        slice_path = job_dir / f".{secrets.token_hex(6)}.slice.zip"
        short_title = display_title[:22]
        slice_mb = slice_len / (1024.0 * 1024.0)
        _emit_status(on_status, f"正在滚动切片《{short_title}》（共 {slice_mb:.1f} MB）…")
        with _track_active_temp(slice_path):
            try:
                written = 0
                if http_range_get is not None:
                    data, resp_hdrs = _call_range_get(
                        http_range_get,
                        url,
                        range_header,
                        req_headers,
                        timeout=timeout,
                        proxy=proxy,
                        stop=stop,
                        max_bytes=max(_MAX_SLICE_BYTES, slice_len + 1024),
                        provider=provider,
                    )
                    cr = resp_hdrs.get("content-range", "")
                    m_cr = _CONTENT_RANGE_RE.search(cr)
                    if m_cr and int(m_cr.group(1)) == 0 and start > 0 and len(data) >= end:
                        data = data[start:end]
                    if not data.startswith(_LFH_SIG):
                        raise ValueError("远程 ZIP 单曲切片缺少本地文件头签名")
                    _atomic_write_bytes(slice_path, data, expect_sig=_LFH_SIG, min_bytes=30)
                    written = len(data)
                    data = b""
                else:
                    written = _download_range_parallel(
                        [url, *mirror_urls],
                        start,
                        end,
                        slice_path,
                        headers=req_headers,
                        proxy=proxy,
                        stop=stop,
                        on_status=on_status,
                        status_prefix=f"正在温和单线缓冲《{short_title}》" if eff_workers <= 1 else f"正在高速并发切片《{short_title}》",
                        expect_sig=_LFH_SIG,
                        timeout=timeout,
                        max_workers=eff_workers,
                        max_wait_s=max_wait_s,
                        eta_probe_delay_s=12.0,
                        min_stall_bps=32 * 1024.0,
                        max_total_bytes=_MAX_SLICE_BYTES,
                        provider=provider,
                    )
                if written < 30:
                    raise ValueError("远程 ZIP 单曲切片数据不完整")

                patched_cdfh = bytearray(raw_cdfh)
                struct.pack_into("<H", patched_cdfh, 34, 0)  # disk_number_start = 0
                struct.pack_into("<I", patched_cdfh, 42, 0)  # relative_offset_of_local_header = 0
                eocd = struct.pack(
                    "<4sHHHHIIH",
                    _EOCD_SIG,
                    0,
                    0,
                    1,
                    1,
                    len(patched_cdfh),
                    written,
                    0,
                )
                with slice_path.open("ab") as fh:
                    fh.write(patched_cdfh)
                    fh.write(eocd)

                _check_stop(stop)
                _emit_status(on_status, f"正在流式解密无损音轨《{short_title}》…")
                passwords = _candidate_passwords(unzip_password, filename)
                dest, _count, used_pwd = archive_extract.extract_archive_with_passwords(
                    slice_path, extract_dir, passwords=passwords,
                )
                after = _scan_extracted_audio(dest)
                cached_match = next(
                    (p for p in after if p.name.casefold() == want_basename.casefold()),
                    after[0] if after else None,
                )
            finally:
                try:
                    slice_path.unlink(missing_ok=True)
                except OSError:
                    pass

    if cached_match is None or not cached_match.is_file():
        raise ValueError("单曲切片解压后未找到可播放音频文件")

    # Atomically mark extracted track complete so re-playing/seeking never re-hits netdisk
    if not is_local_cache_complete(cached_match):
        try:
            mark_local_cache_complete(cached_match, source_key=cache_identity or key)
        except (OSError, ValueError) as exc:
            _log.debug("Failed to write atomic completion marker for %s: %s", cached_match.name, exc)

    # If the remote ZIP is a single-image lossless disc paired with a tiny .cue sheet, also slice the .cue entry
    cue_entries = [e for e in zip_tracks if str(e.get("ext") or "").lower() == "cue"]
    if cue_entries and not list(extract_dir.rglob("*.cue")):
        req_headers = dict(headers or {})
        passwords = _candidate_passwords(unzip_password, filename)
        for cue_entry in cue_entries[:2]:
            c_start = int(cue_entry.get("local_header_offset", -1))
            c_end = int(cue_entry.get("end_offset", 0))
            c_cdfh = cue_entry.get("raw_cdfh")
            if (
                c_start < 0
                or c_end <= c_start
                or (c_end - c_start) > 2 * 1024 * 1024
                or not isinstance(c_cdfh, (bytes, bytearray))
                or len(c_cdfh) < 46
                or c_cdfh[:4] != _CDFH_SIG
            ):
                continue
            cue_slice_path = job_dir / f".{secrets.token_hex(6)}.cue.slice.zip"
            with _track_active_temp(cue_slice_path):
                try:
                    c_range = f"bytes={c_start}-{c_end - 1}"
                    if http_range_get is not None:
                        c_data, c_hdrs = _call_range_get(
                            http_range_get,
                            url,
                            c_range,
                            req_headers,
                            timeout=timeout,
                            proxy=proxy,
                            stop=stop,
                            max_bytes=2 * 1024 * 1024 + 1024,
                            provider=provider,
                        )
                        c_cr = c_hdrs.get("content-range", "")
                        m_ccr = _CONTENT_RANGE_RE.search(c_cr)
                        if m_ccr and int(m_ccr.group(1)) == 0 and c_start > 0 and len(c_data) >= c_end:
                            c_data = c_data[c_start:c_end]
                        if not c_data.startswith(_LFH_SIG):
                            continue
                        _atomic_write_bytes(cue_slice_path, c_data, expect_sig=_LFH_SIG, min_bytes=30)
                        c_written = len(c_data)
                    else:
                        c_written = _download_range_parallel(
                            [url, *mirror_urls],
                            c_start,
                            c_end,
                            cue_slice_path,
                            headers=req_headers,
                            proxy=proxy,
                            stop=stop,
                            expect_sig=_LFH_SIG,
                            timeout=timeout,
                            max_workers=1,
                            max_wait_s=15.0,
                            max_total_bytes=2 * 1024 * 1024,
                            provider=provider,
                        )
                    if c_written >= 30:
                        p_cdfh = bytearray(c_cdfh)
                        struct.pack_into("<H", p_cdfh, 34, 0)
                        struct.pack_into("<I", p_cdfh, 42, 0)
                        c_eocd = struct.pack("<4sHHHHIIH", _EOCD_SIG, 0, 0, 1, 1, len(p_cdfh), c_written, 0)
                        with cue_slice_path.open("ab") as cfh:
                            cfh.write(p_cdfh)
                            cfh.write(c_eocd)
                        archive_extract.extract_archive_with_passwords(
                            cue_slice_path, extract_dir, passwords=passwords,
                        )
                except NetdiskRateLimitError:
                    break
                except Exception as cue_exc:  # noqa: BLE001
                    _log.debug("Optional remote ZIP CUE slice skipped: %s", cue_exc)
                finally:
                    try:
                        cue_slice_path.unlink(missing_ok=True)
                    except OSError:
                        pass

    try:
        os.utime(cached_match, None)
    except OSError:
        pass
    prune_hires_rolling_cache(
        base_dir,
        keep_paths=_merge_keep_paths(cached_match, extra_keep_paths),
        max_bytes=max_cache_bytes,
        max_tracks=max_cache_tracks,
    )
    ext = _ext_of(cached_match.name)
    force_wav = ext in FFMPEG_WAV_TRANSCODE_EXTS
    stream_url = (
        _register_with_cinema_proxy(cinema_proxy, str(cached_match), headers={}, force_ffmpeg_wav=True, ext=ext)
        if (force_wav and cinema_proxy is not None)
        else cached_match.resolve().as_uri()
    )
    result: dict[str, object] = {
        "mode": "cached_lossless",
        "rolling": True,
        "cache_hit": cache_hit,
        "complete": is_local_cache_complete(cached_match),
        "local_path": str(cached_match),
        "stream_url": stream_url,
        "mime": mime_type_for_audio_ext(ext),
        "headers": {},
        "track": {
            "index": chosen_idx + 1,
            "title": display_title,
            "name": cached_match.name,
            "ext": ext,
            "mime": mime_type_for_audio_ext(ext),
            "size": cached_match.stat().st_size,
        },
        "quality": _quality_for_ext(ext, fallback=getattr(detail, "quality", None)),
        "cache_dir": str(extract_dir),
        "used_password": used_pwd,
        "force_ffmpeg_wav": force_wav,
    }
    cue_chapters = expand_extracted_cue_chapters(extract_dir)
    if cue_chapters:
        result["cue_tracks"] = cue_chapters
        c_idx = min(max(0, int(track_index)), len(cue_chapters) - 1)
        ch = cue_chapters[c_idx]
        result["cue_start_ms"] = int(ch["start_ms"])
        result["cue_end_ms"] = int(ch["end_ms"])
        result["cue_path"] = str(ch["cue_path"])
        result["track"]["index"] = int(ch["index"])
        if not _detail_track_title(detail, track_index):
            result["track"]["title"] = str(ch["title"])
        result["track"]["start_ms"] = int(ch["start_ms"])
        result["track"]["end_ms"] = int(ch["end_ms"])
        result["track"]["duration_s"] = int(ch["duration_s"])
    return result


def progressive_unpack_first_track(
    url: str,
    *,
    filename: str = "album.zip",
    headers: dict[str, str] | None = None,
    mirror_urls: Sequence[str] = (),
    unzip_password: str = "",
    track_index: int = 0,
    detail=None,
    cache_identity: str = "",
    staging_dir: Path | None = None,
    cinema_proxy=None,
    stop=None,
    download_fn: Callable | None = None,
    timeout: float = 15.0,
    proxy: str | None = None,
    max_cache_bytes: int = MAX_ROLLING_CACHE_BYTES,
    max_cache_tracks: int = MAX_ROLLING_CACHE_TRACKS,
    known_size: int = 0,
    on_status: Callable[[str], None] | None = None,
    online_play_budget_s: float = 60.0,
    eta_probe_delay_s: float = 4.0,
    max_workers: int = _DEFAULT_PARALLEL_WORKERS,
    extra_keep_paths: Iterable[Path | str] = (),
    provider: str = "",
) -> dict[str, object]:
    """Download an album archive into bounded rolling hires_cache and unpack with candidate passwords."""
    _check_stop(stop)
    base_dir = Path(staging_dir) if staging_dir is not None else default_hires_cache_dir()
    key = _stable_cache_key(url, filename, cache_identity=cache_identity)
    job_dir = base_dir / key
    extract_dir = job_dir / "extracted"
    job_dir.mkdir(parents=True, exist_ok=True)
    eff_workers = effective_netdisk_max_workers(
        [url, *mirror_urls],
        provider=provider,
        requested_workers=max_workers,
    )

    # Reuse already-extracted lossless tracks ONLY when the requested track is still present & intact on disk
    raw_existing = _scan_extracted_audio(extract_dir)
    existing: list[Path] = []
    for p in raw_existing:
        bad_reason = _is_corrupt_cached_audio_file(p)
        if bad_reason:
            _quarantine_corrupt_cache_file(p, bad_reason)
            continue
        existing.append(p)
    manifest_names = _load_extracted_manifest(job_dir)
    want_basename = ""
    need_extract = not bool(existing)
    if existing:
        if manifest_names:
            want_basename = _expected_manifest_basename(manifest_names, detail, track_index)
            if want_basename and not any(
                p.name.casefold() == want_basename.casefold() and p.stat().st_size > 0
                for p in existing
            ):
                need_extract = True
        else:
            want_title = _detail_track_title(detail, track_index)
            if want_title and not any(_title_matches(want_title, p.stem) for p in existing):
                need_extract = True
            elif track_index >= len(existing) and len(getattr(detail, "tracks", ()) or ()) > len(existing):
                need_extract = True

    used_pwd = ""
    cache_hit = not need_extract
    if need_extract:
        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(filename or "album.zip").name) or "album.zip"
        archive_path = job_dir / safe_name
        req_headers = dict(headers or {})
        with _track_active_temp(archive_path):
            try:
                if callable(download_fn):
                    download_fn(url, archive_path, req_headers)
                else:
                    ext_up = (_ext_of(filename) or "ZIP").upper()
                    kn = max(0, int(known_size or 0))
                    total_txt = f" / {kn / 1048576.0:.0f} MB" if kn > 0 else " MB"
                    _emit_status(on_status, f"正在缓冲整盘 {ext_up}：0.0{total_txt}…")

                    def _slow_archive_msg(bps: float, eta: float, tot: int) -> str:
                        return (
                            f"该专辑为整包 {ext_up}（{tot / 1048576.0:.0f} MB，不支持单曲切片），"
                            f"当前网盘速度 {_fmt_speed(bps)} 预计需 {int(eta)} 秒；请点右侧「取码下载」后台下载解压"
                        )

                    _download_range_parallel(
                        [url, *mirror_urls],
                        0,
                        kn if (0 < kn <= 600 * 1024 * 1024) else 0,
                        archive_path,
                        headers=req_headers,
                        proxy=proxy,
                        stop=stop,
                        on_status=on_status,
                        status_prefix=f"正在缓冲整盘 {ext_up}",
                        timeout=timeout,
                        max_workers=eff_workers,
                        max_wait_s=max(2.0, float(online_play_budget_s or 60.0)),
                        eta_probe_delay_s=max(0.05, float(eta_probe_delay_s)),
                        min_stall_bps=0.0,
                        slow_reason_fn=_slow_archive_msg,
                        max_total_bytes=_MAX_ARCHIVE_BYTES,
                        provider=provider,
                    )

                _check_stop(stop)
                _emit_status(on_status, "正在流式解密解包无损原盘…")
                passwords = _candidate_passwords(unzip_password, filename)
                dest, _count, used_pwd = archive_extract.extract_archive_with_passwords(
                    archive_path,
                    extract_dir,
                    passwords=passwords,
                )
                existing = _scan_extracted_audio(dest)
                _save_extracted_manifest(job_dir, existing)
                for p in existing:
                    try:
                        mark_local_cache_complete(p, source_key=cache_identity or key)
                    except (OSError, ValueError):
                        pass
                if existing and not want_basename:
                    want_basename = _expected_manifest_basename([p.name for p in existing], detail, track_index)
            finally:
                try:
                    archive_path.unlink(missing_ok=True)
                except OSError:
                    pass

    if not existing:
        raise ValueError("压缩包解压后未找到可播放的音频文件")

    chosen_idx, chosen = _select_extracted_path(existing, detail, track_index, want_basename=want_basename)
    if not is_local_cache_complete(chosen):
        try:
            mark_local_cache_complete(chosen, source_key=cache_identity or key)
        except (OSError, ValueError):
            pass
    try:
        os.utime(chosen, None)
    except OSError:
        pass
    prune_hires_rolling_cache(
        base_dir,
        keep_paths=_merge_keep_paths(chosen, extra_keep_paths),
        max_bytes=max_cache_bytes,
        max_tracks=max_cache_tracks,
    )
    ext = _ext_of(chosen.name)
    force_wav = ext in FFMPEG_WAV_TRANSCODE_EXTS
    stream_url = (
        _register_with_cinema_proxy(cinema_proxy, str(chosen), headers={}, force_ffmpeg_wav=True, ext=ext)
        if (force_wav and cinema_proxy is not None)
        else chosen.resolve().as_uri()
    )
    display_title = _detail_track_title(detail, track_index) or chosen.stem
    result: dict[str, object] = {
        "mode": "cached_lossless",
        "rolling": True,
        "cache_hit": cache_hit,
        "complete": is_local_cache_complete(chosen),
        "local_path": str(chosen),
        "stream_url": stream_url,
        "mime": mime_type_for_audio_ext(ext),
        "headers": {},
        "track": {
            "index": chosen_idx + 1,
            "title": display_title,
            "name": chosen.name,
            "ext": ext,
            "mime": mime_type_for_audio_ext(ext),
            "size": chosen.stat().st_size,
        },
        "tracks": [
            {
                "index": i + 1,
                "title": p.stem,
                "name": p.name,
                "ext": _ext_of(p.name),
                "local_path": str(p),
                "size": p.stat().st_size,
            }
            for i, p in enumerate(existing)
            if p.is_file()
        ],
        "quality": _quality_for_ext(ext, fallback=getattr(detail, "quality", None)),
        "cache_dir": str(extract_dir),
        "used_password": used_pwd,
        "force_ffmpeg_wav": force_wav,
    }
    cue_chapters = expand_extracted_cue_chapters(extract_dir)
    if cue_chapters:
        result["cue_tracks"] = cue_chapters
        c_idx = min(max(0, int(track_index)), len(cue_chapters) - 1)
        result["cue_start_ms"] = int(cue_chapters[c_idx]["start_ms"])
        result["cue_end_ms"] = int(cue_chapters[c_idx]["end_ms"])
        result["cue_path"] = str(cue_chapters[c_idx]["cue_path"])
        if not _detail_track_title(detail, track_index):
            result["track"]["title"] = str(cue_chapters[c_idx]["title"])
    return result


def _select_audio_file(files: list[NetdiskFile], detail: HiResAlbumDetail, track_index: int) -> tuple[int, NetdiskFile]:
    """Select matching lossless/highest-bitrate audio file from a share listing."""
    lossless = [f for f in files if _ext_of(f.name) in LOSSLESS_AUDIO_EXTS]
    pool = lossless if lossless else list(files)
    # Sort naturally by filename so track_index maps cleanly to album track order;
    # when multiple files share the same stem/index, prefer higher audio quality rank.
    pool.sort(key=lambda f: (_natural_key(f.name), -_audio_quality_rank(_ext_of(f.name)), -int(f.size or 0)))

    # If detail.tracks has a title for track_index, try title match first (punctuation-normalized)
    want_title = _detail_track_title(detail, track_index)
    if want_title:
        for idx, f in enumerate(pool):
            if _title_matches(want_title, Path(f.name).stem):
                return idx, f

    idx = min(max(0, int(track_index)), len(pool) - 1)
    return idx, pool[idx]


def cache_direct_audio_once(
    url: str,
    filename: str,
    *,
    headers: dict[str, str] | None = None,
    mirror_urls: Sequence[str] = (),
    provider: str = "",
    share_url: str = "",
    cache_identity: str = "",
    staging_dir: Path | None = None,
    known_size: int = 0,
    proxy: str | None = None,
    stop=None,
    timeout: float = 15.0,
    on_status: Callable[[str], None] | None = None,
    max_cache_bytes: int = MAX_ROLLING_CACHE_BYTES,
    max_cache_tracks: int = MAX_ROLLING_CACHE_TRACKS,
    extra_keep_paths: Iterable[Path | str] = (),
) -> dict[str, object]:
    """Download a direct audio file once via gentle single-connection streaming and mark atomically complete."""
    _check_stop(stop)
    base_dir = Path(staging_dir) if staging_dir is not None else default_hires_cache_dir()
    safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(filename or "track.flac").name) or "track.flac"
    plat = _detect_netdisk_provider([url, *mirror_urls, share_url], provider=provider)
    key = _stable_cache_key(url, safe_name, cache_identity=cache_identity)
    job_dir = base_dir / key
    extract_dir = job_dir / "extracted"
    target = extract_dir / safe_name

    if is_local_cache_complete(target):
        try:
            os.utime(target, None)
        except OSError:
            pass
        ext = _ext_of(target.name)
        return {
            "mode": "cached_lossless",
            "cache_hit": True,
            "complete": True,
            "local_path": str(target),
            "stream_url": target.resolve().as_uri(),
            "mime": mime_type_for_audio_ext(ext),
            "size": int(target.stat().st_size),
        }

    extract_dir.mkdir(parents=True, exist_ok=True)
    eff_workers = effective_netdisk_max_workers([url, *mirror_urls], provider=plat, requested_workers=1)
    kn = max(0, int(known_size or 0))
    written = _download_range_parallel(
        [url, *mirror_urls],
        0,
        kn if kn > 0 else 0,
        target,
        headers=headers,
        proxy=proxy,
        stop=stop,
        on_status=on_status,
        status_prefix="正在温和单线缓存无损音轨",
        timeout=timeout,
        max_workers=eff_workers,
        max_total_bytes=_MAX_SLICE_BYTES,
        provider=plat,
    )
    mark_local_cache_complete(target, source_key=cache_identity or key, expected_size=written)
    if share_url and plat and cache_identity:
        _record_share_local_cache_entry(
            base_dir,
            plat,
            share_url,
            cache_identity=cache_identity,
            filename=safe_name,
            job_key=key,
        )
    prune_hires_rolling_cache(
        base_dir,
        keep_paths=_merge_keep_paths(target, extra_keep_paths),
        max_bytes=max_cache_bytes,
        max_tracks=max_cache_tracks,
    )
    ext = _ext_of(target.name)
    return {
        "mode": "cached_lossless",
        "cache_hit": False,
        "complete": True,
        "local_path": str(target),
        "stream_url": target.resolve().as_uri(),
        "mime": mime_type_for_audio_ext(ext),
        "size": int(target.stat().st_size),
    }


def _resolve_cdn_link_with_mirrors(
    platform: str,
    url: str,
    access_code: str,
    target_file: NetdiskFile,
    *,
    cookie_spec=None,
    proxy: str | None = None,
    stop=None,
    resolver_factory=None,
    timeout: float = 15.0,
    use_session_cache: bool = True,
    session_cache_ttl_s: float = NETDISK_SESSION_CACHE_TTL_S,
) -> tuple[str, dict[str, str], tuple[str, ...]]:
    clean_url = router.unwrap_share_url(str(url or "").strip())
    plat = _detect_netdisk_provider([clean_url], provider=platform)
    if plat:
        cooled, rem = is_netdisk_provider_cooled_down(plat)
        if cooled:
            raise NetdiskRateLimitError(
                plat,
                rem,
                cooldown_s=_get_netdisk_cooldown_duration(plat),
                reason=get_netdisk_cooldown_reason(plat),
            )

    code = str(access_code or "").strip() or pwd_from_query(clean_url)
    base_plat, base_url, norm_code = _normalize_share_cache_key(plat or platform, clean_url, code)
    file_ident = _netdisk_file_identity(target_file)
    auth_sig = _cookie_spec_fingerprint(cookie_spec)
    dlink_cache_key = (base_plat, base_url, norm_code, file_ident, str(proxy or ""), auth_sig)
    if use_session_cache:
        cached = _get_cached_dlink(dlink_cache_key, resolver_factory)
        if cached is not None:
            return cached

    if plat:
        _NETDISK_PACER.acquire(plat, stop=stop)

    sess = requests.Session()
    sess.trust_env = False
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    if cookie_spec:
        netdisk_preview.apply_cookie_spec(sess, cookie_spec)

    observed_rl: dict[str, object] = {"status": 0, "errno": None, "reason": ""}

    def _observe_response(resp, *_args, **_kwargs):
        try:
            sc = int(getattr(resp, "status_code", 0) or 0)
            if sc in NETDISK_RATE_LIMIT_HTTP_STATUSES:
                observed_rl["status"] = sc
                observed_rl["reason"] = f"HTTP {sc}"
                return
            ct = str(getattr(resp, "headers", {}).get("Content-Type", "") or "").lower()
            if "json" in ct or "text" in ct:
                raw_c = getattr(resp, "content", None)
                if isinstance(raw_c, (bytes, bytearray)) and len(raw_c) <= 8192:
                    hit, why = detect_netdisk_rate_limit(body=bytes(raw_c))
                    if hit:
                        observed_rl["reason"] = why
                        try:
                            parsed = json.loads(raw_c.decode("utf-8", "ignore"))
                            if isinstance(parsed, dict):
                                ev = parsed.get("errno")
                                if isinstance(ev, int) and ev in BAIDU_RATE_LIMIT_ERRNOS:
                                    observed_rl["errno"] = ev
                        except ValueError:
                            pass
        except Exception:  # noqa: BLE001
            pass

    sess.hooks["response"].append(_observe_response)

    def _check():
        _check_stop(stop)

    http = NetdiskHttp(sess, check=_check, timeout=timeout)
    resolver = (
        resolver_factory(platform, clean_url, http)
        if callable(resolver_factory)
        else netdisk_preview._make_resolver(platform, clean_url, http)
    )
    try:
        share = resolver.open_session(clean_url, code)
        link = resolver.download_link(share, target_file)
        if isinstance(link, dict):
            cdn_url = str(link.get("url") or "")
            cdn_headers = {str(k): str(v) for k, v in (link.get("headers") or {}).items()}
            raw_mirrors = link.get("mirrors") or ()
        else:
            cdn_url = str(getattr(link, "url", "") or "")
            cdn_headers = {str(k): str(v) for k, v in (getattr(link, "headers", None) or {}).items()}
            raw_mirrors = getattr(link, "mirrors", ()) or ()
        if not cdn_url:
            raise ValueError("网盘未返回有效直链地址")
        mirrors = tuple(dict.fromkeys(str(m).strip() for m in raw_mirrors if str(m or "").strip()))
        if use_session_cache:
            _put_cached_dlink(
                dlink_cache_key,
                cdn_url,
                cdn_headers,
                mirrors,
                resolver_factory,
                ttl_s=session_cache_ttl_s,
            )
        return cdn_url, cdn_headers, mirrors
    except NetdiskRateLimitError:
        raise
    except Exception as exc:
        obs_status = int(observed_rl["status"] or 0) or None
        obs_errno = observed_rl["errno"] if isinstance(observed_rl["errno"], int) else None
        rl_hit, rl_reason = detect_netdisk_rate_limit(
            status_code=obs_status,
            exc=exc,
            baidu_errno=obs_errno,
        )
        if not rl_hit and observed_rl["reason"]:
            rl_hit, rl_reason = True, str(observed_rl["reason"])
        if rl_hit and plat:
            trip_netdisk_provider_cooldown(plat, NETDISK_COOLDOWN_DEFAULT_S, reason=rl_reason)
            raise NetdiskRateLimitError(
                plat,
                NETDISK_COOLDOWN_DEFAULT_S,
                cooldown_s=NETDISK_COOLDOWN_DEFAULT_S,
                reason=rl_reason,
                status_code=obs_status or 0,
                baidu_errno=obs_errno,
            ) from exc
        raise
    finally:
        sess.close()


def _resolve_cdn_link(
    platform: str,
    url: str,
    access_code: str,
    target_file: NetdiskFile,
    *,
    cookie_spec=None,
    proxy: str | None = None,
    stop=None,
    resolver_factory=None,
    timeout: float = 15.0,
) -> tuple[str, dict[str, str]]:
    cdn_url, cdn_headers, _mirrors = _resolve_cdn_link_with_mirrors(
        platform,
        url,
        access_code,
        target_file,
        cookie_spec=cookie_spec,
        proxy=proxy,
        stop=stop,
        resolver_factory=resolver_factory,
        timeout=timeout,
    )
    return cdn_url, cdn_headers


def _register_with_cinema_proxy(
    cinema_proxy,
    cdn_url: str,
    *,
    headers: dict[str, str],
    force_ffmpeg_wav: bool,
    proxy: str | None = None,
    ext: str = "",
) -> str:
    reg_fn = getattr(cinema_proxy, "register_audio_stream", None)
    if not callable(reg_fn):
        return cdn_url
    kwargs: dict[str, object] = {
        "headers": headers,
        "force_ffmpeg_wav": force_ffmpeg_wav,
    }
    try:
        sig = inspect.signature(reg_fn)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if "proxy" in sig.parameters or has_var_kw:
            kwargs["proxy"] = proxy
        if ext and ("ext" in sig.parameters or has_var_kw):
            kwargs["ext"] = ext
    except (TypeError, ValueError):
        pass
    return str(reg_fn(cdn_url, **kwargs))


def _call_list_files(
    list_files_fn,
    url: str,
    access_code: str,
    *,
    cookie_spec=None,
    proxy: str | None = None,
    stop=None,
    resolver_factory=None,
    platform: str = "",
    use_session_cache: bool = True,
    session_cache_ttl_s: float = NETDISK_SESSION_CACHE_TTL_S,
):
    plat = _detect_netdisk_provider([url], provider=platform)
    if plat:
        cooled, rem = is_netdisk_provider_cooled_down(plat)
        if cooled:
            raise NetdiskRateLimitError(
                plat,
                rem,
                cooldown_s=_get_netdisk_cooldown_duration(plat),
                reason=get_netdisk_cooldown_reason(plat),
            )

    base_plat, base_url, norm_code = _normalize_share_cache_key(plat or platform, url, access_code)
    auth_sig = _cookie_spec_fingerprint(cookie_spec)
    cache_key = (base_plat, base_url, norm_code, str(proxy or ""), auth_sig)
    if use_session_cache:
        cached = _get_cached_share_listing(cache_key, list_files_fn)
        if cached is not None:
            return cached

    if plat:
        _NETDISK_PACER.acquire(plat, stop=stop)

    try:
        if not callable(list_files_fn):
            preview = netdisk_preview.list_share_files(
                url,
                access_code,
                proxy=proxy,
                cookie_spec=cookie_spec,
                stop=stop,
                resolver_factory=resolver_factory,
            )
        else:
            all_kwargs = {
                "cookie_spec": cookie_spec,
                "proxy": proxy,
                "stop": stop,
                "resolver_factory": resolver_factory,
            }
            try:
                sig = inspect.signature(list_files_fn)
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                accepted = all_kwargs if has_var_kw else {k: v for k, v in all_kwargs.items() if k in sig.parameters}
                preview = list_files_fn(url, access_code, **accepted)
            except (TypeError, ValueError):
                preview = list_files_fn(url, access_code)
    except NetdiskRateLimitError:
        raise
    except Exception as exc:
        rl_hit, rl_reason = detect_netdisk_rate_limit(exc=exc)
        if rl_hit and plat:
            trip_netdisk_provider_cooldown(plat, NETDISK_COOLDOWN_DEFAULT_S, reason=rl_reason)
            raise NetdiskRateLimitError(
                plat,
                NETDISK_COOLDOWN_DEFAULT_S,
                cooldown_s=NETDISK_COOLDOWN_DEFAULT_S,
                reason=rl_reason,
            ) from exc
        raise

    if use_session_cache:
        _put_cached_share_listing(cache_key, preview, list_files_fn, ttl_s=session_cache_ttl_s)
    return preview


def resolve_direct_hires_stream(
    detail: HiResAlbumDetail,
    *,
    track_index: int = 0,
    preferred_platforms: Iterable[str] = (),
    allow_audition_fallback: bool = True,
    settings=None,
    cinema_proxy=None,
    staging_dir: Path | None = None,
    stop=None,
    list_files_fn=None,
    resolver_factory=None,
    http_range_get=None,
    download_fn=None,
    on_status: Callable[[str], None] | None = None,
    extra_keep_paths: Iterable[Path | str] = (),
) -> dict[str, object]:
    """Resolve the highest-bitrate playable stream for a Hi-Res album.

    Path A: Unpacked lossless/audio files inside a netdisk share -> authenticated CDN URL
            registered via ``cinema_proxy.register_audio_stream`` when available
            (``mode="direct_lossless"``; rolling single-track transfer-locate-delete on Baidu).
    Path B: Archive (.zip/.rar/.7z) inside a netdisk share -> Range EOCD inspection +
            single-track HTTP Range ZIP slice extraction (with rolling LRU disk cap) into
            ``%LOCALAPPDATA%\\Temp\\og\\hires_cache\\`` (``mode="cached_lossless"``).
    Fallback: Falls back to ``detail.audition_url`` when ``allow_audition_fallback=True``,
              otherwise returns ``mode="unavailable"`` with ``login_hint`` and ``reason``.
    """
    _check_stop(stop)
    ranked = _rank_mirrors(detail.mirrors, preferred_platforms=preferred_platforms, settings=settings)
    base_dir = Path(staging_dir) if staging_dir is not None else default_hires_cache_dir()
    last_failed_platform = ""
    last_error = ""
    last_error_code = ""
    rate_limited_platform = ""
    rate_limited_remaining = 0.0
    rate_limited_message = ""

    for mirror in ranked:
        _check_stop(stop)
        plat = mirror.platform.lower()
        plat_label = mirror.platform_label or plat
        cookie_spec = _safe_cookie_spec(settings, plat)
        has_auth = has_netdisk_auth(settings, plat)
        access_code = str(mirror.access_code or "").strip() or pwd_from_query(mirror.url)

        # Download-once local persistence: hit completed local cache BEFORE any cooldown or netdisk API call!
        pre_cached = _load_share_completed_track_hit(
            base_dir,
            plat,
            mirror.url,
            detail,
            track_index,
            cinema_proxy=cinema_proxy,
            extra_keep_paths=extra_keep_paths,
        )
        if pre_cached is not None:
            pre_cached["platform"] = plat
            pre_cached["mirror"] = mirror
            return pre_cached

        # Instant 60s anti-ban circuit breaker: NEVER hit a cooled-down netdisk provider!
        cooled, rem_s = is_netdisk_provider_cooled_down(plat)
        if cooled:
            rl_msg = format_netdisk_rate_limit_message(plat, _get_netdisk_cooldown_duration(plat))
            if not rate_limited_platform:
                rate_limited_platform = plat
                rate_limited_remaining = rem_s
                rate_limited_message = rl_msg
            last_failed_platform = plat
            last_error = rl_msg
            last_error_code = "rate_limited"
            _emit_status(on_status, rl_msg)
            continue

        # If a platform requires login and caller explicitly passed settings with no cookie/token
        # AND no custom offline test hooks are injected, record login hint and try next mirror.
        if (
            settings is not None
            and not has_auth
            and plat not in LOGIN_FREE_PLATFORMS
            and list_files_fn is None
            and resolver_factory is None
        ):
            last_failed_platform = plat
            last_error = f"{plat_label} 尚未登录，无法获取原盘直链"
            continue

        if list_files_fn is not None or resolver_factory is not None:
            proxy_candidates: list[str | None] = [_safe_proxy_for(settings, plat)]
        else:
            proxy_candidates = _candidate_proxies_for(settings, plat)

        for p_idx, proxy in enumerate(proxy_candidates):
            _check_stop(stop)
            try:
                if p_idx == 0:
                    _emit_status(on_status, f"正在连接{plat_label}读取原盘目录…")
                else:
                    _emit_status(on_status, f"直连受限，正在通过代理重试{plat_label}…")
                preview = _call_list_files(
                    list_files_fn,
                    mirror.url,
                    access_code,
                    cookie_spec=cookie_spec,
                    proxy=proxy,
                    stop=stop,
                    resolver_factory=resolver_factory,
                    platform=plat,
                )
                files = list(getattr(preview, "files", ()) or ())
                if not files:
                    last_failed_platform = plat
                    last_error = "网盘分享目录为空"
                    break

                # Path A: Unpacked audio files in share (rolling single-track transfer & direct stream)
                audio_files = [f for f in files if not getattr(f, "is_dir", False) and _ext_of(f.name) in ALL_AUDIO_EXTS]
                if audio_files:
                    chosen_idx, chosen_file = _select_audio_file(audio_files, detail, track_index)
                    ext = _ext_of(chosen_file.name)
                    _emit_status(on_status, f"正在获取{plat_label}滚动直链（零占空间自动清理）…")
                    cdn_url, cdn_headers = _resolve_cdn_link(
                        plat,
                        mirror.url,
                        access_code,
                        chosen_file,
                        cookie_spec=cookie_spec,
                        proxy=proxy,
                        stop=stop,
                        resolver_factory=resolver_factory,
                    )
                    force_wav = ext in FFMPEG_WAV_TRANSCODE_EXTS
                    stream_url = (
                        _register_with_cinema_proxy(
                            cinema_proxy,
                            cdn_url,
                            headers=cdn_headers,
                            force_ffmpeg_wav=force_wav,
                            proxy=proxy,
                            ext=ext,
                        )
                        if cinema_proxy is not None
                        else cdn_url
                    )
                    display_title = _detail_track_title(detail, track_index) or Path(chosen_file.name).stem
                    return {
                        "mode": "direct_lossless",
                        "rolling": True,
                        "stream_url": stream_url,
                        "upstream_url": cdn_url,
                        "mime": mime_type_for_audio_ext(ext),
                        "headers": cdn_headers,
                        "track": {
                            "index": chosen_idx + 1,
                            "title": display_title,
                            "name": chosen_file.name,
                            "ext": ext,
                            "mime": mime_type_for_audio_ext(ext),
                            "size": int(getattr(chosen_file, "size", 0) or 0),
                        },
                        "quality": _quality_for_ext(ext, fallback=detail.quality),
                        "platform": plat,
                        "mirror": mirror,
                        "force_ffmpeg_wav": force_wav,
                    }

                # Path B: Archive (.zip / .rar / .7z) in share (prefer single-track HTTP Range ZIP slice)
                archives = [f for f in files if not getattr(f, "is_dir", False) and _ext_of(f.name) in ARCHIVE_EXTS]
                if archives:
                    archives.sort(key=lambda f: (_ext_of(f.name) != "zip", -int(getattr(f, "size", 0) or 0)))
                    arch = archives[0]
                    share_base = router.unwrap_share_url(str(mirror.url or "").strip()).split("?", 1)[0]
                    arch_id = str(getattr(arch, "fid", "") or getattr(arch, "token", "") or arch.name)
                    arch_size = int(getattr(arch, "size", 0) or 0)
                    cache_ident = f"{plat}|{share_base}|{arch_id}|{arch_size}"

                    cached_hit = _load_cached_track_hit(
                        base_dir,
                        cache_ident,
                        arch.name,
                        detail,
                        track_index,
                        cinema_proxy=cinema_proxy,
                        extra_keep_paths=extra_keep_paths,
                    )
                    if cached_hit is not None:
                        _record_share_local_cache_entry(
                            base_dir,
                            plat,
                            mirror.url,
                            cache_identity=cache_ident,
                            filename=arch.name,
                        )
                        cached_hit["platform"] = plat
                        cached_hit["mirror"] = mirror
                        return cached_hit

                    _emit_status(on_status, f"正在获取{plat_label}滚动直链（零占空间自动清理）…")
                    cdn_url, cdn_headers, cdn_mirrors = _resolve_cdn_link_with_mirrors(
                        plat,
                        mirror.url,
                        access_code,
                        arch,
                        cookie_spec=cookie_spec,
                        proxy=proxy,
                        stop=stop,
                        resolver_factory=resolver_factory,
                    )
                    job_dir = base_dir / _stable_cache_key(cdn_url, arch.name, cache_identity=cache_ident)
                    eff_workers = effective_netdisk_max_workers([cdn_url, *cdn_mirrors], provider=plat)
                    zip_tracks: list[dict[str, object]] = []
                    if _ext_of(arch.name) == "zip":
                        cached_cd = _load_zip_cd_cache(job_dir, arch.name, arch_size)
                        if cached_cd is not None:
                            zip_tracks = cached_cd
                        else:
                            _emit_status(on_status, "正在读取 ZIP 中央目录曲目偏移…")
                            try:
                                zip_tracks = inspect_remote_zip_tracks(
                                    cdn_url,
                                    headers=cdn_headers,
                                    http_range_get=http_range_get,
                                    proxy=proxy,
                                    file_size=arch_size,
                                    stop=stop,
                                    provider=plat,
                                )
                                if zip_tracks:
                                    _save_zip_cd_cache(job_dir, arch.name, arch_size, zip_tracks)
                            except NetdiskRateLimitError:
                                raise
                            except Exception:  # noqa: BLE001
                                zip_tracks = []

                    unpacked: dict[str, object] | None = None
                    if _ext_of(arch.name) == "zip" and any(e.get("is_audio") for e in zip_tracks):
                        try:
                            unpacked = unpack_single_zip_track_via_range(
                                cdn_url,
                                zip_tracks,
                                detail=detail,
                                track_index=track_index,
                                filename=arch.name,
                                headers=cdn_headers,
                                mirror_urls=cdn_mirrors,
                                unzip_password=mirror.unzip_password,
                                cache_identity=cache_ident,
                                staging_dir=base_dir,
                                cinema_proxy=cinema_proxy,
                                stop=stop,
                                http_range_get=http_range_get,
                                proxy=proxy,
                                on_status=on_status,
                                max_workers=eff_workers,
                                extra_keep_paths=extra_keep_paths,
                                provider=plat,
                            )
                        except NetdiskRateLimitError:
                            raise
                        except TimeoutError:
                            # Never download the entire ZIP when a single-track slice already hit the speed/ETA cap.
                            raise
                        except (archive_extract.SplitArchiveIncompleteError, ArchiveParseError):
                            raise
                        except ValueError as slice_exc:
                            # Password/split/CUE errors must surface immediately instead of downloading the whole archive.
                            if "密码" in str(slice_exc) or "分卷" in str(slice_exc):
                                raise
                            unpacked = None
                        except Exception as slice_exc:  # noqa: BLE001
                            rl_hit, rl_reason = detect_netdisk_rate_limit(exc=slice_exc)
                            if rl_hit:
                                trip_netdisk_provider_cooldown(plat, NETDISK_COOLDOWN_DEFAULT_S, reason=rl_reason)
                                raise NetdiskRateLimitError(
                                    plat,
                                    NETDISK_COOLDOWN_DEFAULT_S,
                                    cooldown_s=NETDISK_COOLDOWN_DEFAULT_S,
                                    reason=rl_reason,
                                ) from slice_exc
                            _log.debug("Single-track ZIP Range slice fell back to full unpack: %s", slice_exc)
                            unpacked = None

                    if unpacked is None:
                        unpacked = progressive_unpack_first_track(
                            cdn_url,
                            filename=arch.name,
                            headers=cdn_headers,
                            mirror_urls=cdn_mirrors,
                            unzip_password=mirror.unzip_password,
                            track_index=track_index,
                            detail=detail,
                            cache_identity=cache_ident,
                            staging_dir=base_dir,
                            cinema_proxy=cinema_proxy,
                            stop=stop,
                            download_fn=download_fn,
                            proxy=proxy,
                            known_size=arch_size,
                            on_status=on_status,
                            max_workers=eff_workers,
                            extra_keep_paths=extra_keep_paths,
                            provider=plat,
                        )
                    _record_share_local_cache_entry(
                        base_dir,
                        plat,
                        mirror.url,
                        cache_identity=cache_ident,
                        filename=arch.name,
                    )
                    unpacked["platform"] = plat
                    unpacked["mirror"] = mirror
                    if zip_tracks:
                        unpacked["zip_tracks"] = zip_tracks
                    if detail.quality is not None:
                        unpacked["quality"] = detail.quality
                    return unpacked

                last_failed_platform = plat
                last_error = "网盘分享中未发现音频文件或压缩包"
                break
            except NetdiskRateLimitError as exc:
                cooled_now, rem_now = is_netdisk_provider_cooled_down(plat)
                if not cooled_now:
                    trip_netdisk_provider_cooldown(
                        plat,
                        exc.cooldown_s or NETDISK_COOLDOWN_DEFAULT_S,
                        reason=exc.reason or "rate_limited",
                    )
                    cooled_now, rem_now = is_netdisk_provider_cooled_down(plat)
                rl_msg = format_netdisk_rate_limit_message(plat, _get_netdisk_cooldown_duration(plat))
                if not rate_limited_platform:
                    rate_limited_platform = plat
                    rate_limited_remaining = rem_now if cooled_now else exc.remaining_s
                    rate_limited_message = rl_msg
                last_failed_platform = plat
                last_error = rl_msg
                last_error_code = "rate_limited"
                _emit_status(on_status, rl_msg)
                break
            except TimeoutError as exc:
                last_failed_platform = plat
                last_error = str(exc)
                # Speed/ETA cap is terminal for this mirror; do not burn another budget via proxy.
                if "限速" in last_error or "整包" in last_error:
                    break
                continue
            except Exception as exc:  # noqa: BLE001
                rl_hit, rl_reason = detect_netdisk_rate_limit(exc=exc)
                if rl_hit:
                    trip_netdisk_provider_cooldown(plat, NETDISK_COOLDOWN_DEFAULT_S, reason=rl_reason)
                    _c, rem_now = is_netdisk_provider_cooled_down(plat)
                    rl_msg = format_netdisk_rate_limit_message(plat, NETDISK_COOLDOWN_DEFAULT_S)
                    if not rate_limited_platform:
                        rate_limited_platform = plat
                        rate_limited_remaining = rem_now
                        rate_limited_message = rl_msg
                    last_failed_platform = plat
                    last_error = rl_msg
                    last_error_code = "rate_limited"
                    _emit_status(on_status, rl_msg)
                    break
                last_failed_platform = plat
                last_error = str(exc)
                last_error_code = str(classify_parse_failure(exc).get("code") or "")
                err_name = type(exc).__name__
                if (
                    err_name in ("NeedLoginError", "PermanentError", "NetdiskPasswordRequired", "SplitArchiveIncompleteError", "ArchiveParseError")
                    or "密码" in last_error
                    or "分卷" in last_error
                    or "CUE" in last_error.upper()
                    or "取消" in last_error
                ):
                    break
                continue

    use_rate_limited = bool(
        rate_limited_platform
        and (
            not last_error
            or last_error_code in ("", "rate_limited")
            or "尚未登录" in last_error
        )
    )
    final_platform = rate_limited_platform if use_rate_limited else (last_failed_platform or (ranked[0].platform if ranked else ""))
    final_reason = rate_limited_message if use_rate_limited else last_error
    final_code = "rate_limited" if use_rate_limited else last_error_code

    # Clean fallback to audition stream when explicitly permitted
    if allow_audition_fallback and detail.audition_url:
        aud_ext = _ext_of(urlsplit(detail.audition_url).path) or "mp3"
        out_fb: dict[str, object] = {
            "mode": "audition_fallback",
            "stream_url": detail.audition_url,
            "headers": {},
            "track": {
                "index": max(1, int(track_index) + 1),
                "title": _detail_track_title(detail, track_index) or detail.title,
                "name": f"{detail.title}.{aud_ext}",
                "ext": aud_ext,
                "size": 0,
            },
            "quality": AudioQuality(codec=aud_ext, container=aud_ext, lossless=False, label="站内试听", verified=False),
            "login_hint": final_platform,
            "reason": final_reason or "网盘未登录或暂不可直连，已自动回退至站内试听流",
            "rate_limited": bool(rate_limited_platform),
        }
        if rate_limited_platform:
            out_fb["error_code"] = "rate_limited"
            out_fb["provider"] = rate_limited_platform
            out_fb["cooldown_remaining_s"] = round(rate_limited_remaining, 2)
            out_fb["message"] = rate_limited_message
        return out_fb

    out_unavail: dict[str, object] = {
        "mode": "unavailable",
        "stream_url": "",
        "headers": {},
        "track": None,
        "quality": None,
        "login_hint": final_platform,
        "reason": final_reason or "暂无可播放的音频流",
        "error_code": final_code,
        "rate_limited": bool(rate_limited_platform),
    }
    if rate_limited_platform:
        out_unavail["provider"] = rate_limited_platform
        out_unavail["cooldown_remaining_s"] = round(rate_limited_remaining, 2)
        out_unavail["message"] = rate_limited_message
    return out_unavail


def prefetch_next_hires_track(
    detail: HiResAlbumDetail,
    *,
    next_track_index: int,
    preferred_platforms: Iterable[str] = (),
    settings=None,
    staging_dir: Path | None = None,
    stop=None,
    list_files_fn=None,
    resolver_factory=None,
    http_range_get=None,
    extra_keep_paths: Iterable[Path | str] = (),
) -> bool:
    """Silently warm the next remote ZIP track into the bounded rolling cache window."""
    try:
        tracks = getattr(detail, "tracks", ()) or ()
        if next_track_index < 0 or (tracks and next_track_index >= len(tracks)):
            return False
        res = resolve_direct_hires_stream(
            detail,
            track_index=int(next_track_index),
            preferred_platforms=preferred_platforms,
            allow_audition_fallback=False,
            settings=settings,
            cinema_proxy=None,
            staging_dir=staging_dir,
            stop=stop,
            list_files_fn=list_files_fn,
            resolver_factory=resolver_factory,
            http_range_get=http_range_get,
            extra_keep_paths=extra_keep_paths,
        )
        return res.get("mode") in ("cached_lossless", "direct_lossless")
    except Exception:  # noqa: BLE001
        return False


def resolve_cue_virtual_track_audition(
    source_path: Path | str,
    track_index: int = 0,
    *,
    passwords: Iterable[str] = (),
    cinema_proxy=None,
    staging_dir: Path | None = None,
    stop=None,
) -> dict[str, object]:
    """Resolve exact ``[start_ms, end_ms)`` playback parameters for one CUE virtual track without splitting."""
    _check_stop(stop)
    path = Path(source_path)
    if not path.exists():
        raise ArchiveParseError("parse_failed", f"找不到 CUE 或专辑路径：{path.name}")

    parsed: dict[str, object]
    if path.is_file() and path.suffix.lower() == ".zip":
        base_dir = Path(staging_dir) if staging_dir is not None else default_hires_cache_dir()
        st = path.stat()
        key = _stable_cache_key("", path.name, cache_identity=f"local_zip|{path.resolve()}|{st.st_size}|{int(st.st_mtime)}")
        extract_dir = base_dir / key / "extracted"
        cue_files = sorted((p for p in extract_dir.rglob("*.cue") if p.is_file()), key=lambda p: str(p).casefold()) if extract_dir.is_dir() else []
        if not cue_files or not _scan_extracted_audio(extract_dir):
            cand_pwds = list(_candidate_passwords("", path.name))
            for raw_p in passwords:
                clean_p = str(raw_p or "").strip()
                if clean_p and clean_p not in cand_pwds:
                    cand_pwds.insert(0, clean_p)
            extract_dir.mkdir(parents=True, exist_ok=True)
            archive_extract.extract_archive_with_passwords(path, extract_dir, passwords=cand_pwds)
            cue_files = sorted((p for p in extract_dir.rglob("*.cue") if p.is_file()), key=lambda p: str(p).casefold())
        if not cue_files:
            raise ArchiveParseError("malformed_cue", "压缩包中未找到可解析的 CUE 分轨表")
        parsed = parse_virtual_cue_tracks(cue_files[0].read_bytes()[: 2 * 1024 * 1024], cue_path=cue_files[0])
    elif path.is_dir():
        cue_files = sorted((p for p in path.rglob("*.cue") if p.is_file()), key=lambda p: str(p).casefold())
        if not cue_files:
            raise ArchiveParseError("malformed_cue", "目录中未找到 .cue 分轨文件")
        parsed = parse_virtual_cue_tracks(cue_files[0].read_bytes()[: 2 * 1024 * 1024], cue_path=cue_files[0])
    else:
        parsed = inspect_local_archive_or_cue(path, passwords=passwords, stop=stop)

    cue_tracks = list(parsed.get("tracks") or ())
    if not cue_tracks:
        raise ArchiveParseError("malformed_cue", "CUE 分轨表中未找到有效虚拟音轨")

    c_idx = min(max(0, int(track_index)), len(cue_tracks) - 1)
    chosen = dict(cue_tracks[c_idx])
    local_audio = str(chosen.get("local_path") or parsed.get("audio_path") or "").strip()
    if not local_audio or not Path(local_audio).is_file():
        raise ArchiveParseError(
            "parse_failed",
            "未找到 CUE 关联的整轨无损音频文件（.flac / .wav / .ape）",
            action_hint="请确保整轨音频文件与 .cue 位于同一目录后重试",
        )
    audio_p = Path(local_audio).resolve()
    ext = _ext_of(audio_p.name)
    probed_info = probe_audio_header_info(audio_p)
    force_wav = ext in FFMPEG_WAV_TRANSCODE_EXTS
    stream_url = (
        _register_with_cinema_proxy(cinema_proxy, str(audio_p), headers={}, force_ffmpeg_wav=True, ext=ext)
        if (force_wav and cinema_proxy is not None)
        else audio_p.as_uri()
    )
    start_ms = max(0, int(chosen.get("start_ms") or 0))
    end_ms = max(0, int(chosen.get("end_ms") or 0))
    dur_ms = max(0, end_ms - start_ms) if end_ms > start_ms else 0
    dur_s = int(chosen.get("duration_sec") or chosen.get("duration_s") or (round(dur_ms / 1000.0) if dur_ms > 0 else 0))
    base_q = _quality_for_ext(ext)
    sr_val = int(probed_info.get("sample_rate") or 0)
    bd_val = int(probed_info.get("bit_depth") or 0)
    safe_sr = sr_val if (1 <= sr_val <= MAX_SAMPLE_RATE) else base_q.sample_rate
    safe_bd = bd_val if (1 <= bd_val <= MAX_BIT_DEPTH) else base_q.bit_depth
    codec_name = str(probed_info.get("codec") or base_q.codec)
    quality = AudioQuality(
        codec=codec_name,
        container=base_q.container,
        sample_rate=safe_sr,
        bit_depth=safe_bd,
        lossless=base_q.lossless,
        label=base_q.label,
        verified=bool(sr_val or bd_val) and codec_name != "wavpack",
    )
    return {
        "mode": "cue_virtual_lossless",
        "encoding": str(parsed.get("encoding") or ""),
        "album": str(parsed.get("album") or ""),
        "artist": str(chosen.get("performer") or parsed.get("artist") or ""),
        "local_path": str(audio_p),
        "stream_url": stream_url,
        "mime": mime_type_for_audio_ext(ext),
        "cue_path": str(chosen.get("cue_path") or parsed.get("cue_path") or ""),
        "start_ms": start_ms,
        "end_ms": end_ms,
        "cue_start_ms": start_ms,
        "cue_end_ms": end_ms,
        "duration_ms": dur_ms,
        "duration_s": dur_s,
        "track": chosen,
        "cue_tracks": cue_tracks,
        "quality": quality,
        "sample_rate": sr_val,
        "bit_depth": bd_val,
        "codec": str(probed_info.get("codec") or base_q.codec),
        "force_ffmpeg_wav": force_wav,
    }


__all__ = [
    "ALL_AUDIO_EXTS",
    "ARCHIVE_EXTS",
    "AUDIO_MIME_BY_EXT",
    "ArchiveParseError",
    "BAIDU_RATE_LIMIT_ERRNOS",
    "BoundedChunkBuffer",
    "DEFAULT_NETDISK_API_PACING_S",
    "DEFAULT_PLATFORM_ORDER",
    "FFMPEG_WAV_TRANSCODE_EXTS",
    "LOSSLESS_AUDIO_EXTS",
    "LOSSY_AUDIO_EXTS",
    "MAX_INMEM_CHUNK_BUFFER_BYTES",
    "MAX_INMEM_SINGLE_CHUNK_BYTES",
    "MAX_PROBE_BUFFER_BYTES",
    "MAX_ROLLING_CACHE_BYTES",
    "MAX_ROLLING_CACHE_TRACKS",
    "NETDISK_COOLDOWN_DEFAULT_S",
    "NETDISK_GENTLE_MAX_SEG_BYTES",
    "NETDISK_GENTLE_MIN_SEG_BYTES",
    "NETDISK_RATE_LIMIT_HTTP_STATUSES",
    "NETDISK_SESSION_CACHE_TTL_S",
    "NETDISK_SINGLE_CONN_PROVIDERS",
    "NetdiskRateLimitError",
    "cache_direct_audio_once",
    "classify_parse_failure",
    "clear_chunk_buffer_cache",
    "clear_netdisk_session_cache",
    "cue_timecode_to_ms",
    "decode_cue_bytes_detected",
    "default_hires_cache_dir",
    "detect_netdisk_rate_limit",
    "effective_netdisk_max_workers",
    "expand_extracted_cue_chapters",
    "format_netdisk_rate_limit_message",
    "get_chunk_buffer_stats",
    "get_netdisk_api_pacing_interval",
    "get_netdisk_cooldown_reason",
    "get_netdisk_session_cache_stats",
    "has_netdisk_auth",
    "infer_netdisk_provider_from_url",
    "inspect_local_archive_or_cue",
    "inspect_remote_zip_tracks",
    "is_local_cache_complete",
    "is_lossless_audio_ext",
    "is_netdisk_provider_cooled_down",
    "is_supported_audio_ext",
    "mark_local_cache_complete",
    "mime_type_for_audio_ext",
    "parse_cue_bytes_strict",
    "parse_virtual_cue_tracks",
    "prefetch_next_hires_track",
    "prepare_auto_download",
    "probe_audio_duration_ms",
    "probe_audio_header_info",
    "progressive_unpack_first_track",
    "prune_hires_rolling_cache",
    "reset_netdisk_antiban_state",
    "reset_netdisk_cooldowns",
    "reset_netdisk_pacing",
    "resolve_cue_virtual_track_audition",
    "resolve_direct_hires_stream",
    "set_netdisk_api_pacing_interval",
    "trip_netdisk_provider_cooldown",
    "unpack_single_zip_track_via_range",
]
