"""Core data models, page-state taxonomy, UI presentation specs, and URL helpers for the isolated JavDB workspace."""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
import ipaddress
import re
import threading
import time
from typing import Any, Final
from urllib.parse import urlsplit

from .cinema_models import CinemaCategory, CinemaItem, PlayEpisode, PlayRoute

SITE_HOST: Final[str] = "javdb.com"
SITE_BASE_URL: Final[str] = "https://javdb.com"
PRIMARY_API_HOST: Final[str] = "jdforrepam.com"
DEFAULT_API_HOSTS: Final[tuple[str, ...]] = (PRIMARY_API_HOST,)
LOGIN_URL: Final[str] = "https://javdb.com/login?locale=en"
HOME_URL: Final[str] = "https://javdb.com/"
SITE_HOSTS: Final[frozenset[str]] = frozenset({"javdb.com", "www.javdb.com"})
OFFICIAL_SITE_HOST_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:www\.)?javdb\d{0,4}\.com$",
    re.IGNORECASE,
)
OFFICIAL_API_HOST_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,22}[a-z0-9])?\.)?jdforrepam\d{0,4}\.(?:com|net|org)"
    r"|(?:api|app-api|m-api)\d{0,4}\.javdb\d{0,4}\.com"
    r"|(?:javdbapi|jdbapi)\d{0,4}\.com"
    r")$",
    re.IGNORECASE,
)

_NUMBERED_MIRROR_HOST_RE: Final[re.Pattern[str]] = re.compile(
    r"^javdb\d{1,4}\.com$",
    re.IGNORECASE,
)
_STARTUP_MIRROR_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:(?<![A-Za-z0-9._/-])https?://|(?<![A-Za-z0-9._/@-]))"
    r"((?:www\.)?javdb\d{0,4}\.com)"
    r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9_-])",
    re.IGNORECASE,
)
_STARTUP_PRIORITY_KEYS: Final[tuple[str, ...]] = (
    "data",
    "settings",
    "NOTICE",
    "notice",
    "WEB_HOST",
    "web_host",
    "MIRRORS",
    "mirrors",
    "DOMAINS",
    "domains",
    "URLS",
    "urls",
)
_MAX_REGISTERED_MIRRORS: Final[int] = 32
_MAX_REGISTERED_API_MIRRORS: Final[int] = 16
_MAX_STARTUP_SCAN_DEPTH: Final[int] = 12
_API_COOLDOWN_BASE_S: Final[float] = 8.0
_API_COOLDOWN_MAX_S: Final[float] = 60.0
_FORBIDDEN_API_HOST_SUFFIXES: Final[tuple[str, ...]] = (
    ".localhost",
    ".local",
    ".internal",
    ".lan",
    ".home",
    ".corp",
    ".invalid",
    ".onion",
)
_STARTUP_API_PRIORITY_KEYS: Final[tuple[str, ...]] = (
    "API_HOST",
    "api_host",
    "API_HOSTS",
    "api_hosts",
    "API_DOMAIN",
    "api_domain",
    "API_DOMAINS",
    "api_domains",
    "API_MIRROR",
    "api_mirror",
    "API_MIRRORS",
    "api_mirrors",
    "API_URL",
    "api_url",
    "API_URLS",
    "api_urls",
    "BACKUP_API_HOST",
    "backup_api_host",
    "BACKUP_API_HOSTS",
    "backup_api_hosts",
    "API_ENDPOINTS",
    "api_endpoints",
    "APP_API_HOSTS",
    "app_api_hosts",
)
_STARTUP_API_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:[A-Za-z][A-Za-z0-9+.-]*://[A-Za-z0-9._~:/?#\[\]@!$&'*+=%-]+"
    r"|[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\.(?:com|net|org)(?::\d+)?)",
    re.IGNORECASE,
)
_MIRROR_REGISTRY_LOCK = threading.RLock()
_REGISTERED_MIRROR_HOSTS: list[str] = []
_API_MIRROR_LOCK = threading.RLock()
_REGISTERED_API_MIRROR_HOSTS: list[str] = []
_API_HOST_HEALTH: dict[str, "JavdbApiHostHealth"] = {}

_VIDEO_PATH_RE: Final[re.Pattern[str]] = re.compile(r"/v/[A-Za-z0-9]+")
_UNSAFE_URL_CHARS_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f\\\s]")


