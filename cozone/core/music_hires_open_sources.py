"""Open 24-bit archival Hi-Res discovery and universal offline acoustic reference bench.

Two self-contained capabilities with zero network or disk I/O on module import or construction:

1. :class:`OpenHiResArchiveProvider`
   - Queries Internet Archive ``advancedsearch.php`` + ``metadata`` endpoints with
     SSRF protection (:func:`cozone.core.live_catalog.validate_public_http_url`) and an
     injectable ``http_get`` transport for offline tests.
   - Targets genuine ``24bit Flac`` Live Soundboard concerts (``etree``) and high-resolution
     ``24-bit/96kHz`` classical/jazz archival digitizations (``georgeblood``, ``audio_music``).
   - Filters strictly for ``.flac`` and ``.wav`` files, parses ``24bit`` / ``96kHz`` / ``48kHz``
     hints, rejects path traversal and restricted/DRM entries, and returns clean
     :class:`OpenHiResTrack` items (with ``verified_header=False`` because remote metadata is
     never a verified local audio payload).

2. :func:`ensure_acoustic_reference_bench_tracks`
   - Synthesizes four compact, mathematically pure **24-bit signed little-endian PCM WAV**
     (``pcm_s24le``) reference signals locally on demand using Python stdlib only
     (``array``, ``math``, ``struct``, ``wave``) and writes them atomically via
     :mod:`cozone.core.durable`.
   - Every track is calibrated to a gentle ``-18.0 dBFS`` reference peak (hard-clamped well
     below ``-14.0 dBFS``) with smooth raised-cosine (Hann) envelopes so headphones and ears
     are never startled.
"""
from __future__ import annotations

from array import array
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
from html.parser import HTMLParser
import inspect
import io
import json
import logging
import math
import os
from pathlib import Path, PurePosixPath
import re
import struct
import sys
from typing import Any
from urllib.parse import quote, unquote, urlencode, urlsplit
import wave

from . import durable
from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .audio_quality import AudioQuality, inspect_audio_file
from .live_catalog import PublicHTTPURLError, validate_public_http_url
from .media_transport import MediaCancelled

_log = logging.getLogger("cozone.music_hires_open_sources")
_DEFAULT_FETCH_DOCUMENT = fetch_document


def _load_pooled_fetch_document():
    """Return ``public_pooled_http.fetch_pooled_document`` when available, else None."""
    mod_name = "cozone.core.public_pooled_http"
    if mod_name in sys.modules:
        mod = sys.modules[mod_name]
        if mod is None:
            return None
        fn = getattr(mod, "fetch_pooled_document", None)
        return fn if callable(fn) else None
    try:
        from .public_pooled_http import fetch_pooled_document
    except ImportError:
        return None
    return fetch_pooled_document if callable(fetch_pooled_document) else None


def _runtime_fetch_document(url: str, **kwargs: Any) -> Any:
    """Dispatch anonymous document fetches with monkeypatch preservation and pooled fast path."""
    if fetch_document is not _DEFAULT_FETCH_DOCUMENT:
        return fetch_document(url, **kwargs)
    pooled = _load_pooled_fetch_document()
    if pooled is not None:
        return pooled(url, **kwargs)
    return _DEFAULT_FETCH_DOCUMENT(url, **kwargs)

ARCHIVE_ORIGIN = "https://archive.org"
DEFAULT_TIMEOUT_S = 15.0
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_LIMIT = 50
MAX_FILES = 1024
MAX_OPTIONS = 256
MAX_JSON_DEPTH = 24
MAX_JSON_NODES = 100_000
MAX_JSON_CONTAINER = 10_000

ALLOWED_HIRES_EXTENSIONS = frozenset({".flac", ".wav"})
DEFAULT_COLLECTIONS = ("etree", "georgeblood", "audio_music")

# Acoustic reference safety constants (24-bit signed PCM)
PCM24_FULL_SCALE = (1 << 23) - 1  # 8,388,607
PCM24_MIN_SAMPLE = -(1 << 23)     # -8,388,608
REFERENCE_LEVEL_DBFS = -18.0
MICRO_DYNAMIC_DBFS = -60.0
MAX_SAFE_PEAK_DBFS = -14.0
_HARD_LIMIT_DBFS = -14.5
_AMP_M18 = 10.0 ** (REFERENCE_LEVEL_DBFS / 20.0)
_AMP_M60 = 10.0 ** (MICRO_DYNAMIC_DBFS / 20.0)
_AMP_HARD_LIMIT = 10.0 ** (_HARD_LIMIT_DBFS / 20.0)

_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}\Z")
_ALLOWED_ARCHIVE_HOSTS = frozenset({"archive.org", "www.archive.org"})

_NON_AUDIO_FORMAT_PREFIXES = (
    "jpeg",
    "jpg",
    "png",
    "gif",
    "webp",
    "pdf",
    "epub",
    "xml",
    "json",
    "text",
    "bitmap",
    "html",
    "metadata",
    "sqlite",
    "bittorrent",
    "torrent",
    "zip",
    "7z",
    "checksum",
    "fingerprint",
    "spectrogram",
    "archive bit",
    "item tile",
)

# Combined bit-depth / sample-rate hints such as "24/96", "24-bit/96kHz", "24_48", "24b96k"
_COMBINED_SPEC_RE = re.compile(
    r"(?<![0-9])(16|24|32)\s*(?:[- ]?bits?|b)?\s*(?:/|x|×|[-_]\s*(?=(?:44\.1|48|88\.2|96|176\.4|192|352\.8|384)\s*(?:khz|k)?(?![0-9])))"
    r"\s*(44\.1|48|88\.2|96|176\.4|192|352\.8|384)\s*(?:khz|k)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_COMBINED_COMPACT_RE = re.compile(
    r"(?<![0-9])(16|24|32)(?:[- ]?bits?|b)\s*(44\.1|48|88\.2|96|176\.4|192|352\.8|384)k(?:hz)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_REV_COMBINED_SPEC_RE = re.compile(
    r"(?<![0-9])(44\.1|48|88\.2|96|176\.4|192|352\.8|384)\s*(?:khz|k)?\s*/\s*(16|24|32)\s*(?:[- ]?bits?|b)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_BIT_DEPTH_RE = re.compile(
    r"(?<![0-9])(16|24|32)\s*[-]?\s*bits?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_BIT_DEPTH_SHORT_RE = re.compile(
    r"(?<![A-Za-z0-9])(16|24|32)b(?=[_/.\-\s]|$)",
    re.IGNORECASE,
)
_KHZ_RE = re.compile(
    r"(?<![0-9])(44\.1|48|88\.2|96|176\.4|192|352\.8|384)\s*k(?:hz)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_HZ_RE = re.compile(
    r"(?<![0-9])(44100|48000|88200|96000|176400|192000|352800|384000)\s*(?:hz)?(?![0-9])",
    re.IGNORECASE,
)

_KHZ_TO_HZ: dict[str, int] = {
    "44.1": 44100,
    "48": 48000,
    "88.2": 88200,
    "96": 96000,
    "176.4": 176400,
    "192": 192000,
    "352.8": 352800,
    "384": 384000,
}

COLLECTION_PROFILES: dict[str, dict[str, Any]] = {
    "all": {
        "collections": ("etree", "georgeblood", "audio_music"),
        "format_clause": '(format:"24bit Flac" OR format:WAVE)',
        "extra_clause": "",
        "label": "全部 24-bit 公开高解析档案",
    },
    "soundboard": {
        "collections": ("etree",),
        "format_clause": 'format:"24bit Flac"',
        "extra_clause": "(subject:(soundboard) OR title:(sbd) OR description:(soundboard) OR source:(sbd))",
        "label": "Live Soundboard 24-bit FLAC 现场调音台母带",
    },
    "etree": {
        "collections": ("etree",),
        "format_clause": 'format:"24bit Flac"',
        "extra_clause": "",
        "label": "Live Music Archive (etree) 24-bit FLAC",
    },
    "georgeblood": {
        "collections": ("georgeblood",),
        "format_clause": '(format:"24bit Flac" OR format:WAVE)',
        "extra_clause": "",
        "label": "George Blood 24-bit/96kHz 古典与爵士数字化档案",
    },
    "audio_music": {
        "collections": ("audio_music",),
        "format_clause": '(format:"24bit Flac" OR format:WAVE)',
        "extra_clause": "",
        "label": "Internet Archive Audio Music 24-bit 高解析集合",
    },
    "classical_jazz": {
        "collections": ("georgeblood", "audio_music"),
        "format_clause": '(format:"24bit Flac" OR format:WAVE)',
        "extra_clause": "",
        "label": "古典与爵士 24-bit/96kHz 公开高解析档案",
    },
    "classical": {
        "collections": ("georgeblood", "audio_music"),
        "format_clause": '(format:"24bit Flac" OR format:WAVE)',
        "extra_clause": "",
        "label": "古典 24-bit/96kHz 公开高解析档案",
    },
    "jazz": {
        "collections": ("georgeblood", "audio_music"),
        "format_clause": '(format:"24bit Flac" OR format:WAVE)',
        "extra_clause": "",
        "label": "爵士 24-bit/96kHz 公开高解析档案",
    },
}


class OpenHiResSourceError(ValueError):
    """Bounded error for open Hi-Res archive discovery or validation."""


class OpenHiResSSRFError(OpenHiResSourceError):
    """Raised when a URL violates public HTTPS SSRF constraints (never swallowed)."""


