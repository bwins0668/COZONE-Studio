"""xHamster static HTML + JSON site adapter for 聚合视频 (vhub).

Pure Python stdlib + ``requests`` (via :class:`VhubSiteAdapter`), zero
``PySide6.QtWebEngine*`` imports, and 100% Lite-compatible:
  * Catalog pages parse ``window.initials`` JSON (``videoThumbProps`` +
    ``paginationProps``) for all cards (including lazy-skeleton items and 4K
    UHD flags), with a static DOM fallback for partial/non-SSR HTML.
  * Detail pages extract the adaptive HLS ``.m3u8`` master playlist (from
    ``window.initials.xplayerSettings.sources`` when plaintext or
    ``<link rel="preload" as="fetch">``), fallback MP4 streams (from
    ``xplayerSettings.sources`` / ``<video>`` / ``<source>``), and WebVTT
    subtitles while filtering out hover-preview trailers and ad hosts.
"""
from __future__ import annotations

from html import unescape as html_unescape
from html.parser import HTMLParser
import json
import re
from typing import Any
from urllib.parse import quote, urlsplit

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
    is_direct_media_url,
    is_hls_url,
    normalize_relative_url,
    validate_vhub_url,
)
from ..vhub_resolver import is_blocked_ad_url

CATEGORIES: tuple[VhubCategory, ...] = (
    VhubCategory(key="trending", label="热门推荐", path_or_tid="/"),
    VhubCategory(key="newest", label="最新上传", path_or_tid="/newest"),
    VhubCategory(key="best", label="精选高分", path_or_tid="/best/weekly"),
    VhubCategory(key="4k", label="4K 超清", path_or_tid="/4k"),
    VhubCategory(key="japanese", label="日系专区", path_or_tid="/categories/japanese"),
)

_CATEGORY_PATHS: dict[str, str] = {c.key: c.path_or_tid for c in CATEGORIES}

_INITIALS_START_RE = re.compile(r"window\.initials\s*=\s*(?=\{)")
_WS_RE = re.compile(r"\s+")
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_TITLE_H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.DOTALL | re.IGNORECASE)
_OG_TITLE_RE = re.compile(
    r"""<meta\b[^>]*property=["']og:title["'][^>]*content=["']([^"']+)["']""",
    re.IGNORECASE,
)
_TITLE_TAG_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_DURATION_TEXT_RE = re.compile(r"\b(\d{1,2}:\d{2}(?::\d{2})?)\b")
_HEX_ONLY_RE = re.compile(r"^[0-9a-fA-F]{32,}$")
_TRAILER_PATH_RE = re.compile(
    r"(?:\.t\.(?:av1\.)?(?:mp4|webm)\b|/(?:preview|trailer|sample|teaser)/)",
    re.IGNORECASE,
)
_MULTI_RES_RE = re.compile(r":(\d{3,4})p:", re.IGNORECASE)
_RES_TOKEN_RE = re.compile(r"(?:^|[^0-9])(2160|1440|1080|720|480|360|240|144)p(?:[^a-z0-9]|$)", re.IGNORECASE)
_RAW_M3U8_RE = re.compile(r"https?:(?:/|\\/){2}[^\s\"'<>\\]+\.m3u8[^\s\"'<>\\]*", re.IGNORECASE)
_DOM_CARD_SPLIT_RE = re.compile(r'(?=<div\b[^>]+data-video-type=["\']video["\'])', re.IGNORECASE)
_DOM_HREF_RE = re.compile(r'href=["\']((?:https?://[^"\']+)?/videos/[^"\']+)["\']', re.IGNORECASE)
_DOM_DATA_SRC_IMG_RE = re.compile(
    r'<img\b[^>]+data-src=["\']([^"\']+\.(?:webp|jpe?g|png)(?:\?[^"\']*)?)["\']',
    re.IGNORECASE,
)
_DOM_SRC_IMG_RE = re.compile(
    r'<img\b[^>]+src=["\']([^"\']+\.(?:webp|jpe?g|png)(?:\?[^"\']*)?)["\']',
    re.IGNORECASE,
)
_DOM_ALT_RE = re.compile(r'alt=["\']([^"\']{2,240})["\']', re.IGNORECASE)
_DOM_TITLE_LINK_RE = re.compile(
    r'class=["\'][^"\']*video-thumb-info__name[^"\']*["\'][^>]*title=["\']([^"\']{2,240})["\']',
    re.IGNORECASE,
)
_DOM_DUR_RE = re.compile(
    r'data-role=["\']video-duration["\'][^>]*>.*?(\d{1,2}:\d{2}(?::\d{2})?)',
    re.DOTALL | re.IGNORECASE,
)
_DOM_BADGE_RE = re.compile(
    r'data-role=["\']video-hd-badge["\'][^>]*>\s*([^<]{1,12})\s*<',
    re.IGNORECASE,
)
_DOM_VIDEO_ID_RE = re.compile(r'data-video-id=["\']([^"\']+)["\']', re.IGNORECASE)
_DOM_PREVIEW_FALLBACK_RE = re.compile(r'data-previewvideo-fallback=["\']([^"\']+)["\']', re.IGNORECASE)
_DOM_PREVIEW_RE = re.compile(r'data-previewvideo=["\']([^"\']+)["\']', re.IGNORECASE)
_NEXT_PAGE_LINK_RE = re.compile(r'<link\b[^>]+rel=["\']next["\']', re.IGNORECASE)