class JavdbPageState(str, Enum):
    """Canonical classification of JavDB page, auth, and playback states."""

    OK = "ok"
    REGION_BLOCKED = "region_blocked"
    HUMAN_CHALLENGE_REQUIRED = "human_challenge_required"
    AGE_GATE_REQUIRED = "age_gate_required"
    UNAUTHENTICATED = "unauthenticated"
    SESSION_EXPIRED = "session_expired"
    PERMISSION_DENIED = "permission_denied"
    NO_ONLINE_SOURCE = "no_online_source"
    UNSUPPORTED_DRM_OR_CODEC = "unsupported_drm_or_codec"
    NETWORK_ERROR = "network_error"


STATE_MESSAGES: dict[JavdbPageState, str] = {
    JavdbPageState.OK: "就绪",
    JavdbPageState.REGION_BLOCKED: "地区限制：网站不向当前网络开放",
    JavdbPageState.HUMAN_CHALLENGE_REQUIRED: "需要人机验证：请在网页标签页完成验证后刷新",
    JavdbPageState.AGE_GATE_REQUIRED: "需要年满 18 周岁年龄确认：请在网页标签页确认后刷新",
    JavdbPageState.UNAUTHENTICATED: "尚未登录：请先登录官方账号或导入 Cookie",
    JavdbPageState.SESSION_EXPIRED: "登录会话已过期：请重新登录官方账号",
    JavdbPageState.PERMISSION_DENIED: "账号权限不足或站点拒绝访问（可能需要 VIP）",
    JavdbPageState.NO_ONLINE_SOURCE: "当前影片暂无在线正片播放源",
    JavdbPageState.UNSUPPORTED_DRM_OR_CODEC: "当前视频受商业 DRM 保护或编码不受内置播放器支持",
    JavdbPageState.NETWORK_ERROR: "网络请求失败，请检查代理或网络连接",
}

_STATE_LOOKUP: Final[dict[str, JavdbPageState]] = {
    key: member
    for member in JavdbPageState
    for key in (member.value.lower(), member.name.lower())
}

_STATE_UI_SPECS: Final[dict[JavdbPageState, tuple[str, str, str, str]]] = {
    JavdbPageState.OK: (
        "已就绪",
        "ok",
        "check",
        "官方站点连接正常，可浏览目录并播放可用正片。",
    ),
    JavdbPageState.REGION_BLOCKED: (
        "地区限制",
        "err",
        "globe",
        "当前所在地区暂未开放访问，官方站点限制了此次连接。",
    ),
    JavdbPageState.HUMAN_CHALLENGE_REQUIRED: (
        "需要验证",
        "warn",
        "shield",
        "请在官方网页标签页完成安全验证，完成后点击刷新。",
    ),
    JavdbPageState.AGE_GATE_REQUIRED: (
        "年龄确认",
        "warn",
        "shield",
        "请在官方网页标签页完成年满 18 周岁确认后点击刷新。",
    ),
    JavdbPageState.UNAUTHENTICATED: (
        "未登录",
        "muted",
        "user",
        "登录官方账号或导入会话后，可浏览个人片单并解锁可用播放源。",
    ),
    JavdbPageState.SESSION_EXPIRED: (
        "会话过期",
        "warn",
        "user",
        "当前登录会话已失效，请重新登录官方账号或重新导入会话。",
    ),
    JavdbPageState.PERMISSION_DENIED: (
        "权限不足",
        "err",
        "shield",
        "当前账号暂无权访问此内容，可能需要对应会员权限。",
    ),
    JavdbPageState.NO_ONLINE_SOURCE: (
        "暂无正片",
        "muted",
        "inbox",
        "当前影片暂未提供官方在线正片，如有预告片可先试看。",
    ),
    JavdbPageState.UNSUPPORTED_DRM_OR_CODEC: (
        "格式受限",
        "err",
        "film",
        "该视频受版权保护或编码不兼容，内置播放器暂无法直接播放。",
    ),
    JavdbPageState.NETWORK_ERROR: (
        "连接异常",
        "err",
        "alert",
        "暂时无法连接到官方站点，请检查当前网络状态后稍后重试。",
    ),
}


def _strip_text(value: str | None) -> str:
    if not value:
        return ""
    return value.strip() if isinstance(value, str) else str(value).strip()