class _PlainTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self.hidden += 1
        elif tag in ("br", "p", "div", "li"):
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1
        self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def _clean_text(value: Any, limit: int = 512) -> str:
    if isinstance(value, (list, tuple)):
        value = " / ".join(part for part in value if isinstance(part, str) and part.strip())
    if not isinstance(value, str):
        return ""
    parser = _PlainTextParser()
    try:
        parser.feed(value[:16384])
        value = "".join(parser.parts)
    except (ValueError, RecursionError):
        value = ""
    value = "".join(ch for ch in value if ord(ch) >= 32 or ch in "\n\r\t")
    value = value.encode("utf-8", errors="replace").decode("utf-8")
    plain = " ".join(value.replace("<", "‹").replace(">", "›").split())
    return plain.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def _clean_strings(value: Any, limit: int = 16, text_limit: int = 256) -> tuple[str, ...]:
    seq = value if isinstance(value, (list, tuple)) else [value]
    return tuple(dict.fromkeys(text for part in seq[:limit] if (text := _clean_text(part, text_limit))))


def _safe_int(value: Any, *, minimum: int = 0, maximum: int = 10**15) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned.isascii() and cleaned.isdecimal() and len(cleaned) <= 18:
            value = int(cleaned)
        else:
            return None
    if type(value) is int and minimum <= value <= maximum:
        return value
    return None


def _parse_duration_s(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return round(fval, 3) if math.isfinite(fval) and 0 < fval <= 604800 else None
    if isinstance(value, str):
        raw = value.strip()
        if not raw or len(raw) > 32:
            return None
        if ":" in raw:
            parts = raw.split(":")
            if len(parts) not in (2, 3):
                return None
            try:
                nums = [float(p) for p in parts]
            except ValueError:
                return None
            if any(not math.isfinite(n) or n < 0 for n in nums):
                return None
            total = nums[0] * 60.0 + nums[1] if len(nums) == 2 else nums[0] * 3600.0 + nums[1] * 60.0 + nums[2]
            return round(total, 3) if 0 < total <= 604800 else None
        try:
            fval = float(raw)
        except ValueError:
            return None
        return round(fval, 3) if math.isfinite(fval) and 0 < fval <= 604800 else None
    return None


def _flag(value: Any) -> bool:
    """Access/restriction flags fail closed on unfamiliar declarations."""
    if value is False or (type(value) is int and value == 0):
        return False
    if value is True or (type(value) is int and value == 1):
        return True
    if isinstance(value, str):
        return value.strip().casefold() not in ("false", "0", "no", "off", "none")
    if isinstance(value, list):
        return not value or any(_flag(item) for item in value)
    return True


def _is_access_blocked(obj: Mapping[str, Any]) -> bool:
    return any(
        key in obj and _flag(obj[key])
        for key in ("is_dark", "nodownload", "access-restricted-item", "access_restricted", "restricted", "private")
    )


def _check_cancel(cancel: Any) -> None:
    if cancel is None:
        return
    if callable(cancel):
        if cancel():
            raise MediaCancelled("24-bit 公开档案检索已取消")
        return
    is_set = getattr(cancel, "is_set", None)
    if callable(is_set):
        if is_set():
            raise MediaCancelled("24-bit 公开档案检索已取消")
        return
    raise OpenHiResSourceError("取消标记无效")


def _json_unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key: {key!r}")
        out[key] = val
    return out


def _reject_json_constant(_value: str) -> None:
    raise ValueError("non-finite JSON constant")


def _validate_json_tree(value: Any) -> None:
    stack: list[tuple[Any, int]] = [(value, 0)]
    seen = 0
    while stack:
        node, depth = stack.pop()
        seen += 1
        if seen > MAX_JSON_NODES or depth > MAX_JSON_DEPTH:
            raise OpenHiResSourceError("公开档案元数据过于复杂")
        if isinstance(node, dict):
            if len(node) > MAX_JSON_CONTAINER:
                raise OpenHiResSourceError("公开档案元数据字段过多")
            stack.extend((child, depth + 1) for child in node.values())
        elif isinstance(node, list):
            if len(node) > MAX_JSON_CONTAINER:
                raise OpenHiResSourceError("公开档案元数据条目过多")
            stack.extend((child, depth + 1) for child in node)


def validate_open_hires_url(
    url: str,
    *,
    resolve_dns: bool = False,
    allowed_hosts: frozenset[str] | None = None,
) -> str:
    """Validate that ``url`` is a public HTTPS URL passing COZONE SSRF checks.

    Uses :func:`cozone.core.live_catalog.validate_public_http_url` so literal loopback,
    private RFC1918, link-local/metadata, ``localhost``/``.local``/``.internal`` hosts,
    embedded credentials, and non-HTTP(S) schemes are rejected unconditionally.
    """
    raw = str(url or "").strip()
    if not raw:
        raise OpenHiResSSRFError("公开音频来源地址为空")
    try:
        checked = validate_public_http_url(raw, resolve_dns=resolve_dns)
    except (PublicHTTPURLError, ValueError) as exc:
        raise OpenHiResSSRFError(f"URL 未通过公网 SSRF 安全校验：{exc}") from exc
    parsed = urlsplit(checked)
    if parsed.scheme != "https":
        raise OpenHiResSSRFError("公开 Hi-Res 档案仅允许 HTTPS 公网连接")
    if parsed.port not in (None, 443):
        raise OpenHiResSSRFError("公开 Hi-Res 档案仅允许标准 HTTPS 443 端口")
    host = (parsed.hostname or "").rstrip(".").lower()
    if allowed_hosts is not None and host not in allowed_hosts:
        raise OpenHiResSSRFError(f"不允许访问非白名单公开主机：{host}")
    return checked.partition("#")[0]


def _encode_hires_archive_filename(name: Any) -> tuple[str, str] | None:
    """Validate an IA relative filename strictly for ``.flac`` / ``.wav`` and return ``(encoded, ext)``."""
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 1024
        or "\\" in name
        or any(ord(ch) < 32 or 0xD800 <= ord(ch) <= 0xDFFF for ch in name)
    ):
        return None
    if len(name.encode("utf-8")) > 1024:
        return None
    parts = name.split("/")
    if any(not part or part in (".", "..") for part in parts):
        return None
    for part in parts:
        decoded = part
        for _ in range(2):
            decoded = unquote(decoded)
            if decoded in (".", "..") or "/" in decoded or "\\" in decoded or any(ord(ch) < 32 for ch in decoded):
                return None
    ext = PurePosixPath(name).suffix.lower()
    if ext not in ALLOWED_HIRES_EXTENSIONS:
        return None
    encoded = "/".join(quote(part, safe="") for part in parts)
    return encoded, ext


def _parse_text_hints(text: str) -> tuple[int | None, int | None]:
    """Extract ``(bit_depth, sample_rate_hz)`` hints from a format label, filename, or note."""
    if not text:
        return None, None
    bit_depth: int | None = None
    sample_rate: int | None = None

    m = _COMBINED_COMPACT_RE.search(text) or _COMBINED_SPEC_RE.search(text)
    if m:
        bit_depth = int(m.group(1))
        sample_rate = _KHZ_TO_HZ.get(m.group(2))
    else:
        rm = _REV_COMBINED_SPEC_RE.search(text)
        if rm:
            sample_rate = _KHZ_TO_HZ.get(rm.group(1))
            bit_depth = int(rm.group(2))

    if bit_depth is None:
        bm = _BIT_DEPTH_RE.search(text) or _BIT_DEPTH_SHORT_RE.search(text)
        if bm:
            bit_depth = int(bm.group(1))

    if sample_rate is None:
        km = _KHZ_RE.search(text)
        if km:
            sample_rate = _KHZ_TO_HZ.get(km.group(1))
        else:
            hm = _HZ_RE.search(text)
            if hm:
                sample_rate = int(hm.group(1))

    return bit_depth, sample_rate


def parse_hires_audio_hints(
    format_label: str = "",
    filename: str = "",
    *,
    file_meta: Mapping[str, Any] | None = None,
    item_meta: Mapping[str, Any] | None = None,
) -> tuple[int | None, int | None, int | None]:
    """Parse ``(bit_depth, sample_rate_hz, channels)`` hints from IA file and item metadata.

    File-specific metadata takes strict precedence over item-level hints so a 16-bit
    derivative inside a 24-bit concert item is never mislabelled as 24-bit.
    """
    bit_depth: int | None = None
    sample_rate: int | None = None
    channels: int | None = None

    if isinstance(file_meta, Mapping):
        norm = {str(k).lower().replace("_", "").replace("-", ""): v for k, v in file_meta.items()}
        for key in ("bitspersample", "bitsperrawsample", "bitdepth"):
            val = _safe_int(norm.get(key), minimum=8, maximum=64)
            if val is not None:
                bit_depth = val
                break
        for key in ("samplerate", "audiosamplerate", "frequency"):
            raw = norm.get(key)
            val = _safe_int(raw, minimum=8000, maximum=768000)
            if val is not None:
                sample_rate = val
                break
            if isinstance(raw, str):
                _, parsed_sr = _parse_text_hints(raw)
                if parsed_sr is not None:
                    sample_rate = parsed_sr
                    break
        for key in ("channels", "audiochannels"):
            val = _safe_int(norm.get(key), minimum=1, maximum=16)
            if val is not None:
                channels = val
                break

    # File-level textual hints (format label -> filename -> file title)
    file_texts = [
        _clean_text(format_label, 128),
        _clean_text(filename, 512),
        _clean_text(file_meta.get("title"), 256) if isinstance(file_meta, Mapping) else "",
    ]
    for text in file_texts:
        if bit_depth is not None and sample_rate is not None:
            break
        bd, sr = _parse_text_hints(text)
        if bit_depth is None and bd is not None:
            bit_depth = bd
        if sample_rate is None and sr is not None:
            sample_rate = sr

    # Item-level fallback hints (only fill fields still unknown, and never override a 16-bit file)
    if (bit_depth is None or sample_rate is None) and isinstance(item_meta, Mapping):
        item_texts = [
            _clean_text(item_meta.get(k), 512)
            for k in ("title", "lineage", "source", "transferer", "notes", "description")
        ]
        for text in item_texts:
            if bit_depth is not None and sample_rate is not None:
                break
            bd, sr = _parse_text_hints(text)
            if bit_depth is None and bd is not None:
                bit_depth = bd
            if sample_rate is None and sr is not None:
                sample_rate = sr

    return bit_depth, sample_rate, channels