_SKIP_THUMB_BRANCHES: frozenset[str] = frozenset(
    {
        "relatedVideosComponent",
        "relatedVideos",
        "bannerBottom",
        "bannerUnderComments",
        "promo",
    }
)


def _clean_text(value: Any, *, max_len: int = 200) -> str:
    txt = html_unescape(_TAG_STRIP_RE.sub("", str(value or ""))).strip()
    return _WS_RE.sub(" ", txt)[:max_len]


def _format_duration(value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        secs = int(value)
    else:
        raw = str(value).strip()
        if not raw:
            return ""
        m = _DURATION_TEXT_RE.search(raw)
        if m:
            return m.group(1)
        if raw.isdigit():
            secs = int(raw)
        else:
            return ""
    if secs <= 0:
        return ""
    hours, rem = divmod(secs, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def _extract_initials_json(doc: str) -> dict[str, Any] | None:
    """Parse ``window.initials = {...}`` cleanly using ``JSONDecoder.raw_decode``."""
    if not doc or "window.initials" not in doc:
        return None
    decoder = json.JSONDecoder()
    for match in _INITIALS_START_RE.finditer(doc):
        try:
            obj, _end = decoder.raw_decode(doc, match.end())
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _find_video_thumbs(initials: dict[str, Any]) -> list[dict[str, Any]]:
    """Locate the primary ``videoThumbProps`` list inside ``window.initials``."""
    lp = initials.get("layoutPage")
    if isinstance(lp, dict):
        vlp = lp.get("videoListProps")
        if isinstance(vlp, dict) and isinstance(vlp.get("videoThumbProps"), list):
            return [x for x in vlp["videoThumbProps"] if isinstance(x, dict)]

    sr = initials.get("searchResult")
    if isinstance(sr, dict):
        if isinstance(sr.get("videoThumbProps"), list):
            return [x for x in sr["videoThumbProps"] if isinstance(x, dict)]
        vlp = sr.get("videoListProps")
        if isinstance(vlp, dict) and isinstance(vlp.get("videoThumbProps"), list):
            return [x for x in vlp["videoThumbProps"] if isinstance(x, dict)]

    vlp_root = initials.get("videoListProps")
    if isinstance(vlp_root, dict) and isinstance(vlp_root.get("videoThumbProps"), list):
        return [x for x in vlp_root["videoThumbProps"] if isinstance(x, dict)]

    # Shallow BFS fallback for category/tag/channel page component keys
    queue: list[tuple[Any, int]] = [(initials, 0)]
    while queue:
        node, depth = queue.pop(0)
        if depth > 4 or not isinstance(node, dict):
            continue
        for k, v in node.items():
            if k in _SKIP_THUMB_BRANCHES:
                continue
            if k == "videoThumbProps" and isinstance(v, list) and v:
                return [x for x in v if isinstance(x, dict)]
            if isinstance(v, dict):
                queue.append((v, depth + 1))
    return []


def _find_pagination_props(initials: dict[str, Any]) -> dict[str, Any] | None:
    lp = initials.get("layoutPage")
    if isinstance(lp, dict) and isinstance(lp.get("paginationProps"), dict):
        return lp["paginationProps"]
    sr = initials.get("searchResult")
    if isinstance(sr, dict) and isinstance(sr.get("paginationProps"), dict):
        return sr["paginationProps"]
    if isinstance(initials.get("paginationProps"), dict):
        return initials["paginationProps"]
    return None


def _derive_badge(entry: dict[str, Any]) -> str:
    if entry.get("isUHD") or entry.get("is4K"):
        return "4K"
    if entry.get("isVR"):
        return "VR"
    if entry.get("isFHD"):
        return "1080P"
    if entry.get("isHD"):
        return "HD"
    icon = str(entry.get("icon") or "").strip().lower()
    if icon in ("4k", "uhd", "2160p"):
        return "4K"
    if icon in ("vr", "360"):
        return "VR"
    if icon in ("fhd", "1080p"):
        return "1080P"
    if icon in ("hd", "720p"):
        return "HD"
    return ""


def _is_trailer_url(url: str) -> bool:
    u = str(url or "").strip()
    if not u:
        return False
    if _TRAILER_PATH_RE.search(u):
        return True
    try:
        host = (urlsplit(u).hostname or "").lower()
    except ValueError:
        return False
    return host.startswith("thumb-")


def _is_plaintext_url_candidate(raw: Any) -> bool:
    if not isinstance(raw, str):
        return False
    s = raw.strip()
    if not s or _HEX_ONLY_RE.fullmatch(s):
        return False
    low = s.lower()
    return low.startswith(("http://", "https://", "//", "/"))


def _unescape_url(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    s = s.replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/")
    s = s.replace("\\u0026", "&").replace("\\u003d", "=").replace("\\u003D", "=")
    return html_unescape(s).strip()


def _video_id_from_url(url: str) -> str:
    slug = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    if not slug:
        return ""
    tail = slug.rsplit("-", 1)[-1]
    return tail or slug


def _classify_stream_candidate(
    url: str,
    *,
    hint: str = "",
    codec: str = "",
    is_preload: bool = False,
) -> tuple[int, str, str]:
    """Return ``(priority, label, quality)`` for an xHamster stream candidate."""
    low_url = url.lower()
    low_hint = f"{hint} {codec} {url}".lower()
    hls = is_hls_url(url)
    h264_bonus = 3 if ("h264" in low_hint and "av1" not in low_hint) else 0

    if hls:
        multi_heights = [int(h) for h in _MULTI_RES_RE.findall(low_url)]
        is_master = (
            bool(multi_heights)
            or "multi=" in low_url
            or "_tpl_" in low_url
            or is_preload
            or (
                hint.strip().lower() in ("hls", "auto")
                and not _RES_TOKEN_RE.search(low_url)
            )
            or bool(re.search(r"/(?:master|playlist|index)\.m3u8(?:\?|$)", low_url))
        )
        if is_master:
            max_h = max(multi_heights) if multi_heights else 0
            if max_h >= 2160:
                qual = "4K"
            elif max_h >= 1440:
                qual = "1440P"
            elif max_h >= 1080:
                qual = "1080P"
            elif max_h >= 720:
                qual = "720P"
            else:
                qual = "HD"
            return (100 + h264_bonus, "自适应 HLS", qual)

    m_res = _RES_TOKEN_RE.search(low_hint)
    res_num = int(m_res.group(1)) if m_res else 0
    if res_num >= 2160 or "4k" in low_hint or "uhd" in low_hint:
        return ((92 if hls else 78) + h264_bonus, "4K", "4K")
    if res_num >= 1440:
        return ((88 if hls else 72) + h264_bonus, "1440P", "1440P")
    if res_num >= 1080:
        return ((84 if hls else 68) + h264_bonus, "1080P", "1080P")
    if res_num >= 720:
        return ((76 if hls else 60) + h264_bonus, "720P", "720P")
    if res_num >= 480:
        return ((66 if hls else 48) + h264_bonus, "480P", "480P")
    if res_num >= 360:
        return ((58 if hls else 40) + h264_bonus, "360P", "360P")
    if res_num >= 240:
        return ((52 if hls else 34) + h264_bonus, "240P", "240P")
    if res_num >= 144:
        return ((48 if hls else 28) + h264_bonus, "144P", "144P")
    return ((80 if hls else 52) + h264_bonus, "HLS 高清" if hls else "MP4 高清", "HD")


def _extract_page_title(doc: str) -> str:
    for pat in (_OG_TITLE_RE, _TITLE_H1_RE, _TITLE_TAG_RE):
        m = pat.search(doc)
        if m:
            txt = _clean_text(m.group(1))
            if txt:
                return txt
    return ""


class _DetailMediaHTMLParser(HTMLParser):
    """Extract preload HLS links, ``<video>``/``<source>`` fallbacks, and ``<track>`` tags."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.preload_urls: list[str] = []
        self.video_urls: list[tuple[str, str]] = []  # (hint, url)
        self.subtitles: list[tuple[str, str, str]] = []  # (lang, label, url)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
        if t == "link":
            rel = amap.get("rel", "").lower()
            href = amap.get("href", "")
            if "preload" in rel and href and (".m3u8" in href.lower() or ".mp4" in href.lower()):
                self.preload_urls.append(href)
        elif t in ("video", "source"):
            hint = " ".join(
                amap.get(k, "") for k in ("label", "title", "data-quality", "size", "res") if amap.get(k)
            )
            for key in ("src", "data-src", "data-hls-url", "data-video-url"):
                val = amap.get(key, "")
                if val:
                    self.video_urls.append((hint, val))
        elif t == "a":
            cls = amap.get("class", "").lower()
            href = amap.get("href", "")
            if href and "no-player" in cls and (".mp4" in href.lower() or ".m3u8" in href.lower()):
                self.video_urls.append(("fallback", href))
        elif t == "track":
            kind = amap.get("kind", "subtitles").lower()
            src = amap.get("src", "")
            if src and kind in ("subtitles", "captions", ""):
                lang = amap.get("srclang", "") or "und"
                label = amap.get("label", "") or lang
                self.subtitles.append((lang, label, src))


class XHamsterAdapter(VhubSiteAdapter):
    """xHamster static HTML + ``window.initials`` adapter (100% Lite-compatible)."""

    key: str = "xhamster"
    title: str = "xHamster"
    mirrors: tuple[str, ...] = ("https://xhamster.com",)
    requires_webengine_catalog: bool = False
    requires_webengine_stream: bool = False

    def categories(self) -> list[VhubCategory]:
        return list(CATEGORIES)

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base).rstrip("/")
        pg = max(1, int(page or 1))
        cat_raw = str(category or "").strip()
        if cat_raw in _CATEGORY_PATHS:
            path = _CATEGORY_PATHS[cat_raw]
        elif cat_raw.startswith("/"):
            path = cat_raw
        else:
            path = CATEGORIES[0].path_or_tid

        if "?" in path:
            base_path, query = path.split("?", 1)
            clean_path = base_path.strip("/")
            if pg <= 1:
                prefix = f"{root}/{clean_path}" if clean_path else f"{root}/"
            else:
                prefix = f"{root}/{clean_path}/{pg}" if clean_path else f"{root}/{pg}"
            return f"{prefix}?{query}"

        clean_path = path.strip("/")
        if pg <= 1:
            return f"{root}/{clean_path}" if clean_path else f"{root}/"
        return f"{root}/{clean_path}/{pg}" if clean_path else f"{root}/{pg}"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        q_raw = str(query or "").strip()
        pg = max(1, int(page or 1))
        if not q_raw:
            return self.build_list_url(page=pg, base=base)
        root = (base or self.active_base).rstrip("/")
        encoded = quote(q_raw, safe="")
        if pg <= 1:
            return f"{root}/search/{encoded}"
        return f"{root}/search/{encoded}?page={pg}"

    def _safe_url(self, raw_url: str, *, base_url: str) -> str:
        cleaned = _unescape_url(raw_url)
        if not cleaned or cleaned.startswith(("blob:", "data:", "javascript:")):
            return ""
        resolved = normalize_relative_url(cleaned, base_url)
        if not resolved or is_blocked_ad_url(resolved):
            return ""
        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        try:
            return validate_vhub_url(resolved, allow_loopback_for_tests=allow_lb)
        except ValueError:
            return ""

    def _items_from_initials(
        self,
        initials: dict[str, Any],
        *,
        base_url: str,
    ) -> list[VhubVideoItem]:
        thumbs = _find_video_thumbs(initials)
        items: list[VhubVideoItem] = []
        seen_urls: set[str] = set()
        for entry in thumbs:
            vtype = str(entry.get("videoType") or "video").strip().lower()
            if vtype and vtype not in ("video", "short"):
                continue

            raw_page_url = str(entry.get("pageURL") or entry.get("url") or "").strip()
            safe_url = self._safe_url(raw_page_url, base_url=base_url)
            if not safe_url or "/videos/" not in urlsplit(safe_url).path or safe_url in seen_urls:
                continue

            raw_cover = (
                str(entry.get("imageURL") or "").strip()
                or str(entry.get("thumbURL") or "").strip()
                or str(entry.get("previewThumbURL") or "").strip()
            )
            cover_url = self._safe_url(raw_cover, base_url=base_url)
            if not cover_url:
                continue

            title = _clean_text(entry.get("title") or "") or _video_id_from_url(safe_url)
            if not title:
                continue

            seen_urls.add(safe_url)
            vid = str(entry.get("id") or "").strip() or _video_id_from_url(safe_url)
            duration = _format_duration(entry.get("duration"))
            badge = _derive_badge(entry)
            raw_preview = str(entry.get("trailerFallbackUrl") or entry.get("trailerURL") or "").strip()
            preview_url = self._safe_url(raw_preview, base_url=base_url) if raw_preview else ""
            cov_hdrs = tuple(self.cover_headers(cover_url).items())

            items.append(
                VhubVideoItem(
                    site_key=self.key,
                    video_id=vid,
                    title=title,
                    url=safe_url,
                    cover_url=cover_url,
                    duration=duration,
                    badge=badge,
                    code=extract_av_code(title),
                    preview_url=preview_url,
                    cover_headers=cov_hdrs,
                )
            )
        return items

    def _items_from_dom(self, doc: str, *, base_url: str) -> list[VhubVideoItem]:
        items: list[VhubVideoItem] = []
        seen_urls: set[str] = set()
        chunks = _DOM_CARD_SPLIT_RE.split(doc)[1:]
        for chunk in chunks:
            window = chunk[:5000]
            m_href = _DOM_HREF_RE.search(window)
            m_img = _DOM_DATA_SRC_IMG_RE.search(window) or _DOM_SRC_IMG_RE.search(window)
            if not (m_href and m_img):
                continue

            safe_url = self._safe_url(m_href.group(1), base_url=base_url)
            cover_url = self._safe_url(m_img.group(1), base_url=base_url)
            if not safe_url or not cover_url or safe_url in seen_urls:
                continue

            m_title = _DOM_TITLE_LINK_RE.search(window) or _DOM_ALT_RE.search(window)
            title = _clean_text(m_title.group(1) if m_title else "") or _video_id_from_url(safe_url)
            if not title:
                continue

            seen_urls.add(safe_url)
            m_vid = _DOM_VIDEO_ID_RE.search(window)
            vid = m_vid.group(1).strip() if m_vid else _video_id_from_url(safe_url)
            m_dur = _DOM_DUR_RE.search(window)
            duration = m_dur.group(1).strip() if m_dur else ""
            m_badge = _DOM_BADGE_RE.search(window)
            badge = _clean_text(m_badge.group(1), max_len=12).upper() if m_badge else ""
            m_prev = _DOM_PREVIEW_FALLBACK_RE.search(window) or _DOM_PREVIEW_RE.search(window)
            preview_url = self._safe_url(m_prev.group(1), base_url=base_url) if m_prev else ""
            cov_hdrs = tuple(self.cover_headers(cover_url).items())

            items.append(
                VhubVideoItem(
                    site_key=self.key,
                    video_id=vid,
                    title=title,
                    url=safe_url,
                    cover_url=cover_url,
                    duration=duration,
                    badge=badge,
                    code=extract_av_code(title),
                    preview_url=preview_url,
                    cover_headers=cov_hdrs,
                )
            )
        return items

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        doc = str(html or "")
        pg = max(1, int(page or 1))
        root = base_url or self.active_base

        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"xHamster 需要站点验证（{challenge}）",
                url=root,
                kind=challenge,
            )

        initials = _extract_initials_json(doc)
        items = self._items_from_initials(initials, base_url=root) if initials else []
        if not items:
            items = self._items_from_dom(doc, base_url=root)

        has_next: bool | None = None
        if initials:
            pag = _find_pagination_props(initials)
            if pag:
                try:
                    cur = int(pag.get("currentPageNumber") or pg)
                    last = int(pag.get("lastPageNumber") or 0)
                    if last > 0:
                        has_next = cur < last
                except (TypeError, ValueError):
                    pass
        if has_next is None:
            has_next = bool(
                items
                and (
                    _NEXT_PAGE_LINK_RE.search(doc)
                    or f"page={pg + 1}" in doc
                    or f'/{pg + 1}"' in doc
                    or len(items) >= 10
                )
            )

        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg,
            has_next=has_next,
            categories=tuple(self.categories()),
        )

    def _collect_initials_streams(
        self,
        initials: dict[str, Any],
        raw_candidates: list[tuple[str, str, str, bool]],
        raw_subtitles: list[tuple[str, str, str, bool]],
    ) -> tuple[str, str]:
        """Extract plaintext stream URLs, subtitles, title, and trailer from ``window.initials``."""
        title = ""
        preview_url = ""

        vm = initials.get("videoModel")
        if isinstance(vm, dict):
            title = _clean_text(vm.get("title") or vm.get("titleLocalized") or "")
            tr = vm.get("trailerURL")
            if _is_plaintext_url_candidate(tr):
                preview_url = str(tr).strip()
            self._collect_sources_dict(vm.get("sources"), raw_candidates)

        xp = initials.get("xplayerSettings")
        if isinstance(xp, dict):
            if not title and isinstance(xp.get("videoInfo"), dict):
                title = _clean_text(xp["videoInfo"].get("title") or "")
            self._collect_sources_dict(xp.get("sources"), raw_candidates)

        xpp = initials.get("xplayerPluginSettings")
        if isinstance(xpp, dict):
            subs = xpp.get("subtitles")
            if isinstance(subs, dict) and isinstance(subs.get("tracks"), list):
                for track in subs["tracks"]:
                    if not isinstance(track, dict):
                        continue
                    urls = track.get("urls")
                    vtt_url = ""
                    if isinstance(urls, dict):
                        vtt_url = str(urls.get("vtt") or urls.get("srt") or "").strip()
                    elif isinstance(track.get("url"), str):
                        vtt_url = track["url"].strip()
                    if vtt_url:
                        lang = str(track.get("lang") or "und").strip()
                        label = _clean_text(track.get("label") or lang, max_len=64)
                        is_orig = bool(track.get("isOriginal"))
                        raw_subtitles.append((lang, label, vtt_url, is_orig))

        return title, preview_url

    def _collect_sources_dict(
        self,
        sources: Any,
        raw_candidates: list[tuple[str, str, str, bool]],
    ) -> None:
        if not isinstance(sources, dict):
            return

        hls = sources.get("hls")
        if isinstance(hls, str):
            if _is_plaintext_url_candidate(hls):
                raw_candidates.append((hls, "hls", "", False))
        elif isinstance(hls, dict):
            for codec, entry in hls.items():
                if isinstance(entry, str):
                    if _is_plaintext_url_candidate(entry):
                        raw_candidates.append((entry, "hls", str(codec), False))
                elif isinstance(entry, dict):
                    for key in ("url", "fallback"):
                        val = entry.get(key)
                        if _is_plaintext_url_candidate(val):
                            raw_candidates.append((str(val), "hls", str(codec), False))

        standard = sources.get("standard")
        if isinstance(standard, dict):
            for codec, entries in standard.items():
                if isinstance(entries, list):
                    for entry in entries:
                        if not isinstance(entry, dict):
                            continue
                        hint = str(entry.get("quality") or entry.get("label") or "")
                        for key in ("url", "fallback"):
                            val = entry.get(key)
                            if _is_plaintext_url_candidate(val):
                                raw_candidates.append((str(val), hint, str(codec), False))
                elif isinstance(entries, str) and _is_plaintext_url_candidate(entries):
                    raw_candidates.append((entries, str(codec), "", False))

        mp4 = sources.get("mp4")
        if isinstance(mp4, dict):
            for qual, val in mp4.items():
                if _is_plaintext_url_candidate(val):
                    raw_candidates.append((str(val), str(qual), "h264", False))
        elif isinstance(mp4, list):
            for entry in mp4:
                if isinstance(entry, dict):
                    val = entry.get("url")
                    if _is_plaintext_url_candidate(val):
                        hint = str(entry.get("quality") or entry.get("label") or "")
                        raw_candidates.append((str(val), hint, "h264", False))

    def parse_stream_html(self, html: str, item: VhubVideoItem) -> VhubStreamResult | None:
        doc = str(html or "")
        referer = item.url or f"{self.active_base}/"

        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"xHamster 需要站点验证（{challenge}）",
                url=referer,
                kind=challenge,
            )

        if not doc.strip():
            return None

        # (raw_url, hint, codec, is_preload)
        raw_candidates: list[tuple[str, str, str, bool]] = []
        # (lang, label, raw_url, is_original)
        raw_subtitles: list[tuple[str, str, str, bool]] = []

        initials = _extract_initials_json(doc)
        initials_title = ""
        initials_preview = ""
        if initials:
            initials_title, initials_preview = self._collect_initials_streams(
                initials,
                raw_candidates,
                raw_subtitles,
            )

        parser = _DetailMediaHTMLParser()
        try:
            parser.feed(doc)
        except Exception:  # noqa: BLE001
            pass

        for preload_u in parser.preload_urls:
            raw_candidates.append((preload_u, "preload", "", True))
        for hint, vid_u in parser.video_urls:
            raw_candidates.append((vid_u, hint, "", False))
        for lang, label, sub_u in parser.subtitles:
            raw_subtitles.append((lang, label, sub_u, False))

        # Final regex scan for any .m3u8 URL if structured extraction found no HLS yet
        if not any(".m3u8" in u.lower() for u, _h, _c, _p in raw_candidates):
            for match in _RAW_M3U8_RE.finditer(doc):
                raw_candidates.append((match.group(0), "regex_hls", "", False))

        scored: dict[str, tuple[int, VhubStreamCandidate]] = {}
        for raw_u, hint, codec, is_preload in raw_candidates:
            safe_url = self._safe_url(raw_u, base_url=referer)
            if not safe_url:
                continue
            if not is_direct_media_url(safe_url):
                continue
            if _is_trailer_url(safe_url):
                continue

            prio, label, quality = _classify_stream_candidate(
                safe_url,
                hint=hint,
                codec=codec,
                is_preload=is_preload,
            )
            cand = VhubStreamCandidate(
                url=safe_url,
                label=label,
                quality=quality,
                is_hls=is_hls_url(safe_url),
            )
            prev = scored.get(safe_url)
            if prev is None or prio > prev[0]:
                scored[safe_url] = (prio, cand)

        if not scored:
            return None

        ordered = [cand for _score, cand in sorted(scored.values(), key=lambda kv: kv[0], reverse=True)]
        primary = ordered[0]

        # Original-language subtitles first, preserving relative order
        raw_subtitles.sort(key=lambda row: 0 if row[3] else 1)
        subtitles: list[VhubSubtitleTrack] = []
        seen_subs: set[str] = set()
        for lang, label, raw_sub, _is_orig in raw_subtitles:
            safe_sub = self._safe_url(raw_sub, base_url=referer)
            if not safe_sub or safe_sub in seen_subs:
                continue
            seen_subs.add(safe_sub)
            subtitles.append(VhubSubtitleTrack(lang=lang, label=label, url=safe_sub))

        preview_url = (
            self._safe_url(initials_preview, base_url=referer) if initials_preview else ""
        ) or item.preview_url
        title = item.title or initials_title or _extract_page_title(doc)
        code = item.code or extract_av_code(title or item.url)

        return VhubStreamResult(
            url=primary.url,
            headers=self.stream_headers(primary.url, referer_url=referer),
            is_hls=primary.is_hls,
            subtitles=tuple(subtitles),
            preview_url=preview_url,
            candidates=tuple(ordered),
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


def create_adapter() -> XHamsterAdapter:
    """Factory used by ``vhub_registry`` to instantiate :class:`XHamsterAdapter`."""
    return XHamsterAdapter()


__all__ = ["CATEGORIES", "XHamsterAdapter", "create_adapter"]
