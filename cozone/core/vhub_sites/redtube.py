"""RedTube site adapter for 聚合视频 (vhub).

100% Tier-1 static HTML/JSON & Lite-compatible (zero ``PySide6`` /
``QtWebEngine`` / ``bs4`` / ``lxml`` dependencies):
  * Catalog & search via public HTML on ``www.redtube.com`` (categories
    ``/newest``, ``/top``, ``/mostviewed``, ``/redtube/hd``,
    ``/redtube/japanese``, query pagination ``?page={page}``, search
    ``/?search={query}&page={page}``).
  * Two-hop static stream resolution:
      1. Detail page (``/<id>``) -> extract ``/media/hls?s=...`` and
         ``/media/mp4?s=...`` JSON endpoint URLs via
         :func:`extract_media_endpoints` (plus direct media fallback).
      2. Fetch the media JSON endpoint -> parse multi-quality HLS/MP4
         candidates sorted highest quality first via :func:`parse_media_json`.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from html import unescape as html_unescape
from html.parser import HTMLParser
import json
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


REDTUBE_BASE = "https://www.redtube.com"

REDTUBE_CATEGORIES: tuple[VhubCategory, ...] = (
    VhubCategory("newest", "最新发布", "/newest"),
    VhubCategory("top", "高分精选", "/top"),
    VhubCategory("mostviewed", "最多播放", "/mostviewed"),
    VhubCategory("hd", "高清专区", "/redtube/hd"),
    VhubCategory("japanese", "日系专区", "/redtube/japanese"),
)

_CATEGORY_MAP: dict[str, VhubCategory] = {cat.key: cat for cat in REDTUBE_CATEGORIES}

_WS_RE = re.compile(r"\s+")
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_VIDEO_ID_PATH_RE = re.compile(r"^/(\d{4,12})(?:/?$)")
_DURATION_RE = re.compile(r"\b(\d{1,3}:\d{2}(?::\d{2})?)\b")
_RES_HEIGHT_RE = re.compile(r"(?<![0-9])(2160|1440|1080|720|540|480|360|240|144)p?(?![0-9])", re.IGNORECASE)
_BADGE_4K_RE = re.compile(r"(?<![A-Za-z0-9])(?:4k|2160p?|uhd)(?![A-Za-z0-9])", re.IGNORECASE)
_BADGE_HD_RE = re.compile(r"(?<![A-Za-z0-9])(?:1080p|720p|full\s*hd|fhd|hd)(?![A-Za-z0-9])", re.IGNORECASE)
_PREVIEW_FB_RE = re.compile(r"(?:_fb\.mp4|/mediabook/|preview\.mp4)", re.IGNORECASE)
_AD_HOST_RE = re.compile(
    r"(?:exoclick|exosrv|realsrv|magsrv|juicyads|trafficjunky|tsyndicate|popads|popcash|"
    r"adsterra|stripchat|chaturbate|doubleclick|googlesyndication|clickadu|xlviirdr|mnaspm)",
    re.IGNORECASE,
)

_MEDIA_ENDPOINT_RE = re.compile(
    r'"videoUrl"\s*:\s*"((?:https?:\\?/\\?/[^"]+|\\?/media\\?/(?:hls|mp4)\?[^"]+))"',
    re.IGNORECASE,
)
_MEDIA_DEF_LIST_RE = re.compile(r"mediaDefinition\s*:\s*(\[.*?\])\s*,", re.DOTALL)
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
_PAG_PAGE_NUM_RE = re.compile(r"[?&]page=(\d+)\b")
_UNICODE_ESC_RE = re.compile(r"\\u([0-9a-fA-F]{4})")


def _clean_text(raw: Any, *, max_len: int = 200) -> str:
    txt = html_unescape(_TAG_STRIP_RE.sub("", str(raw or ""))).strip()
    return _WS_RE.sub(" ", txt)[:max_len]


def _unescape_js_url(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if "\\u" in text:
        text = _UNICODE_ESC_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
    text = text.replace("\\/", "/").replace('\\"', '"').replace("\\'", "'")
    return html_unescape(text).strip()


_RAW_MEDIA_URL_RE = re.compile(
    r"""((?:https?:)?//[^\s"'<>\\]+\.(?:m3u8|mp4)(?:\?[^\s"'<>\\]*)?)""",
    re.IGNORECASE,
)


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
    return "{index}" in low or "blank.gif" in low or "placeholder" in low


