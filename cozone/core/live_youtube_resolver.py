"""Resolve YouTube live / webcam URLs to native HLS (.m3u8) streams via built-in extractor.

Used by LiveHubPage so Famelack's 3,812 global webcams, 607 YouTube live TV channels,
and curated regional YouTube live streams play 100% natively inside CinemaPlayerWidget
(hardware-accelerated 1080p + audio, fullscreen, PiP, recording, proxy support) with
zero embedded browser overhead.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, replace
import logging
import math
import re
import threading
import time
from urllib.parse import parse_qs, parse_qsl, unquote, urlsplit

from . import live_catalog

_LOG = logging.getLogger("cozone.live.youtube")

_YT_HOSTS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
    "youtu.be",
})
_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YT_HANDLE_RE = re.compile(r"^@[A-Za-z0-9._-]{1,64}$")
_YT_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{4,64}$")
_YT_SLUG_RE = re.compile(r"^[A-Za-z0-9._%-]{1,128}$")

_LIVE_CACHE_TTL_SEC = 300.0
_OFFLINE_CACHE_TTL_SEC = 60.0
_CACHE_MAX_ITEMS = 128

DEFAULT_PROACTIVE_REFRESH_MARGIN_SEC = 300.0
_MIN_VALID_EPOCH_SEC = 1_000_000_000.0
_MAX_VALID_EPOCH_SEC = 10_000_000_000.0
_MIN_VALID_EPOCH_MS = 1_000_000_000_000.0
_MAX_VALID_EPOCH_MS = 10_000_000_000_000.0
_EPOCH_DIGITS_RE = re.compile(r"^\d{9,13}(?:\.\d+)?$")
_EXPIRE_SEGMENT_RE = re.compile(r"^(expire|expires)[=:](\d{9,13}(?:\.\d+)?)$", re.IGNORECASE)

_OFFLINE_MARKERS = (
    "this live event will begin",
    "premieres in",
    "video unavailable",
    "private video",
    "video has been removed",
    "members-only",
    "sign in to confirm",
    "is not live",
    "recording is not available",
    "this live stream recording is not available",
    "uploader has closed their youtube account",
    "live stream offline",
    "not available in your country",
)


@dataclass(frozen=True)
class YouTubeLiveResolveResult:
    ok: bool
    hls_url: str = ""
    video_id: str = ""
    title: str = ""
    is_live: bool = False
    offline: bool = False
    error: str = ""
    headers: dict[str, str] | None = None
    expires_at: float | None = None

    def needs_refresh(
        self,
        *,
        margin_seconds: float = DEFAULT_PROACTIVE_REFRESH_MARGIN_SEC,
        now: float | None = None,
    ) -> bool:
        if self.hls_url:
            return needs_proactive_refresh(self.hls_url, margin_seconds=margin_seconds, now=now)
        if self.expires_at is not None and math.isfinite(self.expires_at):
            return _coerce_now(now) >= (self.expires_at - _coerce_margin(margin_seconds))
        return False


_CACHE_LOCK = threading.Lock()
_CACHE: OrderedDict[tuple[str, str], tuple[float, YouTubeLiveResolveResult]] = OrderedDict()


def extract_youtube_video_id(url: str) -> str:
    """Return the 11-char YouTube video ID if *url* points to a YouTube embed/watch/live video."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        sp = urlsplit(raw)
    except ValueError:
        return ""
    if sp.scheme.lower() not in {"http", "https"}:
        return ""
    host = (sp.hostname or "").lower().rstrip(".")
    if host not in _YT_HOSTS:
        return ""
    parts = [p for p in (sp.path or "").split("/") if p]
    if host == "youtu.be":
        cand = parts[0] if parts else ""
        return cand if _YT_ID_RE.match(cand) else ""
    if len(parts) >= 2 and parts[0].lower() in {"embed", "live", "shorts", "v"}:
        cand = parts[1]
        if parts[0].lower() == "embed" and cand.lower() == "live_stream":
            return ""
        return cand if _YT_ID_RE.match(cand) else ""
    if parts and parts[0].lower() == "watch":
        vals = parse_qs(sp.query or "").get("v") or []
        cand = vals[0].strip() if vals else ""
        return cand if _YT_ID_RE.match(cand) else ""
    return ""


