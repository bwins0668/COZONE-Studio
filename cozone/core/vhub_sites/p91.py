"""91porn (p91) static HTML site adapter for 聚合视频 (vhub).

Pure Python stdlib + ``cozone.core.vhub_models`` (lazy ``requests`` inside
``VhubSiteAdapter._http_get_text``) — zero ``bs4``/``lxml`` and zero
``PySide6``/``QtWebEngine`` imports, so both Full and Lite builds work cleanly.

Verified against public anonymous categories (``rf``/``top``/``hd``/``mf``/
``long``) across ``https://91porn.com`` and ``https://www.91porn.com``,
supporting static ``strencode2`` / ``strencode`` / Video.js ``player.src``
stream decoding and 91porn's 2026-11-04 XOR/hex/base64 title-loader decoder.
"""
from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import replace
from html import unescape as html_unescape
from html.parser import HTMLParser
import re
import time
from typing import Any
from urllib.parse import parse_qs, parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

from ..vhub_models import (
    DEFAULT_DESKTOP_UA,
    VhubCatalogPage,
    VhubCategory,
    VhubChallengeError,
    VhubSiteAdapter,
    VhubStreamCandidate,
    VhubStreamResult,
    VhubSubtitleTrack,
    VhubVideoItem,
    _get_health_tracker,
    detect_challenge_kind,
    extract_av_code,
    is_compliant_vhub_text,
    is_direct_media_url,
    is_hls_url,
    normalize_relative_url,
    validate_vhub_url,
)

P91_MIRRORS: tuple[str, ...] = ("https://91porn.com",)
FALLBACK_MIRRORS: tuple[str, ...] = ("https://www.91porn.com",)
#: Ordered candidate mirror pool: primary ``91porn.com`` first, ``www.91porn.com`` second.
CANDIDATE_MIRRORS: tuple[str, ...] = (
    "https://91porn.com",
    "https://www.91porn.com",
)

P91_CATEGORIES: tuple[VhubCategory, ...] = (
    VhubCategory(key="rf", label="最近加精", path_or_tid="/v.php?category=rf&viewtype=basic"),
    VhubCategory(key="top", label="本月最热", path_or_tid="/v.php?category=top&viewtype=basic"),
    VhubCategory(key="hd", label="高清专区", path_or_tid="/v.php?category=hd&viewtype=basic"),
    VhubCategory(key="mf", label="收藏最多", path_or_tid="/v.php?category=mf&viewtype=basic"),
    VhubCategory(key="long", label="长片专区", path_or_tid="/v.php?category=long&viewtype=basic"),
)

_CATEGORY_MAP: dict[str, VhubCategory] = {c.key: c for c in P91_CATEGORIES}

DEFAULT_LANGUAGE_COOKIES: dict[str, str] = {"language": "cn_CN"}

_VOID_TAGS: frozenset[str] = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)

_STYLE_BLOCK_RE = re.compile(r"<style\b[^>]*>(.*?)</style>", re.IGNORECASE | re.DOTALL)
_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]+)\}", re.DOTALL)
_CSS_DISPLAY_NONE_RE = re.compile(r"\bdisplay\s*:\s*none\b", re.IGNORECASE)
_SIMPLE_CLASS_SEL_RE = re.compile(r"^\.([A-Za-z_][A-Za-z0-9_-]*)$")
_INLINE_DISPLAY_NONE_RE = re.compile(r"\bdisplay\s*:\s*none\b", re.IGNORECASE)

_WS_RE = re.compile(r"\s+")
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_ZW_VARIATION_RE = re.compile(r"[\u200B-\u200D\uFE00-\uFE0F\uFEFF]+")
_LOGO_OR_ICON_RE = re.compile(r"(?:logo|favicon|avatar|icon|sprite|banner|spinner|like\.png|dislike\.png)", re.I)

