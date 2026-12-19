"""Minimalist, pure Music Downloader & CNHiFi Rolling Anti-Overflow Local Downloader.

Exposes strictly two search sources:
1. ``aggregate`` (聚合): multi-platform lossless search + multi-tier quality download
   (128k / 320k / FLAC / Hi-Res / Master-DSD) saved directly to the local music folder.
2. ``cnhifi`` (CNHiFi): Hi-Res / DSD album search & rolling anti-overflow local download
   (repurposing the rolling single-file transfer-locate-delete & remote ZIP HTTP-Range
   extraction mechanism to save lossless files straight to local storage without
   overflowing netdisk quota or local temp caches).

Zero playback engines, zero WASAPI/DoP/DSP consoles, zero recommendation/lyric bloat.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
from typing import Callable, Iterable, Sequence
from urllib.parse import urlsplit

import requests

from ..engines.netdisk import pwd_from_query
from . import archive_extract, music_stream_bridge as MSB, router
from .cnhifi_music_provider import (
    CnhifiMusicProvider,
    cnhifi_item_spec_badge,
    extract_cnhires_item_id,
)
from .free_music_hub import (
    FreeMusicHub,
    FreeMusicTrack,
    HIFI_QUALITY_TIERS,
    ResolvedStream,
)
from .audio_quality import AudioQuality
from .hires_site_template import HiResAlbumDetail, HiResNetdiskMirror, HiResTrack
from .music_providers import CatalogItem

_log = logging.getLogger("cozone.music_downloader")

# Strictly 2 user-facing search sources as requested: 聚合 & CNHiFi.
MUSIC_DOWNLOAD_SOURCES: tuple[tuple[str, str], ...] = (
    ("aggregate", "聚合"),
    ("cnhifi", "CNHiFi"),
)

# Selectable multi-tier audio qualities for aggregation downloads.
MUSIC_QUALITY_TIERS: tuple[tuple[str, str, str], ...] = HIFI_QUALITY_TIERS

DEFAULT_DOWNLOAD_QUALITY: str = "lossless"

_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_HTML_SNIFF_PREFIXES = (
    b"<!doctype",
    b"<html",
    b"<head",
    b"<body",
    b"<?xml",
    b'{"code":',
    b'{"err',
    b'{"error',
    b'{"msg":',
)
_MIN_VALID_AUDIO_BYTES = 16 * 1024
_STREAM_CHUNK_BYTES = 128 * 1024


@dataclass(frozen=True)
class MusicSearchResult:
    source: str
    query: str
    tracks: tuple[FreeMusicTrack, ...] = ()
    albums: tuple[CatalogItem, ...] = ()
    spec_badges: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class MusicDownloadResult:
    ok: bool
    source: str
    title: str
    saved_paths: tuple[Path, ...] = ()
    dest_dir: Path | None = None
    quality_label: str = ""
    codec: str = ""
    source_label: str = ""
    total_bytes: int = 0
    rolling_used: bool = False
    skipped_existing: int = 0
    error: str = ""
    login_hint: str = ""
    cancelled: bool = False


def normalize_source(raw: str | None) -> str:
    val = str(raw or "").strip().lower()
    if val in ("cnhifi", "hifi", "music_cnhifi", "music_sources"):
        return "cnhifi"
    return "aggregate"


def normalize_quality(raw: str | None) -> str:
    val = str(raw or "").strip().lower()
    valid = {tier[0] for tier in MUSIC_QUALITY_TIERS}
    return val if val in valid else DEFAULT_DOWNLOAD_QUALITY


def quality_label(quality: str) -> str:
    q = normalize_quality(quality)
    for key, label, _short in MUSIC_QUALITY_TIERS:
        if key == q:
            return label
    return "无损 FLAC"


def quality_short_badge(quality: str) -> str:
    q = normalize_quality(quality)
    for key, _label, short in MUSIC_QUALITY_TIERS:
        if key == q:
            return short
    return "FLAC"


def sanitize_filename(name: str, *, fallback: str = "audio", max_len: int = 120) -> str:
    clean = _UNSAFE_FILENAME_RE.sub("_", str(name or "").strip())
    clean = re.sub(r"\s+", " ", clean).strip(" .")
    if not clean:
        clean = fallback
    if len(clean) > max_len:
        clean = clean[:max_len].rstrip(" .")
    return clean or fallback


def default_music_download_dir(settings=None) -> Path:
    """Resolve user's music download directory cleanly without touching user settings."""
    if settings is not None:
        custom = str(getattr(settings, "music_download_dir", "") or "").strip()
        if custom:
            return Path(custom)
        out_dir = str(getattr(settings, "output_dir", "") or "").strip()
        if out_dir:
            return Path(out_dir) / "Music"
    return Path.home() / "Downloads" / "COZONE" / "Music"


