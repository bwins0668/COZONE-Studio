"""Detail HTML stream extractor, dynamic stream merger, header scoper, and playback error classifier for JavDB."""
from __future__ import annotations

from dataclasses import replace
import html
from html.parser import HTMLParser
import re
from urllib.parse import urljoin, urlsplit, urlunsplit

from .cinema_models import CinemaItem, extract_year
from .javdb_catalog import classify_html_response
from .javdb_models import (
    HOME_URL,
    JavdbDetailResult,
    JavdbPageState,
    JavdbStreamCandidate,
    candidates_to_routes,
    is_official_site_host,
    sanitize_external_javdb_url,
    state_label,
)
from .javdb_session import ALLOWED_SITE_HOSTS, JavdbSessionStore, redact_sensitive_text
from .javdb_transport import DEFAULT_USER_AGENT, is_allowed_site_url, is_safe_public_https_url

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

_VIDEO_TAG_STREAM_ATTRS: tuple[str, ...] = (
    "src",
    "data-src",
    "data-stream-url",
    "data-hls-url",
    "data-play-url",
    "data-video-url",
)

_PLAYER_DATA_ATTRS: tuple[str, ...] = (
    "data-stream-url",
    "data-hls-url",
    "data-play-url",
    "data-video-url",
)

_WS_RE = re.compile(r"\s+")
_DOC_TITLE_SUFFIX_RE = re.compile(r"\s*[-|]\s*JavDB.*$", re.IGNORECASE)
_DEFAULT_FULL_LABEL_RE = re.compile(r"^(?:HLS 正片|在线正片)(?: \d+)?$")
_VIDEO_ID_RE = re.compile(r"^/v/([A-Za-z0-9]+)$")

_FORBIDDEN_SCHEME_RE = re.compile(
    r"^\s*(?:javascript|vbscript|data|file|blob|about|mailto|tel|ftp|ws|wss|magnet)\s*:",
    re.IGNORECASE,
)
_CONTROL_OR_BACKSLASH_RE = re.compile(r"[\x00-\x1f\x7f\\]")

_MEDIA_EXT_RE = re.compile(r"\.(?:m3u8|mp4|m4v|webm|mov|ts|flv|mpd)$", re.IGNORECASE)
_NON_MEDIA_EXT_RE = re.compile(
    r"\.(?:jpe?g|png|gif|webp|svg|ico|css|m?js|woff2?|ttf|html?)$",
    re.IGNORECASE,
)
_HLS_PATH_RE = re.compile(r"\.m3u8", re.IGNORECASE)
_HLS_QUERY_RE = re.compile(r"m3u8", re.IGNORECASE)
_MP4_PATH_RE = re.compile(r"\.(?:mp4|m4v)(?=$|[/?#;])|\.mp4", re.IGNORECASE)
_WEBM_PATH_RE = re.compile(r"\.webm$", re.IGNORECASE)
_MOV_PATH_RE = re.compile(r"\.mov$", re.IGNORECASE)
_TS_FLV_PATH_RE = re.compile(r"\.(?:ts|flv)$", re.IGNORECASE)
_MPD_PATH_RE = re.compile(r"\.mpd$", re.IGNORECASE)

_MIME_MEDIA_RE = re.compile(
    r"^(?:video/|application/(?:vnd\.apple\.mpegurl|x-mpegurl|dash\+xml))|mpegurl|dash\+xml",
    re.IGNORECASE,
)
_MIME_HLS_RE = re.compile(r"mpegurl", re.IGNORECASE)
_MIME_MP4_RE = re.compile(r"^video/(?:mp4|x-m4v)\b", re.IGNORECASE)
_MIME_VIDEO_RE = re.compile(r"^video/", re.IGNORECASE)
_MIME_DASH_RE = re.compile(r"dash\+xml", re.IGNORECASE)

_PREVIEW_ATTR_RE = re.compile(
    r"(?:preview|trailer|sample|teaser|freepv|预告|預告|试看|試看|样片|樣片)",
    re.IGNORECASE,
)
_PREVIEW_URL_RE = re.compile(
    r"(?:preview|trailer|sample|teaser|freepv)",
    re.IGNORECASE,
)
_PREVIEW_SCRIPT_CTX_RE = re.compile(
    r"(?:preview[-_]?video|preview|trailer|sample|teaser|预告|預告)",
    re.IGNORECASE,
)

_JS_LOAD_SOURCE_RE = re.compile(
    r"""(?:loadSource|setSource|setSrc|attachSource|\.\s*src)\s*\(\s*["']([^"'\r\n<>]{8,2048})["']""",
    re.IGNORECASE,
)
_JS_PROP_STREAM_RE = re.compile(
    r"""(?:["']|\b)(?:source|file|src|url|m3u8|mp4|streamUrl|stream_url|hlsUrl|hls_url|playUrl|play_url|videoUrl|video_url)"""
    r"""["']?\s*[:=]\s*["']([^"'\r\n<>]{8,2048})["']""",
    re.IGNORECASE,
)
_JS_QUOTED_MEDIA_URL_RE = re.compile(
    r"""["']((?:https:(?:\\?/|\\u002[fF]){2}|(?:\\?/|\\u002[fF]){2})[^"'\r\n<>\s]{6,2048})["']""",
    re.IGNORECASE,
)
_JS_STREAM_PATTERNS: tuple[re.Pattern[str], ...] = (
    _JS_LOAD_SOURCE_RE,
    _JS_PROP_STREAM_RE,
    _JS_QUOTED_MEDIA_URL_RE,
)

