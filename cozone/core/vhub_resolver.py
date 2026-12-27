"""Two-tier ad-free stream resolver and catalog loader for 聚合视频 (vhub).

Tier 1 (static, Lite-safe, off-thread via ``FnWorker``):
  * Dean Edwards ``eval(function(p,a,c,k,e,d)...)`` base-2..62 JS unpacker
  * ``player_aaaa`` / ``__NEXT_DATA__`` / ``strencode`` / JS stream variables
  * HTML ``<video>`` / ``<source>`` / ``<track>`` parser via stdlib ``html.parser``
  * Ad/popup domain rejection & SSRF/compliance URL validation

Tier 2 (Full build only, lazy dynamic ``PySide6.QtWebEngineCore`` import):
  * Hidden muted ``QWebEnginePage`` on the shared profile (zero visible window)
  * ``createWindow`` -> ``None`` (blocks all popups) + per-page ad/forbidden
    request interceptor (``info.block(True)``)
  * Captures the first genuine ``.m3u8`` / ``.mp4`` stream + headers and
    immediately tears down the hidden page (``about:blank`` + ``deleteLater``)
  * Emits ``challenge_required(request_id, url, kind)`` if a Cloudflare or
    age-gate interstitial persists (~6 s)

Zero top-level ``PySide6.QtWebEngine*`` imports so Lite builds stay 100% clean.
"""
from __future__ import annotations

import base64
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace
from html import unescape as html_unescape
from html.parser import HTMLParser
import json
import logging
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any
from urllib.parse import unquote, urlsplit
import warnings
import weakref

from PySide6.QtCore import QDateTime, QObject, SIGNAL, Qt, QTimer, QUrl, Signal

from .vhub_models import (
    DEFAULT_DESKTOP_UA,
    DEFAULT_HTTP_TIMEOUT,
    FORBIDDEN_HOST_SUFFIXES,
    FORBIDDEN_SITE_TOKENS,
    VHUB_HTTP_POOL_CONNECTIONS,
    VHUB_HTTP_POOL_MAXSIZE,
    VhubCatalogPage,
    VhubChallengeError,
    VhubSiteAdapter,
    VhubStreamCandidate,
    VhubStreamResult,
    VhubSubtitleTrack,
    VhubVideoItem,
    _ensure_maccms_adapter_xml_compatible,
    check_vhub_host_compliance,
    detect_challenge_kind,
    ensure_vhub_session_pool,
    expand_vhub_host_variants,
    extract_av_code,
    filter_compliant_catalog_page,
    get_vhub_http_session,
    is_direct_media_url,
    is_hls_url,
    is_maccms_xml_text,
    normalize_relative_url,
    normalize_vhub_host,
    parse_maccms_payload_dict,
    parse_maccms_xml_payload,
    validate_vhub_url,
    vhub_http_get,
)

logger = logging.getLogger(__name__)

_VARIANT_MARKER = "cozone_variant.txt"
_BASE62_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
RESOLVER_HTTP_POOL_CONNECTIONS: int = VHUB_HTTP_POOL_CONNECTIONS
RESOLVER_HTTP_POOL_MAXSIZE: int = VHUB_HTTP_POOL_MAXSIZE


def get_vhub_resolver_session() -> Any:
    """Return the thread-local pooled ``requests.Session`` for stream and segment probes.

    Ensures ``HTTPAdapter(pool_connections=96, pool_maxsize=96)`` is mounted on both
    ``http://`` and ``https://`` to prevent TLS connection pool churn.
    """
    return ensure_vhub_session_pool(
        get_vhub_http_session(),
        pool_connections=RESOLVER_HTTP_POOL_CONNECTIONS,
        pool_maxsize=RESOLVER_HTTP_POOL_MAXSIZE,
    )

#: Shared blocklist of ad, gambling, tracker, and popup domains.
AD_AND_POPUP_DOMAIN_BLOCKLIST: tuple[str, ...] = (
    "googletagmanager.com",
    "google-analytics.com",
    "doubleclick.net",
    "googlesyndication.com",
    "googleadservices.com",
    "exoclick.com",
    "exosrv.com",
    "realsrv.com",
    "magsrv.com",
    "pemsrv.com",
    "mndsrv.com",
    "juicyads.com",
    "trafficjunky.net",
    "trafficjunky.com",
    "tsyndicate.com",
    "popads.net",
    "popcash.net",
    "adsterra.com",
    "effectivegatecpm.com",
    "highperformanceformat.com",
    "profitableratecpm.com",
    "myavlive.com",
    "stripchat.com",
    "chaturbate.com",
    "bongacams.com",
    "cam4.com",
    "livejasmin.com",
    "gajukogyxywahu.com",
    "clickadu.com",
    "propellerads.com",
    "hilltopads.net",
    "hilltopads.com",
    "adspyglass.com",
    "a-ads.com",
    "adskeeper.com",
    "mgid.com",
    "taboola.com",
    "outbrain.com",
    "histats.com",
    "statcounter.com",
    "mc.yandex.ru",
    "bet365.com",
    "1xbet.com",
    "onclkds.com",
    "acscdn.com",
    "dtscout.com",
    "bidgear.com",
    "adtng.com",
    "trwl1.com",
)

_AD_HOST_TOKENS: tuple[str, ...] = (
    "adsterra",
    "stripchat",
    "chaturbate",
    "clickadu",
    "propellerads",
    "hilltopads",
    "exoclick",
    "juicyads",
    "trafficjunky",
    "popads",
    "popcash",
    "tsyndicate",
    "myavlive",
    "bongacams",
)

_NON_MEDIA_EXT_RE = re.compile(
    r"\.(?:jpe?g|png|gif|webp|avif|svg|ico|css|m?js|woff2?|ttf|eot|html?|php\b|json|xml|txt)$",
    re.IGNORECASE,
)
_PREVIEW_HINT_RE = re.compile(
    r"(?:(?:^|[/_\-.])(?:preview|trailer|sample|teaser|freepv)(?:[/_\-.]|$)|preview\.mp4)",
    re.IGNORECASE,
)
_EVAL_PACKER_START_RE = re.compile(
    r"eval\s*\(\s*function\s*\(\s*p\s*,\s*a\s*,\s*c\s*,\s*k\s*,\s*e\s*,\s*[a-zA-Z_$]\w*\s*\)",
    re.DOTALL,
)
_RETURN_P_RE = re.compile(r"return\s+p\s*\}\s*\(")
_WORD_RE = re.compile(r"\b\w+\b")

_PLAYER_AAAA_RE = re.compile(
    r"(?:var\s+)?(?:player_aaaa|player_data)\s*=\s*(\{.*?\})\s*(?:;|</script>)",
    re.DOTALL | re.IGNORECASE,
)
_NEXT_DATA_RE = re.compile(
    r"""<script[^>]+id=["']__NEXT_DATA__["'][^>]*>(.*?)</script>""",
    re.DOTALL | re.IGNORECASE,
)
_STRENCODE2_RE = re.compile(
    r"""strencode2\s*\(\s*(['"])(.*?)\1\s*\)""",
    re.DOTALL | re.IGNORECASE,
)
_STRENCODE_RE = re.compile(
    r"""strencode\s*\(\s*(['"])([^'"]+)\1\s*,\s*(['"])([^'"]*)\3""",
    re.DOTALL | re.IGNORECASE,
)
_JS_VAR_STREAM_RE = re.compile(
    r"""(?:["']|\b)(?P<key>hlsUrl|hls_url|videoUrl|video_url|streamUrl|stream_url|"""
    r"""playUrl|play_url|m3u8(?:Url|_url)?|mp4(?:Url|_url)?|"""
    r"""source(?:2160|1440|1280|1080|842|720|480|360)?|file|src)"""
    r"""["']?\s*[:=]\s*(['"])(?P<val>[^'"\r\n<>]{8,2048})\2""",
    re.IGNORECASE,
)
_JS_LOAD_SOURCE_RE = re.compile(
    r"""(?:loadSource|setSource|setSrc|attachSource|\.\s*src)\s*\(\s*(['"])([^'"\r\n<>]{8,2048})\1""",
    re.IGNORECASE,
)
_JS_QUOTED_URL_RE = re.compile(
    r"""(['"])((?:https?:(?:\\?/|\\u002[fF]){2}|(?:\\?/|\\u002[fF]){2})[^'"\r\n<>\s]{8,2048})\1""",
    re.IGNORECASE,
)
_SCRIPT_BODY_RE = re.compile(r"<script\b[^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE)
_TITLE_H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.DOTALL | re.IGNORECASE)
_TITLE_TAG_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_OG_TITLE_RE = re.compile(
    r"""<meta\b[^>]*property=["']og:title["'][^>]*content=["']([^"']+)["']""",
    re.IGNORECASE,
)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_INTERSTITIAL_TITLE_MARKERS: tuple[str, ...] = (
    "just a moment",
    "請稍候",
    "请稍候",
    "verify you are human",
    "attention required",
    "checking your browser",
)

_RESOURCE_MEDIA_JS = r"""
(() => {
  try {
    const out = [];
    for (const e of performance.getEntriesByType('resource')) {
      const n = String(e.name || '');
      if (/\.m3u8(\?|$|#)|\.mp4(\?|$|#)/i.test(n)) out.push(n);
    }
    for (const v of document.querySelectorAll('video, video source')) {
      const s = v.currentSrc || v.src || v.getAttribute('src') || v.getAttribute('data-src') || '';
      if (s && /^https?:/i.test(s)) out.push(s);
    }
    return JSON.stringify([...new Set(out)].slice(0, 12));
  } catch (err) {
    return '[]';
  }
})()
"""


def _is_frozen_lite() -> bool:
    if not getattr(sys, "frozen", False):
        return False
    base = getattr(sys, "_MEIPASS", None)
    if not base:
        return False
    try:
        marker = Path(base, _VARIANT_MARKER).read_text("utf-8").strip().lower()
    except OSError:
        return False
    return marker == "lite"


def webengine_available() -> bool:
    """Dynamic Lite-safe availability check for QtWebEngine (never imported at top level)."""
    vb = sys.modules.get("cozone.gui.studio.vhub_browser")
    if vb is not None and callable(getattr(vb, "webengine_available", None)):
        try:
            return bool(vb.webengine_available())
        except Exception:  # noqa: BLE001
            return False
    if _is_frozen_lite():
        return False
    for mod_name in ("PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets"):
        if mod_name in sys.modules and sys.modules[mod_name] is None:
            return False
    try:
        import PySide6.QtWebEngineCore  # noqa: F401
        import PySide6.QtWebEngineWidgets  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def is_blocked_ad_url(url: str) -> bool:
    """Return True if ``url`` belongs to a known ad, tracker, gambling, or popup host."""
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        raw_host = urlsplit(raw).hostname or ""
    except ValueError:
        return False
    variants = expand_vhub_host_variants(raw_host)
    if not variants:
        return False
    for host in variants:
        for domain in AD_AND_POPUP_DOMAIN_BLOCKLIST:
            dom = domain.lower().lstrip(".")
            if host == dom or host.endswith("." + dom):
                return True
        if any(tok in host for tok in _AD_HOST_TOKENS):
            return True
    return False


def _is_forbidden_compliance_url(url: str) -> bool:
    """Fast host-level NFKC/IDNA compliance check for WebEngine request interception."""
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        raw_host = urlsplit(raw).hostname or ""
    except ValueError:
        return True
    if not raw_host:
        return False
    return bool(check_vhub_host_compliance(raw_host))