def format_hires_spec_badge(container: str, bit_depth: int | None, sample_rate: int | None) -> str:
    """Format a compact technical badge such as ``24bit / 96kHz FLAC``."""
    cont = (container or "FLAC").upper()
    parts: list[str] = []
    if bit_depth is not None:
        parts.append(f"{bit_depth}bit")
    if sample_rate is not None:
        khz = sample_rate / 1000.0
        rate_str = f"{int(khz)}kHz" if khz.is_integer() else f"{khz:.1f}kHz"
        parts.append(rate_str)
    if parts:
        return f"{' / '.join(parts)} {cont}"
    return cont


@dataclass(frozen=True)
class OpenHiResTrack:
    """A single `.flac` or `.wav` archival Hi-Res track discovered from Internet Archive."""

    track_id: str
    identifier: str
    title: str
    artist: str
    album: str
    collection: str
    filename: str
    download_url: str
    source_url: str
    artwork_url: str = ""
    container: str = "FLAC"
    mime: str = "audio/flac"
    format_label: str = ""
    bit_depth: int | None = None
    sample_rate: int | None = None
    channels: int | None = None
    duration_s: float | None = None
    size_bytes: int | None = None
    is_original: bool = True
    is_hires_hint: bool = False
    spec_badge: str = "FLAC"
    license: str = ""
    year: str = ""
    verified_header: bool = False

    def to_audio_quality(self) -> AudioQuality:
        is_flac = self.container.upper() == "FLAC"
        return AudioQuality(
            codec="flac" if is_flac else "",
            container="flac" if is_flac else "wav",
            sample_rate=self.sample_rate,
            bit_depth=self.bit_depth,
            channels=self.channels,
            lossless=True if is_flac else None,
            verified=False,
            label=self.format_label or self.spec_badge,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "identifier": self.identifier,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "collection": self.collection,
            "filename": self.filename,
            "download_url": self.download_url,
            "source_url": self.source_url,
            "artwork_url": self.artwork_url,
            "container": self.container,
            "mime": self.mime,
            "format_label": self.format_label,
            "bit_depth": self.bit_depth,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "duration_s": self.duration_s,
            "size_bytes": self.size_bytes,
            "is_original": self.is_original,
            "is_hires_hint": self.is_hires_hint,
            "spec_badge": self.spec_badge,
            "license": self.license,
            "year": self.year,
            "verified_header": self.verified_header,
        }


def _invoke_http_get(http_get: Callable[..., Any], url: str, *, timeout: float) -> Any:
    """Call an injected ``http_get`` adapter supporting ``(url)`` or ``(url, timeout=...)``."""
    try:
        sig = inspect.signature(http_get)
    except (TypeError, ValueError):
        return http_get(url)
    params = sig.parameters
    accepts_timeout = "timeout" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if accepts_timeout:
        return http_get(url, timeout=timeout)
    return http_get(url)


def _decode_json_payload(raw: Any, *, max_bytes: int, allowed_hosts: frozenset[str] | None) -> dict[str, Any]:
    """Safely decode an HTTP response (dict, bytes, str, or response object) into a bounded dict."""
    if isinstance(raw, dict):
        _validate_json_tree(raw)
        return raw

    payload: bytes | str | None = None
    if isinstance(raw, (bytes, bytearray, memoryview)):
        payload = bytes(raw)
    elif isinstance(raw, str):
        payload = raw
    else:
        # Support MetadataResponse / requests-like response objects
        resp_url = getattr(raw, "url", "")
        if isinstance(resp_url, str) and resp_url:
            validate_open_hires_url(resp_url, resolve_dns=False, allowed_hosts=allowed_hosts)
        status = getattr(raw, "status", getattr(raw, "status_code", 200))
        if status != 200:
            raise OpenHiResSourceError(f"公开档案接口返回异常状态码：{status}")
        if getattr(raw, "body_truncated", False):
            raise OpenHiResSourceError("公开档案元数据响应被截断")
        content_type = str(getattr(raw, "content_type", "") or "").partition(";")[0].strip().lower()
        if content_type and content_type not in (
            "application/json",
            "text/json",
            "application/javascript",
            "text/javascript",
        ):
            raise OpenHiResSourceError(f"公开档案接口未返回 JSON 内容：{content_type}")
        body = getattr(raw, "body", None)
        if body is None:
            body = getattr(raw, "content", None)
        if body is None:
            body = getattr(raw, "text", None)
        if isinstance(body, (bytes, bytearray, memoryview)):
            payload = bytes(body)
        elif isinstance(body, str):
            payload = body
        elif isinstance(body, dict):
            _validate_json_tree(body)
            return body
        else:
            raise OpenHiResSourceError("公开档案响应格式无法识别")

    if isinstance(payload, bytes):
        if len(payload) > max_bytes:
            raise OpenHiResSourceError("公开档案元数据体积超出上限")
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise OpenHiResSourceError("公开档案元数据不是有效 UTF-8 编码") from exc
    else:
        if len(payload.encode("utf-8", errors="ignore")) > max_bytes:
            raise OpenHiResSourceError("公开档案元数据体积超出上限")
        text = payload

    try:
        parsed = json.loads(text, object_pairs_hook=_json_unique_pairs, parse_constant=_reject_json_constant)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise OpenHiResSourceError("公开档案 JSON 元数据无法解析") from exc
    if not isinstance(parsed, dict):
        raise OpenHiResSourceError("公开档案 JSON 根节点必须为对象")
    _validate_json_tree(parsed)
    if "error" in parsed:
        raise OpenHiResSourceError("公开档案接口返回错误响应")
    return parsed


