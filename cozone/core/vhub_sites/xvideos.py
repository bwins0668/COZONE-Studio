"""XVideos site adapter for 聚合视频 (vhub).

100% static HTTP + HTML/JS extraction (zero QtWebEngine required, Lite-safe).
Parses catalog cards (title, URL, cover, preview MP4, duration, quality badge)
from ``.mozaique`` ``<div id="video_...">`` blocks and extracts adaptive HLS
(``html5player.setVideoHLS``), high/low MP4 (``setVideoUrlHigh`` /
``setVideoUrlLow``), and WebVTT subtitles (``setSubtitles``) from detail pages.
"""
from __future__ import annotations

from dataclasses import replace
from html import unescape as html_unescape
import json
import re
from urllib.parse import quote_plus, urlsplit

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
    detect_challenge_kind,
    extract_av_code,
    is_hls_url,
    normalize_relative_url,
    validate_vhub_url,
)
from ..vhub_resolver import extract_static_streams, is_blocked_ad_url

_CATEGORIES: tuple[VhubCategory, ...] = (
    VhubCategory(key="home", label="推荐热门", path_or_tid="/"),
    VhubCategory(key="new", label="最新发布", path_or_tid="/new/1"),
    VhubCategory(key="best", label="精选榜单", path_or_tid="/best"),
    VhubCategory(key="japanese", label="日系专区", path_or_tid="/?k=japanese"),
    VhubCategory(key="hd", label="高清专区", path_or_tid="/?k=hd+1080p"),
)
_CATEGORY_BY_KEY: dict[str, VhubCategory] = {cat.key: cat for cat in _CATEGORIES}