def _coerce_page_state(state: JavdbPageState | str) -> JavdbPageState:
    if isinstance(state, JavdbPageState):
        return state
    raw = _strip_text(state).lower()
    if not raw:
        return JavdbPageState.NETWORK_ERROR
    return _STATE_LOOKUP.get(raw, JavdbPageState.NETWORK_ERROR)


def state_label(state: JavdbPageState | str, detail: str = "") -> str:
    """Format a user-facing Chinese status label for a JavDB page state."""
    base = STATE_MESSAGES[_coerce_page_state(state)]
    if not detail:
        return base
    clean_detail = _strip_text(detail)
    if not clean_detail or clean_detail == base:
        return base
    return f"{base} · {clean_detail}"


def access_state_ui_spec(state: JavdbPageState | str) -> tuple[str, str, str, str]:
    """Return ``(badge_label, badge_tone, icon_name, calm_subtitle)`` for a JavDB page state.

    ``badge_tone`` matches Studio ``StatusBadge`` semantic roles (``ok``, ``warn``, ``err``,
    ``accent``, ``muted``) and ``icon_name`` matches an SVG key in ``cozone.gui.studio.theme``.
    """
    return _STATE_UI_SPECS[_coerce_page_state(state)]


CATEGORY_PATHS: dict[str, str] = {
    "home": "/",
    "censored": "/censored",
    "uncensored": "/uncensored",
    "playable": "/censored?f=can_play",
    "rankings": "/rankings/movies?p=daily&t=censored",
    "watched": "/users/watched_videos",
    "want": "/users/want_watch_videos",
}

AUTH_REQUIRED_CATEGORIES: Final[frozenset[str]] = frozenset({"watched", "want"})

JAVDB_CATEGORIES: Final[tuple[CinemaCategory, ...]] = (
    CinemaCategory(id="home", name="首页", source_id="javdb"),
    CinemaCategory(id="censored", name="有码", source_id="javdb"),
    CinemaCategory(id="uncensored", name="无码", source_id="javdb"),
    CinemaCategory(id="playable", name="可播放", source_id="javdb"),
    CinemaCategory(id="rankings", name="排行榜", source_id="javdb"),
    CinemaCategory(id="watched", name="我看过", source_id="javdb"),
    CinemaCategory(id="want", name="我想看", source_id="javdb"),
)


@dataclass(frozen=True, slots=True)
class JavdbStreamCandidate:
    """One verified full-length or preview stream candidate for a JavDB title."""

    url: str
    label: str
    kind: str  # "full" | "preview"
    mime: str = ""
    quality: str = ""
    referer: str = HOME_URL


@dataclass(frozen=True, slots=True)
class JavdbCatalogResult:
    """Structured result of fetching and parsing a JavDB catalog or search page."""

    state: JavdbPageState
    items: tuple[CinemaItem, ...] = ()
    authenticated: bool = False
    account_hint: str = ""
    has_next_page: bool = False
    message: str = ""


@dataclass(frozen=True, slots=True)
class JavdbDetailResult:
    """Structured result of fetching and parsing a JavDB detail page."""

    state: JavdbPageState
    item: CinemaItem | None = None
    streams: tuple[JavdbStreamCandidate, ...] = ()
    has_full_stream: bool = False
    has_preview_only: bool = False
    message: str = ""
    # v4-only extras (A00/A05): all default to empty so older callers and the
    # classic HTML pipeline keep constructing results unchanged.
    release_date: str = ""
    preview_images: tuple[str, ...] = ()
    related: tuple[CinemaItem, ...] = ()
    actor_movies: tuple[CinemaItem, ...] = ()


@dataclass(frozen=True, slots=True)
class JavdbReview:
    """One user review/comment under a JavDB movie (``/api/v1/movies/{id}/reviews``)."""

    id: str = ""
    user_id: str = ""
    username: str = ""
    content: str = ""
    # score is kept verbatim as text (response mixes "4.5" strings and 0-5 ints)
    score: str = ""
    likes_count: int = 0
    liked: bool = False
    # normalized "YYYY-MM-DD HH:MM:SS" text (Unix seconds converted, ISO strings pass through)
    created_at: str = ""
    status_title: str = ""