# ---------------------------------------------------------------------- Dean Edwards unpacker
def _encode_base(num: int, base: int) -> str:
    if base < 2 or base > 62:
        raise ValueError(f"unsupported Dean Edwards radix: {base}")
    if num == 0:
        return "0"
    digits: list[str] = []
    n = num
    while n > 0:
        n, rem = divmod(n, base)
        digits.append(_BASE62_ALPHABET[rem])
    return "".join(reversed(digits))


def _parse_js_string(text: str, start: int) -> tuple[str, int] | None:
    """Parse a single- or double-quoted JavaScript string starting at ``start``."""
    n = len(text)
    if start >= n or text[start] not in ("'", '"'):
        return None
    quote_ch = text[start]
    out: list[str] = []
    i = start + 1
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 1
            if i >= n:
                return None
            esc = text[i]
            if esc == "n":
                out.append("\n")
            elif esc == "r":
                out.append("\r")
            elif esc == "t":
                out.append("\t")
            elif esc == "b":
                out.append("\b")
            elif esc == "f":
                out.append("\f")
            elif esc == "x" and i + 2 < n:
                hex_part = text[i + 1 : i + 3]
                try:
                    out.append(chr(int(hex_part, 16)))
                    i += 2
                except ValueError:
                    out.append(esc)
            elif esc == "u" and i + 4 < n:
                hex_part = text[i + 1 : i + 5]
                try:
                    out.append(chr(int(hex_part, 16)))
                    i += 4
                except ValueError:
                    out.append(esc)
            else:
                out.append(esc)
            i += 1
            continue
        if ch == quote_ch:
            return "".join(out), i + 1
        out.append(ch)
        i += 1
    return None


def _skip_ws(text: str, pos: int) -> int:
    n = len(text)
    while pos < n and text[pos] in " \t\r\n":
        pos += 1
    return pos


def _parse_int_arg(text: str, pos: int) -> tuple[int, int] | None:
    pos = _skip_ws(text, pos)
    m = re.match(r"\d+", text[pos:])
    if not m:
        return None
    return int(m.group(0)), pos + m.end()


def _unpack_one_packer(text: str, args_start: int) -> tuple[str, int] | None:
    pos = _skip_ws(text, args_start)
    parsed_p = _parse_js_string(text, pos)
    if parsed_p is None:
        return None
    payload, pos = parsed_p

    pos = _skip_ws(text, pos)
    if pos >= len(text) or text[pos] != ",":
        return None
    parsed_a = _parse_int_arg(text, pos + 1)
    if parsed_a is None:
        return None
    radix, pos = parsed_a
    if not (2 <= radix <= 62):
        return None

    pos = _skip_ws(text, pos)
    if pos >= len(text) or text[pos] != ",":
        return None
    parsed_c = _parse_int_arg(text, pos + 1)
    if parsed_c is None:
        return None
    count, pos = parsed_c

    pos = _skip_ws(text, pos)
    if pos >= len(text) or text[pos] != ",":
        return None
    pos = _skip_ws(text, pos + 1)
    parsed_k = _parse_js_string(text, pos)
    if parsed_k is None:
        return None
    sym_str, pos = parsed_k

    # Parse .split('<delim>')
    pos = _skip_ws(text, pos)
    delim = "|"
    m_split = re.match(r"\.\s*split\s*\(\s*", text[pos:])
    if m_split:
        pos += m_split.end()
        parsed_delim = _parse_js_string(text, pos)
        if parsed_delim is not None:
            delim, pos = parsed_delim
            pos = _skip_ws(text, pos)
            if pos < len(text) and text[pos] == ")":
                pos += 1

    symbols = sym_str.split(delim) if delim else list(sym_str)
    limit = count if count > 0 else len(symbols)
    symtab: dict[str, str] = {}
    for idx in range(min(limit, len(symbols))):
        tok = symbols[idx]
        if tok:
            symtab[_encode_base(idx, radix)] = tok

    unpacked = _WORD_RE.sub(lambda m: symtab.get(m.group(0), m.group(0)), payload)
    return unpacked, pos


def unpack_dean_edwards(html: str, *, _max_depth: int = 4) -> list[str]:
    """Decode all Dean Edwards ``eval(function(p,a,c,k,e,d)...)`` blocks in ``html``.

    Supports radix 2..62, single or double quotes, escaped literals, multiple
    packed blocks per document, and nested packed scripts (up to ``_max_depth``).
    """
    source = str(html or "")
    if "eval" not in source or "function(" not in source.replace(" ", ""):
        return []

    results: list[str] = []
    seen: set[str] = set()

    def _scan(blob: str, depth: int) -> None:
        if depth > _max_depth or len(blob) > 2_000_000:
            return
        cursor = 0
        while True:
            m_start = _EVAL_PACKER_START_RE.search(blob, cursor)
            if not m_start:
                break
            m_ret = _RETURN_P_RE.search(blob, m_start.end(), min(len(blob), m_start.end() + 900))
            if not m_ret:
                cursor = m_start.end()
                continue
            unpacked_pair = _unpack_one_packer(blob, m_ret.end())
            if unpacked_pair is None:
                cursor = m_ret.end()
                continue
            decoded, next_pos = unpacked_pair
            cursor = max(next_pos, m_ret.end())
            if decoded and decoded not in seen:
                seen.add(decoded)
                results.append(decoded)
                if "eval" in decoded and "split(" in decoded:
                    _scan(decoded, depth + 1)

    _scan(source, 0)
    return results


