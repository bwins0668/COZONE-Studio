"""Pure-stdlib HTML parsers, cookie-import verifier, and hybrid API/HTML client for JavDB.

Provides:
- ``parse_detail_html_to_payload``: parses official mirror ``/v/<id>`` HTML into
  the exact detail payload shape expected by ``DbDetailPage``,
  ``normalize_movie_detail``, and ``detail_payload_to_detail_result``.
- ``parse_search_html_to_items`` / ``parse_user_list_html_to_items``: parse
  search and authenticated ``watched`` / ``want`` HTML pages into movie record
  dicts matching ``movie_record_to_item``.
- ``parse_cookie_input`` / ``verify_and_import_cookie_text``: parse ``Cookie:``
  headers or Netscape ``cookies.txt`` strictly scoped to official mirror hosts,
  import into RAM-only session state, and verify login status remotely without
  ever logging or echoing raw cookie values.
- ``JavdbHybridClient``: drop-in wrapper over ``JavdbApiClient`` +
  ``JavdbTransport`` + ``JavdbSessionStore`` that transparently routes to
  official mirror HTML when ``api_token`` is absent or rejected while a web
  session is active, and discovers live mirrors via ``startup()``.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import html as html_lib
from html.parser import HTMLParser
import re
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

from .javdb_api import (
    JavdbApiClient,
    JavdbApiError,
    magnet_records_to_magnets,
    related_list_records_to_related_lists,
    review_records_to_reviews,
)
from .javdb_catalog import (
    _CatalogParser,
    _DURATION_RE,
    _RELEASE_DATE_RE,
    _SCORE_RE,
    _VIDEO_HREF_RE,
    _clean_text,
    _extract_canonical_code,
    _extract_page_number,
    _extract_same_site_video_id,
    _format_score_text,
    _normalize_pagination_href,
    _normalize_poster_url,
    _resolve_site_origin,
    _resolve_site_origin_or_empty,
    classify_html_response,
)
from .javdb_models import (
    HOME_URL,
    JavdbMagnet,
    JavdbPageState,
    JavdbRelatedList,
    JavdbReview,
    JavdbUserInfo,
    extract_official_mirrors_from_startup,
    is_official_site_host,
    register_official_mirror_hosts,
    state_label,
)
from .javdb_session import JavdbSessionStore, redact_sensitive_text
from .javdb_streams import parse_detail_html as parse_detail_streams_html
from .javdb_transport import JavdbTransport, is_safe_public_https_url

__all__ = [
    "JavdbHybridClient",
    "parse_cookie_input",
    "parse_detail_html_to_payload",
    "parse_search_html_to_items",
    "parse_user_list_html_to_items",
    "verify_and_import_cookie_text",
]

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
_IGNORED_TAGS: frozenset[str] = frozenset({"script", "style", "noscript"})

_WS_RE: re.Pattern[str] = re.compile(r"\s+")
_CTRL_RE: re.Pattern[str] = re.compile(r"[\x00-\x1f\x7f]")
_COOKIE_NAME_RE: re.Pattern[str] = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_VIDEO_ID_RE: re.Pattern[str] = re.compile(r"/v/([A-Za-z0-9]{1,64})(?=[/?#]|$)")
_ACTOR_ID_RE: re.Pattern[str] = re.compile(r"/actors/([A-Za-z0-9_-]{1,64})(?=[/?#]|$)")
_LIST_ID_RE: re.Pattern[str] = re.compile(r"/lists/([A-Za-z0-9_-]{1,64})(?=[/?#]|$)")
_BTIH_RE: re.Pattern[str] = re.compile(r"xt=urn:btih:([A-Za-z0-9]{32,40})", re.I)
_SIZE_RE: re.Pattern[str] = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*(TB|TiB|GB|GiB|MB|MiB|KB|KiB)\b",
    re.I,
)
_FILES_COUNT_RE: re.Pattern[str] = re.compile(
    r"(\d+)\s*(?:個文件|个文件|個檔案|个档案|files?)",
    re.I,
)
_DURATION_MIN_RE: re.Pattern[str] = re.compile(r"(\d{1,4})")
_SCORE_VALUE_RE: re.Pattern[str] = re.compile(
    r"(?<![\d.])(\d(?:\.\d{1,2})?|10(?:\.0{1,2})?)\s*(?:分|/|out\s+of|$)",
    re.I,
)
_VOTES_COUNT_RE: re.Pattern[str] = re.compile(
    r"(?:由\s*|by\s+)?(\d[\d,]*)\s*(?:人|users?|votes?|評|评)",
    re.I,
)
_DOC_TITLE_SUFFIX_RE: re.Pattern[str] = re.compile(r"\s*[-|]\s*JavDB.*$", re.I)
_LOGIN_URL_PATH_RE: re.Pattern[str] = re.compile(
    r"^/(?:login|user_sessions|users/sign_in)(?:/|$)",
    re.I,
)
_PASSWORD_INPUT_RE: re.Pattern[str] = re.compile(
    r"""<input\b[^>]*\btype\s*=\s*["']?password["']?""",
    re.I,
)
_SIGNIN_FORM_RE: re.Pattern[str] = re.compile(
    r"""<form\b[^>]*\baction\s*=\s*["'][^"']*(?:/user_sessions|/login|/users/sign_in)""",
    re.I,
)
_EMAIL_RE: re.Pattern[str] = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
)
_CNSUB_TAG_RE: re.Pattern[str] = re.compile(
    r"(?:中字|字幕|cnsub|chinese\s*sub)",
    re.I,
)
_CNSUB_NAME_RE: re.Pattern[str] = re.compile(
    r"(?:^|[-_.[\s])(?:c|uc|ch|chs|cht)(?:[-_.\]\s]|$)",
    re.I,
)
_HD_TAG_RE: re.Pattern[str] = re.compile(
    r"(?:高清|藍光|蓝光|\bhd\b|\bfhd\b|\buhd\b|1080p|2160p|4k)",
    re.I,
)
_CAN_PLAY_TAG_RE: re.Pattern[str] = re.compile(
    r"(?:可播放|可在線播放|可在线播放|在線播放|在线播放|playable)",
    re.I,
)
_IMAGE_EXT_RE: re.Pattern[str] = re.compile(
    r"\.(?:jpe?g|png|webp|gif|avif)(?:$|[?#])",
    re.I,
)
_VIDEO_EXT_RE: re.Pattern[str] = re.compile(
    r"\.(?:mp4|m3u8|webm|mov|m4v|ts|flv)(?:$|[?#])",
    re.I,
)
_FORBIDDEN_USER_LABEL_RE: re.Pattern[str] = re.compile(
    r"javdb|五击|五次|连点|隐藏入口|隐藏工作区",
    re.I,
)
_GENERIC_PROFILE_LABELS: frozenset[str] = frozenset(
    {
        "profile",
        "account",
        "sign out",
        "logout",
        "log out",
        "sign in",
        "login",
        "登出",
        "退出",
        "登录",
        "登入",
        "个人中心",
        "個人中心",
        "我的",
        "設置",
        "设置",
        "n/a",
        "na",
    }
)

_DETAIL_CACHE_MAX = 16
_DETAIL_CACHE_TTL_S = 60.0


def _pop_stack(stack: list[str], tag: str) -> None:
    for idx in range(len(stack) - 1, -1, -1):
        if stack[idx] == tag:
            del stack[idx:]
            return


def _clean_movie_id(movie_id: str) -> str:
    clean_id = str(movie_id or "").strip()
    if not clean_id or not clean_id.isalnum() or len(clean_id) > 64:
        raise JavdbApiError("无效的影片 ID", state=JavdbPageState.NETWORK_ERROR)
    return clean_id


def _extract_vid(text: str) -> str:
    if not text:
        return ""
    m = _VIDEO_ID_RE.search(str(text))
    return m.group(1) if m else ""


def _parse_size_to_mib(text: str) -> tuple[int, str]:
    """Parse a human size string (e.g. ``'4.25GB'``) into ``(size_mib, raw_size_text)``."""
    m = _SIZE_RE.search(text or "")
    if not m:
        return 0, ""
    try:
        val = float(m.group(1))
    except ValueError:
        return 0, ""
    unit = m.group(2).upper()
    raw_text = f"{m.group(1)}{m.group(2).upper()}"
    if unit in ("TB", "TIB"):
        mib = int(round(val * 1024 * 1024))
    elif unit in ("GB", "GIB"):
        mib = int(round(val * 1024))
    elif unit in ("MB", "MIB"):
        mib = int(round(val))
    else:
        mib = max(1, int(round(val / 1024))) if val > 0 else 0
    return max(0, mib), raw_text


def _parse_duration_minutes(text: str) -> int:
    m = _DURATION_MIN_RE.search(text or "")
    if not m:
        return 0
    try:
        val = int(m.group(1))
    except ValueError:
        return 0
    return val if 0 < val <= 1440 else 0


def _parse_score_and_votes(text: str) -> tuple[float, int]:
    cleaned = _clean_text(text)
    if not cleaned:
        return 0.0, 0
    score = 0.0
    votes = 0
    m_sc = _SCORE_RE.search(cleaned)
    if m_sc:
        try:
            score = float(m_sc.group(1))
        except ValueError:
            score = 0.0
        if m_sc.group(2):
            try:
                votes = int(m_sc.group(2).replace(",", ""))
            except ValueError:
                votes = 0
    else:
        m_val = _SCORE_VALUE_RE.search(cleaned)
        if m_val:
            try:
                score = float(m_val.group(1))
            except ValueError:
                score = 0.0
    if votes == 0:
        m_v = _VOTES_COUNT_RE.search(cleaned)
        if m_v:
            try:
                votes = int(m_v.group(1).replace(",", ""))
            except ValueError:
                votes = 0
    return score, votes


def _normalize_gallery_url(raw_url: str, *, base_url: str = "") -> str:
    u = html_lib.unescape(str(raw_url or "")).strip()
    if not u or u.startswith("#"):
        return ""
    if _VIDEO_EXT_RE.search(u):
        return ""
    if _VIDEO_ID_RE.search(u) and not _IMAGE_EXT_RE.search(u):
        return ""
    norm = _normalize_poster_url(u, base_url=base_url)
    if not norm:
        return ""
    if not is_safe_public_https_url(norm, resolve_dns=False):
        return ""
    return norm


