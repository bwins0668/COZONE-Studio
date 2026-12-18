"""Resolve YouTube live / webcam URLs to native HLS (.m3u8) streams via built-in extractor.

Used by LiveHubPage so Famelack's 3,812 global webcams, 607 YouTube live TV channels,
and curated regional YouTube live streams play 100% natively inside CinemaPlayerWidget
(hardware-accelerated 1080p + audio, fullscreen, PiP, recording, proxy support) with
zero embedded browser overhead.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import logging
import re
import threading
import time
from urllib.parse import parse_qs, urlsplit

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


def _cache_get(key: tuple[str, str]) -> YouTubeLiveResolveResult | None:
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry is None:
            return None
        expires_at, res = entry
        if now >= expires_at:
            _CACHE.pop(key, None)
            return None
        _CACHE.move_to_end(key)
        return res


def _cache_put(key: tuple[str, str], res: YouTubeLiveResolveResult, ttl: float) -> None:
    expires_at = time.monotonic() + max(5.0, float(ttl))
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
    )
    if use_cache:
        _cache_put(cache_key, res, _LIVE_CACHE_TTL_SEC)
    return res