_VIP_LOCK_RE = re.compile(
    r"(?:"
    r"VIP\s*會員專享|VIP\s*会员专享"
    r"|開通\s*VIP|开通\s*VIP"
    r"|升級\s*VIP|升级\s*VIP"
    r"|僅限\s*VIP|仅限\s*VIP"
    r"|需要\s*VIP|成為\s*VIP|成为\s*VIP"
    r"|VIP\s+Only|VIP\s+Exclusive"
    r")",
    re.IGNORECASE,
)

_EXPLICIT_QUALITY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9])(?:2160p|4k)(?![A-Za-z0-9])", re.IGNORECASE), "4K"),
    (re.compile(r"(?<![A-Za-z0-9])1440p(?![A-Za-z0-9])", re.IGNORECASE), "1440P"),
    (re.compile(r"(?<![A-Za-z0-9])1080p(?![A-Za-z0-9])", re.IGNORECASE), "1080P"),
    (re.compile(r"(?<![A-Za-z0-9])720p(?![A-Za-z0-9])", re.IGNORECASE), "720P"),
    (re.compile(r"(?<![A-Za-z0-9])480p(?![A-Za-z0-9])", re.IGNORECASE), "480P"),
    (re.compile(r"(?<![A-Za-z0-9])360p(?![A-Za-z0-9])", re.IGNORECASE), "360P"),
)
_ALIAS_QUALITY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9])uhd(?![A-Za-z0-9])", re.IGNORECASE), "4K"),
    (re.compile(r"(?<![A-Za-z0-9])qhd(?![A-Za-z0-9])", re.IGNORECASE), "1440P"),
    (re.compile(r"(?<![A-Za-z0-9])fhd(?![A-Za-z0-9])", re.IGNORECASE), "1080P"),
    (re.compile(r"(?<![A-Za-z0-9])hd(?![A-Za-z0-9])", re.IGNORECASE), "720P"),
    (re.compile(r"(?<![A-Za-z0-9])sd(?![A-Za-z0-9])", re.IGNORECASE), "480P"),
)
_QUALITY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    *_EXPLICIT_QUALITY_PATTERNS,
    *_ALIAS_QUALITY_PATTERNS,
)
_BARE_QUALITY_RE = re.compile(r"^\s*(2160|1440|1080|720|480|360)\s*p?\s*$", re.IGNORECASE)
_BARE_QUALITY_MAP: dict[str, str] = {
    "2160": "4K",
    "1440": "1440P",
    "1080": "1080P",
    "720": "720P",
    "480": "480P",
    "360": "360P",
}
_QUALITY_RANK: dict[str, int] = {
    "4K": 60,
    "1440P": 50,
    "1080P": 40,
    "720P": 30,
    "480P": 20,
    "360P": 10,
}

_DRM_OR_CODEC_ERR_RE = re.compile(
    r"(?:"
    r"\b422\b"
    r"|widevine|fairplay|playready|clearkey|sample-aes|\bdrm\b|unprocessable\s+entity"
    r"|(?:unsupported|missing|unknown|failed).{0,24}(?:codec|decoder|format|media\s+type)"
    r"|\b(?:codec|decoder)\s*(?:error|failed|not\s+supported|unsupported)"
    r"|解码失败|解碼失敗|不支持的编码|不支援的編碼|商业\s*drm|商業\s*drm"
    r")",
    re.IGNORECASE,
)
_REGION_ERR_RE = re.compile(
    r"(?:\b451\b|region[\s_-]*blocked|geo[\s_-]*blocked|copyright\s+restriction|地区限制|地區限制|版权限制|版權限制)",
    re.IGNORECASE,
)
_SESSION_EXPIRED_ERR_RE = re.compile(
    r"(?:\b401\b|unauthorized|session[\s_-]*expired|token[\s_-]*expired|会话已过期|會話已過期|登录已过期|登錄已過期)",
    re.IGNORECASE,
)
_PERMISSION_ERR_RE = re.compile(
    r"(?:\b403\b|forbidden|permission[\s_-]*denied|access[\s_-]*denied|\bvip\b|权限不足|權限不足)",
    re.IGNORECASE,
)
_NO_SOURCE_ERR_RE = re.compile(
    r"(?:\b(?:404|410)\b|not\s+found|\bgone\b|no\s+online\s+source|stream\s+not\s+found|暂无在线|暫無在線)",
    re.IGNORECASE,
)


def _clean_space(text: str) -> str:
    return _WS_RE.sub(" ", html.unescape(str(text or ""))).strip()


def _sanitize_text(text: str) -> str:
    """Decode HTML entities, redact sensitive tokens/signatures/headers, and normalize whitespace."""
    unescaped = html.unescape(str(text or ""))
    return _WS_RE.sub(" ", redact_sensitive_text(unescaped)).strip()


def _unescape_js_url(raw: str) -> str:
    return (
        raw.replace(r"\/", "/")
        .replace(r"\u002f", "/")
        .replace(r"\u002F", "/")
        .replace(r"\u0026", "&")
        .replace(r"\u003d", "=")
        .replace(r"\u003D", "=")
        .replace(r"\u003f", "?")
        .replace(r"\u003F", "?")
    )