def _safe_pikpak_url(raw_url: str) -> str:
    u = html_lib.unescape(str(raw_url or "")).strip()
    if not u or not u.startswith("https://"):
        return ""
    if not is_safe_public_https_url(u, resolve_dns=False):
        return ""
    host = (urlsplit(u).hostname or "").lower()
    if "pikpak" not in host:
        return ""
    return u


def _sanitize_user_label(text: str) -> str:
    clean = _clean_text(redact_sensitive_text(text), max_len=64)
    if not clean:
        return ""
    if clean.lower() in _GENERIC_PROFILE_LABELS:
        return ""
    if _FORBIDDEN_USER_LABEL_RE.search(clean):
        return ""
    return clean


@dataclass
class _RawPanelBlock:
    label_parts: list[str] = field(default_factory=list)
    value_parts: list[str] = field(default_factory=list)
    all_parts: list[str] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class _RawMagnetRow:
    href: str = ""
    name_parts: list[str] = field(default_factory=list)
    anchor_parts: list[str] = field(default_factory=list)
    meta_parts: list[str] = field(default_factory=list)
    date_parts: list[str] = field(default_factory=list)
    all_parts: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    pikpak_url: str = ""


@dataclass
class _RawReviewRow:
    username_parts: list[str] = field(default_factory=list)
    content_parts: list[str] = field(default_factory=list)
    score_parts: list[str] = field(default_factory=list)
    time_parts: list[str] = field(default_factory=list)
    likes_parts: list[str] = field(default_factory=list)
    status_parts: list[str] = field(default_factory=list)
    star_count: int = 0
    user_id: str = ""
    review_id: str = ""


