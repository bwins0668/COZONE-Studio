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

from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
import inspect
import logging
import os
from pathlib import Path
import re
import struct
import threading
import time
from typing import Callable
from urllib.parse import urlsplit
import uuid

import requests

from .free_music_hub import (
    FreeMusicHub,
    FreeMusicTrack,
    HIFI_QUALITY_TIERS,
    ResolvedStream,
    _is_playlist_input,
)
from . import music_artwork

_log = logging.getLogger("cozone.music_downloader")

# Pure single-source aggregate downloader.
MUSIC_DOWNLOAD_SOURCES: tuple[tuple[str, str], ...] = (
    ("aggregate", "聚合"),
)

# Selectable multi-tier audio qualities for aggregate downloads.
MUSIC_QUALITY_TIERS: tuple[tuple[str, str, str], ...] = HIFI_QUALITY_TIERS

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
    return bool(_is_playlist_input(str(query or "").strip()))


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


def sanitize_filename(name: str, *, fallback: str = "audio", max_len: int = 120) -> str:
    clean = _UNSAFE_FILENAME_RE.sub("_", str(name or "").strip())
    clean = re.sub(r"\s+", " ", clean).strip(" .")
    if not clean:
        clean = fallback
    if len(clean) > max_len:
        clean = clean[:max_len].rstrip(" .")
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


def _track_target_dir(dest_dir: Path, track: FreeMusicTrack, *, organize_by_artist: bool) -> Path:
    base = Path(dest_dir)
    if not organize_by_artist:
        return base
    artist = sanitize_filename(track.artist, fallback="未知歌手", max_len=48)
    return base / artist


def _build_track_filename(
    track: FreeMusicTrack,
    stream: ResolvedStream,
    content_type: str = "",
    magic_head: bytes = b"",
) -> tuple[str, str]:
    artist = sanitize_filename(track.artist, fallback="", max_len=48)
    title = sanitize_filename(track.title, fallback="track", max_len=72)
    ext = _infer_audio_extension(stream.codec, stream.url, content_type, magic_head=magic_head)
    badge = sanitize_filename(
        stream.badge_text or quality_short_badge(stream.actual_quality),
        fallback="",
        max_len=24,
    )
    base = f"{artist} - {title}" if artist else title
    stem = f"{base} [{badge}]" if badge else base
    return sanitize_filename(stem, fallback=title, max_len=140), ext