@dataclass(frozen=True, slots=True)
class JavdbMagnet:
    """One magnet entry of a JavDB movie (``/api/v1/movies/{id}/magnets``)."""

    name: str = ""
    # BT infohash (40-hex); the API never ships a full magnet URI (A02)
    hash: str = ""
    # raw response value, unit MiB per javapi observation; kept verbatim, never converted
    size: int = 0
    cnsub: bool = False
    hd: bool = False
    files_count: int = 0
    created_at: str = ""
    pikpak_url: str = ""

    @property
    def magnet_uri(self) -> str:
        """Assemble ``magnet:?xt=urn:btih:{hash}`` client-side (A02 §2.2)."""
        return f"magnet:?xt=urn:btih:{self.hash}" if self.hash else ""


@dataclass(frozen=True, slots=True)
class JavdbRelatedList:
    """One related list card (片单元数据) of a movie (``/api/v1/lists/related``)."""

    id: str = ""
    name: str = ""
    description: str = ""
    movies_count: int = 0
    views_count: int = 0
    collections_count: int = 0


@dataclass(frozen=True, slots=True)
class JavdbUserInfo:
    """Profile of the logged-in account (``/api/v1/users`` → ``data.user``)."""

    username: str = ""
    email: str = ""
    is_vip: bool = False
    vip_expired_at: str = ""
    want_watch_count: int = 0
    watched_count: int = 0


@dataclass(frozen=True, slots=True)
class JavdbApiHostHealth:
    """RAM-only latency and failure health record for one official API host."""

    host: str
    ewma_latency_ms: float = 0.0
    success_count: int = 0
    failure_count: int = 0
    consecutive_failures: int = 0
    cooldown_until: float = 0.0
    last_status_code: int = 0


def candidates_to_routes(
    candidates: Sequence[JavdbStreamCandidate],
    *,
    include_preview: bool = True,
) -> tuple[PlayRoute, ...]:
    """Convert stream candidates into ordered PlayRoute tuples (full first, preview second)."""
    if not candidates:
        return ()

    seen_urls: set[str] = set()
    full_eps: list[PlayEpisode] = []
    preview_eps: list[PlayEpisode] = []
    first_full_quality = ""

    for cand in candidates:
        url = _strip_text(cand.url)
        if not url or url in seen_urls:
            continue
        kind = _strip_text(cand.kind).lower()
        if kind == "full":
            seen_urls.add(url)
            idx = len(full_eps)
            if idx == 0:
                first_full_quality = _strip_text(cand.quality)
            full_eps.append(
                PlayEpisode(
                    name=_strip_text(cand.label) or f"线路 {idx + 1}",
                    url=url,
                    index=idx,
                )
            )
        elif kind == "preview":
            seen_urls.add(url)
            if include_preview:
                idx = len(preview_eps)
                preview_eps.append(
                    PlayEpisode(
                        name=_strip_text(cand.label) or f"预告 {idx + 1}",
                        url=url,
                        index=idx,
                    )
                )

    full_route = (
        PlayRoute(
            name="官方在线正片",
            source_id="javdb_full",
            source_name="JavDB",
            episodes=tuple(full_eps),
            is_direct_stream=True,
            quality=first_full_quality,
        )
        if full_eps
        else None
    )
    preview_route = (
        PlayRoute(
            name="官方预告片（非正片）",
            source_id="javdb_preview",
            source_name="JavDB 预告",
            episodes=tuple(preview_eps),
            is_direct_stream=True,
            quality="预告",
        )
        if include_preview and preview_eps
        else None
    )

    if full_route is not None and preview_route is not None:
        return (full_route, preview_route)
    if full_route is not None:
        return (full_route,)
    if preview_route is not None:
        return (preview_route,)
    return ()


def _extract_official_host(host: str) -> str | None:
    """Return lowercase official hostname from a bare host, host:port, or http(s) URL."""
    if not isinstance(host, str):
        return None
    if any((ord(ch) < 32 and ch != "\t") or ord(ch) == 127 for ch in host):
        return None
    raw = host.strip()
    if not raw or _UNSAFE_URL_CHARS_RE.search(raw) is not None:
        return None
    if "://" in raw:
        try:
            parsed = urlsplit(raw)
            _ = parsed.port
        except ValueError:
            return None
        if parsed.scheme.lower() not in ("http", "https"):
            return None
    elif raw.startswith("//"):
        try:
            parsed = urlsplit(f"https:{raw}")
            _ = parsed.port
        except ValueError:
            return None
    else:
        if raw.count(":") > 1:
            return None
        try:
            parsed = urlsplit(f"https://{raw}")
            _ = parsed.port
        except ValueError:
            return None
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None
    hostname = (parsed.hostname or "").lower()
    if not hostname or OFFICIAL_SITE_HOST_RE.match(hostname) is None:
        return None
    return hostname