class _DetailPageHtmlParser(HTMLParser):
    """Stdlib HTMLParser extracting structured metadata, gallery, magnets, reviews, and lists."""

    def __init__(self, *, base_url: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = str(base_url or "")
        self._stack: list[str] = []
        self._ignored_depth: int | None = None
        self._skip_text_depth: int | None = None

        self.canonical_url: str = ""
        self.og_title: str = ""
        self.og_description: str = ""
        self.cover_url: str = ""
        self._cover_priority: int = 0

        self._h2_depth: int | None = None
        self._h2_parts: list[str] = []
        self._h2_strong_depth: int | None = None
        self._h2_strong_parts: list[str] = []
        self._h1_depth: int | None = None
        self._h1_parts: list[str] = []
        self._doc_title_depth: int | None = None
        self._doc_title_parts: list[str] = []

        self._panel_depth: int | None = None
        self._panel: _RawPanelBlock | None = None
        self._panel_label_depth: int | None = None
        self._panel_value_depth: int | None = None
        self._panel_link_depth: int | None = None
        self._panel_link_href: str = ""
        self._panel_link_parts: list[str] = []
        self.panel_blocks: list[_RawPanelBlock] = []

        self._gallery_depth: int | None = None
        self._gallery_video_depth: int | None = None
        self._gallery_a_depth: int | None = None
        self._gallery_a_added: bool = False
        self.preview_images: list[str] = []
        self._preview_seen: set[str] = set()

        self._magnets_depth: int | None = None
        self._magnet_row_depth: int | None = None
        self._magnet_row: _RawMagnetRow | None = None
        self._magnet_a_depth: int | None = None
        self._magnet_name_depth: int | None = None
        self._magnet_meta_depth: int | None = None
        self._magnet_date_depth: int | None = None
        self._magnet_tag_depth: int | None = None
        self._magnet_tag_parts: list[str] = []
        self.magnet_rows: list[_RawMagnetRow] = []

        self._reviews_depth: int | None = None
        self._review_depth: int | None = None
        self._review: _RawReviewRow | None = None
        self._rev_user_depth: int | None = None
        self._rev_content_depth: int | None = None
        self._rev_score_depth: int | None = None
        self._rev_time_depth: int | None = None
        self._rev_likes_depth: int | None = None
        self._rev_status_depth: int | None = None
        self.review_rows: list[_RawReviewRow] = []

        self._lists_depth: int | None = None
        self._list_a_depth: int | None = None
        self._list_a_id: str = ""
        self._list_a_parts: list[str] = []
        self.related_lists: list[dict[str, Any]] = []
        self._list_seen: set[str] = set()

    def _set_cover(self, raw_url: str, priority: int) -> None:
        if priority <= self._cover_priority:
            return
        norm = _normalize_poster_url(raw_url, base_url=self._base_url)
        if norm and is_safe_public_https_url(norm, resolve_dns=False):
            self.cover_url = norm
            self._cover_priority = priority

    def _add_preview_image(self, raw_url: str) -> bool:
        norm = _normalize_gallery_url(raw_url, base_url=self._base_url)
        if not norm or norm in self._preview_seen:
            return False
        self._preview_seen.add(norm)
        self.preview_images.append(norm)
        return True

    def _finish_panel_link(self) -> None:
        if self._panel is not None and self._panel_link_depth is not None:
            txt = _clean_text("".join(self._panel_link_parts))
            if txt:
                self._panel.links.append((self._panel_link_href, txt))
        self._panel_link_depth = None
        self._panel_link_href = ""
        self._panel_link_parts = []

    def _finish_panel(self) -> None:
        self._finish_panel_link()
        if self._panel is not None:
            self.panel_blocks.append(self._panel)
        self._panel = None
        self._panel_depth = None
        self._panel_label_depth = None
        self._panel_value_depth = None

    def _finish_magnet_tag(self) -> None:
        if self._magnet_row is not None and self._magnet_tag_depth is not None:
            txt = _clean_text("".join(self._magnet_tag_parts))
            if txt:
                self._magnet_row.tags.append(txt)
        self._magnet_tag_depth = None
        self._magnet_tag_parts = []

    def _finish_magnet_row(self) -> None:
        self._finish_magnet_tag()
        if self._magnet_row is not None and self._magnet_row.href:
            self.magnet_rows.append(self._magnet_row)
        self._magnet_row = None
        self._magnet_row_depth = None
        self._magnet_a_depth = None
        self._magnet_name_depth = None
        self._magnet_meta_depth = None
        self._magnet_date_depth = None

    def _finish_review(self) -> None:
        if self._review is not None:
            content = _clean_text("".join(self._review.content_parts))
            if content:
                self.review_rows.append(self._review)
        self._review = None
        self._review_depth = None
        self._rev_user_depth = None
        self._rev_content_depth = None
        self._rev_score_depth = None
        self._rev_time_depth = None
        self._rev_likes_depth = None
        self._rev_status_depth = None

    def _finish_list_link(self) -> None:
        if self._list_a_depth is not None and self._list_a_id:
            name = _clean_text("".join(self._list_a_parts))
            if name and self._list_a_id not in self._list_seen:
                self._list_seen.add(self._list_a_id)
                self.related_lists.append(
                    {
                        "id": self._list_a_id,
                        "name": name,
                        "description": "",
                        "movies_count": 0,
                        "views_count": 0,
                        "collections_count": 0,
                    }
                )
        self._list_a_depth = None
        self._list_a_id = ""
        self._list_a_parts = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        is_void = tag_l in _VOID_TAGS
        if not is_void:
            self._stack.append(tag_l)
        depth = len(self._stack)

        if tag_l in _IGNORED_TAGS:
            if self._ignored_depth is None:
                self._ignored_depth = depth
            return
        if self._ignored_depth is not None:
            return

        attr_map = {k.lower(): (v or "") for k, v in attrs if k} if attrs else {}
        el_id = attr_map.get("id", "").strip().lower()
        classes = set(attr_map.get("class", "").lower().split())

        if tag_l == "meta":
            prop = attr_map.get("property", "").lower() or attr_map.get("name", "").lower()
            content = attr_map.get("content", "")
            if prop == "og:image":
                self._set_cover(content, priority=2)
            elif prop == "og:title" and not self.og_title:
                self.og_title = _clean_text(content)
            elif prop in ("og:description", "description") and not self.og_description:
                self.og_description = _clean_text(content)
            elif prop == "og:url" and not self.canonical_url:
                self.canonical_url = content.strip()
            return

        if tag_l == "link":
            rel_tokens = set(attr_map.get("rel", "").lower().split())
            if "canonical" in rel_tokens and not self.canonical_url:
                self.canonical_url = attr_map.get("href", "").strip()
            return

        if tag_l == "video":
            if attr_map.get("poster"):
                self._set_cover(attr_map.get("poster", ""), priority=1)

        if tag_l == "img":
            if "video-cover" in classes or "cover" in classes:
                raw_img = (
                    attr_map.get("data-original")
                    or attr_map.get("data-src")
                    or attr_map.get("src")
                    or ""
                )
                self._set_cover(raw_img, priority=3 if "video-cover" in classes else 1)
            if (
                self._gallery_depth is not None
                and self._gallery_video_depth is None
                and not self._gallery_a_added
            ):
                for key in ("data-original", "data-src", "src"):
                    val = attr_map.get(key, "")
                    if val and self._add_preview_image(val):
                        break
            return

        # Skip helper UI text like copy buttons / gender symbols inside panel blocks
        if (
            self._panel_depth is not None
            and self._skip_text_depth is None
            and not is_void
            and (
                tag_l == "button"
                or "copy-to-clipboard" in classes
                or "symbol" in classes
            )
        ):
            self._skip_text_depth = depth
            return

        # Titles
        if (
            tag_l == "h2"
            and self._h2_depth is None
            and not self._h2_parts
            and ("title" in classes or not classes)
            and not is_void
        ):
            self._h2_depth = depth
        elif tag_l == "strong" and self._h2_depth is not None and self._h2_strong_depth is None and not is_void:
            self._h2_strong_depth = depth
            if self._h2_parts and not self._h2_parts[-1].endswith(" "):
                self._h2_parts.append(" ")
        elif tag_l == "h1" and self._h1_depth is None and not self._h1_parts and not is_void:
            self._h1_depth = depth
        elif tag_l == "title" and self._doc_title_depth is None and not is_void:
            self._doc_title_depth = depth

        # Metadata panel blocks
        if self._panel_depth is None and "panel-block" in classes and not is_void:
            self._panel_depth = depth
            self._panel = _RawPanelBlock()
            return
        if self._panel is not None:
            if (
                tag_l == "strong"
                and self._panel_label_depth is None
                and self._panel_value_depth is None
                and not self._panel.label_parts
                and not is_void
            ):
                self._panel_label_depth = depth
            elif "value" in classes and self._panel_value_depth is None and not is_void:
                self._panel_value_depth = depth
            elif tag_l == "a" and not is_void and "copy-to-clipboard" not in classes:
                self._panel_link_depth = depth
                self._panel_link_href = attr_map.get("href", "").strip()
                self._panel_link_parts = []
                if self._panel_value_depth is not None and self._panel.value_parts:
                    if not self._panel.value_parts[-1].endswith((" ", ",", "、")):
                        self._panel.value_parts.append(" ")

        # Sample gallery container
        if (
            self._gallery_depth is None
            and not is_void
            and (
                bool(classes & {"tile-images", "preview-images", "sample-waterfall"})
                or el_id in {"sample-waterfall", "preview-images"}
            )
        ):
            self._gallery_depth = depth
        if self._gallery_depth is not None:
            if (
                self._gallery_video_depth is None
                and not is_void
                and (
                    "preview-video-container" in classes
                    or attr_map.get("href", "").strip() == "#preview-video"
                )
            ):
                self._gallery_video_depth = depth
            elif (
                tag_l == "a"
                and self._gallery_video_depth is None
                and not is_void
            ):
                self._gallery_a_depth = depth
                href = attr_map.get("href", "").strip()
                self._gallery_a_added = self._add_preview_image(href) if href else False

        # Magnets container (#magnets-content or .magnet-links)
        if (
            self._magnets_depth is None
            and not is_void
            and (el_id == "magnets-content" or "magnet-links" in classes)
        ):
            self._magnets_depth = depth
            return
        if self._magnets_depth is not None:
            if self._magnet_row is None:
                if not is_void and (
                    "item" in classes or tag_l in ("tr", "li")
                ):
                    self._magnet_row = _RawMagnetRow()
                    self._magnet_row_depth = depth
                    return
                if tag_l == "a" and not is_void:
                    href = html_lib.unescape(attr_map.get("href", "").strip())
                    if href.lower().startswith("magnet:"):
                        self._magnet_row = _RawMagnetRow(href=href)
                        self._magnet_row_depth = depth
                        self._magnet_a_depth = depth
                        return
            else:
                if tag_l == "a":
                    href = html_lib.unescape(attr_map.get("href", "").strip())
                    if href.lower().startswith("magnet:") and not self._magnet_row.href:
                        self._magnet_row.href = href
                        if not is_void:
                            self._magnet_a_depth = depth
                    elif not self._magnet_row.pikpak_url:
                        pp = _safe_pikpak_url(href)
                        if pp:
                            self._magnet_row.pikpak_url = pp
                if not is_void:
                    if "name" in classes and self._magnet_name_depth is None:
                        self._magnet_name_depth = depth
                    elif "meta" in classes and self._magnet_meta_depth is None:
                        self._magnet_meta_depth = depth
                    elif bool(classes & {"time", "date"}) and self._magnet_date_depth is None:
                        self._magnet_date_depth = depth
                    elif "tag" in classes and self._magnet_tag_depth is None:
                        self._magnet_tag_depth = depth
                        self._magnet_tag_parts = []

        # Reviews container
        if (
            self._reviews_depth is None
            and not is_void
            and (
                el_id in {"reviews", "comments", "review-items"}
                or bool(classes & {"review-items", "reviews", "comment-items"})
            )
        ):
            self._reviews_depth = depth
            return
        if self._reviews_depth is not None:
            if self._review is None and not is_void and (
                bool(classes & {"review-item", "comment-item", "message", "media"})
                or tag_l == "article"
            ):
                self._review = _RawReviewRow(
                    review_id=attr_map.get("data-id", "").strip()
                    or attr_map.get("id", "").strip(),
                )
                if attr_map.get("data-score"):
                    self._review.score_parts.append(attr_map.get("data-score", ""))
                self._review_depth = depth
                return
            if self._review is not None:
                if tag_l == "i" and (
                    "icon-star" in classes
                    or ("fa-star" in classes and "fa-star-o" not in classes)
                    or "is-star" in classes
                ):
                    self._review.star_count += 1
                if not is_void:
                    if bool(classes & {"username", "user-name", "author"}) and self._rev_user_depth is None:
                        self._rev_user_depth = depth
                    elif tag_l == "a" and "/users/" in attr_map.get("href", "") and self._rev_user_depth is None:
                        self._rev_user_depth = depth
                        href = attr_map.get("href", "")
                        uid = href.rstrip("/").rsplit("/", 1)[-1]
                        if uid and uid.isalnum():
                            self._review.user_id = uid
                    elif bool(classes & {"content", "review-content", "comment-body", "message-body"}) and self._rev_content_depth is None:
                        self._rev_content_depth = depth
                    elif bool(classes & {"score", "stars", "rating"}) and self._rev_score_depth is None:
                        self._rev_score_depth = depth
                        if attr_map.get("data-score"):
                            self._review.score_parts.append(attr_map.get("data-score", ""))
                    elif (tag_l == "time" or bool(classes & {"time", "date", "created-at"})) and self._rev_time_depth is None:
                        self._rev_time_depth = depth
                    elif bool(classes & {"likes", "like-count", "likes-count"}) and self._rev_likes_depth is None:
                        self._rev_likes_depth = depth
                    elif bool(classes & {"status", "tag", "review-status"}) and self._rev_status_depth is None:
                        self._rev_status_depth = depth

        # Related lists container
        if (
            self._lists_depth is None
            and not is_void
            and (
                el_id in {"related-lists", "lists"}
                or bool(classes & {"related-lists", "movie-lists"})
            )
        ):
            self._lists_depth = depth
        if self._lists_depth is not None and tag_l == "a" and not is_void:
            m_list = _LIST_ID_RE.search(attr_map.get("href", ""))
            if m_list:
                self._list_a_depth = depth
                self._list_a_id = m_list.group(1)
                self._list_a_parts = []

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in _VOID_TAGS:
            return

        if tag_l == "strong" and self._h2_depth is not None:
            self._h2_parts.append(" ")

        _pop_stack(self._stack, tag_l)
        depth = len(self._stack)

        if self._ignored_depth is not None and depth < self._ignored_depth:
            self._ignored_depth = None
        if self._skip_text_depth is not None and depth < self._skip_text_depth:
            self._skip_text_depth = None

        if self._h2_strong_depth is not None and depth < self._h2_strong_depth:
            self._h2_strong_depth = None
        if self._h2_depth is not None and depth < self._h2_depth:
            self._h2_depth = None
        if self._h1_depth is not None and depth < self._h1_depth:
            self._h1_depth = None
        if self._doc_title_depth is not None and depth < self._doc_title_depth:
            self._doc_title_depth = None

        if self._panel_link_depth is not None and depth < self._panel_link_depth:
            self._finish_panel_link()
        if self._panel_label_depth is not None and depth < self._panel_label_depth:
            self._panel_label_depth = None
        if self._panel_value_depth is not None and depth < self._panel_value_depth:
            self._panel_value_depth = None
        if self._panel_depth is not None and depth < self._panel_depth:
            self._finish_panel()

        if self._gallery_a_depth is not None and depth < self._gallery_a_depth:
            self._gallery_a_depth = None
            self._gallery_a_added = False
        if self._gallery_video_depth is not None and depth < self._gallery_video_depth:
            self._gallery_video_depth = None
        if self._gallery_depth is not None and depth < self._gallery_depth:
            self._gallery_depth = None

        if self._magnet_tag_depth is not None and depth < self._magnet_tag_depth:
            self._finish_magnet_tag()
        if self._magnet_name_depth is not None and depth < self._magnet_name_depth:
            self._magnet_name_depth = None
        if self._magnet_meta_depth is not None and depth < self._magnet_meta_depth:
            self._magnet_meta_depth = None
        if self._magnet_date_depth is not None and depth < self._magnet_date_depth:
            self._magnet_date_depth = None
        if self._magnet_a_depth is not None and depth < self._magnet_a_depth:
            self._magnet_a_depth = None
        if self._magnet_row_depth is not None and depth < self._magnet_row_depth:
            self._finish_magnet_row()
        if self._magnets_depth is not None and depth < self._magnets_depth:
            self._magnets_depth = None

        if self._rev_user_depth is not None and depth < self._rev_user_depth:
            self._rev_user_depth = None
        if self._rev_content_depth is not None and depth < self._rev_content_depth:
            self._rev_content_depth = None
        if self._rev_score_depth is not None and depth < self._rev_score_depth:
            self._rev_score_depth = None
        if self._rev_time_depth is not None and depth < self._rev_time_depth:
            self._rev_time_depth = None
        if self._rev_likes_depth is not None and depth < self._rev_likes_depth:
            self._rev_likes_depth = None
        if self._rev_status_depth is not None and depth < self._rev_status_depth:
            self._rev_status_depth = None
        if self._review_depth is not None and depth < self._review_depth:
            self._finish_review()
        if self._reviews_depth is not None and depth < self._reviews_depth:
            self._reviews_depth = None

        if self._list_a_depth is not None and depth < self._list_a_depth:
            self._finish_list_link()
        if self._lists_depth is not None and depth < self._lists_depth:
            self._lists_depth = None

    def handle_data(self, data: str) -> None:
        if self._ignored_depth is not None or self._skip_text_depth is not None or not data:
            return
        if self._h2_depth is not None:
            self._h2_parts.append(data)
        if self._h2_strong_depth is not None:
            self._h2_strong_parts.append(data)
        if self._h1_depth is not None:
            self._h1_parts.append(data)
        if self._doc_title_depth is not None:
            self._doc_title_parts.append(data)

        if self._panel is not None:
            self._panel.all_parts.append(data)
            if self._panel_label_depth is not None:
                self._panel.label_parts.append(data)
            if self._panel_value_depth is not None:
                self._panel.value_parts.append(data)
            if self._panel_link_depth is not None:
                self._panel_link_parts.append(data)

        if self._magnet_row is not None:
            self._magnet_row.all_parts.append(data)
            if self._magnet_tag_depth is not None:
                self._magnet_tag_parts.append(data)
            elif self._magnet_name_depth is not None:
                self._magnet_row.name_parts.append(data)
            elif self._magnet_meta_depth is not None:
                self._magnet_row.meta_parts.append(data)
            elif self._magnet_date_depth is not None:
                self._magnet_row.date_parts.append(data)
            elif self._magnet_a_depth is not None:
                self._magnet_row.anchor_parts.append(data)

        if self._review is not None:
            if self._rev_user_depth is not None:
                self._review.username_parts.append(data)
            if self._rev_content_depth is not None:
                self._review.content_parts.append(data)
            if self._rev_score_depth is not None:
                self._review.score_parts.append(data)
            if self._rev_time_depth is not None:
                self._review.time_parts.append(data)
            if self._rev_likes_depth is not None:
                self._review.likes_parts.append(data)
            if self._rev_status_depth is not None:
                self._review.status_parts.append(data)

        if self._list_a_depth is not None:
            self._list_a_parts.append(data)

    def finalize(self) -> tuple[str, str]:
        if self._panel is not None:
            self._finish_panel()
        if self._magnet_row is not None:
            self._finish_magnet_row()
        if self._review is not None:
            self._finish_review()
        if self._list_a_depth is not None:
            self._finish_list_link()

        full_heading = _clean_text("".join(self._h2_parts))
        if not full_heading:
            full_heading = _clean_text("".join(self._h1_parts))
        if not full_heading:
            full_heading = self.og_title
        if not full_heading:
            doc = _clean_text("".join(self._doc_title_parts))
            full_heading = _DOC_TITLE_SUFFIX_RE.sub("", doc).strip()
        strong_hint = _clean_text("".join(self._h2_strong_parts))
        return full_heading, strong_hint


def _parse_cards_from_html(
    raw_html: str,
    *,
    final_url: str,
    exclude_movie_id: str = "",
) -> tuple[list[dict[str, Any]], bool]:
    """Parse movie cards from catalog/search/user-list/related HTML into API-compatible dicts."""
    final_page = _extract_page_number(final_url)
    current_page = final_page if (final_page and final_page > 0) else 1
    current_target = _normalize_pagination_href(final_url) or ("/", "")
    origin = _resolve_site_origin(final_url)

    parser = _CatalogParser(
        current_page=current_page,
        current_target=current_target,
        base_url=final_url,
    )
    if raw_html:
        parser.feed(raw_html)
    parser.close()
    parser.finalize()

    if not parser.cards and raw_html and _VIDEO_HREF_RE.search(raw_html):
        fallback = _CatalogParser(
            current_page=current_page,
            current_target=current_target,
            base_url=final_url,
            allow_unwrapped_cards=True,
        )
        fallback.feed(raw_html)
        fallback.close()
        fallback.finalize()
        if fallback.cards:
            parser = fallback

    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_codes: set[str] = set()
    skip_id = str(exclude_movie_id or "").strip()

    for card in parser.cards:
        vid = _extract_same_site_video_id(card.href)
        if not vid or vid == skip_id or vid in seen_ids:
            continue

        raw_title = _clean_text("".join(card.title_parts)) or _clean_text(card.link_title)
        code = _extract_canonical_code("".join(card.code_parts), raw_title)
        if code and code in seen_codes:
            continue

        seen_ids.add(vid)
        if code:
            seen_codes.add(code)

        title = raw_title
        if code and title.upper().startswith(code.upper()):
            trimmed = title[len(code) :].strip(" -:\u3000")
            if trimmed:
                title = trimmed
        title = title or code or vid

        raw_score = "".join(card.score_parts)
        score_val, votes_count = _parse_score_and_votes(raw_score)
        score_text = _format_score_text(raw_score)

        meta_text = _clean_text("".join(card.meta_parts))
        date_text = _clean_text("".join(card.date_parts))
        if not date_text and meta_text:
            m_date = _RELEASE_DATE_RE.search(meta_text)
            if m_date:
                date_text = m_date.group(1)

        duration_text = _clean_text("".join(card.duration_parts))
        if not duration_text and meta_text:
            m_dur = _DURATION_RE.search(meta_text)
            if m_dur:
                duration_text = m_dur.group(1)
        duration_min = _parse_duration_minutes(duration_text)

        unique_tags = list(dict.fromkeys(t for t in (_clean_text(raw) for raw in card.tags) if t))
        tags_joined = " ".join(unique_tags)
        has_cnsub = bool(_CNSUB_TAG_RE.search(tags_joined))
        can_play = bool(_CAN_PLAY_TAG_RE.search(tags_joined))

        card_origin = _resolve_site_origin_or_empty(card.href) or origin
        detail_url = f"{card_origin}/v/{vid}"

        items.append(
            {
                "id": vid,
                "uid": code,
                "number": code,
                "title": title,
                "cover_url": card.poster_url,
                "thumb_url": card.poster_url,
                "release_date": date_text,
                "duration": duration_min,
                "score": score_val if score_val > 0 else "",
                "reviews_count": votes_count,
                "score_text": score_text,
                "has_cnsub": has_cnsub,
                "can_play": can_play,
                "tags": unique_tags,
                "detail_url": detail_url,
                "source": "web_html",
            }
        )

    return items, parser.has_next_page


def _build_magnet_dicts(rows: list[_RawMagnetRow]) -> list[dict[str, Any]]:
    magnets: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for row in rows:
        uri = str(row.href or "").strip()
        if not uri.lower().startswith("magnet:"):
            continue
        m_hash = _BTIH_RE.search(uri)
        btih = m_hash.group(1) if m_hash else ""
        dedupe_key = btih.lower() if btih else uri.lower()
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)

        name = _clean_text("".join(row.name_parts))
        if not name:
            name = _clean_text("".join(row.anchor_parts))
        if not name and "?" in uri:
            qs = parse_qs(uri.split("?", 1)[1])
            dn = qs.get("dn")
            if dn and dn[0]:
                name = _clean_text(dn[0])
        if not name:
            name = btih[:12] or "magnet"

        tags = list(dict.fromkeys(t for t in row.tags if t))
        meta_text = _clean_text("".join(row.meta_parts))
        all_text = _clean_text("".join(row.all_parts))
        size_mib, size_text = _parse_size_to_mib(meta_text or all_text)

        files_count = 0
        m_files = _FILES_COUNT_RE.search(meta_text or all_text)
        if m_files:
            try:
                files_count = int(m_files.group(1))
            except ValueError:
                files_count = 0

        date_text = _clean_text("".join(row.date_parts))
        if not date_text:
            m_date = _RELEASE_DATE_RE.search(all_text)
            if m_date:
                date_text = m_date.group(1)

        tags_joined = " ".join(tags)
        is_hd = bool(_HD_TAG_RE.search(tags_joined))
        is_sub = bool(_CNSUB_TAG_RE.search(tags_joined) or _CNSUB_NAME_RE.search(name))

        magnets.append(
            {
                "name": name,
                "hash": btih,
                "magnet_uri": uri,
                "link": uri,
                "size": size_mib,
                "size_text": size_text,
                "files_count": files_count,
                "date": date_text,
                "created_at": date_text,
                "hd": is_hd,
                "cnsub": is_sub,
                "subtitled": is_sub,
                "tags": tags,
                "pikpak_url": row.pikpak_url,
            }
        )
    return magnets