def normalize_youtube_live_url(url: str) -> str:
    """Normalize a YouTube live/webcam URL (11-char video ID or channel live URL) to a canonical watch/live URL.

    Supports:
    - 11-char video ID URLs (youtu.be/<id>, /watch?v=<id>, /embed/<id>, /live/<id>, /shorts/<id>, /v/<id>)
    - Channel live URLs (/@handle/live, /channel/UC.../live, /c/.../live, /user/.../live)
    - Channel live embed URLs (/embed/live_stream?channel=UC...)

    Returns ``""`` when *url* is not a supported YouTube live URL.
    """
    vid = extract_youtube_video_id(url)
    if vid:
        return f"https://www.youtube.com/watch?v={vid}"
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        sp = urlsplit(raw)
    except ValueError:
        return ""
    if sp.scheme.lower() not in {"http", "https"}:
        return ""
    host = (sp.hostname or "").lower().rstrip(".")
    if host not in _YT_HOSTS or host == "youtu.be":
        return ""
    parts = [p for p in (sp.path or "").split("/") if p]
    if not parts:
        return ""
    if len(parts) == 2 and parts[1].lower() == "live" and _YT_HANDLE_RE.match(parts[0]):
        return f"https://www.youtube.com/{parts[0]}/live"
    if len(parts) == 3 and parts[2].lower() == "live":
        kind = parts[0].lower()
        slug = parts[1]
        if kind == "channel" and _YT_CHANNEL_ID_RE.match(slug):
            return f"https://www.youtube.com/channel/{slug}/live"
        if kind in {"c", "user"} and _YT_SLUG_RE.match(slug):
            return f"https://www.youtube.com/{kind}/{slug}/live"
    if len(parts) >= 2 and parts[0].lower() == "embed" and parts[1].lower() == "live_stream":
        vals = parse_qs(sp.query or "").get("channel") or []
        cid = vals[0].strip() if vals else ""
        if _YT_CHANNEL_ID_RE.match(cid):
            return f"https://www.youtube.com/channel/{cid}/live"
    return ""


def is_youtube_live_url(url: str) -> bool:
    """Return True if *url* is a YouTube video or channel live URL eligible for native HLS resolution."""
    return bool(normalize_youtube_live_url(url))


def is_youtube_live_embed_url(url: str) -> bool:
    """Backward-compatible alias for :func:`is_youtube_live_url`."""
    return is_youtube_live_url(url)


def _coerce_now(now: float | None) -> float:
    if now is None:
        return time.time()
    try:
        val = float(now)
    except (TypeError, ValueError, OverflowError):
        return time.time()
    return val if math.isfinite(val) else time.time()


def _coerce_margin(margin_seconds: float) -> float:
    try:
        val = float(margin_seconds)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_PROACTIVE_REFRESH_MARGIN_SEC
    if not math.isfinite(val):
        return DEFAULT_PROACTIVE_REFRESH_MARGIN_SEC
    return max(0.0, val)


