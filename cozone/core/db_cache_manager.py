"""Portal-dedicated local cache and download engine (v1.1.4).

Pure stdlib + ``requests`` + ``certifi`` + ``yt_dlp.aes`` + ``cozone.core.*`` —
zero ``PySide6`` or ``pycryptodome`` imports so both Full and Lite builds remain
import-clean and headless-testable.
"""
from __future__ import annotations

import atexit
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
import hashlib
import inspect
import logging
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
import uuid
import zipfile

import certifi
import requests
from requests.adapters import HTTPAdapter

from . import durable, settings
from .live_ffmpeg_bridge import ffmpeg_creationflags, resolve_ffmpeg_exe
from .vhub_models import (
    DEFAULT_DESKTOP_UA,
    _is_loopback_host,
    get_vhub_proxy_url,
    is_hls_url,
    validate_vhub_url,
)

logger = logging.getLogger(__name__)

_AES_CBC_DECRYPT_FN: Callable[[bytes, bytes, bytes], bytes] | None = None


def _aes_cbc_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    """Lazy wrapper around ``yt_dlp.aes.aes_cbc_decrypt_bytes`` to avoid cold-importing yt_dlp."""
    global _AES_CBC_DECRYPT_FN
    override = globals().get("aes_cbc_decrypt_bytes")
    if callable(override):
        return override(data, key, iv)
    fn = _AES_CBC_DECRYPT_FN
    if fn is None:
        from yt_dlp.aes import aes_cbc_decrypt_bytes as _decrypt

        _AES_CBC_DECRYPT_FN = _decrypt
        fn = _decrypt
    return fn(data, key, iv)


def __getattr__(name: str) -> Any:
    if name == "aes_cbc_decrypt_bytes":
        global _AES_CBC_DECRYPT_FN
        if _AES_CBC_DECRYPT_FN is None:
            from yt_dlp.aes import aes_cbc_decrypt_bytes as _decrypt

            _AES_CBC_DECRYPT_FN = _decrypt
        return _AES_CBC_DECRYPT_FN
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

CACHE_STATE_FILENAME = "db_cache_state.json"
HLS_SEGMENT_WORKERS = 4
HLS_MANIFEST_FILENAME = "segment_manifest.part.json"
MIN_FREE_DISK_BYTES = 128 * 1024 * 1024
LOW_DISK_WARN_BYTES = 2 * (1024 ** 3)

SECTION_SUBFOLDERS: dict[str, str] = {
    "vhub": "聚合视频",
    "p5vod": "精选专线",
    "comic": "漫画",
    "detail": "详情",
    "javdb": "影库视频",
}

SECTION_FILTER_ALIASES: dict[str, frozenset[str]] = {
    "detail": frozenset({"detail", "javdb"}),
}

_STATE_SCHEMA_VERSION = 1
_VALID_STATUSES = frozenset({"queued", "running", "paused", "completed", "failed", "canceled"})
_VALID_KINDS = frozenset({"video", "comic"})
_VALID_COMIC_FORMATS = frozenset({"cbz", "folder"})

_STATUS_SORT_RANK: dict[str, int] = {
    "running": 0,
    "queued": 1,
    "paused": 2,
    "failed": 3,
    "completed": 4,
    "canceled": 5,
}

_WIN_ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]+')
_WIN_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_SENSITIVE_HEADER_NAMES = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "token",
        "x-token",
        "x-auth-token",
        "x-access-token",
        "x-api-key",
        "api-key",
        "x-session-token",
        "x-csrf-token",
        "x-xsrf-token",
    }
)
_SENSITIVE_HEADER_TOKEN_RE = re.compile(
    r"(?:authorization|cookie|token|secret|passwd|password|credential|apikey|api[-_]?key|bearer|session)"
    r"|(?:^|[-_])(auth|sig|sign|jwt|oauth|csrf|xsrf|sid)(?:$|[-_])",
    re.IGNORECASE,
)
_SENSITIVE_QUERY_PARAM_RE = re.compile(
    r"(?:token|secret|passwd|password|cookie|apikey|api[-_]?key|credential|signature|oauth|jwt|bearer|hmac)"
    r"|(?:^|[-_])(auth|authorization|key|sig|sign|pass|pwd|session|sid|ticket|policy|expires|exp|hash|st|nonce)(?:$|[-_])",
    re.IGNORECASE,
)
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_BEARER_IN_TEXT_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_HDR_SECRET_IN_TEXT_RE = re.compile(
    r"\b(Authorization|Cookie|Set-Cookie|Token|X-Token|X-Auth-Token)\s*[:=]\s*[^\s,;\"']+",
    re.IGNORECASE,
)

_M3U8_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("([^"]*)"|([^,\s]*))')
_PICTURE_EXTS = frozenset({".jpg", ".jpeg", ".jfif", ".png", ".webp", ".gif", ".avif", ".bmp"})

_MAX_REDIRECTS = 5
_MAX_PLAYLIST_BYTES = 8 * 1024 * 1024
_MAX_COVER_BYTES = 8 * 1024 * 1024
_MAX_KEY_BYTES = 4096
_HTTP_TIMEOUT: tuple[float, float] = (6.0, 20.0)
_DIRECT_CHUNK_SIZE = 64 * 1024
_SEGMENT_RETRIES = 2
_FFMPEG_TIMEOUT_S = 180.0
_PROGRESS_NOTIFY_INTERVAL_S = 0.12


