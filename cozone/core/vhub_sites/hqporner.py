"""HQPorner site adapter for 聚合视频 (vhub).

100% Tier-1 static HTML & Lite-compatible (zero WebEngine required):
  * Catalog HTML on ``hqporner.com`` (categories, path pagination ``/{page}``,
    search ``/?q={query}&p={page}``, 403x227 16:9 covers on
    ``fastporndelivery.hqporner.com`` with UA-only).
  * Two-hop static stream resolution:
      1. Detail page (``/hdporn/{id}-{slug}.html``) -> extract
         ``mydaddy.cc/video/{hash}/`` iframe embed URL via
         :func:`extract_embed_url`.
      2. Embed page (fetched with ``Referer`` = detail URL) -> extract
         multi-quality ``bigcdn.cc`` MP4 streams (4K/1440P/1080P/720P/480P/360P)
         via :func:`parse_embed_html`, returning HTTP 206 MP4 with UA-only.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from html import unescape as html_unescape
import re
from typing import Any
from urllib.parse import quote_plus, urlsplit

from ..vhub_models import (
    DEFAULT_DESKTOP_UA,
    VhubCatalogPage,
    VhubCategory,
    VhubChallengeError,
    VhubSiteAdapter,
    VhubStreamCandidate,
    VhubStreamResult,
    VhubVideoItem,
    detect_challenge_kind,
    extract_av_code,
    is_direct_media_url,
    is_hls_url,
    normalize_relative_url,
    validate_vhub_url,
)

HQPORNER_BASE = "https://hqporner.com"

HQPORNER_CATEGORIES: tuple[VhubCategory, ...] = (
    VhubCategory(key="top", label="热门精选", path_or_tid="/top"),
    VhubCategory(key="hdporn", label="最新高清", path_or_tid="/hdporn"),
    VhubCategory(key="4k", label="4K 专区", path_or_tid="/category/4k-porn"),
    VhubCategory(key="60fps", label="60FPS 高帧", path_or_tid="/category/1080p-60fps"),
    VhubCategory(key="japanese", label="日系精选", path_or_tid="/category/japanese"),
)

_CATEGORY_PATH_MAP: dict[str, str] = {c.key: c.path_or_tid for c in HQPORNER_CATEGORIES}

_AD_OR_POPUP_HOSTS: tuple[str, ...] = (
    "adtng.com",
    "mavrtracktor.com",
    "mayzaent.com",
    "zline0.com",
    "exoclick.com",
    "exosrv.com",
    "doubleclick.net",
    "googlesyndication.com",
    "googleadservices.com",
    "trafficjunky.net",
    "trafficjunky.com",
    "juicyads.com",
    "popads.net",
    "popcash.net",
    "adsterra.com",
    "stripchat.com",
    "chaturbate.com",
    "clickadu.com",
    "propellerads.com",
    "hilltopads.com",
    "hilltopads.net",
    "realsrv.com",
    "magsrv.com",
    "tsyndicate.com",
    "myavlive.com",
)

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_CARD_SECTION_RE = re.compile(
    r"""<section\b[^>]*class=["'][^"']*\bbox\b[^"']*\bfeature\b[^"']*["'][^>]*>(.*?)</section>""",
    re.DOTALL | re.IGNORECASE,
)
_HDPORN_HREF_RE = re.compile(
    r"""href=["']((?:https?://[^"']+)?/hdporn/[^"'#?]+(?:\?[^"'#]+)?)["']""",
    re.IGNORECASE,
)
_VIDEO_ID_RE = re.compile(r"/hdporn/(\d+)-", re.IGNORECASE)
_IMG_TAG_RE = re.compile(r"<img\b([^>]+)>", re.IGNORECASE)
_ATTR_RE = re.compile(
    r"""([a-zA-Z0-9_-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""",
    re.DOTALL,
)
_TITLE_H3_META_RE = re.compile(
    r"""<h3\b[^>]*class=["'][^"']*meta-data-title[^"']*["'][^>]*>\s*<a\b[^>]*>(.*?)</a>""",
    re.DOTALL | re.IGNORECASE,
)
_TITLE_H3_ANY_RE = re.compile(r"<h3\b[^>]*>\s*<a\b[^>]*>(.*?)</a>", re.DOTALL | re.IGNORECASE)
_DURATION_SPAN_RE = re.compile(
    r"""class=["'][^"']*fa-clock-o[^"']*["'][^>]*>\s*([^<]+?)\s*<""",
    re.IGNORECASE,
)
_DUR_HMS_RE = re.compile(
    r"^(?:(?P<h>\d+)\s*h)?\s*(?:(?P<m>\d+)\s*m)?\s*(?:(?P<s>\d+)\s*s)?$",
    re.IGNORECASE,
)
_DUR_COLON_RE = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?$")