class OpenHiResArchiveProvider:
    """Internet Archive 24-bit FLAC / 96kHz archival discovery provider.

    Constructors are completely inert (zero network or disk I/O).
    Supports both direct high-res track discovery (:meth:`search_tracks`,
    :meth:`fetch_item_tracks`, :meth:`search_soundboard_concerts`,
    :meth:`search_classical_jazz_archives`) and COZONE's catalog provider
    interface (:meth:`search`, :meth:`detail`).
    """

    info = ProviderInfo(
        id="open_hires_archive",
        name="Internet Archive 24-bit 公开高解析档案",
        kind="music",
        homepage="https://archive.org/",
        description=(
            "免登录公开 24-bit FLAC 现场调音台母带与古典/爵士高解析档案"
            "（etree / georgeblood / audio_music）；参数为来源标称，实际保存或播放时核验文件头。"
        ),
    )

    def __init__(
        self,
        *,
        http_get: Callable[..., Any] | None = None,
        fetch: Callable[..., Any] | None = None,
        base_url: str = ARCHIVE_ORIGIN,
        timeout: float = DEFAULT_TIMEOUT_S,
        max_bytes: int = MAX_RESPONSE_BYTES,
        user_agent: str = "",
        proxy: str | None = None,
    ) -> None:
        if http_get is not None and not callable(http_get):
            raise OpenHiResSourceError("http_get 必须是可调用对象")
        if fetch is not None and not callable(fetch):
            raise OpenHiResSourceError("fetch 必须是可调用对象")
        if not isinstance(user_agent, str) or len(user_agent) > 256 or any(ord(c) < 32 or ord(c) > 126 for c in user_agent):
            raise OpenHiResSourceError("来源客户端标识无效")
        self._http_get = http_get
        self._fetch = fetch
        self._base_url = str(base_url or ARCHIVE_ORIGIN).rstrip("/")
        self._timeout = max(1.0, float(timeout))
        self._max_bytes = max(1024, min(int(max_bytes), MAX_RESPONSE_BYTES))
        self._user_agent = user_agent
        self._proxy = proxy
        self.last_warnings: tuple[str, ...] = ()

    @staticmethod
    def build_search_query(query: str = "", *, collection: str = "all") -> str:
        """Build an Internet Archive Lucene query targeting 24-bit FLAC / archival WAV."""
        profile_key = str(collection or "all").strip().lower()
        if profile_key not in COLLECTION_PROFILES:
            raise OpenHiResSourceError(f"不支持的公开档案集合分类：{collection!r}")
        profile = COLLECTION_PROFILES[profile_key]
        cols = profile["collections"]
        if len(cols) == 1:
            col_clause = f"collection:({cols[0]})"
        else:
            col_clause = "(" + " OR ".join(f"collection:({c})" for c in cols) + ")"

        clauses = [col_clause, "mediatype:audio", profile["format_clause"]]
        extra = profile["extra_clause"]
        if extra:
            clauses.append(extra)

        cleaned_q = ""
        if query is not None:
            if not isinstance(query, str) or len(query) > 512 or any(ord(c) < 32 and not c.isspace() for c in query):
                raise OpenHiResSourceError("请输入有效的音乐检索关键词（最多 512 字符）")
            cleaned_q = " ".join(query.split())
        if cleaned_q:
            literal = '"' + cleaned_q.replace("\\", "\\\\").replace('"', '\\"') + '"'
            clauses.append(f"(title:({literal}) OR creator:({literal}) OR subject:({literal}) OR identifier:({literal}))")
        return " AND ".join(clauses)

    def _allowed_hosts(self) -> frozenset[str]:
        return _ALLOWED_ARCHIVE_HOSTS

    def _fetch_json(
        self,
        url: str,
        *,
        cancel: Any = None,
        timeout: float | None = None,
        proxy: str | None = None,
        referer: str = "",
    ) -> dict[str, Any]:
        _check_cancel(cancel)
        eff_timeout = self._timeout if timeout is None else max(1.0, float(timeout))
        eff_proxy = self._proxy if proxy is None else proxy
        allowed_hosts = self._allowed_hosts()

        # Always run SSRF validation BEFORE touching any transport (real or injected).
        # Real transports (public_pooled_http / aggregation_http) enforce DNS-pinned public IP
        # resolution on the wire, avoiding redundant unpinned lookups and keeping offline mocks inert.
        checked_url = validate_open_hires_url(url, resolve_dns=False, allowed_hosts=allowed_hosts)
        _check_cancel(cancel)

        if self._http_get is not None:
            raw = _invoke_http_get(self._http_get, checked_url, timeout=eff_timeout)
        elif self._fetch is not None:
            kwargs: dict[str, Any] = dict(
                cancel=cancel,
                timeout=eff_timeout,
                proxy=eff_proxy,
                referer=referer or (self._base_url + "/"),
                max_bytes=self._max_bytes,
            )
            if self._user_agent:
                kwargs["user_agent"] = self._user_agent
            raw = self._fetch(checked_url, **kwargs)
        else:
            kwargs = dict(
                cancel=cancel,
                timeout=eff_timeout,
                proxy=eff_proxy,
                referer=referer or (self._base_url + "/"),
                max_bytes=self._max_bytes,
            )
            if self._user_agent:
                kwargs["user_agent"] = self._user_agent
            raw = _runtime_fetch_document(checked_url, **kwargs)

        _check_cancel(cancel)
        return _decode_json_payload(raw, max_bytes=self._max_bytes, allowed_hosts=allowed_hosts)

    def _build_search_url(self, query: str, *, collection: str, limit: int, page: int) -> str:
        lucene_q = self.build_search_query(query, collection=collection)
        params: list[tuple[str, Any]] = [
            ("q", lucene_q),
            ("rows", limit),
            ("page", page),
            ("output", "json"),
        ]
        params += [
            ("fl[]", field)
            for field in (
                "identifier",
                "title",
                "creator",
                "collection",
                "date",
                "year",
                "description",
                "licenseurl",
                "rights",
                "format",
                "source",
            )
        ]
        url = f"{self._base_url}/advancedsearch.php?{urlencode(params)}"
        if len(url) > 8192:
            raise OpenHiResSourceError("检索关键词过长，请缩短后重试")
        return url

    def search_items(
        self,
        query: str = "",
        *,
        collection: str = "all",
        limit: int = 10,
        page: int = 1,
        cancel: Any = None,
        timeout: float | None = None,
        proxy: str | None = None,
        raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        """Query IA ``advancedsearch.php`` and return validated archive item summaries."""
        _check_cancel(cancel)
        if type(limit) is not int or limit < 1:
            raise OpenHiResSourceError("检索数量必须为正整数")
        if type(page) is not int or page < 1 or page > 100_000:
            raise OpenHiResSourceError("检索页码无效")
        capped_limit = min(limit, MAX_LIMIT)
        url = self._build_search_url(query, collection=collection, limit=capped_limit, page=page)
        try:
            payload = self._fetch_json(url, cancel=cancel, timeout=timeout, proxy=proxy)
        except (OpenHiResSSRFError, MediaCancelled):
            raise
        except OpenHiResSourceError as exc:
            self.last_warnings = (str(exc),)
            if raise_on_error:
                raise
            return []

        response = payload.get("response")
        if not isinstance(response, dict) or not isinstance(response.get("docs"), list):
            err = OpenHiResSourceError("Internet Archive 检索结果结构无效")
            self.last_warnings = (str(err),)
            if raise_on_error:
                raise err
            return []

        docs: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for raw_doc in response["docs"][:capped_limit]:
            _check_cancel(cancel)
            if not isinstance(raw_doc, dict):
                continue
            ident = raw_doc.get("identifier")
            if not isinstance(ident, str) or not _IDENTIFIER_RE.fullmatch(ident) or ident in seen_ids:
                continue
            seen_ids.add(ident)
            docs.append(raw_doc)
        self.last_warnings = ()
        return docs

    def fetch_item_tracks(
        self,
        identifier: str,
        *,
        item_summary: Mapping[str, Any] | None = None,
        collection_hint: str = "",
        limit: int = 64,
        hires_only: bool = False,
        cancel: Any = None,
        timeout: float | None = None,
        proxy: str | None = None,
        raise_on_error: bool = False,
    ) -> list[OpenHiResTrack]:
        """Fetch IA ``metadata/<identifier>`` and return strictly filtered `.flac`/`.wav` tracks."""
        _check_cancel(cancel)
        if not isinstance(identifier, str) or not _IDENTIFIER_RE.fullmatch(identifier):
            raise OpenHiResSourceError("无效的 Internet Archive 档案标识符")
        if type(limit) is not int or limit < 1:
            raise OpenHiResSourceError("音轨数量上限必须为正整数")

        meta_url = f"{self._base_url}/metadata/{quote(identifier, safe='')}"
        source_url = f"{self._base_url}/details/{quote(identifier, safe='')}"
        try:
            payload = self._fetch_json(meta_url, cancel=cancel, timeout=timeout, proxy=proxy, referer=source_url)
        except (OpenHiResSSRFError, MediaCancelled):
            raise
        except OpenHiResSourceError as exc:
            self.last_warnings = (str(exc),)
            if raise_on_error:
                raise
            return []

        metadata = payload.get("metadata")
        if metadata is None:
            metadata = {}
        if not isinstance(metadata, dict):
            err = OpenHiResSourceError("Internet Archive 档案元数据字段无效")
            self.last_warnings = (str(err),)
            if raise_on_error:
                raise err
            return []
        if metadata.get("identifier") not in (None, identifier):
            err = OpenHiResSourceError("档案元数据标识符与请求条目不一致")
            self.last_warnings = (str(err),)
            if raise_on_error:
                raise err
            return []
        if _is_access_blocked(payload) or _is_access_blocked(metadata):
            return []

        files = payload.get("files")
        if not isinstance(files, list):
            err = OpenHiResSourceError("Internet Archive 未返回有效的文件列表")
            self.last_warnings = (str(err),)
            if raise_on_error:
                raise err
            return []

        merged_meta: dict[str, Any] = {}
        if isinstance(item_summary, Mapping):
            merged_meta.update(item_summary)
        merged_meta.update(metadata)

        album_title = _clean_text(merged_meta.get("title"), 512) or identifier
        artist = _clean_text(merged_meta.get("creator"), 256) or "Internet Archive"
        year_raw = merged_meta.get("year")
        if type(year_raw) is int and 1000 <= year_raw <= 9999:
            year = str(year_raw)
        else:
            year = _clean_text(year_raw or merged_meta.get("date"), 64)
        license_text = _clean_text(
            " · ".join(_clean_strings(merged_meta.get("licenseurl"))) or _clean_text(merged_meta.get("rights"), 512),
            1024,
        )
        raw_collections = _clean_strings(merged_meta.get("collection"), limit=8, text_limit=64)
        resolved_collection = next(
            (c for c in raw_collections if c.lower() in ("etree", "georgeblood", "audio_music")),
            raw_collections[0] if raw_collections else (collection_hint or "archive"),
        )
        artwork_url = f"{self._base_url}/services/img/{quote(identifier, safe='')}"

        # Reject duplicate conflicting filenames in the same archive item.
        valid_names = [
            f["name"]
            for f in files[:MAX_FILES]
            if isinstance(f, dict) and _encode_hires_archive_filename(f.get("name")) is not None
        ]
        name_counts = Counter(valid_names)

        tracks: list[tuple[int, OpenHiResTrack]] = []
        seen_names: set[str] = set()
        for idx, fobj in enumerate(files[:MAX_FILES]):
            _check_cancel(cancel)
            if not isinstance(fobj, dict):
                continue
            raw_name = fobj.get("name")
            encoded_info = _encode_hires_archive_filename(raw_name)
            if encoded_info is None or raw_name in seen_names or name_counts[raw_name] != 1:
                continue
            seen_names.add(raw_name)
            encoded_name, ext = encoded_info

            format_label = _clean_text(fobj.get("format"), 96)
            if format_label.casefold().startswith(_NON_AUDIO_FORMAT_PREFIXES):
                continue
            if _is_access_blocked(fobj):
                continue
            if any(k in fobj and _flag(fobj[k]) for k in ("drm", "encrypted", "is_preview", "preview_only", "preview")):
                continue

            download_url = f"{self._base_url}/download/{quote(identifier, safe='')}/{encoded_name}"
            # Verify canonical download URL also passes public HTTPS SSRF validation.
            download_url = validate_open_hires_url(download_url, resolve_dns=False, allowed_hosts=self._allowed_hosts())

            container = "FLAC" if ext == ".flac" else "WAV"
            mime = "audio/flac" if ext == ".flac" else "audio/wav"
            bit_depth, sample_rate, channels = parse_hires_audio_hints(
                format_label,
                raw_name,
                file_meta=fobj,
                item_meta=merged_meta,
            )
            is_hires_hint = bool(
                (bit_depth is not None and bit_depth >= 24)
                or (sample_rate is not None and sample_rate >= 88200)
                or "24bit" in format_label.lower().replace("-", "").replace(" ", "")
            )
            if hires_only and not is_hires_hint:
                continue

            spec_badge = format_hires_spec_badge(container, bit_depth, sample_rate)
            track_title = _clean_text(fobj.get("title"), 256) or PurePosixPath(raw_name).stem
            track_artist = _clean_text(fobj.get("creator") or fobj.get("artist"), 256) or artist
            track_album = _clean_text(fobj.get("album"), 256) or album_title
            digest = hashlib.sha256(f"{identifier}:{raw_name}".encode("utf-8")).hexdigest()[:16]
            track = OpenHiResTrack(
                track_id=f"ia_hires:{digest}",
                identifier=identifier,
                title=track_title,
                artist=track_artist,
                album=track_album,
                collection=resolved_collection,
                filename=raw_name,
                download_url=download_url,
                source_url=source_url,
                artwork_url=artwork_url,
                container=container,
                mime=mime,
                format_label=format_label,
                bit_depth=bit_depth,
                sample_rate=sample_rate,
                channels=channels,
                duration_s=_parse_duration_s(fobj.get("length")),
                size_bytes=_safe_int(fobj.get("size")),
                is_original=fobj.get("source") == "original",
                is_hires_hint=is_hires_hint,
                spec_badge=spec_badge,
                license=license_text,
                year=year,
                verified_header=False,
            )
            tracks.append((idx, track))

        # Prefer Hi-Res / 24-bit / higher sample rate / original while preserving disc track sequence.
        tracks.sort(
            key=lambda pair: (
                not pair[1].is_hires_hint,
                -(pair[1].bit_depth or 0),
                -(pair[1].sample_rate or 0),
                not pair[1].is_original,
                pair[0],
            )
        )
        return [track for _, track in tracks[:limit]]

    def search_tracks(
        self,
        query: str = "",
        *,
        collection: str = "all",
        max_items: int = 5,
        limit: int = 30,
        hires_only: bool = False,
        cancel: Any = None,
        timeout: float | None = None,
        proxy: str | None = None,
        raise_on_error: bool = False,
    ) -> list[OpenHiResTrack]:
        """Discover 24-bit `.flac` / `.wav` tracks via ``advancedsearch.php`` + ``metadata``."""
        _check_cancel(cancel)
        if type(max_items) is not int or max_items < 1:
            raise OpenHiResSourceError("档案条数上限必须为正整数")
        if type(limit) is not int or limit < 1:
            raise OpenHiResSourceError("音轨数量上限必须为正整数")

        docs = self.search_items(
            query,
            collection=collection,
            limit=min(max_items, MAX_LIMIT),
            cancel=cancel,
            timeout=timeout,
            proxy=proxy,
            raise_on_error=raise_on_error,
        )
        results: list[OpenHiResTrack] = []
        seen_urls: set[str] = set()
        warnings: list[str] = list(self.last_warnings)

        for doc in docs[:max_items]:
            _check_cancel(cancel)
            if len(results) >= limit:
                break
            ident = doc["identifier"]
            remaining = limit - len(results)
            try:
                item_tracks = self.fetch_item_tracks(
                    ident,
                    item_summary=doc,
                    collection_hint=collection,
                    limit=remaining,
                    hires_only=hires_only,
                    cancel=cancel,
                    timeout=timeout,
                    proxy=proxy,
                    raise_on_error=raise_on_error,
                )
            except (OpenHiResSSRFError, MediaCancelled):
                raise
            except OpenHiResSourceError as exc:
                warnings.append(f"{ident}: {exc}")
                if raise_on_error:
                    raise
                continue
            for track in item_tracks:
                if track.download_url in seen_urls:
                    continue
                seen_urls.add(track.download_url)
                results.append(track)
                if len(results) >= limit:
                    break

        self.last_warnings = tuple(warnings)
        return results

    def search_soundboard_concerts(
        self,
        query: str = "",
        *,
        max_items: int = 5,
        limit: int = 30,
        hires_only: bool = False,
        cancel: Any = None,
        timeout: float | None = None,
        proxy: str | None = None,
        raise_on_error: bool = False,
    ) -> list[OpenHiResTrack]:
        """Search Internet Archive ``etree`` for 24-bit FLAC Live Soundboard concerts."""
        return self.search_tracks(
            query,
            collection="soundboard",
            max_items=max_items,
            limit=limit,
            hires_only=hires_only,
            cancel=cancel,
            timeout=timeout,
            proxy=proxy,
            raise_on_error=raise_on_error,
        )

    def search_classical_jazz_archives(
        self,
        query: str = "",
        *,
        max_items: int = 5,
        limit: int = 30,
        hires_only: bool = False,
        cancel: Any = None,
        timeout: float | None = None,
        proxy: str | None = None,
        raise_on_error: bool = False,
    ) -> list[OpenHiResTrack]:
        """Search ``georgeblood`` and ``audio_music`` 24-bit/96kHz classical & jazz collections."""
        return self.search_tracks(
            query,
            collection="classical_jazz",
            max_items=max_items,
            limit=limit,
            hires_only=hires_only,
            cancel=cancel,
            timeout=timeout,
            proxy=proxy,
            raise_on_error=raise_on_error,
        )

    # ---- Catalog provider protocol (compatible with cozone.core.music_providers) ----

    def search(
        self,
        query: str,
        *,
        cursor: str = "",
        limit: int = 25,
        collection: str = "all",
        cancel: Any = None,
        timeout: float | None = None,
        proxy: str | None = None,
    ) -> SearchPage:
        """Catalog-compatible search returning :class:`SearchPage` of :class:`CatalogItem`."""
        _check_cancel(cancel)
        if not isinstance(query, str) or not query.strip():
            raise OpenHiResSourceError("请输入音乐关键词")
        if type(limit) is not int or limit < 1:
            raise OpenHiResSourceError("音乐检索数量无效")
        page = 1
        if cursor:
            if not isinstance(cursor, str) or not cursor.isascii() or not cursor.isdecimal():
                raise OpenHiResSourceError("分页信息无效")
            page = int(cursor)
            if not 1 <= page <= 100_000:
                raise OpenHiResSourceError("分页信息超出范围")
        capped = min(limit, MAX_LIMIT)
        url = self._build_search_url(query, collection=collection, limit=capped, page=page)
        payload = self._fetch_json(url, cancel=cancel, timeout=timeout, proxy=proxy)
        response = payload.get("response")
        if not isinstance(response, dict) or not isinstance(response.get("docs"), list):
            raise OpenHiResSourceError("Internet Archive 高解析结果结构无效")

        items: list[CatalogItem] = []
        seen: set[str] = set()
        for doc in response["docs"][:capped]:
            _check_cancel(cancel)
            if not isinstance(doc, dict):
                continue
            ident = doc.get("identifier")
            if not isinstance(ident, str) or not _IDENTIFIER_RE.fullmatch(ident) or ident in seen:
                continue
            title = _clean_text(doc.get("title"), 512)
            if not title:
                continue
            seen.add(ident)
            year_raw = doc.get("year")
            year = (
                str(year_raw)
                if type(year_raw) is int and 1000 <= year_raw <= 9999
                else _clean_text(year_raw or doc.get("date"), 64)
            )
            formats = _clean_strings(doc.get("format"), limit=16, text_limit=96)
            license_text = _clean_text(
                " · ".join(_clean_strings(doc.get("licenseurl"))) or _clean_text(doc.get("rights"), 512),
                1024,
            )
            items.append(
                CatalogItem(
                    self.info.id,
                    ident,
                    "music",
                    title,
                    creators=_clean_strings(doc.get("creator"), limit=8, text_limit=256),
                    year=year,
                    source_url=f"{self._base_url}/details/{quote(ident, safe='')}",
                    description=_clean_text(doc.get("description"), 2048),
                    license=license_text,
                    artwork_url=f"{self._base_url}/services/img/{quote(ident, safe='')}",
                    formats=formats,
                    evidence=("archive:open_hires_search", "source:reported_metadata"),
                )
            )

        total = _safe_int(response.get("numFound"), maximum=10**12)
        warnings: list[str] = []
        next_cursor = ""
        truncated = len(response["docs"]) > capped
        if total is None:
            warnings.append("来源没有返回可验证的分页总数，仅展示本页结果。")
            truncated = True
        elif page * capped < total:
            next_cursor = str(page + 1)
        return SearchPage(self.info.id, tuple(items), next_cursor, tuple(warnings), truncated)

    def detail(
        self,
        item: CatalogItem,
        *,
        cancel: Any = None,
        timeout: float | None = None,
        proxy: str | None = None,
    ) -> tuple[DownloadOption, ...]:
        """Catalog-compatible detail returning `.flac` / `.wav` :class:`DownloadOption` tuples."""
        if (
            not isinstance(item, CatalogItem)
            or item.provider_id != self.info.id
            or item.kind != "music"
            or item.redacted
            or not _IDENTIFIER_RE.fullmatch(item.item_id)
        ):
            raise OpenHiResSourceError("选中的公开高解析档案身份无效，请重新搜索")
        tracks = self.fetch_item_tracks(
            item.item_id,
            limit=MAX_OPTIONS,
            cancel=cancel,
            timeout=timeout,
            proxy=proxy,
            raise_on_error=True,
        )
        if not tracks:
            return (
                DownloadOption(
                    self.info.id,
                    item.item_id,
                    "unavailable",
                    title=item.title,
                    source_url=item.source_url,
                    note="未发现支持的公开 FLAC/WAV 音频文件。",
                ),
            )
        options: list[DownloadOption] = []
        for track in tracks:
            option_id = "file:" + hashlib.sha256(track.filename.encode("utf-8")).hexdigest()[:32]
            note = "公开高解析档案音轨（仅筛选 FLAC/WAV）；来源标称参数未经本地文件头核验。"
            if not track.is_original:
                note += " 此文件为来源派生版本，不代表原始母带。"
            options.append(
                DownloadOption(
                    self.info.id,
                    item.item_id,
                    option_id,
                    title=track.title,
                    url=track.download_url,
                    format=track.container,
                    mime=track.mime,
                    size_bytes=track.size_bytes,
                    quality=track.to_audio_quality(),
                    availability="public",
                    source_url=track.source_url,
                    license=track.license or item.license,
                    is_original=track.is_original,
                    evidence=("archive:metadata:hires_files", "source:reported_metadata_not_file_verified"),
                    note=note,
                    recording_id=track.track_id,
                )
            )
        return tuple(options)


# ==============================================================================
# Part 2: Universal Offline 24-bit PCM Acoustic Reference Bench
# ==============================================================================


@dataclass(frozen=True)
class ReferenceTrackSpec:
    """Declarative specification for one offline 24-bit PCM WAV reference signal."""

    track_id: str
    filename: str
    title: str
    subtitle: str
    purpose: str
    sample_rate: int
    bit_depth: int
    channels: int
    duration_s: float
    target_peak_dbfs: float
    signal_kind: str

    @property
    def nframes(self) -> int:
        return int(round(self.sample_rate * self.duration_s))

    @property
    def spec_badge(self) -> str:
        return format_hires_spec_badge("WAV", self.bit_depth, self.sample_rate)


@dataclass(frozen=True)
class HiFiReferenceTrack:
    """Materialized local 24-bit PCM WAV track for user-initiated DAC/headphone verification."""

    track_id: str
    title: str
    subtitle: str
    purpose: str
    path: Path
    filename: str
    sample_rate: int
    bit_depth: int
    channels: int
    duration_s: float
    target_peak_dbfs: float
    spec_badge: str
    sha256: str = ""
    size_bytes: int = 0
    codec: str = "pcm_s24le"
    container: str = "wav"

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "title": self.title,
            "subtitle": self.subtitle,
            "purpose": self.purpose,
            "path": str(self.path),
            "filename": self.filename,
            "sample_rate": self.sample_rate,
            "bit_depth": self.bit_depth,
            "channels": self.channels,
            "duration_s": self.duration_s,
            "target_peak_dbfs": self.target_peak_dbfs,
            "spec_badge": self.spec_badge,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "codec": self.codec,
            "container": self.container,
        }