def _looks_like_media_url(url: str, mime: str = "") -> bool:
    clean_mime = str(mime or "").strip()
    if clean_mime and _MIME_MEDIA_RE.search(clean_mime):
        return True
    try:
        sp = urlsplit(url)
    except ValueError:
        return False
    path = sp.path or ""
    query = sp.query or ""
    if _MEDIA_EXT_RE.search(path):
        return True
    return bool(_HLS_PATH_RE.search(path) or _MP4_PATH_RE.search(path) or _HLS_QUERY_RE.search(query))


def _has_non_media_ext(url: str) -> bool:
    try:
        path = urlsplit(url).path or ""
    except ValueError:
        return True
    return bool(_NON_MEDIA_EXT_RE.search(path))


def _is_official_site_https_url(url: str) -> bool:
    """Return True iff *url* targets an official JavDB host/mirror over HTTPS:443 without userinfo."""
    if not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 8192 or _CONTROL_OR_BACKSLASH_RE.search(cleaned):
        return False
    if any(ch.isspace() for ch in cleaned):
        return False
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return False
    if port is not None and port != 443:
        return False
    host = (parsed.hostname or "").lower()
    return bool(host and is_official_site_host(host))


def _normalize_site_referer(url: str) -> str:
    """Normalize an official JavDB site or mirror URL for Referer headers, stripping any fragment."""
    if not isinstance(url, str):
        return HOME_URL
    cleaned = url.strip()
    if not cleaned or not _is_official_site_https_url(cleaned):
        return HOME_URL
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return HOME_URL
    host = (parsed.hostname or "").lower()
    if not is_official_site_host(host):
        return HOME_URL
    return urlunsplit(("https", host, parsed.path or "/", parsed.query, ""))


def _normalize_public_url(
    raw_url: str,
    *,
    base_url: str = "",
    allow_relative: bool = False,
    mime: str = "",
    require_media_for_relative: bool = True,
) -> str:
    """Normalize and strictly validate a public HTTPS port-443 media/poster URL.

    Strips `#fragment`, canonicalizes scheme/host/default port, rejects forbidden
    schemes (`javascript:`, `data:`, `file:`, etc.), control chars, userinfo,
    non-443 ports, local/private/loopback/link-local targets, and non-public IPs.
    """
    if not isinstance(raw_url, str):
        return ""
    u = html.unescape(raw_url).strip().strip("\"'").strip()
    if not u or _CONTROL_OR_BACKSLASH_RE.search(u):
        return ""
    if _FORBIDDEN_SCHEME_RE.match(u):
        return ""

    was_relative = False
    if u.startswith("//"):
        u = f"https:{u}"
    elif (
        allow_relative
        and u.startswith("/")
        and base_url
        and (_is_official_site_https_url(base_url) or is_allowed_site_url(base_url))
    ):
        u = urljoin(base_url, u)
        was_relative = True

    try:
        parsed = urlsplit(u)
        port = parsed.port
    except ValueError:
        return ""

    if parsed.scheme.lower() != "https":
        return ""
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return ""
    if port is not None and port != 443:
        return ""

    host = (parsed.hostname or "").rstrip(".").lower()
    if not host or ("." not in host and ":" not in host):
        return ""

    netloc = f"[{host}]" if ":" in host else host
    canonical = urlunsplit(("https", netloc, parsed.path, parsed.query, ""))
    if not is_safe_public_https_url(canonical, resolve_dns=False):
        return ""
    if was_relative and require_media_for_relative and not _looks_like_media_url(canonical, mime):
        return ""
    return canonical


def _is_preview_url(url: str) -> bool:
    try:
        sp = urlsplit(url)
    except ValueError:
        return False
    target = f"{sp.path or ''}?{sp.query or ''}"
    return bool(_PREVIEW_URL_RE.search(target))


def _has_preview_attrs(attrs: dict[str, str], *, include_text_attrs: bool = False) -> bool:
    for flag in ("data-preview", "data-is-preview"):
        if str(attrs.get(flag, "")).strip().lower() in {"1", "true", "yes"}:
            return True
    keys: tuple[str, ...] = ("id", "class", "data-kind", "data-type", "data-role")
    if include_text_attrs:
        keys = (*keys, "title", "aria-label", "label", "name")
    for key in keys:
        val = attrs.get(key, "")
        if val and _PREVIEW_ATTR_RE.search(val):
            return True
    return False


def _guess_mime(url: str, raw_mime: str = "") -> str:
    cleaned = _sanitize_text(raw_mime) if raw_mime else ""
    if cleaned:
        return cleaned
    try:
        sp = urlsplit(url)
    except ValueError:
        return ""
    path = sp.path or ""
    query = sp.query or ""
    if _HLS_PATH_RE.search(path) or _HLS_QUERY_RE.search(query):
        return "application/vnd.apple.mpegurl"
    if _MP4_PATH_RE.search(path):
        return "video/mp4"
    if _WEBM_PATH_RE.search(path):
        return "video/webm"
    if _MPD_PATH_RE.search(path):
        return "application/dash+xml"
    return ""