_PAGINATION_UL_RE = re.compile(
    r"""<ul\b[^>]*class=["'][^"']*\bpagination\b[^"']*["'][^>]*>(.*?)</ul>""",
    re.DOTALL | re.IGNORECASE,
)
_NEXT_LINK_RE = re.compile(
    r"""<a\b[^>]+href=["']([^"']+)["'][^>]*>\s*(?:next|&raquo;|»)\s*</a>|rel=["']next["']""",
    re.IGNORECASE,
)

_BADGE_4K_RE = re.compile(r"(?<![A-Za-z0-9])(?:4k|2160p?)(?![A-Za-z0-9])", re.IGNORECASE)
_BADGE_60FPS_RE = re.compile(r"(?<![A-Za-z0-9])60\s*fps(?![A-Za-z0-9])", re.IGNORECASE)
_BADGE_1440P_RE = re.compile(r"(?<![A-Za-z0-9])1440p(?![A-Za-z0-9])", re.IGNORECASE)
_BADGE_1080P_RE = re.compile(r"(?<![A-Za-z0-9])1080p(?![A-Za-z0-9])", re.IGNORECASE)

_DETAIL_H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.DOTALL | re.IGNORECASE)
_DETAIL_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)

_MYDADDY_IFRAME_RE = re.compile(
    r"""<iframe\b[^>]*\bsrc=["']((?:https?:)?//(?:[^/"'\s]+\.)?mydaddy\.cc/[^"']+)["']""",
    re.IGNORECASE,
)
_MYDADDY_URL_RE = re.compile(
    r"""((?:https?:)?//(?:[^/"'\s<>\\]+\.)?mydaddy\.cc/video/[A-Za-z0-9_/%-]+)""",
    re.IGNORECASE,
)
_PLAYER_WRAPPER_RE = re.compile(
    r"""<div\b[^>]*(?:id=["']playerWrapper["']|class=["'][^"']*videoWrapper[^"']*["'])[^>]*>(.*?)</div>""",
    re.DOTALL | re.IGNORECASE,
)
_ANY_IFRAME_SRC_RE = re.compile(r"""<iframe\b[^>]*\bsrc=["']([^"']+)["']""", re.IGNORECASE)

_SOURCE_TAG_RE = re.compile(r"<source\b([^>]+)>", re.IGNORECASE)
_ANCHOR_MEDIA_RE = re.compile(
    r"""<a\b[^>]*\bhref=["']([^"']+\.(?:mp4|m3u8)(?:\?[^"']*)?)["'][^>]*>(.*?)</a>""",
    re.DOTALL | re.IGNORECASE,
)
_RAW_MEDIA_URL_RE = re.compile(
    r"""((?:https?:)?//[^\s"'<>\\]+\.(?:mp4|m3u8)(?:\?[^\s"'<>\\]*)?)""",
    re.IGNORECASE,
)
_PREVIEW_HINT_RE = re.compile(
    r"(?:^|[/_\-.])(?:preview|trailer|sample|teaser)(?:[/_\-.]|$)",
    re.IGNORECASE,
)
_QUALITY_NUM_HINT_RE = re.compile(r"(?<![A-Za-z0-9])(2160|1440|1080|720|480|360)p?(?![A-Za-z0-9])", re.IGNORECASE)
_QUALITY_PATH_NUM_RE = re.compile(r"/(2160|1440|1080|720|480|360)p?\.(?:mp4|m3u8)(?:\?|$)", re.IGNORECASE)


