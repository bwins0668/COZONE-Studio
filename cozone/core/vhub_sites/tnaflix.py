"""TnaFlix site adapter for 聚合视频 (vhub).

100% Tier-1 static HTML & Lite-compatible (zero ``PySide6`` / ``QtWebEngine`` /
``bs4`` / ``lxml`` dependencies):
  * Catalog & search via public HTML on ``www.tnaflix.com`` (categories
    ``/new``, ``/featured``, ``/toprated``, ``/hd-videos``, ``/asian-porn``,
    path pagination ``/{page}``, search ``/search?what={query}&page={page}``).
  * Detail HTML extracts all ``<source src="https://...mp4..." size="...">``
    streams (plus HLS fallback) sorted highest quality first.
"""
from __future__ import annotations

from html import unescape as html_unescape
from html.parser import HTMLParser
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

try:
    from ..vhub_models import is_compliant_vhub_text
except ImportError:
    _COMPLIANCE_BLOCK_RE = re.compile(
        r"偷拍|针孔|厕拍|街拍偷|迷奸|强奸|未成年|幼女|萝莉|儿童|小学生|中学生|高中生|乱伦|兽交|人兽|暗网",
        re.IGNORECASE,
    )
    _NON_VIDEO_CATEGORY_RE = re.compile(r"小说|美图|图片|资讯", re.IGNORECASE)

    def is_compliant_vhub_text(text: str, *, is_category: bool = False) -> bool:
        raw = str(text or "").strip()
        if not raw:
            return True
        if _COMPLIANCE_BLOCK_RE.search(raw):
            return False
        if is_category and _NON_VIDEO_CATEGORY_RE.search(raw):
            return False
        return True


TNAFLIX_BASE = "https://www.tnaflix.com"

TNAFLIX_CATEGORIES: tuple[VhubCategory, ...] = (
    VhubCategory("latest", "最新上传", "/new"),
    VhubCategory("popular", "热门推荐", "/featured"),
    VhubCategory("top-rated", "高分精选", "/toprated"),
    VhubCategory("hd", "高清专区", "/hd-videos"),
    VhubCategory("asian", "亚洲专区", "/asian-porn"),
)

_CATEGORY_MAP: dict[str, VhubCategory] = {cat.key: cat for cat in TNAFLIX_CATEGORIES}

_WS_RE = re.compile(r"\s+")
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_VIDEO_ID_URL_RE = re.compile(r"/video(\d+)(?:[/?#]|$)", re.IGNORECASE)
_DURATION_RE = re.compile(r"\b(\d{1,3}:\d{2}(?::\d{2})?)\b")
_RES_HEIGHT_RE = re.compile(r"(?<![0-9])(2160|1440|1080|720|540|480|360|240|144)p?(?![0-9])", re.IGNORECASE)
_BADGE_4K_RE = re.compile(r"(?<![A-Za-z0-9])(?:4k|2160p?|uhd)(?![A-Za-z0-9])", re.IGNORECASE)
_TRAILER_URL_RE = re.compile(r"(?:/trailer/|/trailer\.mp4|preview\.mp4)", re.IGNORECASE)
_AD_HOST_RE = re.compile(
    r"(?:exoclick|exosrv|realsrv|magsrv|juicyads|trafficjunky|tsyndicate|popads|popcash|"
    r"adsterra|stripchat|chaturbate|doubleclick|googlesyndication|clickadu|xlviirdr|mnaspm)",
    re.IGNORECASE,
)