def _pick_srcset_url(srcset: str) -> str:
    best_url = ""
    best_weight = -1.0
    for part in str(srcset or "").split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        url = tokens[0].strip()
        if not url or _is_placeholder_cover(url):
            continue
        weight = 1.0
        if len(tokens) >= 2:
            desc = tokens[1].lower()
            if desc.endswith(("x", "w")):
                try:
                    weight = float(desc[:-1])
                except ValueError:
                    weight = 1.0
        if weight >= best_weight:
            best_weight = weight
            best_url = url
    return best_url


def _parse_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, list) and value:
        return _parse_int(value[0])
    text = str(value or "").strip()
    if not text:
        return 0
    if text.isdigit():
        return int(text)
    m = _RES_HEIGHT_RE.search(text)
    return int(m.group(1)) if m else 0


def _classify_media_quality(
    url: str,
    *,
    quality_hint: Any = None,
    height_hint: Any = None,
    is_hls: bool = False,
) -> tuple[int, str, str]:
    """Return ``(sort_height, display_label, quality_code)``."""
    q_height = _parse_int(quality_hint)
    h_height = _parse_int(height_hint)
    height = q_height if q_height > 0 else h_height

    if height <= 0:
        path = urlsplit(url).path
        if _BADGE_4K_RE.search(path):
            height = 2160
        else:
            m = _RES_HEIGHT_RE.search(path)
            if m:
                height = int(m.group(1))

    suffix = "HLS" if is_hls else "MP4"
    if height >= 2160:
        return (2160, f"4K {suffix}", "4K")
    if height >= 1440:
        return (1440, f"1440p {suffix}", "1440P")
    if height >= 1080:
        return (1080, f"1080p {suffix}", "1080P")
    if height >= 720:
        return (720, f"720p {suffix}", "720P")
    if height >= 540:
        return (540, f"540p {suffix}", "540P")
    if height >= 480:
        return (480, f"480p {suffix}", "480P")
    if height >= 360:
        return (360, f"360p {suffix}", "360P")
    if height >= 240:
        return (240, f"240p {suffix}", "240P")
    if height >= 144:
        return (144, f"144p {suffix}", "144P")
    return (720 if is_hls else 480, "自适应 HLS" if is_hls else "MP4 高清", "HD")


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
            txt = re.sub(r"\s*[-|]\s*RedTube(?:\.com)?\s*$", "", txt, flags=re.IGNORECASE).strip()
            if txt:
                return txt
    return ""