def _canonical_official_host(host: str) -> str | None:
    """Return canonical lowercase official hostname without leading ``www.``."""
    extracted = _extract_official_host(host)
    if extracted is None:
        return None
    return extracted[4:] if extracted.startswith("www.") else extracted


def is_official_site_host(host: str) -> bool:
    """Return True iff *host* (bare hostname, host:port, or URL) matches an official site host."""
    return _extract_official_host(host) is not None


def register_official_mirror_hosts(hosts: Iterable[str]) -> list[str]:
    """Register official mirror hosts in priority order and return the current registry list."""
    raw_items: Iterable[object] = (hosts,) if isinstance(hosts, str) else hosts
    normalized: list[str] = []
    seen_new: set[str] = set()
    for item in raw_items:
        if not isinstance(item, str):
            continue
        canonical = _canonical_official_host(item)
        if canonical is None or canonical in seen_new:
            continue
        seen_new.add(canonical)
        normalized.append(canonical)

    with _MIRROR_REGISTRY_LOCK:
        if not normalized:
            return list(_REGISTERED_MIRROR_HOSTS)
        merged: list[str] = list(normalized)
        for existing in _REGISTERED_MIRROR_HOSTS:
            if existing not in seen_new:
                merged.append(existing)
        del merged[_MAX_REGISTERED_MIRRORS:]
        _REGISTERED_MIRROR_HOSTS[:] = merged
        return list(_REGISTERED_MIRROR_HOSTS)


def clear_official_mirror_hosts() -> None:
    """Clear the in-memory official mirror and API mirror registries."""
    with _MIRROR_REGISTRY_LOCK:
        _REGISTERED_MIRROR_HOSTS.clear()
    clear_official_api_hosts()


def _extract_official_api_host(raw_value: str) -> str | None:
    """Validate and extract canonical official API hostname (strict HTTPS + domain whitelist + anti-SSRF)."""
    if not isinstance(raw_value, str):
        return None
    if any((ord(ch) < 32 and ch != "\t") or ord(ch) == 127 for ch in raw_value):
        return None
    raw = raw_value.strip().rstrip(".,;)")
    if not raw or _UNSAFE_URL_CHARS_RE.search(raw) is not None:
        return None
    if raw.startswith("//"):
        return None
    if "://" in raw:
        try:
            parsed = urlsplit(raw)
            port = parsed.port
        except ValueError:
            return None
        if parsed.scheme.lower() != "https":
            return None
        if parsed.query or parsed.fragment:
            return None
        clean_path = (parsed.path or "").rstrip("/")
        if clean_path and not (clean_path == "/api" or clean_path.startswith("/api/")):
            return None
    else:
        if "/" in raw or "?" in raw or "#" in raw or "@" in raw or raw.count(":") > 1:
            return None
        try:
            parsed = urlsplit(f"https://{raw}")
            port = parsed.port
        except ValueError:
            return None
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None
    if port is not None and port != 443:
        return None
    hostname = (parsed.hostname or "").rstrip(".").lower()
    if (
        not hostname
        or len(hostname) > 253
        or "%" in hostname
        or hostname == "localhost"
        or hostname.endswith(_FORBIDDEN_API_HOST_SUFFIXES)
    ):
        return None
    try:
        ipaddress.ip_address(hostname)
        return None
    except ValueError:
        pass
    if all(part.isdigit() for part in hostname.split(".")):
        return None
    if OFFICIAL_API_HOST_RE.fullmatch(hostname) is None:
        return None
    return hostname


def is_official_api_host(host: str) -> bool:
    """Return True iff *host* (bare hostname, host:443, or https URL) is a whitelisted official API host."""
    return _extract_official_api_host(host) is not None