def _match_quality_badge(text: str, *, allow_bare: bool = False) -> str:
    probe = str(text or "").strip()
    if not probe:
        return ""
    if allow_bare:
        bare = _BARE_QUALITY_RE.fullmatch(probe)
        if bare:
            return _BARE_QUALITY_MAP[bare.group(1)]
    for pattern, badge in _EXPLICIT_QUALITY_PATTERNS:
        if pattern.search(probe):
            return badge
    for pattern, badge in _ALIAS_QUALITY_PATTERNS:
        if pattern.search(probe):
            return badge
    return ""


def _extract_quality_badge(quality_hint: str = "", label: str = "", url: str = "") -> str:
    badge = _match_quality_badge(quality_hint, allow_bare=True)
    if badge:
        return badge
    badge = _match_quality_badge(label, allow_bare=False)
    if badge:
        return badge
    if url:
        try:
            sp = urlsplit(url)
            target = f"{sp.path or ''}?{sp.query or ''}"
        except ValueError:
            target = str(url)
        return _match_quality_badge(target, allow_bare=False)
    return ""


def _infer_quality(kind: str, label: str = "", url: str = "", quality: str = "") -> str:
    if kind == "preview":
        return "预告"
    return _extract_quality_badge(quality_hint=quality, label=label, url=url)


def _quality_rank_score(quality: str = "", label: str = "", url: str = "") -> int:
    direct = str(quality or "").strip().upper()
    if direct in _QUALITY_RANK:
        return _QUALITY_RANK[direct]
    badge = _extract_quality_badge(quality_hint=quality, label=label, url=url)
    return _QUALITY_RANK.get(badge, 0)


def _format_rank_score(url: str, mime: str = "") -> int:
    """Rank container playability on quality ties: HLS (.m3u8) > MP4 > other video > DASH > unknown."""
    clean_mime = str(mime or "").strip()
    path = ""
    query = ""
    try:
        sp = urlsplit(url)
        path = sp.path or ""
        query = sp.query or ""
    except ValueError:
        pass

    if (clean_mime and _MIME_HLS_RE.search(clean_mime)) or _HLS_PATH_RE.search(path) or _HLS_QUERY_RE.search(query):
        return 30
    if (clean_mime and _MIME_MP4_RE.search(clean_mime)) or _MP4_PATH_RE.search(path):
        return 25
    if (
        (clean_mime and _MIME_VIDEO_RE.search(clean_mime))
        or _WEBM_PATH_RE.search(path)
        or _MOV_PATH_RE.search(path)
        or _TS_FLV_PATH_RE.search(path)
    ):
        return 15
    if (clean_mime and _MIME_DASH_RE.search(clean_mime)) or _MPD_PATH_RE.search(path):
        return 10
    return 0


def _default_label(kind: str, url: str, index: int) -> str:
    if kind == "preview":
        return "官方预告片" if index <= 1 else f"官方预告片 {index}"
    is_hls = bool(_HLS_PATH_RE.search(url) or _HLS_QUERY_RE.search(url))
    base = "HLS 正片" if is_hls else "在线正片"
    return base if index <= 1 else f"{base} {index}"


def _extract_vid_from_url(url: str) -> str:
    try:
        sp = urlsplit(str(url or "").strip())
    except ValueError:
        return ""
    m = _VIDEO_ID_RE.fullmatch(sp.path or "")
    return m.group(1) if m else ""