def extract_media_endpoints(
    detail_html: str,
    *,
    base_url: str = REDTUBE_BASE,
    allow_loopback_for_tests: bool = False,
) -> list[tuple[str, str]]:
    """Hop 1: Extract RedTube ``/media/hls?s=...`` and ``/media/mp4?s=...`` URLs from detail HTML.

    Returns a deduplicated list of ``(format_kind, absolute_url)`` tuples with
    HLS endpoints ordered ahead of MP4 endpoints.
    """
    doc = str(detail_html or "")
    if not doc.strip():
        return []

    root = str(base_url or REDTUBE_BASE).strip() or REDTUBE_BASE
    raw_pairs: list[tuple[str, str]] = []

    # 1. Structured mediaDefinition JS array
    for m_def in _MEDIA_DEF_LIST_RE.finditer(doc):
        try:
            rows = json.loads(m_def.group(1))
        except ValueError:
            continue
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            raw_u = _unescape_js_url(str(row.get("videoUrl") or ""))
            if not raw_u:
                continue
            low_u = raw_u.lower()
            if "/media/hls" in low_u or "/media/mp4" in low_u:
                fmt = str(row.get("format") or "").strip().lower()
                if fmt not in ("hls", "mp4"):
                    fmt = "hls" if "/media/hls" in low_u else "mp4"
                raw_pairs.append((fmt, raw_u))

    # 2. Fallback regex scan for escaped "videoUrl":"\/media\/hls?s=..." / "\/media\/mp4?s=..."
    for m_ep in _MEDIA_ENDPOINT_RE.finditer(doc):
        raw_u = _unescape_js_url(m_ep.group(1))
        low_u = raw_u.lower()
        if "/media/hls" in low_u:
            raw_pairs.append(("hls", raw_u))
        elif "/media/mp4" in low_u:
            raw_pairs.append(("mp4", raw_u))

    hls_eps: list[tuple[str, str]] = []
    mp4_eps: list[tuple[str, str]] = []
    seen: set[str] = set()
    for fmt, raw_u in raw_pairs:
        resolved = normalize_relative_url(raw_u, root)
        if not resolved or resolved in seen or _is_ad_url(resolved):
            continue
        try:
            safe_url = validate_vhub_url(resolved, allow_loopback_for_tests=allow_loopback_for_tests)
        except ValueError:
            continue
        seen.add(safe_url)
        if fmt == "hls":
            hls_eps.append(("hls", safe_url))
        else:
            mp4_eps.append(("mp4", safe_url))
    return hls_eps + mp4_eps


def parse_media_json(
    payload: list[Any] | dict[str, Any] | str,
    item: VhubVideoItem | None = None,
    *,
    base_url: str = REDTUBE_BASE,
    headers: dict[str, str] | None = None,
    allow_loopback_for_tests: bool = False,
) -> VhubStreamResult | None:
    """Hop 2: Parse RedTube ``/media/hls`` or ``/media/mp4`` JSON payload into :class:`VhubStreamResult`."""
    if isinstance(payload, str):
        text = payload.lstrip("\ufeff").strip()
        if not text:
            return None
        try:
            data = json.loads(text)
        except ValueError:
            return None
    elif isinstance(payload, (list, dict)):
        data = payload
    else:
        return None

    rows: list[Any]
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        nested = data.get("mediaDefinitions") or data.get("items") or data.get("streams")
        rows = nested if isinstance(nested, list) else [data]
    else:
        return None

    root = str(base_url or REDTUBE_BASE).strip() or REDTUBE_BASE
    scored: dict[str, tuple[tuple[int, int, int], VhubStreamCandidate]] = {}

    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_url = _unescape_js_url(str(row.get("videoUrl") or row.get("url") or ""))
        if not raw_url or raw_url.startswith(("blob:", "data:", "javascript:")):
            continue
        low_raw = raw_url.lower()
        if "/media/hls" in low_raw or "/media/mp4" in low_raw:
            continue
        resolved = normalize_relative_url(raw_url, root)
        if not resolved or not is_direct_media_url(resolved) or _is_ad_url(resolved):
            continue
        try:
            safe_url = validate_vhub_url(resolved, allow_loopback_for_tests=allow_loopback_for_tests)
        except ValueError:
            continue

        fmt = str(row.get("format") or "").strip().lower()
        cand_hls = (fmt == "hls") or is_hls_url(safe_url)
        height, label, quality = _classify_media_quality(
            safe_url,
            quality_hint=row.get("quality"),
            height_hint=row.get("height"),
            is_hls=cand_hls,
        )
        is_default = 1 if row.get("defaultQuality") is True else 0
        rank_key = (height, 1 if cand_hls else 0, is_default)
        cand = VhubStreamCandidate(
            url=safe_url,
            label=label,
            quality=quality,
            is_hls=cand_hls,
        )
        prev = scored.get(safe_url)
        if prev is None or rank_key > prev[0]:
            scored[safe_url] = (rank_key, cand)

    if not scored:
        return None

    ordered = [cand for _rank, cand in sorted(scored.values(), key=lambda kv: kv[0], reverse=True)]
    primary = ordered[0]
    stream_hdrs = dict(headers) if headers is not None else {"User-Agent": DEFAULT_DESKTOP_UA}
    title = item.title if item is not None else ""
    code = (item.code or extract_av_code(item.title)) if item is not None else ""
    preview_url = item.preview_url if item is not None else ""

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