def _parse_epoch_token(raw: str) -> float | None:
    text = str(raw or "").strip()
    if not text or not _EPOCH_DIGITS_RE.fullmatch(text):
        return None
    try:
        val = float(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(val):
        return None
    if _MIN_VALID_EPOCH_SEC <= val <= _MAX_VALID_EPOCH_SEC:
        return val
    if _MIN_VALID_EPOCH_MS <= val <= _MAX_VALID_EPOCH_MS:
        return val / 1000.0
    return None


def _extract_epoch_from_path_segments(segments: list[str]) -> float | None:
    fallback_expires: float | None = None
    count = len(segments)
    for idx, seg in enumerate(segments):
        low = seg.lower()
        if low in {"expire", "expires"} and idx + 1 < count:
            parsed = _parse_epoch_token(segments[idx + 1])
            if parsed is not None:
                if low == "expire":
                    return parsed
                if fallback_expires is None:
                    fallback_expires = parsed
        for part in seg.split(";"):
            match = _EXPIRE_SEGMENT_RE.fullmatch(part.strip())
            if match:
                parsed = _parse_epoch_token(match.group(2))
                if parsed is not None:
                    if match.group(1).lower() == "expire":
                        return parsed
                    if fallback_expires is None:
                        fallback_expires = parsed
    return fallback_expires


def extract_hls_expiry_epoch(url: str) -> float | None:
    """Parse Unix epoch expiry (seconds) from ``expire`` query or ``/expire/<ts>/`` path parameters.

    Supports standard YouTube / googlevideo HLS manifest URLs (both query parameters such as
    ``?expire=1760000000`` and path parameters such as ``/expire/1760000000/``) as well as
    ``expires`` query/path parameters. Returns ``None`` when no valid Unix epoch is present.
    """
    raw = str(url or "").strip()
    if not raw:
        return None
    try:
        sp = urlsplit(raw)
    except ValueError:
        return None
    if sp.scheme.lower() not in {"http", "https"} or not sp.hostname:
        return None

    # 1. Query string parameters (?expire=176... or ?expires=176...)
    fallback_query: float | None = None
    if sp.query:
        for key, value in parse_qsl(sp.query, keep_blank_values=False):
            low = key.strip().lower()
            if low not in {"expire", "expires"}:
                continue
            parsed = _parse_epoch_token(value)
            if parsed is not None:
                if low == "expire":
                    return parsed
                if fallback_query is None:
                    fallback_query = parsed

    # 2. Path segments (/expire/176.../ or /expire=176.../)
    if sp.path:
        raw_segments = [unquote(seg) for seg in sp.path.split("/") if seg]
        found = _extract_epoch_from_path_segments(raw_segments)
        if found is not None:
            return found
        # Fallback for percent-encoded slashes (%2Fexpire%2F176...%2F)
        decoded_path = unquote(sp.path)
        if decoded_path != sp.path:
            decoded_segments = [seg for seg in decoded_path.split("/") if seg]
            found = _extract_epoch_from_path_segments(decoded_segments)
            if found is not None:
                return found

    return fallback_query


def seconds_until_hls_expiry(url: str, *, now: float | None = None) -> float | None:
    """Return remaining seconds until *url*'s embedded expiry epoch, or ``None`` if absent."""
    expiry = extract_hls_expiry_epoch(url)
    if expiry is None:
        return None
    return expiry - _coerce_now(now)


def needs_proactive_refresh(
    url: str,
    *,
    margin_seconds: float = DEFAULT_PROACTIVE_REFRESH_MARGIN_SEC,
    now: float | None = None,
) -> bool:
    """Return True when *url* has an expiry epoch within *margin_seconds* (default 5 min) of *now*."""
    expiry = extract_hls_expiry_epoch(url)
    if expiry is None:
        return False
    current = _coerce_now(now)
    margin = _coerce_margin(margin_seconds)
    return current >= (expiry - margin)


def next_proactive_refresh_delay(
    url: str,
    *,
    margin_seconds: float = DEFAULT_PROACTIVE_REFRESH_MARGIN_SEC,
    now: float | None = None,
    min_delay_seconds: float = 0.0,
) -> float | None:
    """Return seconds to wait before proactively refreshing *url*, or ``None`` if *url* has no expiry."""
    expiry = extract_hls_expiry_epoch(url)
    if expiry is None:
        return None
    current = _coerce_now(now)
    margin = _coerce_margin(margin_seconds)
    try:
        floor = max(0.0, float(min_delay_seconds))
    except (TypeError, ValueError, OverflowError):
        floor = 0.0
    if not math.isfinite(floor):
        floor = 0.0
    return max(floor, (expiry - margin) - current)


def _js_runtime_ydl_opts() -> dict:
    """Merge COZONE's bundled JS-runtime yt-dlp options when deno is present; degrade gracefully otherwise."""
    try:
        from ..engines import js_runtime

        params = js_runtime.ytdlp_params()
    except Exception:
        return {}
    if not isinstance(params, dict):
        return {}
    opts: dict = {}
    js_rt = params.get("js_runtimes")
    if isinstance(js_rt, dict):
        valid_rt = {
            k: v
            for k, v in js_rt.items()
            if isinstance(v, dict) and str(v.get("path") or "").strip()
        }
        if valid_rt:
            opts["js_runtimes"] = valid_rt
            if "remote_components" in params:
                opts["remote_components"] = params["remote_components"]
    if params.get("cachedir"):
        opts["cachedir"] = params["cachedir"]
    return opts


def clear_youtube_resolve_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _cache_get(
    key: tuple[str, str],
    *,
    margin_seconds: float = DEFAULT_PROACTIVE_REFRESH_MARGIN_SEC,
    now: float | None = None,
) -> YouTubeLiveResolveResult | None:
    now_mono = time.monotonic()
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry is None:
            return None
        expires_at, res = entry
        if now_mono >= expires_at:
            _CACHE.pop(key, None)
            return None
        if res.ok and res.hls_url and needs_proactive_refresh(
            res.hls_url, margin_seconds=margin_seconds, now=now
        ):
            _CACHE.pop(key, None)
            return None
        _CACHE.move_to_end(key)
        return res


def _cache_put(key: tuple[str, str], res: YouTubeLiveResolveResult, ttl: float) -> None:
    eff_ttl = float(ttl)
    if res.ok and res.hls_url:
        until_refresh = next_proactive_refresh_delay(
            res.hls_url, margin_seconds=DEFAULT_PROACTIVE_REFRESH_MARGIN_SEC
        )
        if until_refresh is not None:
            if until_refresh <= 0.0:
                with _CACHE_LOCK:
                    _CACHE.pop(key, None)
                return
            eff_ttl = min(eff_ttl, until_refresh)
    expires_at = time.monotonic() + max(5.0, eff_ttl)
    with _CACHE_LOCK:
        _CACHE[key] = (expires_at, res)
        _CACHE.move_to_end(key)
        while len(_CACHE) > _CACHE_MAX_ITEMS:
            _CACHE.popitem(last=False)


def _pick_hls_url_from_info(info: dict) -> tuple[str, dict[str, str]]:
    """Prefer the combined master HLS manifest (carries both 1080p video + audio)."""
    fmts = info.get("formats") or []
    headers: dict[str, str] = {}
    raw_hdrs = info.get("http_headers")
    if isinstance(raw_hdrs, dict):
        for k, v in raw_hdrs.items():
            if k and v and str(k).lower() in {"user-agent", "accept-language"}:
                headers[str(k)] = str(v)

    master = str(info.get("manifest_url") or "").strip()
    if master and (".m3u8" in master.lower() or "/hls_variant/" in master.lower()):
        return master, headers
    for f in fmts:
        if not isinstance(f, dict):
            continue
        mu = str(f.get("manifest_url") or "").strip()
        if mu and ("hls_variant" in mu.lower() or "hls_playlist" in mu.lower() or ".m3u8" in mu.lower()):
            return mu, headers

    # Fallback: pick highest <=1080p HLS format URL (preferring muxed av if present)
    hls_fmts = [
        f
        for f in fmts
        if isinstance(f, dict)
        and f.get("url")
        and ("m3u8" in str(f.get("protocol") or "").lower() or ".m3u8" in str(f.get("url") or "").lower())
    ]
    if not hls_fmts:
        direct_url = str(info.get("url") or "").strip()
        if direct_url and (".m3u8" in direct_url.lower() or "hls_playlist" in direct_url.lower()):
            return direct_url, headers
        return "", headers

    def _score(f: dict) -> tuple[int, int, int, int, float]:
        vc = str(f.get("vcodec") or "").lower()
        ac = str(f.get("acodec") or "").lower()
        has_v = vc not in {"", "none"}
        has_a = ac not in {"", "none"}
        h = int(f.get("height") or 0)
        under_1080 = 1 if (0 < h <= 1080) else 0
        tbr = float(f.get("tbr") or 0.0)
        return (1 if (has_v and has_a) else 0, 1 if has_v else 0, under_1080, h if under_1080 else -h, tbr)

    best = max(hls_fmts, key=_score)
    return str(best.get("url") or "").strip(), headers


def _looks_offline_error(msg: str) -> bool:
    low = (msg or "").lower()
    return any(marker in low for marker in _OFFLINE_MARKERS)


def _is_cancelled(cancel) -> bool:
    if cancel is None:
        return False
    if callable(cancel):
        try:
            return bool(cancel())
        except Exception:
            return False
    if hasattr(cancel, "is_set"):
        try:
            return bool(cancel.is_set())
        except Exception:
            return False
    return False


def resolve_youtube_live_hls(
    url: str,
    *,
    proxy: str | None = None,
    timeout_sec: float = 10.0,
    cancel=None,
    use_cache: bool = True,
) -> YouTubeLiveResolveResult:
    """Resolve a YouTube live/webcam URL to a validated public HLS .m3u8 URL."""
    target_url = normalize_youtube_live_url(url)
    if not target_url:
        return YouTubeLiveResolveResult(ok=False, error="不是有效的 YouTube 直播链接")
    vid = extract_youtube_video_id(url)
    if _is_cancelled(cancel):
        return YouTubeLiveResolveResult(ok=False, video_id=vid, error="已取消解析")

    proxy_norm = str(proxy or "").strip()
    cache_key = (vid or target_url.casefold(), proxy_norm)
    if use_cache:
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached

    try:
        import yt_dlp
    except ImportError:
        return YouTubeLiveResolveResult(ok=False, video_id=vid, error="内置解析组件不可用")

    ydl_opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignore_no_formats_error": True,
        "noplaylist": True,
        "socket_timeout": max(3.0, min(12.0, float(timeout_sec))),
        "retries": 1,
        "extractor_retries": 1,
    }
    ydl_opts.update(_js_runtime_ydl_opts())
    if proxy_norm:
        ydl_opts["proxy"] = proxy_norm

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target_url, download=False)
    except Exception as exc:
        if _is_cancelled(cancel):
            return YouTubeLiveResolveResult(ok=False, video_id=vid, error="已取消解析")
        raw_msg = str(exc or "").strip()
        offline = _looks_offline_error(raw_msg)
        msg = "该实景/直播当前未开播或已结束" if offline else f"直播流解析失败：{raw_msg[:120]}"
        res = YouTubeLiveResolveResult(ok=False, video_id=vid, offline=offline, error=msg)
        if use_cache and offline:
            _cache_put(cache_key, res, _OFFLINE_CACHE_TTL_SEC)
        return res

    if _is_cancelled(cancel):
        return YouTubeLiveResolveResult(ok=False, video_id=vid, error="已取消解析")

    if not isinstance(info, dict):
        return YouTubeLiveResolveResult(ok=False, video_id=vid, error="未获取到直播流信息")

    resolved_vid = vid or str(info.get("id") or "").strip()
    title = str(info.get("title") or "").strip()
    live_status = str(info.get("live_status") or "").strip().lower()
    is_live = bool(info.get("is_live")) or live_status == "is_live"
    hls_url, headers = _pick_hls_url_from_info(info)

    if not hls_url:
        offline = live_status in {"was_live", "not_live", "is_upcoming", "post_live"} or not is_live
        msg = "该实景/直播当前未开播或已结束" if offline else "未找到可播放的 HLS 直播流"
        res = YouTubeLiveResolveResult(
            ok=False,
            video_id=resolved_vid,
            title=title,
            is_live=is_live,
            offline=offline,
            error=msg,
        )
        if use_cache and offline:
            _cache_put(cache_key, res, _OFFLINE_CACHE_TTL_SEC)
        return res

    try:
        live_catalog.validate_public_http_url(hls_url)
    except live_catalog.PublicHTTPURLError as exc:
        _LOG.warning("Rejected non-public YouTube HLS URL for %s: %s", resolved_vid or target_url, exc)
        return YouTubeLiveResolveResult(ok=False, video_id=resolved_vid, title=title, error="直播流地址未通过安全校验")

    res = YouTubeLiveResolveResult(
        ok=True,
        hls_url=hls_url,
        video_id=resolved_vid,
        title=title,
        is_live=is_live,
        offline=False,
        error="",
        headers=headers or None,
        expires_at=extract_hls_expiry_epoch(hls_url),
    )
    if use_cache:
        _cache_put(cache_key, res, _LIVE_CACHE_TTL_SEC)
    else:
        with _CACHE_LOCK:
            had_stale = cache_key in _CACHE
        if had_stale:
            _cache_put(cache_key, res, _LIVE_CACHE_TTL_SEC)
    return res