_VIDEO_CARD_START_RE = re.compile(
    r"""<div\b[^>]*\bid=["']video_([A-Za-z0-9_-]+)["'][^>]*>""",
    re.IGNORECASE,
)
_CARD_STOP_RE = re.compile(
    r"""<div\b[^>]*(?:class=["'][^"']*(?:retry-loader|load-more-container|pagination)[^"']*["']|id=["']footer["'])""",
    re.IGNORECASE,
)
_DATA_EID_RE = re.compile(r"""\bdata-eid=["']([A-Za-z0-9_-]+)["']""", re.IGNORECASE)
_DATA_ID_RE = re.compile(r"""\bdata-id=["'](\d+)["']""", re.IGNORECASE)
_TITLE_LINK_RE = re.compile(
    r"""<p\b[^>]*class=["'][^"']*\btitle\b[^"']*["'][^>]*>.*?<a\b([^>]+)>(.*?)</a>""",
    re.IGNORECASE | re.DOTALL,
)
_THUMB_LINK_RE = re.compile(
    r"""<div\b[^>]*class=["'][^"']*\bthumb\b[^"']*["'][^>]*>.*?<a\b[^>]*\bhref=["']([^"']+)["']""",
    re.IGNORECASE | re.DOTALL,
)
_ANY_VIDEO_HREF_RE = re.compile(
    r"""\bhref=["']((?:https?://[^"']+)?/video(?:\.[^"'\s]+|\d+/[^"'\s]+))["']""",
    re.IGNORECASE,
)
_HREF_ATTR_RE = re.compile(r"""\bhref=["']([^"']+)["']""", re.IGNORECASE)
_TITLE_ATTR_RE = re.compile(r"""\btitle=["']([^"']+)["']""", re.IGNORECASE)
_IMG_TAG_RE = re.compile(r"""<img\b([^>]+)>""", re.IGNORECASE | re.DOTALL)
_ATTR_DATA_SRC_RE = re.compile(r"""\bdata-src=["']([^"']+)["']""", re.IGNORECASE)
_ATTR_SFWTHUMB_RE = re.compile(r"""\bdata-sfwthumb=["']([^"']+)["']""", re.IGNORECASE)
_ATTR_SRC_RE = re.compile(r"""(?<![-\w])src=["']([^"']+)["']""", re.IGNORECASE)
_ATTR_PVV_RE = re.compile(r"""\bdata-pvv=["']([^"']+)["']""", re.IGNORECASE)
_DURATION_SPAN_RE = re.compile(
    r"""<span\b[^>]*class=["'][^"']*\bduration\b[^"']*["'][^>]*>(.*?)</span>""",
    re.IGNORECASE | re.DOTALL,
)
_HD_MARK_RE = re.compile(
    r"""<span\b[^>]*class=["'][^"']*\bvideo-hd-mark\b[^"']*["'][^>]*>(.*?)</span>""",
    re.IGNORECASE | re.DOTALL,
)
_CC_MARK_RE = re.compile(
    r"""<span\b[^>]*class=["'][^"']*\bvideo-cc-mark\b[^"']*["'][^>]*>(.*?)</span>""",
    re.IGNORECASE | re.DOTALL,
)
_INTERACTIVE_MARK_RE = re.compile(
    r"""<span\b[^>]*class=["'][^"']*\bvideo-interactive-mark\b[^"']*["'][^>]*>(.*?)</span>""",
    re.IGNORECASE | re.DOTALL,
)
_NEXT_PAGE_RE = re.compile(
    r"""<a\b[^>]*class=["'][^"']*\bnext-page\b[^"']*["']|<link\b[^>]*rel=["']next["']""",
    re.IGNORECASE,
)
_PAGINATION_BLOCK_RE = re.compile(
    r"""<div\b[^>]*class=["'][^"']*\bpagination\b[^"']*["'][^>]*>(.*?)</div>""",
    re.IGNORECASE | re.DOTALL,
)
_VIDEO_PATH_RE = re.compile(r"""/video(?:\.[A-Za-z0-9_-]+|\d+)(?:/|$)""", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_UNICODE_ESC_RE = re.compile(r"\\u([0-9a-fA-F]{4})")

_SET_SUBTITLES_RE = re.compile(
    r"""html5player\s*\.\s*setSubtitles\s*\(\s*['"][^'"]*['"]\s*,\s*(\[.*?\])\s*\)""",
    re.IGNORECASE | re.DOTALL,
)
_LD_JSON_RE = re.compile(
    r"""<script\b[^>]*type=["']application/ld\+json["'][^>]*>(.*?)</script>""",
    re.IGNORECASE | re.DOTALL,
)
_PAGE_TITLE_H2_RE = re.compile(
    r"""<h2\b[^>]*class=["'][^"']*\bpage-title\b[^"']*["'][^>]*>(.*?)</h2>""",
    re.IGNORECASE | re.DOTALL,
)
_OG_TITLE_RE = re.compile(
    r"""<meta\b[^>]*property=["']og:title["'][^>]*content=["']([^"']+)["']""",
    re.IGNORECASE,
)
_HTML5_METHOD_PATTERNS: dict[str, re.Pattern[str]] = {
    name: re.compile(
        rf"""html5player\s*\.\s*{name}\s*\(\s*(['"])((?:\\.|(?!\1)[^\\\r\n])*)\1\s*\)""",
        re.IGNORECASE,
    )
    for name in (
        "setVideoHLS",
        "setVideoUrlHigh",
        "setVideoUrlLow",
        "setVideoTitle",
        "setEncodedIdVideo",
    )
}


def _clean_text(raw: str, *, max_len: int = 200) -> str:
    txt = html_unescape(_HTML_TAG_RE.sub("", str(raw or ""))).strip()
    txt = _WS_RE.sub(" ", txt)
    return txt[:max_len]


def _unescape_js_literal(raw: str) -> str:
    text = str(raw or "")
    if not text:
        return ""
    if "\\u" in text:
        text = _UNICODE_ESC_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
    text = (
        text.replace("\\/", "/")
        .replace("\\'", "'")
        .replace('\\"', '"')
        .replace("\\\\", "\\")
    )
    return html_unescape(text).strip()


def _extract_html5player_str(doc: str, method: str) -> str:
    pat = _HTML5_METHOD_PATTERNS.get(method)
    if pat is None:
        return ""
    m = pat.search(doc)
    if not m:
        return ""
    return _unescape_js_literal(m.group(2))


def _is_placeholder_img(url: str) -> bool:
    low = str(url or "").strip().lower()
    if not low or low.startswith(("data:", "javascript:", "blob:")):
        return True
    return "lightbox-blank.gif" in low or low.endswith(".avif")


def _select_cover_url(block: str, root: str) -> str:
    m_img = _IMG_TAG_RE.search(block)
    if not m_img:
        return ""
    attrs = m_img.group(1)
    data_src = html_unescape(m.group(1).strip()) if (m := _ATTR_DATA_SRC_RE.search(attrs)) else ""
    sfw_thumb = html_unescape(m.group(1).strip()) if (m := _ATTR_SFWTHUMB_RE.search(attrs)) else ""
    src = html_unescape(m.group(1).strip()) if (m := _ATTR_SRC_RE.search(attrs)) else ""

    raw = ""
    if data_src and not _is_placeholder_img(data_src):
        if "THUMBNUM" in data_src:
            if sfw_thumb and "THUMBNUM" not in sfw_thumb and not _is_placeholder_img(sfw_thumb):
                raw = sfw_thumb
            else:
                raw = data_src.replace("THUMBNUM", "1")
        else:
            raw = data_src
    elif sfw_thumb and not _is_placeholder_img(sfw_thumb):
        raw = sfw_thumb.replace("THUMBNUM", "1")
    elif src and not _is_placeholder_img(src):
        raw = src.replace("THUMBNUM", "1")

    return normalize_relative_url(raw, root) if raw else ""


def _extract_detail_title(doc: str) -> str:
    m_h2 = _PAGE_TITLE_H2_RE.search(doc)
    if m_h2:
        inner = _DURATION_SPAN_RE.sub("", m_h2.group(1))
        inner = _HD_MARK_RE.sub("", inner)
        cleaned = _clean_text(inner, max_len=200)
        if cleaned:
            return cleaned
    m_og = _OG_TITLE_RE.search(doc)
    if m_og:
        cleaned = _clean_text(m_og.group(1), max_len=200)
        if cleaned:
            return cleaned
    return ""


def _extract_ld_json_content_urls(doc: str) -> list[str]:
    urls: list[str] = []
    for m in _LD_JSON_RE.finditer(doc):
        try:
            payload = json.loads(m.group(1).strip())
        except ValueError:
            continue
        objs = payload if isinstance(payload, list) else [payload]
        for obj in objs:
            if not isinstance(obj, dict):
                continue
            val = str(obj.get("contentUrl") or "").strip()
            if val:
                urls.append(val)
    return urls


def _extract_subtitles(
    doc: str,
    *,
    referer: str,
    allow_loopback_for_tests: bool = False,
) -> tuple[VhubSubtitleTrack, ...]:
    m = _SET_SUBTITLES_RE.search(doc)
    if not m:
        return ()
    try:
        rows = json.loads(m.group(1))
    except ValueError:
        return ()
    if not isinstance(rows, list):
        return ()

    tracks: list[VhubSubtitleTrack] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_url = str(row.get("f") or "").strip()
        if not raw_url:
            continue
        resolved = normalize_relative_url(raw_url, referer)
        if not resolved or resolved in seen or is_blocked_ad_url(resolved):
            continue
        try:
            safe_url = validate_vhub_url(resolved, allow_loopback_for_tests=allow_loopback_for_tests)
        except ValueError:
            continue
        seen.add(safe_url)
        lang = str(row.get("l") or "und").strip() or "und"
        label = _clean_text(str(row.get("t") or row.get("n") or lang), max_len=32) or lang
        tracks.append(VhubSubtitleTrack(lang=lang, label=label, url=safe_url))
    return tuple(tracks)


class XVideosAdapter(VhubSiteAdapter):
    """XVideos static HTML catalog & multi-candidate HLS/MP4 stream adapter."""

    key: str = "xvideos"
    title: str = "XVideos"
    mirrors: tuple[str, ...] = ("https://www.xvideos.com",)
    requires_webengine_catalog: bool = False
    requires_webengine_stream: bool = False

    def categories(self) -> list[VhubCategory]:
        return list(_CATEGORIES)

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base).rstrip("/")
        pg = max(1, int(page or 1))
        cat_key = str(category or "").strip() or _CATEGORIES[0].key
        cat = _CATEGORY_BY_KEY.get(cat_key)
        path = cat.path_or_tid if cat is not None else (cat_key if cat_key.startswith("/") else "/")

        if path == "/":
            return f"{root}/" if pg <= 1 else f"{root}/new/{pg - 1}"
        if path == "/new/1":
            return f"{root}/new/{pg}"
        if "?" in path:
            return f"{root}{path}" if pg <= 1 else f"{root}{path}&p={pg - 1}"
        return f"{root}{path}" if pg <= 1 else f"{root}{path}?p={pg - 1}"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base).rstrip("/")
        pg = max(1, int(page or 1))
        q = str(query or "").strip()
        if not q:
            return self.build_list_url("home", page=pg, base=root)
        return f"{root}/?k={quote_plus(q)}&p={pg - 1}"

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

        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"XVideos 需要站点验证（{challenge}）",
                url=base_url or self.active_base,
                kind=challenge,
            )

        root = (base_url or self.active_base).rstrip("/") or self.active_base
        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        matches = list(_VIDEO_CARD_START_RE.finditer(doc))

        items: list[VhubVideoItem] = []
        seen_ids: set[str] = set()
        seen_urls: set[str] = set()

        for idx, match in enumerate(matches):
            start = match.start()
            next_start = matches[idx + 1].start() if idx + 1 < len(matches) else len(doc)
            block = doc[start : min(next_start, start + 6000)]
            stop_m = _CARD_STOP_RE.search(block)
            if stop_m:
                block = block[: stop_m.start()]

            m_title_link = _TITLE_LINK_RE.search(block)
            raw_href = ""
            title = ""
            if m_title_link:
                attrs_str = m_title_link.group(1)
                inner_html = m_title_link.group(2)
                if m_h := _HREF_ATTR_RE.search(attrs_str):
                    raw_href = html_unescape(m_h.group(1).strip())
                if m_t := _TITLE_ATTR_RE.search(attrs_str):
                    title = _clean_text(m_t.group(1), max_len=200)
                if not title:
                    title = _clean_text(_DURATION_SPAN_RE.sub("", inner_html), max_len=200)

            if not raw_href or not _VIDEO_PATH_RE.search(raw_href):
                m_thumb_href = _THUMB_LINK_RE.search(block)
                if m_thumb_href and _VIDEO_PATH_RE.search(m_thumb_href.group(1)):
                    raw_href = html_unescape(m_thumb_href.group(1).strip())
                elif m_any := _ANY_VIDEO_HREF_RE.search(block):
                    raw_href = html_unescape(m_any.group(1).strip())

            if not raw_href or not _VIDEO_PATH_RE.search(raw_href):
                continue

            raw_href = raw_href.replace("/THUMBNUM/", "/0/")
            full_url = normalize_relative_url(raw_href, f"{root}/")
            if not full_url or is_blocked_ad_url(full_url):
                continue
            host = (urlsplit(full_url).hostname or "").lower()
            if host.endswith("xvideos.red"):
                continue
            try:
                safe_url = validate_vhub_url(full_url, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue

            cover_url = _select_cover_url(block, f"{root}/")
            if not cover_url or is_blocked_ad_url(cover_url):
                continue
            try:
                safe_cover = validate_vhub_url(cover_url, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue

            m_eid = _DATA_EID_RE.search(block)
            m_did = _DATA_ID_RE.search(block)
            video_id = (
                m_eid.group(1).strip()
                if m_eid
                else (match.group(1).strip() or (m_did.group(1).strip() if m_did else ""))
            )
            if not video_id:
                video_id = safe_url.rstrip("/").rsplit("/", 1)[-1]
            if video_id in seen_ids or safe_url in seen_urls:
                continue

            if not title:
                slug = safe_url.rstrip("/").rsplit("/", 1)[-1]
                title = _clean_text(slug.replace("_", " "), max_len=200) or video_id

            m_dur = _DURATION_SPAN_RE.search(block)
            duration = _clean_text(m_dur.group(1), max_len=32) if m_dur else ""

            badge = ""
            for badge_re in (_HD_MARK_RE, _CC_MARK_RE, _INTERACTIVE_MARK_RE):
                m_b = badge_re.search(block)
                if m_b:
                    badge = _clean_text(m_b.group(1), max_len=24)
                    if badge:
                        break

            preview_url = ""
            if m_pvv := _ATTR_PVV_RE.search(block):
                cand_pvv = normalize_relative_url(html_unescape(m_pvv.group(1).strip()), f"{root}/")
                if cand_pvv and not is_blocked_ad_url(cand_pvv):
                    try:
                        preview_url = validate_vhub_url(cand_pvv, allow_loopback_for_tests=allow_lb)
                    except ValueError:
                        preview_url = ""

            seen_ids.add(video_id)
            seen_urls.add(safe_url)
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
                    code=extract_av_code(title),
                    preview_url=preview_url,
                    cover_headers=cov_hdrs,
                )
            )

        has_next = False
        if items:
            if _NEXT_PAGE_RE.search(doc):
                has_next = True
            else:
                m_pag = _PAGINATION_BLOCK_RE.search(doc)
                if m_pag:
                    pag_html = m_pag.group(1)
                    has_next = (f"/new/{pg}" in pag_html) or (f"p={pg}" in pag_html)
                else:
                    has_next = len(items) >= 24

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

        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"XVideos 需要站点验证（{challenge}）",
                url=item.url or self.active_base,
                kind=challenge,
            )

        referer = item.url or f"{self.active_base}/"
        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))

        raw_specs: list[tuple[str, str, str, bool]] = [
            (_extract_html5player_str(doc, "setVideoHLS"), "自适应 HLS", "HD", True),
            (_extract_html5player_str(doc, "setVideoUrlHigh"), "MP4 高清", "HD", False),
            (_extract_html5player_str(doc, "setVideoUrlLow"), "MP4 标清", "SD", False),
        ]

        candidates: list[VhubStreamCandidate] = []
        seen_urls: set[str] = set()

        for raw_url, label, quality, default_hls in raw_specs:
            if not raw_url:
                continue
            low_raw = raw_url.lower()
            if low_raw.startswith(("blob:", "data:", "javascript:")):
                continue
            resolved = normalize_relative_url(raw_url, referer)
            if not resolved or resolved in seen_urls or is_blocked_ad_url(resolved):
                continue
            try:
                safe_url = validate_vhub_url(resolved, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue
            seen_urls.add(safe_url)
            cand_is_hls = default_hls or is_hls_url(safe_url)
            candidates.append(
                VhubStreamCandidate(
                    url=safe_url,
                    label=label,
                    quality=quality,
                    is_hls=cand_is_hls,
                )
            )

        subtitles = _extract_subtitles(doc, referer=referer, allow_loopback_for_tests=allow_lb)
        title = item.title or _extract_html5player_str(doc, "setVideoTitle") or _extract_detail_title(doc)
        code = item.code or extract_av_code(title or item.url)

        if not candidates:
            for ld_url in _extract_ld_json_content_urls(doc):
                resolved = normalize_relative_url(ld_url, referer)
                if not resolved or resolved in seen_urls or is_blocked_ad_url(resolved):
                    continue
                try:
                    safe_url = validate_vhub_url(resolved, allow_loopback_for_tests=allow_lb)
                except ValueError:
                    continue
                seen_urls.add(safe_url)
                hls = is_hls_url(safe_url)
                candidates.append(
                    VhubStreamCandidate(
                        url=safe_url,
                        label="自适应 HLS" if hls else "MP4 标清",
                        quality="HD" if hls else "SD",
                        is_hls=hls,
                    )
                )

        if not candidates:
            fallback = extract_static_streams(
                doc,
                base_url=referer,
                default_headers=self.stream_headers("", referer_url=referer),
                allow_loopback_for_tests=allow_lb,
            )
            if fallback is None:
                return None
            return replace(
                fallback,
                headers=self.stream_headers(fallback.url, referer_url=referer),
                subtitles=subtitles or fallback.subtitles,
                preview_url=fallback.preview_url or item.preview_url,
                title=title or fallback.title,
                code=code or fallback.code,
            )

        primary = candidates[0]
        return VhubStreamResult(
            url=primary.url,
            headers=self.stream_headers(primary.url, referer_url=referer),
            is_hls=primary.is_hls,
            subtitles=subtitles,
            preview_url=item.preview_url,
            candidates=tuple(candidates),
            title=title,
            code=code,
        )

    def cover_headers(self, cover_url: str) -> dict[str, str]:
        del cover_url
        return {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Accept": "image/avif,image/webp,image/*;q=0.8,*/*;q=0.8",
        }

    def stream_headers(self, stream_url: str, referer_url: str = "") -> dict[str, str]:
        del stream_url
        ref = str(referer_url or f"{self.active_base}/").strip()
        sp = urlsplit(ref)
        origin = f"{sp.scheme}://{sp.netloc}" if sp.scheme and sp.netloc else self.active_base
        referer = ref if (sp.path and sp.path != "/") else f"{origin}/"
        return {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Referer": referer,
            "Origin": origin,
        }


def create_adapter() -> XVideosAdapter:
    """Factory returning a configured :class:`XVideosAdapter` instance."""
    return XVideosAdapter()


__all__ = ["XVideosAdapter", "create_adapter"]