class _RedTubeCatalogParser(HTMLParser):
    """Stdlib HTML parser for RedTube ``li.videoblock_list`` cards and pagination."""

    def __init__(self, *, page: int = 1) -> None:
        super().__init__(convert_charrefs=True)
        self._page = max(1, int(page or 1))
        self.cards: list[dict[str, Any]] = []
        self.has_pagination: bool = False
        self.has_next_link: bool = False
        self.has_rel_next: bool = False

        # Card tracking
        self._card: dict[str, Any] | None = None
        self._card_li_depth: int = 0
        self._in_title_a: bool = False
        self._in_duration_box: bool = False
        self._duration_div_depth: int = 0
        self._capture_target: str = ""  # "duration" | "badge" | ""

        # Pagination tracking
        self._in_pagination: bool = False
        self._pag_div_depth: int = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
        cls_tokens = set(amap.get("class", "").lower().split())
        elem_id = amap.get("id", "").lower()

        if t == "link" and amap.get("rel", "").lower() == "next" and amap.get("href"):
            self.has_rel_next = True
            return

        # Pagination block (<div id="w_pagination"> or class containing pagination)
        if not self._in_pagination and t in ("div", "ul", "nav") and (
            elem_id == "w_pagination" or "tm_w_pagination" in cls_tokens or "pagination" in cls_tokens
        ):
            self.has_pagination = True
            self._in_pagination = True
            self._pag_div_depth = 1
            return

        if self._in_pagination:
            if t in ("div", "ul", "nav"):
                self._pag_div_depth += 1
            elif t == "a":
                href = amap.get("href", "")
                if href and not href.startswith(("#", "javascript:")) and "disabled" not in cls_tokens:
                    if elem_id == "wp_navnext" or amap.get("rel", "").lower() == "next":
                        self.has_next_link = True
                    else:
                        m_pg = _PAG_PAGE_NUM_RE.search(href)
                        if m_pg and int(m_pg.group(1)) == self._page + 1:
                            self.has_next_link = True
            return

        # Card start: <li class="... videoblock_list ..." data-video-id="...">
        if self._card is None:
            if t == "li" and (
                cls_tokens & {"videoblock_list", "tm_video_block", "thumbnail-card"}
                or amap.get("data-video-id", "").isdigit()
            ):
                self._card = {
                    "vid": amap.get("data-video-id", ""),
                    "href": "",
                    "title_text": [],
                    "title_attr": "",
                    "img_alt": "",
                    "cover": "",
                    "preview": "",
                    "duration": [],
                    "badge": [],
                    "is_hd": False,
                }
                self._card_li_depth = 1
                self._in_title_a = False
                self._in_duration_box = False
                self._duration_div_depth = 0
                self._capture_target = ""
            return

        card = self._card
        if t == "li":
            self._card_li_depth += 1
            return

        if t == "div":
            if self._in_duration_box:
                self._duration_div_depth += 1
            elif "duration" in cls_tokens:
                self._in_duration_box = True
                self._duration_div_depth = 1
            if cls_tokens & {"hd-video", "hd_video", "hd-badge", "video-hd"}:
                card["is_hd"] = True
            return

        if t == "span":
            if cls_tokens & {"tm_video_duration", "duration"}:
                self._capture_target = "duration"
            elif cls_tokens & {"hd-video", "hd_video", "hd-badge", "video-hd", "quality", "video-quality"}:
                card["is_hd"] = True
                self._capture_target = "badge"
            elif "rt_hd" in cls_tokens or "hd" in cls_tokens:
                card["is_hd"] = True
            elif self._in_duration_box and "video-properties" in cls_tokens:
                self._capture_target = "duration"
            return

        if t == "i" and (cls_tokens & {"rt_hd", "hd-video", "icon-hd"}):
            card["is_hd"] = True
            return

        if t == "a":
            href = amap.get("href", "")
            vid = amap.get("data-video-id", "")
            if vid.isdigit() and not card["vid"]:
                card["vid"] = vid
            is_vid_href = bool(href and _VIDEO_ID_PATH_RE.match(urlsplit(href).path))
            if is_vid_href:
                if not card["href"] or "video-title-text" in cls_tokens or "tm_video_title" in cls_tokens:
                    card["href"] = href
                if amap.get("title"):
                    if "video-title-text" in cls_tokens or "tm_video_title" in cls_tokens or not card["title_attr"]:
                        card["title_attr"] = amap["title"]
                if "video-title-text" in cls_tokens or "tm_video_title" in cls_tokens:
                    self._in_title_a = True
            return

        if t == "img":
            mb = amap.get("data-mediabook", "")
            if mb and not card["preview"]:
                card["preview"] = mb
            if not card["cover"]:
                for attr in ("data-src", "data-o_thumb", "data-original", "data-lazy-src"):
                    cand = amap.get(attr, "")
                    if cand and not _is_placeholder_cover(cand):
                        card["cover"] = cand
                        break
                if not card["cover"] and amap.get("data-srcset"):
                    card["cover"] = _pick_srcset_url(amap["data-srcset"])
                if not card["cover"]:
                    cand_src = amap.get("src", "")
                    if cand_src and not _is_placeholder_cover(cand_src):
                        card["cover"] = cand_src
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
        elif self._in_duration_box:
            self._card["duration"].append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._in_pagination:
            if t in ("div", "ul", "nav"):
                self._pag_div_depth -= 1
                if self._pag_div_depth <= 0:
                    self._in_pagination = False
            return

        if self._card is None:
            return

        if t == "a" and self._in_title_a:
            self._in_title_a = False
        elif t == "span" and self._capture_target:
            self._capture_target = ""
        elif t == "div" and self._in_duration_box:
            self._duration_div_depth -= 1
            if self._duration_div_depth <= 0:
                self._in_duration_box = False
                self._duration_div_depth = 0
        elif t == "li":
            self._card_li_depth -= 1
            if self._card_li_depth <= 0:
                self.cards.append(self._card)
                self._card = None
                self._card_li_depth = 0
                self._in_title_a = False
                self._in_duration_box = False
                self._duration_div_depth = 0
                self._capture_target = ""


