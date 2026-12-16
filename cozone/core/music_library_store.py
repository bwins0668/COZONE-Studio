"""SQLite WAL local lossless/Hi-Res music library store with FFmpeg probing & .lrc lyrics parser."""
from __future__ import annotations

import atexit
from dataclasses import asdict, dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import random
import re
import secrets
import sqlite3
import struct
import subprocess
import threading
import time
from typing import Callable, Iterable, TypeVar
import weakref

from . import cue_sheet as _cue_sheet
from . import settings as _settings
from .durable import quarantine_corrupt_sqlite
from .live_ffmpeg_bridge import resolve_ffmpeg_exe

_log = logging.getLogger("cozone.music_library_store")

SQLITE_BUSY_TIMEOUT_MS = 5000
_LOCK_RETRY_TIMEOUT_SEC = 5.0
_T = TypeVar("_T")

_MUSIC_STORES_LOCK = threading.Lock()
_LIVE_MUSIC_STORES: weakref.WeakSet[MusicLibraryStore] = weakref.WeakSet()

_MUSIC_DB_INIT_LOCKS_GUARD = threading.Lock()
_MUSIC_DB_INIT_LOCKS: dict[str, threading.RLock] = {}


def _music_db_init_lock(db_path: Path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(str(db_path)))
    with _MUSIC_DB_INIT_LOCKS_GUARD:
        lock = _MUSIC_DB_INIT_LOCKS.get(key)
        if lock is None:
            if len(_MUSIC_DB_INIT_LOCKS) > 512:
                _MUSIC_DB_INIT_LOCKS.clear()
            lock = threading.RLock()
            _MUSIC_DB_INIT_LOCKS[key] = lock
        return lock


def _close_all_music_stores() -> None:
    with _MUSIC_STORES_LOCK:
        stores = list(_LIVE_MUSIC_STORES)
    for st in stores:
        try:
            st.close()
        except Exception:
            pass


atexit.register(_close_all_music_stores)


def _is_locked_sqlite_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return True
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _is_corrupt_sqlite_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    if _is_locked_sqlite_error(exc):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        return True
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "file is not a database",
            "database disk image is malformed",
            "malformed database schema",
            "corrupt",
            "not a database",
        )
    )


def _exec(conn: sqlite3.Connection, sql: str, params: tuple | list = ()) -> None:
    cur = conn.execute(sql, params)
    try:
        cur.fetchall()
    finally:
        cur.close()


def _query_one(conn: sqlite3.Connection, sql: str, params: tuple | list = ()) -> sqlite3.Row | None:
    cur = conn.execute(sql, params)
    try:
        return cur.fetchone()
    finally:
        cur.close()


def _query_all(conn: sqlite3.Connection, sql: str, params: tuple | list = ()) -> list[sqlite3.Row]:
    cur = conn.execute(sql, params)
    try:
        return cur.fetchall()
    finally:
        cur.close()


_SQLITE_MAGIC = b"SQLite format 3\x00"


def _has_invalid_sqlite_header(db_path: Path) -> str | None:
    """Return a corruption reason if ``db_path`` is a non-empty file without a valid 100-byte SQLite header."""
    try:
        if not db_path.is_file():
            return None
        st = db_path.stat()
        if st.st_size == 0:
            return None
        if st.st_size < 100:
            return "file is not a database (truncated SQLite header)"
        with db_path.open("rb") as fh:
            head = fh.read(16)
        if head != _SQLITE_MAGIC:
            return "file is not a database"
    except OSError:
        return None
    return None


def _abort_corrupt_conn(conn: sqlite3.Connection | None, db_path: Path | None = None) -> None:
    if conn is None:
        return
    held_sides: list[tuple[Path, Path]] = []
    if db_path is not None:
        for suf in ("-wal", "-shm", "-journal"):
            side = Path(f"{db_path}{suf}")
            hold = Path(f"{db_path}{suf}.{os.getpid()}.{threading.get_ident()}.hold")
            try:
                if side.is_file():
                    with side.open("rb") as rfh, hold.open("wb") as wfh:
                        wfh.write(rfh.read(64 * 1024 * 1024))
                    held_sides.append((side, hold))
            except OSError:
                try:
                    hold.unlink(missing_ok=True)
                except OSError:
                    pass
    try:
        if conn.in_transaction:
            conn.rollback()
    except Exception:
        pass
    try:
        _exec(conn, "PRAGMA mmap_size=0")
    except Exception:
        pass
    try:
        conn.close()
    except Exception:
        pass
    for side, hold in held_sides:
        try:
            if not os.path.lexists(side) and os.path.lexists(hold):
                os.replace(hold, side)
            else:
                hold.unlink(missing_ok=True)
        except OSError:
            try:
                hold.unlink(missing_ok=True)
            except OSError:
                pass


def _close_healthy_conn(conn: sqlite3.Connection | None) -> None:
    if conn is None:
        return
    try:
        if conn.in_transaction:
            conn.rollback()
    except Exception:
        pass
    for sql in ("PRAGMA busy_timeout=100", "PRAGMA mmap_size=0", "PRAGMA wal_checkpoint(TRUNCATE)"):
        try:
            _exec(conn, sql)
        except Exception:
            pass
    try:
        conn.close()
    except Exception:
        pass


