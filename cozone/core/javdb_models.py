"""Core data models, page-state taxonomy, UI presentation specs, and URL helpers for the isolated JavDB workspace."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
import re
from typing import Final
from urllib.parse import urlsplit

from .cinema_models import CinemaCategory, CinemaItem, PlayEpisode, PlayRoute

LOGIN_URL: Final[str] = "https://javdb.com/login?locale=en"
HOME_URL: Final[str] = "https://javdb.com/"
SITE_HOSTS: Final[frozenset[str]] = frozenset({"javdb.com", "www.javdb.com"})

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
    if (parsed.hostname or "").lower() not in SITE_HOSTS:
        return LOGIN_URL
    if port is not None and port != 443:
        return LOGIN_URL
    if not _VIDEO_PATH_RE.fullmatch(parsed.path):
        return LOGIN_URL
    return f"https://javdb.com{parsed.path}"


__all__ = [
    "AUTH_REQUIRED_CATEGORIES",
    "CATEGORY_PATHS",
    "HOME_URL",
    "JAVDB_CATEGORIES",
    "JavdbCatalogResult",
    "JavdbDetailResult",
    "JavdbMagnet",
    "JavdbPageState",
    "JavdbRelatedList",
    "JavdbReview",
    "JavdbStreamCandidate",
    "JavdbUserInfo",
    "LOGIN_URL",
    "SITE_HOSTS",
    "STATE_MESSAGES",
    "access_state_ui_spec",
    "candidates_to_routes",
    "sanitize_external_javdb_url",
    "state_label",
]