class _JavdbDetailParser(HTMLParser):
    """Stdlib HTMLParser for extracting JavDB detail metadata and stream candidates."""

    def __init__(self, *, final_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self._final_url = final_url
        self._stack: list[tuple[str, bool, dict[str, str]]] = []
        self._visible_parts: list[str] = []
        self._scripts: list[str] = []
        self._cur_script: list[str] = []

        self._title_depth = 0
        self._title_parts: list[str] = []
        self._fallback_h1_depth = 0
        self._fallback_h1_parts: list[str] = []
        self._doc_title_depth = 0
        self._doc_title_parts: list[str] = []

        self._panel_block_depth = 0
        self._panel_block_parts: list[str] = []
        self.panel_blocks: list[str] = []

        self.poster_url: str = ""
        self._poster_priority: int = 0
        self.raw_candidates: list[tuple[str, str, str, str, str]] = []

    def _in_tag(self, tag: str) -> bool:
        return any(t == tag for t, _, _ in self._stack)

    def _in_preview_ctx(self) -> bool:
        return any(prev for _, prev, _ in self._stack)

    def _enclosing_video_attrs(self) -> dict[str, str]:
        for t, _, attrs in reversed(self._stack):
            if t == "video":
                return attrs
        return {}

    def _set_poster(self, raw_url: str, priority: int) -> None:
        if priority <= self._poster_priority:
            return
        raw_clean = str(raw_url or "").strip()
        allow_rel = raw_clean.startswith("/") and not raw_clean.startswith("//") and "placeholder" not in raw_clean.lower()
        norm = _normalize_public_url(
            raw_clean,
            base_url=self._final_url,
            allow_relative=allow_rel,
            require_media_for_relative=False,
        )
        if norm:
            self.poster_url = norm
            self._poster_priority = priority

    def _record_stream(
        self,
        raw_url: str,
        *,
        is_preview_ctx: bool,
        mime: str = "",
        label: str = "",
        quality: str = "",
        require_media_ext: bool = False,
    ) -> None:
        norm = _normalize_public_url(raw_url, base_url=self._final_url, allow_relative=True, mime=mime)
        if not norm:
            return
        if require_media_ext:
            if not _looks_like_media_url(norm, mime):
                return
        elif _has_non_media_ext(norm) and not _looks_like_media_url(norm, mime):
            return
        kind = "preview" if (is_preview_ctx or _is_preview_url(norm)) else "full"
        self.raw_candidates.append((norm, kind, mime, label, quality))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low_tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs if k}
        cls_tokens = set(attr_map.get("class", "").lower().split())
        is_media_tag = low_tag in {"video", "source"}
        preview_here = _has_preview_attrs(attr_map, include_text_attrs=is_media_tag)
        in_preview = self._in_preview_ctx() or preview_here

        if low_tag == "meta":
            prop = attr_map.get("property", "").lower() or attr_map.get("name", "").lower()
            if prop == "og:image":
                self._set_poster(attr_map.get("content", ""), priority=1)
        elif low_tag == "img":
            if "video-cover" in cls_tokens or "cover" in cls_tokens:
                raw_img = attr_map.get("data-original") or attr_map.get("data-src") or attr_map.get("src") or ""
                self._set_poster(raw_img, priority=3 if "video-cover" in cls_tokens else 2)
        elif low_tag == "video":
            if attr_map.get("poster"):
                self._set_poster(attr_map.get("poster", ""), priority=1)
            mime = attr_map.get("type", "")
            label = attr_map.get("data-label") or attr_map.get("title") or ""
            quality = attr_map.get("data-quality") or attr_map.get("data-res") or attr_map.get("res") or ""
            for attr_name in _VIDEO_TAG_STREAM_ATTRS:
                val = attr_map.get(attr_name, "")
                if val:
                    self._record_stream(val, is_preview_ctx=in_preview, mime=mime, label=label, quality=quality)
        elif low_tag == "source":
            video_attrs = self._enclosing_video_attrs()
            mime = attr_map.get("type", "")
            label = (
                attr_map.get("label")
                or attr_map.get("data-label")
                or attr_map.get("title")
                or video_attrs.get("data-label")
                or ""
            )
            quality = (
                attr_map.get("data-quality")
                or attr_map.get("data-res")
                or attr_map.get("res")
                or attr_map.get("size")
                or video_attrs.get("data-quality")
                or video_attrs.get("data-res")
                or ""
            )
            for attr_name in _VIDEO_TAG_STREAM_ATTRS:
                val = attr_map.get(attr_name, "")
                if val:
                    self._record_stream(val, is_preview_ctx=in_preview, mime=mime, label=label, quality=quality)
        else:
            for attr_name in _PLAYER_DATA_ATTRS:
                val = attr_map.get(attr_name, "")
                if val:
                    label = attr_map.get("data-label") or attr_map.get("title") or ""
                    quality = attr_map.get("data-quality") or attr_map.get("data-res") or ""
                    self._record_stream(val, is_preview_ctx=in_preview, label=label, quality=quality)

        if low_tag in _VOID_TAGS:
            return

        self._stack.append((low_tag, in_preview, attr_map))

        if low_tag == "h2" and ("title" in cls_tokens or not self._title_parts) and self._title_depth == 0:
            self._title_depth = len(self._stack)
        elif low_tag == "h1" and self._fallback_h1_depth == 0:
            self._fallback_h1_depth = len(self._stack)
        elif low_tag == "title" and self._doc_title_depth == 0:
            self._doc_title_depth = len(self._stack)
        elif "panel-block" in cls_tokens and self._panel_block_depth == 0:
            self._panel_block_depth = len(self._stack)
            self._panel_block_parts = []
        elif low_tag in {"strong", "span", "a"}:
            if self._title_depth and self._title_parts and not self._title_parts[-1].endswith(" "):
                self._title_parts.append(" ")
            if self._panel_block_depth and self._panel_block_parts and not self._panel_block_parts[-1].endswith(" "):
                self._panel_block_parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        low_tag = tag.lower()
        if low_tag in _VOID_TAGS:
            return
        if low_tag == "script" and self._cur_script:
            self._scripts.append("".join(self._cur_script))
            self._cur_script.clear()

        pop_idx = -1
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] == low_tag:
                pop_idx = idx
                break
        if pop_idx < 0:
            return

        new_len = pop_idx
        if self._title_depth > new_len:
            self._title_depth = 0
        if self._fallback_h1_depth > new_len:
            self._fallback_h1_depth = 0
        if self._doc_title_depth > new_len:
            self._doc_title_depth = 0
        if self._panel_block_depth > new_len:
            block_txt = _sanitize_text("".join(self._panel_block_parts))
            if block_txt:
                self.panel_blocks.append(block_txt)
            self._panel_block_parts = []
            self._panel_block_depth = 0

        del self._stack[pop_idx:]
        if low_tag in {"strong", "span", "a"} and self._title_depth:
            self._title_parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self._in_tag("script"):
            self._cur_script.append(data)
            return
        if self._in_tag("style") or self._in_tag("noscript"):
            return
        self._visible_parts.append(data)
        if self._title_depth:
            self._title_parts.append(data)
        if self._fallback_h1_depth:
            self._fallback_h1_parts.append(data)
        if self._doc_title_depth:
            self._doc_title_parts.append(data)
        if self._panel_block_depth:
            self._panel_block_parts.append(data)

    def finalize(self) -> tuple[str, str, list[str]]:
        if self._cur_script:
            self._scripts.append("".join(self._cur_script))
            self._cur_script.clear()
        title = _sanitize_text("".join(self._title_parts))
        if not title:
            title = _sanitize_text("".join(self._fallback_h1_parts))
        if not title:
            doc_title = _sanitize_text("".join(self._doc_title_parts))
            title = _DOC_TITLE_SUFFIX_RE.sub("", doc_title).strip()
        visible_text = _clean_space(" ".join(self._visible_parts))
        return title, visible_text, list(self._scripts)