@dataclass(frozen=True)
class Wav24Verification:
    """Header + full-sample verification result of a 24-bit PCM WAV file on disk."""

    path: Path
    is_valid_riff: bool
    audio_format: int
    bits_per_sample: int
    sample_rate: int
    channels: int
    nframes: int
    duration_s: float
    peak_sample: int
    peak_dbfs: float
    left_peak_dbfs: float
    right_peak_dbfs: float
    hearing_safe: bool


ACOUSTIC_REFERENCE_SPECS: tuple[ReferenceTrackSpec, ...] = (
    ReferenceTrackSpec(
        track_id="ref_lr_phase_imaging_96k",
        filename="ref_lr_phase_imaging_24bit_96khz.wav",
        title="左右声道相位与居中结像校准（24bit / 96kHz）",
        subtitle="左声道识别 → 右声道识别 → 同相居中结像和弦（-18 dBFS 安全电平）",
        purpose="确认平衡/单端耳机线材左右声道分离度与同相居中结像准确无反相。",
        sample_rate=96000,
        bit_depth=24,
        channels=2,
        duration_s=2.5,
        target_peak_dbfs=REFERENCE_LEVEL_DBFS,
        signal_kind="lr_phase_imaging",
    ),
    ReferenceTrackSpec(
        track_id="ref_native_clock_192k",
        filename="ref_native_clock_passthrough_24bit_192khz.wav",
        title="192kHz 原生高采样时钟直通校验（24bit / 192kHz）",
        subtitle="192kHz 原生 24-bit PCM 正弦基准音（-18 dBFS 安全电平）",
        purpose="验证 WASAPI 独占输出时外置 USB DAC 时钟准确切换并锁定至 192kHz。",
        sample_rate=192000,
        bit_depth=24,
        channels=2,
        duration_s=1.5,
        target_peak_dbfs=REFERENCE_LEVEL_DBFS,
        signal_kind="clock_192k_tone",
    ),
    ReferenceTrackSpec(
        track_id="ref_subbass_sweep_96k",
        filename="ref_subbass_sweep_20_200hz_24bit_96khz.wav",
        title="20Hz–200Hz 开放式声场极低频对数扫频（24bit / 96kHz）",
        subtitle="20Hz–200Hz 对数缓扫频（-18 dBFS 安全电平 · 极低频延展与耳罩对比）",
        purpose="对比开放式与封闭式监听耳机及不同耳罩在 20Hz–200Hz 的极低频量感与下潜差异。",
        sample_rate=96000,
        bit_depth=24,
        channels=2,
        duration_s=2.5,
        target_peak_dbfs=REFERENCE_LEVEL_DBFS,
        signal_kind="subbass_sweep_20_200",
    ),
    ReferenceTrackSpec(
        track_id="ref_black_background_96k",
        filename="ref_black_background_dynamics_24bit_96khz.wav",
        title="高动态极微弱细节与黑背景底噪解析（24bit / 96kHz）",
        subtitle="数字零底噪 + -60 dBFS 微动态脉冲 + -18 dBFS 基准瞬态脉冲",
        purpose="检验外置解码与电子管/晶体管耳放通路的黑背景静态底噪及高动态微弱细节解析。",
        sample_rate=96000,
        bit_depth=24,
        channels=2,
        duration_s=2.4,
        target_peak_dbfs=REFERENCE_LEVEL_DBFS,
        signal_kind="black_background_dynamics",
    ),
)