# ---------------------------------------------------------------------- static stream extractor
def _unescape_js_url(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    s = s.replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/")
    s = s.replace("\\u0026", "&").replace("\\u003d", "=").replace("\\u003D", "=")
    s = html_unescape(s).strip()
    return s


def _decode_strencode_xor(encoded: str, key: str) -> str:
    try:
        raw_bytes = base64.b64decode(encoded)
    except Exception:  # noqa: BLE001
        return ""
    if not key:
        return raw_bytes.decode("utf-8", errors="ignore")
    key_bytes = key.encode("utf-8")
    out = bytes(b ^ key_bytes[i % len(key_bytes)] for i, b in enumerate(raw_bytes))
    try:
        return base64.b64decode(out).decode("utf-8", errors="ignore")
    except Exception:  # noqa: BLE001
        return out.decode("utf-8", errors="ignore")


def _decode_player_aaaa(html: str) -> list[str]:
    urls: list[str] = []
    for m in _PLAYER_AAAA_RE.finditer(html):
        try:
            obj = json.loads(m.group(1))
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        enc = int(obj.get("encrypt") or 0)
        for field in ("url", "url_next"):
            val = str(obj.get(field) or "").strip()
            if not val:
                continue
            if enc == 1:
                val = unquote(val)
            elif enc == 2:
                try:
                    val = unquote(base64.b64decode(val).decode("utf-8", errors="ignore"))
                except Exception:  # noqa: BLE001
                    val = unquote(val)
            if val:
                urls.append(val)
    return urls


def _walk_json_strings(obj: Any, out: list[str], *, _depth: int = 0) -> None:
    if _depth > 14 or len(out) >= 64:
        return
    if isinstance(obj, str):
        val = obj.strip()
        if not val or len(val) > 2048:
            return
        low = val.lower()
        # Require explicit http(s):// or protocol-relative // URLs for JSON media streams
        # so bare relative CDN paths (e.g. "hls/<id>/playlist.m3u8" resolved by client JS)
        # are never mistakenly joined against the page URL.
        if (".m3u8" in low or ".mp4" in low) and low.startswith(("http://", "https://", "//")):
            out.append(val)
        elif (".vtt" in low or ".srt" in low) and low.startswith(("http://", "https://", "//", "/")):
            out.append(val)
    elif isinstance(obj, dict):
        for v in obj.values():
            _walk_json_strings(v, out, _depth=_depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            _walk_json_strings(v, out, _depth=_depth + 1)


class _MediaTagParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.media_urls: list[tuple[str, str]] = []  # (hint, url)
        self.subtitles: list[tuple[str, str, str]] = []  # (lang, label, url)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs if k}
        if t in ("video", "source"):
            hint = " ".join(
                attr_map.get(k, "") for k in ("label", "title", "data-quality", "size", "res", "class") if attr_map.get(k)
            )
            for key in ("src", "data-src", "data-hls-url", "data-video-url", "data-stream-url", "data-play-url"):
                val = attr_map.get(key, "")
                if val:
                    self.media_urls.append((hint, val))
        elif t == "track":
            kind = attr_map.get("kind", "subtitles").lower()
            src = attr_map.get("src", "")
            if src and kind in ("subtitles", "captions", ""):
                lang = attr_map.get("srclang", "") or "und"
                label = attr_map.get("label", "") or lang
                self.subtitles.append((lang, label, src))


def _classify_quality(url: str, hint: str = "") -> tuple[int, str, str]:
    """Return ``(sort_priority, label, quality_code)`` for a stream candidate."""
    low_url = url.lower()
    low_hint = f"{hint} {url}".lower()
    hls = is_hls_url(url)

    # Adaptive master playlist (playlist.m3u8 / master.m3u8 without explicit subdir res)
    is_master = hls and bool(re.search(r"/(?:playlist|master|index)\.m3u8(?:\?|$)", low_url)) and not re.search(
        r"/(?:2160|1440|1080|720|480|360)p/", low_url
    )
    if is_master:
        return (100, "自适应 HLS", "HD")

    if re.search(r"(?:2160p|4k|uhd)", low_hint):
        return (90 if hls else 75, "4K", "4K")
    if re.search(r"(?:1440p|2k|qhd)", low_hint):
        return (85 if hls else 70, "1440P", "1440P")
    if re.search(r"(?:1080p|fhd|source1920)", low_hint):
        return (80 if hls else 65, "1080P", "1080P")
    if re.search(r"(?:720p|source1280|source842|source720)", low_hint):
        return (70 if hls else 55, "720P", "720P")
    if re.search(r"(?:480p|source480|sd\b)", low_hint):
        return (60 if hls else 45, "480P", "480P")
    if re.search(r"(?:360p|source360)", low_hint):
        return (50 if hls else 35, "360P", "360P")
    return (72 if hls else 50, "HLS 高清" if hls else "MP4 高清", "HD")


def _extract_page_title(html: str) -> str:
    for pattern in (_TITLE_H1_RE, _OG_TITLE_RE, _TITLE_TAG_RE):
        m = pattern.search(html)
        if m:
            txt = html_unescape(_TAG_STRIP_RE.sub("", m.group(1))).strip()
            txt = re.sub(r"\s+", " ", txt)
            if txt:
                return txt[:200]
    return ""


def extract_static_streams(
    html: str,
    *,
    base_url: str = "",
    default_headers: dict[str, str] | None = None,
    allow_loopback_for_tests: bool = False,
) -> VhubStreamResult | None:
    """Extract playable HLS/MP4 stream candidates statically from detail HTML.

    Inspects Dean Edwards packed scripts, ``player_aaaa`` JSON, ``__NEXT_DATA__``,
    ``strencode`` / ``strencode2``, JS stream variables, and ``<video>`` /
    ``<source>`` / ``<track>`` elements while rejecting ad/popup and forbidden
    or SSRF URLs.
    """
    doc = str(html or "")
    if not doc.strip():
        return None

    raw_candidates: list[tuple[int, str, str]] = []  # (source_tier_bonus, hint, raw_url)
    raw_subtitles: list[tuple[str, str, str]] = []

    # 0. MacCMS standard XML (<rss><list><video><dl><dd>) safe DTD-free stream extraction
    if is_maccms_xml_text(doc):
        try:
            xml_payload = parse_maccms_xml_payload(doc)
        except ValueError:
            xml_payload = {}
        for row in xml_payload.get("list") or ():
            if not isinstance(row, dict):
                continue
            play_str = str(row.get("vod_play_url") or "").strip()
            for group in play_str.split("$$$"):
                for seg in group.split("#"):
                    seg_clean = seg.strip()
                    if not seg_clean:
                        continue
                    hint_lbl, stream_u = seg_clean.split("$", 1) if "$" in seg_clean else ("xml_hls", seg_clean)
                    if stream_u.strip():
                        raw_candidates.append((28, hint_lbl.strip() or "xml_hls", stream_u.strip()))

    # 1. Dean Edwards unpacked JS blocks (highest confidence)
    unpacked_blocks = unpack_dean_edwards(doc)
    for block in unpacked_blocks:
        for m in _JS_VAR_STREAM_RE.finditer(block):
            raw_candidates.append((30, m.group("key"), m.group("val")))
        for m in _JS_LOAD_SOURCE_RE.finditer(block):
            raw_candidates.append((28, "loadSource", m.group(2)))
        for m in _JS_QUOTED_URL_RE.finditer(block):
            raw_candidates.append((25, "packed", m.group(2)))

    # 2. MacCMS player_aaaa / player_data JSON
    for u in _decode_player_aaaa(doc):
        raw_candidates.append((26, "player_aaaa", u))

    # 3. __NEXT_DATA__ JSON
    for m in _NEXT_DATA_RE.finditer(doc):
        try:
            payload = json.loads(m.group(1))
        except ValueError:
            continue
        found: list[str] = []
        _walk_json_strings(payload, found)
        for u in found:
            low = u.lower()
            if ".vtt" in low or ".srt" in low:
                raw_subtitles.append(("und", "外挂字幕", u))
            else:
                raw_candidates.append((22, "next_data", u))

    # 4. strencode2 / strencode (e.g., URL-encoded or XOR+base64 encoded <source>)
    decoded_fragments: list[str] = []
    for m in _STRENCODE2_RE.finditer(doc):
        frag = unquote(m.group(2))
        if frag:
            decoded_fragments.append(frag)
    for m in _STRENCODE_RE.finditer(doc):
        frag = _decode_strencode_xor(m.group(2), m.group(4))
        if frag:
            decoded_fragments.append(frag)

    # 5. HTML <video>/<source>/<track> tags (main doc + strencode fragments)
    parser = _MediaTagParser()
    try:
        parser.feed(doc)
        for frag in decoded_fragments:
            parser.feed(frag)
    except Exception:  # noqa: BLE001
        pass
    for hint, u in parser.media_urls:
        raw_candidates.append((20, hint, u))
    raw_subtitles.extend(parser.subtitles)

    # 6. JS variable assignments & quoted media URLs in <script> blocks
    script_texts = [m.group(1) for m in _SCRIPT_BODY_RE.finditer(doc)]
    script_texts.extend(decoded_fragments)
    for script in script_texts:
        for m in _JS_VAR_STREAM_RE.finditer(script):
            raw_candidates.append((18, m.group("key"), m.group("val")))
        for m in _JS_LOAD_SOURCE_RE.finditer(script):
            raw_candidates.append((16, "loadSource", m.group(2)))
        for m in _JS_QUOTED_URL_RE.finditer(script):
            val = m.group(2)
            low = val.lower()
            if ".m3u8" in low or ".mp4" in low:
                raw_candidates.append((10, "script_url", val))

    # Validate, deduplicate, separate previews from genuine streams
    preview_url = ""
    scored: dict[str, tuple[int, VhubStreamCandidate]] = {}

    for bonus, hint, raw_u in raw_candidates:
        cleaned = _unescape_js_url(raw_u)
        if not cleaned or cleaned.startswith(("blob:", "data:", "javascript:")):
            continue
        resolved = normalize_relative_url(cleaned, base_url)
        if not resolved:
            continue
        sp = urlsplit(resolved)
        if _NON_MEDIA_EXT_RE.search(sp.path or ""):
            continue
        if not is_direct_media_url(resolved):
            continue
        if is_blocked_ad_url(resolved):
            continue
        try:
            safe_url = validate_vhub_url(resolved, allow_loopback_for_tests=allow_loopback_for_tests)
        except ValueError:
            continue

        if _PREVIEW_HINT_RE.search(safe_url) or _PREVIEW_HINT_RE.search(hint):
            if not preview_url:
                preview_url = safe_url
            continue

        base_prio, label, quality = _classify_quality(safe_url, hint)
        total_score = base_prio + bonus
        cand = VhubStreamCandidate(
            url=safe_url,
            label=label,
            quality=quality,
            is_hls=is_hls_url(safe_url),
        )
        prev = scored.get(safe_url)
        if prev is None or total_score > prev[0]:
            scored[safe_url] = (total_score, cand)

    if not scored:
        return None

    ordered = [cand for _score, cand in sorted(scored.values(), key=lambda kv: kv[0], reverse=True)]
    primary = ordered[0]

    subtitles: list[VhubSubtitleTrack] = []
    seen_subs: set[str] = set()
    for lang, label, raw_sub in raw_subtitles:
        sub_url = normalize_relative_url(_unescape_js_url(raw_sub), base_url)
        if not sub_url or sub_url in seen_subs or is_blocked_ad_url(sub_url):
            continue
        try:
            safe_sub = validate_vhub_url(sub_url, allow_loopback_for_tests=allow_loopback_for_tests)
        except ValueError:
            continue
        seen_subs.add(safe_sub)
        subtitles.append(VhubSubtitleTrack(lang=lang, label=label, url=safe_sub))

    headers: dict[str, str] = {"User-Agent": DEFAULT_DESKTOP_UA}
    if base_url:
        sp = urlsplit(base_url)
        if sp.scheme and sp.netloc:
            origin = f"{sp.scheme}://{sp.netloc}"
            headers["Referer"] = base_url if (sp.path and sp.path != "/") else f"{origin}/"
            headers["Origin"] = origin
    if default_headers:
        headers.update({str(k): str(v) for k, v in default_headers.items() if k and v is not None})

    title = _extract_page_title(doc)
    code = extract_av_code(title or base_url)
    return VhubStreamResult(
        url=primary.url,
        headers=headers,
        is_hls=primary.is_hls,
        subtitles=tuple(subtitles),
        preview_url=preview_url,
        candidates=tuple(ordered),
        title=title,
        code=code,
    )


# ---------------------------------------------------------------------- Disguised image-header TS tolerance & adaptive Referer/Origin fallback

_TS_SYNC_BYTE = 0x47
_TS_PACKET_SIZE = 188
_DISGUISED_IMAGE_EXTS: tuple[str, ...] = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico")
_SENSITIVE_CROSS_ORIGIN_HDRS = frozenset({"cookie", "authorization"})
_ADAPTIVE_RETRY_STATUSES = frozenset({401, 403, 405, 451})


def _has_image_magic_prefix(data: bytes) -> bool:
    if not data or len(data) < 2:
        return False
    if data.startswith(b"\x89PNG"):
        return True
    if data.startswith((b"GIF87a", b"GIF89a")):
        return True
    if data.startswith(b"\xff\xd8\xff"):
        return True
    if data.startswith(b"BM"):
        return True
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    return False


def find_ts_sync_offset(data: bytes, *, max_scan: int = 4096) -> int:
    """Locate the first valid MPEG-TS 188-byte sync offset (``0x47`` stride), or ``-1``.

    Requires 3 consecutive MPEG-TS sync bytes (``off``, ``off + 188``, ``off + 376``)
    whenever the payload is at least 3 packets long so genuine compressed images
    (PNG/JPEG/WebP/GIF) never trigger accidental 2-byte collisions.
    """
    n = len(data)
    if n < _TS_PACKET_SIZE * 2:
        return -1
    scan_cap = max(0, int(max_scan))
    if n >= _TS_PACKET_SIZE * 3:
        limit = min(scan_cap, n - (_TS_PACKET_SIZE * 2))
        for off in range(0, limit):
            if (
                data[off] == _TS_SYNC_BYTE
                and data[off + _TS_PACKET_SIZE] == _TS_SYNC_BYTE
                and data[off + (_TS_PACKET_SIZE * 2)] == _TS_SYNC_BYTE
            ):
                return off
        return -1
    # Short 2-packet probe (376 <= n < 564): require exact packet-aligned tail after an image prefix
    if _has_image_magic_prefix(data):
        limit2 = min(scan_cap, 512, n - _TS_PACKET_SIZE)
        for off in range(1, limit2):
            if (
                data[off] == _TS_SYNC_BYTE
                and data[off + _TS_PACKET_SIZE] == _TS_SYNC_BYTE
                and ((n - off) % _TS_PACKET_SIZE) == 0
            ):
                return off
    return -1


def strip_disguised_image_ts_header(data: bytes, *, max_scan: int = 4096) -> bytes:
    """Strip prepended fake PNG/GIF/JPEG/BMP/WebP wrapper headers before MPEG-TS sync packets.

    Clean MPEG-TS payloads (already starting at ``0x47`` with 188-byte stride) and
    genuine image files without embedded TS packets are returned unchanged.
    """
    if not data:
        return data
    if data[0] == _TS_SYNC_BYTE and (len(data) < (_TS_PACKET_SIZE + 1) or data[_TS_PACKET_SIZE] == _TS_SYNC_BYTE):
        return data
    if not _has_image_magic_prefix(data):
        return data
    off = find_ts_sync_offset(data, max_scan=max_scan)
    if off > 0:
        return data[off:]
    return data


def is_disguised_ts_segment(data: bytes, *, max_scan: int = 4096) -> bool:
    """Return True if ``data`` starts with an image magic header disguising MPEG-TS packets."""
    if not data or not _has_image_magic_prefix(data):
        return False
    return find_ts_sync_offset(data, max_scan=max_scan) > 0


def normalize_ts_segment_bytes(data: bytes, *, max_scan: int = 4096) -> tuple[bytes, bool]:
    """Return ``(normalized_bytes, was_disguised)`` strictly in memory."""
    stripped = strip_disguised_image_ts_header(data, max_scan=max_scan)
    return (stripped, len(stripped) != len(data))


def detect_disguised_ts_playlist(m3u8_text: str) -> bool:
    """Return True if an HLS ``#EXTM3U`` playlist serves media segments under disguised image extensions."""
    text = str(m3u8_text or "").lstrip("\ufeff")
    if "#EXTM3U" not in text[:256].upper():
        return False
    expect_seg = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            expect_seg = True
            continue
        if line.startswith("#"):
            continue
        if expect_seg:
            expect_seg = False
            try:
                path_low = (urlsplit(line).path or "").lower()
            except ValueError:
                path_low = line.lower()
            if path_low.endswith(_DISGUISED_IMAGE_EXTS):
                return True
    return False


def _origin_of(url: str) -> str:
    try:
        sp = urlsplit(str(url or "").strip())
    except ValueError:
        return ""
    scheme = (sp.scheme or "").lower()
    if scheme not in ("http", "https") or not sp.netloc:
        return ""
    return f"{scheme}://{sp.netloc}"


def _host_of(url: str) -> str:
    try:
        raw_host = urlsplit(str(url or "").strip()).hostname or ""
    except ValueError:
        return ""
    if not raw_host:
        return ""
    try:
        return normalize_vhub_host(raw_host)
    except ValueError:
        return raw_host.strip().lower().rstrip(".")


def _copy_safe_base_headers(
    base_headers: dict[str, str] | None,
    *,
    drop_referer_origin: bool = False,
    drop_sensitive: bool = False,
) -> dict[str, str]:
    out: dict[str, str] = {}
    if base_headers:
        for k, v in base_headers.items():
            ks = str(k or "").strip()
            vs = str(v or "").strip()
            if not ks or not vs:
                continue
            low = ks.lower()
            if drop_referer_origin and low in ("referer", "origin"):
                continue
            if drop_sensitive and low in _SENSITIVE_CROSS_ORIGIN_HDRS:
                continue
            out[ks] = vs
    if not any(k.lower() == "user-agent" for k in out):
        out["User-Agent"] = DEFAULT_DESKTOP_UA
    return out


def build_adaptive_header_fallbacks(
    stream_url: str,
    *,
    referer_url: str = "",
    base_headers: dict[str, str] | None = None,
    allow_loopback_for_tests: bool = False,
    resolve_dns: bool = False,
) -> list[dict[str, str]]:
    """Build ordered Referer/Origin header fallback profiles for a validated public stream URL.

    Strictly validates ``stream_url`` against SSRF / compliance policies first and
    strips ``Cookie`` / ``Authorization`` whenever switching across origins.
    """
    safe_stream = validate_vhub_url(
        stream_url,
        allow_loopback_for_tests=allow_loopback_for_tests,
        resolve_dns=resolve_dns,
    )
    if is_blocked_ad_url(safe_stream):
        raise ValueError("广告或弹窗域名已被拦截")

    safe_ref = ""
    raw_ref = str(referer_url or "").strip()
    if not raw_ref and base_headers:
        for k, v in base_headers.items():
            if str(k or "").lower() == "referer" and str(v or "").strip():
                raw_ref = str(v).strip()
                break
    if raw_ref:
        try:
            cand_ref = validate_vhub_url(
                raw_ref,
                allow_loopback_for_tests=allow_loopback_for_tests,
                resolve_dns=resolve_dns,
            )
            if not is_blocked_ad_url(cand_ref):
                safe_ref = cand_ref
        except ValueError:
            safe_ref = ""

    stream_origin = _origin_of(safe_stream)
    ref_origin = _origin_of(safe_ref) if safe_ref else ""
    same_host_as_ref = bool(safe_ref and _host_of(safe_stream) == _host_of(safe_ref))

    candidates: list[dict[str, str]] = []
    seen_sigs: set[tuple[tuple[str, str], ...]] = set()

    def _add(hdrs: dict[str, str]) -> None:
        sig = tuple(sorted((k.lower(), v) for k, v in hdrs.items()))
        if sig not in seen_sigs:
            seen_sigs.add(sig)
            candidates.append(hdrs)

    # 1. Exact page Referer + Origin (when available)
    if safe_ref and ref_origin:
        h1 = _copy_safe_base_headers(
            base_headers,
            drop_referer_origin=True,
            drop_sensitive=not same_host_as_ref,
        )
        h1["Referer"] = safe_ref
        h1["Origin"] = ref_origin
        _add(h1)

        # 2. Root Referer + Origin
        h2 = _copy_safe_base_headers(
            base_headers,
            drop_referer_origin=True,
            drop_sensitive=not same_host_as_ref,
        )
        h2["Referer"] = f"{ref_origin}/"
        h2["Origin"] = ref_origin
        _add(h2)

    # 3. Stream CDN self-origin Referer + Origin
    if stream_origin:
        h3 = _copy_safe_base_headers(
            base_headers,
            drop_referer_origin=True,
            drop_sensitive=not same_host_as_ref,
        )
        h3["Referer"] = f"{stream_origin}/"
        h3["Origin"] = stream_origin
        _add(h3)

    # 4. Referer-only (omit Origin for CDNs rejecting cross-site Origin on GET)
    if ref_origin:
        h4 = _copy_safe_base_headers(
            base_headers,
            drop_referer_origin=True,
            drop_sensitive=not same_host_as_ref,
        )
        h4["Referer"] = f"{ref_origin}/"
        _add(h4)
    elif stream_origin:
        h4 = _copy_safe_base_headers(
            base_headers,
            drop_referer_origin=True,
            drop_sensitive=True,
        )
        h4["Referer"] = f"{stream_origin}/"
        _add(h4)

    # 5. Headerless UA-only fallback (for hotlink-free CDNs rejecting foreign Referer/Origin)
    h5 = _copy_safe_base_headers(
        base_headers,
        drop_referer_origin=True,
        drop_sensitive=True,
    )
    _add(h5)
    return candidates


def validate_stream_result_ssrf(
    result: VhubStreamResult,
    *,
    allow_loopback_for_tests: bool = False,
    resolve_dns: bool = False,
) -> VhubStreamResult:
    """Enforce SSRF public-IP and compliance validation on all URLs in a ``VhubStreamResult``."""
    if not isinstance(result, VhubStreamResult):
        raise ValueError("无效的媒体流结果")
    safe_primary = validate_vhub_url(
        result.url,
        allow_loopback_for_tests=allow_loopback_for_tests,
        resolve_dns=resolve_dns,
    )
    if is_blocked_ad_url(safe_primary):
        raise ValueError("广告或弹窗流地址已被拦截")

    safe_cands: list[VhubStreamCandidate] = []
    seen_cands: set[str] = set()
    for cand in result.candidates or ():
        try:
            cu = validate_vhub_url(
                cand.url,
                allow_loopback_for_tests=allow_loopback_for_tests,
                resolve_dns=resolve_dns,
            )
        except ValueError:
            continue
        if is_blocked_ad_url(cu) or cu in seen_cands:
            continue
        seen_cands.add(cu)
        safe_cands.append(replace(cand, url=cu))
    if safe_primary not in seen_cands:
        safe_cands.insert(
            0,
            VhubStreamCandidate(
                url=safe_primary,
                label="HLS 高清" if result.is_hls else "MP4 高清",
                quality="HD",
                is_hls=result.is_hls,
            ),
        )

    safe_subs: list[VhubSubtitleTrack] = []
    seen_subs: set[str] = set()
    for sub in result.subtitles or ():
        try:
            su = validate_vhub_url(
                sub.url,
                allow_loopback_for_tests=allow_loopback_for_tests,
                resolve_dns=resolve_dns,
            )
        except ValueError:
            continue
        if is_blocked_ad_url(su) or su in seen_subs:
            continue
        seen_subs.add(su)
        safe_subs.append(replace(sub, url=su))

    safe_preview = ""
    if result.preview_url:
        try:
            pu = validate_vhub_url(
                result.preview_url,
                allow_loopback_for_tests=allow_loopback_for_tests,
                resolve_dns=resolve_dns,
            )
            if not is_blocked_ad_url(pu):
                safe_preview = pu
        except ValueError:
            safe_preview = ""

    return replace(
        result,
        url=safe_primary,
        candidates=tuple(safe_cands),
        subtitles=tuple(safe_subs),
        preview_url=safe_preview,
    )


def resolve_adaptive_stream_headers(
    stream_url: str,
    *,
    referer_url: str = "",
    base_headers: dict[str, str] | None = None,
    session: Any = None,
    stop: Callable[[], bool] | None = None,
    allow_loopback_for_tests: bool = False,
    resolve_dns: bool = False,
    timeout: float | tuple[float, float] = DEFAULT_HTTP_TIMEOUT,
    max_probe_bytes: int = 65536,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Probe a validated stream URL across adaptive Referer/Origin header fallbacks strictly in memory.

    Enforces SSRF public-IP validation on both the target URL and any redirect destination,
    detects disguised image-header TS payloads/playlists, and never writes resolved URLs
    or samples to disk.
    """
    safe_url = validate_vhub_url(
        stream_url,
        allow_loopback_for_tests=allow_loopback_for_tests,
        resolve_dns=resolve_dns,
    )
    profiles = build_adaptive_header_fallbacks(
        safe_url,
        referer_url=referer_url,
        base_headers=base_headers,
        allow_loopback_for_tests=allow_loopback_for_tests,
        resolve_dns=resolve_dns,
    )

    last_err = "请求失败"
    cap = max(1024, int(max_probe_bytes or 65536))
    for idx, hdrs in enumerate(profiles):
        if stop is not None and stop():
            raise RuntimeError("自适应请求头探测已取消")
        resp = None
        try:
            resp = vhub_http_get(
                safe_url,
                headers=hdrs,
                timeout=timeout,
                session=session,
                is_maccms=False,
            )
            status = int(getattr(resp, "status_code", 200) or 200)
            final_url = str(getattr(resp, "url", "") or safe_url)
            if final_url and final_url != safe_url:
                validate_vhub_url(
                    final_url,
                    allow_loopback_for_tests=allow_loopback_for_tests,
                    resolve_dns=resolve_dns,
                )
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(16 * 1024):
                if stop is not None and stop():
                    raise RuntimeError("自适应请求头探测已取消")
                if chunk:
                    chunks.append(chunk)
                    total += len(chunk)
                    if total >= cap:
                        break
            sample = b"".join(chunks)[:cap]
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)[:120] or "网络错误"
            continue
        finally:
            if resp is not None:
                close = getattr(resp, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:  # noqa: BLE001
                        pass

        if status in _ADAPTIVE_RETRY_STATUSES:
            last_err = f"HTTP {status}"
            continue
        if status >= 400:
            last_err = f"HTTP {status}"
            continue

        sample_low = sample[:512].lstrip().lower()
        if sample_low.startswith((b"<!doctype html", b"<html")):
            last_err = "返回 HTML 非媒体流"
            continue

        disguised_ts = False
        ts_offset = -1
        if b"#extm3u" in sample[:256].lower():
            disguised_ts = detect_disguised_ts_playlist(sample.decode("utf-8", errors="ignore"))
        elif sample:
            normalized, was_disguised = normalize_ts_segment_bytes(sample)
            disguised_ts = was_disguised
            if was_disguised:
                ts_offset = len(sample) - len(normalized)
            elif sample[0] == _TS_SYNC_BYTE:
                ts_offset = 0

        return (
            dict(hdrs),
            {
                "status_code": status,
                "fallback_index": idx,
                "final_url": final_url,
                "disguised_ts": disguised_ts,
                "ts_sync_offset": ts_offset,
                "sample_len": len(sample),
                "in_memory_only": True,
            },
        )

    raise RuntimeError(f"自适应请求头回退失败：{last_err}")


def probe_and_normalize_ts_segment(
    segment_url: str,
    *,
    referer_url: str = "",
    base_headers: dict[str, str] | None = None,
    session: Any = None,
    stop: Callable[[], bool] | None = None,
    allow_loopback_for_tests: bool = False,
    resolve_dns: bool = False,
    timeout: float | tuple[float, float] = DEFAULT_HTTP_TIMEOUT,
    max_bytes: int = 256 * 1024,
) -> tuple[bytes, dict[str, str], bool]:
    """Fetch one TS segment with SSRF validation & adaptive Referer fallback, stripping disguised image headers in memory."""
    safe_url = validate_vhub_url(
        segment_url,
        allow_loopback_for_tests=allow_loopback_for_tests,
        resolve_dns=resolve_dns,
    )
    profiles = build_adaptive_header_fallbacks(
        safe_url,
        referer_url=referer_url,
        base_headers=base_headers,
        allow_loopback_for_tests=allow_loopback_for_tests,
        resolve_dns=resolve_dns,
    )
    cap = max(4096, int(max_bytes or 256 * 1024))
    last_err = "分片获取失败"
    for hdrs in profiles:
        if stop is not None and stop():
            raise RuntimeError("分片获取已取消")
        resp = None
        try:
            resp = vhub_http_get(
                safe_url,
                headers=hdrs,
                timeout=timeout,
                session=session,
                is_maccms=False,
            )
            status = int(getattr(resp, "status_code", 200) or 200)
            final_url = str(getattr(resp, "url", "") or safe_url)
            if final_url and final_url != safe_url:
                validate_vhub_url(
                    final_url,
                    allow_loopback_for_tests=allow_loopback_for_tests,
                    resolve_dns=resolve_dns,
                )
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(32 * 1024):
                if stop is not None and stop():
                    raise RuntimeError("分片获取已取消")
                if chunk:
                    chunks.append(chunk)
                    total += len(chunk)
                    if total >= cap:
                        break
            raw = b"".join(chunks)[:cap]
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)[:120] or "网络错误"
            continue
        finally:
            if resp is not None:
                close = getattr(resp, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:  # noqa: BLE001
                        pass

        if status in _ADAPTIVE_RETRY_STATUSES or status >= 400:
            last_err = f"HTTP {status}"
            continue

        normalized, was_disguised = normalize_ts_segment_bytes(raw)
        return (normalized, dict(hdrs), was_disguised)

    raise RuntimeError(f"TS 分片自适应拉取失败：{last_err}")


# ---------------------------------------------------------------------- Tier-2 helpers (lazy WebEngine)
_HIDDEN_PAGES_LOCK = threading.Lock()
_LIVE_HIDDEN_PAGES: dict[int, tuple[Any, Any]] = {}


def _is_valid_qobject(obj: Any) -> bool:
    if obj is None:
        return False
    try:
        from shiboken6 import isValid

        return bool(isValid(obj))
    except ImportError:
        return True
    except (RuntimeError, TypeError, AttributeError):
        return True


def _make_ref(obj: Any) -> Any:
    if obj is None:
        return None
    try:
        return weakref.ref(obj)
    except TypeError:
        return obj


def _deref(ref: Any) -> Any:
    if ref is None:
        return None
    if isinstance(ref, weakref.ReferenceType):
        return ref()
    return ref


def _safe_disconnect_signal(sig: Any) -> None:
    if sig is None:
        return
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            sig.disconnect()
    except (RuntimeError, TypeError):
        pass


def _unregister_hidden_page_id(pid: int) -> None:
    with _HIDDEN_PAGES_LOCK:
        _LIVE_HIDDEN_PAGES.pop(pid, None)


def _register_hidden_page(page: Any, interceptor: Any = None) -> None:
    if page is None:
        return
    pid = id(page)
    with _HIDDEN_PAGES_LOCK:
        _LIVE_HIDDEN_PAGES[pid] = (_make_ref(page), _make_ref(interceptor))
    destroyed = getattr(page, "destroyed", None)
    if destroyed is not None and hasattr(destroyed, "connect"):
        try:
            destroyed.connect(lambda *_a, _pid=pid: _unregister_hidden_page_id(_pid))
        except (RuntimeError, TypeError, AttributeError):
            pass


def _create_hidden_webengine_page(
    profile: Any,
    parent: QObject,
    *,
    on_media: Any = None,
    allow_loopback_for_tests: bool = False,
) -> tuple[Any, Any]:
    """Create a muted popup-blocking hidden ``QWebEnginePage`` + ad-blocking interceptor.

    Imports ``PySide6.QtWebEngineCore`` dynamically — only call after checking
    :func:`webengine_available`.
    """
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings, QWebEngineUrlRequestInterceptor

    class _HiddenPage(QWebEnginePage):
        def createWindow(self, _window_type):  # noqa: N802 - Qt override
            return None

        def javaScriptConsoleMessage(self, _level, _msg, _line, _src) -> None:  # noqa: N802
            return

    class _GuardInterceptor(QWebEngineUrlRequestInterceptor):
        media_hit = Signal(str, str)

        def __init__(self, guard_parent: QObject | None = None) -> None:
            super().__init__(guard_parent)
            self._lock = threading.Lock()
            self._active = True

        def deactivate(self) -> None:
            with self._lock:
                self._active = False

        def interceptRequest(self, info) -> None:  # noqa: N802 - Qt override
            with self._lock:
                if not self._active:
                    return
            try:
                url = info.requestUrl().toString()
                if is_blocked_ad_url(url) or _is_forbidden_compliance_url(url):
                    info.block(True)
                    return
                if on_media is not None and is_direct_media_url(url) and not _PREVIEW_HINT_RE.search(url):
                    try:
                        safe = validate_vhub_url(url, allow_loopback_for_tests=allow_loopback_for_tests)
                    except ValueError:
                        return
                    referer = info.firstPartyUrl().toString() if hasattr(info, "firstPartyUrl") else ""
                    self.media_hit.emit(safe, referer)
            except Exception:  # noqa: BLE001
                pass

    page = _HiddenPage(profile, parent) if profile is not None else _HiddenPage(parent)
    page.setAudioMuted(True)
    try:
        attr = QWebEngineSettings.WebAttribute
        page.settings().setAttribute(attr.AutoLoadImages, False)
        page.settings().setAttribute(attr.PlaybackRequiresUserGesture, False)
    except Exception:  # noqa: BLE001
        pass

    interceptor = _GuardInterceptor(page)
    if on_media is not None:
        interceptor.media_hit.connect(on_media, Qt.QueuedConnection)
    if hasattr(page, "setUrlRequestInterceptor"):
        page.setUrlRequestInterceptor(interceptor)
    _register_hidden_page(page, interceptor)
    return page, interceptor


def _teardown_hidden_page(page: Any, interceptor: Any = None) -> bool:
    """Detach interceptor, disconnect signals, stop loading, and synchronously delete ``QWebEnginePage``."""
    if page is not None:
        _unregister_hidden_page_id(id(page))
    torn_down = False

    if interceptor is not None and _is_valid_qobject(interceptor):
        deact = getattr(interceptor, "deactivate", None)
        if callable(deact):
            try:
                deact()
            except Exception:  # noqa: BLE001
                pass
        _safe_disconnect_signal(getattr(interceptor, "media_hit", None))

    if page is not None and _is_valid_qobject(page):
        try:
            if hasattr(page, "setUrlRequestInterceptor"):
                page.setUrlRequestInterceptor(None)
        except Exception:  # noqa: BLE001
            pass
        for sig_name in ("loadFinished", "loadStarted", "urlChanged", "titleChanged", "permissionRequested"):
            _safe_disconnect_signal(getattr(page, sig_name, None))
        try:
            web_action = getattr(page, "WebAction", None)
            stop_action = getattr(web_action, "Stop", None) if web_action is not None else None
            if stop_action is not None and hasattr(page, "triggerAction"):
                page.triggerAction(stop_action)
        except Exception:  # noqa: BLE001
            pass
        try:
            if hasattr(page, "setUrl"):
                page.setUrl(QUrl("about:blank"))
        except Exception:  # noqa: BLE001
            pass
        deleted_sync = False
        try:
            import shiboken6

            if isinstance(page, QObject) and shiboken6.isValid(page):
                shiboken6.delete(page)
                deleted_sync = True
                torn_down = True
        except ImportError:
            pass
        except Exception:  # noqa: BLE001
            pass
        if not deleted_sync:
            try:
                if hasattr(page, "deleteLater"):
                    page.deleteLater()
                    torn_down = True
            except Exception:  # noqa: BLE001
                pass
    return torn_down


def shutdown_all_hidden_pages() -> int:
    """Synchronously tear down every tracked live hidden ``QWebEnginePage`` before profile destruction."""
    with _HIDDEN_PAGES_LOCK:
        entries = list(_LIVE_HIDDEN_PAGES.values())
        _LIVE_HIDDEN_PAGES.clear()
    cleaned = 0
    for page_ref, interceptor_ref in entries:
        page = _deref(page_ref)
        interceptor = _deref(interceptor_ref)
        if _teardown_hidden_page(page, interceptor):
            cleaned += 1
    return cleaned


def _is_interstitial_title(title: str) -> bool:
    low = str(title or "").strip().lower()
    if not low:
        return True
    return any(m in low for m in _INTERSTITIAL_TITLE_MARKERS)


def _decode_cookie_bytes(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    try:
        return bytes(raw).decode("utf-8", errors="ignore")
    except Exception:  # noqa: BLE001
        return str(raw)


def _cookie_expired(cookie: Any) -> bool:
    is_session = getattr(cookie, "isSessionCookie", None)
    if callable(is_session):
        try:
            if is_session():
                return False
        except Exception:  # noqa: BLE001
            return False
    exp_getter = getattr(cookie, "expirationDate", None)
    if callable(exp_getter):
        try:
            exp = exp_getter()
            if exp is not None and exp.isValid():
                return bool(exp <= QDateTime.currentDateTimeUtc())
        except Exception:  # noqa: BLE001
            return False
    return False


# ---------------------------------------------------------------------- VhubStreamResolver
class VhubStreamResolver(QObject):
    """Two-tier asynchronous stream resolver (Tier-1 static -> Tier-2 silent WebEngine)."""

    resolved = Signal(str, object)           # (request_id, VhubStreamResult)
    challenge_required = Signal(str, str, str)  # (request_id, url, kind)
    failed = Signal(str, str)                # (request_id, error_text)

    POLL_MS = 600
    CHALLENGE_THRESHOLD_S = 6.0
    WEBENGINE_TIMEOUT_S = 22.0
    _MEMORY_CACHE_MAX = 64

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._seq = 0
        self._active_id = ""
        self._active_item: VhubVideoItem | None = None
        self._active_adapter: VhubSiteAdapter | None = None
        self._active_profile: Any = None
        self._active_cookies: dict[str, str] = {}
        self._resolved_memory_cache: OrderedDict[str, VhubStreamResult] = OrderedDict()
        self._worker: Any = None
        self._page: Any = None
        self._interceptor: Any = None
        self._t2_cookie_store: Any = None
        self._t2_cookies: dict[tuple[str, str, str], tuple[str, bool]] = {}
        self._t2_started = 0.0
        self._t2_deadline = 0.0
        self._t2_html_checked = False
        self._poll = QTimer(self)
        self._poll.setInterval(self.POLL_MS)
        self._poll.timeout.connect(self._poll_tier2)

    def in_memory_cache_size(self) -> int:
        """Number of resolved stream results currently cached strictly in memory."""
        return len(self._resolved_memory_cache)

    def clear_in_memory_cache(self) -> None:
        self._resolved_memory_cache.clear()

    def _remember_in_memory(self, item: VhubVideoItem | None, result: VhubStreamResult) -> None:
        if item is None:
            return
        cache_key = f"{str(getattr(item, 'site_key', '') or '').strip()}::{str(getattr(item, 'url', '') or '').strip()}"
        if not cache_key.strip(":"):
            return
        self._resolved_memory_cache[cache_key] = result
        self._resolved_memory_cache.move_to_end(cache_key)
        while len(self._resolved_memory_cache) > self._MEMORY_CACHE_MAX:
            self._resolved_memory_cache.popitem(last=False)

    def resolve_adaptive_headers(
        self,
        result: VhubStreamResult,
        *,
        referer_url: str = "",
        session: Any = None,
        stop: Callable[[], bool] | None = None,
        allow_loopback_for_tests: bool = False,
        resolve_dns: bool = False,
    ) -> tuple[VhubStreamResult, dict[str, Any]]:
        """Validate ``result`` against SSRF rules and probe adaptive Referer/Origin fallbacks in memory."""
        validated = validate_stream_result_ssrf(
            result,
            allow_loopback_for_tests=allow_loopback_for_tests,
            resolve_dns=resolve_dns,
        )
        headers, info = resolve_adaptive_stream_headers(
            validated.url,
            referer_url=referer_url,
            base_headers=validated.headers,
            session=session,
            stop=stop,
            allow_loopback_for_tests=allow_loopback_for_tests,
            resolve_dns=resolve_dns,
        )
        return replace(validated, headers=headers), info

    def resolve_async(
        self,
        item: VhubVideoItem,
        *,
        adapter: VhubSiteAdapter | None = None,
        profile: Any = None,
        cookies: dict[str, str] | None = None,
    ) -> str:
        """Start resolving ``item``; returns a unique ``request_id``."""
        self._cleanup_active()
        self._seq += 1
        req_id = f"vhub-stream-{self._seq}"
        self._active_id = req_id
        self._active_item = item
        self._active_adapter = adapter
        self._active_profile = profile
        self._active_cookies = dict(cookies) if cookies else {}

        cookie_copy = dict(cookies) if cookies else None
        # Skip doomed Tier-1 HTTP GET when the site requires WebEngine stream and we have no clearance cookies.
        if (
            adapter is not None
            and getattr(adapter, "requires_webengine_stream", False)
            and not cookie_copy
            and not getattr(item, "direct_play_url", "")
        ):
            QTimer.singleShot(
                0,
                self,
                lambda rid=req_id: self._on_tier1_done(rid, ("miss", None), None),
            )
            return req_id

        from ..gui.qthreads import FnWorker

        def _tier1_work(stop) -> tuple[str, Any]:
            if stop():
                return ("cancelled", None)
            try:
                if adapter is not None:
                    res = adapter.resolve_stream_static(item, cookies=cookie_copy, stop=stop)
                    if res is not None:
                        return ("ok", res)
                    return ("miss", None)
                # No adapter provided: support direct_play_url or generic static HTTP fetch
                if item.direct_play_url:
                    safe = validate_vhub_url(item.direct_play_url)
                    headers = {"User-Agent": DEFAULT_DESKTOP_UA}
                    if item.url:
                        sp = urlsplit(item.url)
                        if sp.scheme and sp.netloc:
                            headers["Referer"] = item.url
                            headers["Origin"] = f"{sp.scheme}://{sp.netloc}"
                    cand = VhubStreamCandidate(url=safe, label=item.badge or "高清", quality="HD", is_hls=is_hls_url(safe))
                    return (
                        "ok",
                        VhubStreamResult(
                            url=safe,
                            headers=headers,
                            is_hls=cand.is_hls,
                            preview_url=item.preview_url,
                            candidates=(cand,),
                            title=item.title,
                            code=item.code or extract_av_code(item.title),
                        ),
                    )
                if not item.url:
                    return ("error", "条目缺少有效播放地址")
                generic = VhubSiteAdapter()
                html_text, final_url = generic._http_get_text(item.url, cookies=cookie_copy, stop=stop)
                res = extract_static_streams(html_text, base_url=final_url or item.url)
                return ("ok", res) if res is not None else ("miss", None)
            except VhubChallengeError as exc:
                return ("challenge", (exc.url or item.url, exc.kind))
            except Exception as exc:  # noqa: BLE001
                return ("error", str(exc))

        worker = FnWorker(_tier1_work, abandon=True)
        self._worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, rid=req_id: self._on_tier1_done(rid, res, err),
            Qt.QueuedConnection,
        )
        worker.start()
        return req_id

    def cancel(self, request_id: str = "") -> None:
        if request_id and request_id != self._active_id:
            return
        self._cleanup_active()

    def shutdown(self) -> None:
        self._cleanup_active()
        self._resolved_memory_cache.clear()

    # ------------------------------------------------------------------ internals
    def _cleanup_active(self) -> None:
        self._active_id = ""
        self._active_item = None
        self._active_adapter = None
        self._active_profile = None
        self._active_cookies = {}
        self._poll.stop()
        self._t2_html_checked = False
        self._detach_tier2_cookie_store()

        worker = self._worker
        self._worker = None
        if worker is not None:
            from ..gui.qthreads import disconnect_all, release

            disconnect_all(worker.done)
            worker.cancel()
            release(worker)

        page = self._page
        interceptor = self._interceptor
        self._page = None
        self._interceptor = None
        _teardown_hidden_page(page, interceptor)

    def _on_tier1_done(self, req_id: str, payload: Any, err: Any) -> None:
        if req_id != self._active_id:
            return
        worker = self._worker
        self._worker = None
        if worker is not None:
            from ..gui.qthreads import disconnect_all, release

            disconnect_all(worker.done)
            release(worker)

        item = self._active_item
        adapter = self._active_adapter
        if item is None:
            return

        if err:
            status, data = "error", str(err)
        elif isinstance(payload, tuple) and len(payload) == 2:
            status, data = payload
        else:
            status, data = "miss", None

        if status == "cancelled":
            return
        if status == "ok" and isinstance(data, VhubStreamResult):
            allow_lb = bool(getattr(adapter, "_allow_loopback_for_tests", False))
            try:
                safe_result = validate_stream_result_ssrf(data, allow_loopback_for_tests=allow_lb)
            except ValueError as exc:
                self._cleanup_active()
                self.failed.emit(req_id, str(exc))
                return
            self._remember_in_memory(item, safe_result)
            self._cleanup_active()
            self.resolved.emit(req_id, safe_result)
            return

        # Tier-1 missed / hit challenge / failed -> check Tier-2 WebEngine fallback
        if not webengine_available():
            self._cleanup_active()
            if status == "challenge":
                self.failed.emit(req_id, "该站点需浏览器完成验证，当前 Lite 构建不支持动态网页解析")
            else:
                msg = str(data) if (status == "error" and data) else "未提取到静态媒体流（Lite 版不支持动态嗅探）"
                self.failed.emit(req_id, msg)
            return

        if not item.url:
            self._cleanup_active()
            self.failed.emit(req_id, "条目缺少详情页地址")
            return

        allow_lb = bool(getattr(adapter, "_allow_loopback_for_tests", False))
        try:
            safe_url = validate_vhub_url(item.url, allow_loopback_for_tests=allow_lb)
        except ValueError as exc:
            self._cleanup_active()
            self.failed.emit(req_id, str(exc))
            return

        self._start_tier2(req_id, safe_url, allow_loopback=allow_lb)

    def _start_tier2(self, req_id: str, target_url: str, *, allow_loopback: bool = False) -> None:
        try:
            page, interceptor = _create_hidden_webengine_page(
                self._active_profile,
                self,
                on_media=lambda media_url, ref, rid=req_id: self._on_tier2_media(rid, media_url, ref),
                allow_loopback_for_tests=allow_loopback,
            )
        except Exception as exc:  # noqa: BLE001
            self._cleanup_active()
            self.failed.emit(req_id, f"动态解析初始化失败：{exc}")
            return

        self._page = page
        self._interceptor = interceptor
        self._attach_tier2_cookie_store(page)
        self._t2_started = time.monotonic()
        self._t2_deadline = self._t2_started + self.WEBENGINE_TIMEOUT_S
        self._t2_html_checked = False
        self._poll.start()
        page.setUrl(QUrl(target_url))

    def _attach_tier2_cookie_store(self, page: Any) -> None:
        self._detach_tier2_cookie_store()
        prof = self._active_profile
        if prof is None and page is not None:
            prof_fn = getattr(page, "profile", None)
            if callable(prof_fn):
                try:
                    prof = prof_fn()
                except Exception:  # noqa: BLE001
                    prof = None
        if prof is None:
            return
        store_fn = getattr(prof, "cookieStore", None)
        if not callable(store_fn):
            return
        try:
            store = store_fn()
        except Exception:  # noqa: BLE001
            return
        if store is None:
            return
        self._t2_cookie_store = store
        try:
            store.cookieAdded.connect(self._on_t2_cookie_added)
            store.cookieRemoved.connect(self._on_t2_cookie_removed)
            load_all = getattr(store, "loadAllCookies", None)
            if callable(load_all):
                load_all()
        except Exception:  # noqa: BLE001
            pass

    def _detach_tier2_cookie_store(self) -> None:
        store = self._t2_cookie_store
        self._t2_cookie_store = None
        self._t2_cookies.clear()
        if store is None:
            return
        for sig_name, slot in (
            ("cookieAdded", self._on_t2_cookie_added),
            ("cookieRemoved", self._on_t2_cookie_removed),
        ):
            sig = getattr(store, sig_name, None)
            if sig is not None:
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass

    def _on_t2_cookie_added(self, cookie: Any) -> None:
        if cookie is None or not self._active_id:
            return
        try:
            domain = str(cookie.domain() or "").strip().lower().lstrip(".")
            name = _decode_cookie_bytes(cookie.name()).strip()
            path = str(cookie.path() or "/").strip() or "/"
            if not domain or not name:
                return
            if _cookie_expired(cookie):
                self._t2_cookies.pop((domain, path, name), None)
                return
            value = _decode_cookie_bytes(cookie.value())
            secure = bool(cookie.isSecure()) if callable(getattr(cookie, "isSecure", None)) else False
            self._t2_cookies[(domain, path, name)] = (value, secure)
        except Exception:  # noqa: BLE001
            pass

    def _on_t2_cookie_removed(self, cookie: Any) -> None:
        if cookie is None:
            return
        try:
            domain = str(cookie.domain() or "").strip().lower().lstrip(".")
            name = _decode_cookie_bytes(cookie.name()).strip()
            path = str(cookie.path() or "/").strip() or "/"
            if domain and name:
                self._t2_cookies.pop((domain, path, name), None)
        except Exception:  # noqa: BLE001
            pass

    def _matching_tier2_cookies(self, url: str) -> dict[str, str]:
        raw = str(url or "").strip()
        if not raw or not self._t2_cookies:
            return {}
        try:
            parsed = urlsplit(raw)
        except ValueError:
            return {}
        scheme = parsed.scheme.lower()
        raw_host = parsed.hostname or ""
        try:
            host = normalize_vhub_host(raw_host) if raw_host else ""
        except ValueError:
            host = raw_host.strip().lower().rstrip(".")
        if scheme not in ("http", "https") or not host:
            return {}
        req_path = parsed.path or "/"
        is_https = scheme == "https"

        matches: list[tuple[int, int, str, str]] = []
        for (dom, cpath, cname), (val, secure) in self._t2_cookies.items():
            if secure and not is_https:
                continue
            if host != dom and not host.endswith("." + dom):
                continue
            if cpath != "/" and req_path != cpath:
                prefix = cpath if cpath.endswith("/") else cpath + "/"
                if not req_path.startswith(prefix):
                    continue
            matches.append((len(dom), len(cpath), cname, val))

        matches.sort(key=lambda entry: (entry[0], entry[1]))
        out: dict[str, str] = {}
        for _dom_len, _path_len, cname, val in matches:
            out[cname] = val
        return out

    def _merge_tier2_cookie_header(self, headers: dict[str, str] | None, media_url: str) -> dict[str, str]:
        out = dict(headers or {})
        if any(str(k).lower() == "cookie" for k in out):
            return out
        matched: dict[str, str] = {}
        if self._active_cookies and self._active_item is not None and self._active_item.url:
            m_host = _host_of(media_url)
            i_host = _host_of(self._active_item.url)
            if m_host and m_host == i_host:
                matched.update(self._active_cookies)
        matched.update(self._matching_tier2_cookies(media_url))
        if matched:
            cookie_header = "; ".join(f"{k}={v}" for k, v in matched.items() if k and v is not None)
            if cookie_header:
                out["Cookie"] = cookie_header
        return out

    def _on_tier2_media(self, req_id: str, media_url: str, referer: str) -> None:
        if req_id != self._active_id or self._active_item is None:
            return
        item = self._active_item
        adapter = self._active_adapter
        ref = referer or item.url
        headers = (
            adapter.stream_headers(media_url, referer_url=ref)
            if adapter is not None
            else self._default_headers(ref)
        )
        headers = self._merge_tier2_cookie_header(headers, media_url)
        cand = VhubStreamCandidate(
            url=media_url,
            label="HLS 高清" if is_hls_url(media_url) else "MP4 高清",
            quality="HD",
            is_hls=is_hls_url(media_url),
        )
        result = VhubStreamResult(
            url=media_url,
            headers=headers,
            is_hls=cand.is_hls,
            preview_url=item.preview_url,
            candidates=(cand,),
            title=item.title,
            code=item.code or extract_av_code(item.title),
        )
        allow_lb = bool(getattr(adapter, "_allow_loopback_for_tests", False))
        try:
            safe_result = validate_stream_result_ssrf(result, allow_loopback_for_tests=allow_lb)
        except ValueError as exc:
            self._cleanup_active()
            self.failed.emit(req_id, str(exc))
            return
        self._remember_in_memory(item, safe_result)
        self._cleanup_active()
        self.resolved.emit(req_id, safe_result)

    def _poll_tier2(self) -> None:
        if not self._active_id or self._page is None or self._active_item is None:
            self._poll.stop()
            return
        req_id = self._active_id
        now = time.monotonic()
        if now > self._t2_deadline:
            self._cleanup_active()
            self.failed.emit(req_id, "解析媒体流超时，请重试或切换其他源")
            return
        self._page.runJavaScript("document.title", lambda title, rid=req_id: self._on_tier2_title(rid, title))

    def _on_tier2_title(self, req_id: str, title: Any) -> None:
        if req_id != self._active_id or self._page is None or self._active_item is None:
            return
        elapsed = time.monotonic() - self._t2_started
        if _is_interstitial_title(str(title or "")):
            if elapsed >= self.CHALLENGE_THRESHOLD_S:
                url = self._active_item.url
                self._cleanup_active()
                self.challenge_required.emit(req_id, url, "cloudflare")
            return

        # Interstitial cleared: inspect performance resources & HTML once
        self._page.runJavaScript(
            _RESOURCE_MEDIA_JS,
            lambda payload, rid=req_id: self._on_tier2_resources(rid, payload),
        )
        if not self._t2_html_checked:
            self._t2_html_checked = True
            self._page.runJavaScript(
                "document.documentElement.outerHTML",
                lambda html, rid=req_id: self._on_tier2_html(rid, html),
            )

    def _on_tier2_resources(self, req_id: str, payload: Any) -> None:
        if req_id != self._active_id or self._active_item is None:
            return
        try:
            urls = json.loads(str(payload or "[]"))
        except ValueError:
            return
        if not isinstance(urls, list):
            return
        allow_lb = bool(getattr(self._active_adapter, "_allow_loopback_for_tests", False))
        for raw in urls:
            u = str(raw or "").strip()
            if not u or _PREVIEW_HINT_RE.search(u) or is_blocked_ad_url(u):
                continue
            if not is_direct_media_url(u):
                continue
            try:
                safe = validate_vhub_url(u, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue
            self._on_tier2_media(req_id, safe, self._active_item.url)
            return

    def _on_tier2_html(self, req_id: str, html: Any) -> None:
        if req_id != self._active_id or self._active_item is None:
            return
        text = str(html or "")
        item = self._active_item
        adapter = self._active_adapter
        challenge = detect_challenge_kind(text)
        if challenge is not None and (time.monotonic() - self._t2_started) >= self.CHALLENGE_THRESHOLD_S:
            url = item.url
            self._cleanup_active()
            self.challenge_required.emit(req_id, url, challenge)
            return
        result: VhubStreamResult | None = None
        try:
            if adapter is not None:
                result = adapter.parse_stream_html(text, item)
            if result is None and not getattr(adapter, "requires_webengine_stream", False):
                allow_lb = bool(getattr(adapter, "_allow_loopback_for_tests", False))
                headers = adapter.stream_headers("", referer_url=item.url) if adapter is not None else None
                result = extract_static_streams(
                    text,
                    base_url=item.url,
                    default_headers=headers,
                    allow_loopback_for_tests=allow_lb,
                )
        except VhubChallengeError as exc:
            url = exc.url or item.url
            kind = exc.kind
            self._cleanup_active()
            self.challenge_required.emit(req_id, url, kind)
            return
        if result is not None:
            merged_headers = self._merge_tier2_cookie_header(result.headers, result.url)
            if merged_headers != result.headers:
                result = replace(result, headers=merged_headers)
            allow_lb = bool(getattr(adapter, "_allow_loopback_for_tests", False))
            try:
                safe_result = validate_stream_result_ssrf(result, allow_loopback_for_tests=allow_lb)
            except ValueError as exc:
                self._cleanup_active()
                self.failed.emit(req_id, str(exc))
                return
            self._remember_in_memory(item, safe_result)
            self._cleanup_active()
            self.resolved.emit(req_id, safe_result)

    @staticmethod
    def _default_headers(referer_url: str) -> dict[str, str]:
        headers = {"User-Agent": DEFAULT_DESKTOP_UA}
        if referer_url:
            sp = urlsplit(referer_url)
            if sp.scheme and sp.netloc:
                headers["Referer"] = referer_url
                headers["Origin"] = f"{sp.scheme}://{sp.netloc}"
        return headers


def _get_health_tracker() -> Any:
    """Lazily resolve SiteHealthTracker without circular imports."""
    try:
        from . import vhub_registry

        return vhub_registry.health_tracker()
    except Exception:  # noqa: BLE001
        return None


def _best_mirror_for(adapter: VhubSiteAdapter | None) -> str:
    if adapter is None:
        return ""
    mirrors = tuple(getattr(adapter, "mirrors", ()) or ())
    key = str(getattr(adapter, "key", "") or "").strip()
    if key and len(mirrors) > 1:
        tracker = _get_health_tracker()
        if tracker is not None:
            try:
                best = tracker.best_mirror(key, mirrors)
                if best:
                    return best
            except Exception:  # noqa: BLE001
                pass
    return str(getattr(adapter, "active_base", "") or "").strip()


# ---------------------------------------------------------------------- VhubCatalogLoader
class VhubCatalogLoader(QObject):
    """Two-tier asynchronous catalog loader (HTTP + cookies -> silent ad-blocked WebEngine)."""

    loaded = Signal(str, object)              # (request_id, VhubCatalogPage)
    challenge_required = Signal(str, str, str)  # (request_id, url, kind)
    failed = Signal(str, str)                 # (request_id, error_text)

    POLL_MS = 600
    CHALLENGE_THRESHOLD_S = 6.0
    WEBENGINE_TIMEOUT_S = 25.0
    CATALOG_CACHE_TTL_S = 45.0
    CATALOG_CACHE_MAX = 64

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._seq = 0
        self._active_id = ""
        self._active_adapter: VhubSiteAdapter | None = None
        self._active_profile: Any = None
        self._active_category = ""
        self._active_page_num = 1
        self._active_query = ""
        self._active_base = ""
        self._active_url = ""
        self._worker: Any = None
        self._page: Any = None
        self._interceptor: Any = None
        self._t2_started = 0.0
        self._t2_deadline = 0.0
        self._t2_extracted = False
        self._cache: OrderedDict[tuple[str, str, int, str], tuple[float, VhubCatalogPage]] = OrderedDict()
        self._poll = QTimer(self)
        self._poll.setInterval(self.POLL_MS)
        self._poll.timeout.connect(self._poll_tier2)

    @staticmethod
    def _cache_key(site_key: str, category: str, page: int, query: str) -> tuple[str, str, int, str]:
        return (str(site_key or "").strip(), str(category or ""), max(1, int(page or 1)), str(query or "").strip())

    def _get_cached(self, key: tuple[str, str, int, str]) -> VhubCatalogPage | None:
        if not key[0]:
            return None
        entry = self._cache.get(key)
        if entry is None:
            return None
        ts, page_obj = entry
        if (time.monotonic() - ts) > self.CATALOG_CACHE_TTL_S:
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return page_obj

    def _put_cached(self, key: tuple[str, str, int, str], page_obj: VhubCatalogPage) -> None:
        if not key[0] or not isinstance(page_obj, VhubCatalogPage) or not page_obj.items:
            return
        self._cache[key] = (time.monotonic(), page_obj)
        self._cache.move_to_end(key)
        while len(self._cache) > self.CATALOG_CACHE_MAX:
            self._cache.popitem(last=False)

    def invalidate_cache(
        self,
        site_key: str = "",
        category: str | None = None,
        page: int | None = None,
        query: str | None = None,
    ) -> None:
        """Invalidate one cached catalog key, one site, or the entire loader cache."""
        sk = str(site_key or "").strip()
        if not sk:
            self._cache.clear()
            return
        if category is not None and page is not None and query is not None:
            self._cache.pop(self._cache_key(sk, category, page, query), None)
            return
        for k in [k for k in self._cache if k[0] == sk]:
            self._cache.pop(k, None)

    def clear_cache(self) -> None:
        self._cache.clear()

    def _emit_cached(self, req_id: str, page_obj: VhubCatalogPage) -> None:
        if req_id != self._active_id:
            return
        self._cleanup_active()
        self.loaded.emit(req_id, page_obj)

    def load_async(
        self,
        adapter: VhubSiteAdapter,
        *,
        category: str = "",
        page: int = 1,
        query: str = "",
        profile: Any = None,
        cookies: dict[str, str] | None = None,
        bypass_cache: bool = False,
    ) -> str:
        """Fetch one catalog page asynchronously; returns a unique ``request_id``."""
        self._cleanup_active()
        self._seq += 1
        req_id = f"vhub-cat-{self._seq}"
        self._active_id = req_id
        self._active_adapter = adapter
        self._active_profile = profile
        self._active_category = str(category or "")
        self._active_page_num = max(1, int(page or 1))
        self._active_query = str(query or "").strip()
        best_base = _best_mirror_for(adapter)
        self._active_base = best_base
        self._active_url = (
            adapter.build_search_url(self._active_query, page=self._active_page_num, base=best_base or None)
            if self._active_query
            else adapter.build_list_url(category=self._active_category, page=self._active_page_num, base=best_base or None)
        )

        ckey = self._cache_key(
            getattr(adapter, "key", ""),
            self._active_category,
            self._active_page_num,
            self._active_query,
        )
        if bypass_cache:
            self._cache.pop(ckey, None)
        else:
            cached = self._get_cached(ckey)
            if cached is not None:
                QTimer.singleShot(
                    0,
                    self,
                    lambda rid=req_id, pg_obj=cached: self._emit_cached(rid, pg_obj),
                )
                return req_id

        cookie_copy = dict(cookies) if cookies else None
        # Try Tier-1 HTTP off-thread when site doesn't require WebEngine OR cookies are available
        if not adapter.requires_webengine_catalog or cookie_copy:
            self._start_tier1(req_id, adapter, cookie_copy)
        else:
            QTimer.singleShot(
                0,
                self,
                lambda rid=req_id: self._fallback_to_tier2(
                    rid,
                    fallback_error="该站点需要内置浏览器抓取目录，当前 Lite 构建不支持动态网页解析",
                ),
            )
        return req_id

    def cancel(self, request_id: str = "") -> None:
        if request_id and request_id != self._active_id:
            return
        self._cleanup_active()

    def shutdown(self) -> None:
        self._cleanup_active()
        self._cache.clear()

    # ------------------------------------------------------------------ internals
    def _cleanup_active(self) -> None:
        self._active_id = ""
        self._active_adapter = None
        self._active_profile = None
        self._active_base = ""
        self._active_url = ""
        self._poll.stop()
        self._t2_extracted = False

        worker = self._worker
        self._worker = None
        if worker is not None:
            from ..gui.qthreads import disconnect_all, release

            disconnect_all(worker.done)
            worker.cancel()
            release(worker)

        page = self._page
        interceptor = self._interceptor
        self._page = None
        self._interceptor = None
        _teardown_hidden_page(page, interceptor)

    def _start_tier1(self, req_id: str, adapter: VhubSiteAdapter, cookies: dict[str, str] | None) -> None:
        from ..gui.qthreads import FnWorker

        cat = self._active_category
        pg = self._active_page_num
        qry = self._active_query
        best_base = self._active_base
        active_url = self._active_url

        def _work(stop) -> tuple[str, Any]:
            if stop():
                return ("cancelled", None)
            tracker = _get_health_tracker() if adapter.key else None
            prev_ok = (
                tracker.success_count(adapter.key)
                if (tracker is not None and hasattr(tracker, "success_count"))
                else -1
            )
            prev_fails = (
                tracker.failure_count(adapter.key, best_base)
                if (tracker is not None and best_base and hasattr(tracker, "failure_count"))
                else -1
            )
            t0 = time.perf_counter()
            try:
                catalog = adapter.fetch_catalog(category=cat, page=pg, query=qry, cookies=cookies, stop=stop)
                if (
                    tracker is not None
                    and adapter.key
                    and prev_ok >= 0
                    and tracker.success_count(adapter.key) == prev_ok
                ):
                    elapsed_ms = max(1, int(round((time.perf_counter() - t0) * 1000.0)))
                    tracker.record_success(adapter.key, best_base, elapsed_ms)
                return ("ok", catalog)
            except VhubChallengeError as exc:
                if (
                    tracker is not None
                    and adapter.key
                    and best_base
                    and not stop()
                    and prev_fails >= 0
                    and tracker.failure_count(adapter.key, best_base) == prev_fails
                ):
                    tracker.record_failure(adapter.key, best_base, f"challenge:{exc.kind}")
                return ("challenge", (exc.url or active_url, exc.kind))
            except Exception as exc:  # noqa: BLE001
                if (
                    tracker is not None
                    and adapter.key
                    and best_base
                    and not stop()
                    and prev_fails >= 0
                    and tracker.failure_count(adapter.key, best_base) == prev_fails
                ):
                    tracker.record_failure(adapter.key, best_base, str(exc)[:120])
                return ("error", str(exc))

        worker = FnWorker(_work, abandon=True)
        self._worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, rid=req_id: self._on_tier1_done(rid, res, err),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_tier1_done(self, req_id: str, payload: Any, err: Any) -> None:
        if req_id != self._active_id:
            return
        worker = self._worker
        self._worker = None
        if worker is not None:
            from ..gui.qthreads import disconnect_all, release

            disconnect_all(worker.done)
            release(worker)

        adapter = self._active_adapter
        if adapter is None:
            return

        if err:
            status, data = "error", str(err)
        elif isinstance(payload, tuple) and len(payload) == 2:
            status, data = payload
        else:
            status, data = "error", "目录解析返回空结果"

        if status == "cancelled":
            return
        if status == "ok" and isinstance(data, VhubCatalogPage):
            filtered = filter_compliant_catalog_page(data)
            if filtered.items or not adapter.requires_webengine_catalog:
                ckey = self._cache_key(
                    getattr(adapter, "key", ""),
                    self._active_category,
                    self._active_page_num,
                    self._active_query,
                )
                self._put_cached(ckey, filtered)
                self._cleanup_active()
                self.loaded.emit(req_id, filtered)
                return
            # WebEngine-preferring site returned 0 cards over HTTP -> try Tier-2
            self._fallback_to_tier2(req_id, fallback_error="未解析到目录条目")
            return

        if status == "challenge":
            self._fallback_to_tier2(
                req_id,
                fallback_error="站点需要验证，当前 Lite 构建不支持内置浏览器验证",
                challenge_info=data,
            )
            return

        if adapter.requires_webengine_catalog:
            self._fallback_to_tier2(req_id, fallback_error=str(data or "目录载入失败"))
            return

        self._cleanup_active()
        self.failed.emit(req_id, str(data or "目录载入失败"))

    def _fallback_to_tier2(
        self,
        req_id: str,
        *,
        fallback_error: str,
        challenge_info: Any = None,
    ) -> None:
        if req_id != self._active_id or self._active_adapter is None:
            return
        adapter = self._active_adapter
        if not webengine_available():
            self._cleanup_active()
            self.failed.emit(req_id, fallback_error)
            return

        allow_lb = bool(getattr(adapter, "_allow_loopback_for_tests", False))
        target = self._active_url or (challenge_info[0] if isinstance(challenge_info, tuple) else "")
        try:
            safe_url = validate_vhub_url(target, allow_loopback_for_tests=allow_lb)
        except ValueError as exc:
            self._cleanup_active()
            self.failed.emit(req_id, str(exc))
            return

        try:
            page, interceptor = _create_hidden_webengine_page(
                self._active_profile,
                self,
                on_media=None,
                allow_loopback_for_tests=allow_lb,
            )
        except Exception as exc:  # noqa: BLE001
            self._cleanup_active()
            self.failed.emit(req_id, f"目录浏览器初始化失败：{exc}")
            return

        self._page = page
        self._interceptor = interceptor
        self._t2_started = time.monotonic()
        self._t2_deadline = self._t2_started + self.WEBENGINE_TIMEOUT_S
        self._t2_extracted = False
        self._poll.start()
        page.setUrl(QUrl(safe_url))

    def _poll_tier2(self) -> None:
        if not self._active_id or self._page is None or self._active_adapter is None:
            self._poll.stop()
            return
        req_id = self._active_id
        if time.monotonic() > self._t2_deadline:
            self._cleanup_active()
            self.failed.emit(req_id, "加载目录超时，请重试或切换源")
            return
        self._page.runJavaScript("document.title", lambda title, rid=req_id: self._on_tier2_title(rid, title))

    def _on_tier2_title(self, req_id: str, title: Any) -> None:
        if req_id != self._active_id or self._page is None or self._active_adapter is None or self._t2_extracted:
            return
        elapsed = time.monotonic() - self._t2_started
        if _is_interstitial_title(str(title or "")):
            if elapsed >= self.CHALLENGE_THRESHOLD_S:
                url = self._active_url
                self._cleanup_active()
                self.challenge_required.emit(req_id, url, "cloudflare")
            return

        self._t2_extracted = True
        self._poll.stop()
        js = self._active_adapter.catalog_js()
        if js:
            self._page.runJavaScript(js, lambda payload, rid=req_id: self._on_tier2_js(rid, payload))
        else:
            self._page.runJavaScript(
                "document.documentElement.outerHTML",
                lambda html, rid=req_id: self._on_tier2_html(rid, html),
            )

    def _on_tier2_js(self, req_id: str, payload: Any) -> None:
        if req_id != self._active_id or self._active_adapter is None:
            return
        adapter = self._active_adapter
        active_base = self._active_base
        elapsed_ms = max(1, int(round((time.monotonic() - self._t2_started) * 1000.0)))
        parsed = adapter.parse_catalog_js(
            payload,
            base_url=self._active_url,
            page=self._active_page_num,
        )
        if parsed is not None and parsed.items:
            filtered = filter_compliant_catalog_page(parsed)
            if adapter.key:
                tracker = _get_health_tracker()
                if tracker is not None:
                    tracker.record_success(adapter.key, active_base, elapsed_ms)
            ckey = self._cache_key(
                getattr(adapter, "key", ""),
                self._active_category,
                self._active_page_num,
                self._active_query,
            )
            self._put_cached(ckey, filtered)
            self._cleanup_active()
            self.loaded.emit(req_id, filtered)
            return
        if self._page is None:
            self._cleanup_active()
            self.failed.emit(req_id, "未解析到目录条目")
            return
        self._page.runJavaScript(
            "document.documentElement.outerHTML",
            lambda html, rid=req_id: self._on_tier2_html(rid, html),
        )

    def _on_tier2_html(self, req_id: str, html: Any) -> None:
        if req_id != self._active_id or self._active_adapter is None:
            return
        adapter = self._active_adapter
        active_base = self._active_base
        elapsed_ms = max(1, int(round((time.monotonic() - self._t2_started) * 1000.0)))
        text = str(html or "")
        challenge = detect_challenge_kind(text)
        if challenge is not None:
            url = self._active_url
            self._cleanup_active()
            self.challenge_required.emit(req_id, url, challenge)
            return
        catalog = filter_compliant_catalog_page(
            adapter.parse_catalog_html(
                text,
                base_url=self._active_url,
                page=self._active_page_num,
            )
        )
        if adapter.key:
            tracker = _get_health_tracker()
            if tracker is not None:
                tracker.record_success(adapter.key, active_base, elapsed_ms)
        ckey = self._cache_key(
            getattr(adapter, "key", ""),
            self._active_category,
            self._active_page_num,
            self._active_query,
        )
        self._put_cached(ckey, catalog)
        self._cleanup_active()
        self.loaded.emit(req_id, catalog)


_ensure_maccms_adapter_xml_compatible()

__all__ = [
    "AD_AND_POPUP_DOMAIN_BLOCKLIST",
    "RESOLVER_HTTP_POOL_CONNECTIONS",
    "RESOLVER_HTTP_POOL_MAXSIZE",
    "VHUB_HTTP_POOL_CONNECTIONS",
    "VHUB_HTTP_POOL_MAXSIZE",
    "VhubCatalogLoader",
    "VhubStreamResolver",
    "build_adaptive_header_fallbacks",
    "detect_disguised_ts_playlist",
    "extract_static_streams",
    "find_ts_sync_offset",
    "get_vhub_http_session",
    "get_vhub_resolver_session",
    "is_blocked_ad_url",
    "is_disguised_ts_segment",
    "is_maccms_xml_text",
    "normalize_ts_segment_bytes",
    "parse_maccms_payload_dict",
    "parse_maccms_xml_payload",
    "probe_and_normalize_ts_segment",
    "resolve_adaptive_stream_headers",
    "shutdown_all_hidden_pages",
    "strip_disguised_image_ts_header",
    "unpack_dean_edwards",
    "validate_stream_result_ssrf",
    "webengine_available",
]