def _build_review_dicts(rows: list[_RawReviewRow]) -> list[dict[str, Any]]:
    reviews: list[dict[str, Any]] = []
    for idx, row in enumerate(rows, start=1):
        content = _clean_text("".join(row.content_parts))
        if not content:
            continue
        username = _clean_text("".join(row.username_parts)) or "匿名"
        raw_score = _clean_text("".join(row.score_parts))
        score_text = ""
        if raw_score:
            m_sc = _SCORE_VALUE_RE.search(raw_score)
            score_text = m_sc.group(1) if m_sc else raw_score
        elif row.star_count > 0:
            score_text = str(min(5, row.star_count))

        created_at = _clean_text("".join(row.time_parts))
        likes_text = _clean_text("".join(row.likes_parts))
        m_likes = re.search(r"\d+", likes_text)
        likes_count = int(m_likes.group(0)) if m_likes else 0
        status_title = _clean_text("".join(row.status_parts))

        reviews.append(
            {
                "id": row.review_id or str(idx),
                "user_id": row.user_id,
                "username": username,
                "content": content,
                "score": score_text,
                "likes_count": likes_count,
                "liked": False,
                "created_at": created_at,
                "status_title": status_title,
            }
        )
    return reviews


def parse_detail_html_to_payload(
    html: str,
    *,
    movie_id: str = "",
    base_url: str = "",
) -> dict[str, Any]:
    """Parse a JavDB ``/v/<id>`` detail HTML page into the JSON payload shape used by DbDetailPage."""
    raw_html = str(html or "")
    if not raw_html.strip():
        return {}

    effective_url = str(base_url or "").strip() or (
        f"{HOME_URL.rstrip('/')}/v/{movie_id}" if movie_id else HOME_URL
    )
    parser = _DetailPageHtmlParser(base_url=effective_url)
    parser.feed(raw_html)
    parser.close()
    full_heading, strong_hint = parser.finalize()

    resolved_id = (
        str(movie_id or "").strip()
        or _extract_vid(effective_url)
        or _extract_vid(parser.canonical_url)
    )

    number = ""
    release_date = ""
    duration = 0
    director = ""
    maker = ""
    publisher = ""
    series = ""
    score = 0.0
    reviews_count = 0
    summary = ""
    actors: list[dict[str, str]] = []
    seen_actors: set[str] = set()
    tags: list[str] = []
    seen_tags: set[str] = set()

    for block in parser.panel_blocks:
        label = _clean_text("".join(block.label_parts)).rstrip(":：").strip().lower()
        val_raw_joined = "".join(block.value_parts)
        if not label:
            full_blk = _clean_text("".join(block.all_parts))
            if ":" in full_blk:
                label, val_fallback = full_blk.split(":", 1)
            elif "：" in full_blk:
                label, val_fallback = full_blk.split("：", 1)
            else:
                continue
            label = label.strip().lower()
            val_text = _clean_text(val_fallback)
        else:
            if block.value_parts:
                val_text = _clean_text(val_raw_joined)
            else:
                all_txt = _clean_text("".join(block.all_parts))
                for sep in (":", "："):
                    if sep in all_txt:
                        all_txt = all_txt.split(sep, 1)[1]
                        break
                val_text = _clean_text(all_txt)

        if not label:
            continue

        if any(k in label for k in ("番號", "番号", "code", "uid")) or label == "id":
            if not number:
                compact = _clean_text(val_raw_joined.replace(" ", "")) if block.value_parts else val_text
                cand = compact if compact and not compact.lower().startswith("n/a") else val_text
                if cand and cand.lower() != "n/a":
                    number = cand.split()[0]
        elif any(k in label for k in ("日期", "date", "released")):
            if not release_date:
                m_date = _RELEASE_DATE_RE.search(val_text)
                release_date = m_date.group(1) if m_date else (val_text if val_text.lower() != "n/a" else "")
        elif any(k in label for k in ("時長", "时长", "duration", "length")):
            if duration == 0:
                duration = _parse_duration_minutes(val_text)
        elif any(k in label for k in ("導演", "导演", "director")):
            if not director:
                cand = block.links[0][1] if block.links else val_text
                if cand and cand.lower() != "n/a":
                    director = cand
        elif any(k in label for k in ("片商", "製作", "制作", "maker", "studio")):
            if not maker:
                cand = block.links[0][1] if block.links else val_text
                if cand and cand.lower() != "n/a":
                    maker = cand
        elif any(k in label for k in ("發行", "发行", "publisher", "label")):
            if not publisher:
                cand = block.links[0][1] if block.links else val_text
                if cand and cand.lower() != "n/a":
                    publisher = cand
        elif any(k in label for k in ("系列", "series")):
            if not series:
                cand = block.links[0][1] if block.links else val_text
                if cand and cand.lower() != "n/a":
                    series = cand
        elif any(k in label for k in ("評分", "评分", "rating", "score")):
            sc, votes = _parse_score_and_votes(val_text)
            if sc > 0 and score == 0.0:
                score = sc
            if votes > 0 and reviews_count == 0:
                reviews_count = votes
        elif any(k in label for k in ("類別", "类别", "標籤", "标签", "tag", "genre")):
            raw_tags = [txt for _href, txt in block.links] if block.links else [
                part.strip() for part in re.split(r"[,、/]", val_text)
            ]
            for t in raw_tags:
                ct = _clean_text(t)
                if ct and ct.lower() != "n/a" and ct not in seen_tags:
                    seen_tags.add(ct)
                    tags.append(ct)
        elif any(k in label for k in ("演員", "演员", "actor", "cast")):
            if block.links:
                for href, name in block.links:
                    cname = _clean_text(name).strip("♀♂ ")
                    if not cname or cname.lower() == "n/a" or cname in seen_actors:
                        continue
                    seen_actors.add(cname)
                    m_aid = _ACTOR_ID_RE.search(href)
                    actors.append({"id": m_aid.group(1) if m_aid else "", "name": cname})
            elif val_text and val_text.lower() != "n/a":
                for part in re.split(r"[,、/]", val_text):
                    cname = _clean_text(part).strip("♀♂ ")
                    if cname and cname.lower() != "n/a" and cname not in seen_actors:
                        seen_actors.add(cname)
                        actors.append({"id": "", "name": cname})
        elif any(k in label for k in ("簡介", "简介", "summary", "description")):
            if not summary and val_text and val_text.lower() != "n/a":
                summary = val_text

    if not number:
        number = _extract_canonical_code(strong_hint, full_heading)

    title = full_heading
    if number and title.upper().startswith(number.upper()):
        trimmed = title[len(number) :].strip(" -:\u3000")
        if trimmed:
            title = trimmed
    if not title:
        title = number or resolved_id

    if not summary and parser.og_description and parser.og_description != full_heading:
        summary = parser.og_description

    stream_res = parse_detail_streams_html(raw_html, status_code=200, final_url=effective_url)
    preview_cands = [c for c in stream_res.streams if c.kind == "preview"]
    full_cands = [c for c in stream_res.streams if c.kind == "full"]
    preview_video_url = preview_cands[0].url if preview_cands else ""
    cover_url = parser.cover_url or (stream_res.item.poster_url if stream_res.item is not None else "")

    magnets = _build_magnet_dicts(parser.magnet_rows)
    reviews = _build_review_dicts(parser.review_rows)
    reviews_count = max(reviews_count, len(reviews))

    related_items, _ = _parse_cards_from_html(
        raw_html,
        final_url=effective_url,
        exclude_movie_id=resolved_id,
    )

    has_cnsub = any(bool(m.get("cnsub")) for m in magnets) or any(
        _CNSUB_TAG_RE.search(t) for t in tags
    )
    can_play = bool(full_cands or preview_video_url)
    show_vip_banner = stream_res.state == JavdbPageState.PERMISSION_DENIED

    return {
        "id": resolved_id,
        "uid": number,
        "number": number,
        "number_letter": number,
        "title": title,
        "origin_title": title,
        "summary": summary,
        "release_date": release_date,
        "duration": duration,
        "director": director,
        "director_name": director,
        "maker": maker,
        "studio": maker,
        "maker_name": maker,
        "publisher": publisher,
        "publisher_name": publisher,
        "series": series,
        "series_name": series,
        "score": score,
        "rating": score,
        "reviews_count": reviews_count,
        "comments_count": len(reviews),
        "magnets_count": len(magnets),
        "want_watch_count": 0,
        "watched_count": 0,
        "cover_url": cover_url,
        "thumb_url": cover_url,
        "preview_images": list(parser.preview_images),
        "preview_video_url": preview_video_url,
        "actors": actors,
        "tags": tags,
        "magnets": magnets,
        "reviews": reviews,
        "related": related_items,
        "relative_movies": related_items,
        "actor_movies": [],
        "related_lists": list(parser.related_lists),
        "has_cnsub": has_cnsub,
        "can_play": can_play,
        "play_sources": ["html"],
        "show_vip_banner": show_vip_banner,
        "source": "web_html",
    }