def register_official_api_hosts(hosts: Iterable[str]) -> list[str]:
    """Register verified backup official API hosts in memory (``PRIMARY_API_HOST`` stays primary)."""
    raw_items: Iterable[object] = (hosts,) if isinstance(hosts, str) else hosts
    normalized: list[str] = []
    seen_new: set[str] = set()
    for item in raw_items:
        if not isinstance(item, str):
            continue
        canonical = _extract_official_api_host(item)
        if canonical is None or canonical == PRIMARY_API_HOST or canonical in seen_new:
            continue
        seen_new.add(canonical)
        normalized.append(canonical)

    with _API_MIRROR_LOCK:
        if not normalized:
            return list(_REGISTERED_API_MIRROR_HOSTS)
        merged: list[str] = list(normalized)
        for existing in _REGISTERED_API_MIRROR_HOSTS:
            if existing not in seen_new and existing != PRIMARY_API_HOST:
                merged.append(existing)
        del merged[_MAX_REGISTERED_API_MIRRORS:]
        _REGISTERED_API_MIRROR_HOSTS[:] = merged
        return list(_REGISTERED_API_MIRROR_HOSTS)


def clear_official_api_hosts() -> None:
    """Clear registered backup official API hosts and in-memory latency health records."""
    with _API_MIRROR_LOCK:
        _REGISTERED_API_MIRROR_HOSTS.clear()
        _API_HOST_HEALTH.clear()


def _scan_startup_node_for_api_hosts(
    node: Any,
    found: list[str],
    seen: set[str],
    *,
    under_api_key: bool = False,
    depth: int = 0,
) -> None:
    if node is None or depth > _MAX_STARTUP_SCAN_DEPTH:
        return
    if isinstance(node, str):
        text = node.strip()
        if not text:
            return
        if under_api_key:
            parts = [tok for tok in re.split(r"[\s,;|]+", text) if tok]
            for part in parts:
                canonical = _extract_official_api_host(part)
                if canonical and canonical not in seen:
                    seen.add(canonical)
                    found.append(canonical)
            return
        for match in _STARTUP_API_TOKEN_RE.finditer(text):
            canonical = _extract_official_api_host(match.group(0))
            if canonical and canonical not in seen:
                seen.add(canonical)
                found.append(canonical)
        return
    if isinstance(node, Mapping):
        visited: set[Any] = set()
        api_key_lowers = {k.lower() for k in _STARTUP_API_PRIORITY_KEYS}
        for key in _STARTUP_API_PRIORITY_KEYS:
            if key in node:
                visited.add(key)
                _scan_startup_node_for_api_hosts(
                    node[key], found, seen, under_api_key=True, depth=depth + 1
                )
        for key in _STARTUP_PRIORITY_KEYS:
            if key in node and key not in visited:
                visited.add(key)
                is_api_k = str(key).strip().lower() in api_key_lowers
                _scan_startup_node_for_api_hosts(
                    node[key],
                    found,
                    seen,
                    under_api_key=under_api_key or is_api_k,
                    depth=depth + 1,
                )
        for key, val in node.items():
            if key in visited:
                continue
            key_low = str(key).strip().lower()
            is_api_k = key_low in api_key_lowers or ("api" in key_low and ("host" in key_low or "domain" in key_low or "mirror" in key_low or "url" in key_low))
            _scan_startup_node_for_api_hosts(
                val,
                found,
                seen,
                under_api_key=under_api_key or is_api_k,
                depth=depth + 1,
            )
        return
    if isinstance(node, (list, tuple, set)):
        for item in node:
            _scan_startup_node_for_api_hosts(
                item, found, seen, under_api_key=under_api_key, depth=depth + 1
            )


def extract_official_api_hosts_from_startup(payload: Mapping[str, Any] | None) -> list[str]:
    """Discover and register verified official API backup hosts from a ``/api/v1/startup`` payload."""
    if not isinstance(payload, Mapping):
        return []
    found: list[str] = []
    seen: set[str] = set()
    _scan_startup_node_for_api_hosts(payload, found, seen, depth=0)
    if not found:
        return []
    backups = [h for h in found if h != PRIMARY_API_HOST]
    if backups:
        register_official_api_hosts(backups)
    ordered = ([PRIMARY_API_HOST] if PRIMARY_API_HOST in seen else []) + backups
    return ordered


