"""Pure Multi-Platform Aggregate Music Downloader for COZONE.

Focused single-purpose aggregate downloader (CNHiFi & playback engines completely removed):
- Multi-platform parallel search (QQ / NetEase / Kugou / Kuwo / Migu / IA) with fast
  first-wave streaming callback and direct NetEase / QQ playlist & album URL loading.
- Selectable 5-tier audio quality download (128k / 320k / FLAC / Hi-Res / Master-DSD)
  with transparent downgrade reporting.
- Resilient streaming download: HTTP Range resume across transient drops, magic-byte audio
  format verification, VIP 30s preview/HTML rejection, and automatic cross-tier /
  cross-source fallback.
- Pure-Python zero-dependency FLAC (Vorbis Comment + Front Cover PICTURE) and MP3
  (ID3v2.3 UTF-16LE + APIC) metadata & cover-art auto-embedding.
- True concurrent download queue (default 3 parallel workers) with per-task progress,
  live speed (bytes/sec), individual cancel, retry, and smart existing-file skip.
"""
from __future__ import annotations

from collections import Counter, OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
import errno
import importlib
import inspect
import logging
import os
from pathlib import Path
import re
import ssl
import struct
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import urlsplit
import uuid

if TYPE_CHECKING:
    import requests
    from .free_music_hub import FreeMusicHub, FreeMusicTrack, ResolvedStream
    from .qing_gateway import (
        is_kuwo_sycdn_host,
        is_kuwo_sycdn_san_error,
        is_tls_san_mismatch_error,
    )

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "requests": ("requests", ""),
    "HTTPAdapter": ("requests.adapters", "HTTPAdapter"),
    "FreeMusicHub": (".free_music_hub", "FreeMusicHub"),
    "FreeMusicTrack": (".free_music_hub", "FreeMusicTrack"),
    "HIFI_QUALITY_TIERS": (".free_music_hub", "HIFI_QUALITY_TIERS"),
    "ResolvedStream": (".free_music_hub", "ResolvedStream"),
    "_is_playlist_input": (".free_music_hub", "_is_playlist_input"),
    "PublicHTTPURLError": (".live_catalog", "PublicHTTPURLError"),
    "validate_public_http_url": (".live_catalog", "validate_public_http_url"),
    "music_artwork": (".music_artwork", ""),
    "music_lyrics": (".music_lyrics", ""),
    "is_kuwo_sycdn_host": (".qing_gateway", "is_kuwo_sycdn_host"),
    "is_kuwo_sycdn_san_error": (".qing_gateway", "is_kuwo_sycdn_san_error"),
    "is_tls_san_mismatch_error": (".qing_gateway", "is_tls_san_mismatch_error"),
    "kuwo_sycdn_http_fallback_url": (".qing_gateway", "kuwo_sycdn_http_fallback_url"),
}
_LAZY_IMPORTS = _LAZY_EXPORTS


def _lazy_resolve(name: str) -> Any:
    g = globals()
    if name in g:
        return g[name]
    mod_name, attr_name = _LAZY_IMPORTS[name]
    mod = importlib.import_module(mod_name, __package__)
    val = getattr(mod, attr_name) if attr_name else mod
    g[name] = val
    return val


def __getattr__(name: str) -> Any:
    if name in _LAZY_IMPORTS:
        return _lazy_resolve(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_IMPORTS))


_log = logging.getLogger("cozone.music_downloader")

DOWNLOAD_POOL_CONNECTIONS: int = 96
DOWNLOAD_POOL_MAXSIZE: int = 96
_MAX_QUEUE_HTTP_SESSIONS: int = 8

# Pure single-source aggregate downloader.
MUSIC_DOWNLOAD_SOURCES: tuple[tuple[str, str], ...] = (
    ("aggregate", "聚合"),
)

# Selectable multi-tier audio qualities for aggregate downloads.
MUSIC_QUALITY_TIERS: tuple[tuple[str, str, str], ...] = (
    ("standard", "标准 128k", "128k"),
    ("exhigh", "高品 320k", "320k"),
    ("lossless", "无损 FLAC", "FLAC"),
    ("hires", "Hi-Res 母带", "Hi-Res"),
    ("dsd_master", "臻品母带 / DSD", "Master"),
)

# Quick platform filter tabs for search results.
AGGREGATE_PLATFORM_FILTERS: tuple[tuple[str, str], ...] = (
    ("all", "全部"),
    ("qq", "QQ音乐"),
    ("wy", "网易云"),
    ("kg", "酷狗"),
    ("kw", "酷我"),
    ("mg", "咪咕"),
)

DEFAULT_DOWNLOAD_QUALITY: str = "lossless"
DEFAULT_CONCURRENT_DOWNLOADS: int = 3
MAX_CONCURRENT_DOWNLOADS: int = 4

MUSIC_NAMING_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("artist_title", "歌手 - 歌名"),
    ("title_artist", "歌名 - 歌手"),
    ("album_numbered", "歌手/专辑/01 - 歌名"),
)
DEFAULT_NAMING_TEMPLATE: str = "artist_title"
VIP_PREVIEW_MAX_DURATION_S: float = 45.0
FULL_TRACK_MIN_EXPECTED_DURATION_S: float = 90.0
_HEADERLESS_MP3_MIN_DURATION_S: float = 32.0

_QUALITY_ORDER: tuple[str, ...] = ("standard", "exhigh", "lossless", "hires", "dsd_master")
_QUALITY_RANK: dict[str, int] = {k: idx for idx, k in enumerate(_QUALITY_ORDER)}
_FALLBACK_LADDER: dict[str, tuple[str, ...]] = {
    "dsd_master": ("hires", "lossless", "exhigh", "standard"),
    "hires": ("lossless", "exhigh", "standard"),
    "lossless": ("exhigh", "standard"),
    "exhigh": ("standard",),
    "standard": (),
}

_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_WIN_RESERVED_DEVICE_NAMES: frozenset[str] = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_YEAR_4DIGIT_RE = re.compile(r"\b(\d{4})\b")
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
_STREAM_CHUNK_BYTES = 32 * 1024
_MAX_COVER_EMBED_BYTES = 2 * 1024 * 1024

_KNOWN_AUDIO_EXTS: frozenset[str] = frozenset({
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
})


@dataclass(frozen=True)
class MusicSearchResult:
    source: str
    query: str
    tracks: tuple[FreeMusicTrack, ...] = ()
    warnings: tuple[str, ...] = ()
    source_counts: dict[str, int] = field(default_factory=dict)
    is_playlist: bool = False


@dataclass(frozen=True)
class AudioIntegrityReport:
    ok: bool
    codec: str = ""
    size_bytes: int = 0
    duration_s: float | None = None
    duration_source: str = ""  # flac_streaminfo | mp3_xing | mp3_vbri | mp3_frames | wav_header | ""
    sample_rate: int = 0
    bitrate_bps: int = 0
    total_samples: int = 0
    frame_count: int = 0
    reason: str = ""
    is_vip_preview: bool = False

    def __bool__(self) -> bool:
        return bool(self.ok)


@dataclass(frozen=True)
class MusicDownloadResult:
    ok: bool
    source: str
    title: str
    saved_paths: tuple[Path, ...] = ()
    dest_dir: Path | None = None
    requested_quality: str = ""
    actual_quality: str = ""
    quality_label: str = ""
    codec: str = ""
    source_label: str = ""
    total_bytes: int = 0
    elapsed_s: float = 0.0
    avg_speed_bps: float = 0.0
    downgraded: bool = False
    tagged: bool = False
    skipped_existing: int = 0
    error: str = ""
    cancelled: bool = False
    lrc_path: Path | None = None
    lyrics_embedded: bool = False
    duration_s: float | None = None


@dataclass(frozen=True)
class DownloadTaskSnapshot:
    task_id: str
    track: FreeMusicTrack
    requested_quality: str
    state: str  # queued | resolving | downloading | tagging | done | skipped | failed | cancelled
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    stage_text: str = ""
    result: MusicDownloadResult | None = None

    @property
    def progress_pct(self) -> int:
        if self.state in ("done", "skipped"):
            return 100
        if self.total_bytes > 0:
            return max(0, min(99, int(self.downloaded_bytes * 100 / self.total_bytes)))
        return 0


@dataclass(frozen=True)
class QueueSummary:
    active: int = 0
    queued: int = 0
    done: int = 0
    skipped: int = 0
    failed: int = 0
    cancelled: int = 0
    total_speed_bps: float = 0.0
    total_bytes_done: int = 0
    total_bytes_known: int = 0

    @property
    def total(self) -> int:
        return self.active + self.queued + self.done + self.skipped + self.failed + self.cancelled

    @property
    def finished(self) -> int:
        return self.done + self.skipped + self.failed + self.cancelled


def normalize_source(_raw: str | None = None) -> str:
    return "aggregate"


def normalize_quality(raw: str | None) -> str:
    val = str(raw or "").strip().lower()
    valid = {tier[0] for tier in MUSIC_QUALITY_TIERS}
    return val if val in valid else DEFAULT_DOWNLOAD_QUALITY


def quality_rank(quality: str) -> int:
    return _QUALITY_RANK.get(normalize_quality(quality), 2)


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


def is_playlist_or_album_query(query: str) -> bool:
    return bool(_lazy_resolve("_is_playlist_input")(str(query or "").strip()))


def format_bytes(size: int | float) -> str:
    val = max(0.0, float(size or 0))
    if val < 1024:
        return f"{int(val)} B"
    if val < 1024 * 1024:
        return f"{val / 1024:.1f} KB"
    if val < 1024 * 1024 * 1024:
        return f"{val / (1024 * 1024):.1f} MB"
    return f"{val / (1024 * 1024 * 1024):.2f} GB"


def format_speed(bps: float) -> str:
    val = max(0.0, float(bps or 0.0))
    if val < 1024:
        return f"{int(val)} B/s"
    if val < 1024 * 1024:
        return f"{val / 1024:.0f} KB/s"
    return f"{val / (1024 * 1024):.1f} MB/s"


def format_duration(seconds: int | float) -> str:
    sec = max(0, int(seconds or 0))
    if sec <= 0:
        return "--:--"
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def normalize_naming_template(raw: str | None) -> str:
    val = str(raw or "").strip().lower()
    valid = {item[0] for item in MUSIC_NAMING_TEMPLATES}
    return val if val in valid else DEFAULT_NAMING_TEMPLATE


def sanitize_filename(name: str, *, fallback: str = "audio", max_len: int = 120) -> str:
    clean = _UNSAFE_FILENAME_RE.sub("_", str(name or "").strip())
    clean = re.sub(r"\s+", " ", clean).strip(" .")
    if not clean or clean in (".", ".."):
        clean = fallback
    base = clean.split(".", 1)[0].strip().lower()
    if base in _WIN_RESERVED_DEVICE_NAMES:
        clean = f"_{clean}"
    if len(clean) > max_len:
        clean = clean[:max_len].rstrip(" .")
        if not clean or clean in (".", ".."):
            clean = fallback
        elif clean.split(".", 1)[0].strip().lower() in _WIN_RESERVED_DEVICE_NAMES:
            clean = f"_{clean}"[:max_len].rstrip(" .")
    return clean or fallback


def default_music_download_dir(settings=None) -> Path:
    """Resolve user's music download directory cleanly without mutating user settings."""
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


def _sniff_audio_magic(head: bytes) -> str:
    """Detect real audio container from magic bytes so mislabeled CDNs still save cleanly."""
    if not head or len(head) < 4:
        return ""
    if head.startswith(b"fLaC"):
        return "flac"
    if head.startswith(b"ID3"):
        return "mp3"
    if head.startswith(b"OggS"):
        return "ogg"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return "m4a"
    if head.startswith(b"DSD "):
        return "dsf"
    if head.startswith(b"FRM8"):
        return "dff"
    if head.startswith(b"MAC "):
        return "ape"
    if head.startswith(b"wvpk"):
        return "wv"
    if len(head) >= 12 and head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    # Raw MPEG ADTS / MP3 frame sync (0xFFEx / 0xFFFx)
    if head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        layer = (head[1] >> 1) & 0x03
        if layer == 0:
            return "aac"
        return "mp3"
    return ""


def _infer_audio_extension(codec: str, url: str, content_type: str = "", magic_head: bytes = b"") -> str:
    sniffed = _sniff_audio_magic(magic_head)
    if sniffed in _KNOWN_AUDIO_EXTS:
        return sniffed
    c = str(codec or "").strip().lower().lstrip(".")
    if c in _KNOWN_AUDIO_EXTS:
        return "m4a" if c == "alac" else c
    if c in ("mpeg", "mpga"):
        return "mp3"
    path_ext = Path(urlsplit(str(url or "")).path).suffix.lower().lstrip(".")
    if path_ext in _KNOWN_AUDIO_EXTS:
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


def _clean_audio_ext(ext: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "", str(ext or "").strip().lower().lstrip("."))
    return cleaned[:12] or "flac"


def _clamp_stem_for_windows_path(target_dir: Path, stem: str, clean_ext: str, *, max_total_len: int = 235) -> str:
    """Keep full output path safely under Windows MAX_PATH leaving room for conflict & .part suffixes."""
    overhead = len(str(target_dir)) + 1 + 1 + len(clean_ext) + 12
    avail = max(16, max_total_len - overhead)
    if len(stem) <= avail:
        return stem
    return sanitize_filename(stem[:avail], fallback="track", max_len=avail)