def _looks_like_login_page(html: str, final_url: str, *, requested_auth_page: bool) -> JavdbPageState | None:
    cls = classify_html_response(
        200,
        final_url or HOME_URL,
        html,
        requested_auth_page=requested_auth_page,
    )
    if cls.state != JavdbPageState.OK:
        return cls.state
    sp = urlsplit(str(final_url or "").strip())
    if _LOGIN_URL_PATH_RE.match(sp.path or ""):
        return JavdbPageState.SESSION_EXPIRED if requested_auth_page else JavdbPageState.UNAUTHENTICATED
    if not cls.authenticated and html:
        if _SIGNIN_FORM_RE.search(html) or (
            _PASSWORD_INPUT_RE.search(html) and not _VIDEO_HREF_RE.search(html)
        ):
            return JavdbPageState.SESSION_EXPIRED if requested_auth_page else JavdbPageState.UNAUTHENTICATED
    return None


def parse_search_html_to_items(
    html: str,
    *,
    base_url: str = "",
) -> list[dict[str, Any]]:
    """Parse a JavDB search HTML page into the movie dict list expected by workspace consumers."""
    raw_html = str(html or "")
    effective_url = str(base_url or "").strip() or f"{HOME_URL.rstrip('/')}/search"
    bad_state = _looks_like_login_page(raw_html, effective_url, requested_auth_page=False)
    if bad_state is not None:
        raise JavdbApiError(state_label(bad_state), state=bad_state)
    items, _has_next = _parse_cards_from_html(raw_html, final_url=effective_url)
    return items


def parse_user_list_html_to_items(
    html: str,
    *,
    base_url: str = "",
) -> list[dict[str, Any]]:
    """Parse ``/users/watched_videos`` or ``/users/want_watch_videos`` HTML into movie dicts.

    Raises ``JavdbApiError`` with ``UNAUTHENTICATED`` / ``SESSION_EXPIRED`` if the
    response redirected to login or rendered a sign-in form.
    """
    raw_html = str(html or "")
    effective_url = str(base_url or "").strip() or f"{HOME_URL.rstrip('/')}/users/watched_videos"
    bad_state = _looks_like_login_page(raw_html, effective_url, requested_auth_page=True)
    if bad_state is not None:
        if bad_state in (JavdbPageState.UNAUTHENTICATED, JavdbPageState.SESSION_EXPIRED):
            raise JavdbApiError("尚未登录或会话已过期，请先登录官方账号", state=bad_state)
        raise JavdbApiError(state_label(bad_state), state=bad_state)
    items, _has_next = _parse_cards_from_html(raw_html, final_url=effective_url)
    return items


def _parse_cookie_input_with_hosts(cookie_text: str) -> tuple[dict[str, str], list[str]]:
    """Parse ``Cookie:`` headers or Netscape ``cookies.txt`` and collect any official hosts seen."""
    if not isinstance(cookie_text, str) or not cookie_text.strip():
        return {}, []

    text = cookie_text.lstrip("\ufeff")
    lines = text.splitlines()
    parsed: dict[str, str] = {}
    hosts_seen: list[str] = []
    saw_tab_row = False
    non_comment_lines: list[str] = []

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped[:10].lower() == "#httponly_":
            data_line = stripped[10:]
        elif stripped.startswith("#"):
            continue
        else:
            data_line = stripped

        if "\t" in data_line:
            saw_tab_row = True
            cols = data_line.split("\t")
            if len(cols) < 7:
                continue
            domain = cols[0].strip().lstrip(".").lower()
            name = cols[5].strip()
            value = cols[6].strip()
            if not is_official_site_host(domain):
                continue
            if not _COOKIE_NAME_RE.fullmatch(name) or not value or _CTRL_RE.search(value):
                continue
            parsed[name] = value
            if domain not in hosts_seen:
                hosts_seen.append(domain)
        else:
            non_comment_lines.append(stripped)

    if saw_tab_row:
        return parsed, hosts_seen

    for line in non_comment_lines:
        body = line
        if body[:7].lower() == "cookie:":
            body = body[7:].strip()
        elif ":" in body and "=" not in body.split(":", 1)[0]:
            # Skip non-Cookie HTTP headers if user pasted a multi-header block
            continue
        for segment in body.split(";"):
            item = segment.strip()
            if "=" not in item:
                continue
            name, _, value = item.partition("=")
            name = name.strip()
            value = value.strip()
            if not _COOKIE_NAME_RE.fullmatch(name) or not value or _CTRL_RE.search(value):
                continue
            parsed[name] = value

    return parsed, hosts_seen