def _find_existing_track_file(
    target_dir: Path,
    track: FreeMusicTrack,
    requested_quality: str,
) -> Path | None:
    """Locate an already-downloaded valid audio file matching this track & tier."""
    if not target_dir.exists() or not target_dir.is_dir():
        return None
    artist = sanitize_filename(track.artist, fallback="", max_len=48)
    title = sanitize_filename(track.title, fallback="track", max_len=72)
    base = f"{artist} - {title}" if artist else title
    req_badge = sanitize_filename(quality_short_badge(requested_quality), fallback="", max_len=24)

    candidate_stems: list[str] = []
    if req_badge:
        candidate_stems.append(sanitize_filename(f"{base} [{req_badge}]", fallback=title, max_len=140))
    candidate_stems.append(sanitize_filename(base, fallback=title, max_len=140))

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
) -> tuple[int, str, bytes]:
    """Stream *url* atomically to *dest_path* with HTTP Range resume & real-time speed."""
    _check_stopped(stop)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(f".{dest_path.name}.{uuid.uuid4().hex[:8]}.part")
    own_sess = http_session is None
    sess = http_session if http_session is not None else requests.Session()
    if own_sess:
        sess.trust_env = False
        if proxy:
            sess.proxies = {"http": proxy, "https": proxy}

    base_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
    }
    if headers:
        base_headers.update({str(k): str(v) for k, v in headers.items() if k and v is not None})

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
        for attempt in range(attempts):
            _check_stopped(stop)
            req_headers = dict(base_headers)
            resume_offset = written if (written > 0 and part_path.exists()) else 0
            if resume_offset > 0:
                req_headers["Range"] = f"bytes={resume_offset}-"

            try:
                with sess.get(url, headers=req_headers, stream=True, timeout=timeout, allow_redirects=True) as resp:
                    status = int(resp.status_code)
                    if status == 416 and total > 0 and written >= total:
                        break
                    if status >= 400:
                        if status in (401, 403, 404, 410):
                            raise RuntimeError(f"音频直链返回 HTTP {status}")
                        raise requests.RequestException(f"HTTP {status}")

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

                # If server declared Content-Length and we stopped short, retry with Range
                if total > 0 and written < total and attempt + 1 < attempts:
                    time.sleep(0.45 * (attempt + 1))
                    continue
                last_exc = None
                break
            except InterruptedError:
                raise
            except (requests.RequestException, OSError) as exc:
                last_exc = exc
                if attempt + 1 >= attempts:
                    break
                time.sleep(min(1.5, 0.5 * (attempt + 1)))

        if last_exc is not None:
            raise RuntimeError(f"下载连接中断：{last_exc}") from last_exc

        if written < max(1, int(min_bytes)):
            raise RuntimeError(f"下载文件过小（{written} 字节），疑似无效或受限音频")

        _emit_progress(on_progress, written, total or written, speed_bps)
        os.replace(part_path, dest_path)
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
# Pure-Python Audio Metadata & Cover Art Embedding (FLAC & MP3 — zero deps!)
# ---------------------------------------------------------------------------
def _detect_image_info(img: bytes) -> tuple[str, int, int]:
    """Return (mime, width, height) for PNG or JPEG image bytes."""
    if not img or len(img) < 24:
        return "", 0, 0
    if img.startswith(b"\x89PNG\r\n\x1a\n") and img[12:16] == b"IHDR":
        w, h = struct.unpack(">II", img[16:24])
        return "image/png", int(w), int(h)
    if img.startswith(b"\xff\xd8"):
        pos = 2
        n = len(img)
        while pos + 9 < n:
            if img[pos] != 0xFF:
                pos += 1
                continue
            while pos < n and img[pos] == 0xFF:
                pos += 1
            if pos >= n:
                break
            marker = img[pos]
            pos += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if pos + 2 > n:
                break
            seg_len = struct.unpack(">H", img[pos : pos + 2])[0]
            if seg_len < 2 or pos + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if pos + 7 <= n:
                    h, w = struct.unpack(">HH", img[pos + 3 : pos + 7])
                    return "image/jpeg", int(w), int(h)
            pos += seg_len
        return "image/jpeg", 0, 0
    return "", 0, 0


def _build_vorbis_comment_block(title: str, artist: str, album: str) -> bytes:
    vendor = b"COZONE Aggregate Downloader"
    comments: list[bytes] = []
    if title:
        comments.append(f"TITLE={title}".encode("utf-8"))
    if artist:
        comments.append(f"ARTIST={artist}".encode("utf-8"))
    if album:
        comments.append(f"ALBUM={album}".encode("utf-8"))
    out = bytearray()
    out += struct.pack("<I", len(vendor)) + vendor
    out += struct.pack("<I", len(comments))
    for c in comments:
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