HD490_REFERENCE_SPECS: tuple[ReferenceTrackSpec, ...] = ACOUSTIC_REFERENCE_SPECS


def _clamp_sample_int24(normalized_value: float) -> int:
    """Hard-limit every sample below ``-14.5 dBFS`` and quantize to signed 24-bit integer."""
    if normalized_value > _AMP_HARD_LIMIT:
        normalized_value = _AMP_HARD_LIMIT
    elif normalized_value < -_AMP_HARD_LIMIT:
        normalized_value = -_AMP_HARD_LIMIT
    ival = int(round(normalized_value * PCM24_FULL_SCALE))
    if ival > PCM24_FULL_SCALE:
        return PCM24_FULL_SCALE
    if ival < PCM24_MIN_SAMPLE:
        return PCM24_MIN_SAMPLE
    return ival


def _pack_mono_to_stereo_24le(samples: array, mode: str) -> bytearray:
    """Pack a signed 32-bit int ``array('i')`` of 24-bit values into stereo 24-bit LE PCM.

    ``mode`` is one of ``"both"`` (L == R), ``"left"`` (R == 0), or ``"right"`` (L == 0).
    """
    n = len(samples)
    if n == 0:
        return bytearray()
    if sys.byteorder != "little":
        samples = array("i", samples)
        samples.byteswap()
    raw32 = samples.tobytes()
    b0 = raw32[0::4]
    b1 = raw32[1::4]
    b2 = raw32[2::4]
    out = bytearray(n * 6)
    if mode in ("left", "both"):
        out[0::6] = b0
        out[1::6] = b1
        out[2::6] = b2
    if mode in ("right", "both"):
        out[3::6] = b0
        out[4::6] = b1
        out[5::6] = b2
    return out


def _hann_fade(index: int, total: int, fade_frames: int) -> float:
    if fade_frames <= 0:
        return 1.0
    if index < fade_frames:
        return 0.5 * (1.0 - math.cos(math.pi * index / fade_frames))
    tail_idx = total - 1 - index
    if tail_idx < fade_frames:
        return 0.5 * (1.0 - math.cos(math.pi * tail_idx / fade_frames))
    return 1.0