def _extract_script_streams(
    scripts: list[str],
    *,
    final_url: str,
) -> list[tuple[str, str, str, str, str]]:
    found: list[tuple[str, str, str, str, str]] = []
    for script in scripts:
        if not script:
            continue
        for pattern in _JS_STREAM_PATTERNS:
            for match in pattern.finditer(script):
                raw_val = _unescape_js_url(match.group(1))
                norm = _normalize_public_url(raw_val, base_url=final_url, allow_relative=True)
                if not norm or not _looks_like_media_url(norm):
                    continue
                ctx_start = max(0, match.start() - 80)
                prev_semi = script.rfind(";", ctx_start, match.start())
                if prev_semi >= 0:
                    ctx_start = prev_semi + 1
                ctx_end = min(len(script), match.end() + 40)
                for stop_ch in (";", "\n", "\r"):
                    stop_pos = script.find(stop_ch, match.end(), ctx_end)
                    if stop_pos >= 0:
                        ctx_end = stop_pos
                snippet = script[ctx_start:ctx_end]
                is_prev = _is_preview_url(norm) or bool(_PREVIEW_SCRIPT_CTX_RE.search(snippet))
                kind = "preview" if is_prev else "full"
                found.append((norm, kind, "", "", ""))
    return found


def _parse_panel_metadata(panel_blocks: list[str]) -> dict[str, str]:
    meta: dict[str, str] = {"year": "", "director": "", "actor": "", "category": "", "remarks": ""}
    for block in panel_blocks:
        if ":" in block:
            key, val = block.split(":", 1)
        elif "：" in block:
            key, val = block.split("：", 1)
        else:
            continue
        k = key.strip().lower()
        v = _sanitize_text(val)
        if not v:
            continue
        if any(tok in k for tok in ("日期", "date", "released")) and not meta["year"]:
            meta["year"] = extract_year(v)
        elif any(tok in k for tok in ("導演", "导演", "director")) and not meta["director"]:
            meta["director"] = v
        elif any(tok in k for tok in ("演員", "演员", "actor")) and not meta["actor"]:
            meta["actor"] = v
        elif any(tok in k for tok in ("類別", "类别", "tag", "genre")) and not meta["category"]:
            meta["category"] = v
        elif any(tok in k for tok in ("評分", "评分", "rating", "score")) and not meta["remarks"]:
            meta["remarks"] = v
    return meta


def _dedupe_and_rank_candidates(
    entries: list[tuple[str, str, str, str, str, str]],
) -> tuple[JavdbStreamCandidate, ...]:
    """Normalize, deterministically deduplicate, sanitize, and rank stream candidates.

    Ordering:
    1. `full` strictly before `preview` (safety invariant: preview never upgrades to full).
    2. Higher quality first (`4K > 1440P > 1080P > 720P > 480P > 360P > unknown`).
    3. Direct playable containers on ties (`HLS .m3u8 > MP4 > other video > DASH > unknown`).
    4. First-seen discovery index for deterministic stability.
    """
    merged: dict[str, tuple[str, str, str, str, str]] = {}
    order: list[str] = []

    for raw_url, kind, mime, label, quality, referer in entries:
        url = _normalize_public_url(raw_url, mime=mime)
        if not url:
            continue
        norm_kind = "preview" if (str(kind or "").strip().lower() == "preview" or _is_preview_url(url)) else "full"
        clean_mime = _sanitize_text(mime) if mime else ""
        clean_label = _sanitize_text(label) if label else ""
        clean_quality = _sanitize_text(quality) if quality else ""
        clean_referer = _normalize_site_referer(referer)

        if url not in merged:
            merged[url] = (norm_kind, clean_mime, clean_label, clean_quality, clean_referer)
            order.append(url)
        else:
            old_kind, old_mime, old_label, old_quality, old_referer = merged[url]
            # Safety invariant: once flagged as preview anywhere, never upgrade to full.
            final_kind = "preview" if (old_kind == "preview" or norm_kind == "preview") else "full"
            effective_old_label = old_label
            if old_kind == "full" and final_kind == "preview" and _DEFAULT_FULL_LABEL_RE.fullmatch(old_label):
                effective_old_label = ""
            merged_quality = old_quality
            if clean_quality and (
                not old_quality or _quality_rank_score(clean_quality) > _quality_rank_score(old_quality)
            ):
                merged_quality = clean_quality
            merged[url] = (
                final_kind,
                old_mime or clean_mime,
                effective_old_label or clean_label,
                merged_quality,
                old_referer if old_referer != HOME_URL else clean_referer,
            )

    full_rows: list[tuple[int, int, int, str, str, str, str, str]] = []
    preview_rows: list[tuple[int, int, int, str, str, str, str, str]] = []
    for idx, url in enumerate(order):
        kind, mime, label, quality, cand_referer = merged[url]
        resolved_mime = _guess_mime(url, mime)
        q_score = _quality_rank_score(quality, label, url)
        f_score = _format_rank_score(url, resolved_mime)
        if kind == "full":
            resolved_quality = _infer_quality("full", label, url, quality)
            full_rows.append((-q_score, -f_score, idx, url, label, resolved_mime, resolved_quality, cand_referer))
        else:
            preview_rows.append((-q_score, -f_score, idx, url, label, resolved_mime, "预告", cand_referer))

    full_rows.sort(key=lambda row: (row[0], row[1], row[2]))
    preview_rows.sort(key=lambda row: (row[0], row[1], row[2]))

    full_cands: list[JavdbStreamCandidate] = [
        JavdbStreamCandidate(
            url=url,
            label=label or _default_label("full", url, pos),
            kind="full",
            mime=resolved_mime,
            quality=resolved_quality,
            referer=cand_referer,
        )
        for pos, (_nq, _nf, _idx, url, label, resolved_mime, resolved_quality, cand_referer) in enumerate(
            full_rows, start=1
        )
    ]
    preview_cands: list[JavdbStreamCandidate] = [
        JavdbStreamCandidate(
            url=url,
            label=label or _default_label("preview", url, pos),
            kind="preview",
            mime=resolved_mime,
            quality="预告",
            referer=cand_referer,
        )
        for pos, (_nq, _nf, _idx, url, label, resolved_mime, _q, cand_referer) in enumerate(
            preview_rows, start=1
        )
    ]

    return tuple(full_cands + preview_cands)