def _is_stopped(stop) -> bool:
    if stop is None:
        return False
    is_set = getattr(stop, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    if callable(stop):
        return bool(stop())
    return bool(stop)


def _check_stopped(stop) -> None:
    if _is_stopped(stop):
        raise InterruptedError("下载已取消")


def _infer_audio_extension(codec: str, url: str, content_type: str = "") -> str:
    c = str(codec or "").strip().lower().lstrip(".")
    known = {
        "flac",
        "wav",
        "mp3",
        "m4a",
        "aac",
        "ogg",
        "opus",
        "dsf",
        "dff",
        "ape",
        "wv",
        "alac",
        "aiff",
    }
    if c in known:
        return "m4a" if c == "alac" else c
    if c in ("mpeg", "mpga"):
        return "mp3"
    path_ext = Path(urlsplit(str(url or "")).path).suffix.lower().lstrip(".")
    if path_ext in known:
        return path_ext
    ct = str(content_type or "").lower()
    if "flac" in ct:
        return "flac"
    if "wav" in ct:
        return "wav"
    if "mp4" in ct or "aac" in ct or "m4a" in ct:
        return "m4a"
    if "ogg" in ct:
        return "ogg"
    if "opus" in ct:
        return "opus"
    return "mp3"


def _looks_like_error_payload(head: bytes, content_type: str = "") -> bool:
    ct = str(content_type or "").lower()
    if "text/html" in ct or "application/json" in ct or "text/plain" in ct:
        return True
    stripped = bytes(head or b"").lstrip()[:64].lower()
    return any(stripped.startswith(p) for p in _HTML_SNIFF_PREFIXES)


def _unique_dest_path(dest_dir: Path, stem: str, ext: str) -> Path:
    clean_ext = ext.lstrip(".") or "flac"
    cand = dest_dir / f"{stem}.{clean_ext}"
    if not cand.exists():
        return cand
    for n in range(2, 1000):
        alt = dest_dir / f"{stem} ({n}).{clean_ext}"
        if not alt.exists():
            return alt
    return dest_dir / f"{stem}_{int(time.time())}.{clean_ext}"


def _build_track_filename(track: FreeMusicTrack, stream: ResolvedStream, content_type: str = "") -> tuple[str, str]:
    artist = sanitize_filename(track.artist, fallback="", max_len=48)
    title = sanitize_filename(track.title, fallback="track", max_len=72)
    ext = _infer_audio_extension(stream.codec, stream.url, content_type)
    badge = sanitize_filename(stream.badge_text or quality_short_badge(stream.actual_quality), fallback="", max_len=24)
    base = f"{artist} - {title}" if artist else title
    stem = f"{base} [{badge}]" if badge else base
    return sanitize_filename(stem, fallback=title, max_len=140), ext


def _stream_url_to_file(
    url: str,
    dest_path: Path,
    *,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    stop=None,
    on_progress: Callable[[int, int], None] | None = None,
    http_session: requests.Session | None = None,
    timeout: float = 25.0,
    min_bytes: int = _MIN_VALID_AUDIO_BYTES,
) -> tuple[int, str]:
    """Stream *url* atomically to *dest_path* via a sibling ``.part`` file."""
    _check_stopped(stop)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(f".{dest_path.name}.part")
    own_sess = http_session is None
    sess = http_session if http_session is not None else requests.Session()
    if own_sess:
        sess.trust_env = False
        if proxy:
            sess.proxies = {"http": proxy, "https": proxy}

    req_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
    if headers:
        req_headers.update({str(k): str(v) for k, v in headers.items() if k and v is not None})

    written = 0
    content_type = ""
    try:
        with sess.get(url, headers=req_headers, stream=True, timeout=timeout, allow_redirects=True) as resp:
            if resp.status_code >= 400:
                raise RuntimeError(f"音频直链返回 HTTP {resp.status_code}")
            content_type = str(resp.headers.get("Content-Type", "") or "")
            total = 0
            try:
                total = max(0, int(resp.headers.get("Content-Length", "0") or 0))
            except ValueError:
                total = 0

            first_chunk_checked = False
            with open(part_path, "wb") as fp:
                for chunk in resp.iter_content(chunk_size=_STREAM_CHUNK_BYTES):
                    _check_stopped(stop)
                    if not chunk:
                        continue
                    if not first_chunk_checked:
                        first_chunk_checked = True
                        if _looks_like_error_payload(chunk[:128], content_type):
                            raise RuntimeError("返回内容为网页/错误响应而非有效音频文件")
                    fp.write(chunk)
                    written += len(chunk)
                    if callable(on_progress):
                        try:
                            on_progress(written, total)
                        except Exception:  # noqa: BLE001
                            pass

        if written < max(1, int(min_bytes)):
            raise RuntimeError(f"下载文件过小（{written} 字节），疑似无效或受限音频")

        os.replace(part_path, dest_path)
        return written, content_type
    except BaseException:
        try:
            if part_path.exists():
                part_path.unlink()
        except OSError:
            pass
        raise
    finally:
        if own_sess:
            try:
                sess.close()
            except Exception:  # noqa: BLE001
                pass


def build_cnhifi_album_detail(
    meta: dict[str, object],
    *,
    item: CatalogItem | None = None,
    item_id: str = "",
) -> HiResAlbumDetail:
    """Convert ``CnhifiMusicProvider.detail_metadata`` dict into ``HiResAlbumDetail``."""
    raw_mirrors_obj = meta.get("mirrors")
    raw_mirrors = list(raw_mirrors_obj) if isinstance(raw_mirrors_obj, (list, tuple)) else []
    mirrors: list[HiResNetdiskMirror] = []
    default_unzip = str(meta.get("unzip_password") or "").strip()
    for m in raw_mirrors:
        if isinstance(m, HiResNetdiskMirror):
            mirrors.append(m)
            continue
        if not isinstance(m, dict):
            continue
        url = str(m.get("url") or "").strip()
        if not url:
            continue
        plat = str(m.get("platform") or "").strip().lower() or "netdisk"
        plat_label = str(m.get("platform_label") or plat).strip()
        mirrors.append(
            HiResNetdiskMirror(
                platform=plat,
                platform_label=plat_label,
                url=url,
                access_code=str(m.get("access_code") or "").strip() or pwd_from_query(url),
                unzip_password=str(m.get("unzip_password") or default_unzip).strip(),
                note=str(m.get("note") or "").strip(),
                vip_required=bool(m.get("vip_required", False)),
            )
        )

    raw_tracks_obj = meta.get("tracks")
    raw_tracks = list(raw_tracks_obj) if isinstance(raw_tracks_obj, (list, tuple)) else []
    tracks: list[HiResTrack] = []
    for idx, t in enumerate(raw_tracks, start=1):
        if isinstance(t, HiResTrack):
            tracks.append(t)
        elif isinstance(t, dict):
            tracks.append(
                HiResTrack(
                    index=int(t.get("index") or idx),
                    title=str(t.get("title") or t.get("name") or f"Track {idx}").strip(),
                    duration_sec=int(t.get("duration_sec") or 0),
                    spec=str(t.get("spec") or "").strip(),
                )
            )
        elif isinstance(t, str) and t.strip():
            tracks.append(HiResTrack(index=idx, title=t.strip()))

    resolved_id = (
        str(item_id or "").strip()
        or (str(item.item_id) if item is not None else "")
        or extract_cnhires_item_id(str(meta.get("source_url") or ""))
    )
    item_artist = ", ".join(item.creators) if item is not None and item.creators else ""
    title = str(meta.get("title") or (item.title if item is not None else "") or "CNHiFi 专辑").strip()
    artist = str(meta.get("artist") or item_artist or "").strip()
    spec_badge = str(meta.get("spec_badge") or "").strip()
    if not spec_badge and item is not None:
        spec_badge = cnhifi_item_spec_badge(item)
    raw_q = meta.get("quality")
    q_obj: AudioQuality | None = raw_q if isinstance(raw_q, AudioQuality) else None

    return HiResAlbumDetail(
        site_id="cnhifi_music",
        item_id=resolved_id,
        title=title,
        artist=artist,
        cover_url=str(meta.get("cover_url") or (item.artwork_url if item is not None else "") or "").strip(),
        source_url=str(meta.get("source_url") or (item.source_url if item is not None else "") or "").strip(),
        spec_badge=spec_badge,
        quality=q_obj,
        release_info=str(meta.get("release_info") or "").strip(),
        description=str(meta.get("description") or "").strip(),
        tracks=tuple(tracks),
        audition_url="",  # Playback intentionally removed
        mirrors=tuple(mirrors),
        vip_required=bool(meta.get("vip_required", False)),
        vip_note=str(meta.get("vip_note") or "").strip(),
    )


def search_music(
    source: str,
    query: str,
    *,
    limit: int = 30,
    hub: FreeMusicHub | None = None,
    cnhifi_provider: CnhifiMusicProvider | None = None,
    stop=None,
    proxy: str | None = None,
) -> MusicSearchResult:
    """Search either ``aggregate`` (聚合) or ``cnhifi`` (CNHiFi)."""
    src = normalize_source(source)
    kw = str(query or "").strip()
    if not kw:
        return MusicSearchResult(source=src, query="", warnings=("请输入歌名、歌手或专辑关键词。",))

    _check_stopped(stop)
    cap = max(1, min(int(limit or 30), 60))

    if src == "aggregate":
        active_hub = hub if hub is not None else FreeMusicHub()
        tracks = active_hub.search_tracks(kw, limit=cap, stop=stop)
        warnings: tuple[str, ...] = () if tracks else ("未在聚合音乐源中找到匹配歌曲，请换个关键词重试。",)
        return MusicSearchResult(
            source="aggregate",
            query=kw,
            tracks=tuple(tracks),
            warnings=warnings,
        )

    # CNHiFi source: supports direct album URL/ID paste OR keyword search.
    prov = cnhifi_provider if cnhifi_provider is not None else CnhifiMusicProvider(allow_public_search=True)
    direct_id = extract_cnhires_item_id(kw)
    if direct_id:
        meta = prov.detail_metadata(direct_id, cancel=stop, proxy=proxy)
        title = str(meta.get("title") or f"CNHiFi 专辑 {direct_id}").strip()
        artist = str(meta.get("artist") or "").strip()
        spec = str(meta.get("spec_badge") or "").strip()
        item = CatalogItem(
            provider_id="cnhifi_music",
            item_id=direct_id,
            kind="music",
            title=title,
            creators=((artist,) if artist else ()),
            source_url=str(meta.get("source_url") or kw).strip(),
            artwork_url=str(meta.get("cover_url") or "").strip(),
        )
        return MusicSearchResult(
            source="cnhifi",
            query=kw,
            albums=(item,),
            spec_badges=(spec or cnhifi_item_spec_badge(item),),
            warnings=(),
        )

    page = prov.search(kw, limit=cap, cancel=stop, proxy=proxy, allow_public=True)
    albums = tuple(page.items or ())
    badges = tuple(cnhifi_item_spec_badge(it) for it in albums)
    warns = tuple(page.warnings or ())
    if not albums and not warns:
        warns = ("CNHiFi 暂无匹配专辑，请尝试简化歌手或专辑名称。",)
    return MusicSearchResult(
        source="cnhifi",
        query=kw,
        albums=albums,
        spec_badges=badges,
        warnings=warns,
    )


def fetch_cnhifi_detail(
    item_or_id: CatalogItem | str,
    *,
    cnhifi_provider: CnhifiMusicProvider | None = None,
    stop=None,
    proxy: str | None = None,
) -> HiResAlbumDetail:
    prov = cnhifi_provider if cnhifi_provider is not None else CnhifiMusicProvider(allow_public_search=True)
    meta = prov.detail_metadata(item_or_id, cancel=stop, proxy=proxy)
    item = item_or_id if isinstance(item_or_id, CatalogItem) else None
    item_id = "" if item is not None else str(item_or_id or "").strip()
    return build_cnhifi_album_detail(meta, item=item, item_id=item_id)


def download_aggregated_track(
    track: FreeMusicTrack,
    *,
    quality: str = DEFAULT_DOWNLOAD_QUALITY,
    dest_dir: Path | str | None = None,
    settings=None,
    hub: FreeMusicHub | None = None,
    stop=None,
    on_progress: Callable[[int, int, str], None] | None = None,
    http_session: requests.Session | None = None,
    min_bytes: int = _MIN_VALID_AUDIO_BYTES,
) -> MusicDownloadResult:
    """Resolve and directly save an aggregated track at the requested quality tier."""
    req_q = normalize_quality(quality)
    target_dir = Path(dest_dir) if dest_dir is not None else default_music_download_dir(settings)
    active_hub = hub if hub is not None else FreeMusicHub()

    def _emit(done: int, total: int, msg: str) -> None:
        if callable(on_progress):
            try:
                on_progress(done, total, msg)
            except Exception:  # noqa: BLE001
                pass

    try:
        _check_stopped(stop)
        _emit(0, 0, f"正在解析「{quality_label(req_q)}」直链…")
        stream = active_hub.resolve_stream(track, quality=req_q, stop=stop)
        _check_stopped(stop)

        stem, ext = _build_track_filename(track, stream)
        target_dir.mkdir(parents=True, exist_ok=True)
        existing_exact = target_dir / f"{stem}.{ext}"
        if existing_exact.is_file() and existing_exact.stat().st_size >= min_bytes:
            size_now = existing_exact.stat().st_size
            _emit(size_now, size_now, "本地已存在完整文件")
            return MusicDownloadResult(
                ok=True,
                source="aggregate",
                title=track.title,
                saved_paths=(existing_exact,),
                dest_dir=target_dir,
                quality_label=stream.badge_text or quality_label(stream.actual_quality),
                codec=stream.codec or ext,
                source_label=stream.source_label or track.source_label,
                total_bytes=size_now,
                skipped_existing=1,
            )

        out_path = _unique_dest_path(target_dir, stem, ext)
        q_txt = stream.badge_text or quality_label(stream.actual_quality)
        _emit(0, 0, f"正在下载 [{q_txt}]…")

        def _cb(done: int, total: int) -> None:
            if total > 0:
                pct = min(100, int(done * 100 / total))
                _emit(done, total, f"下载中 {pct}% ({done / 1048576:.1f}/{total / 1048576:.1f} MB)")
            else:
                _emit(done, 0, f"下载中 {done / 1048576:.1f} MB")

        written, _ct = _stream_url_to_file(
            stream.url,
            out_path,
            headers=dict(stream.headers or {}),
            stop=stop,
            on_progress=_cb,
            http_session=http_session,
            min_bytes=min_bytes,
        )
        _emit(written, written, f"已保存：{out_path.name}")
        return MusicDownloadResult(
            ok=True,
            source="aggregate",
            title=track.title,
            saved_paths=(out_path,),
            dest_dir=target_dir,
            quality_label=q_txt,
            codec=stream.codec or ext,
            source_label=stream.source_label or track.source_label,
            total_bytes=written,
        )
    except InterruptedError:
        return MusicDownloadResult(
            ok=False,
            source="aggregate",
            title=track.title,
            dest_dir=target_dir,
            error="已取消下载",
            cancelled=True,
        )
    except Exception as exc:  # noqa: BLE001
        return MusicDownloadResult(
            ok=False,
            source="aggregate",
            title=track.title,
            dest_dir=target_dir,
            error=str(exc) or type(exc).__name__,
        )


def _album_folder_name(detail: HiResAlbumDetail) -> str:
    artist = sanitize_filename(detail.artist, fallback="", max_len=40)
    title = sanitize_filename(detail.title, fallback="CNHiFi专辑", max_len=72)
    spec = sanitize_filename(detail.spec_badge, fallback="", max_len=28)
    base = f"{artist} - {title}" if artist and artist.lower() not in title.lower() else title
    if spec:
        return sanitize_filename(f"{base} [{spec}]", fallback=base, max_len=120)
    return base


def _select_indices(total: int, selected_indices: Sequence[int] | None) -> list[int]:
    if total <= 0:
        return []
    if selected_indices is None:
        return list(range(total))
    picked = sorted({int(i) for i in selected_indices if 0 <= int(i) < total})
    return picked if picked else list(range(total))


def download_cnhifi_album_rolling(
    detail: HiResAlbumDetail,
    *,
    dest_dir: Path | str | None = None,
    selected_indices: Sequence[int] | None = None,
    preferred_platforms: Iterable[str] = (),
    settings=None,
    stop=None,
    on_progress: Callable[[int, int, int, int, str], None] | None = None,
    list_files_fn=None,
    resolver_factory=None,
    http_range_get=None,
    http_session: requests.Session | None = None,
    download_fn=None,
    min_bytes: int = 1024,
) -> MusicDownloadResult:
    """Download a CNHiFi Hi-Res album locally using the rolling anti-overflow mechanism.

    How rolling anti-overflow local download works:
    - **Path A (Unpacked audio files in netdisk share)**: resolves ONE file at a time via
      ``_resolve_cdn_link_with_mirrors`` (which temporarily transfers only that single track
      into ``/COZONE临时转存``, gets the CDN download link, and IMMEDIATELY deletes the cloud
      temp copy in ``finally``), then streams that single track straight into ``album_dir``.
      Cloud storage footprint never exceeds a single track!
    - **Path B (Remote ``.zip`` archive in netdisk share)**: obtains a rolling CDN link
      (cleaning cloud temp copy immediately), inspects the ZIP central directory via HTTP
      Range EOCD, and extracts ONE audio track at a time via ``unpack_single_zip_track_via_range``
      into an ephemeral scratch dir, moving each finished lossless track into ``album_dir``
      and wiping its staging copy before starting the next track. Zero cloud overflow AND
      zero local temp cache bloat!
    - **Path C (``.rar`` / ``.7z`` archive or ZIP Range fallback)**: downloads via rolling
      CDN link into a temporary folder, unpacks with the auto-extracted ``unzip_password``,
      moves extracted audio files into ``album_dir``, and immediately removes the temporary
      archive in ``finally``.
    """
    base_dir = Path(dest_dir) if dest_dir is not None else default_music_download_dir(settings)
    album_dir = base_dir / _album_folder_name(detail)

    def _emit(done_t: int, total_t: int, cur_b: int, total_b: int, msg: str) -> None:
        if callable(on_progress):
            try:
                on_progress(done_t, total_t, cur_b, total_b, msg)
            except Exception:  # noqa: BLE001
                pass

    if not detail.mirrors:
        hint = "cnhifi" if detail.vip_required else ""
        msg = (
            detail.vip_note
            or "该专辑网盘镜像需要登录 CNHiFi 会员账号后获取提取码。"
            if detail.vip_required
            else "该专辑暂无可用的网盘镜像链接。"
        )
        return MusicDownloadResult(
            ok=False,
            source="cnhifi",
            title=detail.title,
            dest_dir=album_dir,
            error=msg,
            login_hint=hint,
        )

    ranked = MSB._rank_mirrors(detail.mirrors, preferred_platforms=preferred_platforms, settings=settings)
    last_error = ""
    last_login_hint = ""

    try:
        for mirror in ranked:
            _check_stopped(stop)
            plat = mirror.platform.lower()
            plat_label = mirror.platform_label or plat
            cookie_spec = MSB._safe_cookie_spec(settings, plat)
            has_auth = MSB.has_netdisk_auth(settings, plat)
            access_code = str(mirror.access_code or "").strip() or pwd_from_query(mirror.url)

            cooled, _rem_s = MSB.is_netdisk_provider_cooled_down(plat)
            if cooled:
                last_error = MSB.format_netdisk_rate_limit_message(plat, MSB._get_netdisk_cooldown_duration(plat))
                _emit(0, 0, 0, 0, last_error)
                continue

            if (
                settings is not None
                and not has_auth
                and plat not in MSB.LOGIN_FREE_PLATFORMS
                and list_files_fn is None
                and resolver_factory is None
            ):
                last_error = f"{plat_label} 尚未登录，无法启用滚动防爆下载"
                last_login_hint = plat
                continue

            proxy_candidates = (
                [MSB._safe_proxy_for(settings, plat)]
                if (list_files_fn is not None or resolver_factory is not None)
                else MSB._candidate_proxies_for(settings, plat)
            )

            for p_idx, proxy in enumerate(proxy_candidates):
                _check_stopped(stop)
                try:
                    _emit(
                        0,
                        0,
                        0,
                        0,
                        f"正在连接{plat_label}读取原盘文件列表…" if p_idx == 0 else f"正在通过代理重试{plat_label}…",
                    )
                    preview = MSB._call_list_files(
                        list_files_fn,
                        mirror.url,
                        access_code,
                        cookie_spec=cookie_spec,
                        proxy=proxy,
                        stop=stop,
                        resolver_factory=resolver_factory,
                        platform=plat,
                    )
                    files = list(getattr(preview, "files", ()) or ())
                    if not files:
                        last_error = f"{plat_label} 分享目录为空"
                        break

                    album_dir.mkdir(parents=True, exist_ok=True)

                    # ---- Path A: Unpacked audio files in share (strict 1-by-1 rolling transfer-download-delete)
                    audio_files = [
                        f
                        for f in files
                        if not getattr(f, "is_dir", False) and MSB._ext_of(f.name) in MSB.ALL_AUDIO_EXTS
                    ]
                    if audio_files:
                        indices = _select_indices(len(audio_files), selected_indices)
                        saved: list[Path] = []
                        total_written = 0
                        skipped = 0
                        total_n = len(indices)

                        for pos, idx in enumerate(indices, start=1):
                            _check_stopped(stop)
                            nf = audio_files[idx]
                            safe_name = sanitize_filename(Path(nf.name).stem, fallback=f"track_{pos:02d}")
                            ext = MSB._ext_of(nf.name) or "flac"
                            out_path = album_dir / f"{safe_name}.{ext}"
                            known_sz = max(0, int(getattr(nf, "size", 0) or 0))
                            if out_path.is_file() and out_path.stat().st_size >= max(min_bytes, int(known_sz * 0.95)):
                                saved.append(out_path)
                                total_written += out_path.stat().st_size
                                skipped += 1
                                _emit(pos, total_n, out_path.stat().st_size, out_path.stat().st_size, f"已跳过本地已有 ({pos}/{total_n})：{out_path.name}")
                                continue

                            _emit(pos - 1, total_n, 0, known_sz, f"滚动防爆转存 ({pos}/{total_n} · 零占网盘)：{nf.name}")
                            cdn_url, cdn_headers, _cdn_mirrors = MSB._resolve_cdn_link_with_mirrors(
                                plat,
                                mirror.url,
                                access_code,
                                nf,
                                cookie_spec=cookie_spec,
                                proxy=proxy,
                                stop=stop,
                                resolver_factory=resolver_factory,
                                use_session_cache=False,
                            )

                            def _track_cb(done_b: int, tot_b: int, _p=pos, _n=total_n, _fn=nf.name) -> None:
                                eff_tot = tot_b or known_sz
                                pct = f" {min(100, int(done_b * 100 / eff_tot))}%" if eff_tot > 0 else ""
                                _emit(_p - 1, _n, done_b, eff_tot, f"滚动下载 ({_p}/{_n}){pct}：{_fn}")

                            if callable(download_fn):
                                download_fn(cdn_url, out_path, cdn_headers)
                                written = out_path.stat().st_size if out_path.is_file() else 0
                            else:
                                written, _ct = _stream_url_to_file(
                                    cdn_url,
                                    out_path,
                                    headers=cdn_headers,
                                    proxy=proxy,
                                    stop=stop,
                                    on_progress=_track_cb,
                                    http_session=http_session,
                                    min_bytes=min_bytes,
                                )
                            saved.append(out_path)
                            total_written += written
                            _emit(pos, total_n, written, written, f"已落盘 ({pos}/{total_n} · 云盘临时文件已清理)：{out_path.name}")

                        return MusicDownloadResult(
                            ok=True,
                            source="cnhifi",
                            title=detail.title,
                            saved_paths=tuple(saved),
                            dest_dir=album_dir,
                            quality_label=detail.spec_badge or "Hi-Res 原盘",
                            codec=MSB._ext_of(saved[0].name) if saved else "",
                            source_label=f"CNHiFi · {plat_label}（滚动防爆）",
                            total_bytes=total_written,
                            rolling_used=True,
                            skipped_existing=skipped,
                        )

                    # ---- Path B & C: Archive (.zip / .rar / .7z) inside netdisk share
                    archives = [
                        f
                        for f in files
                        if not getattr(f, "is_dir", False) and MSB._ext_of(f.name) in MSB.ARCHIVE_EXTS
                    ]
                    if archives:
                        archives.sort(key=lambda f: (MSB._ext_of(f.name) != "zip", -int(getattr(f, "size", 0) or 0)))
                        arch = archives[0]
                        arch_ext = MSB._ext_of(arch.name)
                        arch_size = max(0, int(getattr(arch, "size", 0) or 0))
                        share_base = router.unwrap_share_url(str(mirror.url or "").strip()).split("?", 1)[0]
                        arch_id = str(getattr(arch, "fid", "") or getattr(arch, "token", "") or arch.name)
                        cache_ident = f"{plat}|{share_base}|{arch_id}|{arch_size}"

                        _emit(0, 0, 0, arch_size, f"正在获取{plat_label}滚动直链（自动清理云盘临时转存）…")
                        cdn_url, cdn_headers, cdn_mirrors = MSB._resolve_cdn_link_with_mirrors(
                            plat,
                            mirror.url,
                            access_code,
                            arch,
                            cookie_spec=cookie_spec,
                            proxy=proxy,
                            stop=stop,
                            resolver_factory=resolver_factory,
                        )
                        eff_workers = MSB.effective_netdisk_max_workers([cdn_url, *cdn_mirrors], provider=plat)

                        # Path B: Remote .zip HTTP Range EOCD track-by-track rolling extraction to album_dir
                        if arch_ext == "zip":
                            _emit(0, 0, 0, 0, "正在远程读取 ZIP 曲目表（免整包缓存）…")
                            zip_tracks: list[dict[str, object]] = []
                            try:
                                zip_tracks = MSB.inspect_remote_zip_tracks(
                                    cdn_url,
                                    headers=cdn_headers,
                                    http_range_get=http_range_get,
                                    proxy=proxy,
                                    file_size=arch_size,
                                    stop=stop,
                                    provider=plat,
                                )
                            except MSB.NetdiskRateLimitError:
                                raise
                            except Exception:  # noqa: BLE001
                                zip_tracks = []

                            audio_entries = [e for e in zip_tracks if e.get("is_audio")]
                            if audio_entries:
                                indices = _select_indices(len(audio_entries), selected_indices)
                                saved_zip: list[Path] = []
                                total_written = 0
                                skipped = 0
                                total_n = len(indices)
                                range_ok = True
                                scratch_root = Path(tempfile.mkdtemp(prefix="cz_rolling_zip_", dir=str(album_dir)))
                                try:
                                    for pos, idx in enumerate(indices, start=1):
                                        _check_stopped(stop)
                                        entry = audio_entries[idx]
                                        raw_base = str(entry.get("basename") or Path(str(entry.get("name") or "")).name)
                                        safe_stem = sanitize_filename(Path(raw_base).stem, fallback=f"track_{pos:02d}")
                                        ext = MSB._ext_of(raw_base) or "flac"
                                        final_path = album_dir / f"{safe_stem}.{ext}"
                                        raw_sz = entry.get("size")
                                        uncomp_sz = max(0, int(raw_sz) if isinstance(raw_sz, (int, float, str)) else 0)
                                        if final_path.is_file() and final_path.stat().st_size >= max(min_bytes, int(uncomp_sz * 0.95)):
                                            saved_zip.append(final_path)
                                            total_written += final_path.stat().st_size
                                            skipped += 1
                                            _emit(pos, total_n, final_path.stat().st_size, final_path.stat().st_size, f"已跳过本地已有 ({pos}/{total_n})：{final_path.name}")
                                            continue

                                        _emit(pos - 1, total_n, 0, uncomp_sz, f"滚动切片抽取 ({pos}/{total_n} · 零缓存溢出)：{raw_base}")
                                        track_stage = scratch_root / f"t_{pos}"
                                        try:
                                            unpacked = MSB.unpack_single_zip_track_via_range(
                                                cdn_url,
                                                zip_tracks,
                                                detail=detail,
                                                track_index=idx,
                                                filename=arch.name,
                                                headers=cdn_headers,
                                                mirror_urls=cdn_mirrors,
                                                unzip_password=mirror.unzip_password,
                                                cache_identity=cache_ident,
                                                staging_dir=track_stage,
                                                cinema_proxy=None,
                                                stop=stop,
                                                http_range_get=http_range_get,
                                                proxy=proxy,
                                                on_status=lambda m, _p=pos, _n=total_n: _emit(_p - 1, _n, 0, uncomp_sz, m),
                                                max_workers=eff_workers,
                                                provider=plat,
                                            )
                                            src_file = Path(str(unpacked.get("local_path") or ""))
                                            if not src_file.is_file():
                                                raise RuntimeError("切片抽取未生成有效本地文件")
                                            shutil.move(str(src_file), str(final_path))
                                            sz = final_path.stat().st_size
                                            saved_zip.append(final_path)
                                            total_written += sz
                                            _emit(pos, total_n, sz, sz, f"已落盘 ({pos}/{total_n})：{final_path.name}")
                                        except MSB.NetdiskRateLimitError:
                                            raise
                                        except Exception as slice_exc:  # noqa: BLE001
                                            if "密码" in str(slice_exc) or "分卷" in str(slice_exc):
                                                raise
                                            _log.debug("ZIP Range single-track download fell back to full unpack: %s", slice_exc)
                                            range_ok = False
                                            break
                                        finally:
                                            shutil.rmtree(track_stage, ignore_errors=True)
                                finally:
                                    shutil.rmtree(scratch_root, ignore_errors=True)

                                if range_ok and saved_zip:
                                    return MusicDownloadResult(
                                        ok=True,
                                        source="cnhifi",
                                        title=detail.title,
                                        saved_paths=tuple(saved_zip),
                                        dest_dir=album_dir,
                                        quality_label=detail.spec_badge or "Hi-Res 原盘",
                                        codec=MSB._ext_of(saved_zip[0].name) if saved_zip else "",
                                        source_label=f"CNHiFi · {plat_label}（滚动切片防爆）",
                                        total_bytes=total_written,
                                        rolling_used=True,
                                        skipped_existing=skipped,
                                    )

                        # Path C: Rolling full-archive download -> auto-password unpack -> immediate archive cleanup
                        tmp_unpack = Path(tempfile.mkdtemp(prefix="cz_rolling_arch_", dir=str(album_dir)))
                        try:
                            arch_local = tmp_unpack / sanitize_filename(Path(arch.name).stem, fallback="album")
                            arch_local = arch_local.with_suffix(f".{arch_ext}")

                            def _arch_cb(done_b: int, tot_b: int) -> None:
                                eff_tot = tot_b or arch_size
                                pct = f" {min(100, int(done_b * 100 / eff_tot))}%" if eff_tot > 0 else ""
                                _emit(0, 1, done_b, eff_tot, f"滚动下载原盘压缩包{pct}（解压后自动删临时包）：{arch.name}")

                            if callable(download_fn):
                                download_fn(cdn_url, arch_local, cdn_headers)
                            else:
                                _stream_url_to_file(
                                    cdn_url,
                                    arch_local,
                                    headers=cdn_headers,
                                    proxy=proxy,
                                    stop=stop,
                                    on_progress=_arch_cb,
                                    http_session=http_session,
                                    min_bytes=min_bytes,
                                )

                            _emit(0, 1, arch_size, arch_size, "正在自动解压无损曲目并清理临时压缩包…")
                            extract_out = tmp_unpack / "out"
                            pwds = [p for p in (mirror.unzip_password,) if p]
                            _dest, _cnt, _used = archive_extract.extract_archive_with_passwords(
                                arch_local,
                                extract_out,
                                passwords=pwds,
                            )
                            extracted_audio = sorted(
                                p
                                for p in extract_out.rglob("*")
                                if p.is_file() and MSB._ext_of(p.name) in MSB.ALL_AUDIO_EXTS
                            )
                            if not extracted_audio:
                                raise RuntimeError("压缩包解压完成，但未在其中找到音频文件")

                            indices = _select_indices(len(extracted_audio), selected_indices)
                            saved_arch: list[Path] = []
                            total_written = 0
                            for pos, idx in enumerate(indices, start=1):
                                src_p = extracted_audio[idx]
                                dst_p = _unique_dest_path(
                                    album_dir,
                                    sanitize_filename(src_p.stem, fallback=f"track_{pos:02d}"),
                                    MSB._ext_of(src_p.name) or "flac",
                                )
                                shutil.move(str(src_p), str(dst_p))
                                saved_arch.append(dst_p)
                                total_written += dst_p.stat().st_size

                            _emit(len(saved_arch), len(saved_arch), total_written, total_written, f"已保存 {len(saved_arch)} 首无损音轨（临时压缩包已清理）")
                            return MusicDownloadResult(
                                ok=True,
                                source="cnhifi",
                                title=detail.title,
                                saved_paths=tuple(saved_arch),
                                dest_dir=album_dir,
                                quality_label=detail.spec_badge or "Hi-Res 原盘",
                                codec=MSB._ext_of(saved_arch[0].name) if saved_arch else "",
                                source_label=f"CNHiFi · {plat_label}（滚动解压防爆）",
                                total_bytes=total_written,
                                rolling_used=True,
                            )
                        finally:
                            shutil.rmtree(tmp_unpack, ignore_errors=True)

                    last_error = f"{plat_label} 分享目录中未找到音频或压缩包文件"
                    break
                except InterruptedError:
                    raise
                except MSB.NetdiskRateLimitError as exc:
                    last_error = MSB.format_netdisk_rate_limit_message(plat, exc.cooldown_s or MSB.NETDISK_COOLDOWN_DEFAULT_S)
                    break
                except Exception as exc:  # noqa: BLE001
                    last_error = str(exc) or type(exc).__name__
                    continue
    except InterruptedError:
        return MusicDownloadResult(
            ok=False,
            source="cnhifi",
            title=detail.title,
            dest_dir=album_dir,
            error="已取消下载",
            cancelled=True,
        )

    return MusicDownloadResult(
        ok=False,
        source="cnhifi",
        title=detail.title,
        dest_dir=album_dir,
        error=last_error or "所有网盘镜像均暂不可用，请确认网盘账号登录状态后重试。",
        login_hint=last_login_hint,
    )


__all__ = [
    "DEFAULT_DOWNLOAD_QUALITY",
    "MUSIC_DOWNLOAD_SOURCES",
    "MUSIC_QUALITY_TIERS",
    "MusicDownloadResult",
    "MusicSearchResult",
    "build_cnhifi_album_detail",
    "default_music_download_dir",
    "download_aggregated_track",
    "download_cnhifi_album_rolling",
    "fetch_cnhifi_detail",
    "normalize_quality",
    "normalize_source",
    "quality_label",
    "quality_short_badge",
    "sanitize_filename",
    "search_music",
]