def _tag_flac_file(file_path: Path, track: FreeMusicTrack, cover_bytes: bytes = b"") -> bool:
    """Safely inject Vorbis Comment & Front Cover PICTURE into a FLAC file."""
    try:
        with open(file_path, "rb") as fp:
            if fp.read(4) != b"fLaC":
                return False
            blocks: list[tuple[int, bytes]] = []
            has_title = False
            has_picture = False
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
                if btype == 4:  # VORBIS_COMMENT
                    low = payload.lower()
                    if b"title=" in low and b"artist=" in low:
                        has_title = True
                        blocks.append((btype, payload))
                elif btype == 6:  # PICTURE
                    has_picture = True
                    blocks.append((btype, payload))
                elif btype != 1:  # skip old PADDING; rebuild cleanly
                    blocks.append((btype, payload))
                if is_last:
                    break
            audio_offset = fp.tell()

        need_vc = not has_title and bool(track.title or track.artist or track.album)
        pic_payload = b""
        if not has_picture and cover_bytes and len(cover_bytes) <= _MAX_COVER_EMBED_BYTES:
            pic_payload = _build_flac_picture_block(cover_bytes)
        if not need_vc and not pic_payload:
            return False

        if need_vc:
            vc = _build_vorbis_comment_block(
                str(track.title or "").strip(),
                str(track.artist or "").strip(),
                str(track.album or "").strip(),
            )
            blocks.append((4, vc))
        if pic_payload:
            blocks.append((6, pic_payload))

        tmp_path = file_path.with_name(f".{file_path.name}.tag.tmp")
        try:
            with open(file_path, "rb") as src, open(tmp_path, "wb") as dst:
                dst.write(b"fLaC")
                last_idx = len(blocks) - 1
                for idx, (btype, payload) in enumerate(blocks):
                    if len(payload) > 0xFFFFFF:
                        continue
                    flag = (0x80 if idx == last_idx else 0x00) | (btype & 0x7F)
                    dst.write(bytes((flag, (len(payload) >> 16) & 0xFF, (len(payload) >> 8) & 0xFF, len(payload) & 0xFF)))
                    dst.write(payload)
                src.seek(audio_offset)
                while True:
                    buf = src.read(256 * 1024)
                    if not buf:
                        break
                    dst.write(buf)
            if tmp_path.stat().st_size >= file_path.stat().st_size - 4096:
                os.replace(tmp_path, file_path)
                return True
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
    except Exception:  # noqa: BLE001
        return False
    return False


def _syncsafe_u32(val: int) -> bytes:
    return bytes((
        (val >> 21) & 0x7F,
        (val >> 14) & 0x7F,
        (val >> 7) & 0x7F,
        val & 0x7F,
    ))


def _id3v23_text_frame(frame_id: str, text: str) -> bytes:
    clean = str(text or "").strip()
    if not clean:
        return b""
    # Encoding 0x01 = UTF-16 with BOM (universal Chinese support in Windows Explorer / players)
    body = b"\x01" + clean.encode("utf-16")
    return frame_id.encode("ascii") + struct.pack(">I", len(body)) + b"\x00\x00" + body


def _id3v23_apic_frame(cover_bytes: bytes) -> bytes:
    mime, _w, _h = _detect_image_info(cover_bytes)
    if not mime:
        return b""
    body = b"\x00" + mime.encode("ascii") + b"\x00\x03\x00" + cover_bytes
    return b"APIC" + struct.pack(">I", len(body)) + b"\x00\x00" + body


def _tag_mp3_file(file_path: Path, track: FreeMusicTrack, cover_bytes: bytes = b"") -> bool:
    """Inject UTF-16 ID3v2.3 Title/Artist/Album + Cover Art if missing on an MP3 file."""
    try:
        with open(file_path, "rb") as fp:
            head = fp.read(10)
            audio_offset = 0
            if len(head) == 10 and head[:3] == b"ID3":
                tag_size = (
                    ((head[6] & 0x7F) << 21)
                    | ((head[7] & 0x7F) << 14)
                    | ((head[8] & 0x7F) << 7)
                    | (head[9] & 0x7F)
                )
                existing_tag = fp.read(min(tag_size, 512 * 1024))
                has_title = b"TIT2" in existing_tag or b"TT2" in existing_tag
                has_pic = b"APIC" in existing_tag or b"PIC" in existing_tag
                if has_title and (has_pic or not cover_bytes):
                    return False
                audio_offset = 10 + tag_size
            elif len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
                audio_offset = 0
            else:
                return False

        frames = bytearray()
        frames += _id3v23_text_frame("TIT2", track.title)
        frames += _id3v23_text_frame("TPE1", track.artist)
        frames += _id3v23_text_frame("TALB", track.album)
        if cover_bytes and len(cover_bytes) <= _MAX_COVER_EMBED_BYTES:
            frames += _id3v23_apic_frame(cover_bytes)
        if not frames:
            return False

        id3_header = b"ID3\x03\x00\x00" + _syncsafe_u32(len(frames))
        tmp_path = file_path.with_name(f".{file_path.name}.tag.tmp")
        try:
            with open(file_path, "rb") as src, open(tmp_path, "wb") as dst:
                dst.write(id3_header)
                dst.write(frames)
                src.seek(audio_offset)
                while True:
                    buf = src.read(256 * 1024)
                    if not buf:
                        break
                    dst.write(buf)
            if tmp_path.stat().st_size >= _MIN_VALID_AUDIO_BYTES:
                os.replace(tmp_path, file_path)
                return True
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
    except Exception:  # noqa: BLE001
        return False
    return False