def refresh_youtube_live_hls_if_needed(
    source_url: str,
    current_hls_url: str,
    *,
    margin_seconds: float = DEFAULT_PROACTIVE_REFRESH_MARGIN_SEC,
    now: float | None = None,
    proxy: str | None = None,
    timeout_sec: float = 10.0,
    cancel=None,
    resolver=None,
) -> YouTubeLiveResolveResult | None:
    """Proactively re-resolve *source_url* when *current_hls_url* is within *margin_seconds* of expiry.

    Returns ``None`` when *current_hls_url* is still fresh (zero upstream requests).
    Returns a fresh :class:`YouTubeLiveResolveResult` (bypassing stale cache) when refresh is needed.
    """
    current = str(current_hls_url or "").strip()
    if current and not needs_proactive_refresh(current, margin_seconds=margin_seconds, now=now):
        return None
    if _is_cancelled(cancel):
        return YouTubeLiveResolveResult(
            ok=False,
            video_id=extract_youtube_video_id(source_url),
            error="已取消解析",
        )
    if resolver is None:
        return resolve_youtube_live_hls(
            source_url,
            proxy=proxy,
            timeout_sec=timeout_sec,
            cancel=cancel,
            use_cache=False,
        )
    res = resolver(
        source_url,
        proxy=proxy,
        timeout_sec=timeout_sec,
        cancel=cancel,
        use_cache=False,
    )
    if isinstance(res, YouTubeLiveResolveResult) and res.ok and res.hls_url:
        try:
            live_catalog.validate_public_http_url(res.hls_url, resolve_dns=False)
        except live_catalog.PublicHTTPURLError:
            return YouTubeLiveResolveResult(
                ok=False,
                video_id=res.video_id or extract_youtube_video_id(source_url),
                title=res.title,
                error="直播流地址未通过安全校验",
            )
        if res.expires_at is None:
            parsed_exp = extract_hls_expiry_epoch(res.hls_url)
            if parsed_exp is not None:
                res = replace(res, expires_at=parsed_exp)
    return res