def parse_cookie_input(cookie_text: str) -> dict[str, str]:
    """Parse ``Cookie:`` header strings or Netscape ``cookies.txt`` lines into ``{name: value}``.

    When Netscape domain columns are present, keeps only cookies belonging to
    official JavDB site/mirror hosts (``is_official_site_host``) and skips ``#`` comments.
    """
    parsed, _hosts = _parse_cookie_input_with_hosts(cookie_text)
    return parsed


def _extract_profile_user_label(html_text: str, account_hint: str = "") -> str:
    hint = _sanitize_user_label(account_hint)
    if hint:
        return hint
    if not html_text:
        return ""
    parser = _DetailPageHtmlParser()
    parser.feed(html_text)
    parser.close()
    parser.finalize()
    for block in parser.panel_blocks:
        label = _clean_text("".join(block.label_parts)).rstrip(":：").strip().lower()
        if any(k in label for k in ("用戶名", "用户名", "username", "暱稱", "昵称", "nickname", "郵箱", "邮箱", "email")):
            val = _clean_text("".join(block.value_parts))
            if not val:
                all_txt = _clean_text("".join(block.all_parts))
                for sep in (":", "："):
                    if sep in all_txt:
                        all_txt = all_txt.split(sep, 1)[1]
                        break
                val = _clean_text(all_txt)
            cand = _sanitize_user_label(val)
            if cand:
                return cand
    m_email = _EMAIL_RE.search(html_text)
    if m_email:
        cand = _sanitize_user_label(m_email.group(0))
        if cand:
            return cand
    return ""


def _import_cookies_into_session(
    session: Any,
    cookies: Mapping[str, str],
    *,
    preferred_host: str = "javdb.com",
) -> None:
    set_site_cookies = getattr(session, "set_site_cookies", None)
    if callable(set_site_cookies):
        try:
            set_site_cookies(dict(cookies), host=preferred_host)
            return
        except TypeError:
            set_site_cookies(dict(cookies))
            return
    for name, value in cookies.items():
        session.set_cookie(name, value, domain=preferred_host)


def _rollback_imported_cookies(
    session: Any,
    cookie_names: list[str],
    *,
    restore_entries: list[Any],
    was_web_authed: bool,
    prev_label: str,
    prev_base_url: str,
) -> None:
    remove_fn = getattr(session, "remove_cookie", None)
    if callable(remove_fn):
        for name in cookie_names:
            try:
                remove_fn(name)
            except Exception:
                pass
    set_cookie_fn = getattr(session, "set_cookie", None)
    if callable(set_cookie_fn) and restore_entries:
        for entry in restore_entries:
            try:
                set_cookie_fn(
                    entry.name,
                    entry.value,
                    entry.domain,
                    path=entry.path,
                    secure=entry.secure,
                    http_only=entry.http_only,
                    expires=entry.expires,
                )
            except Exception:
                pass
    set_web_auth = getattr(session, "set_web_authenticated", None)
    if callable(set_web_auth):
        try:
            set_web_auth(
                was_web_authed,
                user_label=prev_label if was_web_authed else "",
                site_base_url=prev_base_url if was_web_authed else "",
            )
        except TypeError:
            set_web_auth(was_web_authed)