_VIDEO_TAG_RE = re.compile(r"<video\b[^>]*>(.*?)</video>", re.IGNORECASE | re.DOTALL)
_SOURCE_TAG_RE = re.compile(r"<source\b([^>]+)>", re.IGNORECASE)
_ATTR_RE = re.compile(r"""([a-zA-Z0-9_-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.DOTALL)
_RAW_MEDIA_URL_RE = re.compile(
    r"""((?:https?:)?//[^\s"'<>\\]+\.(?:m3u8|mp4)(?:\?[^\s"'<>\\]*)?)""",
    re.IGNORECASE,
)
_CANONICAL_RE = re.compile(
    r"""<link\b[^>]*(?:rel=["']canonical["'][^>]*href=["']([^"']+)["']|href=["']([^"']+)["'][^>]*rel=["']canonical["'])""",
    re.IGNORECASE,
)
_H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
_OG_TITLE_RE = re.compile(
    r"""<meta\b[^>]*(?:property=["']og:title["'][^>]*content=["']([^"']+)["']|content=["']([^"']+)["'][^>]*property=["']og:title["'])""",
    re.IGNORECASE,
)
_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_PAG_PAGE_NUM_RE = re.compile(r"(?:/(\d+)(?:[/?#]|$)|[?&]page=(\d+)\b)")

_COVER_ATTRS: tuple[str, ...] = ("data-src", "data-original", "data-lazy-src", "src")


def _clean_text(raw: Any, *, max_len: int = 200) -> str:
    txt = html_unescape(_TAG_STRIP_RE.sub("", str(raw or ""))).strip()
    return _WS_RE.sub(" ", txt)[:max_len]


def _parse_attrs(attr_blob: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _ATTR_RE.finditer(attr_blob):
        key = m.group(1).lower()
        val = m.group(2) if m.group(2) is not None else (m.group(3) or "")
        out[key] = html_unescape(val).strip()
    return out


def _is_ad_url(url: str) -> bool:
    raw = str(url or "").strip()
    if not raw:
        return True
    try:
        sp = urlsplit(raw)
    except ValueError:
        return True
    host = (sp.hostname or "").lower()
    if not host:
        return True
    if _AD_HOST_RE.search(host):
        return True
    path_low = (sp.path or "").lower()
    return "/vast" in path_low or "/smartpop/" in path_low


def _is_placeholder_cover(url: str) -> bool:
    low = str(url or "").strip().lower()
    if not low or low.startswith(("data:", "javascript:", "blob:")):
        return True
    return "placeholder" in low or "blank.gif" in low or "no_image" in low


def _normalize_badge(raw: str) -> str:
    text = _clean_text(raw, max_len=16)
    if not text:
        return ""
    if _BADGE_4K_RE.search(text):
        return "4K"
    m = _RES_HEIGHT_RE.search(text)
    if m:
        h = int(m.group(1))
        if h >= 2160:
            return "4K"
        return f"{h}p"
    low = text.lower()
    if "hd" in low or "full" in low:
        return "HD"
    return text[:12]


def _classify_stream_quality(url: str, size_hint: str = "", *, is_hls: bool = False) -> tuple[int, str, str]:
    """Return ``(sort_height, display_label, quality_code)``."""
    hint = _clean_text(size_hint, max_len=32)
    height = 0
    if hint.isdigit():
        height = int(hint)
    elif _BADGE_4K_RE.search(hint):
        height = 2160
    else:
        m = _RES_HEIGHT_RE.search(hint)
        if m:
            height = int(m.group(1))

    if height <= 0:
        path = urlsplit(url).path
        if _BADGE_4K_RE.search(path):
            height = 2160
        else:
            m_u = _RES_HEIGHT_RE.search(path)
            if m_u:
                height = int(m_u.group(1))

    if height >= 2160:
        return (2160, "4K", "4K")
    if height >= 1440:
        return (1440, "1440p", "1440P")
    if height >= 1080:
        return (1080, "1080p", "1080P")
    if height >= 720:
        return (720, "720p", "720P")
    if height >= 540:
        return (540, "540p", "540P")
    if height >= 480:
        return (480, "480p", "480P")
    if height >= 360:
        return (360, "360p", "360P")
    if height >= 240:
        return (240, "240p", "240P")
    if height >= 144:
        return (144, "144p", "144P")
    if is_hls:
        return (720, "自适应 HLS", "HD")
    return (480, "MP4 高清", "HD")


def _extract_canonical_url(doc: str) -> str:
    m = _CANONICAL_RE.search(doc)
    if not m:
        return ""
    return html_unescape(str(m.group(1) or m.group(2) or "").strip())


def _extract_page_title(doc: str) -> str:
    for pat in (_H1_RE, _OG_TITLE_RE, _TITLE_RE):
        m = pat.search(doc)
        if not m:
            continue
        raw = m.group(1) if m.lastindex == 1 else (m.group(1) or m.group(2))
        txt = _clean_text(raw, max_len=200)
        if txt:
            txt = re.sub(r"\s*[-|]\s*TNAFLIX(?:\.COM)?\s*$", "", txt, flags=re.IGNORECASE).strip()
            if txt:
                return txt
    return ""


class _TnaFlixCatalogParser(HTMLParser):
    """Stdlib HTML parser for TnaFlix ``div[data-vid]`` video cards and pagination."""

    def __init__(self, *, page: int = 1) -> None:
        super().__init__(convert_charrefs=True)
        self._page = max(1, int(page or 1))
        self.cards: list[dict[str, Any]] = []
        self.has_pagination: bool = False
        self.has_next_link: bool = False
        self.has_rel_next: bool = False

        # Active card tracking
        self._card: dict[str, Any] | None = None
        self._card_div_depth: int = 0
        self._in_title_a: bool = False
        self._capture_target: str = ""  # "duration" | "badge" | ""
        self._capture_depth: int = 0

        # Pagination tracking
        self._in_pagination: bool = False
        self._pag_tag: str = ""
        self._pag_depth: int = 0
        self._in_next_li: bool = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
        cls_tokens = set(amap.get("class", "").lower().split())

        if t == "link" and amap.get("rel", "").lower() == "next" and amap.get("href"):
            self.has_rel_next = True
            return

        # Pagination block
        if not self._in_pagination and t in ("ul", "div", "nav") and "pagination" in cls_tokens:
            self.has_pagination = True
            self._in_pagination = True
            self._pag_tag = t
            self._pag_depth = 1
            return

        if self._in_pagination:
            if t == self._pag_tag:
                self._pag_depth += 1
            elif t == "li" and ("pagination-next" in cls_tokens or "next" in cls_tokens):
                if "disabled" not in cls_tokens:
                    self._in_next_li = True
            elif t == "a":
                href = amap.get("href", "")
                if href and not href.startswith(("#", "javascript:")):
                    if self._in_next_li or amap.get("rel", "").lower() == "next":
                        self.has_next_link = True
                    else:
                        m_pg = _PAG_PAGE_NUM_RE.search(href)
                        if m_pg:
                            num = int(m_pg.group(1) or m_pg.group(2))
                            if num == self._page + 1:
                                self.has_next_link = True
            return

        # Card start: <div data-vid="5067331" ...>
        if self._card is None:
            vid = amap.get("data-vid", "")
            if t == "div" and vid.isdigit():
                self._card = {
                    "vid": vid,
                    "href": "",
                    "title_text": [],
                    "link_title": "",
                    "img_alt": "",
                    "cover": "",
                    "preview": "",
                    "duration": [],
                    "badge": [],
                }
                self._card_div_depth = 1
                self._in_title_a = False
                self._capture_target = ""
                self._capture_depth = 0
            return

        card = self._card
        if t == "div":
            self._card_div_depth += 1
            if "video-duration" in cls_tokens or "duration" in cls_tokens:
                self._capture_target = "duration"
                self._capture_depth = self._card_div_depth
            elif "max-quality" in cls_tokens or "video-quality" in cls_tokens or "hd-badge" in cls_tokens:
                self._capture_target = "badge"
                self._capture_depth = self._card_div_depth
            return

        if t == "span" and not self._capture_target:
            if "video-duration" in cls_tokens or "duration" in cls_tokens:
                self._capture_target = "duration"
                self._capture_depth = -1
            elif "max-quality" in cls_tokens or "video-quality" in cls_tokens or "hd-badge" in cls_tokens:
                self._capture_target = "badge"
                self._capture_depth = -1
            return

        if t == "a":
            href = amap.get("href", "")
            trailer = amap.get("data-trailer", "") or amap.get("data-preview", "")
            if trailer and not card["preview"]:
                card["preview"] = trailer
            if href and _VIDEO_ID_URL_RE.search(href):
                if not card["href"] or "video-thumb" in cls_tokens or "thumb" in cls_tokens:
                    card["href"] = href
                if amap.get("title") and not card["link_title"]:
                    card["link_title"] = amap["title"]
                if "video-title" in cls_tokens:
                    self._in_title_a = True
            return

        if t == "img":
            if not card["cover"]:
                for attr in _COVER_ATTRS:
                    cand = amap.get(attr, "")
                    if cand and not _is_placeholder_cover(cand):
                        card["cover"] = cand
                        break
            if amap.get("alt") and not card["img_alt"]:
                card["img_alt"] = amap["alt"]

    def handle_data(self, data: str) -> None:
        if self._card is None or not data:
            return
        if self._capture_target == "duration":
            self._card["duration"].append(data)
        elif self._capture_target == "badge":
            self._card["badge"].append(data)
        elif self._in_title_a:
            self._card["title_text"].append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._in_pagination:
            if t == "li":
                self._in_next_li = False
            elif t == self._pag_tag:
                self._pag_depth -= 1
                if self._pag_depth <= 0:
                    self._in_pagination = False
                    self._pag_tag = ""
                    self._in_next_li = False
            return

        if self._card is None:
            return

        if t == "a" and self._in_title_a:
            self._in_title_a = False
        elif t == "span" and self._capture_depth == -1:
            self._capture_target = ""
            self._capture_depth = 0
        elif t == "div":
            if self._capture_target and self._card_div_depth == self._capture_depth:
                self._capture_target = ""
                self._capture_depth = 0
            self._card_div_depth -= 1
            if self._card_div_depth <= 0:
                self.cards.append(self._card)
                self._card = None
                self._card_div_depth = 0
                self._in_title_a = False
                self._capture_target = ""
                self._capture_depth = 0


class TnaFlixAdapter(VhubSiteAdapter):
    """TnaFlix static HTML catalog & multi-quality MP4/HLS stream adapter (Lite-safe)."""

    key: str = "tnaflix"
    title: str = "TnaFlix"
    mirrors: tuple[str, ...] = (TNAFLIX_BASE,)
    requires_webengine_catalog: bool = False
    requires_webengine_stream: bool = False

    def __init__(
        self,
        *,
        mirrors: tuple[str, ...] | None = None,
        timeout: float = 10.0,
        allow_loopback_for_tests: bool = False,
    ) -> None:
        if mirrors is not None:
            cleaned = tuple(str(m).strip().rstrip("/") for m in mirrors if str(m or "").strip())
            if cleaned:
                self.mirrors = cleaned
        self.timeout = float(timeout)
        self._allow_loopback_for_tests = bool(allow_loopback_for_tests)

    def categories(self) -> list[VhubCategory]:
        return list(TNAFLIX_CATEGORIES)

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base or TNAFLIX_BASE).rstrip("/")
        cat_raw = str(category or "").strip()
        if cat_raw in _CATEGORY_MAP:
            path = _CATEGORY_MAP[cat_raw].path_or_tid
        elif cat_raw.startswith("/"):
            path = "/" + cat_raw.strip("/")
        else:
            path = TNAFLIX_CATEGORIES[0].path_or_tid

        pg = max(1, int(page or 1))
        if pg <= 1:
            return f"{root}{path}"
        return f"{root}{path.rstrip('/')}/{pg}"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base or TNAFLIX_BASE).rstrip("/")
        pg = max(1, int(page or 1))
        cleaned = _WS_RE.sub(" ", str(query or "").strip())
        if not cleaned:
            return self.build_list_url(TNAFLIX_CATEGORIES[0].key, page=pg, base=root)
        encoded = quote_plus(cleaned)
        if pg <= 1:
            return f"{root}/search?what={encoded}"
        return f"{root}/search?what={encoded}&page={pg}"

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        doc = str(html or "")
        pg = max(1, int(page or 1))
        root = str(base_url or self.active_base or TNAFLIX_BASE).strip() or TNAFLIX_BASE
        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))

        parser = _TnaFlixCatalogParser(page=pg)
        try:
            parser.feed(doc)
        except Exception:  # noqa: BLE001
            pass

        items: list[VhubVideoItem] = []
        seen_urls: set[str] = set()
        seen_ids: set[str] = set()

        for card in parser.cards:
            raw_href = str(card.get("href") or "").strip()
            raw_cover = str(card.get("cover") or "").strip()
            if not raw_href or not raw_cover:
                continue

            full_url = normalize_relative_url(raw_href, root)
            cover_url = normalize_relative_url(raw_cover, root)
            if not full_url or not cover_url:
                continue
            if _is_ad_url(full_url) or _is_ad_url(cover_url):
                continue

            try:
                safe_url = validate_vhub_url(full_url, allow_loopback_for_tests=allow_lb)
                safe_cover = validate_vhub_url(cover_url, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue

            m_vid = _VIDEO_ID_URL_RE.search(urlsplit(safe_url).path)
            video_id = str(card.get("vid") or "").strip() or (m_vid.group(1) if m_vid else "")
            if not video_id:
                video_id = safe_url.rstrip("/").rsplit("/", 1)[-1]
            if video_id in seen_ids or safe_url in seen_urls:
                continue

            title = (
                _clean_text("".join(card.get("title_text") or ()))
                or _clean_text(card.get("link_title"))
                or _clean_text(card.get("img_alt"))
                or safe_url.rstrip("/").rsplit("/", 1)[-1]
            )
            if not title or not is_compliant_vhub_text(title):
                continue

            dur_raw = _clean_text("".join(card.get("duration") or ()), max_len=24)
            m_dur = _DURATION_RE.search(dur_raw)
            duration = m_dur.group(1) if m_dur else ""

            badge = _normalize_badge("".join(card.get("badge") or ()))
            if not badge:
                if _BADGE_4K_RE.search(title):
                    badge = "4K"
                elif "/hd-videos" in root.lower():
                    badge = "HD"

            preview_url = ""
            raw_prev = str(card.get("preview") or "").strip()
            if raw_prev:
                cand_prev = normalize_relative_url(raw_prev, root)
                if cand_prev and is_direct_media_url(cand_prev) and not _is_ad_url(cand_prev):
                    try:
                        preview_url = validate_vhub_url(cand_prev, allow_loopback_for_tests=allow_lb)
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

        if not items:
            challenge = detect_challenge_kind(doc)
            if challenge is not None:
                raise VhubChallengeError(
                    f"{self.title} 需要站点验证（{challenge}）",
                    url=root,
                    kind=challenge,
                )

        if parser.has_pagination:
            has_next = parser.has_next_link or parser.has_rel_next
        else:
            has_next = parser.has_rel_next or len(items) >= 20

        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg,
            has_next=has_next,
            categories=tuple(self.categories()),
        )

    def parse_stream_html(self, html: str, item: VhubVideoItem) -> VhubStreamResult | None:
        doc = str(html or "")
        detail_ref = str(item.url or "").strip() or _extract_canonical_url(doc) or f"{self.active_base}/"

        challenge = detect_challenge_kind(doc)
        if challenge == "cloudflare":
            raise VhubChallengeError(
                f"{self.title} 需要站点验证（{challenge}）",
                url=detail_ref,
                kind=challenge,
            )

        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        scored: dict[str, tuple[tuple[int, int], VhubStreamCandidate]] = {}
        preview_url = str(item.preview_url or "").strip()

        def _register_source(raw_src: str, size_hint: str = "", mime_type: str = "") -> None:
            nonlocal preview_url
            cleaned = html_unescape(str(raw_src or "").strip())
            if not cleaned or cleaned.startswith(("blob:", "data:", "javascript:")):
                return
            resolved = normalize_relative_url(cleaned, detail_ref)
            if not resolved or not is_direct_media_url(resolved) or _is_ad_url(resolved):
                return
            try:
                safe_url = validate_vhub_url(resolved, allow_loopback_for_tests=allow_lb)
            except ValueError:
                return
            if _TRAILER_URL_RE.search(urlsplit(safe_url).path):
                if not preview_url:
                    preview_url = safe_url
                return

            cand_hls = is_hls_url(safe_url) or ("mpegurl" in mime_type.lower())
            height, label, quality = _classify_stream_quality(safe_url, size_hint, is_hls=cand_hls)
            rank_key = (height, 1 if cand_hls else 0)
            cand = VhubStreamCandidate(
                url=safe_url,
                label=label,
                quality=quality,
                is_hls=cand_hls,
            )
            prev = scored.get(safe_url)
            if prev is None or rank_key > prev[0]:
                scored[safe_url] = (rank_key, cand)

        # 1. Primary: <source src="..." size="..."> inside <video> player blocks
        video_blocks = _VIDEO_TAG_RE.findall(doc)
        for block in video_blocks:
            for m_src in _SOURCE_TAG_RE.finditer(block):
                attrs = _parse_attrs(m_src.group(1))
                src = attrs.get("src") or attrs.get("data-src") or ""
                if not src:
                    continue
                size_hint = attrs.get("size") or attrs.get("label") or attrs.get("res") or attrs.get("title") or ""
                _register_source(src, size_hint=size_hint, mime_type=attrs.get("type", ""))

        # 2. Fallback: standalone <source> tags anywhere in detail HTML
        if not scored:
            for m_src in _SOURCE_TAG_RE.finditer(doc):
                attrs = _parse_attrs(m_src.group(1))
                src = attrs.get("src") or attrs.get("data-src") or ""
                if not src:
                    continue
                size_hint = attrs.get("size") or attrs.get("label") or attrs.get("res") or attrs.get("title") or ""
                _register_source(src, size_hint=size_hint, mime_type=attrs.get("type", ""))

        # 3. HLS / direct MP4 URL fallback from inline scripts
        if not scored:
            for m_media in _RAW_MEDIA_URL_RE.finditer(doc):
                raw_u = m_media.group(1).replace("\\/", "/")
                _register_source(raw_u, size_hint="")

        if not scored:
            if challenge is not None:
                raise VhubChallengeError(
                    f"{self.title} 需要站点验证（{challenge}）",
                    url=detail_ref,
                    kind=challenge,
                )
            return None

        ordered = [cand for _rank, cand in sorted(scored.values(), key=lambda kv: kv[0], reverse=True)]
        primary = ordered[0]
        title = _clean_text(item.title) or _extract_page_title(doc)
        code = str(item.code or "").strip() or extract_av_code(title or detail_ref)

        return VhubStreamResult(
            url=primary.url,
            headers=self.stream_headers(primary.url, referer_url=detail_ref),
            is_hls=primary.is_hls,
            subtitles=(),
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
        if sp.scheme and sp.netloc:
            origin = f"{sp.scheme}://{sp.netloc}"
            referer = ref if (sp.path and sp.path != "/") else f"{origin}/"
        else:
            origin = self.active_base
            referer = f"{self.active_base}/"
        return {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Referer": referer,
            "Origin": origin,
        }


def create_adapter() -> TnaFlixAdapter:
    """Return a default configured :class:`TnaFlixAdapter` instance."""
    return TnaFlixAdapter()


__all__ = [
    "TNAFLIX_BASE",
    "TNAFLIX_CATEGORIES",
    "TnaFlixAdapter",
    "create_adapter",
]