def record_api_host_outcome(
    host: str,
    *,
    ok: bool,
    latency_ms: float = 0.0,
    status_code: int = 0,
    now: float | None = None,
) -> JavdbApiHostHealth | None:
    """Update RAM-only EWMA latency and cooldown health for a verified official API host."""
    canonical = _extract_official_api_host(host)
    if canonical is None:
        return None
    ts = time.monotonic() if now is None else float(now)
    sample_ms = max(0.0, float(latency_ms or 0.0))
    code = int(status_code or 0)
    with _API_MIRROR_LOCK:
        prev = _API_HOST_HEALTH.get(canonical)
        if ok:
            if prev is None or prev.ewma_latency_ms <= 0.0 or prev.success_count == 0:
                ewma = sample_ms if sample_ms > 0.0 else 0.0
            elif sample_ms > 0.0:
                ewma = prev.ewma_latency_ms * 0.7 + sample_ms * 0.3
            else:
                ewma = prev.ewma_latency_ms
            updated = JavdbApiHostHealth(
                host=canonical,
                ewma_latency_ms=ewma,
                success_count=(prev.success_count if prev else 0) + 1,
                failure_count=(prev.failure_count if prev else 0),
                consecutive_failures=0,
                cooldown_until=0.0,
                last_status_code=code or (prev.last_status_code if prev else 200),
            )
        else:
            consec = (prev.consecutive_failures if prev else 0) + 1
            cooldown_s = min(_API_COOLDOWN_MAX_S, _API_COOLDOWN_BASE_S * (2 ** min(consec - 1, 3)))
            updated = JavdbApiHostHealth(
                host=canonical,
                ewma_latency_ms=(prev.ewma_latency_ms if prev else 0.0),
                success_count=(prev.success_count if prev else 0),
                failure_count=(prev.failure_count if prev else 0) + 1,
                consecutive_failures=consec,
                cooldown_until=ts + cooldown_s,
                last_status_code=code,
            )
        _API_HOST_HEALTH[canonical] = updated
        return updated


def get_api_host_health(host: str) -> JavdbApiHostHealth | None:
    """Return current RAM-only health record for *host*, or ``None`` if unrecorded/invalid."""
    canonical = _extract_official_api_host(host)
    if canonical is None:
        return None
    with _API_MIRROR_LOCK:
        return _API_HOST_HEALTH.get(canonical)


def snapshot_api_host_health() -> dict[str, JavdbApiHostHealth]:
    """Return a shallow snapshot of all in-memory API host health records."""
    with _API_MIRROR_LOCK:
        return dict(_API_HOST_HEALTH)


def ordered_api_hosts(
    *,
    extra_backups: Iterable[str] = (),
    now: float | None = None,
) -> tuple[str, ...]:
    """Return candidate API hosts with ``PRIMARY_API_HOST`` first and backups ranked by health."""
    ts = time.monotonic() if now is None else float(now)
    extra_norm: list[str] = []
    for item in extra_backups:
        if isinstance(item, str):
            canonical = _extract_official_api_host(item)
            if canonical and canonical != PRIMARY_API_HOST and canonical not in extra_norm:
                extra_norm.append(canonical)

    with _API_MIRROR_LOCK:
        pool: list[str] = list(extra_norm)
        for reg in _REGISTERED_API_MIRROR_HOSTS:
            if reg != PRIMARY_API_HOST and reg not in pool:
                pool.append(reg)
        health_map = dict(_API_HOST_HEALTH)

    def _backup_rank(idx_host: tuple[int, str]) -> tuple[int, int, float, int]:
        idx, h = idx_host
        rec = health_map.get(h)
        if rec is None:
            return (0, 0, float("inf"), idx)
        in_cooldown = 1 if rec.cooldown_until > ts else 0
        lat = rec.ewma_latency_ms if rec.success_count > 0 and rec.ewma_latency_ms > 0.0 else float("inf")
        return (in_cooldown, rec.consecutive_failures, lat, idx)

    ranked_backups = [h for _idx, h in sorted(enumerate(pool), key=_backup_rank)]
    return (PRIMARY_API_HOST, *ranked_backups)


def allowed_api_hosts() -> tuple[str, ...]:
    """Return ``PRIMARY_API_HOST`` followed by all registered verified backup API hosts."""
    return ordered_api_hosts()