def _fetch_site_html_tuple(
    transport: Any,
    path_or_url: str,
    *,
    params: Mapping[str, Any] | None = None,
    session: Any | None = None,
    allow_mirror_fallback: bool = True,
    timeout: float | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[str, str]:
    get_site_html = getattr(transport, "get_site_html", None)
    if callable(get_site_html):
        try:
            raw = get_site_html(
                path_or_url,
                params=params,
                session=session,
                allow_mirror_fallback=allow_mirror_fallback,
                timeout=timeout,
                cancel_check=cancel_check,
            )
        except TypeError:
            try:
                raw = get_site_html(
                    path_or_url,
                    params=params,
                    session=session,
                    allow_mirror_fallback=allow_mirror_fallback,
                    timeout=timeout,
                )
            except TypeError:
                raw = get_site_html(path_or_url, params=params, session=session)
        if isinstance(raw, tuple) and len(raw) >= 2:
            return str(raw[0] or ""), str(raw[1] or HOME_URL)
        return str(getattr(raw, "text", "") or ""), str(getattr(raw, "final_url", HOME_URL) or HOME_URL)

    base = _preferred_base_url_of(session)
    target = path_or_url if path_or_url.startswith("https://") else urljoin(base.rstrip("/") + "/", path_or_url)
    if params:
        from urllib.parse import urlencode

        sep = "&" if "?" in target else "?"
        target = f"{target}{sep}{urlencode({str(k): str(v) for k, v in params.items() if v is not None})}"
    resp = transport.get_html(target, referer=base.rstrip("/") + "/", cancel_check=cancel_check)
    return str(getattr(resp, "text", "") or ""), str(getattr(resp, "final_url", target) or target)


def _preferred_base_url_of(session: Any) -> str:
    if session is not None:
        raw = getattr(session, "preferred_site_base_url", None)
        val = raw() if callable(raw) else raw
        if isinstance(val, str) and val.strip():
            origin = _resolve_site_origin_or_empty(val)
            if origin:
                return origin
    return HOME_URL.rstrip("/")


def _read_session_user_label(session: Any) -> str:
    if session is None:
        return ""
    for attr in ("web_user_label", "account_hint"):
        raw = getattr(session, attr, None)
        val = raw() if callable(raw) else raw
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _read_api_token(session: Any, api_client: Any = None) -> str:
    if session is not None:
        raw = getattr(session, "api_token", None)
        val = raw() if callable(raw) else raw
        if isinstance(val, str) and val.strip():
            return val.strip()
    if api_client is not None:
        if getattr(api_client, "has_token", False):
            tok = getattr(api_client, "_token", "")
            if isinstance(tok, str) and tok.strip():
                return tok.strip()
            return "__api_client_token__"
    return ""


def _has_web_authenticated(session: Any) -> bool:
    if session is None:
        return False
    fn = getattr(session, "has_web_authenticated_session", None)
    if callable(fn):
        return bool(fn())
    return bool(getattr(session, "web_authenticated", False))


def verify_and_import_cookie_text(
    cookie_text: str,
    session: JavdbSessionStore,
    transport: JavdbTransport | None = None,
    *,
    verify_remote: bool = True,
) -> tuple[bool, str]:
    """Parse, import, and optionally verify official site cookies into a RAM-only session.

    Never logs or echoes raw cookie values. On verification failure, removes the
    invalid imported cookies so the session is not poisoned.
    """
    if not isinstance(cookie_text, str) or not cookie_text.strip():
        return False, "请粘贴有效的 Cookie 请求头或标准 cookies.txt 内容"

    cookies, hosts_seen = _parse_cookie_input_with_hosts(cookie_text)
    if not cookies:
        return (
            False,
            "未能解析出有效的官方站点 Cookie，请确认粘贴的是 Cookie 请求头或标准 cookies.txt",
        )

    if hosts_seen:
        register_official_mirror_hosts(hosts_seen)

    preferred_host = hosts_seen[0] if hosts_seen else (
        urlsplit(_preferred_base_url_of(session)).hostname or "javdb.com"
    )

    prev_entries: list[Any] = []
    all_cookies_fn = getattr(session, "all_cookies", None)
    if callable(all_cookies_fn):
        try:
            prev_entries = list(all_cookies_fn())
        except Exception:
            prev_entries = []
    prev_web_authed = _has_web_authenticated(session)
    prev_label = _read_session_user_label(session)
    prev_base_url = _preferred_base_url_of(session)

    _import_cookies_into_session(session, cookies, preferred_host=preferred_host)

    if not verify_remote or transport is None:
        site_base = f"https://{preferred_host}"
        set_web_auth = getattr(session, "set_web_authenticated", None)
        if callable(set_web_auth):
            set_web_auth(True, user_label="已导入网页会话", site_base_url=site_base)
        return True, f"已导入 {len(cookies)} 条网页会话 Cookie（仅保存在内存）"

    html_text = ""
    final_url = ""
    last_exc: Exception | None = None
    for probe_path in ("/users/profile", "/users/watched_videos"):
        try:
            html_text, final_url = _fetch_site_html_tuple(
                transport,
                probe_path,
                session=session,
                allow_mirror_fallback=True,
            )
            last_exc = None
            break
        except Exception as exc:
            last_exc = exc
            err_state = getattr(exc, "state", None)
            if err_state == JavdbPageState.NO_ONLINE_SOURCE:
                continue
            break

    if last_exc is not None:
        _rollback_imported_cookies(
            session,
            list(cookies.keys()),
            restore_entries=prev_entries,
            was_web_authed=prev_web_authed,
            prev_label=prev_label,
            prev_base_url=prev_base_url,
        )
        err_state = getattr(last_exc, "state", JavdbPageState.NETWORK_ERROR)
        if err_state == JavdbPageState.REGION_BLOCKED:
            return False, "当前网络线路受地区限制，无法验证 Cookie，请检查代理或切换线路后重试"
        if err_state == JavdbPageState.HUMAN_CHALLENGE_REQUIRED:
            return False, "官方站点触发了安全验证，请改用内置网页登录"
        return False, "网络连接失败，暂时无法验证 Cookie，请检查网络或代理后重试"

    if not html_text.strip():
        _rollback_imported_cookies(
            session,
            list(cookies.keys()),
            restore_entries=prev_entries,
            was_web_authed=prev_web_authed,
            prev_label=prev_label,
            prev_base_url=prev_base_url,
        )
        return False, "官方站点返回了空白页面，未能确认登录状态，请稍后重试"

    cls = classify_html_response(200, final_url or HOME_URL, html_text, requested_auth_page=True)
    bad_state = _looks_like_login_page(html_text, final_url or HOME_URL, requested_auth_page=True)

    if cls.state != JavdbPageState.OK or bad_state is not None:
        _rollback_imported_cookies(
            session,
            list(cookies.keys()),
            restore_entries=prev_entries,
            was_web_authed=prev_web_authed,
            prev_label=prev_label,
            prev_base_url=prev_base_url,
        )
        eff_state = bad_state or cls.state
        if eff_state == JavdbPageState.REGION_BLOCKED:
            return False, "当前网络线路受地区限制，无法验证 Cookie，请检查代理后重试"
        if eff_state == JavdbPageState.HUMAN_CHALLENGE_REQUIRED:
            return False, "官方站点需要完成人机验证，请改用内置网页登录"
        if eff_state == JavdbPageState.AGE_GATE_REQUIRED:
            return False, "官方站点需要年龄确认，请补充完整 Cookie 或改用内置网页登录"
        if eff_state in (JavdbPageState.UNAUTHENTICATED, JavdbPageState.SESSION_EXPIRED):
            return False, "Cookie 无效或已过期，未能通过登录验证，请重新登录网页后复制最新 Cookie"
        return False, "网页会话验证未通过，请重新复制最新 Cookie 后重试"

    user_label = _extract_profile_user_label(html_text, cls.account_hint)
    site_base = _resolve_site_origin_or_empty(final_url) or f"https://{preferred_host}"
    set_web_auth = getattr(session, "set_web_authenticated", None)
    if callable(set_web_auth):
        set_web_auth(True, user_label=user_label, site_base_url=site_base)
    if user_label:
        return True, f"网页会话验证成功（{user_label}）"
    return True, "网页会话验证成功（仅保存在内存）"


def _is_auth_fallback_error(exc: BaseException) -> bool:
    action = str(getattr(exc, "action", "") or "")
    if action in ("JWTVerificationError", "UpgradeRequired"):
        return True
    state = getattr(exc, "state", None)
    if state in (JavdbPageState.UNAUTHENTICATED, JavdbPageState.SESSION_EXPIRED):
        return True
    if isinstance(state, str) and state.upper() in ("UNAUTHENTICATED", "SESSION_EXPIRED"):
        return True
    if int(getattr(exc, "status_code", 0) or 0) == 401:
        return True
    return False


def _wrap_transport_error(exc: Exception) -> JavdbApiError:
    if isinstance(exc, JavdbApiError):
        return exc
    err_state = getattr(exc, "state", JavdbPageState.NETWORK_ERROR)
    if not isinstance(err_state, JavdbPageState):
        err_state = JavdbPageState.NETWORK_ERROR
    msg = redact_sensitive_text(str(exc))
    if not msg or _FORBIDDEN_USER_LABEL_RE.search(msg):
        msg = state_label(err_state)
    return JavdbApiError(msg, state=err_state)


class JavdbHybridClient:
    """Hybrid API + official-mirror HTML client matching ``JavdbApiClient``'s interface.

    Routing policy:
    - ``startup()`` calls ``api_client.startup()`` (no JWT required) and passes
      the payload to ``extract_official_mirrors_from_startup(...)``.
    - When ``session.api_token`` is set: tries ``api_client`` first; on auth
      errors (``JWTVerificationError`` / ``UpgradeRequired`` / 401) with an
      active web-authenticated session, falls back seamlessly to mirror HTML.
    - When ``session.api_token`` is empty: serves ``search``, ``review_movies``,
      ``movie_detail``, ``movie_magnets``, ``movie_reviews``, ``related_lists``,
      ``watched``/``want``, and ``play`` via ``transport.get_site_html(...)``
      and pure-stdlib HTML parsers (enforcing web auth for private user lists).
    """

    def __init__(
        self,
        api_client: JavdbApiClient | None,
        transport: JavdbTransport | None,
        session: JavdbSessionStore,
        *,
        api_client_getter: Callable[[], JavdbApiClient | None] | None = None,
    ) -> None:
        self._api_client = api_client
        self._api_client_getter = api_client_getter
        self._transport = transport
        self._session = session
        self._lock = threading.RLock()
        self._closed = False
        self._detail_cache: OrderedDict[str, tuple[float, dict[str, Any], str, str]] = OrderedDict()

    # ------------------------------------------------------------------ config
    @property
    def api_client(self) -> JavdbApiClient | None:
        if callable(self._api_client_getter):
            resolved = self._api_client_getter()
            if resolved is not None:
                return resolved
        return self._api_client

    @api_client.setter
    def api_client(self, value: JavdbApiClient | None) -> None:
        self._api_client = value

    @property
    def transport(self) -> JavdbTransport | None:
        return self._transport

    @property
    def session(self) -> JavdbSessionStore:
        return self._session

    @property
    def _timeout(self) -> float | None:
        client = self.api_client
        return getattr(client, "_timeout", None) if client is not None else None

    @_timeout.setter
    def _timeout(self, value: float) -> None:
        client = self.api_client
        if client is not None and hasattr(client, "_timeout"):
            try:
                client._timeout = float(value)
            except Exception:
                pass

    def _active_api_client(self) -> JavdbApiClient | None:
        client = self.api_client
        if client is None:
            return None
        is_closed_fn = getattr(client, "is_closed", None)
        if callable(is_closed_fn) and is_closed_fn():
            return None
        return client

    def _has_api_token(self) -> bool:
        return bool(_read_api_token(self._session, self._active_api_client()))

    def _has_web_session(self) -> bool:
        return _has_web_authenticated(self._session)

    def _html_available(self) -> bool:
        if self._transport is None:
            return False
        closed = getattr(self._transport, "is_closed", False)
        return not (closed() if callable(closed) else bool(closed))

    def set_proxy_getter(self, proxy_getter: Callable[[], str | None] | None) -> None:
        client = self._active_api_client()
        if client is not None and hasattr(client, "set_proxy_getter"):
            client.set_proxy_getter(proxy_getter)

    def set_token(self, token: str) -> None:
        client = self._active_api_client()
        if client is not None and hasattr(client, "set_token"):
            client.set_token(token)

    def set_device_uuid(self, device_uuid: str) -> None:
        client = self._active_api_client()
        if client is not None and hasattr(client, "set_device_uuid"):
            client.set_device_uuid(device_uuid)

    def clear_token(self) -> None:
        client = self._active_api_client()
        if client is not None and hasattr(client, "clear_token"):
            client.clear_token()
        self.clear_html_cache()

    def clear_html_cache(self) -> None:
        with self._lock:
            self._detail_cache.clear()

    @property
    def has_token(self) -> bool:
        return self._has_api_token()

    def is_closed(self) -> bool:
        with self._lock:
            if self._closed:
                return True
        return self._active_api_client() is None and not self._html_available()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._detail_cache.clear()

    # ------------------------------------------------------------------ auth
    def login(self, username: str, password: str) -> tuple[str, dict[str, Any]]:
        client = self._active_api_client()
        if client is None:
            raise JavdbApiError("官方接口未就绪", state=JavdbPageState.NETWORK_ERROR)
        return client.login(username, password)

    def fetch_login_captcha(
        self,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ):
        client = self._active_api_client()
        if client is None or not hasattr(client, "fetch_login_captcha"):
            raise JavdbApiError("官方接口未就绪", state=JavdbPageState.NETWORK_ERROR)
        return client.fetch_login_captcha(cancel_check=cancel_check)

    def login_with_captcha(
        self,
        username: str,
        password: str,
        captcha_key: str,
        captcha_code: str,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        client = self._active_api_client()
        if client is None or not hasattr(client, "login_with_captcha"):
            raise JavdbApiError("官方接口未就绪", state=JavdbPageState.NETWORK_ERROR)
        return client.login_with_captcha(
            username,
            password,
            captcha_key,
            captcha_code,
            cancel_check=cancel_check,
        )

    def login_with_token(
        self,
        token: str,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        client = self._active_api_client()
        if client is None:
            raise JavdbApiError("官方接口未就绪", state=JavdbPageState.NETWORK_ERROR)
        return client.login_with_token(token, cancel_check=cancel_check)

    def startup(
        self,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        client = self._active_api_client()
        if client is None:
            return {}
        data = client.startup(cancel_check=cancel_check)
        if isinstance(data, Mapping):
            extract_official_mirrors_from_startup(data)
        return data if isinstance(data, dict) else {}

    def user_info(
        self,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> JavdbUserInfo:
        client = self._active_api_client()
        if self._has_api_token() and client is not None:
            try:
                return client.user_info(cancel_check=cancel_check)
            except JavdbApiError as exc:
                if not (_is_auth_fallback_error(exc) and self._has_web_session() and self._html_available()):
                    raise
        if not self._has_web_session():
            raise JavdbApiError("尚未登录官方账号", state=JavdbPageState.UNAUTHENTICATED)
        if not self._html_available():
            raise JavdbApiError("网络传输未就绪", state=JavdbPageState.NETWORK_ERROR)
        try:
            html_text, final_url = _fetch_site_html_tuple(
                self._transport,
                "/users/profile",
                session=self._session,
                allow_mirror_fallback=True,
                cancel_check=cancel_check,
            )
        except Exception as exc:
            raise _wrap_transport_error(exc) from None
        bad_state = _looks_like_login_page(html_text, final_url, requested_auth_page=True)
        if bad_state is not None:
            raise JavdbApiError("尚未登录或会话已过期，请重新登录", state=bad_state)
        cls = classify_html_response(200, final_url, html_text, requested_auth_page=True)
        label = _extract_profile_user_label(html_text, cls.account_hint) or _read_session_user_label(
            self._session
        )
        return JavdbUserInfo(
            username=label,
            email=label if "@" in label else "",
        )

    # ------------------------------------------------------------------ HTML cache & helpers
    def _ensure_open(self, cancel_check: Callable[[], bool] | None = None) -> None:
        with self._lock:
            if self._closed:
                raise JavdbApiError("客户端已关闭", state=JavdbPageState.NETWORK_ERROR)
        if callable(cancel_check) and cancel_check():
            raise JavdbApiError("已取消", state=JavdbPageState.NETWORK_ERROR)

    def _fetch_html_detail_bundle(
        self,
        clean_id: str,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, Any], str, str]:
        self._ensure_open(cancel_check)
        now = time.monotonic()
        with self._lock:
            cached = self._detail_cache.get(clean_id)
            if cached is not None and (now - cached[0]) <= _DETAIL_CACHE_TTL_S:
                self._detail_cache.move_to_end(clean_id)
                return dict(cached[1]), cached[2], cached[3]
            self._detail_cache.pop(clean_id, None)

        if not self._html_available():
            raise JavdbApiError("网络传输未就绪", state=JavdbPageState.NETWORK_ERROR)

        try:
            html_text, final_url = _fetch_site_html_tuple(
                self._transport,
                f"/v/{clean_id}",
                session=self._session,
                allow_mirror_fallback=True,
                cancel_check=cancel_check,
            )
        except Exception as exc:
            raise _wrap_transport_error(exc) from None

        if callable(cancel_check) and cancel_check():
            raise JavdbApiError("已取消", state=JavdbPageState.NETWORK_ERROR)

        bad_state = _looks_like_login_page(html_text, final_url, requested_auth_page=False)
        if bad_state is not None:
            raise JavdbApiError(state_label(bad_state), state=bad_state)

        payload = parse_detail_html_to_payload(html_text, movie_id=clean_id, base_url=final_url)
        with self._lock:
            self._detail_cache[clean_id] = (time.monotonic(), dict(payload), html_text, final_url)
            self._detail_cache.move_to_end(clean_id)
            while len(self._detail_cache) > _DETAIL_CACHE_MAX:
                self._detail_cache.popitem(last=False)
        return payload, html_text, final_url

    def _fetch_html_catalog_dict(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        requested_auth_page: bool = False,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        self._ensure_open(cancel_check)
        if not self._html_available():
            raise JavdbApiError("网络传输未就绪", state=JavdbPageState.NETWORK_ERROR)
        try:
            html_text, final_url = _fetch_site_html_tuple(
                self._transport,
                path,
                params=params,
                session=self._session,
                allow_mirror_fallback=True,
                cancel_check=cancel_check,
            )
        except Exception as exc:
            raise _wrap_transport_error(exc) from None

        if callable(cancel_check) and cancel_check():
            raise JavdbApiError("已取消", state=JavdbPageState.NETWORK_ERROR)

        if requested_auth_page:
            items = parse_user_list_html_to_items(html_text, base_url=final_url)
            _, has_next = _parse_cards_from_html(html_text, final_url=final_url)
        else:
            bad_state = _looks_like_login_page(html_text, final_url, requested_auth_page=False)
            if bad_state is not None:
                raise JavdbApiError(state_label(bad_state), state=bad_state)
            items, has_next = _parse_cards_from_html(html_text, final_url=final_url)
        return {
            "movies": items,
            "has_next_page": has_next,
            "source": "web_html",
        }

    # ------------------------------------------------------------------ catalog & search
    def latest_movies(
        self,
        *,
        page: int = 1,
        type: str = "all",
        filter_by: str = "all",
        sort_by: str = "update",
        limit: int = 48,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        self._ensure_open(cancel_check)
        client = self._active_api_client()
        if client is not None:
            try:
                return client.latest_movies(
                    page=page,
                    type=type,
                    filter_by=filter_by,
                    sort_by=sort_by,
                    limit=limit,
                    cancel_check=cancel_check,
                )
            except JavdbApiError as exc:
                if not (_is_auth_fallback_error(exc) and self._html_available()):
                    raise

        page_num = max(1, int(page or 1))
        params: dict[str, Any] = {}
        if str(type) == "0":
            path = "/censored"
        elif str(type) == "1":
            path = "/uncensored"
        elif str(filter_by) == "can_play":
            path = "/censored"
            params["f"] = "can_play"
        else:
            path = "/"
        if str(filter_by) == "can_play" and "f" not in params:
            params["f"] = "can_play"
        if page_num > 1:
            params["page"] = page_num
        return self._fetch_html_catalog_dict(
            path,
            params=params or None,
            requested_auth_page=False,
            cancel_check=cancel_check,
        )

    def rankings(
        self,
        *,
        type: str = "0",
        period: str = "daily",
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        self._ensure_open(cancel_check)
        client = self._active_api_client()
        if client is not None:
            try:
                return client.rankings(type=type, period=period, cancel_check=cancel_check)
            except JavdbApiError as exc:
                if not (_is_auth_fallback_error(exc) and self._html_available()):
                    raise

        rank_type = "uncensored" if str(type) == "1" else "censored"
        return self._fetch_html_catalog_dict(
            "/rankings/movies",
            params={"p": str(period or "daily"), "t": rank_type},
            requested_auth_page=False,
            cancel_check=cancel_check,
        )

    def search(
        self,
        keyword: str,
        *,
        page: int = 1,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        self._ensure_open(cancel_check)
        kw = _clean_text(keyword)
        page_num = max(1, int(page or 1))
        client = self._active_api_client()
        if self._has_api_token() and client is not None:
            try:
                return client.search(kw, page=page_num, cancel_check=cancel_check)
            except JavdbApiError as exc:
                if not (_is_auth_fallback_error(exc) and self._has_web_session() and self._html_available()):
                    raise

        params: dict[str, Any] = {"q": kw, "f": "all"}
        if page_num > 1:
            params["page"] = page_num
        return self._fetch_html_catalog_dict(
            "/search",
            params=params,
            requested_auth_page=False,
            cancel_check=cancel_check,
        )

    def review_movies(
        self,
        status: str,
        *,
        page: int = 1,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        self._ensure_open(cancel_check)
        norm_status = "watched" if str(status or "").strip().lower() == "watched" else "want_watch"
        page_num = max(1, int(page or 1))
        client = self._active_api_client()
        if self._has_api_token() and client is not None:
            try:
                return client.review_movies(norm_status, page=page_num, cancel_check=cancel_check)
            except JavdbApiError as exc:
                if not (_is_auth_fallback_error(exc) and self._has_web_session() and self._html_available()):
                    raise

        if not self._has_web_session():
            raise JavdbApiError(
                "尚未登录：请先登录官方账号或导入 Cookie",
                state=JavdbPageState.UNAUTHENTICATED,
            )

        path = "/users/watched_videos" if norm_status == "watched" else "/users/want_watch_videos"
        params = {"page": page_num} if page_num > 1 else None
        return self._fetch_html_catalog_dict(
            path,
            params=params,
            requested_auth_page=True,
            cancel_check=cancel_check,
        )

    def watched_movies(
        self,
        *,
        page: int = 1,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        return self.review_movies("watched", page=page, cancel_check=cancel_check)

    def want_movies(
        self,
        *,
        page: int = 1,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        return self.review_movies("want", page=page, cancel_check=cancel_check)

    def user_lists(
        self,
        status: str = "watched",
        *,
        page: int = 1,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        return self.review_movies(status, page=page, cancel_check=cancel_check)

    # ------------------------------------------------------------------ detail / magnets / reviews / play
    def movie_detail(
        self,
        movie_id: str,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        self._ensure_open(cancel_check)
        clean_id = _clean_movie_id(movie_id)
        client = self._active_api_client()
        if self._has_api_token() and client is not None:
            try:
                return client.movie_detail(clean_id, cancel_check=cancel_check)
            except JavdbApiError as exc:
                if not (_is_auth_fallback_error(exc) and self._has_web_session() and self._html_available()):
                    raise

        payload, _raw_html, _final_url = self._fetch_html_detail_bundle(
            clean_id,
            cancel_check=cancel_check,
        )
        return payload

    def movie_magnets(
        self,
        movie_id: str,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[JavdbMagnet, ...]:
        self._ensure_open(cancel_check)
        clean_id = _clean_movie_id(movie_id)
        client = self._active_api_client()
        if self._has_api_token() and client is not None:
            try:
                return client.movie_magnets(clean_id, cancel_check=cancel_check)
            except JavdbApiError as exc:
                if not (_is_auth_fallback_error(exc) and self._has_web_session() and self._html_available()):
                    raise

        payload, _raw_html, _final_url = self._fetch_html_detail_bundle(
            clean_id,
            cancel_check=cancel_check,
        )
        return tuple(magnet_records_to_magnets({"magnets": payload.get("magnets", [])}))

    def movie_reviews(
        self,
        movie_id: str,
        page: int = 1,
        limit: int = 20,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[JavdbReview, ...]:
        self._ensure_open(cancel_check)
        clean_id = _clean_movie_id(movie_id)
        client = self._active_api_client()
        if self._has_api_token() and client is not None:
            try:
                return client.movie_reviews(clean_id, page=page, limit=limit, cancel_check=cancel_check)
            except JavdbApiError as exc:
                if not (_is_auth_fallback_error(exc) and self._has_web_session() and self._html_available()):
                    raise

        if int(page or 1) > 1:
            return ()
        payload, _raw_html, _final_url = self._fetch_html_detail_bundle(
            clean_id,
            cancel_check=cancel_check,
        )
        reviews = review_records_to_reviews({"reviews": payload.get("reviews", [])})
        cap = max(1, min(int(limit or 20), 100))
        return tuple(reviews[:cap])

    def related_lists(
        self,
        movie_id: str,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[JavdbRelatedList, ...]:
        self._ensure_open(cancel_check)
        clean_id = _clean_movie_id(movie_id)
        client = self._active_api_client()
        if self._has_api_token() and client is not None:
            try:
                return client.related_lists(clean_id, cancel_check=cancel_check)
            except JavdbApiError as exc:
                if not (_is_auth_fallback_error(exc) and self._has_web_session() and self._html_available()):
                    raise

        payload, _raw_html, _final_url = self._fetch_html_detail_bundle(
            clean_id,
            cancel_check=cancel_check,
        )
        return tuple(related_list_records_to_related_lists({"lists": payload.get("related_lists", [])}))

    def play(
        self,
        movie_id: str,
        *,
        source_id: str = "1",
        episode: int = 1,
        resolution: str = "",
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        self._ensure_open(cancel_check)
        clean_id = _clean_movie_id(movie_id)
        client = self._active_api_client()
        if self._has_api_token() and client is not None:
            try:
                return client.play(
                    clean_id,
                    source_id=source_id,
                    episode=episode,
                    resolution=resolution,
                    cancel_check=cancel_check,
                )
            except JavdbApiError as exc:
                if not (_is_auth_fallback_error(exc) and self._has_web_session() and self._html_available()):
                    raise

        _payload, raw_html, final_url = self._fetch_html_detail_bundle(
            clean_id,
            cancel_check=cancel_check,
        )
        detail = parse_detail_streams_html(raw_html, status_code=200, final_url=final_url)
        full_cands = [c for c in detail.streams if c.kind == "full"]
        if full_cands:
            return {
                "streams": [
                    {
                        "url": c.url,
                        "resolution": c.quality,
                        "mime": c.mime,
                        "label": c.label,
                    }
                    for c in full_cands
                ],
                "source": "web_html",
            }
        if detail.state == JavdbPageState.PERMISSION_DENIED:
            raise JavdbApiError(
                "此内容需要 VIP 权限才能播放",
                state=JavdbPageState.PERMISSION_DENIED,
            )
        return {
            "streams": [],
            "has_preview_only": bool(detail.has_preview_only),
            "source": "web_html",
        }