def _build_candidates(
    raw_entries: list[tuple[str, str, str, str, str]],
    *,
    referer: str,
) -> tuple[JavdbStreamCandidate, ...]:
    safe_referer = _normalize_site_referer(referer)
    return _dedupe_and_rank_candidates(
        [(url, kind, mime, label, quality, safe_referer) for url, kind, mime, label, quality in raw_entries]
    )


def parse_detail_html(
    html_text: str,
    *,
    status_code: int = 200,
    final_url: str = "https://javdb.com/v/demo",
    base_item: CinemaItem | None = None,
) -> JavdbDetailResult:
    """Parse a JavDB detail page, strictly separating preview trailers from full streams."""
    raw_html = str(html_text or "")
    cls = classify_html_response(status_code, final_url, raw_html, requested_auth_page=False)
    cls_state = cls.state if hasattr(cls, "state") else cls[0]
    if cls_state != JavdbPageState.OK:
        return JavdbDetailResult(
            state=cls_state,
            item=base_item,
            streams=(),
            has_full_stream=False,
            has_preview_only=False,
            message=_sanitize_text(state_label(cls_state)),
        )

    safe_referer = _normalize_site_referer(final_url)
    parser = _JavdbDetailParser(final_url=safe_referer)
    parser.feed(raw_html)
    parser.close()
    parsed_title, visible_text, scripts = parser.finalize()

    all_raw = list(parser.raw_candidates)
    all_raw.extend(_extract_script_streams(scripts, final_url=safe_referer))
    streams = _build_candidates(all_raw, referer=safe_referer)
    routes = candidates_to_routes(streams, include_preview=True)

    meta = _parse_panel_metadata(parser.panel_blocks)
    vid = _extract_vid_from_url(final_url)
    canonical_detail_url = ""
    if vid:
        if _is_official_site_https_url(final_url):
            final_host = (urlsplit(final_url.strip()).hostname or "").lower()
            canonical_detail_url = f"https://{final_host}/v/{vid}"
        else:
            canonical_detail_url = sanitize_external_javdb_url(final_url)

    if base_item is not None:
        item = replace(
            base_item,
            title=parsed_title or base_item.title,
            vod_id=base_item.vod_id or vid,
            poster_url=parser.poster_url or base_item.poster_url,
            year=base_item.year or meta["year"],
            category=base_item.category or meta["category"],
            remarks=base_item.remarks or meta["remarks"],
            actor=base_item.actor or meta["actor"],
            director=base_item.director or meta["director"],
            detail_url=base_item.detail_url or canonical_detail_url or safe_referer,
            routes=routes,
        )
    else:
        item = CinemaItem(
            key=f"javdb:{vid}" if vid else "javdb:detail",
            title=parsed_title or vid or "JavDB",
            source_id="javdb",
            source_name="JavDB",
            vod_id=vid,
            poster_url=parser.poster_url,
            year=meta["year"],
            category=meta["category"],
            remarks=meta["remarks"],
            actor=meta["actor"],
            director=meta["director"],
            detail_url=canonical_detail_url or safe_referer,
            routes=routes,
        )

    has_full = any(c.kind == "full" for c in streams)
    has_preview = any(c.kind == "preview" for c in streams)

    if has_full:
        state = JavdbPageState.OK
        has_preview_only = False
        message = _sanitize_text(state_label(state))
    elif _VIP_LOCK_RE.search(visible_text):
        state = JavdbPageState.PERMISSION_DENIED
        has_preview_only = has_preview
        message = _sanitize_text(state_label(state, "需要 VIP 权限观看完整正片"))
    elif has_preview:
        state = JavdbPageState.NO_ONLINE_SOURCE
        has_preview_only = True
        message = _sanitize_text(state_label(state, "仅发现预告片"))
    else:
        state = JavdbPageState.NO_ONLINE_SOURCE
        has_preview_only = False
        message = _sanitize_text(state_label(state))

    return JavdbDetailResult(
        state=state,
        item=item,
        streams=streams,
        has_full_stream=has_full,
        has_preview_only=has_preview_only,
        message=message,
    )