def _synth_multitone_segment(
    sample_rate: int,
    nframes: int,
    harmonics: tuple[tuple[float, float], ...],
    peak_linear: float,
    fade_s: float,
    mode: str,
) -> bytearray:
    """Synthesize a peak-normalized multi-harmonic chime segment with smooth Hann fades."""
    if nframes <= 0:
        return bytearray()
    fade_frames = min(int(round(sample_rate * fade_s)), nframes // 3)
    weight_sum = sum(abs(w) for _, w in harmonics) or 1.0
    norm_harmonics = tuple((2.0 * math.pi * freq / sample_rate, w / weight_sum) for freq, w in harmonics)
    sin = math.sin
    cos = math.cos
    pi = math.pi
    clamp = _clamp_sample_int24

    # Compute raw normalized float peak first so the output matches peak_linear accurately.
    vals = [0.0] * nframes
    max_abs = 0.0
    for i in range(nframes):
        s = 0.0
        for omega, w in norm_harmonics:
            s += w * sin(omega * i)
        if fade_frames > 0:
            if i < fade_frames:
                s *= 0.5 * (1.0 - cos(pi * i / fade_frames))
            else:
                tail = nframes - 1 - i
                if tail < fade_frames:
                    s *= 0.5 * (1.0 - cos(pi * tail / fade_frames))
        vals[i] = s
        a = -s if s < 0.0 else s
        if a > max_abs:
            max_abs = a

    gain = (peak_linear / max_abs) if max_abs > 1e-12 else 0.0
    pcm = array("i", (clamp(v * gain) for v in vals))
    return _pack_mono_to_stereo_24le(pcm, mode)


def _synth_exact_sine_segment(
    sample_rate: int,
    nframes: int,
    freq_hz: float,
    peak_linear: float,
    fade_s: float,
    mode: str = "both",
) -> bytearray:
    """Synthesize a pure sine burst with Hann fade-in/out, using period tiling for steady middle."""
    if nframes <= 0:
        return bytearray()
    fade_frames = min(int(round(sample_rate * fade_s)), nframes // 3)
    omega = 2.0 * math.pi * freq_hz / sample_rate
    sin = math.sin
    cos = math.cos
    pi = math.pi
    clamp = _clamp_sample_int24

    # Check if freq_hz divides sample_rate into an exact integer period for fast steady-state tiling.
    exact_period = sample_rate / freq_hz
    period_int = int(round(exact_period))
    is_exact_periodic = period_int >= 4 and abs(exact_period - period_int) < 1e-9

    if not is_exact_periodic or nframes <= 2 * fade_frames + period_int * 2:
        pcm = array(
            "i",
            (
                clamp(peak_linear * _hann_fade(i, nframes, fade_frames) * sin(omega * i))
                for i in range(nframes)
            ),
        )
        return _pack_mono_to_stereo_24le(pcm, mode)

    # Fade-in prefix
    head_pcm = array(
        "i",
        (
            clamp(peak_linear * (0.5 * (1.0 - cos(pi * i / fade_frames))) * sin(omega * i))
            for i in range(fade_frames)
        ),
    )
    head_bytes = _pack_mono_to_stereo_24le(head_pcm, mode)

    # Steady-state middle tiled from one exact cycle starting at phase offset fade_frames
    mid_len = nframes - 2 * fade_frames
    phase_start = fade_frames % period_int
    cycle_pcm = array(
        "i",
        (clamp(peak_linear * sin(omega * (phase_start + j))) for j in range(period_int)),
    )
    cycle_bytes = bytes(_pack_mono_to_stereo_24le(cycle_pcm, mode))
    full_reps, rem = divmod(mid_len, period_int)
    mid_bytes = cycle_bytes * full_reps + cycle_bytes[: rem * 6]

    # Fade-out suffix
    tail_start = nframes - fade_frames
    tail_pcm = array(
        "i",
        (
            clamp(
                peak_linear
                * (0.5 * (1.0 - cos(pi * (nframes - 1 - (tail_start + j)) / fade_frames)))
                * sin(omega * (tail_start + j))
            )
            for j in range(fade_frames)
        ),
    )
    tail_bytes = _pack_mono_to_stereo_24le(tail_pcm, mode)

    out = bytearray()
    out.extend(head_bytes)
    out.extend(mid_bytes)
    out.extend(tail_bytes)
    return out


def _synth_log_sweep_segment(
    sample_rate: int,
    nframes: int,
    f_start_hz: float,
    f_end_hz: float,
    peak_linear: float,
    fade_s: float,
) -> bytearray:
    """Synthesize a phase-continuous logarithmic sine sweep from ``f_start_hz`` to ``f_end_hz``."""
    if nframes <= 0:
        return bytearray()
    fade_frames = min(int(round(sample_rate * fade_s)), nframes // 4)
    duration_s = nframes / sample_rate
    ratio = f_end_hz / f_start_hz
    ln_ratio = math.log(ratio)
    phase_scale = 2.0 * math.pi * f_start_hz * duration_s / ln_ratio
    step = ln_ratio / nframes
    exp = math.exp
    sin = math.sin
    cos = math.cos
    pi = math.pi
    clamp = _clamp_sample_int24

    pcm = array("i", [0]) * nframes
    for i in range(nframes):
        phase = phase_scale * (exp(step * i) - 1.0)
        val = peak_linear * sin(phase)
        if fade_frames > 0:
            if i < fade_frames:
                val *= 0.5 * (1.0 - cos(pi * i / fade_frames))
            else:
                tail = nframes - 1 - i
                if tail < fade_frames:
                    val *= 0.5 * (1.0 - cos(pi * tail / fade_frames))
        pcm[i] = clamp(val)
    return _pack_mono_to_stereo_24le(pcm, "both")


def _synthesize_pcm_for_spec(spec: ReferenceTrackSpec) -> bytes:
    """Generate exact stereo 24-bit LE PCM payload for one :class:`ReferenceTrackSpec`."""
    sr = spec.sample_rate
    total_frames = spec.nframes
    peak_linear = min(10.0 ** (spec.target_peak_dbfs / 20.0), _AMP_HARD_LIMIT)
    buf = bytearray()

    if spec.signal_kind == "lr_phase_imaging":
        # 0.00-0.70s Left chime | 0.70-0.85s Silence | 0.85-1.55s Right chime | 1.55-1.70s Silence | 1.70-2.50s Center L==R
        n_l = int(round(sr * 0.70))
        n_g1 = int(round(sr * 0.15))
        n_r = int(round(sr * 0.70))
        n_g2 = int(round(sr * 0.15))
        n_c = total_frames - (n_l + n_g1 + n_r + n_g2)
        buf.extend(_synth_multitone_segment(sr, n_l, ((440.0, 1.0), (880.0, 0.35)), peak_linear, 0.035, "left"))
        buf.extend(bytes(n_g1 * 6))
        buf.extend(_synth_multitone_segment(sr, n_r, ((554.365, 1.0), (1108.73, 0.35)), peak_linear, 0.035, "right"))
        buf.extend(bytes(n_g2 * 6))
        buf.extend(
            _synth_multitone_segment(
                sr,
                n_c,
                ((440.0, 1.0), (554.365, 0.75), (659.255, 0.65)),
                peak_linear,
                0.04,
                "both",
            )
        )
    elif spec.signal_kind == "clock_192k_tone":
        # 0.00-0.95s Pure 1kHz reference tone | 0.95-1.05s Silence | 1.05-1.50s 1kHz+2kHz lock chime
        n_t1 = int(round(sr * 0.95))
        n_gap = int(round(sr * 0.10))
        n_t2 = total_frames - (n_t1 + n_gap)
        buf.extend(_synth_exact_sine_segment(sr, n_t1, 1000.0, peak_linear, 0.03, "both"))
        buf.extend(bytes(n_gap * 6))
        buf.extend(_synth_exact_sine_segment(sr, n_t2, 2000.0, peak_linear * 0.85, 0.025, "both"))
    elif spec.signal_kind == "subbass_sweep_20_200":
        # Continuous 20Hz -> 200Hz logarithmic sweep at -18 dBFS
        buf.extend(_synth_log_sweep_segment(sr, total_frames, 20.0, 200.0, peak_linear, 0.06))
    elif spec.signal_kind == "black_background_dynamics":
        # 0.00-0.60s Digital zero | 0.60-0.90s -60 dBFS pulse | 0.90-1.40s Digital zero
        # 1.40-1.70s -18 dBFS transient pulse | 1.70-2.40s Digital zero
        n_s1 = int(round(sr * 0.60))
        n_p60 = int(round(sr * 0.30))
        n_s2 = int(round(sr * 0.50))
        n_p18 = int(round(sr * 0.30))
        n_s3 = total_frames - (n_s1 + n_p60 + n_s2 + n_p18)
        buf.extend(bytes(n_s1 * 6))
        buf.extend(_synth_exact_sine_segment(sr, n_p60, 1000.0, _AMP_M60, 0.02, "both"))
        buf.extend(bytes(n_s2 * 6))
        buf.extend(_synth_exact_sine_segment(sr, n_p18, 1000.0, peak_linear, 0.015, "both"))
        buf.extend(bytes(n_s3 * 6))
    else:
        raise ValueError(f"Unknown reference signal kind: {spec.signal_kind}")

    expected_bytes = total_frames * spec.channels * (spec.bit_depth // 8)
    if len(buf) != expected_bytes:
        raise RuntimeError(f"PCM byte length mismatch for {spec.track_id}: {len(buf)} != {expected_bytes}")
    return bytes(buf)


def _encode_wav_bytes(sample_rate: int, bit_depth: int, channels: int, pcm_bytes: bytes) -> bytes:
    """Wrap raw PCM bytes in a canonical 44-byte RIFF/WAVE header using stdlib ``wave``."""
    stream = io.BytesIO()
    with wave.open(stream, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(bit_depth // 8)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return stream.getvalue()


def _pcm24_peak_per_channel(pcm_bytes: bytes, channels: int) -> tuple[int, int, int]:
    """Return ``(overall_peak, left_peak, right_peak)`` in 24-bit integer units."""
    if not pcm_bytes:
        return 0, 0, 0
    nsamples = len(pcm_bytes) // 3
    padded = bytearray(nsamples * 4)
    # Place 24-bit LE [b0, b1, b2] into 32-bit LE [0, b0, b1, b2] => signed_24 * 256
    padded[1::4] = pcm_bytes[0::3]
    padded[2::4] = pcm_bytes[1::3]
    padded[3::4] = pcm_bytes[2::3]
    ints32 = array("i")
    ints32.frombytes(padded)
    if sys.byteorder != "little":
        ints32.byteswap()

    def _peak_of(seq: Any) -> int:
        if not seq:
            return 0
        lo = min(seq)
        hi = max(seq)
        return max(-lo, hi) >> 8

    if channels == 2:
        left_peak = _peak_of(ints32[0::2])
        right_peak = _peak_of(ints32[1::2])
        return max(left_peak, right_peak), left_peak, right_peak
    overall = _peak_of(ints32)
    return overall, overall, overall


def _sample_to_dbfs(peak_sample: int) -> float:
    if peak_sample <= 0:
        return -math.inf
    return 20.0 * math.log10(peak_sample / float(PCM24_FULL_SCALE))


def verify_wav_24bit_file(path: Path | str) -> Wav24Verification:
    """Parse RIFF/WAVE header and scan every 24-bit PCM sample to verify specs & hearing safety."""
    file_path = Path(path)
    raw = file_path.read_bytes()
    if len(raw) < 44 or raw[0:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise ValueError(f"无效的 RIFF/WAVE 文件头：{file_path}")
    riff_size = struct.unpack("<I", raw[4:8])[0]
    if riff_size + 8 != len(raw):
        raise ValueError(f"RIFF 声明长度与文件字节数不匹配：{file_path}")

    # Parse chunks directly to verify fmt audio_format == 1 (linear PCM) and bits_per_sample == 24
    offset = 12
    fmt_chunk: bytes | None = None
    data_chunk: bytes | None = None
    while offset + 8 <= len(raw):
        chunk_id = raw[offset : offset + 4]
        chunk_size = struct.unpack("<I", raw[offset + 4 : offset + 8])[0]
        start = offset + 8
        end = start + chunk_size
        if end > len(raw):
            raise ValueError(f"WAVE 块越界：{chunk_id!r}")
        if chunk_id == b"fmt ":
            fmt_chunk = raw[start:end]
        elif chunk_id == b"data":
            data_chunk = raw[start:end]
        offset = end + (chunk_size & 1)

    if fmt_chunk is None or len(fmt_chunk) < 16 or data_chunk is None:
        raise ValueError(f"WAVE 缺少完整的 fmt 或 data 块：{file_path}")

    audio_format, channels, sample_rate, byte_rate, block_align, bits_per_sample = struct.unpack(
        "<HHIIHH", fmt_chunk[:16]
    )
    if bits_per_sample != 24 or audio_format != 1:
        raise ValueError(f"不是 24-bit 线性 PCM WAV（format={audio_format}, bits={bits_per_sample}）")
    if block_align != channels * 3 or byte_rate != sample_rate * block_align or len(data_chunk) % block_align != 0:
        raise ValueError(f"WAVE PCM 对齐或码率不一致：{file_path}")

    nframes = len(data_chunk) // block_align
    overall, left_pk, right_pk = _pcm24_peak_per_channel(data_chunk, channels)
    peak_dbfs = _sample_to_dbfs(overall)
    left_dbfs = _sample_to_dbfs(left_pk)
    right_dbfs = _sample_to_dbfs(right_pk)
    return Wav24Verification(
        path=file_path,
        is_valid_riff=True,
        audio_format=audio_format,
        bits_per_sample=bits_per_sample,
        sample_rate=sample_rate,
        channels=channels,
        nframes=nframes,
        duration_s=nframes / float(sample_rate),
        peak_sample=overall,
        peak_dbfs=peak_dbfs,
        left_peak_dbfs=left_dbfs,
        right_peak_dbfs=right_dbfs,
        hearing_safe=(peak_dbfs <= MAX_SAFE_PEAK_DBFS),
    )


def _is_valid_cached_reference_wav(path: Path, spec: ReferenceTrackSpec) -> bool:
    """Fast header & byte-size check for idempotent reuse of cached reference WAV files."""
    try:
        if not path.exists() or path.is_symlink() or not path.is_file():
            return False
        expected_pcm_bytes = spec.nframes * spec.channels * (spec.bit_depth // 8)
        expected_total_bytes = 44 + expected_pcm_bytes
        if path.stat().st_size != expected_total_bytes:
            return False
        with open(path, "rb") as fh:
            hdr = fh.read(44)
        if len(hdr) != 44 or hdr[0:4] != b"RIFF" or hdr[8:12] != b"WAVE" or hdr[12:16] != b"fmt ":
            return False
        riff_size = struct.unpack("<I", hdr[4:8])[0]
        if riff_size + 8 != expected_total_bytes:
            return False
        audio_format, channels, sample_rate, byte_rate, block_align, bits_per_sample = struct.unpack(
            "<HHIIHH", hdr[20:36]
        )
        if (
            audio_format != 1
            or channels != spec.channels
            or sample_rate != spec.sample_rate
            or bits_per_sample != spec.bit_depth
            or block_align != spec.channels * (spec.bit_depth // 8)
            or byte_rate != spec.sample_rate * block_align
        ):
            return False
        if hdr[36:40] != b"data" or struct.unpack("<I", hdr[40:44])[0] != expected_pcm_bytes:
            return False
        return True
    except OSError:
        return False


def _validate_reference_wav_temp(tmp_path: Path, spec: ReferenceTrackSpec) -> None:
    """Validator passed to :func:`durable.atomic_export_bytes` before atomic replace."""
    ver = verify_wav_24bit_file(tmp_path)
    if (
        ver.bits_per_sample != spec.bit_depth
        or ver.sample_rate != spec.sample_rate
        or ver.channels != spec.channels
        or ver.nframes != spec.nframes
    ):
        raise ValueError(f"生成的参考校验音参数不符合预期：{spec.track_id}")
    if not ver.hearing_safe:
        raise ValueError(f"安全电平护栏触发：峰值 {ver.peak_dbfs:.2f} dBFS 超过 {MAX_SAFE_PEAK_DBFS} dBFS 上限")
    inspected = inspect_audio_file(tmp_path)
    if not inspected.verified or inspected.bit_depth != 24 or inspected.sample_rate != spec.sample_rate:
        raise ValueError(f"音频文件头复核失败：{spec.track_id}")


def ensure_acoustic_reference_bench_tracks(
    cache_dir: Path | str,
    *,
    force_rebuild: bool = False,
) -> list[HiFiReferenceTrack]:
    """Ensure all 4 universal 24-bit PCM WAV acoustic reference tracks exist in ``cache_dir``.

    - Synthesizes compact, mathematically pure 24-bit/96kHz and 24-bit/192kHz WAV files on demand.
    - Writes atomically via :func:`cozone.core.durable.atomic_export_bytes` (zero 0-byte remnants).
    - Safe ``-18 dBFS`` reference level (verified ``<= -14 dBFS`` before commit).
    - Idempotent: existing valid files are reused untouched without rewriting.
    """
    root = Path(cache_dir)
    root.mkdir(parents=True, exist_ok=True)
    tracks: list[HiFiReferenceTrack] = []

    for spec in ACOUSTIC_REFERENCE_SPECS:
        target = root / spec.filename
        if force_rebuild or not _is_valid_cached_reference_wav(target, spec):
            pcm = _synthesize_pcm_for_spec(spec)
            wav_bytes = _encode_wav_bytes(spec.sample_rate, spec.bit_depth, spec.channels, pcm)
            durable.atomic_export_bytes(
                target,
                wav_bytes,
                validator=lambda tmp, _spec=spec: _validate_reference_wav_temp(tmp, _spec),
                retries=durable.BACKGROUND_RETRIES,
                max_wait=durable.BACKGROUND_MAX_WAIT,
            )
            digest = hashlib.sha256(wav_bytes).hexdigest()
            size_bytes = len(wav_bytes)
        else:
            raw = target.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            size_bytes = len(raw)

        tracks.append(
            HiFiReferenceTrack(
                track_id=spec.track_id,
                title=spec.title,
                subtitle=spec.subtitle,
                purpose=spec.purpose,
                path=target,
                filename=spec.filename,
                sample_rate=spec.sample_rate,
                bit_depth=spec.bit_depth,
                channels=spec.channels,
                duration_s=spec.duration_s,
                target_peak_dbfs=spec.target_peak_dbfs,
                spec_badge=spec.spec_badge,
                sha256=digest,
                size_bytes=size_bytes,
            )
        )

    return tracks


ensure_hd490_reference_bench_tracks = ensure_acoustic_reference_bench_tracks


__all__ = [
    "ACOUSTIC_REFERENCE_SPECS",
    "ALLOWED_HIRES_EXTENSIONS",
    "ARCHIVE_ORIGIN",
    "COLLECTION_PROFILES",
    "DEFAULT_COLLECTIONS",
    "HD490_REFERENCE_SPECS",
    "HiFiReferenceTrack",
    "MAX_SAFE_PEAK_DBFS",
    "OpenHiResArchiveProvider",
    "OpenHiResSSRFError",
    "OpenHiResSourceError",
    "OpenHiResTrack",
    "PCM24_FULL_SCALE",
    "REFERENCE_LEVEL_DBFS",
    "ReferenceTrackSpec",
    "Wav24Verification",
    "ensure_acoustic_reference_bench_tracks",
    "ensure_hd490_reference_bench_tracks",
    "format_hires_spec_badge",
    "parse_hires_audio_hints",
    "validate_open_hires_url",
    "verify_wav_24bit_file",
]