def embed_audio_metadata(
    file_path: Path,
    track: FreeMusicTrack,
    *,
    cover_bytes: bytes = b"",
    ext: str = "",
) -> bool:
    """Best-effort pure-Python metadata & cover art embedding (FLAC / MP3)."""
    resolved_ext = (ext or file_path.suffix.lstrip(".")).lower()
    if resolved_ext == "flac":
        return _tag_flac_file(file_path, track, cover_bytes=cover_bytes)
    if resolved_ext == "mp3":
        return _tag_mp3_file(file_path, track, cover_bytes=cover_bytes)
    return False


def _best_effort_fetch_cover(track: FreeMusicTrack, *, proxy: str | None = None, stop=None) -> bytes:
    url = str(getattr(track, "cover_url", "") or "").strip()
    if not url or _is_stopped(stop):
        return b""
    try:
        raw = music_artwork.fetch_cover_bytes(url, timeout=2.5, proxy=proxy)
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
    active_hub = hub if hub is not None else FreeMusicHub(proxy=proxy)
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
) -> MusicDownloadResult:
    """Resolve and download one aggregated track with retry, fallback, and metadata tagging."""
    t_start = time.monotonic()
    req_q = normalize_quality(quality)
    target_dir = _track_target_dir(Path(dest_dir), track, organize_by_artist=organize_by_artist)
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
            existing = _find_existing_track_file(target_dir, track, req_q)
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

        active_hub = hub if hub is not None else FreeMusicHub(proxy=proxy)
        tier_attempts: list[str] = [req_q, *_FALLBACK_LADDER.get(req_q, ())]
        tried_urls: set[str] = set()
        last_err = ""
        saved_path: Path | None = None
        saved_stream: ResolvedStream | None = None
        saved_bytes = 0
        saved_ext = ""

        # Candidate tracks: primary track first, plus on-demand cross-source mirror if primary fails
        candidate_tracks: list[FreeMusicTrack] = [track]
        cross_searched = False

        idx = 0
        while idx < len(candidate_tracks) and saved_path is None:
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

                stem, init_ext = _build_track_filename(track, stream)
                dest_path = (
                    (target_dir / f"{stem}.{init_ext}")
                    if skip_existing
                    else _unique_dest_path(target_dir, stem, init_ext)
                )
                if skip_existing and dest_path.is_file():
                    try:
                        if dest_path.stat().st_size >= _MIN_VALID_AUDIO_BYTES:
                            return MusicDownloadResult(
                                ok=True,
                                source="aggregate",
                                title=title_disp,
                                saved_paths=(dest_path,),
                                dest_dir=target_dir,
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

                _stage(f"正在下载 {stream.badge_text or quality_short_badge(stream.actual_quality)}…")
                try:
                    written, content_type, magic_head = _stream_url_to_file(
                        stream.url,
                        dest_path,
                        headers=dict(stream.headers or {}),
                        proxy=proxy,
                        stop=stop,
                        on_progress=on_progress,
                        http_session=http_session,
                    )
                except InterruptedError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    last_err = str(exc)
                    continue

                actual_q = normalize_quality(stream.actual_quality)
                if _is_truncated_vip_preview(track, actual_q, written):
                    # Discard tiny VIP preview stub and try next tier/source
                    try:
                        dest_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    last_err = "检测到 VIP 试听片段，正在切换完整音源"
                    continue

                real_ext = _infer_audio_extension(stream.codec, stream.url, content_type, magic_head=magic_head)
                if real_ext and real_ext != dest_path.suffix.lstrip(".").lower():
                    corrected = _unique_dest_path(target_dir, dest_path.stem, real_ext)
                    try:
                        os.replace(dest_path, corrected)
                        dest_path = corrected
                    except OSError:
                        pass

                saved_path = dest_path
                saved_stream = stream
                saved_bytes = written
                saved_ext = dest_path.suffix.lstrip(".").lower()
                break

            # If primary track completely failed across all tiers, look up 1-2 alternate platform mirrors
            if saved_path is None and not cross_searched and not _is_stopped(stop):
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
                            if alt.track_id == track.track_id:
                                continue
                            if alt.source != track.source and len(candidate_tracks) < 3:
                                candidate_tracks.append(alt)
                    except Exception:  # noqa: BLE001
                        pass

        if saved_path is None or saved_stream is None:
            return MusicDownloadResult(
                ok=False,
                source="aggregate",
                title=title_disp,
                dest_dir=target_dir,
                requested_quality=req_q,
                error=last_err or "未解析到可下载的完整音频直链",
            )

        tagged = False
        if embed_metadata and saved_ext in ("flac", "mp3") and not _is_stopped(stop):
            _stage("正在写入歌名与封面标签…")
            cover_bytes = (
                _best_effort_fetch_cover(track, proxy=proxy, stop=stop)
                if fetch_cover
                else b""
            )
            tagged = embed_audio_metadata(saved_path, track, cover_bytes=cover_bytes, ext=saved_ext)
            try:
                saved_bytes = saved_path.stat().st_size
            except OSError:
                pass

        elapsed = max(0.01, time.monotonic() - t_start)
        actual_q = normalize_quality(saved_stream.actual_quality)
        downgraded = quality_rank(actual_q) < quality_rank(req_q)
        return MusicDownloadResult(
            ok=True,
            source="aggregate",
            title=title_disp,
            saved_paths=(saved_path,),
            dest_dir=target_dir,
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
    stop_event: threading.Event = field(default_factory=threading.Event)
    state: str = "queued"
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    stage_text: str = "排队中…"
    result: MusicDownloadResult | None = None
    future: Future | None = None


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
        self._closed = False
        self._pool = ThreadPoolExecutor(
            max_workers=self._max_workers,
            thread_name_prefix="cozone-music-dl",
        )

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

    def summary(self) -> QueueSummary:
        with self._lock:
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
            return QueueSummary(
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

    def _emit(self, snap: DownloadTaskSnapshot) -> None:
        if callable(self._on_task_update):
            try:
                self._on_task_update(snap)
            except Exception:  # noqa: BLE001
                pass
        if callable(self._on_summary_update):
            try:
                self._on_summary_update(self.summary())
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
    ) -> str:
        """Append *track* to the concurrent download queue without cancelling running tasks."""
        req_q = normalize_quality(quality)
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
            )
            self._records[task_id] = rec
            rec.future = self._pool.submit(self._run_task, rec)
            snap = self._snapshot(rec)

        self._emit(snap)
        return task_id

    def _run_task(self, rec: _QueueRecord) -> None:
        if rec.stop_event.is_set() or self._closed:
            with self._lock:
                rec.state = "cancelled"
                rec.speed_bps = 0.0
                rec.stage_text = "已取消"
                snap = self._snapshot(rec)
            self._emit(snap)
            return

        with self._lock:
            rec.state = "resolving"
            rec.stage_text = f"解析 {quality_short_badge(rec.requested_quality)}…"
            snap = self._snapshot(rec)
        self._emit(snap)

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
                s = self._snapshot(rec)
            self._emit(s)

        def _on_progress(done_b: int, total_b: int, speed_bps: float = 0.0) -> None:
            with self._lock:
                if rec.stop_event.is_set():
                    return
                rec.state = "downloading"
                rec.downloaded_bytes = max(0, int(done_b))
                rec.total_bytes = max(0, int(total_b))
                rec.speed_bps = max(0.0, float(speed_bps))
                if rec.total_bytes > 0:
                    pct = min(99, int(rec.downloaded_bytes * 100 / rec.total_bytes))
                    spd = f" · {format_speed(rec.speed_bps)}" if rec.speed_bps > 0 else ""
                    rec.stage_text = f"下载中 {pct}%{spd}"
                else:
                    rec.stage_text = f"已下载 {format_bytes(rec.downloaded_bytes)}"
                s = self._snapshot(rec)
            self._emit(s)

        res = download_aggregated_track(
            rec.track,
            dest_dir=rec.dest_dir,
            quality=rec.requested_quality,
            proxy=proxy,
            stop=rec.stop_event,
            on_progress=_on_progress,
            on_stage=_on_stage,
            hub=hub,
            skip_existing=rec.skip_existing,
            organize_by_artist=rec.organize_by_artist,
            embed_metadata=rec.embed_metadata,
            fetch_cover=rec.fetch_cover,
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
            snap = self._snapshot(rec)
        self._emit(snap)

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
                snap = self._snapshot(rec)
            else:
                rec.stage_text = "正在取消…"
                snap = self._snapshot(rec)
        self._emit(snap)
        return True

    def cancel_all(self) -> int:
        cancelled_snaps: list[DownloadTaskSnapshot] = []
        with self._lock:
            for rec in self._records.values():
                if rec.state in ("queued", "resolving", "downloading", "tagging"):
                    rec.stop_event.set()
                    if rec.state == "queued":
                        if rec.future is not None:
                            rec.future.cancel()
                        rec.state = "cancelled"
                        rec.speed_bps = 0.0
                        rec.stage_text = "已取消"
                    else:
                        rec.stage_text = "正在取消…"
                    cancelled_snaps.append(self._snapshot(rec))
        for snap in cancelled_snaps:
            self._emit(snap)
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
            if rec.state in ("failed", "cancelled"):
                self._records.pop(task_id, None)
        return self.enqueue(
            track,
            dest_dir=d,
            quality=q,
            skip_existing=skip,
            organize_by_artist=org,
            embed_metadata=emb,
            fetch_cover=cov,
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
        if callable(self._on_summary_update):
            try:
                self._on_summary_update(self.summary())
            except Exception:  # noqa: BLE001
                pass

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
        self.cancel_all()
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except Exception:  # noqa: BLE001
            pass


__all__ = [
    "AGGREGATE_PLATFORM_FILTERS",
    "AggregateDownloadQueue",
    "DEFAULT_CONCURRENT_DOWNLOADS",
    "DEFAULT_DOWNLOAD_QUALITY",
    "DownloadTaskSnapshot",
    "MAX_CONCURRENT_DOWNLOADS",
    "MUSIC_DOWNLOAD_SOURCES",
    "MUSIC_QUALITY_TIERS",
    "MusicDownloadResult",
    "MusicSearchResult",
    "QueueSummary",
    "default_music_download_dir",
    "download_aggregated_track",
    "embed_audio_metadata",
    "format_bytes",
    "format_duration",
    "format_speed",
    "is_playlist_or_album_query",
    "normalize_quality",
    "normalize_source",
    "quality_label",
    "quality_rank",
    "quality_short_badge",
    "sanitize_filename",
    "search_music",
]