def _retry_locked_op(conn: sqlite3.Connection, fn: Callable[[sqlite3.Connection], _T]) -> _T:
    deadline = time.monotonic() + _LOCK_RETRY_TIMEOUT_SEC
    delay = 0.004
    while True:
        try:
            return fn(conn)
        except sqlite3.OperationalError as exc:
            if conn.in_transaction:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            if not _is_locked_sqlite_error(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(delay * (0.75 + 0.5 * random.random()))
            delay = min(delay * 1.6, 0.05)

AUDIO_EXTENSIONS: frozenset[str] = frozenset(
    {".flac", ".wav", ".dsf", ".dff", ".ape", ".alac", ".m4a", ".mp3", ".ogg", ".opus", ".aiff", ".aif"}
)
LOSSLESS_EXTENSIONS: frozenset[str] = frozenset({".flac", ".wav", ".dsf", ".dff", ".ape", ".alac", ".aiff", ".aif"})
COVER_FILENAMES: tuple[str, ...] = ("cover.jpg", "cover.png", "folder.jpg", "folder.png", "front.jpg", "front.png")

_LRC_TAG_RE = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_FFMPEG_DUR_RE = re.compile(
    r"Duration:\s*(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(?:,\s*start:[^,]+)?(?:,\s*bitrate:\s*(\d+)\s*kb/s)?",
    re.I,
)
_FFMPEG_AUDIO_RE = re.compile(
    r"Stream\s+#\d+:\d+.*?Audio:\s*([a-z0-9_]+)[^,\r\n]*,\s*(\d+)\s*Hz,\s*([^,\r\n]+),\s*([^,\r\n]+)(?:,\s*(\d+)\s*kb/s)?",
    re.I,
)
_FFMPEG_EXPLICIT_BITS_RE = re.compile(r"\((\d{1,2})\s*bit\)", re.I)
_FFMPEG_FMT_BITS_RE = re.compile(r"\b(?:s(16|24|32)(?:p|le|be)?|u(8))\b", re.I)
_META_LINE_RE = re.compile(r"^\s{2,}(title|artist|album|album_artist)\s*:\s*(.+?)\s*$", re.I)


@dataclass(frozen=True)
class LrcLine:
    time_ms: int
    text: str


@dataclass(frozen=True)
class LocalMusicTrack:
    id: str
    path: str
    title: str
    artist: str = ""
    album: str = ""
    codec: str = ""
    sample_rate: int = 0
    bit_depth: int = 0
    bitrate: int = 0
    duration_sec: float = 0.0
    size_bytes: int = 0
    mtime_ns: int = 0
    lossless: bool = False
    lrc_path: str = ""
    cover_path: str = ""
    added_at: float = 0.0
    cue_path: str = ""
    cue_start_ms: int = 0
    cue_end_ms: int = 0
    cue_track_index: int = 0

    @property
    def is_cue_chapter(self) -> bool:
        return bool(self.cue_path)

    @property
    def is_hires(self) -> bool:
        c = (self.codec or "").lower()
        if c in ("dsd", "dsf", "dff"):
            return True
        return bool(self.lossless and (self.bit_depth >= 24 or self.sample_rate > 48000))

    @property
    def spec_badge(self) -> str:
        c = (self.codec or Path(self.path).suffix.lstrip(".")).upper()
        if c in ("DSF", "DFF", "DSD"):
            if self.sample_rate >= 11289600:
                return "DSD256"
            if self.sample_rate >= 5644800:
                return "DSD128"
            return "DSD64"
        parts: list[str] = [c or "AUDIO"]
        if self.bit_depth > 0 and self.sample_rate > 0:
            khz = self.sample_rate / 1000.0
            khz_s = f"{int(khz)}kHz" if abs(khz - round(khz)) < 0.05 else f"{khz:.1f}kHz"
            parts.append(f"{self.bit_depth}bit/{khz_s}")
        elif self.sample_rate > 0:
            khz = self.sample_rate / 1000.0
            khz_s = f"{int(khz)}kHz" if abs(khz - round(khz)) < 0.05 else f"{khz:.1f}kHz"
            parts.append(khz_s)
        elif self.bitrate > 0:
            parts.append(f"{int(round(self.bitrate / 1000.0))}kbps")
        return " ".join(parts)

    @property
    def bitrate_kbps(self) -> int:
        if self.bitrate > 0:
            return int(round(self.bitrate / 1000.0))
        if self.duration_sec > 0 and self.size_bytes > 0:
            return int(round((self.size_bytes * 8.0) / (self.duration_sec * 1000.0)))
        return 0

    def to_dict(self) -> dict:
        return asdict(self)


def parse_lrc_text(raw: str) -> list[LrcLine]:
    """Parse standard .lrc text (supports multi-timestamp lines) into sorted LrcLine entries."""
    if not raw:
        return []
    entries: list[LrcLine] = []
    for line in str(raw).splitlines():
        matches = list(_LRC_TAG_RE.finditer(line))
        if not matches:
            continue
        lyric = _LRC_TAG_RE.sub("", line).strip()
        if not lyric:
            continue
        for m in matches:
            mins = int(m.group(1))
            secs = int(m.group(2))
            frac = m.group(3) or "0"
            if len(frac) == 1:
                ms = int(frac) * 100
            elif len(frac) == 2:
                ms = int(frac) * 10
            else:
                ms = int(frac[:3])
            entries.append(LrcLine(time_ms=(mins * 60 + secs) * 1000 + ms, text=lyric))
    entries.sort(key=lambda item: item.time_ms)
    return entries


def find_sidecar_lrc(audio_path: Path | str) -> Path | None:
    """Locate a sidecar .lrc file sharing the same stem as audio_path."""
    try:
        p = Path(audio_path)
    except (TypeError, ValueError):
        return None
    cand = p.with_suffix(".lrc")
    try:
        if cand.is_file():
            return cand
    except OSError:
        return None
    return None


def load_lrc_for_track(audio_path: Path | str) -> list[LrcLine]:
    """Load and parse sidecar .lrc lyrics if present (handles UTF-8 and GB18030)."""
    lrc = find_sidecar_lrc(audio_path)
    if lrc is None:
        return []
    try:
        raw_bytes = lrc.read_bytes()[:512 * 1024]
    except OSError:
        return []
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return parse_lrc_text(raw_bytes.decode(enc))
        except UnicodeDecodeError:
            continue
    return parse_lrc_text(raw_bytes.decode("utf-8", errors="replace"))


def active_lrc_index(lines: list[LrcLine], position_ms: int) -> int:
    """Return index of the active lyric line for position_ms, or -1 if before first line."""
    if not lines:
        return -1
    pos = max(0, int(position_ms))
    lo, hi = 0, len(lines) - 1
    ans = -1
    while lo <= hi:
        mid = (lo + hi) // 2
        if lines[mid].time_ms <= pos:
            ans = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return ans


def _probe_header_fast(path: Path) -> dict:
    """Fast pure-Python header probe for FLAC / WAV / DSF without spawning subprocesses."""
    ext = path.suffix.lower()
    info: dict = {}
    try:
        with path.open("rb") as fh:
            head = fh.read(64)
    except OSError:
        return info

    if ext == ".flac" and len(head) >= 42 and head[:4] == b"fLaC":
        block_type = head[4] & 0x7F
        if block_type == 0:  # STREAMINFO
            val = int.from_bytes(head[18:26], "big")
            sample_rate = (val >> 44) & 0xFFFFF
            channels = ((val >> 41) & 0x7) + 1
            bit_depth = ((val >> 36) & 0x1F) + 1
            total_samples = val & 0xFFFFFFFFF
            if sample_rate > 0:
                info["codec"] = "flac"
                info["sample_rate"] = sample_rate
                info["bit_depth"] = bit_depth
                info["lossless"] = True
                if total_samples > 0:
                    info["duration_sec"] = round(total_samples / float(sample_rate), 3)
                _ = channels
    elif ext == ".wav" and len(head) >= 44 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        try:
            sample_rate = struct.unpack_from("<I", head, 24)[0]
            byte_rate = struct.unpack_from("<I", head, 28)[0]
            bit_depth = struct.unpack_from("<H", head, 34)[0]
            if sample_rate > 0:
                info["codec"] = "wav"
                info["sample_rate"] = sample_rate
                info["bit_depth"] = bit_depth
                info["bitrate"] = byte_rate * 8
                info["lossless"] = True
                if byte_rate > 0:
                    info["duration_sec"] = round(max(0, path.stat().st_size - 44) / float(byte_rate), 3)
        except (struct.error, OSError):
            pass
    elif ext == ".dsf" and len(head) >= 64 and head[:4] == b"DSD ":
        try:
            if head[28:32] == b"fmt ":
                sample_rate = struct.unpack_from("<I", head, 56)[0]
                bit_depth = struct.unpack_from("<I", head, 60)[0]
                info["codec"] = "dsd"
                info["sample_rate"] = sample_rate or 2822400
                info["bit_depth"] = bit_depth or 1
                info["lossless"] = True
        except struct.error:
            pass
    return info


def parse_ffmpeg_probe_stderr(stderr_text: str) -> dict:
    """Parse sample_rate, bit_depth, bitrate, codec, duration_sec, title/artist/album from ffmpeg -i stderr."""
    out: dict = {}
    if not stderr_text:
        return out

    m_dur = _FFMPEG_DUR_RE.search(stderr_text)
    if m_dur:
        hh, mm, ss = int(m_dur.group(1)), int(m_dur.group(2)), int(m_dur.group(3))
        frac = float(f"0.{m_dur.group(4)}") if m_dur.group(4) else 0.0
        out["duration_sec"] = round(hh * 3600 + mm * 60 + ss + frac, 3)
        if m_dur.group(5):
            out["bitrate"] = int(m_dur.group(5)) * 1000

    m_aud = _FFMPEG_AUDIO_RE.search(stderr_text)
    if m_aud:
        raw_codec = m_aud.group(1).lower()
        if raw_codec.startswith("pcm_"):
            out["codec"] = "wav"
            out["lossless"] = True
        elif raw_codec.startswith("dsd"):
            out["codec"] = "dsd"
            out["lossless"] = True
        else:
            out["codec"] = raw_codec
            out["lossless"] = raw_codec in ("flac", "alac", "ape", "wavpack", "tta", "tak")
        out["sample_rate"] = int(m_aud.group(2))
        fmt_desc = m_aud.group(4) or ""
        m_exp = _FFMPEG_EXPLICIT_BITS_RE.search(fmt_desc)
        m_fmt = _FFMPEG_FMT_BITS_RE.search(fmt_desc) if not m_exp else None
        if m_exp:
            out["bit_depth"] = int(m_exp.group(1))
        elif m_fmt:
            bits_str = m_fmt.group(1) or m_fmt.group(2)
            if bits_str:
                out["bit_depth"] = int(bits_str)
        elif raw_codec.startswith("pcm_s24"):
            out["bit_depth"] = 24
        elif raw_codec.startswith("pcm_s16"):
            out["bit_depth"] = 16
        elif raw_codec.startswith("pcm_s32") or raw_codec.startswith("pcm_f32"):
            out["bit_depth"] = 32
        elif raw_codec.startswith("dsd"):
            out["bit_depth"] = 1
        if m_aud.group(5) and not out.get("bitrate"):
            out["bitrate"] = int(m_aud.group(5)) * 1000

    in_meta = False
    for line in stderr_text.splitlines():
        stripped = line.strip()
        if stripped == "Metadata:":
            in_meta = True
            continue
        if in_meta:
            m_meta = _META_LINE_RE.match(line)
            if m_meta:
                k = m_meta.group(1).lower()
                v = m_meta.group(2).strip()
                if k == "title" and not out.get("title"):
                    out["title"] = v
                elif k in ("artist", "album_artist") and not out.get("artist"):
                    out["artist"] = v
                elif k == "album" and not out.get("album"):
                    out["album"] = v
            elif stripped.startswith("Duration:") or stripped.startswith("Stream "):
                in_meta = False
    return out


def probe_audio_file(path: Path | str, *, use_ffmpeg: bool = True, timeout: float = 4.0) -> LocalMusicTrack:
    """Probe an audio file's real technical telemetry and metadata using header parser + bundled FFmpeg."""
    p = Path(path).resolve()
    try:
        st = p.stat()
        size_bytes = int(st.st_size)
        mtime_ns = int(st.st_mtime_ns)
    except OSError:
        size_bytes = 0
        mtime_ns = 0

    ext = p.suffix.lower()
    info = _probe_header_fast(p)

    if use_ffmpeg and p.is_file():
        exe = resolve_ffmpeg_exe()
        if exe:
            try:
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                proc = subprocess.run(
                    [exe, "-hide_banner", "-i", str(p)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=timeout,
                    creationflags=flags,
                    check=False,
                )
                parsed = parse_ffmpeg_probe_stderr((proc.stderr or b"").decode("utf-8", errors="replace"))
                for k, v in parsed.items():
                    if v:
                        info[k] = v
            except (OSError, subprocess.SubprocessError):
                pass

    codec = str(info.get("codec") or ext.lstrip(".") or "audio").lower()
    if ext in (".dsf", ".dff"):
        codec = "dsd"
    lossless = bool(info.get("lossless")) or (ext in LOSSLESS_EXTENSIONS) or (codec in ("flac", "wav", "dsd", "ape", "alac"))
    sample_rate = int(info.get("sample_rate") or 0)
    bit_depth = int(info.get("bit_depth") or (1 if codec == "dsd" else 0))
    duration_sec = float(info.get("duration_sec") or 0.0)
    bitrate = int(info.get("bitrate") or 0)
    if bitrate <= 0 and duration_sec > 0 and size_bytes > 0:
        bitrate = int(round((size_bytes * 8.0) / duration_sec))

    # Derive fallback title/artist from filename "Artist - Title.flac"
    stem = p.stem
    fallback_artist = ""
    fallback_title = stem
    if " - " in stem:
        parts = stem.split(" - ", 1)
        fallback_artist = parts[0].strip()
        fallback_title = parts[1].strip() or stem
    title = str(info.get("title") or fallback_title).strip() or stem
    artist = str(info.get("artist") or fallback_artist).strip()
    album = str(info.get("album") or (p.parent.name if p.parent else "")).strip()

    lrc = find_sidecar_lrc(p)
    cover = ""
    try:
        for cname in COVER_FILENAMES:
            cand = p.parent / cname
            if cand.is_file():
                cover = str(cand)
                break
    except OSError:
        pass

    norm = str(p).lower()
    tid = hashlib.sha1(norm.encode("utf-8", errors="ignore")).hexdigest()[:20]
    return LocalMusicTrack(
        id=tid,
        path=str(p),
        title=title,
        artist=artist,
        album=album,
        codec=codec,
        sample_rate=sample_rate,
        bit_depth=bit_depth,
        bitrate=bitrate,
        duration_sec=duration_sec,
        size_bytes=size_bytes,
        mtime_ns=mtime_ns,
        lossless=lossless,
        lrc_path=str(lrc) if lrc is not None else "",
        cover_path=cover,
        added_at=time.time(),
    )


class MusicLibraryStore:
    """Thread-safe SQLite WAL store for local lossless & Hi-Res music tracks and folders."""

    def __init__(self, db_path: Path | str | None = None):
        if db_path is None:
            self.db_path = _settings.app_dir() / "music_library.db"
        else:
            cand = Path(db_path)
            self.db_path = (cand / "music_library.db") if cand.is_dir() else cand
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._closed = False
        self.last_quarantined_path: Path | None = None
        with _MUSIC_STORES_LOCK:
            _LIVE_MUSIC_STORES.add(self)
        self._init_schema()

    def _open_raw_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _configure_and_create_schema(conn: sqlite3.Connection) -> None:
        _exec(conn, f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        _retry_locked_op(conn, lambda c: _exec(c, "PRAGMA journal_mode=WAL"))
        _exec(conn, "PRAGMA synchronous=NORMAL")
        _exec(conn, "PRAGMA temp_store=MEMORY")

        chk = _retry_locked_op(conn, lambda c: _query_one(c, "PRAGMA quick_check(1)"))
        if chk is None or str(chk[0]).strip().lower() != "ok":
            detail = str(chk[0]) if chk is not None else "empty quick_check"
            raise sqlite3.DatabaseError(f"database disk image is malformed: {detail}")

        def _create_tables(c: sqlite3.Connection) -> None:
            with c:
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS music_folders (
                        path TEXT PRIMARY KEY,
                        added_at REAL NOT NULL
                    )
                    """,
                )
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS music_tracks (
                        id TEXT PRIMARY KEY,
                        path TEXT UNIQUE NOT NULL,
                        title TEXT NOT NULL,
                        artist TEXT NOT NULL DEFAULT '',
                        album TEXT NOT NULL DEFAULT '',
                        codec TEXT NOT NULL DEFAULT '',
                        sample_rate INTEGER NOT NULL DEFAULT 0,
                        bit_depth INTEGER NOT NULL DEFAULT 0,
                        bitrate INTEGER NOT NULL DEFAULT 0,
                        duration_sec REAL NOT NULL DEFAULT 0.0,
                        size_bytes INTEGER NOT NULL DEFAULT 0,
                        mtime_ns INTEGER NOT NULL DEFAULT 0,
                        lossless INTEGER NOT NULL DEFAULT 0,
                        lrc_path TEXT NOT NULL DEFAULT '',
                        cover_path TEXT NOT NULL DEFAULT '',
                        added_at REAL NOT NULL
                    )
                    """,
                )
                _exec(c, "CREATE INDEX IF NOT EXISTS idx_music_tracks_codec ON music_tracks(codec)")
                _exec(c, "CREATE INDEX IF NOT EXISTS idx_music_tracks_added ON music_tracks(added_at DESC)")
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS music_prefs (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at REAL NOT NULL
                    )
                    """,
                )
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS music_favorites (
                        track_id TEXT PRIMARY KEY,
                        payload_json TEXT NOT NULL,
                        favorited_at REAL NOT NULL
                    )
                    """,
                )
                _exec(c, "CREATE INDEX IF NOT EXISTS idx_music_favorites_time ON music_favorites(favorited_at DESC)")
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS music_cue_tracks (
                        id TEXT PRIMARY KEY,
                        cue_path TEXT NOT NULL,
                        audio_path TEXT NOT NULL,
                        track_index INTEGER NOT NULL,
                        title TEXT NOT NULL,
                        artist TEXT NOT NULL DEFAULT '',
                        album TEXT NOT NULL DEFAULT '',
                        codec TEXT NOT NULL DEFAULT '',
                        sample_rate INTEGER NOT NULL DEFAULT 0,
                        bit_depth INTEGER NOT NULL DEFAULT 0,
                        bitrate INTEGER NOT NULL DEFAULT 0,
                        start_ms INTEGER NOT NULL DEFAULT 0,
                        end_ms INTEGER NOT NULL DEFAULT 0,
                        duration_sec REAL NOT NULL DEFAULT 0.0,
                        size_bytes INTEGER NOT NULL DEFAULT 0,
                        mtime_ns INTEGER NOT NULL DEFAULT 0,
                        lossless INTEGER NOT NULL DEFAULT 1,
                        lrc_path TEXT NOT NULL DEFAULT '',
                        cover_path TEXT NOT NULL DEFAULT '',
                        added_at REAL NOT NULL,
                        UNIQUE(cue_path, track_index)
                    )
                    """,
                )
                _exec(c, "CREATE INDEX IF NOT EXISTS idx_music_cue_path ON music_cue_tracks(cue_path, track_index ASC)")
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS user_playlists (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    )
                    """,
                )
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS user_playlist_tracks (
                        playlist_id TEXT NOT NULL,
                        position INTEGER NOT NULL,
                        track_id TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        added_at REAL NOT NULL,
                        PRIMARY KEY (playlist_id, track_id)
                    )
                    """,
                )
                _exec(
                    c,
                    "CREATE INDEX IF NOT EXISTS idx_user_playlist_tracks_pos ON user_playlist_tracks(playlist_id, position ASC, added_at ASC)",
                )
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS music_taste_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        track_id TEXT,
                        title TEXT,
                        artist TEXT,
                        album TEXT,
                        genre_ids TEXT,
                        event_type TEXT,
                        played_ms INTEGER,
                        duration_ms INTEGER,
                        quality_tier TEXT,
                        weight REAL,
                        created_at REAL
                    )
                    """,
                )
                _exec(
                    c,
                    "CREATE INDEX IF NOT EXISTS idx_music_taste_events_created ON music_taste_events(created_at DESC)",
                )
                _exec(
                    c,
                    "CREATE INDEX IF NOT EXISTS idx_music_taste_events_track ON music_taste_events(track_id, created_at DESC)",
                )
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS music_genre_bandit_stats (
                        genre_id TEXT PRIMARY KEY,
                        alpha REAL NOT NULL DEFAULT 1.5,
                        beta REAL NOT NULL DEFAULT 1.5,
                        exposures INTEGER NOT NULL DEFAULT 0,
                        updated_at REAL
                    )
                    """,
                )
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS music_disliked_entities (
                        entity_key TEXT PRIMARY KEY,
                        entity_type TEXT,
                        reason TEXT,
                        created_at REAL
                    )
                    """,
                )
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS music_cooccurrence (
                        seed_key TEXT,
                        neighbor_key TEXT,
                        weight REAL,
                        updated_at REAL,
                        PRIMARY KEY(seed_key, neighbor_key)
                    )
                    """,
                )
                _exec(
                    c,
                    "CREATE INDEX IF NOT EXISTS idx_music_cooccurrence_seed ON music_cooccurrence(seed_key, weight DESC)",
                )

        _retry_locked_op(conn, _create_tables)

    def _quarantine_and_log_locked(self, exc: BaseException) -> Path | None:
        quarantined = quarantine_corrupt_sqlite(self.db_path)
        self.last_quarantined_path = quarantined
        if quarantined is not None:
            _log.warning(
                "音乐资料库 %s 已损坏（%s），已隔离备份至 %s 并重建新库",
                self.db_path.name,
                exc,
                quarantined.name,
            )
        return quarantined

    def _ensure_conn_locked(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        init_lock = _music_db_init_lock(self.db_path)
        with init_lock:
            if self._conn is not None:
                return self._conn
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            for attempt in range(2):
                conn: sqlite3.Connection | None = None
                try:
                    bad_hdr = _has_invalid_sqlite_header(self.db_path)
                    if bad_hdr is not None:
                        raise sqlite3.DatabaseError(bad_hdr)
                    conn = self._open_raw_connection()
                    self._configure_and_create_schema(conn)
                    self._conn = conn
                    self._closed = False
                    return conn
                except sqlite3.DatabaseError as exc:
                    _abort_corrupt_conn(conn, self.db_path)
                    conn = None
                    if attempt == 0 and _is_corrupt_sqlite_error(exc):
                        if self._quarantine_and_log_locked(exc) is not None:
                            continue
                    raise
                except BaseException:
                    _abort_corrupt_conn(conn, self.db_path)
                    raise
            raise sqlite3.DatabaseError(f"Failed to initialize SQLite database: {self.db_path.name}")

    def _heal_corrupt_locked(self, exc: BaseException) -> None:
        init_lock = _music_db_init_lock(self.db_path)
        with init_lock:
            conn = self._conn
            self._conn = None
            _abort_corrupt_conn(conn, self.db_path)
            if self._quarantine_and_log_locked(exc) is None and os.path.lexists(self.db_path):
                raise exc
            self._ensure_conn_locked()

    def _run_locked(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        with self._lock:
            healed = False
            deadline = time.monotonic() + _LOCK_RETRY_TIMEOUT_SEC
            delay = 0.004
            while True:
                conn = self._ensure_conn_locked()
                try:
                    return fn(conn)
                except sqlite3.ProgrammingError as exc:
                    if "closed" in str(exc).lower() and not self._closed:
                        self._conn = None
                        continue
                    raise
                except sqlite3.OperationalError as exc:
                    if conn.in_transaction:
                        try:
                            conn.rollback()
                        except sqlite3.Error:
                            pass
                    if _is_locked_sqlite_error(exc) and time.monotonic() < deadline:
                        time.sleep(delay * (0.75 + 0.5 * random.random()))
                        delay = min(delay * 1.6, 0.05)
                        continue
                    if not healed and _is_corrupt_sqlite_error(exc):
                        healed = True
                        self._heal_corrupt_locked(exc)
                        continue
                    raise
                except sqlite3.DatabaseError as exc:
                    if conn.in_transaction:
                        try:
                            conn.rollback()
                        except sqlite3.Error:
                            pass
                    if not healed and _is_corrupt_sqlite_error(exc):
                        healed = True
                        self._heal_corrupt_locked(exc)
                        continue
                    raise

    def _init_schema(self) -> None:
        with self._lock:
            self._ensure_conn_locked()

    # ---- persisted preferences & online/local favorites ----

    _VALID_QUALITY_TIERS = frozenset({"standard", "exhigh", "lossless", "hires"})
    _QUALITY_PREF_KEY = "preferred_quality_v086"

    def get_preferred_quality(self) -> str:
        row = self._run_locked(
            lambda conn: _query_one(
                conn,
                "SELECT value FROM music_prefs WHERE key = ? LIMIT 1",
                (self._QUALITY_PREF_KEY,),
            )
        )
        if row is not None:
            val = str(row["value"] or "").strip().lower()
            if val in self._VALID_QUALITY_TIERS:
                return val
        return "lossless"

    def set_preferred_quality(self, tier: str) -> None:
        norm = str(tier or "").strip().lower()
        if norm not in self._VALID_QUALITY_TIERS:
            norm = "lossless"
        now = time.time()

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(
                    conn,
                    "INSERT OR REPLACE INTO music_prefs(key, value, updated_at) VALUES (?, ?, ?)",
                    (self._QUALITY_PREF_KEY, norm, now),
                )

        self._run_locked(_op)

    @staticmethod
    def _resolve_track_id(track_dict: dict) -> str:
        if not isinstance(track_dict, dict):
            return ""
        tid = str(track_dict.get("track_id") or track_dict.get("id") or "").strip()
        if tid:
            return tid
        src = str(track_dict.get("source") or "").strip().lower()
        rid = str(track_dict.get("rid") or "").strip()
        if src and rid:
            return f"{src}:{rid}"
        seed = (
            f"{track_dict.get('title') or ''}|"
            f"{track_dict.get('artist') or ''}|"
            f"{track_dict.get('local_path') or track_dict.get('url') or ''}"
        )
        if not seed.strip("|"):
            return ""
        return "tr_" + hashlib.sha1(seed.encode("utf-8", errors="ignore")).hexdigest()[:16]

    def add_favorite_track(self, track_dict: dict) -> bool:
        """Idempotently add a track to favorites without ever toggling or duplicating."""
        if not isinstance(track_dict, dict):
            return False
        track_id = self._resolve_track_id(track_dict)
        if not track_id:
            return False
        payload = dict(track_dict)
        payload["track_id"] = track_id
        raw = json.dumps(payload, ensure_ascii=False)
        now = time.time()

        def _op(conn: sqlite3.Connection) -> bool:
            with conn:
                _exec(
                    conn,
                    """
                    INSERT INTO music_favorites(track_id, payload_json, favorited_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(track_id) DO UPDATE SET payload_json = excluded.payload_json
                    """,
                    (track_id, raw, now),
                )
                return True

        return self._run_locked(_op)

    def remove_favorite_track(self, track_id: str) -> bool:
        """Explicitly remove a track from favorites by track_id."""
        key = str(track_id or "").strip()
        if not key:
            return False

        def _op(conn: sqlite3.Connection) -> bool:
            with conn:
                cur = conn.execute("DELETE FROM music_favorites WHERE track_id = ?", (key,))
                try:
                    return int(cur.rowcount or 0) > 0
                finally:
                    cur.close()

        return self._run_locked(_op)

    def toggle_favorite_track(self, track_dict: dict) -> bool:
        if not isinstance(track_dict, dict):
            return False
        track_id = self._resolve_track_id(track_dict)
        if not track_id:
            return False
        payload = dict(track_dict)
        payload["track_id"] = track_id
        raw = json.dumps(payload, ensure_ascii=False)
        now = time.time()

        def _op(conn: sqlite3.Connection) -> bool:
            with conn:
                cur = conn.execute("DELETE FROM music_favorites WHERE track_id = ?", (track_id,))
                try:
                    deleted = int(cur.rowcount or 0)
                finally:
                    cur.close()
                if deleted > 0:
                    return False
                _exec(
                    conn,
                    "INSERT OR REPLACE INTO music_favorites(track_id, payload_json, favorited_at) VALUES (?, ?, ?)",
                    (track_id, raw, now),
                )
                return True

        return self._run_locked(_op)

    def is_favorite(self, track_id: str) -> bool:
        key = str(track_id or "").strip()
        if not key:
            return False
        row = self._run_locked(
            lambda conn: _query_one(
                conn,
                "SELECT 1 FROM music_favorites WHERE track_id = ? LIMIT 1",
                (key,),
            )
        )
        return row is not None

    def list_favorites(self) -> list[dict]:
        rows = self._run_locked(
            lambda conn: _query_all(
                conn,
                "SELECT payload_json FROM music_favorites ORDER BY favorited_at DESC",
            )
        )
        out: list[dict] = []
        for r in rows:
            try:
                item = json.loads(str(r["payload_json"]))
                if isinstance(item, dict):
                    out.append(item)
            except (ValueError, TypeError):
                continue
        return out

    # ---- custom SQLite user playlists ----

    def create_playlist(self, name: str) -> dict:
        clean = str(name or "").strip()[:120]
        if not clean:
            raise ValueError("歌单名称不能为空")
        pid = f"pl_{secrets.token_hex(6)}"
        now = time.time()

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(
                    conn,
                    "INSERT INTO user_playlists(id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                    (pid, clean, now, now),
                )

        self._run_locked(_op)
        return {
            "id": pid,
            "name": clean,
            "created_at": now,
            "updated_at": now,
            "track_count": 0,
        }

    def list_playlists(self) -> list[dict]:
        rows = self._run_locked(
            lambda conn: _query_all(
                conn,
                """
                SELECT
                    p.id,
                    p.name,
                    p.created_at,
                    p.updated_at,
                    COUNT(t.track_id) AS track_count
                FROM user_playlists p
                LEFT JOIN user_playlist_tracks t ON t.playlist_id = p.id
                GROUP BY p.id
                ORDER BY p.updated_at DESC, p.created_at DESC
                """,
            )
        )
        return [
            {
                "id": str(r["id"]),
                "name": str(r["name"]),
                "created_at": float(r["created_at"]),
                "updated_at": float(r["updated_at"]),
                "track_count": int(r["track_count"] or 0),
            }
            for r in rows
        ]

    def rename_playlist(self, playlist_id: str, new_name: str) -> bool:
        pid = str(playlist_id or "").strip()
        clean = str(new_name or "").strip()[:120]
        if not pid or not clean:
            return False
        now = time.time()

        def _op(conn: sqlite3.Connection) -> bool:
            with conn:
                cur = conn.execute(
                    "UPDATE user_playlists SET name = ?, updated_at = ? WHERE id = ?",
                    (clean, now, pid),
                )
                try:
                    return int(cur.rowcount or 0) > 0
                finally:
                    cur.close()

        return self._run_locked(_op)

    def delete_playlist(self, playlist_id: str) -> bool:
        pid = str(playlist_id or "").strip()
        if not pid:
            return False

        def _op(conn: sqlite3.Connection) -> bool:
            with conn:
                _exec(conn, "DELETE FROM user_playlist_tracks WHERE playlist_id = ?", (pid,))
                cur = conn.execute("DELETE FROM user_playlists WHERE id = ?", (pid,))
                try:
                    return int(cur.rowcount or 0) > 0
                finally:
                    cur.close()

        return self._run_locked(_op)

    def is_track_in_playlist(self, playlist_id: str, track_id: str) -> bool:
        pid = str(playlist_id or "").strip()
        tid = str(track_id or "").strip()
        if not pid or not tid:
            return False
        row = self._run_locked(
            lambda conn: _query_one(
                conn,
                "SELECT 1 FROM user_playlist_tracks WHERE playlist_id = ? AND track_id = ? LIMIT 1",
                (pid, tid),
            )
        )
        return row is not None

    def add_track_to_playlist(self, playlist_id: str, track_dict: dict) -> bool:
        pid = str(playlist_id or "").strip()
        if not pid or not isinstance(track_dict, dict):
            return False
        track_id = self._resolve_track_id(track_dict)
        if not track_id:
            return False
        payload = dict(track_dict)
        payload["track_id"] = track_id
        raw = json.dumps(payload, ensure_ascii=False)
        now = time.time()

        def _op(conn: sqlite3.Connection) -> bool:
            with conn:
                exists = _query_one(conn, "SELECT 1 FROM user_playlists WHERE id = ? LIMIT 1", (pid,))
                if exists is None:
                    return False
                prev = _query_one(
                    conn,
                    "SELECT position FROM user_playlist_tracks WHERE playlist_id = ? AND track_id = ? LIMIT 1",
                    (pid, track_id),
                )
                if prev is not None:
                    _exec(
                        conn,
                        """
                        UPDATE user_playlist_tracks
                        SET payload_json = ?
                        WHERE playlist_id = ? AND track_id = ?
                        """,
                        (raw, pid, track_id),
                    )
                    return True
                mx = _query_one(
                    conn,
                    "SELECT COALESCE(MAX(position), -1) AS m FROM user_playlist_tracks WHERE playlist_id = ?",
                    (pid,),
                )
                pos = int(mx["m"] if mx is not None else -1) + 1
                _exec(
                    conn,
                    """
                    INSERT INTO user_playlist_tracks(
                        playlist_id, position, track_id, payload_json, added_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (pid, pos, track_id, raw, now),
                )
                _exec(conn, "UPDATE user_playlists SET updated_at = ? WHERE id = ?", (now, pid))
                return True

        return self._run_locked(_op)

    def remove_track_from_playlist(self, playlist_id: str, track_id: str) -> bool:
        pid = str(playlist_id or "").strip()
        tid = str(track_id or "").strip()
        if not pid or not tid:
            return False
        now = time.time()

        def _op(conn: sqlite3.Connection) -> bool:
            with conn:
                cur = conn.execute(
                    "DELETE FROM user_playlist_tracks WHERE playlist_id = ? AND track_id = ?",
                    (pid, tid),
                )
                try:
                    removed = int(cur.rowcount or 0) > 0
                finally:
                    cur.close()
                if removed:
                    _exec(conn, "UPDATE user_playlists SET updated_at = ? WHERE id = ?", (now, pid))
                return removed

        return self._run_locked(_op)

    def get_playlist_tracks(self, playlist_id: str) -> list[dict]:
        pid = str(playlist_id or "").strip()
        if not pid:
            return []
        rows = self._run_locked(
            lambda conn: _query_all(
                conn,
                """
                SELECT payload_json
                FROM user_playlist_tracks
                WHERE playlist_id = ?
                ORDER BY position ASC, added_at ASC
                """,
                (pid,),
            )
        )
        out: list[dict] = []
        for r in rows:
            try:
                item = json.loads(str(r["payload_json"]))
                if isinstance(item, dict):
                    out.append(item)
            except (ValueError, TypeError):
                continue
        return out

    def add_folder(self, folder: Path | str) -> str:
        norm = str(Path(folder).resolve())
        now = time.time()

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(
                    conn,
                    "INSERT OR REPLACE INTO music_folders(path, added_at) VALUES (?, ?)",
                    (norm, now),
                )

        self._run_locked(_op)
        return norm

    def remove_folder(self, folder: Path | str) -> None:
        norm = str(Path(folder).resolve())

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(conn, "DELETE FROM music_folders WHERE path = ?", (norm,))

        self._run_locked(_op)

    def list_folders(self) -> list[str]:
        rows = self._run_locked(
            lambda conn: _query_all(conn, "SELECT path FROM music_folders ORDER BY added_at DESC")
        )
        return [str(r["path"]) for r in rows]

    def upsert_track(self, track: LocalMusicTrack) -> None:
        params = (
            track.id,
            track.path,
            track.title,
            track.artist,
            track.album,
            track.codec,
            int(track.sample_rate),
            int(track.bit_depth),
            int(track.bitrate),
            float(track.duration_sec),
            int(track.size_bytes),
            int(track.mtime_ns),
            1 if track.lossless else 0,
            track.lrc_path,
            track.cover_path,
            float(track.added_at or time.time()),
        )

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(
                    conn,
                    """
                    INSERT INTO music_tracks(
                        id, path, title, artist, album, codec, sample_rate, bit_depth,
                        bitrate, duration_sec, size_bytes, mtime_ns, lossless, lrc_path, cover_path, added_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET
                        id=excluded.id,
                        title=excluded.title,
                        artist=excluded.artist,
                        album=excluded.album,
                        codec=excluded.codec,
                        sample_rate=excluded.sample_rate,
                        bit_depth=excluded.bit_depth,
                        bitrate=excluded.bitrate,
                        duration_sec=excluded.duration_sec,
                        size_bytes=excluded.size_bytes,
                        mtime_ns=excluded.mtime_ns,
                        lossless=excluded.lossless,
                        lrc_path=excluded.lrc_path,
                        cover_path=excluded.cover_path
                    """,
                    params,
                )

        self._run_locked(_op)

    def _row_to_track(self, r: sqlite3.Row) -> LocalMusicTrack:
        return LocalMusicTrack(
            id=str(r["id"]),
            path=str(r["path"]),
            title=str(r["title"]),
            artist=str(r["artist"]),
            album=str(r["album"]),
            codec=str(r["codec"]),
            sample_rate=int(r["sample_rate"]),
            bit_depth=int(r["bit_depth"]),
            bitrate=int(r["bitrate"]),
            duration_sec=float(r["duration_sec"]),
            size_bytes=int(r["size_bytes"]),
            mtime_ns=int(r["mtime_ns"]),
            lossless=bool(r["lossless"]),
            lrc_path=str(r["lrc_path"]),
            cover_path=str(r["cover_path"]),
            added_at=float(r["added_at"]),
        )

    def _cue_row_to_track(self, r: sqlite3.Row) -> LocalMusicTrack:
        return LocalMusicTrack(
            id=str(r["id"]),
            path=str(r["audio_path"]),
            title=str(r["title"]),
            artist=str(r["artist"]),
            album=str(r["album"]),
            codec=str(r["codec"]),
            sample_rate=int(r["sample_rate"]),
            bit_depth=int(r["bit_depth"]),
            bitrate=int(r["bitrate"]),
            duration_sec=float(r["duration_sec"]),
            size_bytes=int(r["size_bytes"]),
            mtime_ns=int(r["mtime_ns"]),
            lossless=bool(r["lossless"]),
            lrc_path=str(r["lrc_path"]),
            cover_path=str(r["cover_path"]),
            added_at=float(r["added_at"]),
            cue_path=str(r["cue_path"]),
            cue_start_ms=int(r["start_ms"]),
            cue_end_ms=int(r["end_ms"]),
            cue_track_index=int(r["track_index"]),
        )

    def upsert_cue_track(self, track: LocalMusicTrack) -> None:
        if not track.cue_path:
            self.upsert_track(track)
            return
        params = (
            track.id,
            track.cue_path,
            track.path,
            int(track.cue_track_index or 1),
            track.title,
            track.artist,
            track.album,
            track.codec,
            int(track.sample_rate),
            int(track.bit_depth),
            int(track.bitrate),
            max(0, int(track.cue_start_ms)),
            max(0, int(track.cue_end_ms)),
            float(track.duration_sec),
            int(track.size_bytes),
            int(track.mtime_ns),
            1 if track.lossless else 0,
            track.lrc_path,
            track.cover_path,
            float(track.added_at or time.time()),
        )

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(
                    conn,
                    """
                    INSERT INTO music_cue_tracks(
                        id, cue_path, audio_path, track_index, title, artist, album,
                        codec, sample_rate, bit_depth, bitrate, start_ms, end_ms,
                        duration_sec, size_bytes, mtime_ns, lossless, lrc_path, cover_path, added_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(cue_path, track_index) DO UPDATE SET
                        id=excluded.id,
                        audio_path=excluded.audio_path,
                        title=excluded.title,
                        artist=excluded.artist,
                        album=excluded.album,
                        codec=excluded.codec,
                        sample_rate=excluded.sample_rate,
                        bit_depth=excluded.bit_depth,
                        bitrate=excluded.bitrate,
                        start_ms=excluded.start_ms,
                        end_ms=excluded.end_ms,
                        duration_sec=excluded.duration_sec,
                        size_bytes=excluded.size_bytes,
                        mtime_ns=excluded.mtime_ns,
                        lossless=excluded.lossless,
                        lrc_path=excluded.lrc_path,
                        cover_path=excluded.cover_path
                    """,
                    params,
                )

        self._run_locked(_op)

    def list_cue_tracks(self, cue_path: str = "") -> list[LocalMusicTrack]:
        key = str(cue_path or "").strip()
        if key:
            rows = self._run_locked(
                lambda conn: _query_all(
                    conn,
                    "SELECT * FROM music_cue_tracks WHERE cue_path = ? ORDER BY track_index ASC",
                    (key,),
                )
            )
        else:
            rows = self._run_locked(
                lambda conn: _query_all(
                    conn,
                    "SELECT * FROM music_cue_tracks ORDER BY cue_path ASC, track_index ASC",
                )
            )
        return [self._cue_row_to_track(r) for r in rows]

    def get_track(self, path_or_id: str) -> LocalMusicTrack | None:
        key = str(path_or_id or "").strip()
        if not key:
            return None
        row = self._run_locked(
            lambda conn: _query_one(
                conn,
                "SELECT * FROM music_tracks WHERE id = ? OR path = ? LIMIT 1",
                (key, key),
            )
        )
        if row is not None:
            return self._row_to_track(row)
        cue_row = self._run_locked(
            lambda conn: _query_one(
                conn,
                "SELECT * FROM music_cue_tracks WHERE id = ? LIMIT 1",
                (key,),
            )
        )
        return self._cue_row_to_track(cue_row) if cue_row is not None else None

    def remove_track(self, path_or_id: str) -> None:
        key = str(path_or_id or "").strip()
        if not key:
            return

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(conn, "DELETE FROM music_tracks WHERE id = ? OR path = ?", (key, key))
                _exec(conn, "DELETE FROM music_cue_tracks WHERE id = ? OR cue_path = ? OR audio_path = ?", (key, key, key))

        self._run_locked(_op)

    def list_tracks(
        self,
        *,
        query: str = "",
        codec: str = "",
        hires_only: bool = False,
        limit: int = 500,
    ) -> list[LocalMusicTrack]:
        clauses: list[str] = []
        cue_clauses: list[str] = []
        params: list = []
        cue_params: list = []
        q = str(query or "").strip()
        if q:
            like = f"%{q}%"
            clauses.append("(title LIKE ? OR artist LIKE ? OR album LIKE ? OR path LIKE ?)")
            params.extend([like, like, like, like])
            cue_clauses.append("(title LIKE ? OR artist LIKE ? OR album LIKE ? OR audio_path LIKE ? OR cue_path LIKE ?)")
            cue_params.extend([like, like, like, like, like])
        c = str(codec or "").strip().lower()
        if c:
            clauses.append("LOWER(codec) = ?")
            params.append(c)
            cue_clauses.append("LOWER(codec) = ?")
            cue_params.append(c)
        if hires_only:
            cond = "(LOWER(codec) IN ('dsd','dsf','dff') OR (lossless = 1 AND (bit_depth >= 24 OR sample_rate > 48000)))"
            clauses.append(cond)
            cue_clauses.append(cond)
        cap = max(1, int(limit))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cue_where = f"WHERE {' AND '.join(cue_clauses)}" if cue_clauses else ""
        sql = f"SELECT * FROM music_tracks {where} ORDER BY added_at DESC, title ASC LIMIT ?"
        cue_sql = f"SELECT * FROM music_cue_tracks {cue_where} ORDER BY cue_path ASC, track_index ASC LIMIT ?"
        params.append(cap)
        cue_params.append(cap)

        def _op(conn: sqlite3.Connection) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
            return _query_all(conn, sql, params), _query_all(conn, cue_sql, cue_params)

        rows, cue_rows = self._run_locked(_op)
        combined = [self._row_to_track(r) for r in rows] + [self._cue_row_to_track(r) for r in cue_rows]
        return combined[:cap]

    def stats(self) -> dict:
        def _op(
            conn: sqlite3.Connection,
        ) -> tuple[sqlite3.Row | None, sqlite3.Row | None, sqlite3.Row | None, sqlite3.Row | None]:
            row = _query_one(
                conn,
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN lossless = 1 THEN 1 ELSE 0 END) AS lossless_count,
                    SUM(CASE WHEN LOWER(codec) IN ('dsd','dsf','dff')
                             OR (lossless = 1 AND (bit_depth >= 24 OR sample_rate > 48000))
                             THEN 1 ELSE 0 END) AS hires_count,
                    COALESCE(SUM(size_bytes), 0) AS total_bytes
                FROM music_tracks
                """,
            )
            cue_row = _query_one(
                conn,
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN lossless = 1 THEN 1 ELSE 0 END) AS lossless_count,
                    SUM(CASE WHEN LOWER(codec) IN ('dsd','dsf','dff')
                             OR (lossless = 1 AND (bit_depth >= 24 OR sample_rate > 48000))
                             THEN 1 ELSE 0 END) AS hires_count
                FROM music_cue_tracks
                """,
            )
            cue_bytes_row = _query_one(
                conn,
                """
                SELECT COALESCE(SUM(sz), 0) AS cue_bytes
                FROM (SELECT MAX(size_bytes) AS sz FROM music_cue_tracks GROUP BY audio_path)
                """,
            )
            fc = _query_one(conn, "SELECT COUNT(*) AS n FROM music_folders")
            return row, cue_row, cue_bytes_row, fc

        row, cue_row, cue_bytes_row, fc = self._run_locked(_op)
        return {
            "total": int((row["total"] if row else 0) or 0) + int((cue_row["total"] if cue_row else 0) or 0),
            "lossless_count": int((row["lossless_count"] if row else 0) or 0)
            + int((cue_row["lossless_count"] if cue_row else 0) or 0),
            "hires_count": int((row["hires_count"] if row else 0) or 0)
            + int((cue_row["hires_count"] if cue_row else 0) or 0),
            "total_bytes": int((row["total_bytes"] if row else 0) or 0)
            + int((cue_bytes_row["cue_bytes"] if cue_bytes_row else 0) or 0),
            "folders_count": int((fc["n"] if fc else 0) or 0),
        }

    def scan_folders(
        self,
        extra_folders: Iterable[Path | str] = (),
        *,
        probe_ffmpeg: bool = True,
        max_files: int = 5000,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict:
        """Scan registered + extra folders for audio files & .cue sheets, probing into SQLite."""
        roots: list[Path] = []
        seen_roots: set[str] = set()
        for raw in list(self.list_folders()) + list(extra_folders):
            try:
                p = Path(raw).resolve()
            except (OSError, ValueError):
                continue
            key = str(p).lower()
            if key not in seen_roots and p.is_dir():
                seen_roots.add(key)
                roots.append(p)

        existing = self._run_locked(
            lambda conn: {
                str(r["path"]): (int(r["mtime_ns"]), int(r["size_bytes"]), str(r["lrc_path"]))
                for r in _query_all(conn, "SELECT path, mtime_ns, size_bytes, lrc_path FROM music_tracks")
            }
        )
        existing_cues = self._run_locked(
            lambda conn: {
                (str(r["cue_path"]), int(r["track_index"])): (int(r["mtime_ns"]), str(r["audio_path"]))
                for r in _query_all(conn, "SELECT cue_path, track_index, mtime_ns, audio_path FROM music_cue_tracks")
            }
        )

        scanned = 0
        added = 0
        updated = 0
        found_paths: set[str] = set()
        found_cue_paths: set[str] = set()
        cue_covered_audio: set[str] = set()

        for root in roots:
            if callable(cancel_check) and cancel_check():
                break
            for dirpath, _dirnames, filenames in os.walk(root):
                if callable(cancel_check) and cancel_check():
                    break
                # 1. Expand .cue sheets in this directory into virtual chapters
                cue_files = sorted(f for f in filenames if os.path.splitext(f)[1].lower() == ".cue")
                probed_images: dict[str, LocalMusicTrack] = {}
                for cf in cue_files:
                    if scanned >= max_files:
                        break
                    cue_fp = Path(dirpath) / cf
                    try:
                        cue_rp = cue_fp.resolve()
                        cue_st = cue_rp.stat()
                        sheet = _cue_sheet.parse_cue_file(cue_rp)
                    except (OSError, ValueError):
                        continue
                    valid_tracks = [t for t in sheet.tracks if t.audio_path is not None and t.audio_path.is_file()]
                    if not valid_tracks:
                        continue
                    cue_key = str(cue_rp)
                    found_cue_paths.add(cue_key)
                    for ct in valid_tracks:
                        if scanned >= max_files:
                            break
                        aud_rp = ct.audio_path.resolve()
                        aud_key = str(aud_rp)
                        cue_covered_audio.add(aud_key.casefold())
                        scanned += 1
                        try:
                            aud_st = aud_rp.stat()
                        except OSError:
                            continue
                        combo_mtime = int(cue_st.st_mtime_ns) ^ int(aud_st.st_mtime_ns)
                        prev_cue = existing_cues.get((cue_key, int(ct.index)))
                        if prev_cue is not None and prev_cue[0] == combo_mtime and prev_cue[1] == aud_key:
                            continue
                        base_track = probed_images.get(aud_key)
                        if base_track is None:
                            base_track = probe_audio_file(aud_rp, use_ffmpeg=probe_ffmpeg)
                            probed_images[aud_key] = base_track
                        total_ms = int(round((base_track.duration_sec or 0.0) * 1000.0))
                        end_ms = int(ct.end_ms) if ct.end_ms is not None else (total_ms if total_ms > ct.start_ms else 0)
                        dur_sec = round(max(0, end_ms - int(ct.start_ms)) / 1000.0, 3) if end_ms > int(ct.start_ms) else 0.0
                        cid = hashlib.sha1(f"cue:{cue_key.lower()}#{int(ct.index)}".encode("utf-8", errors="ignore")).hexdigest()[:20]
                        chap_track = LocalMusicTrack(
                            id=cid,
                            path=aud_key,
                            title=ct.title,
                            artist=ct.performer or base_track.artist,
                            album=ct.album or sheet.title or base_track.album,
                            codec=base_track.codec,
                            sample_rate=base_track.sample_rate,
                            bit_depth=base_track.bit_depth,
                            bitrate=base_track.bitrate,
                            duration_sec=dur_sec,
                            size_bytes=base_track.size_bytes,
                            mtime_ns=combo_mtime,
                            lossless=base_track.lossless,
                            lrc_path=base_track.lrc_path,
                            cover_path=base_track.cover_path,
                            added_at=time.time(),
                            cue_path=cue_key,
                            cue_start_ms=int(ct.start_ms),
                            cue_end_ms=end_ms,
                            cue_track_index=int(ct.index),
                        )
                        self.upsert_cue_track(chap_track)
                        if prev_cue is None:
                            added += 1
                        else:
                            updated += 1

                # 2. Scan standalone audio files (skipping monolithic images already expanded by .cue)
                for fname in filenames:
                    if scanned >= max_files:
                        break
                    ext = os.path.splitext(fname)[1].lower()
                    if ext not in AUDIO_EXTENSIONS:
                        continue
                    fp = Path(dirpath) / fname
                    try:
                        rp = fp.resolve()
                        st = rp.stat()
                    except OSError:
                        continue
                    key = str(rp)
                    if key.casefold() in cue_covered_audio:
                        continue
                    found_paths.add(key)
                    scanned += 1
                    prev = existing.get(key)
                    lrc = find_sidecar_lrc(rp)
                    lrc_str = str(lrc) if lrc is not None else ""
                    if prev is not None and prev[0] == int(st.st_mtime_ns) and prev[1] == int(st.st_size) and prev[2] == lrc_str:
                        continue
                    track = probe_audio_file(rp, use_ffmpeg=probe_ffmpeg)
                    self.upsert_track(track)
                    if prev is None:
                        added += 1
                    else:
                        updated += 1
                if scanned >= max_files:
                    break

        removed = 0
        if roots and not (callable(cancel_check) and cancel_check()):
            missing_paths = [
                p_str
                for p_str in existing.keys()
                if (p_str not in found_paths and not Path(p_str).is_file()) or (p_str.casefold() in cue_covered_audio)
            ]
            stale_cues = sorted(
                {
                    cue_p
                    for (cue_p, _tidx), (_mt, aud_p) in existing_cues.items()
                    if cue_p not in found_cue_paths and (not Path(cue_p).is_file() or not Path(aud_p).is_file())
                }
            )
            if missing_paths or stale_cues:
                def _del_missing(conn: sqlite3.Connection) -> int:
                    cnt = 0
                    with conn:
                        for p_str in missing_paths:
                            _exec(conn, "DELETE FROM music_tracks WHERE path = ?", (p_str,))
                            cnt += 1
                        for cue_p in stale_cues:
                            cur = conn.execute("DELETE FROM music_cue_tracks WHERE cue_path = ?", (cue_p,))
                            try:
                                cnt += int(cur.rowcount or 0)
                            finally:
                                cur.close()
                    return cnt

                removed = self._run_locked(_del_missing)

        return {
            "scanned": scanned,
            "added": added,
            "updated": updated,
            "removed": removed,
            "total": self.stats()["total"],
        }

    def close(self) -> None:
        """Flush SQLite WAL and close the persistent connection deterministically."""
        with self._lock:
            conn = self._conn
            self._conn = None
            self._closed = True
            if conn is None:
                return
            _close_healthy_conn(conn)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass
