"""Pure-stdlib HTML classification, URL building, and catalog parsing for JavDB."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import html
from html.parser import HTMLParser
import ipaddress
import re
from typing import Any, NamedTuple
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from .cinema_models import CinemaItem, extract_year
from .javdb_models import (
    AUTH_REQUIRED_CATEGORIES,
    CATEGORY_PATHS,
    HOME_URL,
    SITE_HOSTS,
    JavdbCatalogResult,
    JavdbPageState,
    is_official_site_host,
    state_label,
)

__all__ = [
    "JavdbHtmlClassification",
    "build_catalog_url",
    "classify_html_response",
    "fetch_catalog_page",
    "parse_catalog_html",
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

_SCRIPT_STYLE_RE: re.Pattern[str] = re.compile(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", re.I | re.S)
_TAG_RE: re.Pattern[str] = re.compile(r"<[^>]+>")
_TITLE_TAG_RE: re.Pattern[str] = re.compile(r"<title\b[^>]*>(.*?)</title>", re.I | re.S)
_WS_RE: re.Pattern[str] = re.compile(r"\s+")
_CTRL_CHARS_RE: re.Pattern[str] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200d\ufeff]+")
_FORBIDDEN_URL_CHAR_RE: re.Pattern[str] = re.compile(r"[\x00-\x20\x7f\\]")
_JS_SCHEME_RE: re.Pattern[str] = re.compile(r"^\s*javascript:", re.I)

_REGION_BLOCK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"access\s+to\s+this\s+site\s+is\s+prohibited\s+in\s+the\s+country\s+where\s+your\s+internet\s+is\s+located",
        re.I,
    ),
    re.compile(
        r"(?:由於版權限制|由于版权限制).{0,80}(?:禁止|限制).{0,80}(?:國家|国家|地區|地区)",
        re.S,
    ),
    re.compile(
        r"(?:禁止|不向).{0,32}(?:您所在的國家|您所在的国家|你的網路所在國家|你的网络所在国家|當前地區|当前地区)",
        re.S,
    ),
)

_CHALLENGE_RAW_RE: re.Pattern[str] = re.compile(r"(?:cf-turnstile|challenges\.cloudflare\.com)", re.I)
_CHALLENGE_TEXT_RE: re.Pattern[str] = re.compile(
    r"(?:checking if the site connection is secure"
    r"|checking your browser"
    r"|verify you are human"
    r"|attention required!\s*\|\s*cloudflare)",
    re.I,
)
_JUST_A_MOMENT_RE: re.Pattern[str] = re.compile(r"just a moment", re.I)

_AGE_GATE_PATH_RE: re.Pattern[str] = re.compile(r"^/over18(?:/|$)", re.I)
_AGE_GATE_OVER18_RE: re.Pattern[str] = re.compile(r"over18", re.I)
_AGE_GATE_ACTIVE_MODAL_RE: re.Pattern[str] = re.compile(
    r"""class\s*=\s*["'][^"']*(?:\bover18-modal\b[^"']*\bis-active\b|\bis-active\b[^"']*\bover18-modal\b)""",
    re.I,
)
_AGE_GATE_MARKER_RE: re.Pattern[str] = re.compile(
    r"""(?:年滿18|年满18|18歲|18岁|are you over 18|over18-modal|(?:href|action)\s*=\s*["']/over18)""",
    re.I,
)

_LOGIN_PATH_RE: re.Pattern[str] = re.compile(r"^/(?:login|user_sessions|users/sign_in)(?:/|$)", re.I)
_PROFILE_PATH_RE: re.Pattern[str] = re.compile(r"^/users/profile(?:/|$)", re.I)
_LOGOUT_PATH_RE: re.Pattern[str] = re.compile(r"^/(?:users/sign_out|logout)(?:/|$)", re.I)
_USER_SESSIONS_PATH_RE: re.Pattern[str] = re.compile(r"^/user_sessions(?:/|$)", re.I)

_MOVIE_LIST_RE: re.Pattern[str] = re.compile(
    r"""class\s*=\s*["'][^"']*\b(?:movie-list|video-list|user-videos|watched-videos|want-watch-videos)\b""",
    re.I,
)
_VIDEO_HREF_RE: re.Pattern[str] = re.compile(
    r"""href\s*=\s*["'](?:https://(?:www\.)?javdb\d{0,4}\.com)?/v/[A-Za-z0-9]+""",
    re.I,
)
_VIDEO_PATH_RE: re.Pattern[str] = re.compile(r"^/v/([A-Za-z0-9]+)/?$")
_SCORE_RE: re.Pattern[str] = re.compile(
    r"(?<![\d.])(\d(?:\.\d{1,2})?|10(?:\.0{1,2})?)\s*分(?!钟|鐘)(?:[^\d]{0,16}(\d[\d,]*)\s*人)?"
)
_CODE_TOKEN_RE: re.Pattern[str] = re.compile(
    r"^(?=[A-Z0-9_-]*\d)[A-Z0-9]{2,12}(?:[-_][A-Z0-9]{2,10})+$",
    re.I,
)
_LEADING_CODE_RE: re.Pattern[str] = re.compile(
    r"^(?=[A-Z0-9_-]*\d)([A-Z0-9]{2,12}(?:[-_][A-Z0-9]{2,10})+)(?:\s+|$)",
    re.I,
)
_RELEASE_DATE_RE: re.Pattern[str] = re.compile(r"\b((?:19|20)\d{2}[-/.]\d{1,2}[-/.]\d{1,2})\b")
_DURATION_RE: re.Pattern[str] = re.compile(
    r"(?<!\d)(\d{1,3}\s*(?:分鐘|分钟|mins?|minutes?))(?![A-Za-z\d])",
    re.I,
)
_PAGE_INT_RE: re.Pattern[str] = re.compile(r"^[1-9]\d*$")

_GENERIC_ACCOUNT_LABELS: frozenset[str] = frozenset(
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
    }
)

_LOCAL_HOST_SUFFIXES: tuple[str, ...] = (".localhost", ".local", ".internal", ".lan")
_NAT64_IPV6_NET = ipaddress.IPv6Network("64:ff9b::/96")
_HOME_SPLIT = urlsplit(HOME_URL)

_IGNORED_TAGS: frozenset[str] = frozenset({"script", "style"})
_AUTH_RELEVANT_TAGS: frozenset[str] = frozenset({"a", "span", "div", "form", "input"})
_USERNAME_CLASSES: frozenset[str] = frozenset({"username", "user-name", "account-name"})
_DISABLED_CLASSES: frozenset[str] = frozenset({"disabled", "is-disabled"})
_CURRENT_PAGE_CLASSES: frozenset[str] = frozenset({"is-current", "active", "current"})
_ACTOR_CLASSES: frozenset[str] = frozenset({"actor", "actors", "performer", "performers"})
_CODE_CLASSES: frozenset[str] = frozenset({"uid", "code", "video-code", "video-uid"})
_DURATION_CLASSES: frozenset[str] = frozenset({"duration", "video-duration", "runtime"})
_DATE_CLASSES: frozenset[str] = frozenset({"date", "release-date", "publish-date"})
_ACTOR_DELIMITERS: frozenset[str] = frozenset({",", "、", "/", "·", ";", "|"})
_POSTER_ATTRS: tuple[str, ...] = ("data-original", "data-src", "src")
_CATALOG_LIST_CLASSES: frozenset[str] = frozenset(
    {"movie-list", "video-list", "user-videos", "watched-videos", "want-watch-videos"}
)


class JavdbHtmlClassification(NamedTuple):
    """Result of classifying a JavDB HTTP/HTML response."""

    state: JavdbPageState
    authenticated: bool = False
    account_hint: str = ""

    @property
    def message(self) -> str:
        return state_label(self.state)


def _clean_text(text: str, *, max_len: int = 0) -> str:
    """Decode HTML entities, strip control chars, collapse whitespace, and optionally cap length."""
    if not text:
        return ""
    decoded = html.unescape(str(text))
    cleaned = _CTRL_CHARS_RE.sub("", decoded)
    out = _WS_RE.sub(" ", cleaned).strip()
    if max_len > 0 and len(out) > max_len:
        return out[:max_len].strip()
    return out


def _sanitize_account_hint(text: str) -> str:
    hint = _clean_text(text, max_len=80)
    if not hint:
        return ""
    if hint.lower() in _GENERIC_ACCOUNT_LABELS:
        return ""
    return hint


def _extract_plain_text(html_text: str) -> str:
    no_scripts = _SCRIPT_STYLE_RE.sub(" ", html_text)
    stripped = _TAG_RE.sub(" ", no_scripts)
    return _clean_text(stripped)


def _extract_title_text(html_text: str) -> str:
    m = _TITLE_TAG_RE.search(html_text)
    if not m:
        return ""
    return _clean_text(_TAG_RE.sub(" ", m.group(1)))


def _safe_urlsplit(url: str):
    try:
        return urlsplit(url)
    except ValueError:
        return None


def _safe_port(sp) -> tuple[bool, int | None]:
    try:
        return True, sp.port
    except ValueError:
        return False, None


def _has_forbidden_url_chars(url: str) -> bool:
    return not url or len(url) > 4096 or bool(_FORBIDDEN_URL_CHAR_RE.search(url))


def _resolve_site_origin_or_empty(url: str) -> str:
    """Return canonical ``https://<host>`` when *url* targets an official site host over HTTPS:443."""
    raw = str(url or "").strip()
    if not raw or _has_forbidden_url_chars(raw):
        return ""
    sp = _safe_urlsplit(raw)
    if sp is None or sp.scheme.lower() != "https":
        return ""
    host = (sp.hostname or "").lower()
    if not host or not is_official_site_host(host):
        return ""
    if sp.username is not None or sp.password is not None:
        return ""
    port_ok, port = _safe_port(sp)
    if not port_ok or (port is not None and port != 443):
        return ""
    return f"https://{host}"


def _resolve_site_origin(url: str) -> str:
    """Return canonical ``https://<host>`` for official mirrors, falling back to ``HOME_URL`` origin."""
    return _resolve_site_origin_or_empty(url) or f"{_HOME_SPLIT.scheme}://{_HOME_SPLIT.netloc}"


def _normalize_site_path(href: str) -> str:
    """Return normalized site-local path for relative or official-site HTTPS hrefs."""
    raw = str(href or "").strip()
    if not raw or _has_forbidden_url_chars(raw):
        return ""
    sp = _safe_urlsplit(raw)
    if sp is None:
        return ""
    if not sp.scheme and not sp.netloc:
        return sp.path or ""
    if sp.scheme.lower() != "https":
        return ""
    host = (sp.hostname or "").lower()
    if not is_official_site_host(host):
        return ""
    if sp.username is not None or sp.password is not None:
        return ""
    port_ok, port = _safe_port(sp)
    if not port_ok or (port is not None and port != 443):
        return ""
    return sp.path or ""


def _extract_same_site_video_id(href: str) -> str:
    """Accept only relative /v/<id> or official-site HTTPS:443 /v/<id> links."""
    path = _normalize_site_path(href)
    if not path:
        return ""
    m = _VIDEO_PATH_RE.fullmatch(path)
    return m.group(1) if m else ""


def _extract_canonical_code(raw_code: str, cleaned_title: str) -> str:
    """Extract a canonical uppercase release code (excluding ISO dates and generic labels)."""
    cleaned_code = _clean_text(raw_code)
    if (
        cleaned_code
        and _CODE_TOKEN_RE.fullmatch(cleaned_code)
        and not _RELEASE_DATE_RE.fullmatch(cleaned_code)
    ):
        return cleaned_code.upper()
    if cleaned_title:
        m = _LEADING_CODE_RE.match(cleaned_title)
        if m:
            candidate = m.group(1)
            if not _RELEASE_DATE_RE.fullmatch(candidate):
                return candidate.upper()
    return ""


def _extract_page_number(url: str) -> int | None:
    """Return positive `page` query integer, 0 if explicitly invalid, or None if absent."""
    raw = html.unescape(str(url or "")).strip()
    if not raw or _has_forbidden_url_chars(raw):
        return None
    sp = _safe_urlsplit(raw)
    if sp is None or not sp.query:
        return None
    found: int | None = None
    for key, val in parse_qsl(sp.query, keep_blank_values=True):
        if key.lower() == "page":
            clean_val = val.strip()
            if _PAGE_INT_RE.fullmatch(clean_val):
                found = int(clean_val)
            else:
                return 0
    return found


def _normalize_pagination_href(href: str) -> tuple[str, str] | None:
    """Validate a pagination href as relative or official-site HTTPS:443, returning (path, query)."""
    raw = html.unescape(str(href or "")).strip()
    if not raw or raw.startswith("#") or _JS_SCHEME_RE.match(raw) or _has_forbidden_url_chars(raw):
        return None
    sp = _safe_urlsplit(raw)
    if sp is None:
        return None
    if not sp.scheme and not sp.netloc:
        if not sp.path and not sp.query:
            return None
        return (sp.path, sp.query)
    if sp.scheme.lower() != "https":
        return None
    host = (sp.hostname or "").lower()
    if not is_official_site_host(host):
        return None
    if sp.username is not None or sp.password is not None:
        return None
    port_ok, port = _safe_port(sp)
    if not port_ok or (port is not None and port != 443):
        return None
    return (sp.path or "/", sp.query)


def _is_public_ip_literal(host: str) -> bool | None:
    """Return True/False if host is an IP literal, or None if host is a domain name."""
    try:
        ip_obj = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            return ip_obj.ipv4_mapped.is_global
        if ip_obj.sixtofour is not None or ip_obj.teredo is not None:
            return False
        if ip_obj in _NAT64_IPV6_NET:
            return False
    return bool(ip_obj.is_global)


def _normalize_poster_url(raw_url: str, *, base_url: str = "") -> str:
    """Normalize protocol-relative or official-mirror relative poster URLs into safe HTTPS:443 URLs."""
    u = str(raw_url or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        u = f"https:{u}"
    elif u.startswith("/") and base_url:
        low_u = u.lower()
        if "placeholder" in low_u or low_u.startswith("/assets/"):
            return ""
        origin = _resolve_site_origin_or_empty(base_url)
        if not origin:
            return ""
        u = urljoin(origin + "/", u)
    if _has_forbidden_url_chars(u):
        return ""
    sp = _safe_urlsplit(u)
    if sp is None:
        return ""
    if sp.scheme.lower() != "https":
        return ""
    host = (sp.hostname or "").lower()
    if not host or "%" in host:
        return ""
    if host == "localhost" or host.endswith(_LOCAL_HOST_SUFFIXES):
        return ""
    if sp.username is not None or sp.password is not None:
        return ""
    port_ok, port = _safe_port(sp)
    if not port_ok or (port is not None and port != 443):
        return ""
    ip_public = _is_public_ip_literal(host)
    if ip_public is False:
        return ""
    return u


def _format_score_text(raw_score: str) -> str:
    cleaned = _clean_text(raw_score)
    if not cleaned:
        return ""
    m = _SCORE_RE.search(cleaned)
    if m:
        score = m.group(1)
        count = m.group(2)
        if count:
            return f"★ {score}分 · {count}人"
        return f"★ {score}分"
    return cleaned


def _pop_stack(stack: list[str], tag: str) -> None:
    """Pop stack back to nearest matching tag while ignoring stray unmatched closing tags."""
    for idx in range(len(stack) - 1, -1, -1):
        if stack[idx] == tag:
            del stack[idx:]
            return


class _AuthAndFormParser(HTMLParser):
    """Stdlib HTML parser that detects auth nav markers, account hint, and login forms."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.authenticated: bool = False
        self.has_login_form: bool = False
        self._profile_hints: list[str] = []
        self._fallback_hints: list[str] = []
        self._stack: list[str] = []
        self._ignored_depth: int | None = None
        self._profile_a_depth: int | None = None
        self._profile_a_parts: list[str] = []
        self._profile_a_title: str = ""
        self._username_depth: int | None = None
        self._username_parts: list[str] = []
        self._form_depth: int | None = None
        self._form_is_sessions: bool = False
        self._form_is_delete: bool = False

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

        if tag_l == "br":
            if self._profile_a_depth is not None:
                self._profile_a_parts.append(" ")
            if self._username_depth is not None:
                self._username_parts.append(" ")
            return

        if tag_l not in _AUTH_RELEVANT_TAGS or not attrs:
            return

        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if tag_l == "a":
            href_path = _normalize_site_path(attr_map.get("href", ""))
            if not href_path:
                return
            data_method = attr_map.get("data-method", "").strip().lower()
            if _PROFILE_PATH_RE.match(href_path):
                self.authenticated = True
                if self._profile_a_depth is None and not is_void:
                    self._profile_a_depth = depth
                    self._profile_a_parts = []
                    self._profile_a_title = attr_map.get("title", "")
            elif _LOGOUT_PATH_RE.match(href_path) or (
                _USER_SESSIONS_PATH_RE.match(href_path) and data_method == "delete"
            ):
                self.authenticated = True

        elif tag_l in ("span", "div"):
            raw_cls = attr_map.get("class", "")
            if raw_cls and (set(raw_cls.lower().split()) & _USERNAME_CLASSES):
                if self._username_depth is None and not is_void:
                    self._username_depth = depth
                    self._username_parts = []

        elif tag_l == "form":
            action_path = _normalize_site_path(attr_map.get("action", ""))
            if action_path and _LOGIN_PATH_RE.match(action_path):
                self._form_depth = depth
                self._form_is_sessions = True
                self._form_is_delete = attr_map.get("method", "").strip().lower() == "delete"

        elif tag_l == "input" and self._form_depth is not None and self._form_is_sessions:
            if (
                attr_map.get("name", "").strip().lower() == "_method"
                and attr_map.get("value", "").strip().lower() == "delete"
            ):
                self._form_is_delete = True

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in _VOID_TAGS:
            return
        _pop_stack(self._stack, tag_l)
        depth = len(self._stack)

        if self._ignored_depth is not None and depth < self._ignored_depth:
            self._ignored_depth = None

        if self._profile_a_depth is not None and depth < self._profile_a_depth:
            hint = _sanitize_account_hint("".join(self._profile_a_parts))
            if not hint:
                hint = _sanitize_account_hint(self._profile_a_title)
            if hint:
                self._profile_hints.append(hint)
            self._profile_a_depth = None
            self._profile_a_parts = []
            self._profile_a_title = ""

        if self._username_depth is not None and depth < self._username_depth:
            hint = _sanitize_account_hint("".join(self._username_parts))
            if hint:
                self._fallback_hints.append(hint)
            self._username_depth = None
            self._username_parts = []

        if self._form_depth is not None and depth < self._form_depth:
            self._finalize_form()

    def handle_data(self, data: str) -> None:
        if self._ignored_depth is not None or not data:
            return
        if self._profile_a_depth is not None:
            self._profile_a_parts.append(data)
        if self._username_depth is not None:
            self._username_parts.append(data)

    def _finalize_form(self) -> None:
        if self._form_is_sessions:
            if self._form_is_delete:
                self.authenticated = True
            else:
                self.has_login_form = True
        self._form_depth = None
        self._form_is_sessions = False
        self._form_is_delete = False

    def finalize(self) -> tuple[bool, str, bool]:
        if self._profile_a_depth is not None:
            hint = _sanitize_account_hint("".join(self._profile_a_parts)) or _sanitize_account_hint(
                self._profile_a_title
            )
            if hint:
                self._profile_hints.append(hint)
            self._profile_a_depth = None
        if self._username_depth is not None:
            hint = _sanitize_account_hint("".join(self._username_parts))
            if hint:
                self._fallback_hints.append(hint)
            self._username_depth = None
        if self._form_depth is not None:
            self._finalize_form()

        account_hint = ""
        if self._profile_hints:
            account_hint = self._profile_hints[0]
        elif self.authenticated and self._fallback_hints:
            account_hint = self._fallback_hints[0]
        return self.authenticated, account_hint, self.has_login_form


@dataclass
class _RawCatalogCard:
    href: str = ""
    href_from_box: bool = False
    link_title: str = ""
    poster_url: str = ""
    title_parts: list[str] = field(default_factory=list)
    code_parts: list[str] = field(default_factory=list)
    score_parts: list[str] = field(default_factory=list)
    meta_parts: list[str] = field(default_factory=list)
    actor_parts: list[str] = field(default_factory=list)
    duration_parts: list[str] = field(default_factory=list)
    date_parts: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)


class _CatalogParser(HTMLParser):
    """Stdlib HTML parser extracting .movie-list cards and pagination from JavDB HTML."""

    def __init__(
        self,
        *,
        current_page: int = 1,
        current_target: tuple[str, str] = ("", ""),
        base_url: str = "",
        allow_unwrapped_cards: bool = False,
    ) -> None:
        super().__init__(convert_charrefs=True)
        self.cards: list[_RawCatalogCard] = []
        self.has_next_page: bool = False
        self._current_page: int = max(1, int(current_page or 1))
        self._current_target: tuple[str, str] = current_target
        self._base_url: str = str(base_url or "")
        self._allow_unwrapped_cards: bool = bool(allow_unwrapped_cards)
        self._stack: list[str] = []
        self._ignored_depth: int | None = None
        self._movie_list_depth: int | None = None
        self._card_depth: int | None = None
        self._card: _RawCatalogCard | None = None
        self._title_depth: int | None = None
        self._code_depth: int | None = None
        self._score_depth: int | None = None
        self._meta_depth: int | None = None
        self._actor_depth: int | None = None
        self._duration_depth: int | None = None
        self._date_depth: int | None = None
        self._tag_depth: int | None = None
        self._tag_parts: list[str] = []
        self._pagination_depth: int | None = None
        self._disabled_pagination_item_depth: int | None = None
        self._active_page_depth: int | None = None
        self._active_page_parts: list[str] = []
        self._detected_current_page: int = 0
        self._explicit_next_hrefs: list[str] = []
        self._explicit_next_disabled: bool = False
        self._numbered_pages: list[int] = []

    @staticmethod
    def _is_element_disabled(attr_map: dict[str, str], classes: set[str]) -> bool:
        return (
            "disabled" in attr_map
            or bool(classes & _DISABLED_CLASSES)
            or attr_map.get("aria-disabled", "").strip().lower() == "true"
        )

    @staticmethod
    def _is_current_page_marker(attr_map: dict[str, str], classes: set[str]) -> bool:
        return (
            bool(classes & _CURRENT_PAGE_CLASSES)
            or attr_map.get("aria-current", "").strip().lower() == "page"
        )

    def _check_pagination_link(
        self,
        tag_l: str,
        attr_map: dict[str, str],
        classes: set[str],
    ) -> None:
        raw_rel = attr_map.get("rel", "")
        rel_tokens = set(raw_rel.lower().split()) if raw_rel else set()
        is_next = ("next" in rel_tokens) or (tag_l == "a" and "pagination-next" in classes)
        is_disabled = (
            self._disabled_pagination_item_depth is not None
            or self._is_element_disabled(attr_map, classes)
        )
        href = attr_map.get("href", "").strip()

        if is_next:
            if is_disabled:
                self._explicit_next_disabled = True
                return
            if _normalize_pagination_href(href) is not None:
                self._explicit_next_hrefs.append(href)
            return

        if tag_l == "a" and self._pagination_depth is not None and not is_disabled:
            if (
                self._active_page_depth is not None
                or self._is_current_page_marker(attr_map, classes)
                or "pagination-previous" in classes
                or "prev" in rel_tokens
            ):
                if self._active_page_depth is not None:
                    page_from_href = _extract_page_number(href)
                    if page_from_href and page_from_href > 0:
                        self._detected_current_page = max(self._detected_current_page, page_from_href)
                return
            if _normalize_pagination_href(href) is not None:
                page_num = _extract_page_number(href)
                if page_num and page_num > 0:
                    self._numbered_pages.append(page_num)

    def _append_break_space(self) -> None:
        if self._card is None:
            return
        if self._title_depth is not None:
            self._card.title_parts.append(" ")
        if self._code_depth is not None:
            self._card.code_parts.append(" ")
        if self._score_depth is not None:
            self._card.score_parts.append(" ")
        if self._meta_depth is not None:
            self._card.meta_parts.append(" ")
        if self._actor_depth is not None:
            self._card.actor_parts.append(" ")
        if self._duration_depth is not None:
            self._card.duration_parts.append(" ")
        if self._date_depth is not None:
            self._card.date_parts.append(" ")
        if self._tag_depth is not None:
            self._tag_parts.append(" ")

    def _maybe_append_actor_separator(self) -> None:
        if self._card is None or not self._card.actor_parts:
            return
        for part in reversed(self._card.actor_parts):
            stripped = part.strip()
            if stripped:
                if stripped[-1] not in _ACTOR_DELIMITERS:
                    self._card.actor_parts.append(", ")
                return

    def _finish_card(self) -> None:
        if self._tag_depth is not None:
            tag_text = _clean_text("".join(self._tag_parts))
            if tag_text and self._card is not None:
                self._card.tags.append(tag_text)
            self._tag_depth = None
            self._tag_parts = []
        if self._card is not None:
            self.cards.append(self._card)
        self._card = None
        self._card_depth = None
        self._title_depth = None
        self._code_depth = None
        self._score_depth = None
        self._meta_depth = None
        self._actor_depth = None
        self._duration_depth = None
        self._date_depth = None

    def _flush_active_page(self) -> None:
        active_txt = _clean_text("".join(self._active_page_parts))
        if _PAGE_INT_RE.fullmatch(active_txt):
            self._detected_current_page = max(self._detected_current_page, int(active_txt))
        self._active_page_depth = None
        self._active_page_parts = []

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

        if tag_l == "br":
            self._append_break_space()
            return

        attr_map = {k.lower(): (v or "") for k, v in attrs} if attrs else {}
        raw_cls = attr_map.get("class", "")
        classes = set(raw_cls.lower().split()) if raw_cls else set()

        if self._pagination_depth is None and not is_void and (
            "pagination" in classes or "pagination-list" in classes
        ):
            self._pagination_depth = depth

        if self._pagination_depth is not None:
            if (
                self._disabled_pagination_item_depth is None
                and not is_void
                and tag_l not in ("a", "link")
                and self._is_element_disabled(attr_map, classes)
            ):
                self._disabled_pagination_item_depth = depth
            if self._is_current_page_marker(attr_map, classes):
                page_from_href = _extract_page_number(attr_map.get("href", ""))
                if page_from_href and page_from_href > 0:
                    self._detected_current_page = max(self._detected_current_page, page_from_href)
                if not is_void and self._active_page_depth is None:
                    self._active_page_depth = depth
                    self._active_page_parts = []

        if tag_l in ("a", "link"):
            self._check_pagination_link(tag_l, attr_map, classes)

        if self._movie_list_depth is None and not self._allow_unwrapped_cards:
            if (classes & _CATALOG_LIST_CLASSES) and not is_void:
                self._movie_list_depth = depth
            return

        if self._card is None:
            if "item" in classes and not is_void:
                self._card = _RawCatalogCard()
                self._card_depth = depth
                return
            if tag_l == "a" and "box" in classes and not is_void:
                self._card = _RawCatalogCard(
                    href=attr_map.get("href", ""),
                    href_from_box=True,
                    link_title=attr_map.get("title", ""),
                )
                self._card_depth = depth
                return
            return

        if tag_l == "a":
            href = attr_map.get("href", "")
            is_box = "box" in classes
            if href and (
                not self._card.href
                or (is_box and not self._card.href_from_box)
                or (
                    not self._card.href_from_box
                    and not _extract_same_site_video_id(self._card.href)
                    and bool(_extract_same_site_video_id(href))
                )
            ):
                self._card.href = href
                self._card.href_from_box = is_box
                self._card.link_title = attr_map.get("title", "")
        elif tag_l == "img" and not self._card.poster_url:
            for attr_name in _POSTER_ATTRS:
                norm = _normalize_poster_url(attr_map.get(attr_name, ""), base_url=self._base_url)
                if norm:
                    self._card.poster_url = norm
                    break
            return

        if is_void:
            return

        if self._actor_depth is not None and tag_l in ("a", "li"):
            self._maybe_append_actor_separator()

        if tag_l == "strong" and self._title_depth is not None:
            if self._card.title_parts and not self._card.title_parts[-1].endswith(" "):
                self._card.title_parts.append(" ")
            if self._code_depth is None and not self._card.code_parts:
                self._code_depth = depth
            return

        if "video-title" in classes and self._title_depth is None:
            self._title_depth = depth
        elif (classes & _CODE_CLASSES) and self._code_depth is None and not self._card.code_parts:
            self._code_depth = depth
        elif "score" in classes and self._score_depth is None:
            self._score_depth = depth
        elif "meta" in classes and self._meta_depth is None:
            self._meta_depth = depth
        elif (classes & _ACTOR_CLASSES) and self._actor_depth is None:
            self._actor_depth = depth
        elif (classes & _DURATION_CLASSES) and self._duration_depth is None:
            self._duration_depth = depth
        elif (classes & _DATE_CLASSES) and self._date_depth is None:
            self._date_depth = depth
        elif "tag" in classes and self._tag_depth is None:
            self._tag_depth = depth
            self._tag_parts = []

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in _VOID_TAGS:
            return

        if tag_l == "strong" and self._title_depth is not None and self._card is not None:
            self._card.title_parts.append(" ")
        elif tag_l in ("div", "p", "li"):
            self._append_break_space()

        _pop_stack(self._stack, tag_l)
        depth = len(self._stack)

        if self._ignored_depth is not None and depth < self._ignored_depth:
            self._ignored_depth = None

        if self._active_page_depth is not None and depth < self._active_page_depth:
            self._flush_active_page()
        if self._disabled_pagination_item_depth is not None and depth < self._disabled_pagination_item_depth:
            self._disabled_pagination_item_depth = None
        if self._pagination_depth is not None and depth < self._pagination_depth:
            self._pagination_depth = None

        if self._tag_depth is not None and depth < self._tag_depth:
            tag_text = _clean_text("".join(self._tag_parts))
            if tag_text and self._card is not None:
                self._card.tags.append(tag_text)
            self._tag_depth = None
            self._tag_parts = []

        if self._title_depth is not None and depth < self._title_depth:
            self._title_depth = None
        if self._code_depth is not None and depth < self._code_depth:
            self._code_depth = None
        if self._score_depth is not None and depth < self._score_depth:
            self._score_depth = None
        if self._meta_depth is not None and depth < self._meta_depth:
            self._meta_depth = None
        if self._actor_depth is not None and depth < self._actor_depth:
            self._actor_depth = None
        if self._duration_depth is not None and depth < self._duration_depth:
            self._duration_depth = None
        if self._date_depth is not None and depth < self._date_depth:
            self._date_depth = None

        if self._card_depth is not None and depth < self._card_depth:
            self._finish_card()

        if self._movie_list_depth is not None and depth < self._movie_list_depth:
            self._movie_list_depth = None

    def handle_data(self, data: str) -> None:
        if self._ignored_depth is not None or not data:
            return
        if self._active_page_depth is not None:
            self._active_page_parts.append(data)
        if self._card is None:
            return
        if self._title_depth is not None:
            self._card.title_parts.append(data)
        if self._code_depth is not None:
            self._card.code_parts.append(data)
        if self._score_depth is not None:
            self._card.score_parts.append(data)
        if self._meta_depth is not None:
            self._card.meta_parts.append(data)
        if self._actor_depth is not None:
            self._card.actor_parts.append(data)
        if self._duration_depth is not None:
            self._card.duration_parts.append(data)
        if self._date_depth is not None:
            self._card.date_parts.append(data)
        if self._tag_depth is not None:
            self._tag_parts.append(data)

    def _resolve_has_next_page(self) -> bool:
        effective_current = max(self._current_page, self._detected_current_page)
        for href in self._explicit_next_hrefs:
            target = _normalize_pagination_href(href)
            if target is None:
                continue
            target_page = _extract_page_number(href)
            if target_page is not None:
                if target_page > effective_current:
                    return True
                continue
            resolved = (target[0] or self._current_target[0], target[1])
            if resolved != self._current_target:
                return True

        if not self._explicit_next_disabled:
            for page_num in self._numbered_pages:
                if page_num > effective_current:
                    return True
        return False

    def finalize(self) -> None:
        if self._active_page_depth is not None:
            self._flush_active_page()
        if self._card is not None:
            self._finish_card()
        self.has_next_page = self._resolve_has_next_page()


def build_catalog_url(
    category_id: str = "home",
    *,
    keyword: str = "",
    page: int = 1,
    base_url: str = "",
) -> str:
    """Build a canonical official-site (or official-mirror) JavDB catalog or search URL."""
    try:
        page_num = max(1, int(page or 1))
    except (TypeError, ValueError):
        page_num = 1

    origin = _resolve_site_origin(base_url) if base_url else f"{_HOME_SPLIT.scheme}://{_HOME_SPLIT.netloc}"
    origin_sp = urlsplit(origin)

    kw = _WS_RE.sub(" ", str(keyword or "")).strip()
    if kw:
        params: list[tuple[str, str]] = [("q", kw), ("f", "all")]
        if page_num > 1:
            params.append(("page", str(page_num)))
        return urlunsplit((origin_sp.scheme, origin_sp.netloc, "/search", urlencode(params), ""))

    cat_key = str(category_id or "").strip().lower()
    rel_path = CATEGORY_PATHS.get(cat_key, CATEGORY_PATHS["home"])
    joined = urljoin(origin + "/", rel_path)
    sp = urlsplit(joined)
    query_pairs = [(k, v) for k, v in parse_qsl(sp.query, keep_blank_values=True) if k != "page"]
    if page_num > 1:
        query_pairs.append(("page", str(page_num)))
    return urlunsplit((sp.scheme, sp.netloc, sp.path or "/", urlencode(query_pairs), ""))


def classify_html_response(
    status_code: int,
    final_url: str,
    html_text: str,
    *,
    requested_auth_page: bool = False,
) -> JavdbHtmlClassification:
    """Classify a JavDB HTTP/HTML response using strict precedence rules."""
    try:
        code = int(status_code)
    except (TypeError, ValueError):
        code = 0

    # 1a. Fast-path HTTP 451 regional copyright restriction before scanning HTML.
    if code == 451:
        return JavdbHtmlClassification(JavdbPageState.REGION_BLOCKED, False, "")

    raw_html = str(html_text or "")
    plain_text = _extract_plain_text(raw_html) if raw_html else ""

    # 1b. Regional copyright restriction on any status incl. HTTP 200,
    # checked BEFORE Cloudflare challenge markers (and never confused by passive jsd/main.js).
    if plain_text and any(pat.search(plain_text) for pat in _REGION_BLOCK_PATTERNS):
        return JavdbHtmlClassification(JavdbPageState.REGION_BLOCKED, False, "")

    has_movie_cards_cached: bool | None = None

    def _has_movie_cards() -> bool:
        nonlocal has_movie_cards_cached
        if has_movie_cards_cached is None:
            has_movie_cards_cached = bool(
                raw_html and _MOVIE_LIST_RE.search(raw_html) and _VIDEO_HREF_RE.search(raw_html)
            )
        return has_movie_cards_cached

    # 2. Active human challenge (Turnstile / Cloudflare interstitial on any status code).
    if raw_html and (
        _CHALLENGE_RAW_RE.search(raw_html)
        or (plain_text and _CHALLENGE_TEXT_RE.search(plain_text))
        or _JUST_A_MOMENT_RE.search(_extract_title_text(raw_html))
        or (plain_text and _JUST_A_MOMENT_RE.search(plain_text) and not _has_movie_cards())
    ):
        return JavdbHtmlClassification(JavdbPageState.HUMAN_CHALLENGE_REQUIRED, False, "")

    # 3. HTTP 401
    if code == 401:
        state = JavdbPageState.SESSION_EXPIRED if requested_auth_page else JavdbPageState.UNAUTHENTICATED
        return JavdbHtmlClassification(state, False, "")

    # 4. HTTP 403
    if code == 403:
        return JavdbHtmlClassification(JavdbPageState.PERMISSION_DENIED, False, "")

    # 5. Transport/server errors
    if code <= 0 or code >= 500 or code in (408, 429):
        return JavdbHtmlClassification(JavdbPageState.NETWORK_ERROR, False, "")
    if code in (404, 410):
        return JavdbHtmlClassification(JavdbPageState.NO_ONLINE_SOURCE, False, "")
    if code >= 400:
        return JavdbHtmlClassification(JavdbPageState.NETWORK_ERROR, False, "")

    sp = _safe_urlsplit(str(final_url or "").strip())
    url_path = sp.path if sp is not None else ""

    # 6. Over-18 age gate modal / form
    is_age_gate_url = bool(_AGE_GATE_PATH_RE.match(url_path))
    has_active_over18_modal = bool(raw_html and _AGE_GATE_ACTIVE_MODAL_RE.search(raw_html))
    has_over18_gate = bool(
        raw_html
        and _AGE_GATE_OVER18_RE.search(raw_html)
        and not _has_movie_cards()
        and (
            _AGE_GATE_MARKER_RE.search(raw_html)
            or (plain_text and _AGE_GATE_MARKER_RE.search(plain_text))
        )
    )
    if is_age_gate_url or has_active_over18_modal or has_over18_gate:
        return JavdbHtmlClassification(JavdbPageState.AGE_GATE_REQUIRED, False, "")

    auth_parser = _AuthAndFormParser()
    if raw_html:
        auth_parser.feed(raw_html)
    auth_parser.close()
    authenticated, account_hint, has_login_form = auth_parser.finalize()

    # 7. Login redirect / form
    is_login_url = bool(_LOGIN_PATH_RE.match(url_path))
    if is_login_url or (has_login_form and not authenticated):
        state = JavdbPageState.SESSION_EXPIRED if requested_auth_page else JavdbPageState.UNAUTHENTICATED
        return JavdbHtmlClassification(state, False, "")

    # 8. Authenticated / public OK page
    return JavdbHtmlClassification(JavdbPageState.OK, authenticated, account_hint)


def parse_catalog_html(
    html_text: str,
    *,
    status_code: int = 200,
    final_url: str = "https://javdb.com/",
    requested_auth_page: bool = False,
) -> JavdbCatalogResult:
    """Classify and parse a JavDB catalog HTML page into CinemaItem cards."""
    classification = classify_html_response(
        status_code,
        final_url,
        html_text,
        requested_auth_page=requested_auth_page,
    )
    if classification.state != JavdbPageState.OK:
        return JavdbCatalogResult(
            state=classification.state,
            items=(),
            authenticated=classification.authenticated,
            account_hint=classification.account_hint,
            has_next_page=False,
            message=state_label(classification.state),
        )

    final_page = _extract_page_number(final_url)
    current_page = final_page if (final_page and final_page > 0) else 1
    current_target = _normalize_pagination_href(final_url) or ("/", "")
    origin = _resolve_site_origin(final_url)

    parser = _CatalogParser(
        current_page=current_page,
        current_target=current_target,
        base_url=final_url,
    )
    raw_html = str(html_text or "")
    if raw_html:
        parser.feed(raw_html)
    parser.close()
    parser.finalize()

    if not parser.cards and raw_html and _VIDEO_HREF_RE.search(raw_html):
        fallback_parser = _CatalogParser(
            current_page=current_page,
            current_target=current_target,
            base_url=final_url,
            allow_unwrapped_cards=True,
        )
        fallback_parser.feed(raw_html)
        fallback_parser.close()
        fallback_parser.finalize()
        if fallback_parser.cards:
            parser = fallback_parser

    items: list[CinemaItem] = []
    seen_detail_paths: set[str] = set()
    seen_codes: set[str] = set()
    for card in parser.cards:
        vid = _extract_same_site_video_id(card.href)
        if not vid:
            continue
        detail_path = f"/v/{vid}"
        if detail_path in seen_detail_paths:
            continue

        title = _clean_text("".join(card.title_parts)) or _clean_text(card.link_title)
        code = _extract_canonical_code("".join(card.code_parts), title)
        if code and code in seen_codes:
            continue

        seen_detail_paths.add(detail_path)
        if code:
            seen_codes.add(code)

        display_title = title or code or vid
        score_text = _format_score_text("".join(card.score_parts))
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
                duration_text = _WS_RE.sub(" ", m_dur.group(1)).strip()
        actor_text = _clean_text("".join(card.actor_parts))
        year = extract_year(date_text or meta_text)
        unique_tags = list(dict.fromkeys(t for t in (_clean_text(raw) for raw in card.tags) if t))
        category = " · ".join(unique_tags)

        meta_parts_norm: list[str] = []
        if meta_text:
            meta_parts_norm.append(meta_text)
        if date_text and date_text not in meta_text:
            meta_parts_norm.append(date_text)
        if duration_text and duration_text not in meta_text:
            meta_parts_norm.append(duration_text)
        meta_display = " · ".join(meta_parts_norm)
        remarks = score_text or category or meta_display
        card_origin = _resolve_site_origin_or_empty(card.href) or origin

        items.append(
            CinemaItem(
                key=f"javdb:{vid}",
                title=display_title,
                source_id="javdb",
                source_name="JavDB",
                vod_id=vid,
                poster_url=card.poster_url,
                year=year,
                category=category,
                remarks=remarks,
                actor=actor_text,
                detail_url=f"{card_origin}{detail_path}",
            )
        )

    return JavdbCatalogResult(
        state=JavdbPageState.OK,
        items=tuple(items),
        authenticated=classification.authenticated,
        account_hint=classification.account_hint,
        has_next_page=parser.has_next_page,
        message=state_label(JavdbPageState.OK),
    )


def _session_has_web_auth(session: Any) -> bool:
    if session is None:
        return False
    fn = getattr(session, "has_web_authenticated_session", None)
    if callable(fn):
        return bool(fn())
    has_cookie = getattr(session, "has_session_cookie", None)
    if callable(has_cookie):
        return bool(has_cookie())
    return False


def _session_user_label(session: Any) -> str:
    if session is None:
        return ""
    for attr in ("web_user_label", "account_hint"):
        raw = getattr(session, attr, None)
        val = raw() if callable(raw) else raw
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def fetch_catalog_page(
    transport: Any,
    *,
    category_id: str = "home",
    keyword: str = "",
    page: int = 1,
    session: Any | None = None,
    allow_mirror_fallback: bool = True,
    timeout: float | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> JavdbCatalogResult:
    """Fetch and parse a JavDB catalog, search, or user-list page across official mirrors."""
    try:
        page_num = max(1, int(page or 1))
    except (TypeError, ValueError):
        page_num = 1

    cat_key = str(category_id or "home").strip().lower() or "home"
    kw = _WS_RE.sub(" ", str(keyword or "")).strip()
    requested_auth = (not kw) and (cat_key in AUTH_REQUIRED_CATEGORIES)

    if requested_auth and session is not None and not _session_has_web_auth(session):
        return JavdbCatalogResult(
            state=JavdbPageState.UNAUTHENTICATED,
            items=(),
            authenticated=False,
            account_hint="",
            has_next_page=False,
            message=state_label(JavdbPageState.UNAUTHENTICATED),
        )

    if kw:
        path = "/search"
        params: dict[str, Any] = {"q": kw, "f": "all"}
        if page_num > 1:
            params["page"] = page_num
    else:
        rel = CATEGORY_PATHS.get(cat_key, CATEGORY_PATHS["home"])
        sp = urlsplit(rel)
        path = sp.path or "/"
        params = {k: v for k, v in parse_qsl(sp.query, keep_blank_values=True) if k != "page"}
        if page_num > 1:
            params["page"] = page_num

    status_code = 200
    final_url = HOME_URL
    html_text = ""
    try:
        get_site_html = getattr(transport, "get_site_html", None)
        if callable(get_site_html):
            kwargs: dict[str, Any] = {
                "params": params or None,
                "session": session,
                "allow_mirror_fallback": allow_mirror_fallback,
                "timeout": timeout,
                "cancel_check": cancel_check,
            }
            try:
                raw_resp = get_site_html(path, **kwargs)
            except TypeError:
                try:
                    kwargs.pop("cancel_check", None)
                    raw_resp = get_site_html(path, **kwargs)
                except TypeError:
                    raw_resp = get_site_html(path, params=params or None, session=session)
            if isinstance(raw_resp, tuple) and len(raw_resp) >= 2:
                html_text = str(raw_resp[0] or "")
                final_url = str(raw_resp[1] or HOME_URL)
            else:
                html_text = str(getattr(raw_resp, "text", "") or "")
                final_url = str(getattr(raw_resp, "final_url", HOME_URL) or HOME_URL)
                status_code = int(getattr(raw_resp, "status_code", 200) or 200)
        else:
            pref_base = ""
            if session is not None:
                pref_fn = getattr(session, "preferred_site_base_url", None)
                pref_val = pref_fn() if callable(pref_fn) else pref_fn
                if isinstance(pref_val, str):
                    pref_base = pref_val
            url = build_catalog_url(cat_key, keyword=kw, page=page_num, base_url=pref_base)
            resp = transport.get_html(url, referer=_resolve_site_origin(url) + "/", cancel_check=cancel_check)
            html_text = str(getattr(resp, "text", "") or "")
            final_url = str(getattr(resp, "final_url", url) or url)
            status_code = int(getattr(resp, "status_code", 200) or 200)
    except Exception as exc:
        err_state = getattr(exc, "state", JavdbPageState.NETWORK_ERROR)
        if not isinstance(err_state, JavdbPageState):
            err_state = JavdbPageState.NETWORK_ERROR
        return JavdbCatalogResult(
            state=err_state,
            items=(),
            authenticated=False,
            account_hint="",
            has_next_page=False,
            message=state_label(err_state),
        )

    result = parse_catalog_html(
        html_text,
        status_code=status_code,
        final_url=final_url,
        requested_auth_page=requested_auth,
    )
    if result.state == JavdbPageState.OK and session is not None and _session_has_web_auth(session):
        hint = result.account_hint or _session_user_label(session)
        if not result.authenticated or (hint and hint != result.account_hint):
            return JavdbCatalogResult(
                state=result.state,
                items=result.items,
                authenticated=True,
                account_hint=hint,
                has_next_page=result.has_next_page,
                message=result.message,
            )
    return result