def render_music_output_path(
    dest_dir: Path | str,
    track: FreeMusicTrack,
    ext: str,
    *,
    naming_template: str = DEFAULT_NAMING_TEMPLATE,
    track_number: int = 0,
    quality_badge: str = "",
    organize_by_artist: bool = False,
    avoid_conflict: bool = True,
) -> Path:
    """Render a Windows-safe music output path using the selected naming template.

    Supported templates:
    - ``artist_title``: ``<dest>/<Artist> - <Title>.<ext>``
    - ``title_artist``: ``<dest>/<Title> - <Artist>.<ext>``
    - ``album_numbered``: ``<dest>/<Artist>/<Album>/<01> - <Title>.<ext>``

    Sanitizes every path component against Windows invalid characters, trailing dots/spaces,
    path traversal segments, and reserved device names (CON/PRN/AUX/NUL/COM1-9/LPT1-9),
    and avoids overwriting existing files when ``avoid_conflict=True``.
    """
    base_dir = Path(dest_dir)
    template = normalize_naming_template(naming_template)
    clean_ext = _clean_audio_ext(ext)

    raw_artist = str(getattr(track, "artist", "") or "").strip()
    raw_title = str(getattr(track, "title", "") or "").strip()
    raw_album = str(getattr(track, "album", "") or "").strip()
    raw_track_no = int(track_number or 0) or int(getattr(track, "track_number", 0) or 0)
    eff_track_no = max(0, raw_track_no)

    base_len = len(str(base_dir))
    avail_after_base = max(64, 235 - base_len)
    artist = sanitize_filename(raw_artist, fallback="", max_len=48) if raw_artist else ""
    title = sanitize_filename(raw_title, fallback="track", max_len=72)
    badge = sanitize_filename(quality_badge, fallback="", max_len=24) if quality_badge else ""

    if template == "album_numbered":
        folder_budget = max(16, avail_after_base - 36)
        artist_cap = min(48, max(8, folder_budget // 2))
        album_cap = min(64, max(8, folder_budget - artist_cap))
        artist_dir = sanitize_filename(raw_artist, fallback="未知歌手", max_len=artist_cap)
        album_dir = sanitize_filename(raw_album, fallback="未知专辑", max_len=album_cap)
        target_dir = base_dir / artist_dir / album_dir
        stem_base = f"{eff_track_no:02d} - {title}" if eff_track_no > 0 else title
    elif template == "title_artist":
        artist_cap = min(48, max(8, avail_after_base - 40))
        target_dir = (
            base_dir / sanitize_filename(raw_artist, fallback="未知歌手", max_len=artist_cap)
            if organize_by_artist
            else base_dir
        )
        stem_base = f"{title} - {artist}" if artist else title
    else:  # artist_title
        artist_cap = min(48, max(8, avail_after_base - 40))
        target_dir = (
            base_dir / sanitize_filename(raw_artist, fallback="未知歌手", max_len=artist_cap)
            if organize_by_artist
            else base_dir
        )
        stem_base = f"{artist} - {title}" if artist else title

    stem = f"{stem_base} [{badge}]" if badge else stem_base
    stem = sanitize_filename(stem, fallback=title, max_len=140)
    stem = _clamp_stem_for_windows_path(target_dir, stem, clean_ext)
    if avoid_conflict:
        return _unique_dest_path(target_dir, stem, clean_ext)
    return target_dir / f"{stem}.{clean_ext}"


def _track_target_dir(
    dest_dir: Path,
    track: FreeMusicTrack,
    *,
    organize_by_artist: bool,
    naming_template: str = DEFAULT_NAMING_TEMPLATE,
) -> Path:
    base = Path(dest_dir)
    if normalize_naming_template(naming_template) == "album_numbered":
        artist = sanitize_filename(track.artist, fallback="未知歌手", max_len=48)
        album = sanitize_filename(track.album, fallback="未知专辑", max_len=64)
        return base / artist / album
    if not organize_by_artist:
        return base
    artist = sanitize_filename(track.artist, fallback="未知歌手", max_len=48)
    return base / artist


def _build_track_filename(
    track: FreeMusicTrack,
    stream: ResolvedStream,
    content_type: str = "",
    magic_head: bytes = b"",
    *,
    naming_template: str = DEFAULT_NAMING_TEMPLATE,
    track_number: int = 0,
) -> tuple[str, str]:
    ext = _infer_audio_extension(stream.codec, stream.url, content_type, magic_head=magic_head)
    badge = sanitize_filename(
        stream.badge_text or quality_short_badge(stream.actual_quality),
        fallback="",
        max_len=24,
    )
    rendered = render_music_output_path(
        Path("."),
        track,
        ext,
        naming_template=naming_template,
        track_number=track_number,
        quality_badge=badge,
        organize_by_artist=False,
        avoid_conflict=False,
    )
    return rendered.stem, ext


def _find_existing_track_file(
    target_dir: Path,
    track: FreeMusicTrack,
    requested_quality: str,
    *,
    naming_template: str = DEFAULT_NAMING_TEMPLATE,
    track_number: int = 0,
) -> Path | None:
    """Locate an already-downloaded valid audio file matching this track, tier & naming template."""
    if not target_dir.exists() or not target_dir.is_dir():
        return None
    req_badge = sanitize_filename(quality_short_badge(requested_quality), fallback="", max_len=24)
    template = normalize_naming_template(naming_template)

    candidate_stems: list[str] = []
    for badge in ([req_badge, ""] if req_badge else [""]):
        p = render_music_output_path(
            Path("."),
            track,
            "flac",
            naming_template=template,
            track_number=track_number,
            quality_badge=badge,
            organize_by_artist=False,
            avoid_conflict=False,
        )
        if p.stem not in candidate_stems:
            candidate_stems.append(p.stem)

    preferred_exts = ("flac", "wav", "dsf", "dff", "m4a", "mp3", "ogg", "opus")
    for stem in candidate_stems:
        for ext in preferred_exts:
            cand = target_dir / f"{stem}.{ext}"
            try:
                if cand.is_file() and cand.stat().st_size >= _MIN_VALID_AUDIO_BYTES:
                    return cand
            except OSError:
                continue
    return None


# ---------------------------------------------------------------------------
# Pure-Python Audio Frame & Header Duration Integrity Verification
# ---------------------------------------------------------------------------
_MPEG_BITRATES_KBPS: dict[tuple[int, int], tuple[int, ...]] = {
    # (version_id, layer_id) -> 16-entry ISO bitrate table (kbps)
    # version_id: 3=MPEG1, 2=MPEG2, 0=MPEG2.5; layer_id: 3=L1, 2=L2, 1=L3
    (3, 3): (0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448, 0),
    (3, 2): (0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 0),
    (3, 1): (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0),
    (2, 3): (0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256, 0),
    (2, 2): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0),
    (2, 1): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0),
    (0, 3): (0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256, 0),
    (0, 2): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0),
    (0, 1): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0),
}
_MPEG_SAMPLE_RATES: dict[int, tuple[int, int, int]] = {
    3: (44100, 48000, 32000),
    2: (22050, 24000, 16000),
    0: (11025, 12000, 8000),
}


def _from_syncsafe_u32(raw: bytes) -> int:
    if len(raw) < 4:
        return 0
    return (
        ((raw[0] & 0x7F) << 21)
        | ((raw[1] & 0x7F) << 14)
        | ((raw[2] & 0x7F) << 7)
        | (raw[3] & 0x7F)
    )


