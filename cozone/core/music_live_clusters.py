"""Live-verified lossless audio cluster resolvers & trial-clip stream verifier.

Provides overseas-compatible high-availability lossless/high-bitrate audio resolution
with strict anti-trial-clip verification (HTTP ``Range: bytes=0-63`` total-size &
binary audio magic validation):

- :func:`is_trial_or_invalid_stream_url`: fast URL-level rejection of empty/malformed
  URLs, SSRF non-public hosts, ``/404`` pages, QQ ``RS02`` 18-second trial URLs, and
  known 30-second preview endpoints.
- :func:`verify_full_audio_stream`: fast ``Range: bytes=0-63`` probe confirming HTTP
  200/206, fixed-length size ``>= MIN_FULL_TRACK_BYTES`` (rejecting 481KB NetEase 30s
  VIP previews and 960KB QQ RS02 18s clips), and valid binary audio magic headers.
- :class:`BileizhenNeteaseCluster`: NetEase ``jymaster``/``hires``/``lossless``/
  ``exhigh`` FLAC resolver via ``api.bileizhen.top`` with automatic NetEase ID lookup.
- :class:`OiapiLosslessCluster`: Kuwo signed lossless FLAC + 800x800 HD cover
  (``oiapi.net/api/Kuwo``) with fuzzy title+artist guard, plus ``oiapi.net/api/Music_163``
  full-track fallback.
- :func:`resolve_via_live_lossless_clusters`: concurrent lossless-first cluster racer
  with 2.5s per-request timeouts and per-cluster 60s circuit breakers.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from difflib import SequenceMatcher
import json
import math
import re
import ssl
import threading
import time
from typing import Any, Callable, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener
import unicodedata

from .live_catalog import PublicHTTPURLError, validate_public_http_url

MIN_FULL_TRACK_BYTES: int = 1_200_000
LIVE_CLUSTER_TIMEOUT_S: float = 2.5
LIVE_CLUSTER_COOLDOWN_S: float = 60.0
_MAX_REDIRECTS: int = 3
_MAX_JSON_BYTES: int = 1024 * 1024
_RANGE_PROBE_BYTES: int = 64
_RACE_WALL_BUDGET_S: float = 6.5
_HIRES_UPGRADE_GRACE_S: float = 0.6

BILEIZHEN_NETEASE_ENDPOINT = "https://api.bileizhen.top/api/netease"
OIAPI_KUWO_ENDPOINT = "https://oiapi.net/api/Kuwo"
OIAPI_NETEASE_ENDPOINT = "https://oiapi.net/api/Music_163"
NETEASE_CLOUDSEARCH_ENDPOINT = "https://music.163.com/api/cloudsearch/pc"
NETEASE_SEARCH_WEB_ENDPOINT = "https://music.163.com/api/search/get/web"
NETEASE_SUGGEST_WEB_ENDPOINT = "https://music.163.com/api/search/suggest/web"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

_LOSSLESS_CODECS: frozenset[str] = frozenset(("flac", "wav", "dsf", "dff", "dsd", "ape", "alac", "aiff"))
_QUALITY_RANK: dict[str, int] = {
    "dsd_master": 5,
    "jymaster": 4,
    "hires": 3,
    "lossless": 2,
    "exhigh": 1,
    "standard": 0,
}

_CONTENT_RANGE_RE = re.compile(r"bytes\s+\d+-\d+/(\d+|\*)", re.IGNORECASE)
_PATH_404_RE = re.compile(r"/(?:404)(?:$|/|\.)", re.IGNORECASE)
_PATH_RS02_RE = re.compile(r"/rs02", re.IGNORECASE)
_PATH_TRIAL_RE = re.compile(
    r"/(?:audition|trial|trylisten|try_listen|preview|sample)(?:/|\.|$)|"
    r"/(?:null|undefined|none|notfound)(?:\.[a-z0-9]{1,5})?$",
    re.IGNORECASE,
)
_QUERY_TRIAL_RE = re.compile(r"(?:^|[?&])(?:preview|audition|trial|trylisten)=1(?:&|$)", re.IGNORECASE)
_DEAD_PREVIEW_HOST_TOKENS: tuple[str, ...] = (
    "cdns-preview",
    "p.scdn.co/mp3-preview",
    "audiopreview",
)

_BRACKET_RE = re.compile(r"\s*[\(\[（【《][^)\]）】》]{0,80}[\)\]）】》]\s*", re.UNICODE)
_TRAILING_EDITION_RE = re.compile(
    r"\s*[-—–|/·]\s*(?:\d{4}\s*)?(?:remaster(?:ed)?|single\s+version|album\s+version|"
    r"radio\s+edit|deluxe|bonus|hi-?res|flac|无损版?|完整版|高清版).*$",
    re.IGNORECASE | re.UNICODE,
)
_NON_WORD_RE = re.compile(r"[\W_]+", re.UNICODE)
_ARTIST_SPLIT_RE = re.compile(
    r"\s*(?:/|／|、|&|,|，|;|\+|×|\bfeat\.?\b|\bft\.?\b|\bwith\b)\s*",
    re.IGNORECASE | re.UNICODE,
)
_BRACKET_INNER_RE = re.compile(r"[\(\[（【《]([^)\]）】》]{1,64})[\)\]）】》]", re.UNICODE)

_UNWANTED_CJK_VARIANTS: tuple[str, ...] = (
    "伴奏",
    "消音",
    "铃声",
    "翻唱",
    "纯音乐",
    "慢摇",
    "串烧",
    "卡点",
    "片段",
    "试听",
    "3d环绕",
    "环绕版",
    "加速版",
    "降调版",
    "戏腔版",
    "唢呐版",
    "二胡版",
    "吉他版",
    "钢琴版",
    "dj版",
    "dj舞曲",
    "原唱",
    "现场版",
)
_UNWANTED_ASCII_VARIANT_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:dj|cover|remix|karaoke|instrumental|acappella|a\s+cappella|ringtone)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
_CORRUPT_TEXT_PREFIXES: tuple[bytes, ...] = (
    b"<!doctype",
    b"<html",
    b"<?xml",
    b'{"',
    b"[",
    b"404",
    b"error",
)

_BREAKER_LOCK = threading.Lock()
_CLUSTER_COOLDOWN_UNTIL: dict[str, float] = {}


def is_live_cluster_tripped(cluster: str) -> bool:
    """Return True if *cluster* is currently within its circuit-breaker cooldown window."""
    key = str(cluster or "").strip().lower()
    if not key:
        return False
    now = time.monotonic()
    with _BREAKER_LOCK:
        until = _CLUSTER_COOLDOWN_UNTIL.get(key)
        if until is None:
            return False
        if now >= until:
            _CLUSTER_COOLDOWN_UNTIL.pop(key, None)
            return False
        return True


def trip_live_cluster(cluster: str, *, cooldown_s: float = LIVE_CLUSTER_COOLDOWN_S) -> None:
    """Place *cluster* into circuit-breaker cooldown (default 60s)."""
    key = str(cluster or "").strip().lower()
    if not key:
        return
    dur = max(0.0, float(cooldown_s))
    with _BREAKER_LOCK:
        if dur <= 0.0:
            _CLUSTER_COOLDOWN_UNTIL.pop(key, None)
        else:
            _CLUSTER_COOLDOWN_UNTIL[key] = time.monotonic() + dur


def reset_live_cluster_breakers() -> None:
    """Clear all live-cluster circuit breakers (used for test isolation)."""
    with _BREAKER_LOCK:
        _CLUSTER_COOLDOWN_UNTIL.clear()


def _is_cancelled(stop: Callable[[], bool] | None) -> bool:
    return bool(callable(stop) and stop())


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_SSL_CONTEXT_LOCK = threading.Lock()
_CACHED_SSL_CONTEXT: ssl.SSLContext | None = None


def _ssl_context() -> ssl.SSLContext:
    global _CACHED_SSL_CONTEXT
    ctx = _CACHED_SSL_CONTEXT
    if ctx is not None:
        return ctx
    with _SSL_CONTEXT_LOCK:
        ctx = _CACHED_SSL_CONTEXT
        if ctx is None:
            try:
                import certifi

                ctx = ssl.create_default_context(cafile=certifi.where())
            except Exception:
                ctx = ssl.create_default_context()
            _CACHED_SSL_CONTEXT = ctx
        return ctx


def _normalize_proxy(proxy: str | None) -> str | None:
    if not isinstance(proxy, str):
        return None
    clean = proxy.strip()
    if not clean or len(clean) > 2048:
        return None
    if not clean.lower().startswith(("http://", "https://")):
        return None
    return clean


def _build_opener(proxy: str | None = None):
    handlers: list[Any] = [HTTPSHandler(context=_ssl_context()), _NoRedirect()]
    clean_proxy = _normalize_proxy(proxy)
    if clean_proxy:
        handlers.append(ProxyHandler({"http": clean_proxy, "https": clean_proxy}))
    return build_opener(*handlers)


def _open_request(request: Request, *, timeout: float, proxy: str | None = None, opener=None):
    active_opener = opener if opener is not None else _build_opener(proxy)
    return active_opener.open(request, timeout=max(0.1, float(timeout)))


def _is_public_http_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    clean = url.strip()
    if not clean or len(clean) > 8192:
        return False
    try:
        parsed = urlsplit(clean)
        if parsed.fragment:
            return False
        host = (parsed.hostname or "").rstrip(".").lower()
        if not host or host.endswith(".home.arpa"):
            return False
        validate_public_http_url(clean, resolve_dns=False)
    except (PublicHTTPURLError, ValueError):
        return False
    return True


def _safe_cover_url(url: Any) -> str:
    if not isinstance(url, str):
        return ""
    clean = url.strip()
    if clean.startswith("http://"):
        clean = "https://" + clean[7:]
    if not _is_public_http_url(clean):
        return ""
    return clean


def is_trial_or_invalid_stream_url(url: str) -> bool:
    """Return True for empty/invalid/SSRF URLs, ``/404``, QQ ``RS02`` 18s trials, or dead previews."""
    if not isinstance(url, str):
        return True
    clean = url.strip()
    if not clean:
        return True
    if not _is_public_http_url(clean):
        return True
    try:
        parsed = urlsplit(clean)
    except ValueError:
        return True
    lower_full = clean.lower()
    path_lower = (parsed.path or "").lower()
    query_lower = (parsed.query or "").lower()

    if _PATH_404_RE.search(path_lower):
        return True
    if "ws.stream.qqmusic.qq.com/rs02" in lower_full or _PATH_RS02_RE.search(path_lower):
        return True
    if any(token in lower_full for token in _DEAD_PREVIEW_HOST_TOKENS):
        return True
    if _PATH_TRIAL_RE.search(path_lower):
        return True
    if _QUERY_TRIAL_RE.search(query_lower):
        return True
    return False


def _detect_audio_magic(head: bytes, content_type: str = "") -> str:
    """Inspect leading stream bytes and return canonical audio codec or empty string."""
    if not isinstance(head, (bytes, bytearray)) or len(head) < 4:
        return ""
    raw = bytes(head)
    stripped_low = raw.lstrip()[:32].lower()
    if stripped_low.startswith(_CORRUPT_TEXT_PREFIXES):
        return ""

    if raw.startswith(b"fLaC"):
        return "flac"
    if raw.startswith(b"ID3"):
        if len(raw) >= 10:
            tag_sz = (
                ((raw[6] & 0x7F) << 21)
                | ((raw[7] & 0x7F) << 14)
                | ((raw[8] & 0x7F) << 7)
                | (raw[9] & 0x7F)
            )
            after = 10 + tag_sz
            if after + 4 <= len(raw) and raw[after : after + 4] == b"fLaC":
                return "flac"
        return "mp3"
    if raw[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xfa"):
        return "mp3"
    if raw[:2] in (b"\xff\xf1", b"\xff\xf9"):
        return "aac"
    if (len(raw) >= 8 and raw[4:8] == b"ftyp") or raw.startswith(b"ftyp"):
        return "m4a"
    if raw.startswith(b"OggS"):
        return "opus" if b"OpusHead" in raw else "ogg"
    if raw.startswith(b"RIFF"):
        if len(raw) >= 12 and raw[8:12] in (b"WEBP", b"AVI "):
            return ""
        return "wav"
    if raw.startswith(b"DSD "):
        return "dsf"
    if raw.startswith(b"FRM8"):
        return "dff"
    if raw.startswith(b"\x1a\x45\xdf\xa3"):
        return "opus" if "opus" in str(content_type or "").lower() else "webm"
    return ""


def _parse_content_range_total(header_val: str | None) -> tuple[int, bool]:
    if not header_val:
        return 0, False
    match = _CONTENT_RANGE_RE.search(str(header_val))
    if not match:
        return 0, False
    total_tok = match.group(1)
    if total_tok == "*":
        return 0, False
    try:
        total = int(total_tok)
    except ValueError:
        return 0, False
    return (total, True) if total > 0 else (0, False)


def _header_get(headers_obj: Any, name: str) -> str:
    if headers_obj is None:
        return ""
    getter = getattr(headers_obj, "get", None)
    if callable(getter):
        val = getter(name)
        if val is not None:
            return str(val).strip()
        val = getter(name.lower())
        if val is not None:
            return str(val).strip()
    if isinstance(headers_obj, dict):
        low = name.lower()
        for k, v in headers_obj.items():
            if str(k).lower() == low:
                return str(v).strip()
    return ""


def verify_full_audio_stream(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    min_bytes: int = MIN_FULL_TRACK_BYTES,
    timeout: float = LIVE_CLUSTER_TIMEOUT_S,
) -> tuple[bool, dict[str, Any]]:
    """Verify via ``Range: bytes=0-63`` that *url* serves a full-length, valid audio stream.

    Rejects trial/invalid URLs, non-200/206 responses, fixed-length streams smaller
    than ``min_bytes`` (such as 481KB NetEase 30s VIP previews or 960KB QQ RS02 18s
    clips), and payloads lacking valid audio magic bytes.
    """
    empty_meta: dict[str, Any] = {"total_bytes": 0, "codec": "", "content_type": "", "status": 0}
    if is_trial_or_invalid_stream_url(url):
        return False, empty_meta

    budget = max(0.2, float(timeout)) if isinstance(timeout, (int, float)) and math.isfinite(timeout) else LIVE_CLUSTER_TIMEOUT_S
    deadline = time.monotonic() + budget
    current_url = url.strip()

    base_headers: dict[str, str] = {"User-Agent": _UA}
    if isinstance(headers, dict):
        for k, v in headers.items():
            if isinstance(k, str) and isinstance(v, str) and k.strip():
                base_headers[k.strip()] = v.strip()
    base_headers["Range"] = f"bytes=0-{_RANGE_PROBE_BYTES - 1}"

    for _hop in range(_MAX_REDIRECTS + 1):
        rem = deadline - time.monotonic()
        if rem <= 0.05:
            return False, empty_meta
        req = Request(current_url, headers=dict(base_headers), method="GET")
        try:
            resp = _open_request(req, timeout=rem, proxy=proxy)
        except HTTPError as err:
            status = int(getattr(err, "code", 0) or 0)
            ct = _header_get(getattr(err, "headers", None), "Content-Type")
            if status in (301, 302, 303, 307, 308):
                loc = _header_get(getattr(err, "headers", None), "Location")
                if not loc:
                    return False, {"total_bytes": 0, "codec": "", "content_type": ct, "status": status}
                next_url = urljoin(current_url, loc)
                if is_trial_or_invalid_stream_url(next_url):
                    return False, {"total_bytes": 0, "codec": "", "content_type": ct, "status": status}
                current_url = next_url
                continue
            return False, {"total_bytes": 0, "codec": "", "content_type": ct, "status": status}
        except (TimeoutError, URLError, OSError, ssl.SSLError, ValueError):
            return False, empty_meta

        try:
            status = int(getattr(resp, "status", getattr(resp, "code", 200)) or 200)
            resp_headers = getattr(resp, "headers", None)
            ct = _header_get(resp_headers, "Content-Type")
            if status in (301, 302, 303, 307, 308):
                loc = _header_get(resp_headers, "Location")
                if not loc:
                    return False, {"total_bytes": 0, "codec": "", "content_type": ct, "status": status}
                next_url = urljoin(current_url, loc)
                if is_trial_or_invalid_stream_url(next_url):
                    return False, {"total_bytes": 0, "codec": "", "content_type": ct, "status": status}
                current_url = next_url
                continue

            head = resp.read(_RANGE_PROBE_BYTES)
        except (TimeoutError, URLError, OSError, ssl.SSLError, ValueError):
            return False, empty_meta
        finally:
            try:
                resp.close()
            except Exception:
                pass

        if status not in (200, 206):
            return False, {"total_bytes": 0, "codec": "", "content_type": ct, "status": status}

        cr_total, is_fixed = _parse_content_range_total(_header_get(resp_headers, "Content-Range"))
        total_bytes = cr_total
        if not is_fixed:
            cl_raw = _header_get(resp_headers, "Content-Length")
            if cl_raw.isdigit():
                cl_int = int(cl_raw)
                if status == 200:
                    total_bytes = cl_int
                    is_fixed = True
                elif status == 206 and cl_int > _RANGE_PROBE_BYTES:
                    total_bytes = cl_int
                    is_fixed = True

        codec = _detect_audio_magic(head, ct)
        meta = {
            "total_bytes": int(total_bytes),
            "codec": codec,
            "content_type": ct,
            "status": status,
        }
        if not codec:
            return False, meta
        if is_fixed and int(min_bytes) > 0 and total_bytes < int(min_bytes):
            return False, meta
        return True, meta

    return False, empty_meta


# ---------------------------------------------------------------------------
# Fuzzy title + artist verification
# ---------------------------------------------------------------------------


def _norm_text(text: str) -> str:
    return _NON_WORD_RE.sub("", unicodedata.normalize("NFKC", str(text or "")).casefold())


def _strip_title_decorations(text: str) -> str:
    cleaned = unicodedata.normalize("NFKC", str(text or "")).strip()
    cleaned = _BRACKET_RE.sub(" ", cleaned)
    cleaned = _TRAILING_EDITION_RE.sub("", cleaned)
    return " ".join(cleaned.split()).strip()


def _has_unwanted_variant(query_title: str, cand_title: str) -> bool:
    q_low = unicodedata.normalize("NFKC", str(query_title or "")).casefold()
    c_low = unicodedata.normalize("NFKC", str(cand_title or "")).casefold()
    for token in _UNWANTED_CJK_VARIANTS:
        if token in c_low and token not in q_low:
            return True
    for match in _UNWANTED_ASCII_VARIANT_RE.finditer(c_low):
        word = re.sub(r"[^a-z0-9]+", "", match.group(0))
        if word and word not in q_low:
            return True
    # Reject parenthetical/dash "(Live)" or "- Live" unless query asks for live
    if "live" not in q_low and "现场" not in q_low:
        if re.search(r"[\(\[（【-]\s*live\b", c_low):
            return True
    return False


def _artist_tokens(value: str | Sequence[Any]) -> list[str]:
    parts: list[str] = []
    if isinstance(value, str):
        raw_items = [value]
    elif isinstance(value, (list, tuple, set)):
        raw_items = []
        for item in value:
            if isinstance(item, dict):
                name = item.get("name")
                if isinstance(name, str) and name.strip():
                    raw_items.append(name)
            elif isinstance(item, str) and item.strip():
                raw_items.append(item)
    else:
        return []

    for raw in raw_items:
        norm_raw = unicodedata.normalize("NFKC", raw).strip()
        if not norm_raw:
            continue
        # Extract any bracketed alias (e.g. "周杰伦 (Jay Chou)") as an additional token
        for alias in _BRACKET_INNER_RE.findall(norm_raw):
            for sub in _ARTIST_SPLIT_RE.split(alias):
                tok = _norm_text(sub)
                if tok:
                    parts.append(tok)
        main = _BRACKET_RE.sub(" ", norm_raw)
        for sub in _ARTIST_SPLIT_RE.split(main):
            tok = _norm_text(sub)
            if tok:
                parts.append(tok)
    return list(dict.fromkeys(parts))


def _is_title_artist_match(
    query_title: str,
    query_artist: str,
    cand_title: str,
    cand_artist: str | Sequence[Any],
) -> bool:
    """Return True when candidate song title & artist genuinely match the query."""
    q_full = _norm_text(query_title)
    c_full = _norm_text(cand_title)
    if not q_full or not c_full:
        return False
    if _has_unwanted_variant(query_title, cand_title):
        return False

    q_core = _norm_text(_strip_title_decorations(query_title)) or q_full
    c_core = _norm_text(_strip_title_decorations(cand_title)) or c_full

    title_ok = False
    if q_full == c_full or q_core == c_core or q_full == c_core or q_core == c_full:
        title_ok = True
    else:
        shorter = min(len(q_core), len(c_core))
        longer = max(len(q_core), len(c_core))
        if shorter >= 2 and (q_core in c_core or c_core in q_core) and (shorter / longer) >= 0.65:
            title_ok = True
        elif shorter >= 3 and SequenceMatcher(None, q_core, c_core).ratio() >= 0.78:
            title_ok = True

    if not title_ok:
        return False

    q_artists = _artist_tokens(query_artist)
    if not q_artists:
        return True
    c_artists = _artist_tokens(cand_artist)
    if not c_artists:
        return False

    for qt in q_artists:
        for ct in c_artists:
            if qt == ct:
                return True
            shorter = min(len(qt), len(ct))
            longer = max(len(qt), len(ct))
            if shorter >= 2 and (qt in ct or ct in qt) and (shorter / longer) >= 0.5:
                return True
            if shorter >= 4 and SequenceMatcher(None, qt, ct).ratio() >= 0.80:
                return True
    return False


# ---------------------------------------------------------------------------
# Internal HTTP helpers
# ---------------------------------------------------------------------------


def _is_numeric_wy_id(rid: str) -> bool:
    raw = str(rid or "").strip()
    if not raw or not raw.isascii() or not raw.isdigit() or len(raw) > 18:
        return False
    val = int(raw)
    return 1 <= val <= (2**53 - 1)


def _fetch_json_bounded(
    url: str,
    *,
    timeout: float,
    proxy: str | None = None,
    headers: dict[str, str] | None = None,
    opener=None,
) -> tuple[int, Any]:
    """Fetch bounded JSON returning ``(status, parsed_json_or_none)``; raises on network/timeout."""
    req_headers = {"User-Agent": _UA, "Accept": "application/json, text/plain, */*"}
    if headers:
        req_headers.update(headers)
    req = Request(url, headers=req_headers, method="GET")
    try:
        resp = _open_request(req, timeout=timeout, proxy=proxy, opener=opener)
    except HTTPError as err:
        raw = b""
        try:
            raw = err.read(min(65536, _MAX_JSON_BYTES))
        except OSError:
            pass
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw else None
        except ValueError:
            parsed = None
        return int(getattr(err, "code", 0) or 0), parsed
    try:
        status = int(getattr(resp, "status", getattr(resp, "code", 200)) or 200)
        raw = resp.read(_MAX_JSON_BYTES + 1)
    finally:
        try:
            resp.close()
        except Exception:
            pass
    if not raw or len(raw) > _MAX_JSON_BYTES:
        return status, None
    try:
        return status, json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeError):
        return status, None


def _is_outage_status(status: int) -> bool:
    return status in (403, 429) or status >= 500


def _quality_and_badge_for_stream(
    codec: str,
    requested_level: str,
    total_bytes: int,
    *,
    is_kuwo_flac: bool = False,
) -> tuple[str, str]:
    c = str(codec or "").strip().lower()
    lvl = str(requested_level or "").strip().lower()
    if c in _LOSSLESS_CODECS:
        if c in ("dsf", "dff", "dsd"):
            return "dsd_master", f"DSD 母带 · {c.upper()}"
        if lvl == "jymaster":
            return "jymaster", "臻品母带 · FLAC" if c == "flac" else f"臻品母带 · {c.upper()}"
        if lvl == "hires" and not is_kuwo_flac:
            return "hires", "Hi-Res · FLAC" if c == "flac" else f"Hi-Res · {c.upper()}"
        return "lossless", "无损 FLAC" if c == "flac" else f"无损 {c.upper()}"
    if lvl == "exhigh" or total_bytes >= 6_000_000:
        return "exhigh", "高品 320k" if c == "mp3" else f"高品 · {c.upper()}"
    return "standard", "标准 128k" if c == "mp3" else f"标准 · {c.upper()}"


def _stream_rank(result: dict[str, Any] | None) -> tuple[int, int, int]:
    if not isinstance(result, dict):
        return (-1, -1, -1)
    codec = str(result.get("codec") or "").strip().lower()
    qual = str(result.get("actual_quality") or "").strip().lower()
    is_lossless = 1 if codec in _LOSSLESS_CODECS else 0
    size = int(result.get("total_bytes") or 0)
    return (is_lossless, _QUALITY_RANK.get(qual, 0), size)


# ---------------------------------------------------------------------------
# Cluster A: BileizhenNeteaseCluster
# ---------------------------------------------------------------------------


class BileizhenNeteaseCluster:
    """NetEase ``jymaster``/``hires``/``lossless``/``exhigh`` FLAC cluster via ``api.bileizhen.top``."""

    cluster_name = "bileizhen"

    def __init__(
        self,
        *,
        timeout: float = LIVE_CLUSTER_TIMEOUT_S,
        cooldown_s: float = LIVE_CLUSTER_COOLDOWN_S,
        opener=None,
    ) -> None:
        self.timeout = max(0.2, float(timeout))
        self.cooldown_s = max(1.0, float(cooldown_s))
        self._opener = opener

    @staticmethod
    def _level_ladder(quality: str) -> tuple[str, ...]:
        q = str(quality or "hires").strip().lower()
        if q in ("dsd_master", "jymaster", "master", "hires"):
            return ("jymaster", "hires", "lossless", "exhigh")
        if q == "lossless":
            return ("lossless", "hires", "exhigh")
        return ("exhigh", "lossless")

    def find_netease_id(
        self,
        title: str,
        artist: str = "",
        *,
        proxy: str | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> tuple[str, str]:
        """Resolve a matching NetEase numeric song ID and cover URL via fast NetEase search."""
        query = " ".join(part for part in (str(title or "").strip(), str(artist or "").strip()) if part).strip()[:200]
        if not query or _is_cancelled(stop):
            return "", ""

        endpoints = (
            NETEASE_CLOUDSEARCH_ENDPOINT + "?" + urlencode({"s": query, "type": 1, "offset": 0, "limit": 5}),
            NETEASE_SEARCH_WEB_ENDPOINT + "?" + urlencode({"s": query, "type": 1, "limit": 5}),
            NETEASE_SUGGEST_WEB_ENDPOINT + "?" + urlencode({"s": query}),
        )
        wy_headers = {"Referer": "https://music.163.com/"}

        for url in endpoints:
            if _is_cancelled(stop):
                return "", ""
            try:
                status, payload = _fetch_json_bounded(
                    url,
                    timeout=self.timeout,
                    proxy=proxy,
                    headers=wy_headers,
                    opener=self._opener,
                )
            except (TimeoutError, URLError, OSError, ssl.SSLError):
                continue
            if status != 200 or not isinstance(payload, dict):
                continue
            result = payload.get("result")
            if not isinstance(result, dict):
                # Encrypted hex string from search/get/web falls through to next endpoint
                continue
            songs = result.get("songs")
            if not isinstance(songs, list):
                continue
            for song in songs[:10]:
                if not isinstance(song, dict):
                    continue
                sid = song.get("id")
                sid_str = str(sid).strip() if isinstance(sid, (int, str)) and not isinstance(sid, bool) else ""
                if not _is_numeric_wy_id(sid_str):
                    continue
                cand_title = str(song.get("name") or "").strip()
                cand_artists = song.get("ar") if isinstance(song.get("ar"), list) else song.get("artists")
                if not _is_title_artist_match(title, artist, cand_title, cand_artists or ""):
                    continue
                album = song.get("al") if isinstance(song.get("al"), dict) else song.get("album")
                pic_raw = album.get("picUrl") if isinstance(album, dict) else ""
                return sid_str, _safe_cover_url(pic_raw)
        return "", ""

    def _query_level_url(
        self,
        wy_id: str,
        level: str,
        *,
        proxy: str | None = None,
    ) -> tuple[str, str, bool]:
        """Query one Bileizhen quality level.

        Returns ``(candidate_url, cover_url, is_outage)``.
        """
        url = BILEIZHEN_NETEASE_ENDPOINT + "?" + urlencode({"id": wy_id, "level": level})
        req = Request(url, headers={"User-Agent": _UA, "Accept": "*/*"}, method="GET")
        try:
            resp = _open_request(req, timeout=self.timeout, proxy=proxy, opener=self._opener)
        except HTTPError as err:
            status = int(getattr(err, "code", 0) or 0)
            if status in (301, 302, 303, 307, 308):
                loc = _header_get(getattr(err, "headers", None), "Location")
                if loc:
                    return urljoin(url, loc), "", False
                return "", "", False
            if _is_outage_status(status):
                return "", "", True
            return "", "", False
        except (TimeoutError, URLError, OSError, ssl.SSLError):
            return "", "", True

        try:
            status = int(getattr(resp, "status", getattr(resp, "code", 200)) or 200)
            resp_headers = getattr(resp, "headers", None)
            if status in (301, 302, 303, 307, 308):
                loc = _header_get(resp_headers, "Location")
                return (urljoin(url, loc), "", False) if loc else ("", "", False)
            if _is_outage_status(status):
                return "", "", True
            if status != 200:
                return "", "", False
            ct = _header_get(resp_headers, "Content-Type").lower()
            head = resp.read(_RANGE_PROBE_BYTES)
            final_url = str(getattr(resp, "url", "") or "").strip()
            if _detect_audio_magic(head, ct):
                return (final_url or url), "", False
            # Small JSON response only; never buffer 64KB of raw audio bytes on direct streams.
            if not ct.startswith("audio/"):
                rest = resp.read(16384)
                if rest:
                    head += rest
        except (TimeoutError, URLError, OSError, ssl.SSLError):
            return "", "", True
        finally:
            try:
                resp.close()
            except Exception:
                pass

        try:
            payload = json.loads(head.decode("utf-8-sig"))
        except (ValueError, UnicodeError):
            return "", "", False
        if not isinstance(payload, dict):
            return "", "", False

        cand_url = ""
        cover_url = ""
        data = payload.get("data")
        if isinstance(payload.get("url"), str):
            cand_url = payload["url"].strip()
            cover_url = _safe_cover_url(payload.get("pic") or payload.get("picUrl") or payload.get("cover"))
        elif isinstance(data, dict):
            cand_url = str(data.get("url") or "").strip()
            cover_url = _safe_cover_url(data.get("pic") or data.get("picUrl") or data.get("cover"))
        elif isinstance(data, list) and data and isinstance(data[0], dict):
            cand_url = str(data[0].get("url") or "").strip()
            cover_url = _safe_cover_url(data[0].get("pic") or data[0].get("picUrl") or data[0].get("cover"))
        return cand_url, cover_url, False

    def resolve(
        self,
        title: str,
        artist: str = "",
        *,
        source: str = "",
        rid: str = "",
        quality: str = "hires",
        proxy: str | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> dict[str, Any] | None:
        """Resolve and verify a full-track lossless/high-bitrate stream via Bileizhen."""
        if _is_cancelled(stop) or is_live_cluster_tripped(self.cluster_name):
            return None

        src_low = str(source or "").strip().lower()
        wy_id = ""
        cover_url = ""
        if src_low in ("", "wy", "netease", "qing_wy") and _is_numeric_wy_id(rid):
            wy_id = str(rid).strip()
        else:
            wy_id, cover_url = self.find_netease_id(title, artist, proxy=proxy, stop=stop)
        if not wy_id or _is_cancelled(stop):
            return None

        stream_headers = {"User-Agent": _UA}
        for level in self._level_ladder(quality):
            if _is_cancelled(stop) or is_live_cluster_tripped(self.cluster_name):
                return None
            cand_url, resp_cover, is_outage = self._query_level_url(wy_id, level, proxy=proxy)
            if is_outage:
                trip_live_cluster(self.cluster_name, cooldown_s=self.cooldown_s)
                return None
            if not cand_url or is_trial_or_invalid_stream_url(cand_url):
                continue
            ok, meta = verify_full_audio_stream(
                cand_url,
                headers=stream_headers,
                proxy=proxy,
                min_bytes=MIN_FULL_TRACK_BYTES,
                timeout=self.timeout,
            )
            if not ok:
                continue
            actual_quality, badge_text = _quality_and_badge_for_stream(
                meta["codec"],
                level,
                meta["total_bytes"],
            )
            return {
                "url": cand_url,
                "codec": meta["codec"],
                "actual_quality": actual_quality,
                "badge_text": badge_text,
                "source": "wy",
                "source_label": "网易云 · 避雷针无损",
                "cover_url": resp_cover or cover_url,
                "headers": dict(stream_headers),
                "total_bytes": int(meta["total_bytes"]),
            }
        return None


# ---------------------------------------------------------------------------
# Cluster B: OiapiLosslessCluster (Kuwo FLAC + Music_163 full-track)
# ---------------------------------------------------------------------------


class OiapiLosslessCluster:
    """OiAPI dual resolver: Kuwo signed FLAC + 800x800 cover and NetEase ``Music_163``."""

    kuwo_cluster_name = "oiapi_kuwo"
    netease_cluster_name = "oiapi_netease"

    def __init__(
        self,
        *,
        timeout: float = LIVE_CLUSTER_TIMEOUT_S,
        cooldown_s: float = LIVE_CLUSTER_COOLDOWN_S,
        opener=None,
    ) -> None:
        self.timeout = max(0.2, float(timeout))
        self.cooldown_s = max(1.0, float(cooldown_s))
        self._opener = opener

    def resolve_kuwo(
        self,
        title: str,
        artist: str = "",
        *,
        quality: str = "hires",
        proxy: str | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> dict[str, Any] | None:
        """Resolve Kuwo FLAC/high-bitrate via ``oiapi.net/api/Kuwo`` (``br=1``, fallback ``br=2``)."""
        if _is_cancelled(stop) or is_live_cluster_tripped(self.kuwo_cluster_name):
            return None
        query = " ".join(part for part in (str(title or "").strip(), str(artist or "").strip()) if part).strip()[:200]
        if not query:
            return None

        stream_headers = {"User-Agent": _UA}
        for br_idx in (1, 2):
            if _is_cancelled(stop) or is_live_cluster_tripped(self.kuwo_cluster_name):
                return None
            url = OIAPI_KUWO_ENDPOINT + "?" + urlencode({"msg": query, "n": 1, "br": br_idx})
            try:
                status, payload = _fetch_json_bounded(
                    url,
                    timeout=self.timeout,
                    proxy=proxy,
                    opener=self._opener,
                )
            except (TimeoutError, URLError, OSError, ssl.SSLError):
                trip_live_cluster(self.kuwo_cluster_name, cooldown_s=self.cooldown_s)
                return None
            if _is_outage_status(status):
                trip_live_cluster(self.kuwo_cluster_name, cooldown_s=self.cooldown_s)
                return None
            if status != 200 or not isinstance(payload, dict):
                continue

            data = payload.get("data")
            if isinstance(data, list) and data and isinstance(data[0], dict):
                data = data[0]
            if not isinstance(data, dict):
                continue

            cand_title = str(data.get("song") or data.get("name") or data.get("title") or "").strip()
            cand_artist = str(data.get("singer") or data.get("artist") or "").strip()
            if not _is_title_artist_match(title, artist, cand_title, cand_artist):
                # Same n=1 index at br=2 returns the same wrong song; reject immediately
                return None

            cand_url = str(data.get("url") or "").strip()
            if not cand_url or is_trial_or_invalid_stream_url(cand_url):
                continue

            ok, meta = verify_full_audio_stream(
                cand_url,
                headers=stream_headers,
                proxy=proxy,
                min_bytes=MIN_FULL_TRACK_BYTES,
                timeout=self.timeout,
            )
            if not ok:
                continue

            cover_url = _safe_cover_url(data.get("picture") or data.get("pic") or data.get("cover"))
            actual_quality, badge_text = _quality_and_badge_for_stream(
                meta["codec"],
                quality,
                meta["total_bytes"],
                is_kuwo_flac=True,
            )
            return {
                "url": cand_url,
                "codec": meta["codec"],
                "actual_quality": actual_quality,
                "badge_text": badge_text,
                "source": "kw",
                "source_label": "酷我 · OiAPI无损",
                "cover_url": cover_url,
                "headers": dict(stream_headers),
                "total_bytes": int(meta["total_bytes"]),
            }
        return None

    def resolve_netease(
        self,
        title: str,
        artist: str = "",
        *,
        source: str = "",
        rid: str = "",
        quality: str = "hires",
        proxy: str | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> dict[str, Any] | None:
        """Resolve full-track NetEase audio via ``oiapi.net/api/Music_163`` (rejects 481KB previews)."""
        if _is_cancelled(stop) or is_live_cluster_tripped(self.netease_cluster_name):
            return None

        src_low = str(source or "").strip().lower()
        by_id = src_low in ("", "wy", "netease", "qing_wy") and _is_numeric_wy_id(rid)
        if by_id:
            url = OIAPI_NETEASE_ENDPOINT + "?" + urlencode({"id": str(rid).strip()})
        else:
            query = " ".join(part for part in (str(title or "").strip(), str(artist or "").strip()) if part).strip()[:200]
            if not query:
                return None
            # Include both ``name`` (live oiapi requirement) and ``msg`` (legacy/mock compatibility)
            url = OIAPI_NETEASE_ENDPOINT + "?" + urlencode({"name": query, "msg": query, "n": 1})

        try:
            status, payload = _fetch_json_bounded(
                url,
                timeout=self.timeout,
                proxy=proxy,
                opener=self._opener,
            )
        except (TimeoutError, URLError, OSError, ssl.SSLError):
            trip_live_cluster(self.netease_cluster_name, cooldown_s=self.cooldown_s)
            return None
        if _is_outage_status(status):
            trip_live_cluster(self.netease_cluster_name, cooldown_s=self.cooldown_s)
            return None
        if status != 200 or not isinstance(payload, dict):
            return None

        data = payload.get("data")
        rows: list[dict[str, Any]] = []
        if isinstance(data, dict):
            if isinstance(data.get("items"), list):
                rows = [r for r in data["items"] if isinstance(r, dict)]
            elif data.get("url") or data.get("name"):
                rows = [data]
        elif isinstance(data, list):
            rows = [r for r in data if isinstance(r, dict)]

        stream_headers = {"User-Agent": _UA}
        for row in rows[:3]:
            if _is_cancelled(stop):
                return None
            cand_title = str(row.get("name") or row.get("song") or row.get("title") or "").strip()
            cand_artists = row.get("singers") if isinstance(row.get("singers"), list) else (
                row.get("singer") or row.get("artist") or ""
            )
            if not by_id or (str(title or "").strip() and cand_title):
                if not _is_title_artist_match(title, artist, cand_title, cand_artists):
                    continue
            cand_url = str(row.get("url") or "").strip()
            if not cand_url or is_trial_or_invalid_stream_url(cand_url):
                continue
            ok, meta = verify_full_audio_stream(
                cand_url,
                headers=stream_headers,
                proxy=proxy,
                min_bytes=MIN_FULL_TRACK_BYTES,
                timeout=self.timeout,
            )
            if not ok:
                continue
            cover_url = _safe_cover_url(row.get("picurl") or row.get("pic") or row.get("picture") or row.get("cover"))
            actual_quality, badge_text = _quality_and_badge_for_stream(
                meta["codec"],
                quality,
                meta["total_bytes"],
            )
            return {
                "url": cand_url,
                "codec": meta["codec"],
                "actual_quality": actual_quality,
                "badge_text": badge_text,
                "source": "wy",
                "source_label": "网易云 · OiAPI",
                "cover_url": cover_url,
                "headers": dict(stream_headers),
                "total_bytes": int(meta["total_bytes"]),
            }
        return None

    def resolve(
        self,
        title: str,
        artist: str = "",
        *,
        source: str = "",
        rid: str = "",
        quality: str = "hires",
        proxy: str | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> dict[str, Any] | None:
        """Resolve via Kuwo lossless first, then Music_163 full-track fallback."""
        kuwo_res = self.resolve_kuwo(title, artist, quality=quality, proxy=proxy, stop=stop)
        if kuwo_res is not None and _stream_rank(kuwo_res)[0] == 1:
            return kuwo_res
        ne_res = self.resolve_netease(
            title,
            artist,
            source=source,
            rid=rid,
            quality=quality,
            proxy=proxy,
            stop=stop,
        )
        if kuwo_res is None:
            return ne_res
        if ne_res is None:
            return kuwo_res
        return kuwo_res if _stream_rank(kuwo_res) >= _stream_rank(ne_res) else ne_res


# ---------------------------------------------------------------------------
# Concurrent lossless-first live cluster racer
# ---------------------------------------------------------------------------


def resolve_via_live_lossless_clusters(
    title: str,
    artist: str = "",
    *,
    source: str = "",
    rid: str = "",
    quality: str = "hires",
    proxy: str | None = None,
    stop: Callable[[], bool] | None = None,
) -> dict[str, Any] | None:
    """Race live-verified lossless audio clusters and return the best full-length stream.

    Races :class:`BileizhenNeteaseCluster` and :class:`OiapiLosslessCluster` (Kuwo FLAC
    + Music_163) concurrently under bounded 2.5s per-request timeouts and circuit breakers.
    Every returned candidate is verified via :func:`verify_full_audio_stream`
    (``>= MIN_FULL_TRACK_BYTES`` and valid binary audio magic).
    """
    clean_title = str(title or "").strip()
    clean_artist = str(artist or "").strip()
    if not clean_title and not _is_numeric_wy_id(rid):
        return None
    if _is_cancelled(stop):
        return None

    bileizhen = BileizhenNeteaseCluster()
    oiapi = OiapiLosslessCluster()
    want_hires = str(quality or "hires").strip().lower() in ("dsd_master", "jymaster", "master", "hires")

    cancel_ev = threading.Event()

    def _worker_stop() -> bool:
        return cancel_ev.is_set() or _is_cancelled(stop)

    tasks: list[tuple[str, Callable[[], dict[str, Any] | None]]] = []
    if not is_live_cluster_tripped(bileizhen.cluster_name):
        tasks.append(
            (
                "bileizhen",
                lambda: bileizhen.resolve(
                    clean_title,
                    clean_artist,
                    source=source,
                    rid=rid,
                    quality=quality,
                    proxy=proxy,
                    stop=_worker_stop,
                ),
            )
        )
    if clean_title and not is_live_cluster_tripped(oiapi.kuwo_cluster_name):
        tasks.append(
            (
                "oiapi_kuwo",
                lambda: oiapi.resolve_kuwo(
                    clean_title,
                    clean_artist,
                    quality=quality,
                    proxy=proxy,
                    stop=_worker_stop,
                ),
            )
        )
    if not is_live_cluster_tripped(oiapi.netease_cluster_name):
        tasks.append(
            (
                "oiapi_netease",
                lambda: oiapi.resolve_netease(
                    clean_title,
                    clean_artist,
                    source=source,
                    rid=rid,
                    quality=quality,
                    proxy=proxy,
                    stop=_worker_stop,
                ),
            )
        )

    if not tasks:
        return None

    if len(tasks) == 1:
        try:
            res = tasks[0][1]()
        except Exception:
            return None
        return None if _is_cancelled(stop) else res

    best_lossless: dict[str, Any] | None = None
    best_lossy: dict[str, Any] | None = None
    deadline = time.monotonic() + _RACE_WALL_BUDGET_S
    hires_grace_deadline: float | None = None

    pool = ThreadPoolExecutor(max_workers=len(tasks), thread_name_prefix="cozone-live-cluster")
    pending: dict[Any, str] = {}
    try:
        for name, fn in tasks:
            pending[pool.submit(fn)] = name

        while pending:
            now = time.monotonic()
            if now >= deadline or _is_cancelled(stop):
                cancel_ev.set()
                break
            if hires_grace_deadline is not None and now >= hires_grace_deadline:
                cancel_ev.set()
                break

            wait_s = deadline - now
            if hires_grace_deadline is not None:
                wait_s = min(wait_s, max(0.01, hires_grace_deadline - now))
            if stop is not None:
                wait_s = min(wait_s, 0.05)

            done, _still = wait(set(pending.keys()), timeout=max(0.005, wait_s), return_when=FIRST_COMPLETED)
            if not done:
                continue

            for fut in done:
                pending.pop(fut, None)
                try:
                    res = fut.result()
                except Exception:
                    continue
                if not isinstance(res, dict) or not res.get("url"):
                    continue
                rank = _stream_rank(res)
                if rank[0] == 1:
                    if best_lossless is None or rank > _stream_rank(best_lossless):
                        best_lossless = res
                else:
                    if best_lossy is None or rank > _stream_rank(best_lossy):
                        best_lossy = res

            if best_lossless is not None:
                best_tier_rank = _stream_rank(best_lossless)[1]
                bileizhen_still_running = "bileizhen" in pending.values()
                # Immediate return on Hi-Res/Master FLAC, or when not waiting for Hi-Res upgrade
                if best_tier_rank >= _QUALITY_RANK["hires"] or not want_hires or not bileizhen_still_running:
                    cancel_ev.set()
                    break
                if hires_grace_deadline is None:
                    hires_grace_deadline = time.monotonic() + _HIRES_UPGRADE_GRACE_S
    finally:
        cancel_ev.set()
        for fut in pending:
            fut.cancel()
        pool.shutdown(wait=False, cancel_futures=True)

    if _is_cancelled(stop):
        return None
    return best_lossless if best_lossless is not None else best_lossy


__all__ = [
    "BILEIZHEN_NETEASE_ENDPOINT",
    "BileizhenNeteaseCluster",
    "LIVE_CLUSTER_COOLDOWN_S",
    "LIVE_CLUSTER_TIMEOUT_S",
    "MIN_FULL_TRACK_BYTES",
    "OIAPI_KUWO_ENDPOINT",
    "OIAPI_NETEASE_ENDPOINT",
    "OiapiLosslessCluster",
    "_is_title_artist_match",
    "is_live_cluster_tripped",
    "is_trial_or_invalid_stream_url",
    "reset_live_cluster_breakers",
    "resolve_via_live_lossless_clusters",
    "trip_live_cluster",
    "verify_full_audio_stream",
]