def _clean_text(raw: Any, *, max_len: int = 160) -> str:
    txt = html_unescape(_TAG_STRIP_RE.sub("", str(raw or ""))).strip()
    txt = _WS_RE.sub(" ", txt)
    return txt[:max_len]


def _parse_attrs(attr_blob: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _ATTR_RE.finditer(attr_blob):
        key = m.group(1).lower()
        val = m.group(2) if m.group(2) is not None else (m.group(3) or "")
        out[key] = html_unescape(val).strip()
    return out


def _is_ad_or_popup_url(url: str) -> bool:
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        sp = urlsplit(raw)
    except ValueError:
        return True
    host = (sp.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    for dom in _AD_OR_POPUP_HOSTS:
        if host == dom or host.endswith("." + dom):
            return True
    path_low = (sp.path or "").lower()
    if "/smartpop/" in path_low or "/vast" in path_low:
        return True
    return False


def _format_duration(raw: str) -> str:
    """Normalize HQPorner duration text (e.g. ``34m 25s``, ``1h 10s``) to ``MM:SS`` / ``H:MM:SS``."""
    text = _clean_text(raw, max_len=32)
    if not text:
        return ""
    if _DUR_COLON_RE.match(text):
        return text
    m = _DUR_HMS_RE.match(text)
    if m and any(m.group(k) is not None for k in ("h", "m", "s")):
        hours = int(m.group("h") or 0)
        mins = int(m.group("m") or 0)
        secs = int(m.group("s") or 0)
        total_secs = hours * 3600 + mins * 60 + secs
        if total_secs <= 0:
            return ""
        h, rem = divmod(total_secs, 3600)
        mm, ss = divmod(rem, 60)
        return f"{h}:{mm:02d}:{ss:02d}" if h else f"{mm}:{ss:02d}"
    return text


def _detect_badge(title: str, href: str = "") -> str:
    combined = f"{title} {href}"
    if _BADGE_4K_RE.search(combined):
        return "4K"
    if _BADGE_60FPS_RE.search(combined):
        return "60FPS"
    if _BADGE_1440P_RE.search(combined):
        return "1440P"
    if _BADGE_1080P_RE.search(combined):
        return "1080P"
    return "HD"


def _unescape_embed_snippet(text: str) -> str:
    """Unescape JS string literals embedded inside mydaddy.cc ``$("#jw").html("...")`` calls."""
    s = str(text or "")
    s = s.replace('\\"', '"').replace("\\'", "'").replace("\\/", "/")
    s = s.replace("\\u002F", "/").replace("\\u002f", "/")
    s = s.replace("\\u0026", "&").replace("\\u003d", "=").replace("\\u003D", "=")
    return s


def _classify_stream_quality(url: str, hint: str = "") -> tuple[int, str, str]:
    """Return ``(rank, label, quality)`` with highest quality ranked first."""
    hls = is_hls_url(url)
    hint_clean = _clean_text(hint, max_len=40)

    height = 0
    m_hint = _QUALITY_NUM_HINT_RE.search(hint_clean)
    if m_hint:
        height = int(m_hint.group(1))
    elif _BADGE_4K_RE.search(hint_clean):
        height = 2160
    else:
        m_path = _QUALITY_PATH_NUM_RE.search(url)
        if m_path:
            height = int(m_path.group(1))
        elif _BADGE_4K_RE.search(url):
            height = 2160
        else:
            m_url = _QUALITY_NUM_HINT_RE.search(url)
            if m_url:
                height = int(m_url.group(1))

    if height >= 2160:
        return (2160 + (50 if hls else 0), "4K", "4K")
    if height >= 1440:
        return (1440 + (50 if hls else 0), "1440P", "1440P")
    if height >= 1080:
        return (1080 + (50 if hls else 0), "1080P", "1080P")
    if height >= 720:
        return (720 + (50 if hls else 0), "720P", "720P")
    if height >= 480:
        return (480 + (50 if hls else 0), "480P", "480P")
    if height >= 360:
        return (360 + (50 if hls else 0), "360P", "360P")
    return (500 + (50 if hls else 0), "HLS 高清" if hls else "MP4 高清", "HD")


def _extract_detail_title(detail_html: str) -> str:
    doc = str(detail_html or "")
    m_h1 = _DETAIL_H1_RE.search(doc)
    if m_h1:
        title = _clean_text(m_h1.group(1), max_len=180)
        if title:
            return title
    m_title = _DETAIL_TITLE_RE.search(doc)
    if m_title:
        title = _clean_text(m_title.group(1), max_len=180)
        title = re.sub(r"\s*-\s*hqporner\.com\s*$", "", title, flags=re.IGNORECASE).strip()
        if title:
            return title
    return ""


def _detect_challenge_safe(html: str) -> str | None:
    """Detect Cloudflare/age-gate challenges while ignoring benign HTML comments."""
    cleaned = _HTML_COMMENT_RE.sub("", str(html or ""))
    return detect_challenge_kind(cleaned)


def extract_embed_url(
    detail_html: str,
    *,
    base_url: str = HQPORNER_BASE,
    allow_loopback_for_tests: bool = False,
) -> str:
    """Hop 1: Extract the ``mydaddy.cc/video/...`` embed URL from an HQPorner detail page."""
    doc = str(detail_html or "")
    if not doc.strip():
        return ""

    raw_candidates: list[str] = []
    for m in _MYDADDY_IFRAME_RE.finditer(doc):
        raw_candidates.append(m.group(1))
    for m in _MYDADDY_URL_RE.finditer(doc):
        raw_candidates.append(m.group(1))
    for m_wrap in _PLAYER_WRAPPER_RE.finditer(doc):
        for m_ifr in _ANY_IFRAME_SRC_RE.finditer(m_wrap.group(1)):
            raw_candidates.append(m_ifr.group(1))

    root = str(base_url or HQPORNER_BASE).strip() or HQPORNER_BASE
    seen: set[str] = set()
    for raw in raw_candidates:
        resolved = normalize_relative_url(raw, root)
        if not resolved or resolved in seen:
            continue
        seen.add(resolved)
        if _is_ad_or_popup_url(resolved):
            continue
        try:
            safe = validate_vhub_url(resolved, allow_loopback_for_tests=allow_loopback_for_tests)
        except ValueError:
            continue
        return safe
    return ""


def parse_embed_html(
    embed_html: str,
    item: VhubVideoItem | None = None,
    *,
    embed_url: str = "",
    headers: dict[str, str] | None = None,
    allow_loopback_for_tests: bool = False,
) -> VhubStreamResult | None:
    """Hop 2: Parse multi-quality ``bigcdn.cc`` MP4/HLS streams from a ``mydaddy.cc`` embed page."""
    doc = str(embed_html or "")
    if not doc.strip():
        return None

    unescaped = _unescape_embed_snippet(doc)
    base_for_rel = str(embed_url or "https://mydaddy.cc/").strip() or "https://mydaddy.cc/"

    # Collect (source_confidence, hint, raw_url)
    raw_entries: list[tuple[int, str, str]] = []
    for m in _SOURCE_TAG_RE.finditer(unescaped):
        attrs = _parse_attrs(m.group(1))
        src = attrs.get("src") or attrs.get("data-src") or ""
        if not src:
            continue
        hint = " ".join(
            attrs.get(k, "") for k in ("title", "label", "data-quality", "res", "size") if attrs.get(k)
        )
        raw_entries.append((30, hint, src))

    for m in _ANCHOR_MEDIA_RE.finditer(unescaped):
        raw_entries.append((20, _clean_text(m.group(2), max_len=40), m.group(1)))

    for m in _RAW_MEDIA_URL_RE.finditer(unescaped):
        raw_entries.append((10, "", m.group(1)))

    scored: dict[str, tuple[int, int, VhubStreamCandidate]] = {}
    preview_url = item.preview_url if item is not None else ""

    for conf, hint, raw_u in raw_entries:
        resolved = normalize_relative_url(raw_u, base_for_rel)
        if not resolved or not is_direct_media_url(resolved):
            continue
        if _is_ad_or_popup_url(resolved):
            continue
        try:
            safe_url = validate_vhub_url(resolved, allow_loopback_for_tests=allow_loopback_for_tests)
        except ValueError:
            continue
        if _PREVIEW_HINT_RE.search(safe_url) or _PREVIEW_HINT_RE.search(hint):
            if not preview_url:
                preview_url = safe_url
            continue

        rank, label, quality = _classify_stream_quality(safe_url, hint)
        cand = VhubStreamCandidate(
            url=safe_url,
            label=label,
            quality=quality,
            is_hls=is_hls_url(safe_url),
        )
        prev = scored.get(safe_url)
        if prev is None or (rank, conf) > (prev[0], prev[1]):
            scored[safe_url] = (rank, conf, cand)

    if not scored:
        return None

    ordered = [
        cand
        for _rank, _conf, cand in sorted(
            scored.values(),
            key=lambda row: (row[0], row[1]),
            reverse=True,
        )
    ]
    primary = ordered[0]
    stream_hdrs = dict(headers) if headers else {"User-Agent": DEFAULT_DESKTOP_UA}
    title = item.title if item is not None else ""
    code = (item.code if item is not None else "") or extract_av_code(title or (item.url if item is not None else ""))

    return VhubStreamResult(
        url=primary.url,
        headers=stream_hdrs,
        is_hls=primary.is_hls,
        subtitles=(),
        preview_url=preview_url,
        candidates=tuple(ordered),
        title=title,
        code=code,
    )


class HQPornerAdapter(VhubSiteAdapter):
    """HQPorner static HTML catalog & two-hop ``mydaddy.cc`` -> ``bigcdn.cc`` MP4 adapter."""

    key: str = "hqporner"
    title: str = "HQPorner"
    mirrors: tuple[str, ...] = (HQPORNER_BASE,)
    requires_webengine_catalog: bool = False
    requires_webengine_stream: bool = False

    def __init__(self, *, allow_loopback_for_tests: bool = False) -> None:
        self._allow_loopback_for_tests = bool(allow_loopback_for_tests)

    def categories(self) -> list[VhubCategory]:
        return list(HQPORNER_CATEGORIES)

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base or HQPORNER_BASE).rstrip("/")
        pg = max(1, int(page or 1))
        cat_raw = str(category or "").strip()

        if not cat_raw:
            path = HQPORNER_CATEGORIES[0].path_or_tid
        elif cat_raw in _CATEGORY_PATH_MAP:
            path = _CATEGORY_PATH_MAP[cat_raw]
        elif cat_raw.startswith("/"):
            path = cat_raw
        else:
            path = f"/category/{cat_raw.strip('/')}"

        if "?" in path:
            if pg <= 1:
                return f"{root}{path}"
            return f"{root}{path}&p={pg}"

        clean_path = "/" + path.strip("/") if path.strip("/") else "/top"
        if pg <= 1:
            return f"{root}{clean_path}"
        return f"{root}{clean_path}/{pg}"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base or HQPORNER_BASE).rstrip("/")
        pg = max(1, int(page or 1))
        q_str = str(query or "").strip()
        if not q_str:
            return self.build_list_url(page=pg, base=root)
        return f"{root}/?q={quote_plus(q_str)}&p={pg}"

    def _extract_card_cover(self, card_html: str) -> tuple[str, str]:
        """Return ``(raw_cover_src, img_alt)`` from a video card section."""
        fallback: tuple[str, str] = ("", "")
        for m in _IMG_TAG_RE.finditer(card_html):
            attrs = _parse_attrs(m.group(1))
            src = (
                attrs.get("src")
                or attrs.get("data-src")
                or attrs.get("data-original")
                or attrs.get("data-lazy-src")
                or ""
            )
            if not src or src.startswith("data:") or "/assets/" in src.lower():
                continue
            alt = attrs.get("alt", "")
            img_id = attrs.get("id", "").lower()
            if img_id.startswith("cover_") or "_main." in src.lower():
                return src, alt
            if not fallback[0]:
                fallback = (src, alt)
        return fallback

    def _has_next_page(self, html: str, *, page: int, item_count: int) -> bool:
        m_pag = _PAGINATION_UL_RE.search(html)
        if m_pag:
            pag_html = m_pag.group(1)
            if _NEXT_LINK_RE.search(pag_html):
                return True
            next_pg = page + 1
            if re.search(rf"""href=["'][^"']*(?:/{next_pg}|[?&]p={next_pg})(?:["'&#])""", pag_html, re.IGNORECASE):
                return True
            return False
        if _NEXT_LINK_RE.search(html):
            return True
        return item_count >= 24

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        doc = str(html or "")
        pg = max(1, int(page or 1))
        root = str(base_url or self.active_base or HQPORNER_BASE).strip() or HQPORNER_BASE
        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))

        items: list[VhubVideoItem] = []
        seen_urls: set[str] = set()

        for m_sec in _CARD_SECTION_RE.finditer(doc):
            block = m_sec.group(1)
            m_href = _HDPORN_HREF_RE.search(block)
            if not m_href:
                continue
            raw_href = m_href.group(1)
            raw_cover, img_alt = self._extract_card_cover(block)
            if not raw_cover:
                continue

            full_url = normalize_relative_url(raw_href, root)
            cover_url = normalize_relative_url(raw_cover, root)
            if not full_url or not cover_url or full_url in seen_urls:
                continue
            if _is_ad_or_popup_url(full_url) or _is_ad_or_popup_url(cover_url):
                continue
            try:
                safe_url = validate_vhub_url(full_url, allow_loopback_for_tests=allow_lb)
                safe_cover = validate_vhub_url(cover_url, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue

            seen_urls.add(safe_url)

            m_title = _TITLE_H3_META_RE.search(block) or _TITLE_H3_ANY_RE.search(block)
            raw_title = m_title.group(1) if m_title else img_alt
            slug = safe_url.rstrip("/").rsplit("/", 1)[-1]
            title = _clean_text(raw_title, max_len=180)
            if not title:
                title = re.sub(r"^\d+-|\.html$", "", slug, flags=re.IGNORECASE).replace("_", " ").strip() or slug

            m_dur = _DURATION_SPAN_RE.search(block)
            duration = _format_duration(m_dur.group(1)) if m_dur else ""

            m_vid = _VIDEO_ID_RE.search(safe_url)
            video_id = m_vid.group(1) if m_vid else slug

            badge = _detect_badge(title, raw_href)
            code = extract_av_code(title or slug)
            cov_hdrs = tuple(self.cover_headers(safe_cover).items())

            items.append(
                VhubVideoItem(
                    site_key=self.key,
                    video_id=video_id,
                    title=title,
                    url=safe_url,
                    cover_url=safe_cover,
                    duration=duration,
                    badge=badge,
                    code=code,
                    cover_headers=cov_hdrs,
                )
            )

        if not items:
            challenge = _detect_challenge_safe(doc)
            if challenge is not None:
                raise VhubChallengeError(
                    f"HQPorner 需要站点验证（{challenge}）",
                    url=root,
                    kind=challenge,
                )

        has_next = self._has_next_page(doc, page=pg, item_count=len(items)) if items else False
        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg,
            has_next=has_next,
            categories=tuple(self.categories()),
        )

    def extract_embed_url(self, detail_html: str, *, base_url: str = "") -> str:
        """Hop 1: Extract the ``mydaddy.cc/video/...`` embed URL from detail HTML."""
        return extract_embed_url(
            detail_html,
            base_url=base_url or self.active_base or HQPORNER_BASE,
            allow_loopback_for_tests=bool(getattr(self, "_allow_loopback_for_tests", False)),
        )

    def parse_embed_html(
        self,
        embed_html: str,
        item: VhubVideoItem | None = None,
        *,
        embed_url: str = "",
    ) -> VhubStreamResult | None:
        """Hop 2: Parse multi-quality ``bigcdn.cc`` MP4 streams from ``mydaddy.cc`` embed HTML."""
        doc = str(embed_html or "")
        result = parse_embed_html(
            doc,
            item,
            embed_url=embed_url,
            headers=self.stream_headers("", referer_url=embed_url or (item.url if item is not None else "")),
            allow_loopback_for_tests=bool(getattr(self, "_allow_loopback_for_tests", False)),
        )
        if result is None:
            challenge = _detect_challenge_safe(doc)
            if challenge is not None:
                raise VhubChallengeError(
                    f"HQPorner 播放页需要验证（{challenge}）",
                    url=embed_url or (item.url if item is not None else self.active_base),
                    kind=challenge,
                )
            return None
        return result

    def parse_stream_html(self, html: str, item: VhubVideoItem) -> VhubStreamResult | None:
        """Parse direct stream URLs from embed/detail HTML; returns ``None`` if a second hop is needed."""
        doc = str(html or "")
        if not doc.strip():
            return None

        # If HTML already contains direct MP4/HLS sources (e.g. embed HTML), resolve immediately.
        direct = self.parse_embed_html(doc, item, embed_url=item.url or self.active_base)
        if direct is not None:
            if not direct.title:
                fallback_title = _extract_detail_title(doc)
                if fallback_title:
                    direct = replace(
                        direct,
                        title=fallback_title,
                        code=direct.code or extract_av_code(fallback_title),
                    )
            return direct

        # Detail HTML containing a mydaddy.cc iframe needs Hop 2 (handled by resolve_stream_static).
        if self.extract_embed_url(doc, base_url=item.url or self.active_base):
            return None

        challenge = _detect_challenge_safe(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"HQPorner 需要站点验证（{challenge}）",
                url=item.url or self.active_base,
                kind=challenge,
            )
        return None

    def resolve_stream_static(
        self,
        item: VhubVideoItem,
        *,
        session: Any = None,
        cookies: dict[str, str] | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> VhubStreamResult | None:
        """Tier-1 two-hop static resolver: detail HTML -> ``mydaddy.cc`` embed -> ``bigcdn.cc`` MP4."""
        if item.direct_play_url:
            return super().resolve_stream_static(item, session=session, cookies=cookies, stop=stop)
        if not item.url:
            return None

        # Hop 1: Fetch HQPorner detail HTML
        detail_html, final_detail_url = self._http_get_text(
            item.url,
            session=session,
            cookies=cookies,
            stop=stop,
            referer=f"{self.active_base}/",
        )
        detail_ref = final_detail_url or item.url

        direct = self.parse_stream_html(detail_html, item)
        if direct is not None:
            return direct

        embed_url = self.extract_embed_url(detail_html, base_url=detail_ref)
        if not embed_url:
            return None

        if stop is not None and stop():
            raise RuntimeError("已取消")

        # Hop 2: Fetch mydaddy.cc embed HTML with Referer = HQPorner detail URL
        embed_html, final_embed_url = self._http_get_text(
            embed_url,
            session=session,
            cookies=cookies,
            stop=stop,
            referer=detail_ref,
        )
        result = self.parse_embed_html(embed_html, item, embed_url=final_embed_url or embed_url)
        if result is None:
            return None

        if not result.title:
            detail_title = _extract_detail_title(detail_html)
            if detail_title:
                result = replace(
                    result,
                    title=detail_title,
                    code=result.code or extract_av_code(detail_title),
                )
        return result

    def cover_headers(self, cover_url: str) -> dict[str, str]:
        del cover_url
        return {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Accept": "image/avif,image/webp,image/*;q=0.8,*/*;q=0.8",
        }

    def stream_headers(self, stream_url: str, referer_url: str = "") -> dict[str, str]:
        del stream_url, referer_url
        return {"User-Agent": DEFAULT_DESKTOP_UA}


def create_adapter() -> HQPornerAdapter:
    """Factory returning a configured :class:`HQPornerAdapter` instance."""
    return HQPornerAdapter()


__all__ = [
    "HQPORNER_BASE",
    "HQPORNER_CATEGORIES",
    "HQPornerAdapter",
    "create_adapter",
    "extract_embed_url",
    "parse_embed_html",
]