proactive_refresh_youtube_live_hls = refresh_youtube_live_hls_if_needed


class YouTubeHlsProactiveRefresher:
    """Schedules and executes proactive pre-expiry HLS URL refreshes for long-running webcam playback."""

    def __init__(
        self,
        source_url: str,
        current_hls_url: str = "",
        *,
        margin_seconds: float = DEFAULT_PROACTIVE_REFRESH_MARGIN_SEC,
        proxy: str | None = None,
        timeout_sec: float = 10.0,
        resolver=None,
        min_reschedule_sec: float = 5.0,
    ) -> None:
        self._source_url = str(source_url or "").strip()
        self._current_hls_url = str(current_hls_url or "").strip()
        self._margin_seconds = _coerce_margin(margin_seconds)
        self._proxy = proxy
        self._timeout_sec = float(timeout_sec)
        self._resolver = resolver
        self._min_reschedule_sec = max(0.05, float(min_reschedule_sec))
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._timer: threading.Timer | None = None
        self._refresh_count = 0
        self._last_error = ""

    @property
    def source_url(self) -> str:
        return self._source_url

    @property
    def current_hls_url(self) -> str:
        with self._lock:
            return self._current_hls_url

    @property
    def current_expiry_epoch(self) -> float | None:
        return extract_hls_expiry_epoch(self.current_hls_url)

    @property
    def refresh_count(self) -> int:
        with self._lock:
            return self._refresh_count

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    @property
    def is_stopped(self) -> bool:
        return self._stop_event.is_set()

    def update_hls_url(self, hls_url: str) -> float | None:
        cleaned = str(hls_url or "").strip()
        with self._lock:
            self._current_hls_url = cleaned
        return extract_hls_expiry_epoch(cleaned)

    def needs_refresh(self, *, now: float | None = None) -> bool:
        url = self.current_hls_url
        if not url:
            return False
        return needs_proactive_refresh(url, margin_seconds=self._margin_seconds, now=now)

    def seconds_until_refresh(self, *, now: float | None = None) -> float | None:
        url = self.current_hls_url
        if not url:
            return None
        return next_proactive_refresh_delay(url, margin_seconds=self._margin_seconds, now=now)

    def refresh_if_needed(
        self,
        *,
        now: float | None = None,
        force: bool = False,
    ) -> YouTubeLiveResolveResult | None:
        if self._stop_event.is_set():
            return None
        current = self.current_hls_url
        if not force and current and not needs_proactive_refresh(
            current, margin_seconds=self._margin_seconds, now=now
        ):
            return None
        res = refresh_youtube_live_hls_if_needed(
            self._source_url,
            "" if force else current,
            margin_seconds=self._margin_seconds,
            now=now,
            proxy=self._proxy,
            timeout_sec=self._timeout_sec,
            cancel=self._stop_event,
            resolver=self._resolver,
        )
        if res is None:
            return None
        with self._lock:
            if self._stop_event.is_set():
                return res
            if res.ok and res.hls_url:
                self._current_hls_url = res.hls_url
                self._refresh_count += 1
                self._last_error = ""
            else:
                self._last_error = str(res.error or "")
        return res

    def start(
        self,
        on_refreshed=None,
        on_error=None,
        *,
        now_fn=time.time,
    ) -> bool:
        """Arm a daemon timer to refresh the HLS manifest ``margin_seconds`` before expiry."""
        with self._lock:
            if self._stop_event.is_set():
                return False
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            delay = next_proactive_refresh_delay(
                self._current_hls_url,
                margin_seconds=self._margin_seconds,
                now=now_fn(),
            )
            if delay is None:
                return False
            timer = threading.Timer(
                delay,
                self._on_timer,
                args=(on_refreshed, on_error, now_fn),
            )
            timer.daemon = True
            self._timer = timer
            timer.start()
            return True

    def _on_timer(self, on_refreshed, on_error, now_fn) -> None:
        if self._stop_event.is_set():
            return
        res = self.refresh_if_needed(now=now_fn())
        if res is None or self._stop_event.is_set():
            return
        if res.ok and res.hls_url:
            if callable(on_refreshed):
                try:
                    on_refreshed(res)
                except Exception:
                    _LOG.debug("Proactive HLS refresh callback failed", exc_info=True)
            if not self._stop_event.is_set():
                with self._lock:
                    next_delay = next_proactive_refresh_delay(
                        self._current_hls_url,
                        margin_seconds=self._margin_seconds,
                        now=now_fn(),
                        min_delay_seconds=self._min_reschedule_sec,
                    )
                    if next_delay is not None and not self._stop_event.is_set():
                        timer = threading.Timer(
                            next_delay,
                            self._on_timer,
                            args=(on_refreshed, on_error, now_fn),
                        )
                        timer.daemon = True
                        self._timer = timer
                        timer.start()
        elif callable(on_error):
            try:
                on_error(res)
            except Exception:
                _LOG.debug("Proactive HLS refresh error callback failed", exc_info=True)

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            timer = self._timer
            self._timer = None
        if timer is not None:
            timer.cancel()