def _scan_startup_node_for_mirrors(
    node: Any,
    found: list[str],
    seen: set[str],
    *,
    depth: int = 0,
) -> None:
    if node is None or depth > _MAX_STARTUP_SCAN_DEPTH:
        return
    if isinstance(node, str):
        for match in _STARTUP_MIRROR_RE.finditer(node):
            canonical = _canonical_official_host(match.group(1))
            if canonical and canonical not in seen:
                seen.add(canonical)
                found.append(canonical)
        return
    if isinstance(node, Mapping):
        visited: set[Any] = set()
        for key in _STARTUP_PRIORITY_KEYS:
            if key in node:
                visited.add(key)
                _scan_startup_node_for_mirrors(node[key], found, seen, depth=depth + 1)
        for key, val in node.items():
            if key in visited:
                continue
            _scan_startup_node_for_mirrors(val, found, seen, depth=depth + 1)
        return
    if isinstance(node, (list, tuple, set)):
        for item in node:
            _scan_startup_node_for_mirrors(item, found, seen, depth=depth + 1)


def extract_official_mirrors_from_startup(payload: Mapping[str, Any] | None) -> list[str]:
    """Recursively discover official mirror hosts in a startup payload and register them."""
    if not isinstance(payload, Mapping):
        return []
    found: list[str] = []
    seen: set[str] = set()
    _scan_startup_node_for_mirrors(payload, found, seen, depth=0)
    if not found:
        return []
    numbered = [h for h in found if _NUMBERED_MIRROR_HOST_RE.match(h) is not None]
    primary = [h for h in found if _NUMBERED_MIRROR_HOST_RE.match(h) is None]
    ordered = numbered + primary
    register_official_mirror_hosts(ordered)
    return ordered


def allowed_site_hosts() -> tuple[str, ...]:
    """Return deduplicated tuple of registered official mirror hosts plus ``SITE_HOST``."""
    with _MIRROR_REGISTRY_LOCK:
        ordered = list(_REGISTERED_MIRROR_HOSTS)
    if SITE_HOST not in ordered:
        ordered.append(SITE_HOST)
    return tuple(ordered)


def sanitize_external_javdb_url(url: str) -> str:
    """Return a canonical official JavDB video URL or fall back to LOGIN_URL."""
    if not isinstance(url, str):
        return LOGIN_URL
    raw = url.strip()
    if not raw or _UNSAFE_URL_CHARS_RE.search(raw) is not None:
        return LOGIN_URL
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return LOGIN_URL
    if parsed.scheme != "https":
        return LOGIN_URL
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return LOGIN_URL
    canonical_host = _canonical_official_host(parsed.hostname or "")
    if canonical_host is None:
        return LOGIN_URL
    if port is not None and port != 443:
        return LOGIN_URL
    if not _VIDEO_PATH_RE.fullmatch(parsed.path):
        return LOGIN_URL
    return f"https://{canonical_host}{parsed.path}"


__all__ = [
    "AUTH_REQUIRED_CATEGORIES",
    "CATEGORY_PATHS",
    "DEFAULT_API_HOSTS",
    "HOME_URL",
    "JAVDB_CATEGORIES",
    "JavdbApiHostHealth",
    "JavdbCatalogResult",
    "JavdbDetailResult",
    "JavdbMagnet",
    "JavdbPageState",
    "JavdbRelatedList",
    "JavdbReview",
    "JavdbStreamCandidate",
    "JavdbUserInfo",
    "LOGIN_URL",
    "OFFICIAL_API_HOST_RE",
    "OFFICIAL_SITE_HOST_RE",
    "PRIMARY_API_HOST",
    "SITE_BASE_URL",
    "SITE_HOST",
    "SITE_HOSTS",
    "STATE_MESSAGES",
    "access_state_ui_spec",
    "allowed_api_hosts",
    "allowed_site_hosts",
    "candidates_to_routes",
    "clear_official_api_hosts",
    "clear_official_mirror_hosts",
    "extract_official_api_hosts_from_startup",
    "extract_official_mirrors_from_startup",
    "get_api_host_health",
    "is_official_api_host",
    "is_official_site_host",
    "ordered_api_hosts",
    "record_api_host_outcome",
    "register_official_api_hosts",
    "register_official_mirror_hosts",
    "sanitize_external_javdb_url",
    "snapshot_api_host_health",
    "state_label",
]