def _decode_mpeg_frame_header(hdr: bytes) -> tuple[int, int, int, int, int, int, int, int] | None:
    """Decode a 4-byte MPEG audio frame header.

    Returns ``(version_id, layer_id, bitrate_bps, sample_rate, padding, channel_mode,
    samples_per_frame, frame_len)`` or ``None`` if invalid.
    """
    if len(hdr) < 4 or hdr[0] != 0xFF or (hdr[1] & 0xE0) != 0xE0:
        return None
    version_id = (hdr[1] >> 3) & 0x03
    layer_id = (hdr[1] >> 1) & 0x03
    if version_id == 1 or layer_id == 0:
        return None
    br_idx = (hdr[2] >> 4) & 0x0F
    sr_idx = (hdr[2] >> 2) & 0x03
    if br_idx in (0, 15) or sr_idx == 3:
        return None
    br_table = _MPEG_BITRATES_KBPS.get((version_id, layer_id))
    sr_table = _MPEG_SAMPLE_RATES.get(version_id)
    if br_table is None or sr_table is None:
        return None
    bitrate_bps = br_table[br_idx] * 1000
    sample_rate = sr_table[sr_idx]
    if bitrate_bps <= 0 or sample_rate <= 0:
        return None
    padding = (hdr[2] >> 1) & 0x01
    channel_mode = (hdr[3] >> 6) & 0x03

    if layer_id == 3:  # Layer I
        samples_per_frame = 384
        frame_len = ((12 * bitrate_bps // sample_rate) + padding) * 4
    elif layer_id == 2:  # Layer II
        samples_per_frame = 1152
        frame_len = (144 * bitrate_bps // sample_rate) + padding
    else:  # Layer III
        samples_per_frame = 1152 if version_id == 3 else 576
        coeff = 144 if version_id == 3 else 72
        frame_len = (coeff * bitrate_bps // sample_rate) + padding

    if frame_len < 16 or frame_len > 16384:
        return None
    return (
        version_id,
        layer_id,
        bitrate_bps,
        sample_rate,
        padding,
        channel_mode,
        samples_per_frame,
        frame_len,
    )


def _parse_flac_streaminfo(file_path: Path) -> dict[str, object]:
    """Parse FLAC container metadata blocks & STREAMINFO for exact duration & structural integrity."""
    out: dict[str, object] = {"valid": False}
    try:
        file_size = file_path.stat().st_size
        if file_size < 42:
            out["reason"] = "FLAC 文件头不完整"
            return out
        with open(file_path, "rb") as fp:
            if fp.read(4) != b"fLaC":
                out["reason"] = "缺少 fLaC 文件魔数"
                return out
            block_idx = 0
            sample_rate = 0
            channels = 0
            bits_per_sample = 0
            total_samples = 0
            while True:
                hdr = fp.read(4)
                if len(hdr) < 4:
                    out["reason"] = "FLAC 元数据块头被截断"
                    return out
                is_last = bool(hdr[0] & 0x80)
                btype = hdr[0] & 0x7F
                blen = (hdr[1] << 16) | (hdr[2] << 8) | hdr[3]
                if block_idx == 0:
                    if btype != 0 or blen < 34:
                        out["reason"] = "FLAC 缺少有效的 STREAMINFO 头"
                        return out
                    payload = fp.read(blen)
                    if len(payload) < 34:
                        out["reason"] = "FLAC STREAMINFO 块被截断"
                        return out
                    val = int.from_bytes(payload[10:18], "big")
                    sample_rate = (val >> 44) & 0xFFFFF
                    channels = ((val >> 41) & 0x07) + 1
                    bits_per_sample = ((val >> 36) & 0x1F) + 1
                    total_samples = val & 0xFFFFFFFFF
                else:
                    if fp.tell() + blen > file_size:
                        out["reason"] = "FLAC 元数据块长度超出文件大小"
                        return out
                    fp.seek(blen, os.SEEK_CUR)
                block_idx += 1
                if is_last:
                    break
            audio_offset = fp.tell()
            if audio_offset >= file_size:
                out["reason"] = "FLAC 文件缺少音频帧数据"
                return out

        duration_s: float | None = None
        if sample_rate > 0 and total_samples > 0:
            duration_s = round(total_samples / float(sample_rate), 3)
        out.update(
            {
                "valid": True,
                "sample_rate": sample_rate,
                "channels": channels,
                "bits_per_sample": bits_per_sample,
                "total_samples": total_samples,
                "duration_s": duration_s,
                "duration_source": "flac_streaminfo" if duration_s is not None else "",
                "audio_bytes": file_size - audio_offset,
            }
        )
        return out
    except OSError as exc:
        out["reason"] = f"无法读取 FLAC 文件：{exc}"
        return out


def _parse_xing_or_vbri(frame0: bytes, version_id: int, channel_mode: int, has_crc: bool) -> dict[str, object]:
    """Parse Xing / Info / VBRI header inside the first MPEG audio frame."""
    crc_off = 2 if has_crc else 0
    if version_id == 3:  # MPEG 1
        side_info = 17 if channel_mode == 3 else 32
    else:  # MPEG 2 / 2.5
        side_info = 9 if channel_mode == 3 else 17

    xing_pos = 4 + crc_off + side_info
    tag_pos = -1
    if xing_pos + 8 <= len(frame0) and frame0[xing_pos : xing_pos + 4] in (b"Xing", b"Info"):
        tag_pos = xing_pos
    else:
        search_end = min(len(frame0), 120)
        for marker in (b"Xing", b"Info"):
            idx = frame0.find(marker, 4, search_end)
            if idx >= 4 and idx + 8 <= len(frame0):
                tag_pos = idx
                break

    if tag_pos >= 0:
        flags = struct.unpack(">I", frame0[tag_pos + 4 : tag_pos + 8])[0]
        cur = tag_pos + 8
        xing_frames = 0
        xing_bytes = 0
        if flags & 0x0001:
            if cur + 4 > len(frame0):
                return {}
            xing_frames = struct.unpack(">I", frame0[cur : cur + 4])[0]
            cur += 4
        if flags & 0x0002:
            if cur + 4 > len(frame0):
                return {}
            xing_bytes = struct.unpack(">I", frame0[cur : cur + 4])[0]
        return {
            "kind": "mp3_xing",
            "frames": xing_frames,
            "bytes": xing_bytes,
        }

    vbri_pos = 4 + crc_off + 32
    if vbri_pos + 18 <= len(frame0) and frame0[vbri_pos : vbri_pos + 4] == b"VBRI":
        vbri_bytes = struct.unpack(">I", frame0[vbri_pos + 10 : vbri_pos + 14])[0]
        vbri_frames = struct.unpack(">I", frame0[vbri_pos + 14 : vbri_pos + 18])[0]
        return {
            "kind": "mp3_vbri",
            "frames": vbri_frames,
            "bytes": vbri_bytes,
        }
    return {}


def _parse_mp3_duration(file_path: Path) -> dict[str, object]:
    """Parse MP3 Xing/Info/VBRI header or MPEG audio frame chain for duration & integrity."""
    out: dict[str, object] = {"valid": False}
    try:
        file_size = file_path.stat().st_size
        if file_size < 32:
            out["reason"] = "MP3 文件过小"
            return out

        with open(file_path, "rb") as fp:
            audio_start = 0
            # Skip one or more stacked ID3v2 headers
            for _ in range(4):
                fp.seek(audio_start)
                hdr10 = fp.read(10)
                if len(hdr10) == 10 and hdr10[:3] == b"ID3":
                    tag_size = _from_syncsafe_u32(hdr10[6:10])
                    footer = 10 if (hdr10[5] & 0x10) else 0
                    audio_start += 10 + tag_size + footer
                    if audio_start >= file_size:
                        out["reason"] = "MP3 仅含 ID3 标签而缺少音频帧"
                        return out
                else:
                    break

            audio_end = file_size
            if file_size - audio_start >= 128:
                fp.seek(file_size - 128)
                if fp.read(3) == b"TAG":
                    audio_end = file_size - 128

            audio_avail = audio_end - audio_start
            if audio_avail < 24:
                out["reason"] = "MP3 音频数据区过短"
                return out

            scan_len = min(audio_avail, 65536)
            fp.seek(audio_start)
            buf = fp.read(scan_len)

            first_off = -1
            first_dec: tuple[int, int, int, int, int, int, int, int] | None = None
            first_xing: dict[str, object] = {}
            pos = 0
            n = len(buf)
            while pos + 4 <= n:
                idx = buf.find(b"\xff", pos)
                if idx < 0 or idx + 4 > n:
                    break
                dec = _decode_mpeg_frame_header(buf[idx : idx + 4])
                if dec is not None:
                    v_id, l_id, _br, _sr, _pad, ch_mode, _spf, flen = dec
                    has_crc = (buf[idx + 1] & 0x01) == 0
                    frame0 = buf[idx : min(n, idx + flen)]
                    xing = _parse_xing_or_vbri(frame0, v_id, ch_mode, has_crc)
                    if xing:
                        first_off = idx
                        first_dec = dec
                        first_xing = xing
                        break
                    nxt = idx + flen
                    if nxt + 4 <= n:
                        dec2 = _decode_mpeg_frame_header(buf[nxt : nxt + 4])
                        if dec2 is not None and dec2[0] == v_id and dec2[1] == l_id:
                            first_off = idx
                            first_dec = dec
                            break
                    elif audio_start + nxt >= audio_end:
                        first_off = idx
                        first_dec = dec
                        break
                pos = idx + 1

            if first_dec is None or first_off < 0:
                out["reason"] = "未检测到有效的 MPEG 音频帧同步头"
                return out

            v_id, l_id, br0, sr0, _pad0, _ch0, spf0, flen0 = first_dec
            frame0_abs = audio_start + first_off
            audio_bytes = max(0, audio_end - frame0_abs)

            if first_xing:
                x_frames = int(first_xing.get("frames") or 0)
                x_bytes = int(first_xing.get("bytes") or 0)
                x_kind = str(first_xing.get("kind") or "mp3_xing")
                if x_bytes >= 64 * 1024 and audio_bytes < int(x_bytes * 0.85):
                    out["reason"] = f"MP3 流被截断（实际 {audio_bytes} 字节，头声明 {x_bytes} 字节）"
                    return out
                if x_frames > 0:
                    dur_s = round((x_frames * spf0) / float(sr0), 3)
                    avg_br = int(round((audio_bytes * 8.0) / dur_s)) if dur_s > 0 else br0
                    out.update(
                        {
                            "valid": True,
                            "sample_rate": sr0,
                            "bitrate_bps": avg_br,
                            "frame_count": x_frames,
                            "duration_s": dur_s,
                            "duration_source": x_kind,
                            "audio_bytes": audio_bytes,
                        }
                    )
                    return out

            # Sample consecutive frames inside scan buffer to detect CBR vs unindexed VBR
            sample_bitrates: set[int] = {br0}
            cur = first_off + flen0
            sampled = 1
            while sampled < 16 and cur + 4 <= n:
                d_next = _decode_mpeg_frame_header(buf[cur : cur + 4])
                if d_next is None or d_next[0] != v_id or d_next[1] != l_id:
                    break
                sample_bitrates.add(d_next[2])
                cur += d_next[7]
                sampled += 1

            if len(sample_bitrates) == 1:
                est_frames = max(1, int(round(audio_bytes / float(flen0))))
                dur_s = round((audio_bytes * 8.0) / float(br0), 3)
                out.update(
                    {
                        "valid": True,
                        "sample_rate": sr0,
                        "bitrate_bps": br0,
                        "frame_count": est_frames,
                        "duration_s": dur_s,
                        "duration_source": "mp3_frames",
                        "audio_bytes": audio_bytes,
                    }
                )
                return out

            # Unindexed VBR: walk MPEG frames sequentially to calculate exact duration
            total_frames = 0
            total_dur = 0.0
            abs_pos = frame0_abs
            while abs_pos + 4 <= audio_end:
                fp.seek(abs_pos)
                chunk = fp.read(min(65536, audio_end - abs_pos))
                if len(chunk) < 4:
                    break
                cpos = 0
                clen = len(chunk)
                progressed = False
                while cpos + 4 <= clen:
                    d_cur = _decode_mpeg_frame_header(chunk[cpos : cpos + 4])
                    if d_cur is None:
                        break
                    total_frames += 1
                    total_dur += d_cur[6] / float(d_cur[3])
                    cpos += d_cur[7]
                    progressed = True
                if not progressed:
                    break
                abs_pos += cpos

            if total_frames <= 0:
                out["reason"] = "无法解析 VBR MP3 帧序列"
                return out
            dur_s = round(total_dur, 3)
            avg_br = int(round((audio_bytes * 8.0) / dur_s)) if dur_s > 0 else br0
            out.update(
                {
                    "valid": True,
                    "sample_rate": sr0,
                    "bitrate_bps": avg_br,
                    "frame_count": total_frames,
                    "duration_s": dur_s,
                    "duration_source": "mp3_frames",
                    "audio_bytes": audio_bytes,
                }
            )
            return out
    except OSError as exc:
        out["reason"] = f"无法读取 MP3 文件：{exc}"
        return out


def _parse_wav_info(file_path: Path) -> dict[str, object]:
    """Parse RIFF/WAVE fmt + data headers for duration verification."""
    out: dict[str, object] = {"valid": False}
    try:
        file_size = file_path.stat().st_size
        if file_size < 44:
            out["reason"] = "WAV 文件头不完整"
            return out
        with open(file_path, "rb") as fp:
            head = fp.read(12)
            if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
                out["reason"] = "无效的 RIFF/WAVE 头"
                return out
            sample_rate = 0
            byte_rate = 0
            data_size = 0
            while fp.tell() + 8 <= file_size:
                chdr = fp.read(8)
                if len(chdr) < 8:
                    break
                cid = chdr[:4]
                clen = struct.unpack("<I", chdr[4:8])[0]
                if cid == b"fmt " and clen >= 16:
                    fmt = fp.read(16)
                    if len(fmt) < 16:
                        break
                    sample_rate = struct.unpack("<I", fmt[4:8])[0]
                    byte_rate = struct.unpack("<I", fmt[8:12])[0]
                    rem = clen - 16 + (clen & 1)
                    if rem > 0:
                        fp.seek(rem, os.SEEK_CUR)
                elif cid == b"data":
                    avail = max(0, file_size - fp.tell())
                    data_size = min(clen, avail) if clen > 0 else avail
                    break
                else:
                    fp.seek(clen + (clen & 1), os.SEEK_CUR)
        if sample_rate <= 0 or byte_rate <= 0 or data_size <= 0:
            out["reason"] = "WAV 缺少有效的 fmt/data 块"
            return out
        dur_s = round(data_size / float(byte_rate), 3)
        out.update(
            {
                "valid": True,
                "sample_rate": sample_rate,
                "bitrate_bps": byte_rate * 8,
                "duration_s": dur_s,
                "duration_source": "wav_header",
                "audio_bytes": data_size,
            }
        )
        return out
    except OSError as exc:
        out["reason"] = f"无法读取 WAV 文件：{exc}"
        return out


def verify_downloaded_audio_integrity(
    file_path: Path | str,
    *,
    expected_duration_s: int | float = 0,
    actual_quality: str = "",
    expected_ext: str = "",
    content_type: str = "",
    min_bytes: int = _MIN_VALID_AUDIO_BYTES,
    vip_preview_max_s: float = VIP_PREVIEW_MAX_DURATION_S,
    min_expected_full_s: float = FULL_TRACK_MIN_EXPECTED_DURATION_S,
    declared_content_length: int = 0,
) -> AudioIntegrityReport:
    """Verify downloaded audio container integrity & exact duration before atomic commit.

    Parses FLAC ``STREAMINFO`` (``total_samples / sample_rate``), MP3 ``Xing``/``Info``/``VBRI``
    and MPEG audio frames, and WAV headers so disguised ``<45s`` VIP preview clips or
    truncated CDN streams (when ``expected_duration_s >= 90s``) are rejected prior to
    ``os.replace`` from ``.part``.

    For headerless raw CBR/VBR MP3 streams lacking Xing/Info/VBRI metadata, rejects clips
    shorter than ``min(vip_preview_max_s, 32.0)`` seconds (catching all 15s/18s/30s VIP
    previews & truncated transfers while preserving backward compatibility with unindexed
    legacy CBR fixtures).
    """
    path = Path(file_path)
    try:
        size_bytes = path.stat().st_size
    except OSError as exc:
        return AudioIntegrityReport(ok=False, reason=f"音频文件不存在或不可读：{exc}")

    if size_bytes < max(1, int(min_bytes)):
        return AudioIntegrityReport(
            ok=False,
            size_bytes=size_bytes,
            reason=f"下载文件过小（{size_bytes} 字节），疑似无效或受限音频",
        )

    if declared_content_length > 0 and size_bytes < int(declared_content_length):
        return AudioIntegrityReport(
            ok=False,
            size_bytes=size_bytes,
            reason=f"音频流未完整下载（{size_bytes}/{int(declared_content_length)} 字节），疑似 CDN 截断",
        )

    try:
        with open(path, "rb") as fp:
            head = fp.read(64)
    except OSError as exc:
        return AudioIntegrityReport(ok=False, size_bytes=size_bytes, reason=f"无法读取音频文件头：{exc}")

    if _looks_like_error_payload(head, content_type):
        return AudioIntegrityReport(
            ok=False,
            size_bytes=size_bytes,
            reason="返回内容为网页/错误响应而非有效音频文件",
        )

    sniffed = _sniff_audio_magic(head)
    codec = sniffed or _clean_audio_ext(expected_ext or path.suffix)

    duration_s: float | None = None
    duration_source = ""
    sample_rate = 0
    bitrate_bps = 0
    total_samples = 0
    frame_count = 0

    if codec == "flac":
        info = _parse_flac_streaminfo(path)
        if not info.get("valid"):
            return AudioIntegrityReport(
                ok=False,
                codec="flac",
                size_bytes=size_bytes,
                reason=str(info.get("reason") or "FLAC 容器校验失败"),
            )
        duration_s = info.get("duration_s")  # type: ignore[assignment]
        duration_source = str(info.get("duration_source") or "")
        sample_rate = int(info.get("sample_rate") or 0)
        total_samples = int(info.get("total_samples") or 0)
    elif codec == "mp3":
        info = _parse_mp3_duration(path)
        if not info.get("valid"):
            return AudioIntegrityReport(
                ok=False,
                codec="mp3",
                size_bytes=size_bytes,
                reason=str(info.get("reason") or "MP3 帧校验失败"),
            )
        duration_s = info.get("duration_s")  # type: ignore[assignment]
        duration_source = str(info.get("duration_source") or "")
        sample_rate = int(info.get("sample_rate") or 0)
        bitrate_bps = int(info.get("bitrate_bps") or 0)
        frame_count = int(info.get("frame_count") or 0)
    elif codec == "wav":
        info = _parse_wav_info(path)
        if not info.get("valid"):
            return AudioIntegrityReport(
                ok=False,
                codec="wav",
                size_bytes=size_bytes,
                reason=str(info.get("reason") or "WAV 头校验失败"),
            )
        duration_s = info.get("duration_s")  # type: ignore[assignment]
        duration_source = str(info.get("duration_source") or "")
        sample_rate = int(info.get("sample_rate") or 0)
        bitrate_bps = int(info.get("bitrate_bps") or 0)

    exp_dur = float(expected_duration_s or 0.0)
    if exp_dur >= float(min_expected_full_s):
        if duration_s is not None and duration_s > 0:
            cutoff_s = (
                min(float(vip_preview_max_s), _HEADERLESS_MP3_MIN_DURATION_S)
                if duration_source == "mp3_frames"
                else float(vip_preview_max_s)
            )
            if duration_s < cutoff_s:
                return AudioIntegrityReport(
                    ok=False,
                    codec=codec,
                    size_bytes=size_bytes,
                    duration_s=duration_s,
                    duration_source=duration_source,
                    sample_rate=sample_rate,
                    bitrate_bps=bitrate_bps,
                    total_samples=total_samples,
                    frame_count=frame_count,
                    is_vip_preview=True,
                    reason=(
                        f"检测到 VIP 试听或截断片段（实测 {duration_s:.1f}s < {cutoff_s:.0f}s，"
                        f"预期 {int(exp_dur)}s）"
                    ),
                )
        elif exp_dur >= 120.0:
            norm_q = str(actual_quality or "").strip().lower()
            if norm_q in ("lossless", "hires", "dsd_master") and size_bytes < 800 * 1024:
                return AudioIntegrityReport(
                    ok=False,
                    codec=codec,
                    size_bytes=size_bytes,
                    is_vip_preview=True,
                    reason=f"检测到疑似 VIP 试听无损片段（{size_bytes} 字节）",
                )
            if norm_q == "exhigh" and size_bytes < 450 * 1024:
                return AudioIntegrityReport(
                    ok=False,
                    codec=codec,
                    size_bytes=size_bytes,
                    is_vip_preview=True,
                    reason=f"检测到疑似 VIP 试听高品片段（{size_bytes} 字节）",
                )

    return AudioIntegrityReport(
        ok=True,
        codec=codec,
        size_bytes=size_bytes,
        duration_s=duration_s,
        duration_source=duration_source,
        sample_rate=sample_rate,
        bitrate_bps=bitrate_bps,
        total_samples=total_samples,
        frame_count=frame_count,
    )


def _emit_progress(cb: Callable | None, downloaded: int, total: int, speed_bps: float) -> None:
    if not callable(cb):
        return
    try:
        params = inspect.signature(cb).parameters
        positional = [
            p for p in params.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_var = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values())
        if has_var or len(positional) >= 3:
            cb(downloaded, total, speed_bps)
        else:
            cb(downloaded, total)
    except Exception:  # noqa: BLE001
        try:
            cb(downloaded, total)
        except Exception:  # noqa: BLE001
            pass


def _fsync_best_effort(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (
            errno.EINVAL,
            getattr(errno, "ENOTSUP", errno.EINVAL),
            getattr(errno, "EOPNOTSUPP", errno.EINVAL),
        ):
            raise


def _is_enospc_error(exc: BaseException | None) -> bool:
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, OSError) and cur.errno == errno.ENOSPC:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


class _AudioIntegrityError(RuntimeError):
    def __init__(self, report: AudioIntegrityReport) -> None:
        super().__init__(report.reason or "音频完整性校验失败")
        self.report = report


class _KuwoSanMismatchError(RuntimeError):
    """Raised when ``https://*.sycdn.kuwo.cn`` fails TLS SAN certificate verification."""

    def __init__(self, url: str, fallback_url: str, original_error: BaseException) -> None:
        super().__init__(
            f"酷我 CDN 证书 SAN 不匹配（{urlsplit(url).hostname or 'sycdn.kuwo.cn'}）：{original_error}"
        )
        self.url = url
        self.fallback_url = fallback_url
        self.original_error = original_error


def create_download_session(
    proxy: str | None = None,
    *,
    pool_connections: int = DOWNLOAD_POOL_CONNECTIONS,
    pool_maxsize: int = DOWNLOAD_POOL_MAXSIZE,
) -> requests.Session:
    """Create a TLS-verified ``requests.Session`` with a 96-slot ``HTTPAdapter`` pool.

    Never disables SSL verification; mounts ``HTTPAdapter(pool_connections=96, pool_maxsize=96)``
    on both ``https://`` and ``http://`` so concurrent music downloads share high-throughput pools.
    """
    req = _lazy_resolve("requests")
    adapter_cls = _lazy_resolve("HTTPAdapter")
    sess = req.Session()
    sess.trust_env = False
    clean_proxy = str(proxy or "").strip() or None
    if clean_proxy:
        sess.proxies = {"http": clean_proxy, "https": clean_proxy}
    adapter = adapter_cls(
        pool_connections=max(1, int(pool_connections)),
        pool_maxsize=max(1, int(pool_maxsize)),
    )
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    return sess


def resolve_kuwo_san_fallback_url(url: str | None) -> str:
    """Validate and return a safe HTTP fallback URL strictly for ``https://*.sycdn.kuwo.cn``.

    Verifies the rewritten URL against :func:`validate_public_http_url` (``resolve_dns=False``)
    and returns ``""`` for any non-``*.sycdn.kuwo.cn`` host, custom port, or invalid URL.
    """
    fallback = _lazy_resolve("kuwo_sycdn_http_fallback_url")(url)
    if not fallback:
        return ""
    validate_fn = _lazy_resolve("validate_public_http_url")
    url_err_cls = _lazy_resolve("PublicHTTPURLError")
    try:
        return validate_fn(fallback, resolve_dns=False)
    except url_err_cls:
        return ""


def _stream_url_to_file(
    url: str,
    dest_path: Path,
    *,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    stop=None,
    on_progress: Callable | None = None,
    http_session: requests.Session | None = None,
    timeout: float = 25.0,
    min_bytes: int = _MIN_VALID_AUDIO_BYTES,
    max_retries: int = 3,
    validator: Callable[[Path, int, str, bytes, int], None] | None = None,
    resolve_final_path: Callable[[str, bytes], Path] | None = None,
    allow_kuwo_san_http_fallback: bool = True,
) -> tuple[int, str, bytes]:
    """Stream *url* atomically to *dest_path* with HTTP Range resume, Kuwo SAN guard & ENOSPC cleanup."""
    _check_stopped(stop)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(f".{dest_path.name}.{uuid.uuid4().hex[:8]}.part")
    req = _lazy_resolve("requests")
    own_sess = http_session is None
    sess = http_session if http_session is not None else create_download_session(proxy=proxy)

    base_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
    }
    if headers:
        base_headers.update({str(k): str(v) for k, v in headers.items() if k and v is not None})

    active_url = url
    san_fallback_used = False
    written = 0
    total = 0
    content_type = ""
    magic_head = b""
    attempts = max(1, int(max_retries))
    last_exc: Exception | None = None

    speed_bps = 0.0
    last_emit_ts = 0.0
    win_ts = time.monotonic()
    win_bytes = 0

    try:
        attempt = 0
        while attempt < attempts:
            _check_stopped(stop)
            req_headers = dict(base_headers)
            resume_offset = written if (written > 0 and part_path.exists()) else 0
            if resume_offset > 0:
                req_headers["Range"] = f"bytes={resume_offset}-"

            try:
                with sess.get(active_url, headers=req_headers, stream=True, timeout=timeout, allow_redirects=True) as resp:
                    status = int(resp.status_code)
                    if status == 416 and total > 0 and written >= total:
                        break
                    if status >= 400:
                        if status in (401, 403, 404, 410):
                            raise RuntimeError(f"音频直链返回 HTTP {status}")
                        raise req.RequestException(f"HTTP {status}")

                    resumed = (status == 206 and resume_offset > 0)
                    if not resumed:
                        written = 0
                        magic_head = b""
                    content_type = str(resp.headers.get("Content-Type", "") or content_type)
                    if resumed:
                        cr = str(resp.headers.get("Content-Range", "") or "")
                        if "/" in cr:
                            try:
                                total = max(total, int(cr.rsplit("/", 1)[-1].strip()))
                            except ValueError:
                                pass
                    else:
                        try:
                            total = max(0, int(resp.headers.get("Content-Length", "0") or 0))
                        except ValueError:
                            total = 0

                    mode = "ab" if resumed else "wb"
                    first_chunk_checked = bool(resumed and magic_head)
                    with open(part_path, mode) as fp:
                        for chunk in resp.iter_content(chunk_size=_STREAM_CHUNK_BYTES):
                            _check_stopped(stop)
                            if not chunk:
                                continue
                            if not first_chunk_checked:
                                first_chunk_checked = True
                                magic_head = bytes(chunk[:64])
                                if _looks_like_error_payload(magic_head, content_type):
                                    raise RuntimeError("返回内容为网页/错误响应而非有效音频文件")
                            fp.write(chunk)
                            clen = len(chunk)
                            written += clen
                            win_bytes += clen

                            now = time.monotonic()
                            dt = now - win_ts
                            if dt >= 0.25:
                                inst = win_bytes / dt
                                speed_bps = inst if speed_bps <= 0 else (speed_bps * 0.45 + inst * 0.55)
                                win_ts = now
                                win_bytes = 0
                            if now - last_emit_ts >= 0.12 or (total > 0 and written >= total):
                                last_emit_ts = now
                                _emit_progress(on_progress, written, total, speed_bps)
                        fp.flush()
                        _fsync_best_effort(fp.fileno())

                # If server declared Content-Length and we stopped short, retry with Range
                if total > 0 and written < total:
                    if attempt + 1 < attempts:
                        attempt += 1
                        time.sleep(0.45 * attempt)
                        continue
                    raise RuntimeError(f"下载未完整（{written}/{total} 字节），疑似 CDN 截断")
                last_exc = None
                break
            except InterruptedError:
                raise
            except (req.exceptions.SSLError, ssl.SSLError) as exc:
                err_url = str(getattr(getattr(exc, "request", None), "url", None) or active_url)
                if _lazy_resolve("is_kuwo_sycdn_san_error")(err_url, exc):
                    fallback_http = resolve_kuwo_san_fallback_url(err_url)
                    if allow_kuwo_san_http_fallback and fallback_http and not san_fallback_used:
                        _log.warning(
                            "Kuwo *.sycdn.kuwo.cn TLS SAN mismatch on %s; switching to safe HTTP fallback "
                            "(TLS verification remains enabled)",
                            urlsplit(err_url).hostname or "sycdn.kuwo.cn",
                        )
                        active_url = fallback_http
                        san_fallback_used = True
                        written = 0
                        total = 0
                        magic_head = b""
                        try:
                            if part_path.exists():
                                part_path.unlink()
                        except OSError:
                            pass
                        continue
                    raise _KuwoSanMismatchError(err_url, fallback_http, exc) from exc
                raise RuntimeError(f"TLS 证书校验失败：{exc}") from exc
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    raise
                last_exc = exc
                attempt += 1
                if attempt >= attempts:
                    break
                time.sleep(min(1.5, 0.5 * attempt))
            except req.RequestException as exc:
                last_exc = exc
                attempt += 1
                if attempt >= attempts:
                    break
                time.sleep(min(1.5, 0.5 * attempt))

        if last_exc is not None:
            raise RuntimeError(f"下载连接中断：{last_exc}") from last_exc

        if written < max(1, int(min_bytes)):
            raise RuntimeError(f"下载文件过小（{written} 字节），疑似无效或受限音频")

        if callable(validator):
            validator(part_path, written, content_type, magic_head, total)

        final_dest = resolve_final_path(content_type, magic_head) if callable(resolve_final_path) else dest_path
        final_dest.parent.mkdir(parents=True, exist_ok=True)
        _emit_progress(on_progress, written, total or written, speed_bps)
        _replace_with_retry(part_path, final_dest)
        return written, content_type, magic_head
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


# ---------------------------------------------------------------------------
# Atomic File Replace with Bounded Retry for Transient Windows AV/Indexer Locks
# ---------------------------------------------------------------------------
_REPLACE_RETRY_DELAYS_S: tuple[float, ...] = (0.005, 0.01, 0.02, 0.04, 0.08, 0.16)
_TRANSIENT_WINERRORS: frozenset[int] = frozenset({5, 32, 33})


def _is_transient_replace_error(exc: OSError) -> bool:
    winerr = getattr(exc, "winerror", None)
    if winerr is not None:
        return winerr in _TRANSIENT_WINERRORS
    if isinstance(exc, PermissionError):
        return exc.errno in (None, errno.EACCES)
    return exc.errno == errno.EACCES


def _replace_with_retry(src: Path | str, dst: Path | str) -> None:
    """Atomically replace *dst* with *src*, retrying transient Windows Defender/Indexer file locks."""
    for delay_s in _REPLACE_RETRY_DELAYS_S:
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if not _is_transient_replace_error(exc):
                raise
            time.sleep(delay_s)
    os.replace(src, dst)


# ---------------------------------------------------------------------------
# Pure-Python Audio Metadata, Synced LRC Lyrics & Cover Art Embedding (FLAC & MP3)
# ---------------------------------------------------------------------------
def _detect_image_info(img: bytes) -> tuple[str, int, int]:
    """Return (mime, width, height) for PNG, JPEG, WebP, or GIF cover bytes."""
    return _lazy_resolve("music_artwork").inspect_image_info(img)


def _extract_year_4digit(date_text: str) -> str:
    clean = str(date_text or "").strip()
    if not clean:
        return ""
    m = _YEAR_4DIGIT_RE.search(clean)
    return m.group(1) if m else ""


def _parse_vorbis_comment_block(payload: bytes) -> tuple[str, list[tuple[str, str]]]:
    """Parse a FLAC VORBIS_COMMENT block into ``(vendor, [(key, value), ...])``."""
    vendor = "COZONE Aggregate Downloader"
    comments: list[tuple[str, str]] = []
    if len(payload) < 8:
        return vendor, comments
    try:
        vlen = struct.unpack_from("<I", payload, 0)[0]
        pos = 4
        if pos + vlen > len(payload):
            return vendor, comments
        parsed_vendor = payload[pos : pos + vlen].decode("utf-8", errors="replace").strip()
        if parsed_vendor:
            vendor = parsed_vendor
        pos += vlen
        if pos + 4 > len(payload):
            return vendor, comments
        count = struct.unpack_from("<I", payload, pos)[0]
        pos += 4
        for _ in range(min(count, 4096)):
            if pos + 4 > len(payload):
                break
            clen = struct.unpack_from("<I", payload, pos)[0]
            pos += 4
            if pos + clen > len(payload):
                break
            item = payload[pos : pos + clen].decode("utf-8", errors="replace")
            pos += clen
            if "=" in item:
                k, v = item.split("=", 1)
                k_clean = k.strip().upper()
                if k_clean:
                    comments.append((k_clean, v))
    except (struct.error, ValueError):
        pass
    return vendor, comments


def _build_vorbis_comment_block(
    title: str,
    artist: str,
    album: str,
    *,
    lyrics_lrc: str = "",
    track_number: int = 0,
    date: str = "",
    existing_comments: list[tuple[str, str]] | None = None,
    vendor: str = "COZONE Aggregate Downloader",
) -> bytes:
    vendor_b = str(vendor or "COZONE Aggregate Downloader").encode("utf-8")
    merged: list[tuple[str, str]] = list(existing_comments or [])
    existing_keys = {k.upper() for k, _ in merged}

    def _fill_missing(key: str, val: str) -> None:
        clean = str(val or "").strip()
        if clean and key not in existing_keys:
            merged.append((key, clean))
            existing_keys.add(key)

    def _upsert(key: str, val: str) -> None:
        clean = str(val or "")
        if not clean.strip():
            return
        nonlocal merged
        merged = [(k, v) for k, v in merged if k.upper() != key]
        merged.append((key, clean))
        existing_keys.add(key)

    _fill_missing("TITLE", title)
    _fill_missing("ARTIST", artist)
    _fill_missing("ALBUM", album)
    if int(track_number or 0) > 0:
        _upsert("TRACKNUMBER", str(int(track_number)))
    clean_date = str(date or "").strip()
    if clean_date:
        _upsert("DATE", clean_date)
    clean_lrc = _lazy_resolve("music_artwork").normalize_lrc_lyrics(lyrics_lrc)
    if clean_lrc:
        _upsert("LYRICS", clean_lrc)

    encoded = [f"{k}={v}".encode("utf-8") for k, v in merged if k]
    out = bytearray()
    out += struct.pack("<I", len(vendor_b)) + vendor_b
    out += struct.pack("<I", len(encoded))
    for c in encoded:
        out += struct.pack("<I", len(c)) + c
    return bytes(out)


def _build_flac_picture_block(cover_bytes: bytes) -> bytes:
    mime, width, height = _detect_image_info(cover_bytes)
    if not mime:
        return b""
    mime_b = mime.encode("ascii")
    desc_b = b"Front Cover"
    return (
        struct.pack(">I", 3)  # Type 3: Cover (front)
        + struct.pack(">I", len(mime_b))
        + mime_b
        + struct.pack(">I", len(desc_b))
        + desc_b
        + struct.pack(">IIII", width, height, 24, 0)
        + struct.pack(">I", len(cover_bytes))
        + cover_bytes
    )


def _tag_flac_file(
    file_path: Path,
    track: FreeMusicTrack,
    cover_bytes: bytes = b"",
    *,
    lyrics_lrc: str = "",
    track_number: int = 0,
    date: str = "",
) -> bool:
    """Safely inject/update FLAC Vorbis Comment (TITLE/ARTIST/ALBUM/LYRICS/TRACKNUMBER/DATE) & PICTURE."""
    tmp_path: Path | None = None
    try:
        orig_size = file_path.stat().st_size
        with open(file_path, "rb") as fp:
            if fp.read(4) != b"fLaC":
                return False
            streaminfo_block: tuple[int, bytes] | None = None
            other_blocks: list[tuple[int, bytes]] = []
            picture_blocks: list[tuple[int, bytes]] = []
            existing_vc_payload: bytes | None = None
            while True:
                hdr = fp.read(4)
                if len(hdr) < 4:
                    return False
                is_last = bool(hdr[0] & 0x80)
                btype = hdr[0] & 0x7F
                blen = (hdr[1] << 16) | (hdr[2] << 8) | hdr[3]
                payload = fp.read(blen)
                if len(payload) < blen:
                    return False
                if btype == 0 and streaminfo_block is None:
                    streaminfo_block = (0, payload)
                elif btype == 4:  # VORBIS_COMMENT
                    existing_vc_payload = payload
                elif btype == 6:  # PICTURE
                    picture_blocks.append((6, payload))
                elif btype != 1:  # skip old PADDING; rebuild cleanly
                    other_blocks.append((btype, payload))
                if is_last:
                    break
            audio_offset = fp.tell()

        if streaminfo_block is None or audio_offset > orig_size:
            return False

        vendor = "COZONE Aggregate Downloader"
        existing_comments: list[tuple[str, str]] = []
        if existing_vc_payload is not None:
            vendor, existing_comments = _parse_vorbis_comment_block(existing_vc_payload)

        clean_title = str(getattr(track, "title", "") or "").strip()
        clean_artist = str(getattr(track, "artist", "") or "").strip()
        clean_album = str(getattr(track, "album", "") or "").strip()
        clean_lrc = _lazy_resolve("music_artwork").normalize_lrc_lyrics(lyrics_lrc)
        eff_track_no = max(0, int(track_number or 0))
        clean_date = str(date or "").strip()

        new_vc_payload = _build_vorbis_comment_block(
            clean_title,
            clean_artist,
            clean_album,
            lyrics_lrc=clean_lrc,
            track_number=eff_track_no,
            date=clean_date,
            existing_comments=existing_comments,
            vendor=vendor,
        )
        vc_changed = (
            existing_vc_payload is None
            and bool(clean_title or clean_artist or clean_album or clean_lrc or eff_track_no or clean_date)
        ) or (existing_vc_payload is not None and new_vc_payload != existing_vc_payload)

        new_pic_payload = b""
        if not picture_blocks and cover_bytes and len(cover_bytes) <= _MAX_COVER_EMBED_BYTES:
            new_pic_payload = _build_flac_picture_block(cover_bytes)

        if not vc_changed and not new_pic_payload:
            return False

        blocks: list[tuple[int, bytes]] = [streaminfo_block, *other_blocks]
        if vc_changed:
            if len(new_vc_payload) <= 0xFFFFFF:
                blocks.append((4, new_vc_payload))
        elif existing_vc_payload is not None:
            blocks.append((4, existing_vc_payload))
        blocks.extend(picture_blocks)
        if new_pic_payload and len(new_pic_payload) <= 0xFFFFFF:
            blocks.append((6, new_pic_payload))

        written_blocks = [(bt, pl) for bt, pl in blocks if len(pl) <= 0xFFFFFF]
        expected_audio_bytes = orig_size - audio_offset
        expected_total = 4 + sum(4 + len(pl) for _bt, pl in written_blocks) + expected_audio_bytes

        tmp_path = file_path.with_name(f".{file_path.name}.{uuid.uuid4().hex[:8]}.tag.tmp")
        with open(file_path, "rb") as src, open(tmp_path, "wb") as dst:
            dst.write(b"fLaC")
            last_idx = len(written_blocks) - 1
            for idx, (btype, payload) in enumerate(written_blocks):
                flag = (0x80 if idx == last_idx else 0x00) | (btype & 0x7F)
                dst.write(
                    bytes(
                        (
                            flag,
                            (len(payload) >> 16) & 0xFF,
                            (len(payload) >> 8) & 0xFF,
                            len(payload) & 0xFF,
                        )
                    )
                )
                dst.write(payload)
            src.seek(audio_offset)
            while True:
                buf = src.read(256 * 1024)
                if not buf:
                    break
                dst.write(buf)
            dst.flush()
            _fsync_best_effort(dst.fileno())

        if tmp_path.stat().st_size == expected_total:
            _replace_with_retry(tmp_path, file_path)
            tmp_path = None
            return True
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise
        return False
    except Exception:  # noqa: BLE001
        return False
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return False


def _syncsafe_u32(val: int) -> bytes:
    return bytes((
        (val >> 21) & 0x7F,
        (val >> 14) & 0x7F,
        (val >> 7) & 0x7F,
        val & 0x7F,
    ))


def _id3v23_text_frame(frame_id: str, text: str, *, ascii_only: bool = False) -> bytes:
    clean = str(text or "").strip()
    if not clean:
        return b""
    if ascii_only:
        try:
            body = b"\x00" + clean.encode("latin-1")
            return frame_id.encode("ascii") + struct.pack(">I", len(body)) + b"\x00\x00" + body
        except UnicodeEncodeError:
            pass
    # Encoding 0x01 = UTF-16 with BOM (universal CJK support in Windows Explorer / players)
    body = b"\x01" + clean.encode("utf-16")
    return frame_id.encode("ascii") + struct.pack(">I", len(body)) + b"\x00\x00" + body


def _id3v23_uslt_frame(lyrics_text: str, *, language: str = "und") -> bytes:
    clean = _lazy_resolve("music_artwork").normalize_lrc_lyrics(lyrics_text)
    if not clean:
        return b""
    lang_clean = re.sub(r"[^a-z]", "", str(language or "und").strip().lower())
    lang3 = (lang_clean[:3] if len(lang_clean) >= 3 else "und").encode("ascii")
    # ID3v2.3 USLT: encoding(0x01 UTF-16) + 3-byte lang + empty UTF-16 descriptor (\x00\x00) + UTF-16 BOM lyrics
    body = b"\x01" + lang3 + b"\x00\x00" + clean.encode("utf-16")
    return b"USLT" + struct.pack(">I", len(body)) + b"\x00\x00" + body


def _id3v23_apic_frame(cover_bytes: bytes) -> bytes:
    mime, _w, _h = _detect_image_info(cover_bytes)
    if not mime:
        return b""
    body = b"\x00" + mime.encode("ascii") + b"\x00\x03\x00" + cover_bytes
    return b"APIC" + struct.pack(">I", len(body)) + b"\x00\x00" + body


def _parse_id3v2_frames(raw_tag: bytes, version_major: int) -> list[tuple[str, bytes]]:
    """Parse ID3v2.3 / ID3v2.4 frames into ``[(frame_id, body_bytes), ...]``."""
    frames: list[tuple[str, bytes]] = []
    if version_major not in (3, 4):
        return frames
    pos = 0
    n = len(raw_tag)
    while pos + 10 <= n:
        fid_raw = raw_tag[pos : pos + 4]
        if fid_raw == b"\x00\x00\x00\x00":
            break
        try:
            fid = fid_raw.decode("ascii")
        except UnicodeDecodeError:
            break
        if not fid.isalnum():
            break
        fsize = (
            _from_syncsafe_u32(raw_tag[pos + 4 : pos + 8])
            if version_major == 4
            else struct.unpack(">I", raw_tag[pos + 4 : pos + 8])[0]
        )
        pos += 10
        if fsize <= 0 or pos + fsize > n:
            break
        body = raw_tag[pos : pos + fsize]
        pos += fsize
        # Convert v2.4 UTF-8 text frames (0x03) to v2.3 UTF-16 (0x01) when preserving
        if version_major == 4 and fid.startswith("T") and body and body[0] == 0x03:
            text = body[1:].rstrip(b"\x00").decode("utf-8", errors="replace")
            body = b"\x01" + text.encode("utf-16")
        frames.append((fid, body))
    return frames


def _pack_id3v23_frame(frame_id: str, body: bytes) -> bytes:
    if not body:
        return b""
    return frame_id.encode("ascii") + struct.pack(">I", len(body)) + b"\x00\x00" + body


def _tag_mp3_file(
    file_path: Path,
    track: FreeMusicTrack,
    cover_bytes: bytes = b"",
    *,
    lyrics_lrc: str = "",
    track_number: int = 0,
    date: str = "",
    language: str = "und",
) -> bool:
    """Inject/update UTF-16 ID3v2.3 tags (TIT2/TPE1/TALB/TRCK/TYER/USLT/APIC) on an MP3 file."""
    tmp_path: Path | None = None
    try:
        orig_size = file_path.stat().st_size
        existing_frames: list[tuple[str, bytes]] = []
        audio_offset = 0
        had_id3 = False

        with open(file_path, "rb") as fp:
            head = fp.read(10)
            if len(head) == 10 and head[:3] == b"ID3":
                had_id3 = True
                ver_major = head[3]
                flags = head[5]
                tag_size = _from_syncsafe_u32(head[6:10])
                footer = 10 if (flags & 0x10) else 0
                audio_offset = 10 + tag_size + footer
                if audio_offset > orig_size:
                    return False
                if tag_size <= 8 * 1024 * 1024 and ver_major in (3, 4) and (flags & 0x80) == 0:
                    raw_tag = fp.read(tag_size)
                    # Skip ID3v2.3/2.4 extended header if present (bit 6)
                    start_off = 0
                    if (flags & 0x40) and len(raw_tag) >= 4:
                        ext_sz = (
                            _from_syncsafe_u32(raw_tag[:4])
                            if ver_major == 4
                            else struct.unpack(">I", raw_tag[:4])[0] + 4
                        )
                        if 0 < ext_sz < len(raw_tag):
                            start_off = ext_sz
                    existing_frames = _parse_id3v2_frames(raw_tag[start_off:], ver_major)
            elif len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
                audio_offset = 0
            else:
                return False

        expected_audio_bytes = orig_size - audio_offset
        if expected_audio_bytes <= 0:
            return False

        clean_title = str(getattr(track, "title", "") or "").strip()
        clean_artist = str(getattr(track, "artist", "") or "").strip()
        clean_album = str(getattr(track, "album", "") or "").strip()
        clean_lrc = _lazy_resolve("music_artwork").normalize_lrc_lyrics(lyrics_lrc)
        eff_track_no = max(0, int(track_number or 0))
        year4 = _extract_year_4digit(date)

        existing_ids = {fid for fid, _ in existing_frames}
        has_new_cover = bool(cover_bytes and len(cover_bytes) <= _MAX_COVER_EMBED_BYTES and _detect_image_info(cover_bytes)[0])

        replace_ids: set[str] = set()
        additions: list[bytes] = []

        if clean_title and "TIT2" not in existing_ids:
            additions.append(_id3v23_text_frame("TIT2", clean_title))
        if clean_artist and "TPE1" not in existing_ids:
            additions.append(_id3v23_text_frame("TPE1", clean_artist))
        if clean_album and "TALB" not in existing_ids:
            additions.append(_id3v23_text_frame("TALB", clean_album))
        if eff_track_no > 0:
            replace_ids.add("TRCK")
            additions.append(_id3v23_text_frame("TRCK", str(eff_track_no), ascii_only=True))
        if year4:
            replace_ids.add("TYER")
            additions.append(_id3v23_text_frame("TYER", year4, ascii_only=True))
        if clean_lrc:
            replace_ids.add("USLT")
            additions.append(_id3v23_uslt_frame(clean_lrc, language=language))
        if has_new_cover:
            replace_ids.add("APIC")
            additions.append(_id3v23_apic_frame(cover_bytes))

        additions = [a for a in additions if a]
        if not additions:
            return False

        frames = bytearray()
        for fid, body in existing_frames:
            if fid in replace_ids:
                continue
            frames += _pack_id3v23_frame(fid, body)
        for packed in additions:
            frames += packed

        if not frames:
            return False

        # Avoid rewriting identical tags when already ID3v2.3
        if had_id3 and existing_frames:
            orig_repacked = b"".join(_pack_id3v23_frame(fid, body) for fid, body in existing_frames)
            if bytes(frames) == orig_repacked:
                return False

        id3_header = b"ID3\x03\x00\x00" + _syncsafe_u32(len(frames))
        expected_total = 10 + len(frames) + expected_audio_bytes
        tmp_path = file_path.with_name(f".{file_path.name}.{uuid.uuid4().hex[:8]}.tag.tmp")
        with open(file_path, "rb") as src, open(tmp_path, "wb") as dst:
            dst.write(id3_header)
            dst.write(frames)
            src.seek(audio_offset)
            while True:
                buf = src.read(256 * 1024)
                if not buf:
                    break
                dst.write(buf)
            dst.flush()
            _fsync_best_effort(dst.fileno())

        if tmp_path.stat().st_size == expected_total:
            _replace_with_retry(tmp_path, file_path)
            tmp_path = None
            return True
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise
        return False
    except Exception:  # noqa: BLE001
        return False
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return False


def write_lrc_sidecar(
    audio_path: Path | str,
    lyrics_lrc: str,
    *,
    track: FreeMusicTrack | None = None,
    include_headers: bool = False,
    encoding: str = "utf-8",
) -> Path | None:
    """Atomically write a synced ``.lrc`` sidecar file next to *audio_path*.

    Uses a same-directory temp file + ``flush`` + ``fsync`` + ``os.replace`` so partial
    or ENOSPC-interrupted writes never corrupt or leave orphaned ``.part`` files behind.
    Returns the written ``.lrc`` :class:`Path`, or ``None`` when *lyrics_lrc* is empty.
    """
    normalized = _lazy_resolve("music_artwork").normalize_lrc_lyrics(lyrics_lrc)
    if not normalized:
        return None

    content = normalized
    if include_headers and track is not None:
        low = normalized.lower()
        hdrs: list[str] = []
        if track.title and "[ti:" not in low:
            hdrs.append(f"[ti:{str(track.title).strip()}]")
        if track.artist and "[ar:" not in low:
            hdrs.append(f"[ar:{str(track.artist).strip()}]")
        if track.album and "[al:" not in low:
            hdrs.append(f"[al:{str(track.album).strip()}]")
        if hdrs:
            content = "\n".join(hdrs) + "\n" + normalized

    payload = (content + "\n").encode(encoding)
    lrc_path = Path(audio_path).with_suffix(".lrc")
    lrc_path.parent.mkdir(parents=True, exist_ok=True)

    fd = -1
    tmp_path: Path | None = None
    committed = False
    try:
        fd, raw_tmp = tempfile.mkstemp(
            prefix=f".{lrc_path.name}.",
            suffix=".part",
            dir=str(lrc_path.parent),
        )
        tmp_path = Path(raw_tmp)
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(payload)
            fh.flush()
            _fsync_best_effort(fh.fileno())
        _replace_with_retry(tmp_path, lrc_path)
        committed = True
        return lrc_path
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if not committed and tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def embed_lyrics_and_tags(
    file_path: Path | str,
    track: FreeMusicTrack,
    *,
    lyrics_lrc: str = "",
    lyrics: str = "",
    cover_bytes: bytes = b"",
    track_number: int = 0,
    date: str = "",
    year: str = "",
    language: str = "und",
    ext: str = "",
    write_sidecar: bool = False,
) -> bool:
    """Pure-Python metadata, cover-art & synced ``.lrc`` lyrics tagger for FLAC & MP3.

    - FLAC: Vorbis Comment (``TITLE``, ``ARTIST``, ``ALBUM``, ``LYRICS``, ``TRACKNUMBER``,
      ``DATE``) + Front Cover ``PICTURE`` block.
    - MP3: ID3v2.3 (``TIT2``, ``TPE1``, ``TALB``, ``USLT``, ``TRCK``, ``TYER``, ``APIC``).
    - Optional atomic ``.lrc`` sidecar writing when ``write_sidecar=True``.
    """
    path = Path(file_path)
    resolved_ext = (ext or path.suffix.lstrip(".")).strip().lower()
    eff_lyrics = _lazy_resolve("music_artwork").normalize_lrc_lyrics(
        lyrics_lrc
        or lyrics
        or str(getattr(track, "lyrics_lrc", "") or "")
        or str(getattr(track, "lyrics", "") or "")
    )
    eff_track_no = max(0, int(track_number or 0) or int(getattr(track, "track_number", 0) or 0))
    eff_date = str(
        date
        or year
        or getattr(track, "date", "")
        or getattr(track, "year", "")
        or ""
    ).strip()

    tagged = False
    if resolved_ext == "flac":
        tagged = _tag_flac_file(
            path,
            track,
            cover_bytes=cover_bytes,
            lyrics_lrc=eff_lyrics,
            track_number=eff_track_no,
            date=eff_date,
        )
    elif resolved_ext == "mp3":
        tagged = _tag_mp3_file(
            path,
            track,
            cover_bytes=cover_bytes,
            lyrics_lrc=eff_lyrics,
            track_number=eff_track_no,
            date=eff_date,
            language=language,
        )

    sidecar_written = False
    if write_sidecar and eff_lyrics:
        sidecar_written = write_lrc_sidecar(path, eff_lyrics, track=track) is not None

    return bool(tagged or sidecar_written)


def _decode_id3_text_body(body: bytes) -> str:
    if not body:
        return ""
    enc = body[0]
    raw = body[1:]
    try:
        if enc == 0:
            return raw.rstrip(b"\x00").decode("latin-1", errors="replace")
        if enc == 1:
            return raw.decode("utf-16", errors="replace").rstrip("\x00")
        if enc == 2:
            return raw.decode("utf-16-be", errors="replace").rstrip("\x00")
        if enc == 3:
            return raw.rstrip(b"\x00").decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _decode_id3_uslt_body(body: bytes) -> tuple[str, str, str]:
    """Decode an ID3v2 USLT frame body into ``(language, descriptor, lyrics_text)``."""
    if len(body) < 5:
        return "", "", ""
    enc = body[0]
    lang = body[1:4].decode("ascii", errors="replace")
    rest = body[4:]
    try:
        if enc in (0, 3):
            codec = "latin-1" if enc == 0 else "utf-8"
            sep = rest.find(b"\x00")
            if sep < 0:
                return lang, "", rest.decode(codec, errors="replace")
            return (
                lang,
                rest[:sep].decode(codec, errors="replace"),
                rest[sep + 1 :].decode(codec, errors="replace").rstrip("\x00"),
            )
        if enc in (1, 2):
            codec = "utf-16" if enc == 1 else "utf-16-be"
            sep = -1
            for i in range(0, len(rest) - 1, 2):
                if rest[i] == 0 and rest[i + 1] == 0:
                    sep = i
                    break
            if sep < 0:
                return lang, "", rest.decode(codec, errors="replace").rstrip("\x00")
            desc = rest[:sep].decode(codec, errors="replace") if sep > 0 else ""
            lyrics = rest[sep + 2 :].decode(codec, errors="replace").rstrip("\x00")
            return lang, desc, lyrics
    except Exception:  # noqa: BLE001
        return lang, "", ""
    return lang, "", ""


def read_embedded_tags(file_path: Path | str) -> dict[str, object]:
    """Pure-Python tag reader for FLAC (Vorbis Comment + PICTURE) & MP3 (ID3v2.3/2.4)."""
    path = Path(file_path)
    out: dict[str, object] = {
        "format": "",
        "title": "",
        "artist": "",
        "album": "",
        "lyrics": "",
        "track_number": "",
        "date": "",
        "has_picture": False,
        "picture_mime": "",
    }
    try:
        with open(path, "rb") as fp:
            head = fp.read(10)
            if head.startswith(b"fLaC"):
                out["format"] = "flac"
                fp.seek(4)
                comments_map: dict[str, str] = {}
                while True:
                    hdr = fp.read(4)
                    if len(hdr) < 4:
                        break
                    is_last = bool(hdr[0] & 0x80)
                    btype = hdr[0] & 0x7F
                    blen = (hdr[1] << 16) | (hdr[2] << 8) | hdr[3]
                    payload = fp.read(blen)
                    if len(payload) < blen:
                        break
                    if btype == 4:
                        _vendor, pairs = _parse_vorbis_comment_block(payload)
                        for k, v in pairs:
                            comments_map[k.upper()] = v
                    elif btype == 6 and len(payload) >= 8:
                        out["has_picture"] = True
                        mlen = struct.unpack_from(">I", payload, 4)[0]
                        if 8 + mlen <= len(payload):
                            out["picture_mime"] = payload[8 : 8 + mlen].decode("ascii", errors="replace")
                    if is_last:
                        break
                out["title"] = comments_map.get("TITLE", "")
                out["artist"] = comments_map.get("ARTIST", "")
                out["album"] = comments_map.get("ALBUM", "")
                out["lyrics"] = comments_map.get("LYRICS", "")
                out["track_number"] = comments_map.get("TRACKNUMBER", "")
                out["date"] = comments_map.get("DATE", "")
                out["comments"] = comments_map
                return out

            if len(head) == 10 and head[:3] == b"ID3":
                out["format"] = "mp3"
                ver_major = head[3]
                tag_size = _from_syncsafe_u32(head[6:10])
                raw_tag = fp.read(min(tag_size, 8 * 1024 * 1024))
                frames = _parse_id3v2_frames(raw_tag, ver_major)
                out["frame_ids"] = [fid for fid, _ in frames]
                for fid, body in frames:
                    if fid == "TIT2":
                        out["title"] = _decode_id3_text_body(body)
                    elif fid == "TPE1":
                        out["artist"] = _decode_id3_text_body(body)
                    elif fid == "TALB":
                        out["album"] = _decode_id3_text_body(body)
                    elif fid == "TRCK":
                        out["track_number"] = _decode_id3_text_body(body)
                    elif fid in ("TYER", "TDRC"):
                        out["date"] = _decode_id3_text_body(body)
                    elif fid == "USLT":
                        lang, _desc, lrc = _decode_id3_uslt_body(body)
                        out["lyrics"] = lrc
                        out["lyrics_language"] = lang
                    elif fid == "APIC":
                        out["has_picture"] = True
                        if len(body) > 2:
                            sep = body.find(b"\x00", 1)
                            if sep > 1:
                                out["picture_mime"] = body[1:sep].decode("ascii", errors="replace")
                return out
    except OSError:
        pass
    return out


def embed_audio_metadata(
    file_path: Path,
    track: FreeMusicTrack,
    *,
    cover_bytes: bytes = b"",
    ext: str = "",
    lyrics_lrc: str = "",
    track_number: int = 0,
    date: str = "",
) -> bool:
    """Best-effort pure-Python metadata, lyrics & cover art embedding (FLAC / MP3)."""
    return embed_lyrics_and_tags(
        file_path,
        track,
        lyrics_lrc=lyrics_lrc,
        cover_bytes=cover_bytes,
        track_number=track_number,
        date=date,
        ext=ext,
        write_sidecar=False,
    )


def _best_effort_fetch_cover(track: FreeMusicTrack, *, proxy: str | None = None, stop=None) -> bytes:
    url = str(getattr(track, "cover_url", "") or "").strip()
    if not url or _is_stopped(stop):
        return b""
    try:
        raw = _lazy_resolve("music_artwork").fetch_cover_bytes(url, timeout=2.5, proxy=proxy)
        if raw and len(raw) <= _MAX_COVER_EMBED_BYTES:
            return bytes(raw)
    except Exception:  # noqa: BLE001
        return b""
    return b""


# ---------------------------------------------------------------------------
# Search API (Pure Aggregate)
# ---------------------------------------------------------------------------
def search_music(
    query_or_source: str,
    query: str | None = None,
    *,
    source_filter: str = "all",
    limit: int = 36,
    proxy: str | None = None,
    stop=None,
    hub: FreeMusicHub | None = None,
    on_first_wave: Callable[[tuple[FreeMusicTrack, ...]], None] | None = None,
    federated_timeout_s: float = 6.0,
    first_wave_grace_s: float = 3.2,
) -> MusicSearchResult:
    """Search aggregate multi-platform tracks or load a NetEase / QQ playlist URL.

    Accepts both ``search_music("晴天")`` and backward-compatible ``search_music("aggregate", "晴天")``.
    """
    if query is None:
        q = str(query_or_source or "").strip()
    else:
        q = str(query or "").strip()

    if not q:
        return MusicSearchResult(source="aggregate", query="", tracks=(), source_counts={})

    _check_stopped(stop)
    is_pl = is_playlist_or_album_query(q)
    active_hub = hub if hub is not None else _lazy_resolve("FreeMusicHub")(proxy=proxy)
    cap = max(1, min(int(limit or 36), 200))

    def _wrapped_first_wave(rows: list[FreeMusicTrack]) -> None:
        if callable(on_first_wave) and rows and not _is_stopped(stop):
            try:
                on_first_wave(tuple(rows))
            except Exception:  # noqa: BLE001
                pass

    tracks = tuple(
        active_hub.search_tracks(
            q,
            source_filter=source_filter or "all",
            limit=cap,
            stop=stop,
            federated_timeout_s=federated_timeout_s,
            first_wave_grace_s=first_wave_grace_s,
            on_first_wave=_wrapped_first_wave if callable(on_first_wave) else None,
        )
    )
    counts = dict(Counter(str(t.source or "").lower() for t in tracks if t.source))
    return MusicSearchResult(
        source="aggregate",
        query=q,
        tracks=tracks,
        source_counts=counts,
        is_playlist=is_pl,
    )


# ---------------------------------------------------------------------------
# Download API (Resilient Multi-Tier + Cross-Source Fallback + Tagging)
# ---------------------------------------------------------------------------
def fetch_lyrics_lrc(
    track: FreeMusicTrack,
    *,
    timeout: float = 2.5,
    proxy: str | None = None,
    stop=None,
) -> str:
    """Fetch normalized synced ``.lrc`` lyrics via ``music_lyrics`` with ``music_artwork`` fallback.

    Pure metadata/lyrics fetcher (zero audio playback engine):
    1. Uses inline ``track.lyrics_lrc`` / ``track.lyrics`` when already attached.
    2. Skips vocal lyric lookups for pure-instrumental / acoustic reference tracks.
    3. Queries :func:`cozone.core.music_lyrics.fetch_lyrics_for_track` (LRCLIB + NetEase/QQ
       bilingual ``tlyric``/``trans`` + Meting + similarity guard + per-host circuit breakers).
    4. Falls back to :func:`cozone.core.music_artwork.fetch_track_lrc` if needed.
    Never raises; returns ``""`` when unavailable or stopped.
    """
    if _is_stopped(stop):
        return ""
    artwork_mod = _lazy_resolve("music_artwork")
    inline = str(getattr(track, "lyrics_lrc", "") or getattr(track, "lyrics", "") or "").strip()
    if inline:
        return artwork_mod.normalize_lrc_lyrics(inline)

    title = str(getattr(track, "title", "") or "").strip()
    artist = str(getattr(track, "artist", "") or "").strip()
    album = str(getattr(track, "album", "") or "").strip()
    source = str(getattr(track, "source", "") or "").strip()
    rid = str(getattr(track, "rid", "") or "").strip()
    duration_s = float(getattr(track, "duration_s", 0) or 0)

    lyrics_mod = _lazy_resolve("music_lyrics")
    if lyrics_mod.is_instrumental_track(title, artist, album):
        return ""

    try:
        lines = lyrics_mod.fetch_lyrics_for_track(
            title=title,
            artist=artist,
            source=source,
            rid=rid,
            duration_s=duration_s,
            album=album,
            timeout=timeout,
            proxy=proxy,
        )
        if lines:
            formatted = lyrics_mod.format_lrc_lines(lines)
            normalized = artwork_mod.normalize_lrc_lyrics(formatted)
            if normalized:
                return normalized
    except Exception:  # noqa: BLE001
        pass

    if _is_stopped(stop):
        return ""
    try:
        return artwork_mod.fetch_track_lrc(
            source=source,
            rid=rid,
            timeout=timeout,
            proxy=proxy,
        )
    except Exception:  # noqa: BLE001
        return ""


def _best_effort_fetch_lyrics(track: FreeMusicTrack, *, proxy: str | None = None, stop=None) -> str:
    return fetch_lyrics_lrc(track, timeout=2.5, proxy=proxy, stop=stop)


def _is_truncated_vip_preview(track: FreeMusicTrack, actual_quality: str, written_bytes: int) -> bool:
    """Detect 30-second VIP preview stubs on full-length songs (> 2 min)."""
    dur = int(getattr(track, "duration_s", 0) or 0)
    if dur < 120:
        return False
    # For lossless (>500kbps) a 2+ minute track is always > 5 MB; < 800 KB is definitely a stub.
    if actual_quality in ("lossless", "hires", "dsd_master") and written_bytes < 800 * 1024:
        return True
    # For 320k (~40 KB/s), a 2+ minute track is > 4.5 MB; < 450 KB (~11s) is a stub.
    if actual_quality == "exhigh" and written_bytes < 450 * 1024:
        return True
    return False


def download_aggregated_track(
    track: FreeMusicTrack,
    *,
    dest_dir: Path,
    quality: str = DEFAULT_DOWNLOAD_QUALITY,
    proxy: str | None = None,
    stop=None,
    on_progress: Callable | None = None,
    on_stage: Callable[[str], None] | None = None,
    hub: FreeMusicHub | None = None,
    http_session: requests.Session | None = None,
    skip_existing: bool = True,
    organize_by_artist: bool = False,
    embed_metadata: bool = True,
    fetch_cover: bool = True,
    naming_template: str = DEFAULT_NAMING_TEMPLATE,
    track_number: int = 0,
    date: str = "",
    lyrics_lrc: str = "",
    embed_lyrics: bool = True,
    lrc_sidecar: bool = False,
    fetch_lyrics: bool = False,
) -> MusicDownloadResult:
    """Resolve and download one aggregated track with integrity verification, fallback, tagging & LRC."""
    t_start = time.monotonic()
    req_q = normalize_quality(quality)
    eff_template = normalize_naming_template(naming_template)
    eff_track_no = max(0, int(track_number or 0) or int(getattr(track, "track_number", 0) or 0))
    eff_date = str(date or getattr(track, "date", "") or getattr(track, "year", "") or "").strip()
    base_dest_dir = Path(dest_dir)
    target_dir = _track_target_dir(
        base_dest_dir,
        track,
        organize_by_artist=organize_by_artist,
        naming_template=eff_template,
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    title_disp = f"{track.artist} - {track.title}" if track.artist else track.title

    def _stage(msg: str) -> None:
        if callable(on_stage):
            try:
                on_stage(msg)
            except Exception:  # noqa: BLE001
                pass

    try:
        _check_stopped(stop)
        if skip_existing:
            existing = _find_existing_track_file(
                target_dir,
                track,
                req_q,
                naming_template=eff_template,
                track_number=eff_track_no,
            )
            if existing is not None:
                size_b = existing.stat().st_size
                return MusicDownloadResult(
                    ok=True,
                    source="aggregate",
                    title=title_disp,
                    saved_paths=(existing,),
                    dest_dir=target_dir,
                    requested_quality=req_q,
                    actual_quality=req_q,
                    quality_label=quality_short_badge(req_q),
                    codec=existing.suffix.lstrip("."),
                    source_label=track.source_label or "聚合",
                    total_bytes=size_b,
                    elapsed_s=round(time.monotonic() - t_start, 2),
                    skipped_existing=1,
                )

        active_hub = hub if hub is not None else _lazy_resolve("FreeMusicHub")(proxy=proxy)
        track_cls = _lazy_resolve("FreeMusicTrack")
        tier_attempts: list[str] = [req_q, *_FALLBACK_LADDER.get(req_q, ())]
        tried_urls: set[str] = set()
        kuwo_san_http_fallbacks: list[tuple[FreeMusicTrack, ResolvedStream, str]] = []
        last_err = ""
        saved_path: Path | None = None
        saved_stream: ResolvedStream | None = None
        saved_track: FreeMusicTrack = track
        saved_bytes = 0
        saved_ext = ""
        saved_duration_s: float | None = None
        disk_full = False

        # Candidate tracks: primary track first, then any attached cross-platform candidates (C08),
        # plus on-demand cross-source mirrors if earlier candidates fail.
        candidate_tracks: list[FreeMusicTrack] = [track]
        seen_track_ids: set[str] = {track.track_id}
        for attached in getattr(track, "candidate_tracks", ()) or ():
            if isinstance(attached, track_cls) and attached.track_id not in seen_track_ids:
                seen_track_ids.add(attached.track_id)
                candidate_tracks.append(attached)
        cross_searched = False

        idx = 0
        while idx < len(candidate_tracks) and saved_path is None and not disk_full:
            cand_track = candidate_tracks[idx]
            idx += 1
            for tier_idx, attempt_q in enumerate(tier_attempts):
                _check_stopped(stop)
                if tier_idx == 0 and idx == 1:
                    _stage(f"正在解析 {quality_short_badge(attempt_q)} 音源…")
                else:
                    _stage(f"自动切换 {cand_track.source_label or '备用源'} · {quality_short_badge(attempt_q)}…")

                try:
                    stream = active_hub.resolve_stream(
                        cand_track,
                        quality=attempt_q,
                        stop=stop,
                        allow_netdisk_probe=False,
                    )
                except Exception as exc:  # noqa: BLE001
                    last_err = str(exc)
                    continue

                if not stream or not str(stream.url or "").strip():
                    last_err = "音源未返回有效音频直链"
                    continue
                if stream.url in tried_urls:
                    continue
                tried_urls.add(stream.url)

                badge = sanitize_filename(
                    stream.badge_text or quality_short_badge(stream.actual_quality),
                    fallback="",
                    max_len=24,
                )
                init_ext = _infer_audio_extension(stream.codec, stream.url)
                dest_path = render_music_output_path(
                    base_dest_dir,
                    track,
                    init_ext,
                    naming_template=eff_template,
                    track_number=eff_track_no,
                    quality_badge=badge,
                    organize_by_artist=organize_by_artist,
                    avoid_conflict=not skip_existing,
                )
                if skip_existing and dest_path.is_file():
                    try:
                        if dest_path.stat().st_size >= _MIN_VALID_AUDIO_BYTES:
                            return MusicDownloadResult(
                                ok=True,
                                source="aggregate",
                                title=title_disp,
                                saved_paths=(dest_path,),
                                dest_dir=dest_path.parent,
                                requested_quality=req_q,
                                actual_quality=normalize_quality(stream.actual_quality),
                                quality_label=stream.badge_text or quality_short_badge(stream.actual_quality),
                                codec=dest_path.suffix.lstrip("."),
                                source_label=stream.source_label or cand_track.source_label or "聚合",
                                total_bytes=dest_path.stat().st_size,
                                elapsed_s=round(time.monotonic() - t_start, 2),
                                downgraded=quality_rank(stream.actual_quality) < quality_rank(req_q),
                                skipped_existing=1,
                            )
                    except OSError:
                        pass

                actual_q = normalize_quality(stream.actual_quality)
                verified_reports: list[AudioIntegrityReport] = []
                committed_paths: list[Path] = []

                def _validate_before_commit(
                    part_path: Path,
                    _written: int,
                    ctype: str,
                    mhead: bytes,
                    declared_total: int,
                ) -> None:
                    real_ext = _infer_audio_extension(stream.codec, stream.url, ctype, magic_head=mhead)
                    report = verify_downloaded_audio_integrity(
                        part_path,
                        expected_duration_s=track.duration_s or cand_track.duration_s,
                        actual_quality=actual_q,
                        expected_ext=real_ext,
                        content_type=ctype,
                        declared_content_length=declared_total,
                    )
                    if not report.ok:
                        raise _AudioIntegrityError(report)
                    verified_reports.append(report)

                def _resolve_commit_path(ctype: str, mhead: bytes) -> Path:
                    real_ext = _infer_audio_extension(stream.codec, stream.url, ctype, magic_head=mhead)
                    if real_ext and real_ext != dest_path.suffix.lstrip(".").lower():
                        final_p = render_music_output_path(
                            base_dest_dir,
                            track,
                            real_ext,
                            naming_template=eff_template,
                            track_number=eff_track_no,
                            quality_badge=badge,
                            organize_by_artist=organize_by_artist,
                            avoid_conflict=not skip_existing,
                        )
                    else:
                        final_p = dest_path
                    committed_paths.append(final_p)
                    return final_p

                _stage(f"正在下载 {stream.badge_text or quality_short_badge(stream.actual_quality)}…")
                try:
                    written, _content_type, _magic_head = _stream_url_to_file(
                        stream.url,
                        dest_path,
                        headers=dict(stream.headers or {}),
                        proxy=proxy,
                        stop=stop,
                        on_progress=on_progress,
                        http_session=http_session,
                        validator=_validate_before_commit,
                        resolve_final_path=_resolve_commit_path,
                        allow_kuwo_san_http_fallback=False,
                    )
                except InterruptedError:
                    raise
                except _KuwoSanMismatchError as exc:
                    last_err = str(exc) or "酷我 CDN 证书 SAN 不匹配，正在切换验证线路"
                    if exc.fallback_url and exc.fallback_url not in tried_urls:
                        kuwo_san_http_fallbacks.append((cand_track, stream, exc.fallback_url))
                    continue
                except _AudioIntegrityError as exc:
                    last_err = str(exc) or "检测到 VIP 试听片段，正在切换完整音源"
                    continue
                except OSError as exc:
                    if _is_enospc_error(exc):
                        disk_full = True
                        last_err = "磁盘空间不足（ENOSPC），已清理临时文件"
                        break
                    last_err = str(exc)
                    continue
                except Exception as exc:  # noqa: BLE001
                    if _is_enospc_error(exc):
                        disk_full = True
                        last_err = "磁盘空间不足（ENOSPC），已清理临时文件"
                        break
                    last_err = str(exc)
                    continue

                saved_path = committed_paths[-1] if committed_paths else dest_path
                saved_stream = stream
                saved_track = cand_track
                saved_bytes = written
                saved_ext = saved_path.suffix.lstrip(".").lower()
                if verified_reports:
                    saved_duration_s = verified_reports[-1].duration_s
                break

            # If primary track completely failed across all tiers, look up 1-2 alternate platform mirrors
            if saved_path is None and not disk_full and not cross_searched and not _is_stopped(stop):
                cross_searched = True
                alt_query = f"{track.artist} {track.title}".strip() or track.title
                if alt_query:
                    try:
                        _stage("正在检索备用平台音源…")
                        alts = active_hub.search_tracks(
                            alt_query,
                            limit=8,
                            stop=stop,
                            federated_timeout_s=3.0,
                            first_wave_grace_s=0.6,
                        )
                        for alt in alts:
                            if alt.track_id in seen_track_ids:
                                continue
                            if alt.source != track.source and len(candidate_tracks) < 5:
                                seen_track_ids.add(alt.track_id)
                                candidate_tracks.append(alt)
                    except Exception:  # noqa: BLE001
                        pass

        # Last-resort safe HTTP fallback strictly for *.sycdn.kuwo.cn SAN mismatches
        # after all verified HTTPS tiers & cross-platform mirrors were exhausted (TLS verify stays ON).
        if saved_path is None and not disk_full and kuwo_san_http_fallbacks and not _is_stopped(stop):
            for fb_track, fb_stream, fb_url in kuwo_san_http_fallbacks:
                _check_stopped(stop)
                if fb_url in tried_urls:
                    continue
                tried_urls.add(fb_url)
                fb_badge = sanitize_filename(
                    fb_stream.badge_text or quality_short_badge(fb_stream.actual_quality),
                    fallback="",
                    max_len=24,
                )
                fb_init_ext = _infer_audio_extension(fb_stream.codec, fb_url)
                fb_dest = render_music_output_path(
                    base_dest_dir,
                    track,
                    fb_init_ext,
                    naming_template=eff_template,
                    track_number=eff_track_no,
                    quality_badge=fb_badge,
                    organize_by_artist=organize_by_artist,
                    avoid_conflict=not skip_existing,
                )
                fb_actual_q = normalize_quality(fb_stream.actual_quality)
                fb_reports: list[AudioIntegrityReport] = []
                fb_committed: list[Path] = []

                def _fb_validate(
                    part_path: Path,
                    _written: int,
                    ctype: str,
                    mhead: bytes,
                    declared_total: int,
                    _fb_stream: ResolvedStream = fb_stream,
                    _fb_track: FreeMusicTrack = fb_track,
                    _fb_url: str = fb_url,
                    _fb_actual_q: str = fb_actual_q,
                    _fb_reports: list[AudioIntegrityReport] = fb_reports,
                ) -> None:
                    real_ext = _infer_audio_extension(_fb_stream.codec, _fb_url, ctype, magic_head=mhead)
                    report = verify_downloaded_audio_integrity(
                        part_path,
                        expected_duration_s=track.duration_s or _fb_track.duration_s,
                        actual_quality=_fb_actual_q,
                        expected_ext=real_ext,
                        content_type=ctype,
                        declared_content_length=declared_total,
                    )
                    if not report.ok:
                        raise _AudioIntegrityError(report)
                    _fb_reports.append(report)

                def _fb_resolve_path(
                    ctype: str,
                    mhead: bytes,
                    _fb_stream: ResolvedStream = fb_stream,
                    _fb_url: str = fb_url,
                    _fb_dest: Path = fb_dest,
                    _fb_badge: str = fb_badge,
                    _fb_committed: list[Path] = fb_committed,
                ) -> Path:
                    real_ext = _infer_audio_extension(_fb_stream.codec, _fb_url, ctype, magic_head=mhead)
                    if real_ext and real_ext != _fb_dest.suffix.lstrip(".").lower():
                        final_p = render_music_output_path(
                            base_dest_dir,
                            track,
                            real_ext,
                            naming_template=eff_template,
                            track_number=eff_track_no,
                            quality_badge=_fb_badge,
                            organize_by_artist=organize_by_artist,
                            avoid_conflict=not skip_existing,
                        )
                    else:
                        final_p = _fb_dest
                    _fb_committed.append(final_p)
                    return final_p

                _stage("检测到酷我 CDN 证书 SAN 不匹配，正在切换安全 HTTP 备用线路…")
                try:
                    written, _ct, _mh = _stream_url_to_file(
                        fb_url,
                        fb_dest,
                        headers=dict(fb_stream.headers or {}),
                        proxy=proxy,
                        stop=stop,
                        on_progress=on_progress,
                        http_session=http_session,
                        validator=_fb_validate,
                        resolve_final_path=_fb_resolve_path,
                        allow_kuwo_san_http_fallback=False,
                    )
                except InterruptedError:
                    raise
                except _AudioIntegrityError as exc:
                    last_err = str(exc) or "检测到 VIP 试听片段"
                    continue
                except OSError as exc:
                    if _is_enospc_error(exc):
                        disk_full = True
                        last_err = "磁盘空间不足（ENOSPC），已清理临时文件"
                        break
                    last_err = str(exc)
                    continue
                except Exception as exc:  # noqa: BLE001
                    if _is_enospc_error(exc):
                        disk_full = True
                        last_err = "磁盘空间不足（ENOSPC），已清理临时文件"
                        break
                    last_err = str(exc)
                    continue

                saved_path = fb_committed[-1] if fb_committed else fb_dest
                saved_stream = fb_stream
                saved_track = fb_track
                saved_bytes = written
                saved_ext = saved_path.suffix.lstrip(".").lower()
                if fb_reports:
                    saved_duration_s = fb_reports[-1].duration_s
                break

        if saved_path is None or saved_stream is None:
            return MusicDownloadResult(
                ok=False,
                source="aggregate",
                title=title_disp,
                dest_dir=target_dir,
                requested_quality=req_q,
                error=last_err or "未解析到可下载的完整音频直链",
            )

        eff_lyrics = _lazy_resolve("music_artwork").normalize_lrc_lyrics(
            lyrics_lrc
            or str(getattr(track, "lyrics_lrc", "") or "")
            or str(getattr(track, "lyrics", "") or "")
        )
        if not eff_lyrics and fetch_lyrics and (embed_lyrics or lrc_sidecar) and not _is_stopped(stop):
            eff_lyrics = _best_effort_fetch_lyrics(saved_track, proxy=proxy, stop=stop)
            if not eff_lyrics and saved_track.track_id != track.track_id and not _is_stopped(stop):
                eff_lyrics = _best_effort_fetch_lyrics(track, proxy=proxy, stop=stop)

        tagged = False
        lyrics_embedded = False
        if embed_metadata and saved_ext in ("flac", "mp3") and not _is_stopped(stop):
            _stage("正在写入歌名、歌词与封面标签…")
            cover_bytes = (
                _best_effort_fetch_cover(track, proxy=proxy, stop=stop)
                if fetch_cover
                else b""
            )
            tag_lrc = eff_lyrics if embed_lyrics else ""
            try:
                tagged = embed_lyrics_and_tags(
                    saved_path,
                    track,
                    lyrics_lrc=tag_lrc,
                    cover_bytes=cover_bytes,
                    track_number=eff_track_no,
                    date=eff_date,
                    ext=saved_ext,
                    write_sidecar=False,
                )
                lyrics_embedded = bool(tagged and tag_lrc)
            except OSError:
                tagged = False
                lyrics_embedded = False
            try:
                saved_bytes = saved_path.stat().st_size
            except OSError:
                pass

        lrc_written_path: Path | None = None
        if lrc_sidecar and eff_lyrics and not _is_stopped(stop):
            try:
                lrc_written_path = write_lrc_sidecar(saved_path, eff_lyrics, track=track)
            except OSError:
                lrc_written_path = None

        elapsed = max(0.01, time.monotonic() - t_start)
        actual_q = normalize_quality(saved_stream.actual_quality)
        downgraded = quality_rank(actual_q) < quality_rank(req_q)
        return MusicDownloadResult(
            ok=True,
            source="aggregate",
            title=title_disp,
            saved_paths=(saved_path,),
            dest_dir=saved_path.parent,
            requested_quality=req_q,
            actual_quality=actual_q,
            quality_label=saved_stream.badge_text or quality_short_badge(actual_q),
            codec=saved_ext or saved_stream.codec,
            source_label=saved_stream.source_label or track.source_label or "聚合",
            total_bytes=saved_bytes,
            elapsed_s=round(elapsed, 2),
            avg_speed_bps=saved_bytes / elapsed,
            downgraded=downgraded,
            tagged=tagged,
            lrc_path=lrc_written_path,
            lyrics_embedded=lyrics_embedded,
            duration_s=saved_duration_s,
        )
    except InterruptedError:
        return MusicDownloadResult(
            ok=False,
            source="aggregate",
            title=title_disp,
            dest_dir=target_dir,
            requested_quality=req_q,
            cancelled=True,
            error="下载已取消",
        )
    except Exception as exc:  # noqa: BLE001
        _log.warning("aggregate music download failed for %s: %s", title_disp, exc)
        return MusicDownloadResult(
            ok=False,
            source="aggregate",
            title=title_disp,
            dest_dir=target_dir,
            requested_quality=req_q,
            error=str(exc) or "下载失败",
        )


# ---------------------------------------------------------------------------
# Concurrent Aggregate Download Queue (Non-blocking, Per-Task Cancel & Retry)
# ---------------------------------------------------------------------------
MAX_FINISHED_QUEUE_RECORDS = 500
_PROGRESS_THROTTLE_S = 0.25
_SUMMARY_THROTTLE_S = 0.25
_TERMINAL_QUEUE_STATES: frozenset[str] = frozenset({"done", "skipped", "failed", "cancelled"})


@dataclass
class _QueueRecord:
    task_id: str
    track: FreeMusicTrack
    requested_quality: str
    dest_dir: Path
    skip_existing: bool
    organize_by_artist: bool
    embed_metadata: bool
    fetch_cover: bool
    naming_template: str = DEFAULT_NAMING_TEMPLATE
    track_number: int = 0
    date: str = ""
    lyrics_lrc: str = ""
    embed_lyrics: bool = True
    lrc_sidecar: bool = False
    fetch_lyrics: bool = False
    stop_event: threading.Event = field(default_factory=threading.Event)
    state: str = "queued"
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    stage_text: str = "排队中…"
    result: MusicDownloadResult | None = None
    future: Future | None = None
    last_emit_ts: float = 0.0
    last_emit_pct: int = -1
    finished_ts: float = 0.0


class AggregateDownloadQueue:
    """Thread-safe concurrent download manager for aggregate music tracks.

    Adding new tracks appends to the queue and runs up to ``max_workers`` tracks in
    parallel without ever cancelling in-flight downloads.
    """

    def __init__(
        self,
        *,
        max_workers: int = DEFAULT_CONCURRENT_DOWNLOADS,
        proxy_getter: Callable[[], str | None] | None = None,
        hub_factory: Callable[[], FreeMusicHub] | None = None,
        on_task_update: Callable[[DownloadTaskSnapshot], None] | None = None,
        on_summary_update: Callable[[QueueSummary], None] | None = None,
    ) -> None:
        self._max_workers = max(1, min(int(max_workers or DEFAULT_CONCURRENT_DOWNLOADS), MAX_CONCURRENT_DOWNLOADS))
        self._proxy_getter = proxy_getter
        self._hub_factory = hub_factory
        self._on_task_update = on_task_update
        self._on_summary_update = on_summary_update
        self._lock = threading.RLock()
        self._records: dict[str, _QueueRecord] = {}
        self._sessions: OrderedDict[str, requests.Session] = OrderedDict()
        self._closed = False
        self._summary_dirty: bool = True
        self._cached_summary: QueueSummary | None = None
        self._cached_summary_ts: float = 0.0
        self._last_summary_emit_ts: float = 0.0
        self._pool: ThreadPoolExecutor | None = None

    def _get_http_session(self, proxy: str | None) -> requests.Session:
        key = str(proxy or "").strip()
        evicted: list[requests.Session] = []
        with self._lock:
            if self._closed:
                raise InterruptedError("下载队列已关闭")
            sess = self._sessions.get(key)
            if sess is not None:
                self._sessions.move_to_end(key)
                return sess
            sess = create_download_session(proxy=key or None)
            self._sessions[key] = sess
            self._sessions.move_to_end(key)
            while len(self._sessions) > _MAX_QUEUE_HTTP_SESSIONS:
                _old_key, old_sess = self._sessions.popitem(last=False)
                evicted.append(old_sess)
        for old_sess in evicted:
            try:
                old_sess.close()
            except Exception:  # noqa: BLE001
                pass
        return sess

    @property
    def max_workers(self) -> int:
        return self._max_workers

    def _snapshot(self, rec: _QueueRecord) -> DownloadTaskSnapshot:
        return DownloadTaskSnapshot(
            task_id=rec.task_id,
            track=rec.track,
            requested_quality=rec.requested_quality,
            state=rec.state,
            downloaded_bytes=rec.downloaded_bytes,
            total_bytes=rec.total_bytes,
            speed_bps=rec.speed_bps,
            stage_text=rec.stage_text,
            result=rec.result,
        )

    def _prune_finished_records_locked(self) -> int:
        finished_ids = [
            tid for tid, rec in self._records.items()
            if rec.state in _TERMINAL_QUEUE_STATES
        ]
        excess = len(finished_ids) - MAX_FINISHED_QUEUE_RECORDS
        if excess <= 0:
            return 0
        finished_ids.sort(key=lambda tid: self._records[tid].finished_ts)
        for tid in finished_ids[:excess]:
            self._records.pop(tid, None)
        self._summary_dirty = True
        return excess

    def summary(self, *, force: bool = False) -> QueueSummary:
        now = time.monotonic()
        with self._lock:
            if (
                not force
                and not self._summary_dirty
                and self._cached_summary is not None
                and (now - self._cached_summary_ts) < _SUMMARY_THROTTLE_S
            ):
                return self._cached_summary
            active = queued = done = skipped = failed = cancelled = 0
            total_speed = 0.0
            bytes_done = 0
            bytes_known = 0
            for rec in self._records.values():
                st = rec.state
                if st == "queued":
                    queued += 1
                elif st in ("resolving", "downloading", "tagging"):
                    active += 1
                    total_speed += max(0.0, rec.speed_bps)
                    bytes_done += max(0, rec.downloaded_bytes)
                    bytes_known += max(rec.total_bytes, rec.downloaded_bytes)
                elif st == "done":
                    done += 1
                    tb = rec.result.total_bytes if rec.result is not None else rec.downloaded_bytes
                    bytes_done += max(0, tb)
                    bytes_known += max(0, tb)
                elif st == "skipped":
                    skipped += 1
                elif st == "failed":
                    failed += 1
                elif st == "cancelled":
                    cancelled += 1
            snap = QueueSummary(
                active=active,
                queued=queued,
                done=done,
                skipped=skipped,
                failed=failed,
                cancelled=cancelled,
                total_speed_bps=total_speed,
                total_bytes_done=bytes_done,
                total_bytes_known=bytes_known,
            )
            self._cached_summary = snap
            self._cached_summary_ts = now
            self._summary_dirty = False
            return snap

    def _emit(self, snap: DownloadTaskSnapshot, *, force_summary: bool = True) -> None:
        if callable(self._on_task_update):
            try:
                self._on_task_update(snap)
            except Exception:  # noqa: BLE001
                pass
        if callable(self._on_summary_update):
            now = time.monotonic()
            should_emit = force_summary
            if not should_emit:
                with self._lock:
                    if (now - self._last_summary_emit_ts) >= _SUMMARY_THROTTLE_S:
                        should_emit = True
            if should_emit:
                summary_snap = self.summary(force=force_summary)
                with self._lock:
                    self._last_summary_emit_ts = now
                try:
                    self._on_summary_update(summary_snap)
                except Exception:  # noqa: BLE001
                    pass

    def active_task_for_track(self, track_id: str) -> DownloadTaskSnapshot | None:
        with self._lock:
            for rec in reversed(list(self._records.values())):
                if rec.track.track_id == track_id and rec.state in ("queued", "resolving", "downloading", "tagging"):
                    return self._snapshot(rec)
        return None

    def enqueue(
        self,
        track: FreeMusicTrack,
        *,
        dest_dir: Path,
        quality: str = DEFAULT_DOWNLOAD_QUALITY,
        skip_existing: bool = True,
        organize_by_artist: bool = False,
        embed_metadata: bool = True,
        fetch_cover: bool = True,
        naming_template: str = DEFAULT_NAMING_TEMPLATE,
        track_number: int = 0,
        date: str = "",
        lyrics_lrc: str = "",
        embed_lyrics: bool = True,
        lrc_sidecar: bool = False,
        fetch_lyrics: bool = False,
    ) -> str:
        """Append *track* to the concurrent download queue without cancelling running tasks."""
        req_q = normalize_quality(quality)
        eff_tpl = normalize_naming_template(naming_template)
        with self._lock:
            if self._closed:
                raise RuntimeError("下载队列已关闭")
            # Avoid duplicate active download of the exact same track
            for existing in self._records.values():
                if (
                    existing.track.track_id == track.track_id
                    and existing.state in ("queued", "resolving", "downloading", "tagging")
                ):
                    return existing.task_id

            task_id = uuid.uuid4().hex[:12]
            rec = _QueueRecord(
                task_id=task_id,
                track=track,
                requested_quality=req_q,
                dest_dir=Path(dest_dir),
                skip_existing=bool(skip_existing),
                organize_by_artist=bool(organize_by_artist),
                embed_metadata=bool(embed_metadata),
                fetch_cover=bool(fetch_cover),
                naming_template=eff_tpl,
                track_number=max(0, int(track_number or 0)),
                date=str(date or "").strip(),
                lyrics_lrc=str(lyrics_lrc or ""),
                embed_lyrics=bool(embed_lyrics),
                lrc_sidecar=bool(lrc_sidecar),
                fetch_lyrics=bool(fetch_lyrics),
            )
            self._records[task_id] = rec
            self._prune_finished_records_locked()
            self._summary_dirty = True
            if self._pool is None:
                self._pool = ThreadPoolExecutor(
                    max_workers=self._max_workers,
                    thread_name_prefix="cozone-music-dl",
                )
            rec.future = self._pool.submit(self._run_task, rec)
            snap = self._snapshot(rec)

        self._emit(snap, force_summary=True)
        return task_id

    def _run_task(self, rec: _QueueRecord) -> None:
        if rec.stop_event.is_set() or self._closed:
            with self._lock:
                rec.state = "cancelled"
                rec.speed_bps = 0.0
                rec.stage_text = "已取消"
                rec.finished_ts = time.monotonic()
                self._summary_dirty = True
                self._prune_finished_records_locked()
                snap = self._snapshot(rec)
            self._emit(snap, force_summary=True)
            return

        with self._lock:
            rec.state = "resolving"
            rec.stage_text = f"解析 {quality_short_badge(rec.requested_quality)}…"
            self._summary_dirty = True
            snap = self._snapshot(rec)
        self._emit(snap, force_summary=True)

        proxy = None
        if callable(self._proxy_getter):
            try:
                proxy = self._proxy_getter()
            except Exception:  # noqa: BLE001
                proxy = None
        hub = None
        if callable(self._hub_factory):
            try:
                hub = self._hub_factory()
            except Exception:  # noqa: BLE001
                hub = None

        def _on_stage(msg: str) -> None:
            with self._lock:
                if rec.stop_event.is_set():
                    return
                if "写入" in msg:
                    rec.state = "tagging"
                elif "下载" in msg:
                    rec.state = "downloading"
                else:
                    rec.state = "resolving"
                rec.stage_text = msg
                self._summary_dirty = True
                s = self._snapshot(rec)
            self._emit(s, force_summary=True)

        def _on_progress(done_b: int, total_b: int, speed_bps: float = 0.0) -> None:
            snap_to_emit: DownloadTaskSnapshot | None = None
            is_transition = False
            now = time.monotonic()
            with self._lock:
                if rec.stop_event.is_set():
                    return
                prev_state = rec.state
                rec.state = "downloading"
                rec.downloaded_bytes = max(0, int(done_b))
                rec.total_bytes = max(0, int(total_b))
                rec.speed_bps = max(0.0, float(speed_bps))
                if rec.total_bytes > 0:
                    pct = min(99, int(rec.downloaded_bytes * 100 / rec.total_bytes))
                    spd = f" · {format_speed(rec.speed_bps)}" if rec.speed_bps > 0 else ""
                    rec.stage_text = f"下载中 {pct}%{spd}"
                else:
                    pct = -1
                    rec.stage_text = f"已下载 {format_bytes(rec.downloaded_bytes)}"
                is_transition = prev_state != "downloading"
                if is_transition:
                    self._summary_dirty = True
                pct_changed = pct >= 0 and pct != rec.last_emit_pct
                elapsed = now - rec.last_emit_ts
                if is_transition or pct_changed or elapsed >= _PROGRESS_THROTTLE_S:
                    rec.last_emit_ts = now
                    rec.last_emit_pct = pct
                    snap_to_emit = self._snapshot(rec)
            if snap_to_emit is not None:
                self._emit(snap_to_emit, force_summary=is_transition)

        try:
            sess = self._get_http_session(proxy)
            res = download_aggregated_track(
                rec.track,
                dest_dir=rec.dest_dir,
                quality=rec.requested_quality,
                proxy=proxy,
                stop=rec.stop_event,
                on_progress=_on_progress,
                on_stage=_on_stage,
                hub=hub,
                http_session=sess,
                skip_existing=rec.skip_existing,
                organize_by_artist=rec.organize_by_artist,
                embed_metadata=rec.embed_metadata,
                fetch_cover=rec.fetch_cover,
                naming_template=rec.naming_template,
                track_number=rec.track_number,
                date=rec.date,
                lyrics_lrc=rec.lyrics_lrc,
                embed_lyrics=rec.embed_lyrics,
                lrc_sidecar=rec.lrc_sidecar,
                fetch_lyrics=rec.fetch_lyrics,
            )
        except InterruptedError:
            title_disp = f"{rec.track.artist} - {rec.track.title}" if rec.track.artist else rec.track.title
            res = MusicDownloadResult(
                ok=False,
                source="aggregate",
                title=title_disp,
                dest_dir=rec.dest_dir,
                requested_quality=rec.requested_quality,
                cancelled=True,
                error="下载已取消",
            )

        with self._lock:
            rec.result = res
            rec.speed_bps = 0.0
            if res.cancelled or rec.stop_event.is_set():
                rec.state = "cancelled"
                rec.stage_text = "已取消"
            elif res.ok and res.skipped_existing > 0:
                rec.state = "skipped"
                rec.downloaded_bytes = res.total_bytes
                rec.total_bytes = res.total_bytes
                rec.stage_text = f"已存在 · {format_bytes(res.total_bytes)}"
            elif res.ok:
                rec.state = "done"
                rec.downloaded_bytes = res.total_bytes
                rec.total_bytes = res.total_bytes
                short_q = quality_short_badge(res.actual_quality)
                if res.downgraded:
                    rec.stage_text = f"降级 {short_q} · {format_bytes(res.total_bytes)}"
                else:
                    rec.stage_text = f"已完成 {short_q} · {format_bytes(res.total_bytes)}"
            else:
                rec.state = "failed"
                rec.stage_text = res.error or "下载失败"
            rec.finished_ts = time.monotonic()
            self._summary_dirty = True
            self._prune_finished_records_locked()
            snap = self._snapshot(rec)
        self._emit(snap, force_summary=True)

    def cancel_task(self, task_id: str) -> bool:
        with self._lock:
            rec = self._records.get(task_id)
            if rec is None or rec.state in ("done", "skipped", "failed", "cancelled"):
                return False
            rec.stop_event.set()
            if rec.state == "queued":
                if rec.future is not None:
                    rec.future.cancel()
                rec.state = "cancelled"
                rec.speed_bps = 0.0
                rec.stage_text = "已取消"
                rec.finished_ts = time.monotonic()
                self._summary_dirty = True
                self._prune_finished_records_locked()
                snap = self._snapshot(rec)
            else:
                rec.stage_text = "正在取消…"
                snap = self._snapshot(rec)
        self._emit(snap, force_summary=True)
        return True

    def cancel_all(self) -> int:
        cancelled_snaps: list[DownloadTaskSnapshot] = []
        with self._lock:
            now = time.monotonic()
            for rec in self._records.values():
                if rec.state in ("queued", "resolving", "downloading", "tagging"):
                    rec.stop_event.set()
                    if rec.state == "queued":
                        if rec.future is not None:
                            rec.future.cancel()
                        rec.state = "cancelled"
                        rec.speed_bps = 0.0
                        rec.stage_text = "已取消"
                        rec.finished_ts = now
                        self._summary_dirty = True
                    else:
                        rec.stage_text = "正在取消…"
                    cancelled_snaps.append(self._snapshot(rec))
            if cancelled_snaps:
                self._prune_finished_records_locked()
        for snap in cancelled_snaps:
            self._emit(snap, force_summary=True)
        return len(cancelled_snaps)

    def retry_task(self, task_id: str, *, quality: str | None = None, dest_dir: Path | None = None) -> str | None:
        with self._lock:
            rec = self._records.get(task_id)
            if rec is None:
                return None
            track = rec.track
            q = normalize_quality(quality or rec.requested_quality)
            d = Path(dest_dir) if dest_dir is not None else rec.dest_dir
            skip = rec.skip_existing
            org = rec.organize_by_artist
            emb = rec.embed_metadata
            cov = rec.fetch_cover
            tpl = rec.naming_template
            tr_no = rec.track_number
            dt = rec.date
            lrc = rec.lyrics_lrc
            emb_lrc = rec.embed_lyrics
            sidecar = rec.lrc_sidecar
            fetch_lrc = rec.fetch_lyrics
            if rec.state in ("failed", "cancelled"):
                self._records.pop(task_id, None)
                self._summary_dirty = True
        return self.enqueue(
            track,
            dest_dir=d,
            quality=q,
            skip_existing=skip,
            organize_by_artist=org,
            embed_metadata=emb,
            fetch_cover=cov,
            naming_template=tpl,
            track_number=tr_no,
            date=dt,
            lyrics_lrc=lrc,
            embed_lyrics=emb_lrc,
            lrc_sidecar=sidecar,
            fetch_lyrics=fetch_lrc,
        )

    def retry_failed(self) -> list[str]:
        with self._lock:
            failed_ids = [
                tid for tid, rec in self._records.items() if rec.state in ("failed", "cancelled")
            ]
        requeued: list[str] = []
        for tid in failed_ids:
            new_id = self.retry_task(tid)
            if new_id:
                requeued.append(new_id)
        return requeued

    def clear_finished(self) -> None:
        with self._lock:
            for tid in [
                k for k, rec in self._records.items() if rec.state in ("done", "skipped", "failed", "cancelled")
            ]:
                self._records.pop(tid, None)
            self._summary_dirty = True
        if callable(self._on_summary_update):
            try:
                self._on_summary_update(self.summary(force=True))
            except Exception:  # noqa: BLE001
                pass

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            pool = self._pool
            sessions = list(self._sessions.values())
            self._sessions.clear()
        self.cancel_all()
        if pool is not None:
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except Exception:  # noqa: BLE001
                pass
        for sess in sessions:
            try:
                sess.close()
            except Exception:  # noqa: BLE001
                pass


__all__ = [
    "AGGREGATE_PLATFORM_FILTERS",
    "AggregateDownloadQueue",
    "AudioIntegrityReport",
    "DEFAULT_CONCURRENT_DOWNLOADS",
    "DEFAULT_DOWNLOAD_QUALITY",
    "DEFAULT_NAMING_TEMPLATE",
    "DOWNLOAD_POOL_CONNECTIONS",
    "DOWNLOAD_POOL_MAXSIZE",
    "DownloadTaskSnapshot",
    "FULL_TRACK_MIN_EXPECTED_DURATION_S",
    "MAX_CONCURRENT_DOWNLOADS",
    "MAX_FINISHED_QUEUE_RECORDS",
    "MUSIC_DOWNLOAD_SOURCES",
    "MUSIC_NAMING_TEMPLATES",
    "MUSIC_QUALITY_TIERS",
    "MusicDownloadResult",
    "MusicSearchResult",
    "QueueSummary",
    "VIP_PREVIEW_MAX_DURATION_S",
    "create_download_session",
    "default_music_download_dir",
    "download_aggregated_track",
    "embed_audio_metadata",
    "embed_lyrics_and_tags",
    "fetch_lyrics_lrc",
    "format_bytes",
    "format_duration",
    "format_speed",
    "is_kuwo_sycdn_host",
    "is_kuwo_sycdn_san_error",
    "is_playlist_or_album_query",
    "is_tls_san_mismatch_error",
    "normalize_naming_template",
    "normalize_quality",
    "normalize_source",
    "quality_label",
    "quality_rank",
    "quality_short_badge",
    "read_embedded_tags",
    "render_music_output_path",
    "resolve_kuwo_san_fallback_url",
    "sanitize_filename",
    "search_music",
    "verify_downloaded_audio_integrity",
    "write_lrc_sidecar",
]