class RedTubeAdapter(VhubSiteAdapter):
    """RedTube static HTML catalog & two-hop ``/media/hls`` JSON stream adapter (Lite-safe)."""

    key: str = "redtube"
    title: str = "RedTube"
    mirrors: tuple[str, ...] = (REDTUBE_BASE,)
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
        return list(REDTUBE_CATEGORIES)

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base or REDTUBE_BASE).rstrip("/")
        cat_raw = str(category or "").strip()
        if cat_raw in _CATEGORY_MAP:
            path = _CATEGORY_MAP[cat_raw].path_or_tid
        elif cat_raw.startswith("/"):
            path = "/" + cat_raw.strip("/")
        else:
            path = REDTUBE_CATEGORIES[0].path_or_tid

        pg = max(1, int(page or 1))
        if pg <= 1:
            return f"{root}{path}"
        sep = "&" if "?" in path else "?"
        return f"{root}{path}{sep}page={pg}"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base or REDTUBE_BASE).rstrip("/")
        pg = max(1, int(page or 1))
        cleaned = _WS_RE.sub(" ", str(query or "").strip())
        if not cleaned:
            return self.build_list_url(REDTUBE_CATEGORIES[0].key, page=pg, base=root)
        encoded = quote_plus(cleaned)
        if pg <= 1:
            return f"{root}/?search={encoded}"
        return f"{root}/?search={encoded}&page={pg}"

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        doc = str(html or "")
        pg = max(1, int(page or 1))
        root = str(base_url or self.active_base or REDTUBE_BASE).strip() or REDTUBE_BASE
        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))

        parser = _RedTubeCatalogParser(page=pg)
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

            m_vid = _VIDEO_ID_PATH_RE.match(urlsplit(safe_url).path)
            video_id = str(card.get("vid") or "").strip() or (m_vid.group(1) if m_vid else "")
            if not video_id or not video_id.isdigit():
                continue
            if video_id in seen_ids or safe_url in seen_urls:
                continue

            title = (
                _clean_text("".join(card.get("title_text") or ()))
                or _clean_text(card.get("title_attr"))
                or _clean_text(card.get("img_alt"))
                or video_id
            )
            if not title or not is_compliant_vhub_text(title):
                continue

            dur_blob = _clean_text("".join(card.get("duration") or ()), max_len=40)
            m_dur = _DURATION_RE.search(dur_blob)
            duration = m_dur.group(1) if m_dur else ""

            badge_raw = _clean_text("".join(card.get("badge") or ()), max_len=16)
            badge = ""
            if _BADGE_4K_RE.search(f"{badge_raw} {dur_blob} {title}"):
                badge = "4K"
            elif card.get("is_hd") or _BADGE_HD_RE.search(f"{badge_raw} {dur_blob} {title}") or "/redtube/hd" in root.lower():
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
            has_next = parser.has_rel_next or len(items) >= 24

        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg,
            has_next=has_next,
            categories=tuple(self.categories()),
        )

    def extract_media_endpoints(self, detail_html: str, *, base_url: str = "") -> list[tuple[str, str]]:
        """Hop 1: Extract ``/media/hls?s=...`` / ``/media/mp4?s=...`` JSON URLs from detail HTML."""
        return extract_media_endpoints(
            detail_html,
            base_url=base_url or self.active_base or REDTUBE_BASE,
            allow_loopback_for_tests=bool(getattr(self, "_allow_loopback_for_tests", False)),
        )

    def parse_media_json(
        self,
        payload: list[Any] | dict[str, Any] | str,
        item: VhubVideoItem | None = None,
        *,
        base_url: str = "",
        referer_url: str = "",
    ) -> VhubStreamResult | None:
        """Hop 2: Parse RedTube ``/media/hls`` or ``/media/mp4`` JSON array."""
        return parse_media_json(
            payload,
            item,
            base_url=base_url or self.active_base or REDTUBE_BASE,
            headers=self.stream_headers("", referer_url=referer_url or (item.url if item is not None else "")),
            allow_loopback_for_tests=bool(getattr(self, "_allow_loopback_for_tests", False)),
        )

    def parse_stream_html(self, html: str, item: VhubVideoItem) -> VhubStreamResult | None:
        """Parse direct media streams from detail HTML; returns ``None`` if 2-hop JSON fetch is needed."""
        doc = str(html or "")
        if not doc.strip():
            return None

        detail_ref = str(item.url or "").strip() or _extract_canonical_url(doc) or f"{self.active_base}/"
        challenge = detect_challenge_kind(doc)
        if challenge == "cloudflare":
            raise VhubChallengeError(
                f"{self.title} 需要站点验证（{challenge}）",
                url=detail_ref,
                kind=challenge,
            )

        # 1. Direct media entries embedded right inside mediaDefinition (no /media/ indirection)
        for m_def in _MEDIA_DEF_LIST_RE.finditer(doc):
            direct = self.parse_media_json(m_def.group(1), item, base_url=detail_ref, referer_url=detail_ref)
            if direct is not None:
                if not direct.title:
                    t = _extract_page_title(doc)
                    if t:
                        direct = replace(direct, title=t, code=direct.code or extract_av_code(t))
                return direct

        # 2. If 2-hop /media/hls or /media/mp4 endpoint exists, let resolve_stream_static fetch Hop 2
        if self.extract_media_endpoints(doc, base_url=detail_ref):
            return None

        # 3. Direct static fallback (raw .m3u8/.mp4 URLs) filtering out mediabook previews
        unescaped_doc = doc.replace("\\/", "/")
        fallback_rows: list[dict[str, Any]] = []
        for m_media in _RAW_MEDIA_URL_RE.finditer(unescaped_doc):
            cand_u = m_media.group(1)
            if _PREVIEW_FB_RE.search(cand_u):
                continue
            fallback_rows.append(
                {
                    "format": "hls" if is_hls_url(cand_u) else "mp4",
                    "videoUrl": cand_u,
                }
            )
        if fallback_rows:
            fallback = self.parse_media_json(fallback_rows, item, base_url=detail_ref, referer_url=detail_ref)
            if fallback is not None:
                if not fallback.title:
                    t = _extract_page_title(doc)
                    if t:
                        fallback = replace(fallback, title=t, code=fallback.code or extract_av_code(t))
                return fallback

        if challenge is not None:
            raise VhubChallengeError(
                f"{self.title} 需要站点验证（{challenge}）",
                url=detail_ref,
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
        """Tier-1 two-hop static resolver: detail HTML -> ``/media/hls`` JSON -> HLS/MP4 candidates."""
        if item.direct_play_url:
            return super().resolve_stream_static(item, session=session, cookies=cookies, stop=stop)

        detail_url = str(item.url or "").strip()
        if not detail_url:
            if item.video_id and str(item.video_id).strip().isdigit():
                detail_url = f"{self.active_base}/{str(item.video_id).strip()}"
            else:
                return None

        # Hop 1: Fetch RedTube detail HTML
        detail_html, final_detail_url = self._http_get_text(
            detail_url,
            session=session,
            cookies=cookies,
            stop=stop,
            referer=f"{self.active_base}/",
        )
        resolved_ref = final_detail_url or detail_url
        sp = urlsplit(resolved_ref)
        origin_base = f"{sp.scheme}://{sp.netloc}" if (sp.scheme and sp.netloc) else self.active_base

        # Try 2-hop /media/hls?s=... then /media/mp4?s=...
        endpoints = self.extract_media_endpoints(detail_html, base_url=origin_base)
        for _fmt, ep_url in endpoints:
            if stop is not None and stop():
                raise RuntimeError("已取消")
            try:
                json_text, _final_json_url = self._http_get_text(
                    ep_url,
                    session=session,
                    cookies=cookies,
                    stop=stop,
                    referer=resolved_ref,
                )
            except VhubChallengeError:
                raise
            except Exception:  # noqa: BLE001 - try next endpoint (e.g. mp4 fallback)
                continue
            res = self.parse_media_json(
                json_text,
                item,
                base_url=origin_base,
                referer_url=resolved_ref,
            )
            if res is not None:
                if not res.title:
                    detail_title = _extract_page_title(detail_html)
                    if detail_title:
                        res = replace(res, title=detail_title, code=res.code or extract_av_code(detail_title))
                return res

        # Direct media fallback when /media/ endpoints are absent or yielded no playable streams
        return self.parse_stream_html(detail_html, item)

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


def create_adapter() -> RedTubeAdapter:
    """Return a default configured :class:`RedTubeAdapter` instance."""
    return RedTubeAdapter()


__all__ = [
    "REDTUBE_BASE",
    "REDTUBE_CATEGORIES",
    "RedTubeAdapter",
    "create_adapter",
    "extract_media_endpoints",
    "parse_media_json",
]