def merge_dynamic_stream_url(
    detail: JavdbDetailResult | None,
    stream_url: str,
    *,
    is_preview: bool = False,
    fallback_item: CinemaItem | None = None,
) -> JavdbDetailResult:
    """Merge a dynamically observed HTTPS public stream URL into a JavdbDetailResult."""
    norm_url = _normalize_public_url(stream_url)
    if not norm_url:
        if detail is not None:
            clean_msg = _sanitize_text(detail.message) if detail.message else ""
            if clean_msg != detail.message:
                return replace(detail, message=clean_msg)
            return detail
        return JavdbDetailResult(
            state=JavdbPageState.NO_ONLINE_SOURCE,
            item=fallback_item,
            streams=(),
            has_full_stream=False,
            has_preview_only=False,
            message=_sanitize_text(state_label(JavdbPageState.NO_ONLINE_SOURCE)),
        )

    base_item = detail.item if (detail is not None and detail.item is not None) else fallback_item
    referer = _normalize_site_referer(base_item.detail_url) if base_item is not None else HOME_URL

    effective_preview = bool(is_preview) or _is_preview_url(norm_url)
    incoming_kind = "preview" if effective_preview else "full"

    entries: list[tuple[str, str, str, str, str, str]] = []
    if detail is not None:
        for cand in detail.streams:
            entries.append((cand.url, cand.kind, cand.mime, cand.label, cand.quality, cand.referer or referer))
    entries.append((norm_url, incoming_kind, _guess_mime(norm_url), "", "", referer))

    ordered_streams = _dedupe_and_rank_candidates(entries)
    routes = candidates_to_routes(ordered_streams, include_preview=True)

    if base_item is not None:
        updated_item = replace(base_item, routes=routes)
    else:
        updated_item = CinemaItem(
            key="javdb:dynamic",
            title="JavDB 在线播放",
            source_id="javdb",
            source_name="JavDB",
            detail_url=referer,
            routes=routes,
        )

    has_full = any(c.kind == "full" for c in ordered_streams)
    has_preview = any(c.kind == "preview" for c in ordered_streams)

    if has_full:
        new_state = JavdbPageState.OK
        has_preview_only = False
        msg = _sanitize_text(state_label(new_state))
    else:
        if detail is not None and detail.state != JavdbPageState.OK:
            new_state = detail.state
            msg = _sanitize_text(detail.message or state_label(new_state))
        else:
            new_state = JavdbPageState.NO_ONLINE_SOURCE
            msg = _sanitize_text(state_label(new_state, "仅发现预告片" if has_preview else ""))
        has_preview_only = has_preview

    return JavdbDetailResult(
        state=new_state,
        item=updated_item,
        streams=ordered_streams,
        has_full_stream=has_full,
        has_preview_only=has_preview_only,
        message=msg,
    )


def build_stream_headers(
    session_store: JavdbSessionStore | None,
    stream_url: str,
    *,
    referer: str = "https://javdb.com/",
) -> dict[str, str]:
    """Build playback HTTP headers, strictly scoping Cookie to official JavDB site/mirror hosts."""
    safe_referer = _normalize_site_referer(referer)
    headers: dict[str, str] = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Referer": safe_referer,
    }
    if session_store is not None and (_is_official_site_https_url(stream_url) or is_allowed_site_url(stream_url)):
        try:
            host = (urlsplit(stream_url).hostname or "").lower()
        except ValueError:
            host = ""
        if host and is_official_site_host(host):
            cookie_hdr = session_store.cookie_header_for(stream_url)
            if cookie_hdr:
                headers["Cookie"] = cookie_hdr
    return headers


def classify_playback_error(error_text: str) -> JavdbPageState:
    """Classify a player/proxy error message into a canonical JavdbPageState."""
    sanitized = _sanitize_text(error_text)
    if not sanitized:
        return JavdbPageState.NETWORK_ERROR
    if _DRM_OR_CODEC_ERR_RE.search(sanitized):
        return JavdbPageState.UNSUPPORTED_DRM_OR_CODEC
    if _REGION_ERR_RE.search(sanitized):
        return JavdbPageState.REGION_BLOCKED
    if _SESSION_EXPIRED_ERR_RE.search(sanitized):
        return JavdbPageState.SESSION_EXPIRED
    if _PERMISSION_ERR_RE.search(sanitized):
        return JavdbPageState.PERMISSION_DENIED
    if _NO_SOURCE_ERR_RE.search(sanitized):
        return JavdbPageState.NO_ONLINE_SOURCE
    return JavdbPageState.NETWORK_ERROR


__all__ = [
    "build_stream_headers",
    "classify_playback_error",
    "merge_dynamic_stream_url",
    "parse_detail_html",
]