class _TaskInterrupted(Exception):
    """Internal control-flow signal when a running task is paused, canceled, or shutting down."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _clamp_int(value: Any, lo: int, hi: int, default: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = int(value)
    except (TypeError, ValueError):
        try:
            num = int(float(str(value).strip()))
        except (TypeError, ValueError):
            return default
    return max(lo, min(hi, num))


def _safe_nonneg_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, num)


def _safe_nonneg_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num) or num < 0.0:
        return default
    return num


def _short_hash(text: str) -> str:
    return hashlib.sha1(str(text or "").encode("utf-8", errors="replace")).hexdigest()[:8]


def _sanitize_filename(name: str, fallback: str = "item", *, max_len: int = 72) -> str:
    raw = str(name or "")
    cleaned = _WIN_ILLEGAL_CHARS_RE.sub("_", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    if not cleaned:
        cleaned = fallback
    head = cleaned.split(".", 1)[0].upper()
    if cleaned.upper() in _WIN_RESERVED_NAMES or head in _WIN_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    cleaned = cleaned.rstrip(" .")
    return cleaned or fallback


def _is_sensitive_header_name(name: str) -> bool:
    low = str(name or "").strip().lower()
    if not low:
        return True
    if low in _SENSITIVE_HEADER_NAMES:
        return True
    return bool(_SENSITIVE_HEADER_TOKEN_RE.search(low))


def _sanitize_url_for_disk(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        sp = urlsplit(raw)
    except ValueError:
        return ""
    scheme = (sp.scheme or "").lower()
    if scheme not in {"http", "https"} or not sp.hostname:
        return ""
    host = sp.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = sp.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    clean_query = ""
    if sp.query:
        kept: list[tuple[str, str]] = []
        for k, v in parse_qsl(sp.query, keep_blank_values=True):
            if _SENSITIVE_QUERY_PARAM_RE.search(k or ""):
                continue
            kept.append((k, v))
        if kept:
            clean_query = urlencode(kept, doseq=True)
    return urlunsplit((scheme, netloc, sp.path, clean_query, ""))


def _sanitize_headers_for_disk(headers: dict[str, str] | None) -> dict[str, str]:
    if not isinstance(headers, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in headers.items():
        key = str(k or "").strip()
        if not key or _is_sensitive_header_name(key):
            continue
        val = str(v or "").strip()
        if not val:
            continue
        if _BEARER_IN_TEXT_RE.search(val):
            continue
        if val.lower().startswith(("http://", "https://")):
            val = _sanitize_url_for_disk(val)
            if not val:
                continue
        out[key] = val
    return out


def _sanitize_error_for_disk(text: str) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    scrubbed = _URL_IN_TEXT_RE.sub(lambda m: _sanitize_url_for_disk(m.group(0)) or "<url>", raw)
    scrubbed = _BEARER_IN_TEXT_RE.sub("Bearer ***", scrubbed)
    scrubbed = _HDR_SECRET_IN_TEXT_RE.sub(lambda m: f"{m.group(1)}: ***", scrubbed)
    return scrubbed


def _format_size_short(num_bytes: int) -> str:
    val = float(max(0, int(num_bytes)))
    if val < 1024.0:
        return f"{int(val)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        val /= 1024.0
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}"
    return f"{val:.1f} TB"


class StreamingAes128Decryptor:
    """Incremental O(chunk_size) AES-128-CBC + PKCS#7 streaming decryptor."""

    def __init__(self, key: bytes, iv: bytes) -> None:
        if not isinstance(key, (bytes, bytearray)) or len(key) != 16:
            raise ValueError(f"HLS AES-128 密钥长度无效（{len(key) if isinstance(key, (bytes, bytearray)) else 0} 字节）")
        if not isinstance(iv, (bytes, bytearray)) or len(iv) != 16:
            raise ValueError(f"HLS AES-128 IV 长度无效（{len(iv) if isinstance(iv, (bytes, bytearray)) else 0} 字节）")
        self._key = bytes(key)
        self._iv = bytes(iv)
        self._carry = bytearray()
        self._total_in = 0
        self._finished = False

    def update(self, chunk: bytes) -> bytes:
        if self._finished:
            raise RuntimeError("AES-128 解密流已结束")
        if not chunk:
            return b""
        self._total_in += len(chunk)
        self._carry.extend(chunk)
        if len(self._carry) <= 16:
            return b""
        # Keep the final 1..16 bytes buffered until finalize() so PKCS#7 unpadding runs only on the last block.
        process_len = ((len(self._carry) - 1) // 16) * 16
        if process_len <= 0:
            return b""
        block = bytes(self._carry[:process_len])
        del self._carry[:process_len]
        plain = _aes_cbc_decrypt(block, self._key, self._iv)
        self._iv = block[-16:]
        return plain

    def finalize(self) -> bytes:
        if self._finished:
            return b""
        self._finished = True
        if self._total_in == 0:
            return b""
        if len(self._carry) != 16:
            raise RuntimeError("加密分片长度非 16 字节对齐")
        final_block = bytes(self._carry)
        self._carry.clear()
        return _pkcs7_unpad(_aes_cbc_decrypt(final_block, self._key, self._iv))


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(128 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def _normalize_origin(url: str) -> tuple[str, str, int] | None:
    raw = str(url or "").strip()
    if not raw:
        return None
    try:
        sp = urlsplit(raw)
        scheme = (sp.scheme or "").lower()
        host = (sp.hostname or "").strip().lower().rstrip(".")
        if scheme not in {"http", "https"} or not host:
            return None
        port = sp.port if sp.port is not None else (443 if scheme == "https" else 80)
        return (scheme, host, int(port))
    except ValueError:
        return None


def _detect_image_ext(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data.startswith(b"BM"):
        return ".bmp"
    return ".jpg"


def _pkcs7_unpad(data: bytes) -> bytes:
    if not data or (len(data) % 16) != 0:
        return data
    pad_len = data[-1]
    if 1 <= pad_len <= 16 and data[-pad_len:] == bytes([pad_len]) * pad_len:
        return data[:-pad_len]
    return data


def _path_exists_nonempty(path_str: str) -> Path | None:
    raw = str(path_str or "").strip()
    if not raw:
        return None
    p = Path(raw)
    try:
        if p.is_file():
            return p if p.stat().st_size > 0 else None
        if p.is_dir():
            with os.scandir(p) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_size > 0:
                            return p
                    except OSError:
                        continue
            return None
    except OSError:
        return None
    return None


def _parse_m3u8_attrs(attr_str: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for match in _M3U8_ATTR_RE.finditer(attr_str or ""):
        key = match.group(1).strip().upper()
        val = match.group(3) if match.group(3) is not None else (match.group(4) or "")
        out[key] = val.strip()
    return out


def _parse_byterange(spec: str, prev_end: int) -> tuple[int, int] | None:
    raw = str(spec or "").strip().strip('"')
    if not raw:
        return None
    if "@" in raw:
        len_s, off_s = raw.split("@", 1)
        try:
            length = int(len_s.strip())
            offset = int(off_s.strip())
        except ValueError:
            return None
    else:
        try:
            length = int(raw)
        except ValueError:
            return None
        offset = prev_end
    if length <= 0 or offset < 0:
        return None
    return (offset, length)


def _parse_hex_iv(iv_text: str) -> bytes | None:
    cleaned = str(iv_text or "").strip()
    if not cleaned:
        return None
    if cleaned.lower().startswith("0x"):
        cleaned = cleaned[2:]
    if not cleaned or not re.fullmatch(r"[0-9a-fA-F]+", cleaned):
        raise ValueError(f"无效的 HLS IV：{iv_text}")
    if len(cleaned) > 32:
        cleaned = cleaned[-32:]
    cleaned = cleaned.zfill(32)
    return bytes.fromhex(cleaned)


def _parse_content_range_total(header_val: str) -> int:
    # Example: "bytes 100-199/500" or "bytes */500"
    raw = str(header_val or "").strip()
    if "/" not in raw:
        return 0
    tail = raw.rsplit("/", 1)[-1].strip()
    if not tail or tail == "*":
        return 0
    try:
        val = int(tail)
        return val if val > 0 else 0
    except ValueError:
        return 0


def _invoke_page_fetcher(
    page_fetcher: Callable,
    progress_cb: Callable[[int, int], None],
    cancel_check: Callable[[], bool],
) -> Any:
    try:
        sig = inspect.signature(page_fetcher)
    except (TypeError, ValueError):
        return page_fetcher()
    pos_count = 0
    has_var_pos = False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_POSITIONAL:
            has_var_pos = True
        elif param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            pos_count += 1
    if has_var_pos or pos_count >= 2:
        return page_fetcher(progress_cb, cancel_check)
    if pos_count == 1:
        return page_fetcher(progress_cb)
    return page_fetcher()


@dataclass
class PortalCacheSettings:
    output_dir: str = ""
    organize_by_section: bool = True
    max_concurrent_tasks: int = 2
    segment_workers: int = HLS_SEGMENT_WORKERS
    remux_to_mp4: bool = True
    save_cover_sidecar: bool = True
    comic_format: str = "cbz"

    def __post_init__(self) -> None:
        self.output_dir = str(self.output_dir or "").strip()
        self.organize_by_section = bool(self.organize_by_section)
        self.max_concurrent_tasks = _clamp_int(self.max_concurrent_tasks, 1, 4, default=2)
        self.segment_workers = _clamp_int(self.segment_workers, 1, 16, default=HLS_SEGMENT_WORKERS)
        self.remux_to_mp4 = bool(self.remux_to_mp4)
        self.save_cover_sidecar = bool(self.save_cover_sidecar)
        fmt = str(self.comic_format or "cbz").strip().lower()
        self.comic_format = fmt if fmt in _VALID_COMIC_FORMATS else "cbz"

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_dir": self.output_dir,
            "organize_by_section": self.organize_by_section,
            "max_concurrent_tasks": self.max_concurrent_tasks,
            "segment_workers": self.segment_workers,
            "remux_to_mp4": self.remux_to_mp4,
            "save_cover_sidecar": self.save_cover_sidecar,
            "comic_format": self.comic_format,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "PortalCacheSettings":
        if not isinstance(data, dict):
            return cls()
        defaults = cls()
        return cls(
            output_dir=str(data.get("output_dir", defaults.output_dir) or "").strip(),
            organize_by_section=bool(data.get("organize_by_section", defaults.organize_by_section)),
            max_concurrent_tasks=_clamp_int(
                data.get("max_concurrent_tasks", defaults.max_concurrent_tasks),
                1,
                4,
                default=defaults.max_concurrent_tasks,
            ),
            segment_workers=_clamp_int(
                data.get("segment_workers", defaults.segment_workers),
                1,
                16,
                default=defaults.segment_workers,
            ),
            remux_to_mp4=bool(data.get("remux_to_mp4", defaults.remux_to_mp4)),
            save_cover_sidecar=bool(data.get("save_cover_sidecar", defaults.save_cover_sidecar)),
            comic_format=str(data.get("comic_format", defaults.comic_format) or defaults.comic_format),
        )


@dataclass
class PortalCacheTask:
    task_id: str
    section_key: str
    source_key: str
    item_id: str
    title: str
    kind: str
    status: str
    stream_url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    cover_url: str = ""
    custom_output_dir: str = ""
    output_path: str = ""
    cover_path: str = ""
    done_units: int = 0
    total_units: int = 0
    bytes_written: int = 0
    speed_bps: float = 0.0
    progress_pct: float = 0.0
    error: str = ""
    is_preview: bool = False
    created_at: float = 0.0
    updated_at: float = 0.0

    def __post_init__(self) -> None:
        self.task_id = str(self.task_id or "").strip()
        self.section_key = str(self.section_key or "").strip()
        self.source_key = str(self.source_key or "").strip()
        self.item_id = str(self.item_id or "").strip()
        self.title = str(self.title or "").strip()
        k = str(self.kind or "video").strip().lower()
        self.kind = k if k in _VALID_KINDS else "video"
        st = str(self.status or "paused").strip().lower()
        self.status = st if st in _VALID_STATUSES else "paused"
        self.stream_url = str(self.stream_url or "").strip()
        if isinstance(self.headers, dict):
            self.headers = {str(k): str(v) for k, v in self.headers.items() if str(k or "").strip()}
        else:
            self.headers = {}
        self.cover_url = str(self.cover_url or "").strip()
        self.custom_output_dir = str(self.custom_output_dir or "").strip()
        self.output_path = str(self.output_path or "").strip()
        self.cover_path = str(self.cover_path or "").strip()
        self.done_units = _safe_nonneg_int(self.done_units, 0)
        self.total_units = _safe_nonneg_int(self.total_units, 0)
        self.bytes_written = _safe_nonneg_int(self.bytes_written, 0)
        self.speed_bps = _safe_nonneg_float(self.speed_bps, 0.0)
        self.progress_pct = min(100.0, _safe_nonneg_float(self.progress_pct, 0.0))
        self.error = str(self.error or "").strip()
        self.is_preview = bool(self.is_preview)
        self.created_at = _safe_nonneg_float(self.created_at, 0.0)
        self.updated_at = _safe_nonneg_float(self.updated_at, 0.0)

    def to_dict(self, *, redact_secrets: bool = False) -> dict[str, Any]:
        stream_val = _sanitize_url_for_disk(self.stream_url) if redact_secrets else self.stream_url
        cover_val = _sanitize_url_for_disk(self.cover_url) if redact_secrets else self.cover_url
        hdrs = _sanitize_headers_for_disk(self.headers) if redact_secrets else dict(self.headers)
        err_val = _sanitize_error_for_disk(self.error) if redact_secrets else self.error
        return {
            "task_id": self.task_id,
            "section_key": self.section_key,
            "source_key": self.source_key,
            "item_id": self.item_id,
            "title": self.title,
            "kind": self.kind,
            "status": self.status,
            "stream_url": stream_val,
            "headers": hdrs,
            "cover_url": cover_val,
            "custom_output_dir": self.custom_output_dir,
            "output_path": self.output_path,
            "cover_path": self.cover_path,
            "done_units": self.done_units,
            "total_units": self.total_units,
            "bytes_written": self.bytes_written,
            "speed_bps": round(self.speed_bps, 2),
            "progress_pct": round(self.progress_pct, 2),
            "error": err_val,
            "is_preview": self.is_preview,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "PortalCacheTask":
        if not isinstance(data, dict):
            return cls(task_id="", section_key="vhub", source_key="", item_id="", title="", kind="video", status="paused")
        raw_headers = data.get("headers")
        headers = (
            {str(k): str(v) for k, v in raw_headers.items() if str(k or "").strip()}
            if isinstance(raw_headers, dict)
            else {}
        )
        return cls(
            task_id=str(data.get("task_id") or ""),
            section_key=str(data.get("section_key") or "vhub"),
            source_key=str(data.get("source_key") or ""),
            item_id=str(data.get("item_id") or ""),
            title=str(data.get("title") or ""),
            kind=str(data.get("kind") or "video"),
            status=str(data.get("status") or "paused"),
            stream_url=str(data.get("stream_url") or ""),
            headers=headers,
            cover_url=str(data.get("cover_url") or ""),
            custom_output_dir=str(data.get("custom_output_dir") or ""),
            output_path=str(data.get("output_path") or ""),
            cover_path=str(data.get("cover_path") or ""),
            done_units=_safe_nonneg_int(data.get("done_units"), 0),
            total_units=_safe_nonneg_int(data.get("total_units"), 0),
            bytes_written=_safe_nonneg_int(data.get("bytes_written"), 0),
            speed_bps=_safe_nonneg_float(data.get("speed_bps"), 0.0),
            progress_pct=_safe_nonneg_float(data.get("progress_pct"), 0.0),
            error=str(data.get("error") or ""),
            is_preview=bool(data.get("is_preview", False)),
            created_at=_safe_nonneg_float(data.get("created_at"), 0.0),
            updated_at=_safe_nonneg_float(data.get("updated_at"), 0.0),
        )


@dataclass(frozen=True)
class _HlsKey:
    method: str
    uri: str
    iv: bytes | None = None


@dataclass(frozen=True)
class _HlsMap:
    uri: str
    byterange: tuple[int, int] | None = None
    key: _HlsKey | None = None


@dataclass(frozen=True)
class _HlsSegment:
    index: int
    seq: int
    url: str
    key: _HlsKey | None = None
    init_map: _HlsMap | None = None
    byterange: tuple[int, int] | None = None


@dataclass
class _TaskRuntime:
    stream_url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    cover_url: str = ""
    cover_fetcher: Callable[[], bytes | None] | None = None
    stream_resolver: Callable[[], Any] | None = None
    page_fetcher: Callable | None = None
    comic_title: str = ""
    chapter_title: str = ""
    comic_format: str = ""
    force: bool = False
    pause_event: threading.Event = field(default_factory=threading.Event)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    generation: int = 0
    active_procs: set[subprocess.Popen] = field(default_factory=set)
    temp_paths: set[Path] = field(default_factory=set)


def resolve_default_cache_dir() -> Path:
    """Return default portal cache root under the active isolated ``settings.app_dir()``."""
    return Path(settings.app_dir()) / "portal_cache"


def query_free_disk_bytes(path: str | Path) -> int | None:
    """Return free bytes on the filesystem backing ``path`` (walking up missing parents), or ``None``."""
    raw = str(path or "").strip()
    if not raw:
        return None
    try:
        cur = Path(raw)
        while not cur.exists():
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
        usage = shutil.disk_usage(cur)
        free_raw = getattr(usage, "free", None)
        if free_raw is None and isinstance(usage, (tuple, list)) and len(usage) >= 3:
            free_raw = usage[2]
        if free_raw is None:
            return None
        free_val = int(free_raw)
        return free_val if free_val >= 0 else None
    except (OSError, ValueError, TypeError, RuntimeError):
        return None


class PortalCacheManager:
    """Thread-safe local download & offline cache manager for portal video and comic sections."""

    def __init__(
        self,
        *,
        state_path: Path | str | None = None,
        allow_loopback_for_tests: bool = False,
        allowed_test_origins: tuple[str, ...] | list[str] | set[str] | None = None,
        ffmpeg_exe: str | None = None,
        min_free_disk_bytes: int = MIN_FREE_DISK_BYTES,
    ) -> None:
        self._state_path: Path = (
            Path(state_path)
            if state_path is not None
            else (Path(settings.app_dir()) / CACHE_STATE_FILENAME)
        )
        self._allow_loopback = bool(allow_loopback_for_tests)
        parsed_origins: set[tuple[str, str, int]] = set()
        for raw_orig in allowed_test_origins or ():
            norm = _normalize_origin(str(raw_orig or ""))
            if norm is not None and _is_loopback_host(norm[1]):
                parsed_origins.add(norm)
        self._allowed_test_origins: frozenset[tuple[str, str, int]] = frozenset(parsed_origins)
        self._ffmpeg_exe: str | None = None if ffmpeg_exe is None else str(ffmpeg_exe).strip()
        self._min_free_disk_bytes: int = max(0, int(min_free_disk_bytes))

        self._lock = threading.RLock()
        self._settings = PortalCacheSettings()
        self._tasks: dict[str, PortalCacheTask] = {}
        self._runtime: dict[str, _TaskRuntime] = {}
        self._queue_order: list[str] = []
        self._active_workers: dict[str, threading.Thread] = {}
        self._all_threads: set[threading.Thread] = set()
        self._owned_sessions: list[requests.Session] = []
        self._listeners: dict[int, Callable[[str, Any], None]] = {}
        self._next_listener_id = 1
        self._last_progress_notify: dict[str, float] = {}
        self._shutdown_event = threading.Event()
        self._closed = False

        self._load_state()

    @property
    def state_path(self) -> Path:
        return self._state_path

    # ------------------------------------------------------------------ persistence
    def _load_state(self) -> None:
        res = durable.read_json(
            self._state_path,
            expect=dict,
            retries=durable.GUI_RETRIES,
            max_wait=durable.GUI_MAX_WAIT,
        )
        data = res.data if isinstance(res.data, dict) else {}
        mutated = False
        with self._lock:
            self._settings = PortalCacheSettings.from_dict(data.get("settings"))
            raw_tasks = data.get("tasks")
            loaded_list: list[Any] = []
            if isinstance(raw_tasks, list):
                loaded_list = raw_tasks
            elif isinstance(raw_tasks, dict):
                loaded_list = list(raw_tasks.values())
            for item in loaded_list:
                task = PortalCacheTask.from_dict(item)
                if not task.task_id:
                    continue
                clean_headers = _sanitize_headers_for_disk(task.headers)
                clean_stream = _sanitize_url_for_disk(task.stream_url) if task.stream_url else ""
                clean_cover = _sanitize_url_for_disk(task.cover_url) if task.cover_url else ""
                clean_err = _sanitize_error_for_disk(task.error) if task.error else ""
                if (
                    clean_headers != task.headers
                    or clean_stream != task.stream_url
                    or clean_cover != task.cover_url
                    or clean_err != task.error
                ):
                    task.headers = clean_headers
                    task.stream_url = clean_stream
                    task.cover_url = clean_cover
                    task.error = clean_err
                    mutated = True
                if task.status in {"running", "queued"}:
                    task.status = "paused"
                    task.speed_bps = 0.0
                    mutated = True
                self._tasks[task.task_id] = task
                self._runtime[task.task_id] = _TaskRuntime(
                    stream_url=task.stream_url,
                    headers=dict(task.headers),
                    cover_url=task.cover_url,
                )
        if mutated:
            self._save_state()

    def _save_state(self) -> None:
        with self._lock:
            payload = {
                "schema": _STATE_SCHEMA_VERSION,
                "settings": self._settings.to_dict(),
                "tasks": [t.to_dict(redact_secrets=True) for t in self._tasks.values()],
            }
            path = self._state_path
        try:
            durable.atomic_write_json(
                path,
                payload,
                retries=durable.BACKGROUND_RETRIES,
                max_wait=durable.BACKGROUND_MAX_WAIT,
            )
        except OSError as exc:
            logger.warning("保存本地缓存状态失败：%s", exc)

    # ------------------------------------------------------------------ listeners
    def add_listener(self, cb: Callable[[str, Any], None]) -> Callable[[], None]:
        with self._lock:
            lid = self._next_listener_id
            self._next_listener_id += 1
            self._listeners[lid] = cb

        def _unbind() -> None:
            with self._lock:
                self._listeners.pop(lid, None)

        return _unbind

    def _notify(self, event: str, payload: Any) -> None:
        with self._lock:
            callbacks = list(self._listeners.values())
        for cb in callbacks:
            try:
                cb(event, payload)
            except Exception:  # noqa: BLE001
                logger.debug("本地缓存监听器回调异常已忽略", exc_info=True)

    # ------------------------------------------------------------------ settings & queries
    def get_settings(self) -> PortalCacheSettings:
        with self._lock:
            return replace(self._settings)

    def update_settings(self, **patch: Any) -> PortalCacheSettings:
        allowed = set(PortalCacheSettings.__dataclass_fields__)
        with self._lock:
            cur = self._settings.to_dict()
            for key, value in patch.items():
                if key in allowed:
                    cur[key] = value
            self._settings = PortalCacheSettings.from_dict(cur)
            snap = replace(self._settings)
            to_start = self._prepare_schedule_locked()
        self._save_state()
        self._start_threads(to_start)
        self._notify("settings_changed", snap)
        return snap

    def effective_output_dir(self, custom_dir: str = "") -> Path:
        custom = str(custom_dir or "").strip()
        if custom:
            return Path(custom)
        with self._lock:
            configured = self._settings.output_dir
        if configured:
            return Path(configured)
        return resolve_default_cache_dir()

    def effective_free_disk_bytes(self, custom_dir: str = "") -> int | None:
        """Return free disk bytes on the drive backing the effective cache directory."""
        return query_free_disk_bytes(self.effective_output_dir(custom_dir))

    def check_disk_space(
        self,
        target_dir: Path | str,
        *,
        estimated_bytes: int = 0,
        min_free_bytes: int | None = None,
    ) -> tuple[bool, int | None, int]:
        """Precheck free disk space on ``target_dir`` -> ``(ok, free_bytes, required_bytes)``."""
        floor = self._min_free_disk_bytes if min_free_bytes is None else max(0, int(min_free_bytes))
        est = max(0, int(estimated_bytes or 0))
        required = (est + floor) if est > 0 else floor
        free_bytes = query_free_disk_bytes(target_dir)
        if free_bytes is None or required <= 0:
            return True, free_bytes, required
        return (free_bytes >= required), free_bytes, required

    def _ensure_disk_space(
        self,
        target_dir: Path | str,
        *,
        estimated_bytes: int = 0,
    ) -> None:
        ok, free_bytes, required = self.check_disk_space(target_dir, estimated_bytes=estimated_bytes)
        if not ok and free_bytes is not None:
            raise RuntimeError(
                f"目标磁盘可用空间不足（可用 {_format_size_short(free_bytes)}，"
                f"至少需要 {_format_size_short(required)}）"
            )

    @staticmethod
    def _snapshot(task: PortalCacheTask) -> PortalCacheTask:
        return replace(task, headers=dict(task.headers))

    def list_tasks(
        self,
        *,
        section_key: str = "",
        status_filter: str = "all",
    ) -> list[PortalCacheTask]:
        sec = str(section_key or "").strip().lower()
        sf = str(status_filter or "all").strip().lower()
        with self._lock:
            items = [self._snapshot(t) for t in self._tasks.values()]
        if sec and sec != "all":
            alias_keys = SECTION_FILTER_ALIASES.get(sec)
            if alias_keys is not None:
                items = [t for t in items if t.section_key.lower() in alias_keys]
            else:
                items = [t for t in items if t.section_key.lower() == sec]
        if sf and sf != "all":
            if sf == "active":
                items = [t for t in items if t.status in {"queued", "running", "paused"}]
            else:
                items = [t for t in items if t.status == sf]
        items.sort(
            key=lambda t: (
                _STATUS_SORT_RANK.get(t.status, 9),
                -t.updated_at,
                -t.created_at,
                t.task_id,
            )
        )
        return items

    def get_task(self, task_id: str) -> PortalCacheTask | None:
        key = str(task_id or "").strip()
        with self._lock:
            task = self._tasks.get(key)
            return self._snapshot(task) if task is not None else None

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for t in self._tasks.values() if t.status in {"queued", "running"})

    def find_cached_path(self, section_key: str, source_key: str, item_id: str) -> Path | None:
        task_id = f"{str(section_key or '').strip()}:{str(source_key or '').strip()}:{str(item_id or '').strip()}"
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.status != "completed" or not task.output_path:
                return None
            out_str = task.output_path
        return _path_exists_nonempty(out_str)

    def is_cached(self, section_key: str, source_key: str, item_id: str) -> bool:
        return self.find_cached_path(section_key, source_key, item_id) is not None

    # ------------------------------------------------------------------ URL & FFmpeg helpers
    def _validate_url(self, url: str) -> str:
        if self._allowed_test_origins:
            origin = _normalize_origin(url)
            if origin is not None and _is_loopback_host(origin[1]):
                if origin in self._allowed_test_origins:
                    return validate_vhub_url(url, allow_loopback_for_tests=True)
                raise ValueError("仅允许访问已注入的本地测试服务器地址")
            return validate_vhub_url(url, allow_loopback_for_tests=False)
        return validate_vhub_url(url, allow_loopback_for_tests=self._allow_loopback)

    def _resolve_ffmpeg(self) -> str:
        if self._ffmpeg_exe is not None:
            return self._ffmpeg_exe
        return resolve_ffmpeg_exe()

    # ------------------------------------------------------------------ enqueue API
    def enqueue_video(
        self,
        *,
        section_key: str,
        source_key: str,
        item_id: str,
        title: str,
        stream_url: str = "",
        headers: dict[str, str] | None = None,
        cover_url: str = "",
        cover_fetcher: Callable[[], bytes | None] | None = None,
        stream_resolver: Callable[[], tuple[str, dict[str, str]]] | None = None,
        custom_output_dir: str = "",
        is_preview: bool = False,
        force: bool = False,
    ) -> tuple[PortalCacheTask, str]:
        sec = str(section_key or "vhub").strip()
        src = str(source_key or "").strip()
        iid = str(item_id or "").strip()
        if not sec or not iid:
            raise ValueError("缺少视频标识信息")
        clean_url = str(stream_url or "").strip()
        if clean_url:
            clean_url = self._validate_url(clean_url)
        elif stream_resolver is None:
            raise ValueError("缺少视频流地址或解析器")

        clean_headers = {str(k): str(v) for k, v in (headers or {}).items() if str(k or "").strip()}
        clean_cover = str(cover_url or "").strip()
        clean_custom = str(custom_output_dir or "").strip()
        clean_title = str(title or "").strip() or iid
        task_id = f"{sec}:{src}:{iid}"
        now = time.time()

        old_temp_paths: set[Path] = set()
        procs_to_kill: list[subprocess.Popen] = []

        with self._lock:
            if self._closed:
                raise RuntimeError("缓存管理器已关闭")
            existing = self._tasks.get(task_id)
            if existing is not None:
                if existing.status == "completed" and not force:
                    if _path_exists_nonempty(existing.output_path) is not None:
                        return self._snapshot(existing), "already_cached"
                if existing.status in {"queued", "running"} and not force:
                    return self._snapshot(existing), "already_queued"

                rt = self._runtime.setdefault(task_id, _TaskRuntime())
                prev_status = existing.status
                if prev_status == "running":
                    rt.cancel_event.set()
                    procs_to_kill = list(rt.active_procs)
                if task_id in self._queue_order:
                    self._queue_order.remove(task_id)
                reset_progress = bool(force or prev_status in {"completed", "canceled"})
                if reset_progress:
                    if prev_status != "running":
                        old_temp_paths = set(rt.temp_paths)
                        rt.temp_paths.clear()
                    existing.done_units = 0
                    existing.total_units = 0
                    existing.bytes_written = 0
                    existing.progress_pct = 0.0
                    existing.output_path = ""
                    existing.cover_path = ""
                rt.generation += 1
                rt.pause_event = threading.Event()
                rt.cancel_event = threading.Event()
                rt.stream_url = clean_url or rt.stream_url
                rt.headers = clean_headers if headers is not None else rt.headers
                rt.cover_url = clean_cover or rt.cover_url
                rt.cover_fetcher = cover_fetcher if cover_fetcher is not None else rt.cover_fetcher
                rt.stream_resolver = stream_resolver if stream_resolver is not None else rt.stream_resolver
                rt.force = bool(force)

                existing.title = clean_title
                existing.stream_url = rt.stream_url
                existing.headers = dict(rt.headers)
                existing.cover_url = rt.cover_url
                if clean_custom or force:
                    existing.custom_output_dir = clean_custom
                existing.is_preview = bool(is_preview)
                existing.status = "queued"
                existing.error = ""
                existing.speed_bps = 0.0
                existing.updated_at = now

                self._queue_order.append(task_id)
                snap = self._snapshot(existing)
                to_start = self._prepare_schedule_locked()
                event_name = "task_updated"
                status_tag = "requeued"
            else:
                task = PortalCacheTask(
                    task_id=task_id,
                    section_key=sec,
                    source_key=src,
                    item_id=iid,
                    title=clean_title,
                    kind="video",
                    status="queued",
                    stream_url=clean_url,
                    headers=dict(clean_headers),
                    cover_url=clean_cover,
                    custom_output_dir=clean_custom,
                    is_preview=bool(is_preview),
                    created_at=now,
                    updated_at=now,
                )
                rt = _TaskRuntime(
                    stream_url=clean_url,
                    headers=dict(clean_headers),
                    cover_url=clean_cover,
                    cover_fetcher=cover_fetcher,
                    stream_resolver=stream_resolver,
                    force=bool(force),
                )
                self._tasks[task_id] = task
                self._runtime[task_id] = rt
                self._queue_order.append(task_id)
                snap = self._snapshot(task)
                to_start = self._prepare_schedule_locked()
                event_name = "task_added"
                status_tag = "queued"

        for proc in procs_to_kill:
            self._terminate_proc(proc)
        self._cleanup_paths(old_temp_paths)
        self._save_state()
        self._start_threads(to_start)
        self._notify(event_name, snap)
        return snap, status_tag

    def enqueue_comic_chapter(
        self,
        *,
        source_key: str,
        comic_id: str,
        comic_title: str,
        chapter_id: str,
        chapter_title: str,
        page_fetcher: Callable,
        cover_url: str = "",
        cover_fetcher: Callable[[], bytes | None] | None = None,
        custom_output_dir: str = "",
        comic_format: str = "",
        force: bool = False,
    ) -> tuple[PortalCacheTask, str]:
        if not callable(page_fetcher):
            raise ValueError("缺少漫画页面拉取器")
        src = str(source_key or "").strip()
        cid = str(comic_id or "").strip()
        chid = str(chapter_id or "").strip()
        if not cid or not chid:
            raise ValueError("缺少漫画或章节标识")
        ctitle = str(comic_title or "").strip()
        chtitle = str(chapter_title or "").strip()
        if ctitle and chtitle:
            title = f"{ctitle} - {chtitle}"
        else:
            title = ctitle or chtitle or f"{cid}::{chid}"
        item_id = f"{cid}::{chid}"
        task_id = f"comic:{src}:{cid}::{chid}"
        fmt_clean = str(comic_format or "").strip().lower()
        fmt_override = fmt_clean if fmt_clean in _VALID_COMIC_FORMATS else ""
        clean_cover = str(cover_url or "").strip()
        clean_custom = str(custom_output_dir or "").strip()
        now = time.time()

        old_temp_paths: set[Path] = set()
        with self._lock:
            if self._closed:
                raise RuntimeError("缓存管理器已关闭")
            existing = self._tasks.get(task_id)
            if existing is not None:
                if existing.status == "completed" and not force:
                    if _path_exists_nonempty(existing.output_path) is not None:
                        return self._snapshot(existing), "already_cached"
                if existing.status in {"queued", "running"} and not force:
                    return self._snapshot(existing), "already_queued"

                rt = self._runtime.setdefault(task_id, _TaskRuntime())
                prev_status = existing.status
                if prev_status == "running":
                    rt.cancel_event.set()
                if task_id in self._queue_order:
                    self._queue_order.remove(task_id)
                old_temp_paths = set(rt.temp_paths) if prev_status != "running" else set()
                if prev_status != "running":
                    rt.temp_paths.clear()
                rt.generation += 1
                rt.pause_event = threading.Event()
                rt.cancel_event = threading.Event()
                rt.page_fetcher = page_fetcher
                rt.cover_url = clean_cover or rt.cover_url
                rt.cover_fetcher = cover_fetcher if cover_fetcher is not None else rt.cover_fetcher
                rt.comic_title = ctitle or rt.comic_title
                rt.chapter_title = chtitle or rt.chapter_title
                rt.comic_format = fmt_override
                rt.force = bool(force)

                existing.title = title
                existing.cover_url = rt.cover_url
                if clean_custom or force:
                    existing.custom_output_dir = clean_custom
                existing.status = "queued"
                existing.done_units = 0
                existing.total_units = 0
                existing.bytes_written = 0
                existing.speed_bps = 0.0
                existing.progress_pct = 0.0
                existing.error = ""
                if force or prev_status in {"completed", "canceled"}:
                    existing.output_path = ""
                    existing.cover_path = ""
                existing.updated_at = now

                self._queue_order.append(task_id)
                snap = self._snapshot(existing)
                to_start = self._prepare_schedule_locked()
                event_name = "task_updated"
                status_tag = "requeued"
            else:
                task = PortalCacheTask(
                    task_id=task_id,
                    section_key="comic",
                    source_key=src,
                    item_id=item_id,
                    title=title,
                    kind="comic",
                    status="queued",
                    cover_url=clean_cover,
                    custom_output_dir=clean_custom,
                    created_at=now,
                    updated_at=now,
                )
                rt = _TaskRuntime(
                    cover_url=clean_cover,
                    cover_fetcher=cover_fetcher,
                    page_fetcher=page_fetcher,
                    comic_title=ctitle,
                    chapter_title=chtitle,
                    comic_format=fmt_override,
                    force=bool(force),
                )
                self._tasks[task_id] = task
                self._runtime[task_id] = rt
                self._queue_order.append(task_id)
                snap = self._snapshot(task)
                to_start = self._prepare_schedule_locked()
                event_name = "task_added"
                status_tag = "queued"

        self._cleanup_paths(old_temp_paths)
        self._save_state()
        self._start_threads(to_start)
        self._notify(event_name, snap)
        return snap, status_tag

    # ------------------------------------------------------------------ task control
    def pause_task(self, task_id: str) -> bool:
        key = str(task_id or "").strip()
        procs: list[subprocess.Popen] = []
        with self._lock:
            task = self._tasks.get(key)
            if task is None or task.status not in {"queued", "running"}:
                return False
            rt = self._runtime.setdefault(key, _TaskRuntime())
            if key in self._queue_order:
                self._queue_order.remove(key)
            rt.pause_event.set()
            procs = list(rt.active_procs)
            task.status = "paused"
            task.speed_bps = 0.0
            task.updated_at = time.time()
            snap = self._snapshot(task)
            to_start = self._prepare_schedule_locked()
        for proc in procs:
            self._terminate_proc(proc)
        self._save_state()
        self._start_threads(to_start)
        self._notify("task_updated", snap)
        return True

    def resume_task(self, task_id: str) -> bool:
        key = str(task_id or "").strip()
        with self._lock:
            if self._closed:
                return False
            task = self._tasks.get(key)
            if task is None or task.status != "paused":
                return False
            rt = self._runtime.setdefault(
                key,
                _TaskRuntime(stream_url=task.stream_url, headers=dict(task.headers), cover_url=task.cover_url),
            )
            if not self._can_execute_locked(task, rt):
                task.status = "failed"
                task.error = "任务上下文已重置，请重新发起缓存"
                task.speed_bps = 0.0
                task.updated_at = time.time()
                snap = self._snapshot(task)
                resumed = False
                to_start: list[threading.Thread] = []
            else:
                rt.generation += 1
                rt.pause_event = threading.Event()
                rt.cancel_event = threading.Event()
                task.status = "queued"
                task.error = ""
                task.speed_bps = 0.0
                task.updated_at = time.time()
                if key not in self._queue_order:
                    self._queue_order.append(key)
                snap = self._snapshot(task)
                to_start = self._prepare_schedule_locked()
                resumed = True
        self._save_state()
        self._start_threads(to_start)
        self._notify("task_updated" if resumed else "task_failed", snap)
        return resumed

    def cancel_task(self, task_id: str) -> bool:
        key = str(task_id or "").strip()
        procs: list[subprocess.Popen] = []
        temp_paths: set[Path] = set()
        with self._lock:
            task = self._tasks.get(key)
            if task is None or task.status not in {"queued", "running", "paused"}:
                return False
            rt = self._runtime.setdefault(key, _TaskRuntime())
            if key in self._queue_order:
                self._queue_order.remove(key)
            rt.cancel_event.set()
            procs = list(rt.active_procs)
            temp_paths = set(rt.temp_paths) | self._predicted_temp_paths_locked(task)
            rt.temp_paths.clear()
            task.status = "canceled"
            task.speed_bps = 0.0
            task.updated_at = time.time()
            snap = self._snapshot(task)
            to_start = self._prepare_schedule_locked()
        for proc in procs:
            self._terminate_proc(proc)
        self._cleanup_paths(temp_paths)
        self._save_state()
        self._start_threads(to_start)
        self._notify("task_updated", snap)
        return True

    def retry_task(self, task_id: str) -> bool:
        key = str(task_id or "").strip()
        with self._lock:
            if self._closed:
                return False
            task = self._tasks.get(key)
            if task is None or task.status not in {"failed", "canceled"}:
                return False
            rt = self._runtime.setdefault(
                key,
                _TaskRuntime(stream_url=task.stream_url, headers=dict(task.headers), cover_url=task.cover_url),
            )
            if not self._can_execute_locked(task, rt):
                task.error = "任务上下文已重置，请重新发起缓存"
                task.updated_at = time.time()
                snap = self._snapshot(task)
                self._notify("task_failed", snap)
                return False
            was_canceled = task.status == "canceled"
            rt.generation += 1
            rt.pause_event = threading.Event()
            rt.cancel_event = threading.Event()
            if was_canceled:
                task.done_units = 0
                task.total_units = 0
                task.bytes_written = 0
                task.progress_pct = 0.0
                task.output_path = ""
                task.cover_path = ""
            task.status = "queued"
            task.error = ""
            task.speed_bps = 0.0
            task.updated_at = time.time()
            if key not in self._queue_order:
                self._queue_order.append(key)
            snap = self._snapshot(task)
            to_start = self._prepare_schedule_locked()
        self._save_state()
        self._start_threads(to_start)
        self._notify("task_updated", snap)
        return True

    def remove_task(self, task_id: str, *, delete_files: bool = False) -> bool:
        key = str(task_id or "").strip()
        procs: list[subprocess.Popen] = []
        temp_paths: set[Path] = set()
        files_to_delete: list[Path] = []
        with self._lock:
            task = self._tasks.pop(key, None)
            if task is None:
                return False
            if key in self._queue_order:
                self._queue_order.remove(key)
            rt = self._runtime.pop(key, None)
            if rt is not None:
                rt.cancel_event.set()
                procs = list(rt.active_procs)
                temp_paths = set(rt.temp_paths)
            temp_paths |= self._predicted_temp_paths_locked(task)
            if delete_files:
                if task.output_path:
                    files_to_delete.append(Path(task.output_path))
                if task.cover_path:
                    files_to_delete.append(Path(task.cover_path))
            to_start = self._prepare_schedule_locked()
        for proc in procs:
            self._terminate_proc(proc)
        self._cleanup_paths(temp_paths)
        if delete_files:
            self._cleanup_paths(files_to_delete)
        self._save_state()
        self._start_threads(to_start)
        self._notify("task_removed", key)
        return True

    def pause_all(self) -> int:
        with self._lock:
            targets = [tid for tid, t in self._tasks.items() if t.status in {"queued", "running"}]
        count = 0
        for tid in targets:
            if self.pause_task(tid):
                count += 1
        return count

    def resume_all(self) -> int:
        with self._lock:
            targets = [tid for tid, t in self._tasks.items() if t.status == "paused"]
        count = 0
        for tid in targets:
            if self.resume_task(tid):
                count += 1
        return count

    def retry_all_failed(self) -> int:
        with self._lock:
            targets = [tid for tid, t in self._tasks.items() if t.status == "failed"]
        count = 0
        for tid in targets:
            if self.retry_task(tid):
                count += 1
        return count

    def clear_completed(self, *, delete_files: bool = False) -> int:
        files_to_delete: list[Path] = []
        removed_ids: list[str] = []
        with self._lock:
            for tid, task in list(self._tasks.items()):
                if task.status != "completed":
                    continue
                self._tasks.pop(tid, None)
                self._runtime.pop(tid, None)
                removed_ids.append(tid)
                if delete_files:
                    if task.output_path:
                        files_to_delete.append(Path(task.output_path))
                    if task.cover_path:
                        files_to_delete.append(Path(task.cover_path))
        if not removed_ids:
            return 0
        if delete_files:
            self._cleanup_paths(files_to_delete)
        self._save_state()
        self._notify("tasks_cleared", len(removed_ids))
        return len(removed_ids)

    def shutdown(self, timeout: float = 2.0) -> None:
        """Idempotently stop all in-flight workers and subprocesses cleanly within ``timeout``."""
        procs: list[subprocess.Popen] = []
        threads: list[threading.Thread] = []
        sessions: list[requests.Session] = []
        mutated = False
        with self._lock:
            if self._closed and not self._all_threads:
                return
            self._closed = True
            self._shutdown_event.set()
            self._queue_order.clear()
            for tid, task in self._tasks.items():
                if task.status in {"queued", "running"}:
                    task.status = "paused"
                    task.speed_bps = 0.0
                    task.updated_at = time.time()
                    mutated = True
                rt = self._runtime.get(tid)
                if rt is not None:
                    rt.pause_event.set()
                    procs.extend(rt.active_procs)
            threads = list(self._all_threads)
            sessions = list(self._owned_sessions)
            self._owned_sessions.clear()

        for proc in procs:
            self._terminate_proc(proc)
        for sess in sessions:
            try:
                sess.close()
            except Exception:  # noqa: BLE001
                pass

        deadline = time.monotonic() + max(0.05, float(timeout))
        cur = threading.current_thread()
        for th in threads:
            if th is cur:
                continue
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                break
            th.join(timeout=rem)

        if mutated:
            self._save_state()

    # ------------------------------------------------------------------ scheduling internals
    def _can_execute_locked(self, task: PortalCacheTask, rt: _TaskRuntime) -> bool:
        if task.kind == "comic":
            return callable(rt.page_fetcher)
        return bool(rt.stream_url or task.stream_url or callable(rt.stream_resolver))

    def _prepare_schedule_locked(self) -> list[threading.Thread]:
        if self._closed or self._shutdown_event.is_set():
            return []
        started: list[threading.Thread] = []
        limit = self._settings.max_concurrent_tasks
        idx = 0
        while len(self._active_workers) < limit and idx < len(self._queue_order):
            tid = self._queue_order[idx]
            task = self._tasks.get(tid)
            if task is None or task.status != "queued":
                self._queue_order.pop(idx)
                continue
            if tid in self._active_workers:
                # Previous worker generation is still winding down; keep queued so its finally launches this one.
                idx += 1
                continue
            self._queue_order.pop(idx)
            rt = self._runtime.setdefault(
                tid,
                _TaskRuntime(stream_url=task.stream_url, headers=dict(task.headers), cover_url=task.cover_url),
            )
            gen = rt.generation
            task.status = "running"
            task.error = ""
            task.updated_at = time.time()
            th = threading.Thread(
                target=self._worker_entry,
                args=(tid, gen),
                name=f"portal-cache-{_short_hash(tid)}",
                daemon=True,
            )
            self._active_workers[tid] = th
            self._all_threads.add(th)
            started.append(th)
        return started

    @staticmethod
    def _start_threads(threads: list[threading.Thread]) -> None:
        for th in threads:
            th.start()

    def _is_stopped(self, task_id: str, gen: int) -> bool:
        if self._shutdown_event.is_set():
            return True
        with self._lock:
            task = self._tasks.get(task_id)
            rt = self._runtime.get(task_id)
            if task is None or rt is None:
                return True
            if rt.generation != gen:
                return True
            if rt.pause_event.is_set() or rt.cancel_event.is_set():
                return True
            if task.status != "running":
                return True
        return False

    def _interrupt_reason(self, task_id: str, gen: int) -> str | None:
        if self._shutdown_event.is_set():
            return "shutdown"
        with self._lock:
            task = self._tasks.get(task_id)
            rt = self._runtime.get(task_id)
            if task is None or rt is None or rt.generation != gen:
                return "canceled"
            if rt.cancel_event.is_set() or task.status == "canceled":
                return "canceled"
            if rt.pause_event.is_set() or task.status == "paused":
                return "paused"
        return None

    def _check_interrupted(self, task_id: str, gen: int) -> None:
        reason = self._interrupt_reason(task_id, gen)
        if reason is not None:
            raise _TaskInterrupted(reason)

    def _create_http_session(self) -> requests.Session:
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
        sess.mount("http://", adapter)
        sess.mount("https://", adapter)
        with self._lock:
            self._owned_sessions.append(sess)
        return sess

    def _close_http_session(self, sess: requests.Session) -> None:
        with self._lock:
            try:
                self._owned_sessions.remove(sess)
            except ValueError:
                pass
        try:
            sess.close()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen) -> None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=0.5)
        except Exception:  # noqa: BLE001
            pass
        finally:
            for pipe_name in ("stdin", "stdout", "stderr"):
                pipe = getattr(proc, pipe_name, None)
                close_fn = getattr(pipe, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:  # noqa: BLE001
                        pass

    @staticmethod
    def _cleanup_paths(paths: set[Path] | list[Path]) -> None:
        for p in paths:
            try:
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                elif p.exists() or p.is_symlink():
                    p.unlink(missing_ok=True)
            except OSError:
                pass

    def _predicted_temp_paths_locked(self, task: PortalCacheTask) -> set[Path]:
        out: set[Path] = set()
        sh = _short_hash(task.task_id)
        try:
            base = self.effective_output_dir(task.custom_output_dir)
            if self._settings.organize_by_section:
                sub = SECTION_SUBFOLDERS.get(task.section_key, _sanitize_filename(task.section_key, "video"))
                target_dir = base / sub
            else:
                target_dir = base
            out.add(target_dir / f"_tmp_{sh}")
            safe_title = _sanitize_filename(task.title, "video")
            out.add(target_dir / f"{safe_title}__{sh}.part")
        except Exception:  # noqa: BLE001
            pass
        return out

    def _register_temp_path(self, task_id: str, gen: int, path: Path) -> None:
        with self._lock:
            rt = self._runtime.get(task_id)
            if rt is not None and rt.generation == gen:
                rt.temp_paths.add(path)

    def _unregister_temp_path(self, task_id: str, gen: int, path: Path) -> None:
        with self._lock:
            rt = self._runtime.get(task_id)
            if rt is not None and rt.generation == gen:
                rt.temp_paths.discard(path)

    def _update_progress(
        self,
        task_id: str,
        gen: int,
        *,
        done_units: int | None = None,
        total_units: int | None = None,
        bytes_written: int | None = None,
        speed_bps: float | None = None,
        progress_pct: float | None = None,
        force_notify: bool = False,
    ) -> None:
        now = time.monotonic()
        snap: PortalCacheTask | None = None
        with self._lock:
            task = self._tasks.get(task_id)
            rt = self._runtime.get(task_id)
            if task is None or rt is None or rt.generation != gen or task.status != "running":
                return
            if done_units is not None:
                task.done_units = max(0, int(done_units))
            if total_units is not None:
                task.total_units = max(0, int(total_units))
            if bytes_written is not None:
                task.bytes_written = max(0, int(bytes_written))
            if speed_bps is not None:
                task.speed_bps = max(0.0, float(speed_bps))
            if progress_pct is not None:
                task.progress_pct = max(0.0, min(100.0, float(progress_pct)))
            elif task.total_units > 0:
                task.progress_pct = max(0.0, min(100.0, (task.done_units * 100.0) / task.total_units))
            task.updated_at = time.time()
            last = self._last_progress_notify.get(task_id, 0.0)
            if force_notify or (now - last) >= _PROGRESS_NOTIFY_INTERVAL_S:
                self._last_progress_notify[task_id] = now
                snap = self._snapshot(task)
        if snap is not None:
            self._notify("task_updated", snap)

    # ------------------------------------------------------------------ worker dispatch
    def _worker_entry(self, task_id: str, gen: int) -> None:
        th = threading.current_thread()
        snap_on_start: PortalCacheTask | None = None
        with self._lock:
            task = self._tasks.get(task_id)
            if task is not None:
                snap_on_start = self._snapshot(task)
        if snap_on_start is not None:
            self._notify("task_updated", snap_on_start)

        try:
            with self._lock:
                task = self._tasks.get(task_id)
                kind = task.kind if task is not None else "video"
            if kind == "comic":
                self._run_comic_task(task_id, gen)
            else:
                self._run_video_task(task_id, gen)
        except _TaskInterrupted as sig:
            snap_int: PortalCacheTask | None = None
            with self._lock:
                task = self._tasks.get(task_id)
                rt = self._runtime.get(task_id)
                if task is not None and rt is not None and rt.generation == gen:
                    if sig.reason == "canceled":
                        task.status = "canceled"
                    elif task.status == "running":
                        task.status = "paused"
                    task.speed_bps = 0.0
                    task.updated_at = time.time()
                    snap_int = self._snapshot(task)
            self._save_state()
            if snap_int is not None:
                self._notify("task_updated", snap_int)
        except Exception as exc:  # noqa: BLE001
            err_msg = _sanitize_error_for_disk(str(exc).strip() or type(exc).__name__)
            snap_fail: PortalCacheTask | None = None
            with self._lock:
                task = self._tasks.get(task_id)
                rt = self._runtime.get(task_id)
                if task is not None and rt is not None and rt.generation == gen and task.status == "running":
                    task.status = "failed"
                    task.error = err_msg[:300]
                    task.speed_bps = 0.0
                    task.updated_at = time.time()
                    snap_fail = self._snapshot(task)
            self._save_state()
            if snap_fail is not None:
                self._notify("task_failed", snap_fail)
        finally:
            with self._lock:
                if self._active_workers.get(task_id) is th:
                    self._active_workers.pop(task_id, None)
                self._all_threads.discard(th)
                to_start = self._prepare_schedule_locked()
            self._start_threads(to_start)

    # ------------------------------------------------------------------ HTTP helper (SSRF-safe)
    def _http_open(
        self,
        url: str,
        *,
        headers: dict[str, str],
        session: requests.Session,
        task_id: str,
        gen: int,
        extra_headers: dict[str, str] | None = None,
        timeout: tuple[float, float] = _HTTP_TIMEOUT,
    ) -> tuple[requests.Response, str]:
        current_url = self._validate_url(url)
        base_headers: dict[str, str] = {"User-Agent": DEFAULT_DESKTOP_UA}
        for k, v in (headers or {}).items():
            if k:
                base_headers[str(k)] = str(v)
        if extra_headers:
            for k, v in extra_headers.items():
                if k:
                    base_headers[str(k)] = str(v)

        origin_host = (urlsplit(current_url).hostname or "").lower()
        for _ in range(_MAX_REDIRECTS + 1):
            self._check_interrupted(task_id, gen)
            host = (urlsplit(current_url).hostname or "").strip().lower().rstrip(".")
            if host and _is_loopback_host(host):
                proxies: dict[str, Any] = {"http": None, "https": None}
            else:
                proxy_url = get_vhub_proxy_url()
                proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else {}

            req_headers = dict(base_headers)
            if host != origin_host:
                for hk in list(req_headers):
                    if _is_sensitive_header_name(hk):
                        req_headers.pop(hk, None)

            resp = session.get(
                current_url,
                headers=req_headers,
                timeout=timeout,
                stream=True,
                allow_redirects=False,
                proxies=proxies,
                verify=certifi.where(),
            )
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location") or ""
                resp.close()
                if not loc:
                    raise RuntimeError(f"HTTP {resp.status_code} 缺少重定向目标")
                next_url = urljoin(current_url, loc)
                current_url = self._validate_url(next_url)
                continue
            return resp, current_url

        raise RuntimeError("HTTP 重定向次数过多")

    def _http_fetch_bytes(
        self,
        url: str,
        *,
        headers: dict[str, str],
        session: requests.Session,
        task_id: str,
        gen: int,
        max_bytes: int,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[bytes, str, dict[str, str]]:
        resp, final_url = self._http_open(
            url,
            headers=headers,
            session=session,
            task_id=task_id,
            gen=gen,
            extra_headers=extra_headers,
        )
        try:
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}")
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=32 * 1024):
                self._check_interrupted(task_id, gen)
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise RuntimeError("响应内容超过大小上限")
            resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            return bytes(buf), final_url, resp_headers
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

    def _http_stream_to_file(
        self,
        url: str,
        dest_part_path: Path,
        *,
        headers: dict[str, str],
        session: requests.Session,
        task_id: str,
        gen: int,
        max_bytes: int,
        extra_headers: dict[str, str] | None = None,
        aes_key: bytes | None = None,
        aes_iv: bytes | None = None,
    ) -> tuple[int, str]:
        """Stream an HTTP body (with optional incremental AES-128-CBC decryption) to ``dest_part_path``."""
        resp, _final_url = self._http_open(
            url,
            headers=headers,
            session=session,
            task_id=task_id,
            gen=gen,
            extra_headers=extra_headers,
        )
        decryptor = (
            StreamingAes128Decryptor(aes_key, aes_iv)
            if (aes_key is not None and aes_iv is not None)
            else None
        )
        hasher = hashlib.sha256()
        total_in = 0
        total_out = 0
        try:
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}")
            with dest_part_path.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=_DIRECT_CHUNK_SIZE):
                    self._check_interrupted(task_id, gen)
                    if not chunk:
                        continue
                    total_in += len(chunk)
                    if total_in > max_bytes:
                        raise RuntimeError("响应内容超过大小上限")
                    if decryptor is not None:
                        out_chunk = decryptor.update(chunk)
                    else:
                        out_chunk = chunk
                    if out_chunk:
                        fh.write(out_chunk)
                        hasher.update(out_chunk)
                        total_out += len(out_chunk)
                if decryptor is not None:
                    tail = decryptor.finalize()
                    if tail:
                        fh.write(tail)
                        hasher.update(tail)
                        total_out += len(tail)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            return total_out, hasher.hexdigest()
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ collision-safe target paths
    def _resolve_target_path(
        self,
        desired: Path,
        *,
        owned_path: str = "",
        allow_overwrite: bool = False,
    ) -> Path:
        owned_norm = ""
        if owned_path:
            try:
                owned_norm = os.path.normcase(os.path.abspath(owned_path))
            except OSError:
                owned_norm = ""
        desired_norm = os.path.normcase(os.path.abspath(str(desired)))
        if allow_overwrite or (owned_norm and owned_norm == desired_norm):
            return desired
        if not desired.exists():
            return desired
        counter = 2
        while True:
            if desired.suffix:
                cand = desired.with_name(f"{desired.stem} ({counter}){desired.suffix}")
            else:
                cand = desired.with_name(f"{desired.name} ({counter})")
            if not cand.exists():
                return cand
            counter += 1

    # ------------------------------------------------------------------ cover sidecar
    def _save_cover_sidecar(
        self,
        *,
        final_output: Path,
        cover_url: str,
        cover_fetcher: Callable[[], bytes | None] | None,
        headers: dict[str, str],
        session: requests.Session,
        task_id: str,
        gen: int,
    ) -> str:
        raw: bytes | None = None
        if callable(cover_fetcher):
            try:
                fetched = cover_fetcher()
                if isinstance(fetched, (bytes, bytearray, memoryview)) and len(fetched) > 0:
                    raw = bytes(fetched)
            except Exception:  # noqa: BLE001
                logger.debug("cover_fetcher 获取封面失败，忽略", exc_info=True)
        if raw is None and cover_url:
            try:
                data, _, _ = self._http_fetch_bytes(
                    cover_url,
                    headers=headers,
                    session=session,
                    task_id=task_id,
                    gen=gen,
                    max_bytes=_MAX_COVER_BYTES,
                )
                if data:
                    raw = data
            except _TaskInterrupted:
                return ""
            except Exception:  # noqa: BLE001
                logger.debug("HTTP 获取封面失败，忽略", exc_info=True)
        if not raw:
            return ""
        try:
            if final_output.is_dir():
                cover_path = final_output.parent / f"{final_output.name}.jpg"
            else:
                cover_path = final_output.with_suffix(".jpg")
            durable.atomic_export_bytes(
                cover_path,
                raw,
                retries=durable.BACKGROUND_RETRIES,
                max_wait=durable.BACKGROUND_MAX_WAIT,
            )
            return str(cover_path)
        except Exception:  # noqa: BLE001
            logger.debug("保存封面 sidecar 失败，忽略", exc_info=True)
            return ""

    # ------------------------------------------------------------------ video engine
    def _run_video_task(self, task_id: str, gen: int) -> None:
        self._check_interrupted(task_id, gen)
        with self._lock:
            task = self._tasks.get(task_id)
            rt = self._runtime.get(task_id)
            if task is None or rt is None or rt.generation != gen:
                return
            stream_url = rt.stream_url or task.stream_url
            headers = dict(rt.headers or task.headers)
            cover_url = rt.cover_url or task.cover_url
            cover_fetcher = rt.cover_fetcher
            stream_resolver = rt.stream_resolver
            custom_dir = task.custom_output_dir
            title = task.title
            section_key = task.section_key
            owned_output = task.output_path
            force_flag = rt.force
            cfg = replace(self._settings)

        # Lazy stream resolution inside worker thread
        if not stream_url and callable(stream_resolver):
            self._check_interrupted(task_id, gen)
            resolved = stream_resolver()
            resolved_preview: bool | None = None
            if isinstance(resolved, tuple):
                if len(resolved) >= 3:
                    stream_url = str(resolved[0] or "").strip()
                    res_hdrs = resolved[1]
                    resolved_preview = bool(resolved[2])
                elif len(resolved) == 2:
                    stream_url, res_hdrs = str(resolved[0] or "").strip(), resolved[1]
                elif len(resolved) == 1:
                    stream_url, res_hdrs = str(resolved[0] or "").strip(), {}
                else:
                    stream_url, res_hdrs = "", {}
                if isinstance(res_hdrs, dict):
                    headers.update({str(k): str(v) for k, v in res_hdrs.items() if str(k or "").strip()})
            elif isinstance(resolved, str):
                stream_url = resolved.strip()
            elif hasattr(resolved, "url"):
                stream_url = str(getattr(resolved, "url", "") or "").strip()
                res_hdrs = getattr(resolved, "headers", None)
                if isinstance(res_hdrs, dict):
                    headers.update({str(k): str(v) for k, v in res_hdrs.items() if str(k or "").strip()})

            if not stream_url:
                raise RuntimeError("未能解析到可用的视频流地址")
            stream_url = self._validate_url(stream_url)
            snap_resolved: PortalCacheTask | None = None
            with self._lock:
                task_obj = self._tasks.get(task_id)
                rt_obj = self._runtime.get(task_id)
                if task_obj is not None and rt_obj is not None and rt_obj.generation == gen:
                    rt_obj.stream_url = stream_url
                    rt_obj.headers = dict(headers)
                    task_obj.stream_url = stream_url
                    task_obj.headers = dict(headers)
                    if resolved_preview is not None:
                        task_obj.is_preview = resolved_preview
                    snap_resolved = self._snapshot(task_obj)
            self._save_state()
            if snap_resolved is not None:
                self._notify("task_updated", snap_resolved)
        else:
            stream_url = self._validate_url(stream_url)

        base_dir = self.effective_output_dir(custom_dir)
        if cfg.organize_by_section:
            sub = SECTION_SUBFOLDERS.get(section_key, _sanitize_filename(section_key, "video"))
            target_dir = base_dir / sub
        else:
            target_dir = base_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        self._ensure_disk_space(target_dir)

        safe_title = _sanitize_filename(title, "video")
        sh = _short_hash(task_id)
        stem = f"{safe_title}__{sh}"

        sess = self._create_http_session()
        try:
            if is_hls_url(stream_url):
                playlist_raw, final_url, _ = self._http_fetch_bytes(
                    stream_url,
                    headers=headers,
                    session=sess,
                    task_id=task_id,
                    gen=gen,
                    max_bytes=_MAX_PLAYLIST_BYTES,
                )
                playlist_text = playlist_raw.decode("utf-8-sig", errors="replace")
                if "#EXTM3U" not in playlist_text[:2048]:
                    raise RuntimeError("返回内容不是有效的 HLS 播放列表")
                final_path, total_units, total_bytes = self._download_hls(
                    playlist_text=playlist_text,
                    playlist_url=final_url,
                    headers=headers,
                    session=sess,
                    target_dir=target_dir,
                    stem=stem,
                    short_hash=sh,
                    owned_output=owned_output,
                    force_flag=force_flag,
                    cfg=cfg,
                    task_id=task_id,
                    gen=gen,
                )
            else:
                final_path, total_units, total_bytes = self._download_direct_or_hls_probe(
                    stream_url=stream_url,
                    headers=headers,
                    session=sess,
                    target_dir=target_dir,
                    stem=stem,
                    short_hash=sh,
                    owned_output=owned_output,
                    force_flag=force_flag,
                    cfg=cfg,
                    task_id=task_id,
                    gen=gen,
                )

            cover_path = ""
            if cfg.save_cover_sidecar:
                cover_path = self._save_cover_sidecar(
                    final_output=final_path,
                    cover_url=cover_url,
                    cover_fetcher=cover_fetcher,
                    headers=headers,
                    session=sess,
                    task_id=task_id,
                    gen=gen,
                )

            snap_done: PortalCacheTask | None = None
            with self._lock:
                task_obj = self._tasks.get(task_id)
                rt_obj = self._runtime.get(task_id)
                if task_obj is not None and rt_obj is not None and rt_obj.generation == gen:
                    task_obj.status = "completed"
                    task_obj.output_path = str(final_path)
                    task_obj.cover_path = cover_path
                    task_obj.done_units = total_units
                    task_obj.total_units = total_units
                    task_obj.bytes_written = total_bytes
                    task_obj.speed_bps = 0.0
                    task_obj.progress_pct = 100.0
                    task_obj.error = ""
                    task_obj.updated_at = time.time()
                    snap_done = self._snapshot(task_obj)
            self._save_state()
            if snap_done is not None:
                self._notify("task_completed", snap_done)
        finally:
            self._close_http_session(sess)

    def _download_direct_or_hls_probe(
        self,
        *,
        stream_url: str,
        headers: dict[str, str],
        session: requests.Session,
        target_dir: Path,
        stem: str,
        short_hash: str,
        owned_output: str,
        force_flag: bool,
        cfg: PortalCacheSettings,
        task_id: str,
        gen: int,
    ) -> tuple[Path, int, int]:
        part_path = target_dir / f"{stem}.part"
        self._register_temp_path(task_id, gen, part_path)

        existing_size = 0
        try:
            if part_path.is_file():
                existing_size = part_path.stat().st_size
        except OSError:
            existing_size = 0

        extra_headers = {"Range": f"bytes={existing_size}-"} if existing_size > 0 else None
        resp, final_url = self._http_open(
            stream_url,
            headers=headers,
            session=session,
            task_id=task_id,
            gen=gen,
            extra_headers=extra_headers,
        )

        # Handle 416 Range Not Satisfiable gracefully
        if resp.status_code == 416:
            cr_total = _parse_content_range_total(resp.headers.get("Content-Range", ""))
            resp.close()
            if existing_size > 0 and cr_total == existing_size:
                final_path = self._resolve_target_path(
                    target_dir / f"{stem}.mp4",
                    owned_path=owned_output,
                    allow_overwrite=force_flag,
                )
                durable.fsync_replace(part_path, final_path)
                self._unregister_temp_path(task_id, gen, part_path)
                return final_path, existing_size, existing_size
            existing_size = 0
            resp, final_url = self._http_open(
                stream_url,
                headers=headers,
                session=session,
                task_id=task_id,
                gen=gen,
            )

        completed = False
        try:
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}")

            ctype = (resp.headers.get("Content-Type") or "").lower()
            is_partial = resp.status_code == 206 and existing_size > 0
            if not is_partial:
                existing_size = 0

            content_len = 0
            try:
                content_len = int(resp.headers.get("Content-Length") or 0)
            except ValueError:
                content_len = 0

            if is_partial:
                cr_total = _parse_content_range_total(resp.headers.get("Content-Range", ""))
                total_bytes = cr_total if cr_total > 0 else (existing_size + content_len if content_len > 0 else 0)
            else:
                total_bytes = content_len if content_len > 0 else 0

            if total_bytes > existing_size:
                self._ensure_disk_space(target_dir, estimated_bytes=(total_bytes - existing_size))

            chunk_iter = resp.iter_content(chunk_size=_DIRECT_CHUNK_SIZE)
            first_chunk = b""
            for chunk in chunk_iter:
                self._check_interrupted(task_id, gen)
                if chunk:
                    first_chunk = chunk
                    break

            # Detect HLS by response body (#EXTM3U) or MIME when starting fresh
            if not is_partial and first_chunk:
                lead = first_chunk.lstrip(b"\xef\xbb\xbf \t\r\n")
                looks_m3u8 = lead.startswith(b"#EXTM3U") or "mpegurl" in ctype
                if looks_m3u8:
                    buf = bytearray(first_chunk)
                    for chunk in chunk_iter:
                        self._check_interrupted(task_id, gen)
                        if chunk:
                            buf.extend(chunk)
                            if len(buf) > _MAX_PLAYLIST_BYTES:
                                break
                    resp.close()
                    playlist_text = bytes(buf).decode("utf-8-sig", errors="replace")
                    if "#EXTM3U" in playlist_text[:2048]:
                        self._unregister_temp_path(task_id, gen, part_path)
                        return self._download_hls(
                            playlist_text=playlist_text,
                            playlist_url=final_url,
                            headers=headers,
                            session=session,
                            target_dir=target_dir,
                            stem=stem,
                            short_hash=short_hash,
                            owned_output=owned_output,
                            force_flag=force_flag,
                            cfg=cfg,
                            task_id=task_id,
                            gen=gen,
                        )

            bytes_written = existing_size
            session_bytes = 0
            t0 = time.monotonic()

            mode = "r+b" if (is_partial and part_path.is_file()) else "wb"
            with part_path.open(mode) as fh:
                if is_partial:
                    fh.seek(existing_size)
                    fh.truncate(existing_size)
                if first_chunk:
                    fh.write(first_chunk)
                    bytes_written += len(first_chunk)
                    session_bytes += len(first_chunk)
                    elapsed = max(0.001, time.monotonic() - t0)
                    self._update_progress(
                        task_id,
                        gen,
                        done_units=bytes_written,
                        total_units=total_bytes,
                        bytes_written=bytes_written,
                        speed_bps=session_bytes / elapsed,
                    )
                for chunk in chunk_iter:
                    self._check_interrupted(task_id, gen)
                    if not chunk:
                        continue
                    fh.write(chunk)
                    bytes_written += len(chunk)
                    session_bytes += len(chunk)
                    elapsed = max(0.001, time.monotonic() - t0)
                    self._update_progress(
                        task_id,
                        gen,
                        done_units=bytes_written,
                        total_units=total_bytes,
                        bytes_written=bytes_written,
                        speed_bps=session_bytes / elapsed,
                    )
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass

            if bytes_written <= 0:
                raise RuntimeError("视频文件为空")
            if total_bytes > 0 and bytes_written < total_bytes:
                raise RuntimeError(f"视频下载不完整（已写入 {bytes_written}/{total_bytes} 字节）")

            final_path = self._resolve_target_path(
                target_dir / f"{stem}.mp4",
                owned_path=owned_output,
                allow_overwrite=force_flag,
            )
            durable.fsync_replace(part_path, final_path)
            completed = True
            self._unregister_temp_path(task_id, gen, part_path)
            return final_path, bytes_written, bytes_written
        except _TaskInterrupted as sig:
            if sig.reason == "canceled":
                self._cleanup_paths([part_path])
                self._unregister_temp_path(task_id, gen, part_path)
            raise
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass
            if completed:
                self._unregister_temp_path(task_id, gen, part_path)

    # ------------------------------------------------------------------ HLS engine
    def _resolve_hls_media_playlist(
        self,
        *,
        playlist_text: str,
        playlist_url: str,
        headers: dict[str, str],
        session: requests.Session,
        task_id: str,
        gen: int,
        depth: int = 0,
    ) -> tuple[list[_HlsSegment], list[_HlsMap]]:
        if depth > 3:
            raise RuntimeError("HLS 播放列表嵌套层级过深")

        lines = [ln.strip() for ln in playlist_text.splitlines()]
        # Detect master playlist (#EXT-X-STREAM-INF)
        variants: list[tuple[int, int, str]] = []
        idx = 0
        while idx < len(lines):
            line = lines[idx]
            if line.startswith("#EXT-X-STREAM-INF:"):
                attrs = _parse_m3u8_attrs(line.split(":", 1)[1])
                bw = _safe_nonneg_int(attrs.get("BANDWIDTH") or attrs.get("AVERAGE-BANDWIDTH"), 0)
                j = idx + 1
                while j < len(lines) and (not lines[j] or lines[j].startswith("#")):
                    j += 1
                if j < len(lines):
                    variant_url = urljoin(playlist_url, lines[j])
                    variants.append((bw, len(variants), variant_url))
                    idx = j + 1
                    continue
            idx += 1

        if variants:
            # Highest bandwidth first, preserving order on ties
            variants.sort(key=lambda item: (-item[0], item[1]))
            best_url = self._validate_url(variants[0][2])
            raw, final_url, _ = self._http_fetch_bytes(
                best_url,
                headers=headers,
                session=session,
                task_id=task_id,
                gen=gen,
                max_bytes=_MAX_PLAYLIST_BYTES,
            )
            sub_text = raw.decode("utf-8-sig", errors="replace")
            return self._resolve_hls_media_playlist(
                playlist_text=sub_text,
                playlist_url=final_url,
                headers=headers,
                session=session,
                task_id=task_id,
                gen=gen,
                depth=depth + 1,
            )

        # Media playlist parsing
        media_sequence = 0
        current_key: _HlsKey | None = None
        current_map: _HlsMap | None = None
        init_maps: list[_HlsMap] = []
        seen_maps: set[_HlsMap] = set()
        pending_byterange: tuple[int, int] | None = None
        last_byterange_end = 0
        segments: list[_HlsSegment] = []

        for line in lines:
            if not line:
                continue
            if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                media_sequence = _safe_nonneg_int(line.split(":", 1)[1].strip(), 0)
            elif line.startswith("#EXT-X-KEY:"):
                attrs = _parse_m3u8_attrs(line.split(":", 1)[1])
                method = (attrs.get("METHOD") or "NONE").upper()
                if method == "NONE":
                    current_key = None
                elif method == "AES-128":
                    raw_uri = attrs.get("URI") or ""
                    if not raw_uri:
                        raise RuntimeError("HLS AES-128 缺少密钥地址")
                    key_url = self._validate_url(urljoin(playlist_url, raw_uri))
                    iv_bytes = _parse_hex_iv(attrs.get("IV", "")) if attrs.get("IV") else None
                    current_key = _HlsKey(method="AES-128", uri=key_url, iv=iv_bytes)
                else:
                    raise RuntimeError(f"不支持的 HLS 加密方式：{method}")
            elif line.startswith("#EXT-X-MAP:"):
                attrs = _parse_m3u8_attrs(line.split(":", 1)[1])
                raw_uri = attrs.get("URI") or ""
                if raw_uri:
                    map_url = self._validate_url(urljoin(playlist_url, raw_uri))
                    br = _parse_byterange(attrs.get("BYTERANGE", ""), 0) if attrs.get("BYTERANGE") else None
                    current_map = _HlsMap(uri=map_url, byterange=br, key=current_key)
                    if current_map not in seen_maps:
                        seen_maps.add(current_map)
                        init_maps.append(current_map)
            elif line.startswith("#EXT-X-BYTERANGE:"):
                br = _parse_byterange(line.split(":", 1)[1], last_byterange_end)
                if br is not None:
                    pending_byterange = br
                    last_byterange_end = br[0] + br[1]
            elif line.startswith("#"):
                continue
            else:
                seg_url = self._validate_url(urljoin(playlist_url, line))
                seg_idx = len(segments)
                segments.append(
                    _HlsSegment(
                        index=seg_idx,
                        seq=media_sequence + seg_idx,
                        url=seg_url,
                        key=current_key,
                        init_map=current_map,
                        byterange=pending_byterange,
                    )
                )
                pending_byterange = None

        if not segments:
            raise RuntimeError("HLS 播放列表未包含可用分片")
        return segments, init_maps

    @staticmethod
    def _hls_playlist_fingerprint(
        segments: list[_HlsSegment],
        init_maps: list[_HlsMap],
    ) -> str:
        """Compute a secret-free SHA-256 fingerprint for segment-manifest resume matching."""
        h = hashlib.sha256()
        h.update(f"segs={len(segments)};maps={len(init_maps)}\n".encode("utf-8"))
        for m in init_maps:
            clean_m = _sanitize_url_for_disk(m.uri)
            sp = urlsplit(clean_m)
            h.update(f"M:{sp.path}:{m.byterange}\n".encode("utf-8"))
        for seg in segments:
            clean_s = _sanitize_url_for_disk(seg.url)
            sp = urlsplit(clean_s)
            key_flag = "A" if (seg.key is not None and seg.key.method == "AES-128") else "N"
            h.update(f"S:{seg.index}:{seg.seq}:{key_flag}:{sp.path}:{seg.byterange}\n".encode("utf-8"))
        return h.hexdigest()

    @staticmethod
    def _purge_stale_part_files(tmp_dir: Path) -> None:
        try:
            with os.scandir(tmp_dir) as it:
                for entry in it:
                    name = entry.name
                    if name == HLS_MANIFEST_FILENAME:
                        continue
                    if name.endswith((".part", ".tmp")):
                        try:
                            Path(entry.path).unlink(missing_ok=True)
                        except OSError:
                            pass
        except OSError:
            pass

    def _download_hls(
        self,
        *,
        playlist_text: str,
        playlist_url: str,
        headers: dict[str, str],
        session: requests.Session,
        target_dir: Path,
        stem: str,
        short_hash: str,
        owned_output: str,
        force_flag: bool,
        cfg: PortalCacheSettings,
        task_id: str,
        gen: int,
    ) -> tuple[Path, int, int]:
        segments, init_maps = self._resolve_hls_media_playlist(
            playlist_text=playlist_text,
            playlist_url=playlist_url,
            headers=headers,
            session=session,
            task_id=task_id,
            gen=gen,
        )
        total_segs = len(segments)
        tmp_dir = target_dir / f"_tmp_{short_hash}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        self._register_temp_path(task_id, gen, tmp_dir)

        manifest_path = tmp_dir / HLS_MANIFEST_FILENAME
        fingerprint = self._hls_playlist_fingerprint(segments, init_maps)
        manifest_lock = threading.Lock()

        # Remove orphaned partial segment files from any prior abrupt stop/crash.
        self._purge_stale_part_files(tmp_dir)

        # Load & validate atomic .part segment-manifest for pause/restart resume.
        loaded_manifest_res = durable.read_json(
            manifest_path,
            expect=dict,
            retries=durable.GUI_RETRIES,
            max_wait=durable.GUI_MAX_WAIT,
        )
        loaded_manifest = loaded_manifest_res.data if isinstance(loaded_manifest_res.data, dict) else {}
        manifest_valid = (
            bool(loaded_manifest)
            and loaded_manifest.get("task_id") == task_id
            and loaded_manifest.get("total_segments") == total_segs
            and loaded_manifest.get("playlist_fingerprint") == fingerprint
        )
        if loaded_manifest and not manifest_valid:
            # Playlist changed across runs — discard incompatible checkpoint segments.
            try:
                with os.scandir(tmp_dir) as it:
                    for entry in it:
                        if entry.name.endswith(".seg") or entry.name == HLS_MANIFEST_FILENAME:
                            Path(entry.path).unlink(missing_ok=True)
            except OSError:
                pass
            loaded_manifest = {}

        manifest_state: dict[str, Any] = {
            "schema": _STATE_SCHEMA_VERSION,
            "task_id": task_id,
            "playlist_fingerprint": fingerprint,
            "total_segments": total_segs,
            "init_maps": dict(loaded_manifest.get("init_maps") or {}) if manifest_valid else {},
            "completed": dict(loaded_manifest.get("completed") or {}) if manifest_valid else {},
            "updated_at": time.time(),
        }

        def _flush_manifest_locked() -> None:
            manifest_state["updated_at"] = time.time()
            snap_payload = {
                "schema": manifest_state["schema"],
                "task_id": manifest_state["task_id"],
                "playlist_fingerprint": manifest_state["playlist_fingerprint"],
                "total_segments": manifest_state["total_segments"],
                "init_maps": dict(manifest_state["init_maps"]),
                "completed": dict(manifest_state["completed"]),
                "updated_at": manifest_state["updated_at"],
            }
            try:
                durable.atomic_write_json(
                    manifest_path,
                    snap_payload,
                    retries=durable.BACKGROUND_RETRIES,
                    max_wait=durable.BACKGROUND_MAX_WAIT,
                )
            except OSError as exc:
                logger.debug("写入 HLS 分片清单失败：%s", exc)

        def _verify_cached_seg(seg_path: Path, entry: Any) -> tuple[bool, int, str]:
            try:
                if not seg_path.is_file():
                    return False, 0, ""
                sz = seg_path.stat().st_size
                if sz <= 0:
                    return False, 0, ""
            except OSError:
                return False, 0, ""
            digest = _file_sha256(seg_path)
            if isinstance(entry, dict):
                exp_sz = _safe_nonneg_int(entry.get("size"), 0)
                exp_sha = str(entry.get("sha256") or "").strip().lower()
                if (exp_sz > 0 and sz != exp_sz) or (exp_sha and digest.lower() != exp_sha):
                    try:
                        seg_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return False, 0, ""
            return True, sz, digest

        keep_tmp = False
        worker_sessions: list[requests.Session] = []
        worker_sessions_lock = threading.Lock()
        tls_sess = threading.local()

        def _worker_session() -> requests.Session:
            s = getattr(tls_sess, "session", None)
            if s is None:
                s = self._create_http_session()
                tls_sess.session = s
                with worker_sessions_lock:
                    worker_sessions.append(s)
            return s

        try:
            # Fetch & cache AES-128 keys
            key_cache: dict[str, bytes] = {}
            unique_key_uris: list[str] = []
            for m in init_maps:
                if m.key is not None and m.key.uri not in key_cache and m.key.uri not in unique_key_uris:
                    unique_key_uris.append(m.key.uri)
            for seg in segments:
                if seg.key is not None and seg.key.uri not in key_cache and seg.key.uri not in unique_key_uris:
                    unique_key_uris.append(seg.key.uri)
            for key_uri in unique_key_uris:
                self._check_interrupted(task_id, gen)
                kdata, _, _ = self._http_fetch_bytes(
                    key_uri,
                    headers=headers,
                    session=session,
                    task_id=task_id,
                    gen=gen,
                    max_bytes=_MAX_KEY_BYTES,
                )
                if len(kdata) != 16:
                    raise RuntimeError(f"HLS AES-128 密钥长度无效（{len(kdata)} 字节）")
                key_cache[key_uri] = kdata

            # Fetch init map segment(s) if present (fMP4 / CMAF) using atomic .part + streaming AES-128
            init_files: list[Path] = []
            manifest_dirty = False
            for idx_m, imap in enumerate(init_maps):
                self._check_interrupted(task_id, gen)
                init_name = f"init_{idx_m:03d}.seg"
                init_path = tmp_dir / init_name
                map_key_str = str(idx_m)
                ok_init, init_sz, init_sha = _verify_cached_seg(
                    init_path,
                    manifest_state["init_maps"].get(map_key_str),
                )
                if not ok_init:
                    extra = (
                        {"Range": f"bytes={imap.byterange[0]}-{imap.byterange[0] + imap.byterange[1] - 1}"}
                        if imap.byterange is not None
                        else None
                    )
                    init_part = tmp_dir / f"{init_name}.{threading.get_ident()}.part"
                    aes_k = key_cache[imap.key.uri] if (imap.key is not None and imap.key.method == "AES-128") else None
                    aes_iv = (
                        (imap.key.iv if imap.key.iv is not None else (0).to_bytes(16, "big"))
                        if aes_k is not None
                        else None
                    )
                    try:
                        init_sz, init_sha = self._http_stream_to_file(
                            imap.uri,
                            init_part,
                            headers=headers,
                            session=session,
                            task_id=task_id,
                            gen=gen,
                            max_bytes=16 * 1024 * 1024,
                            extra_headers=extra,
                            aes_key=aes_k,
                            aes_iv=aes_iv,
                        )
                        if init_sz <= 0:
                            raise RuntimeError("HLS 初始化分片为空")
                        durable._replace(
                            init_part,
                            init_path,
                            retries=durable.BACKGROUND_RETRIES,
                            max_wait=durable.BACKGROUND_MAX_WAIT,
                        )
                    finally:
                        try:
                            init_part.unlink(missing_ok=True)
                        except OSError:
                            pass
                    with manifest_lock:
                        manifest_state["init_maps"][map_key_str] = {
                            "file": init_name,
                            "size": init_sz,
                            "sha256": init_sha,
                        }
                        manifest_dirty = True
                elif map_key_str not in manifest_state["init_maps"]:
                    with manifest_lock:
                        manifest_state["init_maps"][map_key_str] = {
                            "file": init_name,
                            "size": init_sz,
                            "sha256": init_sha,
                        }
                        manifest_dirty = True
                init_files.append(init_path)

            # Determine verified checkpointed segments for resume
            done_count = 0
            bytes_total = sum(p.stat().st_size for p in init_files if p.is_file())
            pending_segs: list[_HlsSegment] = []
            for seg in segments:
                seg_name = f"{seg.index:06d}.seg"
                seg_file = tmp_dir / seg_name
                seg_key_str = str(seg.index)
                ok_seg, seg_sz, seg_sha = _verify_cached_seg(
                    seg_file,
                    manifest_state["completed"].get(seg_key_str),
                )
                if ok_seg:
                    done_count += 1
                    bytes_total += seg_sz
                    if seg_key_str not in manifest_state["completed"]:
                        manifest_state["completed"][seg_key_str] = {
                            "file": seg_name,
                            "size": seg_sz,
                            "sha256": seg_sha,
                            "seq": seg.seq,
                        }
                        manifest_dirty = True
                    continue
                if seg_key_str in manifest_state["completed"]:
                    manifest_state["completed"].pop(seg_key_str, None)
                    manifest_dirty = True
                pending_segs.append(seg)

            if manifest_dirty or not manifest_path.is_file():
                with manifest_lock:
                    _flush_manifest_locked()

            self._update_progress(
                task_id,
                gen,
                done_units=done_count,
                total_units=total_segs,
                bytes_written=bytes_total,
                speed_bps=0.0,
                force_notify=True,
            )

            prog_lock = threading.Lock()
            session_bytes = 0
            t0 = time.monotonic()

            def _fetch_one(seg: _HlsSegment) -> tuple[int, str]:
                self._check_interrupted(task_id, gen)
                extra = (
                    {"Range": f"bytes={seg.byterange[0]}-{seg.byterange[0] + seg.byterange[1] - 1}"}
                    if seg.byterange is not None
                    else None
                )
                aes_k = key_cache[seg.key.uri] if (seg.key is not None and seg.key.method == "AES-128") else None
                aes_iv = (
                    (seg.key.iv if seg.key.iv is not None else seg.seq.to_bytes(16, "big"))
                    if aes_k is not None
                    else None
                )
                seg_name = f"{seg.index:06d}.seg"
                seg_file = tmp_dir / seg_name
                seg_part = tmp_dir / f"{seg_name}.{threading.get_ident()}.part"
                sess_local = _worker_session()
                last_exc: Exception | None = None
                seg_sz = 0
                seg_sha = ""
                for attempt in range(_SEGMENT_RETRIES + 1):
                    self._check_interrupted(task_id, gen)
                    try:
                        seg_sz, seg_sha = self._http_stream_to_file(
                            seg.url,
                            seg_part,
                            headers=headers,
                            session=sess_local,
                            task_id=task_id,
                            gen=gen,
                            max_bytes=64 * 1024 * 1024,
                            extra_headers=extra,
                            aes_key=aes_k,
                            aes_iv=aes_iv,
                        )
                        if seg_sz <= 0:
                            raise RuntimeError(f"分片 #{seg.index} 为空")
                        durable._replace(
                            seg_part,
                            seg_file,
                            retries=durable.BACKGROUND_RETRIES,
                            max_wait=durable.BACKGROUND_MAX_WAIT,
                        )
                        break
                    except _TaskInterrupted:
                        try:
                            seg_part.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise
                    except Exception as exc:  # noqa: BLE001
                        try:
                            seg_part.unlink(missing_ok=True)
                        except OSError:
                            pass
                        last_exc = exc
                        if attempt >= _SEGMENT_RETRIES:
                            raise
                        time.sleep(0.15 * (attempt + 1))
                else:
                    if last_exc is not None:
                        raise last_exc
                return seg_sz, seg_sha

            if pending_segs:
                # Bounded 4-segment parallel prefetch pool (respecting lower explicit settings like 1).
                max_workers = max(
                    1,
                    min(int(cfg.segment_workers or HLS_SEGMENT_WORKERS), HLS_SEGMENT_WORKERS, len(pending_segs)),
                )
                pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=f"hls-{short_hash}")
                try:
                    in_flight: dict[Future[tuple[int, str]], _HlsSegment] = {}
                    seg_iter = iter(pending_segs)
                    window = max_workers

                    def _refill() -> None:
                        while len(in_flight) < window and not self._is_stopped(task_id, gen):
                            try:
                                nxt = next(seg_iter)
                            except StopIteration:
                                break
                            in_flight[pool.submit(_fetch_one, nxt)] = nxt

                    _refill()
                    first_err: BaseException | None = None
                    while in_flight:
                        done_set, _ = wait(list(in_flight.keys()), timeout=0.1, return_when=FIRST_COMPLETED)
                        for fut in done_set:
                            seg_obj = in_flight.pop(fut, None)
                            try:
                                seg_sz, seg_sha = fut.result()
                            except BaseException as exc:  # noqa: BLE001
                                if first_err is None:
                                    first_err = exc
                                continue
                            if seg_obj is not None:
                                with manifest_lock:
                                    manifest_state["completed"][str(seg_obj.index)] = {
                                        "file": f"{seg_obj.index:06d}.seg",
                                        "size": seg_sz,
                                        "sha256": seg_sha,
                                        "seq": seg_obj.seq,
                                    }
                                    _flush_manifest_locked()
                            with prog_lock:
                                done_count += 1
                                bytes_total += seg_sz
                                session_bytes += seg_sz
                                cur_done = done_count
                                cur_bytes = bytes_total
                                elapsed = max(0.001, time.monotonic() - t0)
                                spd = session_bytes / elapsed
                            self._update_progress(
                                task_id,
                                gen,
                                done_units=cur_done,
                                total_units=total_segs,
                                bytes_written=cur_bytes,
                                speed_bps=spd,
                            )
                        if first_err is not None or self._is_stopped(task_id, gen):
                            for pending_fut in list(in_flight.keys()):
                                pending_fut.cancel()
                            break
                        _refill()
                finally:
                    pool.shutdown(wait=True, cancel_futures=True)

                self._check_interrupted(task_id, gen)
                if first_err is not None:
                    raise first_err

            self._check_interrupted(task_id, gen)

            # Disk-space precheck before concatenation and optional zero-reencode MP4 remux
            exe = self._resolve_ffmpeg() if cfg.remux_to_mp4 else ""
            will_remux = bool(cfg.remux_to_mp4 and exe)
            self._ensure_disk_space(
                target_dir,
                estimated_bytes=(bytes_total * 2 if will_remux else bytes_total),
            )

            # Concatenate init map(s) + ordered segments
            is_fmp4 = bool(init_files)
            concat_path = tmp_dir / ("concat.mp4" if is_fmp4 else "concat.ts")
            concat_bytes = 0
            with concat_path.open("wb") as out_fh:
                for init_p in init_files:
                    with init_p.open("rb") as in_fh:
                        shutil.copyfileobj(in_fh, out_fh, length=256 * 1024)
                for seg in segments:
                    self._check_interrupted(task_id, gen)
                    seg_p = tmp_dir / f"{seg.index:06d}.seg"
                    with seg_p.open("rb") as in_fh:
                        shutil.copyfileobj(in_fh, out_fh, length=256 * 1024)
                out_fh.flush()
            concat_bytes = concat_path.stat().st_size
            if concat_bytes <= 0:
                raise RuntimeError("合并后的视频内容为空")

            # Optional lossless zero-reencode FFmpeg remux to MP4 (+faststart)
            final_path: Path | None = None
            if will_remux:
                out_tmp_mp4 = target_dir / f".{stem}.{os.getpid()}.{threading.get_ident()}.tmp.mp4"
                try:
                    ok = self._run_ffmpeg_remux(exe, concat_path, out_tmp_mp4, task_id, gen)
                    if ok and out_tmp_mp4.is_file() and out_tmp_mp4.stat().st_size > 0:
                        final_path = self._resolve_target_path(
                            target_dir / f"{stem}.mp4",
                            owned_path=owned_output,
                            allow_overwrite=force_flag,
                        )
                        durable.fsync_replace(out_tmp_mp4, final_path)
                finally:
                    try:
                        out_tmp_mp4.unlink(missing_ok=True)
                    except OSError:
                        pass

            # Clean fallback to .ts (or .mp4 for fMP4) when remux_to_mp4=False, ffmpeg missing, or remux failed
            if final_path is None:
                fallback_ext = ".mp4" if is_fmp4 else ".ts"
                out_tmp_raw = target_dir / f".{stem}.{os.getpid()}.{threading.get_ident()}.tmp{fallback_ext}"
                try:
                    durable._replace(
                        concat_path,
                        out_tmp_raw,
                        retries=durable.BACKGROUND_RETRIES,
                        max_wait=durable.BACKGROUND_MAX_WAIT,
                    )
                    if not out_tmp_raw.is_file() or out_tmp_raw.stat().st_size <= 0:
                        raise RuntimeError("输出视频文件为空")
                    final_path = self._resolve_target_path(
                        target_dir / f"{stem}{fallback_ext}",
                        owned_path=owned_output,
                        allow_overwrite=force_flag,
                    )
                    durable.fsync_replace(out_tmp_raw, final_path)
                finally:
                    try:
                        out_tmp_raw.unlink(missing_ok=True)
                    except OSError:
                        pass

            final_size = final_path.stat().st_size
            return final_path, total_segs, final_size
        except _TaskInterrupted as sig:
            if sig.reason in {"paused", "shutdown"}:
                keep_tmp = True
                with manifest_lock:
                    _flush_manifest_locked()
            raise
        except Exception:
            # Keep checkpointed segments & atomic manifest on failure so retry_task can reuse them
            keep_tmp = True
            with manifest_lock:
                _flush_manifest_locked()
            raise
        finally:
            for ws in worker_sessions:
                self._close_http_session(ws)
            if not keep_tmp:
                self._cleanup_paths([tmp_dir])
                self._unregister_temp_path(task_id, gen, tmp_dir)

    def _run_ffmpeg_remux_once(
        self,
        cmd: list[str],
        task_id: str,
        gen: int,
    ) -> tuple[bool, str]:
        self._check_interrupted(task_id, gen)
        flags = ffmpeg_creationflags()
        proc: subprocess.Popen | None = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=flags,
            )
        except OSError as exc:
            logger.debug("启动 FFmpeg 封装失败，回退原始流：%s", exc)
            return False, str(exc)

        with self._lock:
            rt = self._runtime.get(task_id)
            if rt is not None and rt.generation == gen:
                rt.active_procs.add(proc)

        tail_buf = bytearray()
        tail_cap = 8192

        def _drain_stderr() -> None:
            pipe = proc.stderr
            if pipe is None:
                return
            raw_pipe = getattr(pipe, "raw", None)
            read_fn = getattr(raw_pipe, "read", None) if raw_pipe is not None else None
            if not callable(read_fn):
                read_fn = getattr(pipe, "read", None)
            if not callable(read_fn):
                return
            try:
                while True:
                    chunk = read_fn(4096)
                    if not chunk:
                        break
                    if isinstance(chunk, str):
                        chunk = chunk.encode("utf-8", errors="replace")
                    if len(chunk) >= tail_cap:
                        tail_buf[:] = chunk[-tail_cap:]
                    else:
                        overflow = len(tail_buf) + len(chunk) - tail_cap
                        if overflow > 0:
                            del tail_buf[:overflow]
                        tail_buf.extend(chunk)
            except Exception:  # noqa: BLE001
                pass

        stderr_thread: threading.Thread | None = None
        if proc.stderr is not None and callable(getattr(proc.stderr, "read", None)):
            stderr_thread = threading.Thread(
                target=_drain_stderr,
                name=f"portal-ffmpeg-stderr-{task_id[:16]}",
                daemon=True,
            )
            stderr_thread.start()

        deadline = time.monotonic() + _FFMPEG_TIMEOUT_S
        try:
            while proc.poll() is None:
                if self._is_stopped(task_id, gen):
                    self._terminate_proc(proc)
                    if stderr_thread is not None:
                        stderr_thread.join(timeout=1.0)
                    self._check_interrupted(task_id, gen)
                    return False, "interrupted"
                if time.monotonic() >= deadline:
                    self._terminate_proc(proc)
                    if stderr_thread is not None:
                        stderr_thread.join(timeout=1.0)
                    logger.warning("FFmpeg 无损封装超时，回退原始流")
                    return False, "timeout"
                time.sleep(0.05)
            if stderr_thread is not None:
                wait_fn = getattr(proc, "wait", None)
                if callable(wait_fn):
                    wait_fn(timeout=2.0)
                stderr_thread.join(timeout=2.0)
                err_txt = bytes(tail_buf).decode("utf-8", errors="replace").strip()
            else:
                comm_fn = getattr(proc, "communicate", None)
                _, stderr_raw = comm_fn(timeout=2.0) if callable(comm_fn) else (b"", b"")
                err_txt = (stderr_raw or b"").decode("utf-8", errors="replace").strip()
            if proc.returncode != 0:
                logger.debug("FFmpeg 封装返回非零(%s)，回退原始流：%s", proc.returncode, err_txt[-300:])
                return False, err_txt
            return True, ""
        except _TaskInterrupted:
            self._terminate_proc(proc)
            if stderr_thread is not None:
                stderr_thread.join(timeout=1.0)
            raise
        except Exception as exc:  # noqa: BLE001
            self._terminate_proc(proc)
            if stderr_thread is not None:
                stderr_thread.join(timeout=1.0)
            logger.debug("FFmpeg 封装异常，回退原始流：%s", exc)
            return False, str(exc)
        finally:
            if proc is not None:
                for pipe_name in ("stdin", "stdout", "stderr"):
                    pipe = getattr(proc, pipe_name, None)
                    close_fn = getattr(pipe, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except Exception:  # noqa: BLE001
                            pass
                if stderr_thread is not None and stderr_thread.is_alive():
                    stderr_thread.join(timeout=0.5)
                with self._lock:
                    rt = self._runtime.get(task_id)
                    if rt is not None:
                        rt.active_procs.discard(proc)

    def _run_ffmpeg_remux(
        self,
        ffmpeg_exe: str,
        concat_path: Path,
        out_tmp_mp4: Path,
        task_id: str,
        gen: int,
    ) -> bool:
        base_cmd = [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(concat_path),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(out_tmp_mp4),
        ]
        ok, err_txt = self._run_ffmpeg_remux_once(base_cmd, task_id, gen)
        if ok:
            return True
        if concat_path.suffix.lower() == ".ts" and "aac_adtstoasc" in err_txt.lower():
            retry_cmd = [
                ffmpeg_exe,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(concat_path),
                "-c",
                "copy",
                "-bsf:a",
                "aac_adtstoasc",
                "-movflags",
                "+faststart",
                str(out_tmp_mp4),
            ]
            ok2, _ = self._run_ffmpeg_remux_once(retry_cmd, task_id, gen)
            return ok2
        return False

    # ------------------------------------------------------------------ comic engine
    def _run_comic_task(self, task_id: str, gen: int) -> None:
        self._check_interrupted(task_id, gen)
        with self._lock:
            task = self._tasks.get(task_id)
            rt = self._runtime.get(task_id)
            if task is None or rt is None or rt.generation != gen:
                return
            page_fetcher = rt.page_fetcher
            cover_url = rt.cover_url or task.cover_url
            cover_fetcher = rt.cover_fetcher
            comic_title = rt.comic_title or task.title
            chapter_title = rt.chapter_title or task.item_id
            custom_dir = task.custom_output_dir
            owned_output = task.output_path
            force_flag = rt.force
            cfg = replace(self._settings)
            comic_fmt = rt.comic_format if rt.comic_format in _VALID_COMIC_FORMATS else cfg.comic_format

        if not callable(page_fetcher):
            raise RuntimeError("缺少漫画页面拉取器")

        t0 = time.monotonic()
        fetch_bytes_acc = [0]

        def _progress_cb(done: int, total: int = 0, extra_bytes: int | None = None) -> None:
            if extra_bytes is not None:
                fetch_bytes_acc[0] = max(0, int(extra_bytes))
            elapsed = max(0.001, time.monotonic() - t0)
            spd = (fetch_bytes_acc[0] / elapsed) if fetch_bytes_acc[0] > 0 else 0.0
            self._update_progress(
                task_id,
                gen,
                done_units=done,
                total_units=total,
                bytes_written=fetch_bytes_acc[0] if extra_bytes is not None else None,
                speed_bps=spd,
            )

        def _cancel_check() -> bool:
            return self._is_stopped(task_id, gen)

        raw_pages = _invoke_page_fetcher(page_fetcher, _progress_cb, _cancel_check)
        self._check_interrupted(task_id, gen)

        pages = self._normalize_comic_pages(raw_pages)
        if not pages:
            raise RuntimeError("未获取到任何漫画页面")

        base_dir = self.effective_output_dir(custom_dir)
        if cfg.organize_by_section:
            base_dir = base_dir / SECTION_SUBFOLDERS["comic"]
        comic_dir = base_dir / _sanitize_filename(comic_title, "comic", max_len=56)
        comic_dir.mkdir(parents=True, exist_ok=True)

        sh = _short_hash(task_id)
        chapter_stem = f"{_sanitize_filename(chapter_title, 'chapter', max_len=64)}__{sh}"
        total_pages = len(pages)
        total_bytes = sum(len(data) for _, data in pages)
        self._ensure_disk_space(comic_dir, estimated_bytes=total_bytes)

        if comic_fmt == "folder":
            final_path = self._write_comic_folder(
                comic_dir=comic_dir,
                chapter_stem=chapter_stem,
                pages=pages,
                owned_output=owned_output,
                force_flag=force_flag,
                task_id=task_id,
                gen=gen,
                t0=t0,
            )
        else:
            final_path = self._write_comic_cbz(
                comic_dir=comic_dir,
                chapter_stem=chapter_stem,
                pages=pages,
                owned_output=owned_output,
                force_flag=force_flag,
                task_id=task_id,
                gen=gen,
                t0=t0,
            )

        cover_path = ""
        if cfg.save_cover_sidecar and (callable(cover_fetcher) or cover_url):
            sess = self._create_http_session()
            try:
                cover_path = self._save_cover_sidecar(
                    final_output=final_path,
                    cover_url=cover_url,
                    cover_fetcher=cover_fetcher,
                    headers={},
                    session=sess,
                    task_id=task_id,
                    gen=gen,
                )
            finally:
                self._close_http_session(sess)

        snap_done: PortalCacheTask | None = None
        with self._lock:
            task_obj = self._tasks.get(task_id)
            rt_obj = self._runtime.get(task_id)
            if task_obj is not None and rt_obj is not None and rt_obj.generation == gen:
                task_obj.status = "completed"
                task_obj.output_path = str(final_path)
                task_obj.cover_path = cover_path
                task_obj.done_units = total_pages
                task_obj.total_units = total_pages
                task_obj.bytes_written = total_bytes
                task_obj.speed_bps = 0.0
                task_obj.progress_pct = 100.0
                task_obj.error = ""
                task_obj.updated_at = time.time()
                snap_done = self._snapshot(task_obj)
        self._save_state()
        if snap_done is not None:
            self._notify("task_completed", snap_done)

    @staticmethod
    def _normalize_comic_pages(raw_pages: Any) -> list[tuple[str, bytes]]:
        if raw_pages is None:
            return []
        try:
            items = list(raw_pages)
        except TypeError:
            return []
        if not items:
            return []

        pad_width = 4 if len(items) >= 1000 else 3
        used_names: set[str] = set()
        normalized: list[tuple[str, bytes]] = []
        for idx, entry in enumerate(items, start=1):
            raw_name = ""
            raw_bytes: bytes = b""
            if isinstance(entry, (bytes, bytearray, memoryview)):
                raw_bytes = bytes(entry)
            elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
                raw_name = str(entry[0] or "").strip()
                payload = entry[1]
                if isinstance(payload, (bytes, bytearray, memoryview)):
                    raw_bytes = bytes(payload)
            else:
                continue
            if not raw_bytes:
                continue

            inferred_ext = _detect_image_ext(raw_bytes)
            if raw_name:
                base = Path(raw_name.replace("\\", "/")).name
                stem_part, ext_part = os.path.splitext(base)
                ext_low = ext_part.lower()
                if ext_low not in _PICTURE_EXTS:
                    ext_low = inferred_ext
                safe_stem = _sanitize_filename(stem_part, f"{idx:0{pad_width}d}", max_len=64)
                fname = f"{safe_stem}{ext_low}"
            else:
                fname = f"{idx:0{pad_width}d}{inferred_ext}"

            if fname.lower() in used_names:
                stem_part, ext_part = os.path.splitext(fname)
                n = 2
                while f"{stem_part}_{n}{ext_part}".lower() in used_names:
                    n += 1
                fname = f"{stem_part}_{n}{ext_part}"
            used_names.add(fname.lower())
            normalized.append((fname, raw_bytes))
        return normalized

    def _write_comic_cbz(
        self,
        *,
        comic_dir: Path,
        chapter_stem: str,
        pages: list[tuple[str, bytes]],
        owned_output: str,
        force_flag: bool,
        task_id: str,
        gen: int,
        t0: float,
    ) -> Path:
        final_cbz = self._resolve_target_path(
            comic_dir / f"{chapter_stem}.cbz",
            owned_path=owned_output,
            allow_overwrite=force_flag,
        )
        tmp_cbz = comic_dir / f".{final_cbz.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        self._register_temp_path(task_id, gen, tmp_cbz)
        committed = False
        try:
            written_bytes = 0
            total_pages = len(pages)
            with zipfile.ZipFile(tmp_cbz, "w", compression=zipfile.ZIP_STORED) as zf:
                for idx, (fname, data) in enumerate(pages, start=1):
                    self._check_interrupted(task_id, gen)
                    zf.writestr(fname, data)
                    written_bytes += len(data)
                    elapsed = max(0.001, time.monotonic() - t0)
                    self._update_progress(
                        task_id,
                        gen,
                        done_units=idx,
                        total_units=total_pages,
                        bytes_written=written_bytes,
                        speed_bps=written_bytes / elapsed,
                    )
            if not tmp_cbz.is_file() or tmp_cbz.stat().st_size <= 0:
                raise RuntimeError("CBZ 归档文件为空")
            with zipfile.ZipFile(tmp_cbz, "r") as zf:
                bad = zf.testzip()
                if bad is not None:
                    raise RuntimeError(f"CBZ 归档校验失败：{bad}")
            durable.fsync_replace(tmp_cbz, final_cbz)
            committed = True
            return final_cbz
        finally:
            if not committed:
                self._cleanup_paths([tmp_cbz])
            self._unregister_temp_path(task_id, gen, tmp_cbz)

    def _write_comic_folder(
        self,
        *,
        comic_dir: Path,
        chapter_stem: str,
        pages: list[tuple[str, bytes]],
        owned_output: str,
        force_flag: bool,
        task_id: str,
        gen: int,
        t0: float,
    ) -> Path:
        final_dir = self._resolve_target_path(
            comic_dir / chapter_stem,
            owned_path=owned_output,
            allow_overwrite=force_flag,
        )
        nonce = uuid.uuid4().hex[:6]
        tmp_dir = comic_dir / f".{final_dir.name}.{os.getpid()}.{threading.get_ident()}.{nonce}.tmp"
        self._register_temp_path(task_id, gen, tmp_dir)
        committed = False
        try:
            tmp_dir.mkdir(parents=True, exist_ok=True)
            written_bytes = 0
            total_pages = len(pages)
            for idx, (fname, data) in enumerate(pages, start=1):
                self._check_interrupted(task_id, gen)
                page_path = tmp_dir / fname
                with page_path.open("wb") as fh:
                    fh.write(data)
                    fh.flush()
                written_bytes += len(data)
                elapsed = max(0.001, time.monotonic() - t0)
                self._update_progress(
                    task_id,
                    gen,
                    done_units=idx,
                    total_units=total_pages,
                    bytes_written=written_bytes,
                    speed_bps=written_bytes / elapsed,
                )
            if written_bytes <= 0:
                raise RuntimeError("漫画目录内容为空")

            # Atomic directory swap (Windows-safe when replacing an existing directory)
            old_backup: Path | None = None
            if final_dir.exists():
                old_backup = comic_dir / f".{final_dir.name}.old.{nonce}"
                os.rename(final_dir, old_backup)
            try:
                os.rename(tmp_dir, final_dir)
                committed = True
            except OSError:
                if old_backup is not None and old_backup.exists() and not final_dir.exists():
                    try:
                        os.rename(old_backup, final_dir)
                    except OSError:
                        pass
                raise
            finally:
                if committed and old_backup is not None:
                    shutil.rmtree(old_backup, ignore_errors=True)
            return final_dir
        finally:
            if not committed:
                self._cleanup_paths([tmp_dir])
            self._unregister_temp_path(task_id, gen, tmp_dir)


_SHARED_LOCK = threading.RLock()
_SHARED_MANAGER: PortalCacheManager | None = None
_SHARED_APP_DIR: str = ""


def shared_portal_cache_manager() -> PortalCacheManager:
    """Return process singleton bound to current ``settings.app_dir()`` (auto-rebinds on change)."""
    global _SHARED_MANAGER, _SHARED_APP_DIR
    current_dir = str(Path(settings.app_dir()).resolve())
    old_manager: PortalCacheManager | None = None
    with _SHARED_LOCK:
        if _SHARED_MANAGER is not None and not _SHARED_MANAGER._closed and _SHARED_APP_DIR == current_dir:
            return _SHARED_MANAGER
        old_manager = _SHARED_MANAGER
        mgr = PortalCacheManager(state_path=Path(current_dir) / CACHE_STATE_FILENAME)
        _SHARED_MANAGER = mgr
        _SHARED_APP_DIR = current_dir
    if old_manager is not None:
        old_manager.shutdown()
    return mgr


def reset_shared_portal_cache_manager() -> None:
    """Shut down and clear the shared :class:`PortalCacheManager` singleton."""
    global _SHARED_MANAGER, _SHARED_APP_DIR
    with _SHARED_LOCK:
        old_manager = _SHARED_MANAGER
        _SHARED_MANAGER = None
        _SHARED_APP_DIR = ""
    if old_manager is not None:
        old_manager.shutdown()


atexit.register(reset_shared_portal_cache_manager)


__all__ = [
    "CACHE_STATE_FILENAME",
    "HLS_MANIFEST_FILENAME",
    "HLS_SEGMENT_WORKERS",
    "LOW_DISK_WARN_BYTES",
    "MIN_FREE_DISK_BYTES",
    "PortalCacheManager",
    "PortalCacheSettings",
    "PortalCacheTask",
    "SECTION_FILTER_ALIASES",
    "SECTION_SUBFOLDERS",
    "StreamingAes128Decryptor",
    "query_free_disk_bytes",
    "reset_shared_portal_cache_manager",
    "resolve_default_cache_dir",
    "shared_portal_cache_manager",
]