_STRENCODE2_RE = re.compile(
    r"""strencode2\s*\(\s*(?:atob\s*\(\s*)?(['"`])(.*?)\1\s*\)?\s*\)""",
    re.IGNORECASE | re.DOTALL,
)
_STRENCODE_RE = re.compile(
    r"""strencode\s*\(\s*(['"])([^'"]+)\1\s*,\s*(['"])([^'"]*)\3""",
    re.IGNORECASE | re.DOTALL,
)
_PLAYER_SRC_CALL_RE = re.compile(
    r"""(?:player\.src|loadSource|attachSource)\s*\(\s*(?:\[\s*)?(?:\{[^{}]*?\bsrc\s*:\s*)?(['"])([^'"\r\n<>]{8,2048})\1""",
    re.IGNORECASE | re.DOTALL,
)
_JS_STREAM_VAR_RE = re.compile(
    r"""\b(?:hlsUrl|hls_url|videoSrc|video_src|mp4Url|mp4_url|streamUrl)\s*=\s*(['"])([^'"\r\n<>]{8,2048})\1""",
    re.IGNORECASE,
)
_SCRIPT_BODY_RE = re.compile(r"<script\b[^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL)
_PREROLL_BLOCK_RE = re.compile(r"\.?\s*preroll\s*\(\s*\{.*?\}\s*\)", re.IGNORECASE | re.DOTALL)
_QUOTED_MEDIA_URL_RE = re.compile(
    r"""(['"])((?:https?:(?:\\?/|\\u002[fF]){2}|(?:\\?/|\\u002[fF]){2})[^'"\r\n<>\s]{8,2048})\1""",
    re.IGNORECASE,
)
_BARE_SOURCE_SRC_RE = re.compile(r"""\bsrc\s*=\s*(['"])([^'"\r\n<>]{8,2048})\1""", re.IGNORECASE)
_PREVIEW_HINT_RE = re.compile(
    r"(?:(?:^|[/_\-.])(?:preview|trailer|sample|teaser|freepv)(?:[/_\-.]|$)|preview\.mp4)",
    re.IGNORECASE,
)
_NON_MEDIA_EXT_RE = re.compile(
    r"\.(?:jpe?g|png|gif|webp|avif|svg|ico|css|m?js|woff2?|ttf|eot|html?|php\b|json|xml|txt)$",
    re.IGNORECASE,
)

#: 2026-11-04 91porn obfuscated title loader: ``var m=1,id="x",at="data-a",k="key";``
_TITLE_LOADER_VARS_RE = re.compile(
    r"""\bvar\s+m\s*=\s*(\d+)\s*,\s*id\s*=\s*(['"])([^'"]*)\2\s*,\s*at\s*=\s*(['"])([^'"]*)\4\s*,\s*k\s*=\s*(['"])([^'"]*)\6""",
    re.IGNORECASE,
)
_ATTR_KV_RE = re.compile(r"""([a-zA-Z0-9_:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")

_AD_HOST_SUFFIXES: tuple[str, ...] = (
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
    "juicyads.com",
    "jads.co",
    "trafficjunky.net",
    "trafficjunky.com",
    "tsyndicate.com",
    "popads.net",
    "popcash.net",
    "adsterra.com",
    "myavlive.com",
    "stripchat.com",
    "chaturbate.com",
    "bongacams.com",
    "clickadu.com",
    "propellerads.com",
    "hilltopads.net",
    "hilltopads.com",
    "fans.91selfie.com",
    "2wh5tb.com",
    "xo4ivo.com",
    "zc74gs.com",
    "qpe27.top",
    "gjkxjksalgsda.academy",
    "tronmaster.academy",
)
_AD_URL_PATH_RE = re.compile(
    r"(?:/ad-i18n-dsp/|/preroll/|/vast/|/ads?/|ad_video|kwai\.net/bs2/ad-)",
    re.IGNORECASE,
)

_PAGING_DIV_RE = re.compile(r'<div\b[^>]*id=["\']paging["\'][^>]*>(.*?)</div>\s*</div>', re.IGNORECASE | re.DOTALL)
_NEXT_ARROW_RE = re.compile(r"(?:&raquo;|»|下一页|rel=['\"]next['\"])", re.IGNORECASE)
_DETAIL_H4_RE = re.compile(
    r"""<h4\b[^>]*class=["'][^"']*login_register_header[^"']*["'][^>]*>(.*?)</h4>""",
    re.IGNORECASE | re.DOTALL,
)
_DETAIL_H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
_OG_TITLE_RE = re.compile(
    r"""<meta\b[^>]*property=["']og:title["'][^>]*content=["']([^"']+)["']""",
    re.IGNORECASE,
)
_SECTION_HEADER_TITLES: frozenset[str] = frozenset({"视频信息", "此视频留言", "本月热播中", "91porn"})


def _clean_text(raw: str, *, max_len: int = 200) -> str:
    txt = html_unescape(_TAG_STRIP_RE.sub("", str(raw or "")))
    txt = _ZW_VARIATION_RE.sub("", txt).strip()
    return _WS_RE.sub(" ", txt)[:max_len]


def _unescape_js_url(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    s = s.replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/")
    s = s.replace("\\u0026", "&").replace("\\u003d", "=").replace("\\u003D", "=")
    return html_unescape(s).strip()


def _rewrite_origin(url: str, base_mirror: str) -> str:
    sp = urlsplit(url)
    mb = urlsplit(base_mirror)
    if not mb.scheme or not mb.netloc:
        return url
    return urlunsplit((mb.scheme, mb.netloc, sp.path, sp.query, sp.fragment))


def _is_ad_or_preroll_url(url: str) -> bool:
    raw = str(url or "").strip()
    if not raw:
        return False
    if _AD_URL_PATH_RE.search(raw):
        return True
    try:
        host = (urlsplit(raw).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return True
    if not host:
        return False
    for dom in _AD_HOST_SUFFIXES:
        if host == dom or host.endswith("." + dom):
            return True
    return False


def decode_strencode2(encoded: str) -> str:
    """Decode 91porn ``strencode2(...)`` percent-encoded (or base64-wrapped) ``<source>`` HTML snippet."""
    raw = str(encoded or "").strip()
    if not raw:
        return ""
    decoded = unquote(raw)
    if "<" not in decoded and ("%3c" in decoded.lower() or "%3e" in decoded.lower()):
        decoded = unquote(decoded)
    if "<" not in decoded and "src=" not in decoded.lower() and re.fullmatch(r"[A-Za-z0-9+/=\s]{16,}", raw):
        try:
            b64_txt = unquote(base64.b64decode(raw).decode("utf-8", errors="ignore"))
            if "<" in b64_txt or "http" in b64_txt.lower():
                decoded = b64_txt
        except Exception:  # noqa: BLE001
            pass
    return decoded


def decode_strencode(encoded: str, key: str = "") -> str:
    """Decode legacy 91porn ``strencode(encoded, key)`` base64/XOR payload."""
    raw_str = str(encoded or "").strip()
    if not raw_str:
        return ""
    try:
        raw_bytes = base64.b64decode(raw_str)
    except Exception:  # noqa: BLE001
        return ""
    if not key:
        return raw_bytes.decode("utf-8", errors="ignore")
    key_bytes = key.encode("utf-8")
    xored = bytes(b ^ key_bytes[i % len(key_bytes)] for i, b in enumerate(raw_bytes))
    try:
        return base64.b64decode(xored).decode("utf-8", errors="ignore")
    except Exception:  # noqa: BLE001
        return xored.decode("utf-8", errors="ignore")


def decode_p91_title_loader(html: str) -> str:
    """Decode 91porn's 2026-11-04 obfuscated title-loader payload if active on ``html``.

    Supports modes ``m=0/3`` (base64 + XOR), ``m=1`` (hex + XOR),
    ``m=2`` (reversed base64 + XOR), and ``m=4`` (reversed post-base64 + XOR).
    """
    doc = str(html or "")
    m_vars = _TITLE_LOADER_VARS_RE.search(doc)
    if not m_vars:
        return ""
    mode = int(m_vars.group(1))
    elem_id = m_vars.group(3).strip()
    attr_name = m_vars.group(5).strip().lower()
    xor_key = m_vars.group(7)
    if not elem_id or not attr_name:
        return ""

    tag_re = re.compile(
        rf"""<[a-zA-Z0-9]+\b[^>]*\bid\s*=\s*(['"]){re.escape(elem_id)}\1[^>]*>""",
        re.IGNORECASE,
    )
    m_tag = tag_re.search(doc)
    if not m_tag:
        return ""
    attrs: dict[str, str] = {}
    for ma in _ATTR_KV_RE.finditer(m_tag.group(0)):
        val = ma.group(2) if ma.group(2) is not None else (ma.group(3) or "")
        attrs[ma.group(1).lower()] = html_unescape(val).strip()

    cipher = attrs.get(attr_name, "")
    if not cipher:
        return ""

    try:
        if mode == 1:
            raw_bytes = bytes.fromhex(cipher)
        elif mode == 2:
            raw_bytes = base64.b64decode(cipher[::-1])
        elif mode == 4:
            raw_bytes = base64.b64decode(cipher)[::-1]
        else:
            raw_bytes = base64.b64decode(cipher)
    except Exception:  # noqa: BLE001
        return ""

    if xor_key:
        key_bytes = [ord(ch) & 0xFF for ch in xor_key]
        klen = len(key_bytes)
        raw_bytes = bytes(b ^ key_bytes[idx % klen] for idx, b in enumerate(raw_bytes))

    decoded = raw_bytes.decode("utf-8", errors="ignore")
    return _clean_text(decoded, max_len=200)


def _extract_hidden_css_classes(html: str) -> set[str]:
    """Detect simple CSS classes hidden with ``display: none`` (e.g. decoy ``.col-lg-8``)."""
    hidden: set[str] = set()
    for style_match in _STYLE_BLOCK_RE.finditer(html):
        css = style_match.group(1)
        for rule_match in _CSS_RULE_RE.finditer(css):
            selectors, body = rule_match.group(1), rule_match.group(2)
            if not _CSS_DISPLAY_NONE_RE.search(body):
                continue
            for sel in selectors.split(","):
                m = _SIMPLE_CLASS_SEL_RE.match(sel.strip())
                if m:
                    hidden.add(m.group(1))
    return hidden


def _extract_viewkey(url: str) -> str:
    try:
        qs = parse_qs(urlsplit(url).query)
    except ValueError:
        return ""
    vals = qs.get("viewkey") or qs.get("VID") or []
    return str(vals[0]).strip() if vals else ""


class _P91CatalogParser(HTMLParser):
    """Stdlib HTML parser for 91porn video cards (skips CSS-hidden anti-scraper decoys)."""

    def __init__(self, hidden_classes: set[str]) -> None:
        super().__init__(convert_charrefs=True)
        self._hidden_classes = hidden_classes
        self._stack: list[tuple[str, bool]] = []
        self._hidden_depth = 0

        # Active video card anchor state
        self._in_card_a = False
        self._card_a_depth = 0
        self._card_href = ""
        self._card_a_title = ""
        self._card_cover = ""
        self._card_img_alt = ""
        self._card_duration_buf: list[str] = []
        self._card_hd_buf: list[str] = []
        self._card_ori_buf: list[str] = []
        self._card_title_buf: list[str] = []
        self._card_fallback_buf: list[str] = []

        self._overlay_depth = 0
        self._duration_depth = 0
        self._hd_depth = 0
        self._ori_depth = 0
        self._title_depth = 0

        self.cards: list[dict[str, str]] = []

    def _is_hidden_attrs(self, amap: dict[str, str]) -> bool:
        if "hidden" in amap:
            return True
        style = amap.get("style", "")
        if style and _INLINE_DISPLAY_NONE_RE.search(style):
            return True
        cls_tokens = amap.get("class", "").split()
        if cls_tokens and self._hidden_classes.intersection(cls_tokens):
            return True
        return False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
        is_hidden_node = self._is_hidden_attrs(amap)

        if t not in _VOID_TAGS:
            self._stack.append((t, is_hidden_node))
            if is_hidden_node:
                self._hidden_depth += 1

        if self._hidden_depth > 0 or is_hidden_node:
            return

        cls_set = set(amap.get("class", "").split())

        if t == "a" and not self._in_card_a:
            href = amap.get("href", "")
            if href and ("view_video.php" in href or "viewkey=" in href):
                self._in_card_a = True
                self._card_a_depth = len(self._stack)
                self._card_href = href
                self._card_a_title = amap.get("title", "")
                self._card_cover = ""
                self._card_img_alt = ""
                self._card_duration_buf = []
                self._card_hd_buf = []
                self._card_ori_buf = []
                self._card_title_buf = []
                self._card_fallback_buf = []
                self._overlay_depth = 0
                self._duration_depth = 0
                self._hd_depth = 0
                self._ori_depth = 0
                self._title_depth = 0
            return

        if not self._in_card_a:
            return

        if t == "img" and not self._card_cover:
            src = (
                amap.get("data-original")
                or amap.get("data-src")
                or amap.get("data-lazy-src")
                or amap.get("src")
                or ""
            )
            if src and not src.startswith("data:") and not _LOGO_OR_ICON_RE.search(src):
                self._card_cover = src
                self._card_img_alt = amap.get("alt", "")
        elif t != "img":
            depth = len(self._stack)
            if "thumb-overlay" in cls_set and self._overlay_depth == 0:
                self._overlay_depth = depth
            if "duration" in cls_set and self._duration_depth == 0:
                self._duration_depth = depth
            if "hd-text-icon" in cls_set and self._hd_depth == 0:
                self._hd_depth = depth
            if "original-text-icon" in cls_set and self._ori_depth == 0:
                self._ori_depth = depth
            if (t == "bdi" or "video-title" in cls_set) and self._title_depth == 0:
                self._title_depth = depth

    def handle_data(self, data: str) -> None:
        if not self._in_card_a or self._hidden_depth > 0 or not data:
            return
        if self._duration_depth > 0:
            self._card_duration_buf.append(data)
        elif self._hd_depth > 0:
            self._card_hd_buf.append(data)
        elif self._ori_depth > 0:
            self._card_ori_buf.append(data)
        elif self._title_depth > 0:
            self._card_title_buf.append(data)
        elif self._overlay_depth == 0:
            self._card_fallback_buf.append(data)

    def _finalize_card(self) -> None:
        if self._card_href and self._card_cover:
            title = (
                _clean_text("".join(self._card_title_buf), max_len=180)
                or _clean_text(self._card_a_title, max_len=180)
                or _clean_text(self._card_img_alt, max_len=180)
                or _clean_text("".join(self._card_fallback_buf), max_len=180)
            )
            duration = _clean_text("".join(self._card_duration_buf), max_len=24)
            hd_txt = _clean_text("".join(self._card_hd_buf), max_len=12).upper()
            ori_txt = _clean_text("".join(self._card_ori_buf), max_len=12)
            self.cards.append(
                {
                    "href": self._card_href,
                    "cover": self._card_cover,
                    "title": title,
                    "duration": duration,
                    "hd": hd_txt,
                    "original": ori_txt,
                }
            )
        self._in_card_a = False
        self._card_a_depth = 0
        self._overlay_depth = 0
        self._duration_depth = 0
        self._hd_depth = 0
        self._ori_depth = 0
        self._title_depth = 0

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _VOID_TAGS or not self._stack:
            return

        # Find closest matching open tag (bounded lookback to tolerate sloppy HTML)
        match_idx = -1
        floor = max(0, len(self._stack) - 24)
        for idx in range(len(self._stack) - 1, floor - 1, -1):
            if self._stack[idx][0] == t:
                match_idx = idx
                break
        if match_idx < 0:
            return

        while len(self._stack) > match_idx:
            cur_depth = len(self._stack)
            if self._in_card_a:
                if cur_depth == self._title_depth:
                    self._title_depth = 0
                if cur_depth == self._ori_depth:
                    self._ori_depth = 0
                if cur_depth == self._hd_depth:
                    self._hd_depth = 0
                if cur_depth == self._duration_depth:
                    self._duration_depth = 0
                if cur_depth == self._overlay_depth:
                    self._overlay_depth = 0
                if cur_depth == self._card_a_depth:
                    self._finalize_card()
            _popped_tag, was_hidden = self._stack.pop()
            if was_hidden and self._hidden_depth > 0:
                self._hidden_depth -= 1


class _P91MediaTagParser(HTMLParser):
    """Extract active ``<video>``/``<source>``/``<track>`` tags (ignores HTML comments)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.media_urls: list[tuple[str, str]] = []
        self.subtitles: list[tuple[str, str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
        if t in ("video", "source"):
            hint = " ".join(
                amap.get(k, "") for k in ("label", "title", "type", "data-quality", "res") if amap.get(k)
            )
            for attr in ("src", "data-src", "data-hls-url", "data-video-url"):
                val = amap.get(attr, "")
                if val:
                    self.media_urls.append((hint, val))
        elif t == "track":
            kind = amap.get("kind", "subtitles").lower()
            src = amap.get("src", "")
            if src and kind in ("subtitles", "captions", ""):
                lang = amap.get("srclang", "") or "und"
                label = amap.get("label", "") or lang
                self.subtitles.append((lang, label, src))


def _format_badge(hd: str, original: str) -> str:
    hd_clean = hd.strip()
    is_orig = bool(original.strip())
    if hd_clean and is_orig:
        return f"{hd_clean} · 原创"
    if hd_clean:
        return hd_clean
    if is_orig:
        return "原创"
    return ""


def _classify_stream_candidate(url: str, hint: str = "") -> tuple[int, str, str]:
    low_hint = f"{hint} {url}".lower()
    hls = is_hls_url(url)
    if re.search(r"(?:2160p|4k|uhd)", low_hint):
        return (90 if hls else 75, "4K", "4K")
    if re.search(r"(?:1080p|fhd|mp4hd)", low_hint):
        return (80 if hls else 68, "1080P" if "1080" in low_hint else "高清 MP4", "1080P" if "1080" in low_hint else "HD")
    if re.search(r"(?:720p|hd\b)", low_hint):
        return (72 if hls else 60, "720P" if "720" in low_hint else "高清", "720P" if "720" in low_hint else "HD")
    if re.search(r"(?:480p|sd\b)", low_hint):
        return (55 if hls else 45, "480P", "480P")
    return (70 if hls else 55, "HLS 高清" if hls else "MP4 标清", "HD")


def _extract_detail_title(html: str) -> str:
    # 1. Check 2026-11-04 XOR/hex/base64 title-loader payload first
    loader_title = decode_p91_title_loader(html)
    if loader_title and loader_title not in _SECTION_HEADER_TITLES:
        return loader_title

    for m in _DETAIL_H4_RE.finditer(html):
        txt = _clean_text(m.group(1), max_len=200)
        if txt and txt not in _SECTION_HEADER_TITLES:
            return txt
    for pattern in (_DETAIL_H1_RE, _OG_TITLE_RE):
        m = pattern.search(html)
        if m:
            txt = _clean_text(m.group(1), max_len=200)
            if txt and txt not in _SECTION_HEADER_TITLES:
                return txt
    return ""


class P91Adapter(VhubSiteAdapter):
    """91porn static catalog & ``strencode2`` stream adapter (Lite-compatible)."""

    key: str = "p91"
    title: str = "91porn"
    mirrors: tuple[str, ...] = P91_MIRRORS
    fallback_mirrors: tuple[str, ...] = FALLBACK_MIRRORS
    requires_webengine_catalog: bool = False
    requires_webengine_stream: bool = False
    timeout: float = 10.0

    def __init__(
        self,
        *,
        mirrors: tuple[str, ...] | None = None,
        allow_loopback_for_tests: bool = False,
    ) -> None:
        self._allow_loopback_for_tests = bool(allow_loopback_for_tests)
        if mirrors:
            cleaned = tuple(str(m).strip().rstrip("/") for m in mirrors if str(m or "").strip())
            if cleaned:
                self.mirrors = cleaned

    def _candidate_pool(self) -> tuple[str, ...]:
        cur = tuple(str(m).strip().rstrip("/") for m in (self.mirrors or ()) if str(m or "").strip())
        if cur == P91_MIRRORS:
            return CANDIDATE_MIRRORS
        return cur

    def _ordered_mirrors(self) -> tuple[str, ...]:
        pool = self._candidate_pool()
        if len(pool) <= 1 or not self.key:
            return pool
        tracker = _get_health_tracker()
        if tracker is not None:
            try:
                ordered = tracker.ordered_mirrors(self.key, pool)
                if ordered:
                    return tuple(ordered)
            except Exception:  # noqa: BLE001
                pass
        return pool

    def _matching_mirror_base(self, url: str) -> str:
        if not url:
            return ""
        try:
            u_netloc = (urlsplit(url).netloc or "").lower()
        except ValueError:
            return ""
        if not u_netloc:
            return ""
        for mirror in self._candidate_pool():
            try:
                if (urlsplit(mirror).netloc or "").lower() == u_netloc:
                    return mirror
            except ValueError:
                continue
        return ""

    def _merge_cookies(self, cookies: dict[str, str] | None) -> dict[str, str]:
        merged = dict(DEFAULT_LANGUAGE_COOKIES)
        if cookies:
            merged.update({str(k): str(v) for k, v in cookies.items() if k and v is not None})
        return merged

    def categories(self) -> list[VhubCategory]:
        return list(P91_CATEGORIES)

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base).rstrip("/")
        pg = max(1, int(page or 1))
        cat_raw = str(category or "").strip()
        if not cat_raw or cat_raw == "all":
            cat_raw = P91_CATEGORIES[0].key

        if cat_raw in _CATEGORY_MAP:
            path_or_tid = _CATEGORY_MAP[cat_raw].path_or_tid
        elif cat_raw.startswith("/"):
            path_or_tid = cat_raw
        else:
            path_or_tid = f"/v.php?category={quote(cat_raw, safe='')}&viewtype=basic"

        sp = urlsplit(f"{root}{path_or_tid}")
        params = [(k, v) for k, v in parse_qsl(sp.query, keep_blank_values=True) if k.lower() != "page"]
        params.append(("page", str(pg)))
        return urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode(params), ""))

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base).rstrip("/")
        pg = max(1, int(page or 1))
        q_raw = str(query or "").strip()
        if not q_raw:
            return self.build_list_url(page=pg, base=root)
        q = quote(q_raw, safe="")
        return f"{root}/search_result.php?search_id={q}&search_type=search_videos&page={pg}"

    def fetch_catalog(
        self,
        category: str = "",
        page: int = 1,
        *,
        query: str = "",
        session: Any = None,
        cookies: dict[str, str] | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> VhubCatalogPage:
        """Fetch catalog HTML with Simplified Chinese ``language=cn_CN`` cookie & ``Accept-Language``."""
        return super().fetch_catalog(
            category=category,
            page=page,
            query=query,
            session=session,
            cookies=self._merge_cookies(cookies),
            stop=stop,
        )

    def resolve_stream_static(
        self,
        item: VhubVideoItem,
        *,
        session: Any = None,
        cookies: dict[str, str] | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> VhubStreamResult | None:
        """Fetch detail HTML with ``language=cn_CN`` cookie and mirror failover, statically decoding stream URL."""
        merged_cookies = self._merge_cookies(cookies)
        if item.direct_play_url:
            return super().resolve_stream_static(item, session=session, cookies=merged_cookies, stop=stop)
        if not item.url:
            return None

        matched_base = self._matching_mirror_base(item.url)
        ordered = self._ordered_mirrors() if matched_base else ()
        if len(ordered) <= 1:
            return super().resolve_stream_static(item, session=session, cookies=merged_cookies, stop=stop)

        tracker = _get_health_tracker() if self.key else None
        item_failed = bool(
            tracker is not None
            and hasattr(tracker, "failure_count")
            and tracker.failure_count(self.key, matched_base) > 0
        )
        attempt_bases = list(ordered)
        if not item_failed and matched_base in attempt_bases:
            attempt_bases.remove(matched_base)
            attempt_bases.insert(0, matched_base)

        last_exc: Exception | None = None
        last_challenge: VhubChallengeError | None = None
        for idx, base in enumerate(attempt_bases):
            if stop is not None and stop():
                break
            target_url = item.url if base == matched_base else _rewrite_origin(item.url, base)
            t0 = time.perf_counter()
            try:
                html_text, final_url = self._http_get_text(
                    target_url,
                    session=session,
                    cookies=merged_cookies,
                    stop=stop,
                    referer=base,
                )
                elapsed_ms = max(1, int(round((time.perf_counter() - t0) * 1000.0)))
                eff_item = item if base == matched_base else replace(item, url=final_url or target_url)
                resolved = self.parse_stream_html(html_text, eff_item)
                if tracker is not None and self.key:
                    if idx > 0 or item_failed:
                        tracker.record_success(self.key, base, elapsed_ms)
                    else:
                        tracker.record_success(self.key, "", elapsed_ms)
                return resolved
            except VhubChallengeError as exc:
                last_challenge = exc
                if tracker is not None and self.key and not (stop is not None and stop()):
                    tracker.record_failure(self.key, base, f"challenge:{exc.kind}")
            except Exception as exc:  # noqa: BLE001
                if stop is not None and stop():
                    raise
                last_exc = exc
                if tracker is not None and self.key:
                    tracker.record_failure(self.key, base, str(exc)[:120])

        if last_challenge is not None:
            raise last_challenge
        if last_exc is not None:
            raise last_exc
        return None

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        doc = str(html or "")
        pg = max(1, int(page or 1))
        if not doc.strip():
            return VhubCatalogPage(
                site_key=self.key,
                items=(),
                page=pg,
                has_next=False,
                categories=tuple(self.categories()),
            )

        root = (base_url or self.active_base).strip() or self.active_base
        hidden_classes = _extract_hidden_css_classes(doc)
        parser = _P91CatalogParser(hidden_classes)
        try:
            parser.feed(doc)
        except Exception:  # noqa: BLE001
            pass

        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        items: list[VhubVideoItem] = []
        seen_ids: set[str] = set()

        for card in parser.cards:
            full_url = normalize_relative_url(card["href"], root)
            cover_url = normalize_relative_url(card["cover"], root)
            if not full_url or not cover_url:
                continue
            if _is_ad_or_preroll_url(full_url) or _is_ad_or_preroll_url(cover_url):
                continue
            try:
                safe_url = validate_vhub_url(full_url, allow_loopback_for_tests=allow_lb)
                safe_cover = validate_vhub_url(cover_url, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue

            viewkey = _extract_viewkey(safe_url)
            video_id = viewkey or safe_url
            if video_id in seen_ids:
                continue

            title = card["title"] or (f"91porn #{viewkey[:8]}" if viewkey else "91porn")
            badge = _format_badge(card["hd"], card["original"])
            if not is_compliant_vhub_text(title) or not is_compliant_vhub_text(badge):
                continue

            seen_ids.add(video_id)
            cov_hdrs = tuple(self.cover_headers(safe_cover).items())
            items.append(
                VhubVideoItem(
                    site_key=self.key,
                    video_id=video_id,
                    title=title,
                    url=safe_url,
                    cover_url=safe_cover,
                    duration=card["duration"],
                    badge=badge,
                    code=extract_av_code(title),
                    cover_headers=cov_hdrs,
                )
            )

        paging_match = _PAGING_DIV_RE.search(doc)
        if paging_match:
            paging_html = paging_match.group(1)
            has_next = bool(
                f"page={pg + 1}" in paging_html or _NEXT_ARROW_RE.search(paging_html)
            )
        else:
            has_next = bool(items and (f"page={pg + 1}" in doc or len(items) >= 20))

        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg,
            has_next=has_next,
            categories=tuple(self.categories()),
        )

    def parse_stream_html(self, html: str, item: VhubVideoItem) -> VhubStreamResult | None:
        doc = str(html or "")
        if not doc.strip():
            return None

        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        base_url = item.url or f"{self.active_base}/"

        raw_candidates: list[tuple[int, str, str]] = []  # (tier_bonus, hint, raw_url)
        raw_subtitles: list[tuple[str, str, str]] = []

        # 1. Primary 91porn stream encoding: strencode2("...") / strencode2(atob("..."))
        for m in _STRENCODE2_RE.finditer(doc):
            frag = decode_strencode2(m.group(2))
            if not frag:
                continue
            frag_parser = _P91MediaTagParser()
            try:
                frag_parser.feed(frag)
            except Exception:  # noqa: BLE001
                pass
            if frag_parser.media_urls:
                for hint, u in frag_parser.media_urls:
                    raw_candidates.append((40, f"strencode2 {hint}".strip(), u))
            else:
                for sm in _BARE_SOURCE_SRC_RE.finditer(frag):
                    raw_candidates.append((40, "strencode2", sm.group(2)))
                for qm in _QUOTED_MEDIA_URL_RE.finditer(frag):
                    raw_candidates.append((38, "strencode2", qm.group(2)))
            raw_subtitles.extend(frag_parser.subtitles)

        # 2. Legacy 91porn stream encoding: strencode("...", "...")
        for m in _STRENCODE_RE.finditer(doc):
            frag = decode_strencode(m.group(2), m.group(4))
            if not frag:
                continue
            frag_parser = _P91MediaTagParser()
            try:
                frag_parser.feed(frag)
            except Exception:  # noqa: BLE001
                pass
            if frag_parser.media_urls:
                for hint, u in frag_parser.media_urls:
                    raw_candidates.append((32, f"strencode {hint}".strip(), u))
            else:
                for sm in _BARE_SOURCE_SRC_RE.finditer(frag):
                    raw_candidates.append((32, "strencode", sm.group(2)))
            raw_subtitles.extend(frag_parser.subtitles)

        # 3. Active <video>/<source>/<track> tags (HTMLParser ignores <!-- commented --> decoys)
        doc_parser = _P91MediaTagParser()
        try:
            doc_parser.feed(doc)
        except Exception:  # noqa: BLE001
            pass
        for hint, u in doc_parser.media_urls:
            raw_candidates.append((22, f"source {hint}".strip(), u))
        raw_subtitles.extend(doc_parser.subtitles)

        # 4. Fallback: Video.js player.src / loadSource / stream vars / direct .m3u8|.mp4 in <script> blocks
        for sm in _SCRIPT_BODY_RE.finditer(doc):
            script_body = _PREROLL_BLOCK_RE.sub("", sm.group(1))
            for pm in _PLAYER_SRC_CALL_RE.finditer(script_body):
                raw_candidates.append((26, "player_src", pm.group(2)))
            for vm in _JS_STREAM_VAR_RE.finditer(script_body):
                raw_candidates.append((20, "stream_var", vm.group(2)))
            for qm in _QUOTED_MEDIA_URL_RE.finditer(script_body):
                val = qm.group(2)
                low = val.lower()
                if ".m3u8" in low or ".mp4" in low:
                    raw_candidates.append((12, "script_fallback", val))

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
            if _is_ad_or_preroll_url(resolved):
                continue
            try:
                safe_url = validate_vhub_url(resolved, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue

            if _PREVIEW_HINT_RE.search(safe_url) or _PREVIEW_HINT_RE.search(hint):
                if not preview_url:
                    preview_url = safe_url
                continue

            base_prio, label, quality = _classify_stream_candidate(safe_url, hint)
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
            # Only classify as challenge when no playable stream could be extracted
            # (real 91porn pages embed a passive Cloudflare JSD beacon at footer).
            challenge = detect_challenge_kind(doc)
            if challenge is not None:
                raise VhubChallengeError(
                    f"91porn 需要站点验证（{challenge}）",
                    url=base_url,
                    kind=challenge,
                )
            return None

        ordered = [cand for _score, cand in sorted(scored.values(), key=lambda kv: kv[0], reverse=True)]
        primary = ordered[0]

        subtitles: list[VhubSubtitleTrack] = []
        seen_subs: set[str] = set()
        for lang, label, raw_sub in raw_subtitles:
            sub_url = normalize_relative_url(_unescape_js_url(raw_sub), base_url)
            if not sub_url or sub_url in seen_subs or _is_ad_or_preroll_url(sub_url):
                continue
            try:
                safe_sub = validate_vhub_url(sub_url, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue
            seen_subs.add(safe_sub)
            subtitles.append(VhubSubtitleTrack(lang=lang, label=label, url=safe_sub))

        page_title = _extract_detail_title(doc)
        final_title = item.title or page_title
        return VhubStreamResult(
            url=primary.url,
            headers=self.stream_headers(primary.url, referer_url=base_url),
            is_hls=primary.is_hls,
            subtitles=tuple(subtitles),
            preview_url=preview_url or item.preview_url,
            candidates=tuple(ordered),
            title=final_title,
            code=item.code or extract_av_code(final_title or base_url),
        )

    def cover_headers(self, cover_url: str) -> dict[str, str]:
        """Minimal verified CDN headers for cdn77.org; crisp Referer + Origin for mirror/hotlink hosts."""
        base_hdrs = {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Accept": "image/avif,image/webp,image/*;q=0.8,*/*;q=0.8",
        }
        raw = str(cover_url or "").strip()
        host = (urlsplit(raw).hostname or "").lower().rstrip(".") if raw else ""
        if not host or host == "cdn77.org" or host.endswith(".cdn77.org"):
            return base_hdrs
        origin = (self._matching_mirror_base(raw) or self.active_base or P91_MIRRORS[0]).rstrip("/")
        return {
            **base_hdrs,
            "Referer": f"{origin}/",
            "Origin": origin,
        }

    def stream_headers(self, stream_url: str, referer_url: str = "") -> dict[str, str]:
        """Minimal verified stream headers from probe_manifest.json (UA-only HTTP 206 MP4)."""
        del stream_url, referer_url
        return {"User-Agent": DEFAULT_DESKTOP_UA}


ADAPTER: P91Adapter = P91Adapter()


def create_adapter() -> P91Adapter:
    """Factory returning a fresh :class:`P91Adapter` instance."""
    return P91Adapter()


__all__ = [
    "ADAPTER",
    "CANDIDATE_MIRRORS",
    "DEFAULT_LANGUAGE_COOKIES",
    "FALLBACK_MIRRORS",
    "P91Adapter",
    "P91_CATEGORIES",
    "P91_MIRRORS",
    "create_adapter",
    "decode_p91_title_loader",
    "decode_strencode",
    "decode_strencode2",
]
