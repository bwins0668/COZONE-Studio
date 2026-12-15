"""Login-free local SQLite persistence for Cinema watch history (resume) & watchlist."""
from __future__ import annotations

import atexit
from collections import OrderedDict
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import random
import sqlite3
import threading
import time
from typing import Callable, TypeVar
import weakref

from .cinema_models import CinemaItem, extract_year, make_item_key, normalize_cinema_title
from .durable import quarantine_corrupt_sqlite
from .settings import app_dir

_log = logging.getLogger("cozone.cinema_store")

CINEMA_DB_FILENAME = "cinema_state.db"
SQLITE_BUSY_TIMEOUT_MS = 5000
_LOCK_RETRY_TIMEOUT_SEC = 5.0
_MAX_META_CACHE_ENTRIES = 4096
_HISTORY_CACHE_MIN_FETCH = 128

_T = TypeVar("_T")

_STORES_LOCK = threading.Lock()
_LIVE_CINEMA_STORES: weakref.WeakSet[CinemaStore] = weakref.WeakSet()

_DB_INIT_LOCKS_GUARD = threading.Lock()
_DB_INIT_LOCKS: dict[str, threading.RLock] = {}


def _db_init_lock(db_path: Path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(str(db_path)))
    with _DB_INIT_LOCKS_GUARD:
        lock = _DB_INIT_LOCKS.get(key)
        if lock is None:
            if len(_DB_INIT_LOCKS) > 512:
                _DB_INIT_LOCKS.clear()
            lock = threading.RLock()
            _DB_INIT_LOCKS[key] = lock
        return lock


def _close_all_cinema_stores() -> None:
    with _STORES_LOCK:
        stores = list(_LIVE_CINEMA_STORES)
    for st in stores:
        try:
            st.close()
        except Exception:
            pass


atexit.register(_close_all_cinema_stores)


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


@dataclass(frozen=True)
class CachedCinemaMetadata:
    title_key: str
    rating: str = ""
    poster_url: str = ""
    summary: str = ""
    director: str = ""
    actor: str = ""
    updated_at: float = 0.0


@dataclass(frozen=True)
class WatchHistoryEntry:
    item_key: str
    title: str
    poster_url: str
    source_id: str
    vod_id: str
    detail_url: str
    route_name: str
    episode_index: int
    episode_name: str
    episode_url: str
    position_ms: int
    duration_ms: int
    updated_at: float


@dataclass(frozen=True)
class WatchlistEntry:
    item_key: str
    title: str
    poster_url: str
    source_id: str
    vod_id: str
    detail_url: str
    category: str
    year: str
    last_remarks: str
    latest_remarks: str
    has_update: bool
    added_at: float
    checked_at: float


class CinemaStore:
    """Local login-free watch progress & binge-watch tracker backed by persistent thread-safe SQLite."""

    def __init__(self, base_dir: Path | str | None = None, *, db_path: Path | str | None = None):
        if db_path is not None:
            resolved_db = Path(db_path)
            self._dir = resolved_db.parent
            self.db_path = resolved_db
        elif base_dir is not None:
            p = Path(base_dir)
            if not p.is_dir() and (p.is_file() or p.suffix.lower() in (".db", ".sqlite", ".sqlite3")):
                self._dir = p.parent
                self.db_path = p
            else:
                self._dir = p
                self.db_path = self._dir / CINEMA_DB_FILENAME
        else:
            self._dir = app_dir()
            self.db_path = self._dir / CINEMA_DB_FILENAME

        self._lock = threading.RLock()
        self._db_key = os.path.normcase(os.path.abspath(str(self.db_path)))
        self._conn: sqlite3.Connection | None = None
        self._closed = False
        self.last_quarantined_path: Path | None = None
        self._meta_cache: OrderedDict[str, dict | None] = OrderedDict()
        self._history_cache: tuple[WatchHistoryEntry, ...] | None = None
        self._history_cache_limit: int = 0
        self._history_cache_complete: bool = False
        self._watchlist_cache: tuple[WatchlistEntry, ...] | None = None
        self._watchlist_keys_cache: frozenset[str] | None = None
        self._updates_count_cache: int | None = None
        with _STORES_LOCK:
            _LIVE_CINEMA_STORES.add(self)
        self._ensure_schema()

    def _invalidate_history_cache_locked(self) -> None:
        self._history_cache = None
        self._history_cache_limit = 0
        self._history_cache_complete = False

    def _invalidate_watchlist_cache_locked(self) -> None:
        self._watchlist_cache = None
        self._watchlist_keys_cache = None
        self._updates_count_cache = None

    def _invalidate_all_caches_locked(self) -> None:
        self._invalidate_history_cache_locked()
        self._invalidate_watchlist_cache_locked()
        self._meta_cache.clear()

    def _invalidate_peer_caches(self, *, history: bool = False, watchlist: bool = False) -> None:
        with _STORES_LOCK:
            peers = [st for st in _LIVE_CINEMA_STORES if st is not self and st._db_key == self._db_key]
        for peer in peers:
            with peer._lock:
                if history:
                    peer._invalidate_history_cache_locked()
                if watchlist:
                    peer._invalidate_watchlist_cache_locked()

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
                    CREATE TABLE IF NOT EXISTS watch_history (
                        item_key TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        poster_url TEXT DEFAULT '',
                        source_id TEXT DEFAULT '',
                        vod_id TEXT DEFAULT '',
                        detail_url TEXT DEFAULT '',
                        route_name TEXT DEFAULT '',
                        episode_index INTEGER DEFAULT 0,
                        episode_name TEXT DEFAULT '',
                        episode_url TEXT DEFAULT '',
                        position_ms INTEGER DEFAULT 0,
                        duration_ms INTEGER DEFAULT 0,
                        updated_at REAL NOT NULL
                    )
                    """,
                )
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS watchlist (
                        item_key TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        poster_url TEXT DEFAULT '',
                        source_id TEXT DEFAULT '',
                        vod_id TEXT DEFAULT '',
                        detail_url TEXT DEFAULT '',
                        category TEXT DEFAULT '',
                        year TEXT DEFAULT '',
                        last_remarks TEXT DEFAULT '',
                        latest_remarks TEXT DEFAULT '',
                        has_update INTEGER DEFAULT 0,
                        added_at REAL NOT NULL,
                        checked_at REAL DEFAULT 0
                    )
                    """,
                )
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS series_prefs (
                        item_key TEXT PRIMARY KEY,
                        skip_intro_sec INTEGER DEFAULT 0,
                        skip_outro_sec INTEGER DEFAULT 0,
                        playback_rate REAL DEFAULT 1.0,
                        aspect_mode TEXT DEFAULT 'fit',
                        volume INTEGER DEFAULT 85,
                        muted INTEGER DEFAULT 0,
                        updated_at REAL NOT NULL
                    )
                    """,
                )
                cols = {r["name"] for r in _query_all(c, "PRAGMA table_info(series_prefs)")}
                if "volume" not in cols:
                    _exec(c, "ALTER TABLE series_prefs ADD COLUMN volume INTEGER DEFAULT 85")
                if "muted" not in cols:
                    _exec(c, "ALTER TABLE series_prefs ADD COLUMN muted INTEGER DEFAULT 0")
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS search_history (
                        keyword TEXT PRIMARY KEY,
                        updated_at REAL NOT NULL
                    )
                    """,
                )
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS metadata_cache (
                        title_key TEXT PRIMARY KEY,
                        rating TEXT DEFAULT '',
                        poster_url TEXT DEFAULT '',
                        summary TEXT DEFAULT '',
                        director TEXT DEFAULT '',
                        actor TEXT DEFAULT '',
                        updated_at REAL NOT NULL
                    )
                    """,
                )

        _retry_locked_op(conn, _create_tables)

    def _quarantine_and_log_locked(self, exc: BaseException) -> Path | None:
        self._invalidate_all_caches_locked()
        quarantined = quarantine_corrupt_sqlite(self.db_path)
        self.last_quarantined_path = quarantined
        if quarantined is not None:
            _log.warning(
                "影院数据库 %s 已损坏（%s），已隔离备份至 %s 并重建新库",
                self.db_path.name,
                exc,
                quarantined.name,
            )
        return quarantined

    def _ensure_conn_locked(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        init_lock = _db_init_lock(self.db_path)
        with init_lock:
            if self._conn is not None:
                return self._conn
            self._dir.mkdir(parents=True, exist_ok=True)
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
        init_lock = _db_init_lock(self.db_path)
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

    def _connect(self) -> sqlite3.Connection:
        with self._lock:
            return self._ensure_conn_locked()

    def _ensure_schema(self) -> None:
        with self._lock:
            self._ensure_conn_locked()

    def record_progress(
        self,
        item: CinemaItem,
        *,
        route_name: str,
        episode_index: int,
        episode_name: str,
        episode_url: str,
        position_ms: int,
        duration_ms: int,
    ) -> None:
        now = time.time()
        params = (
            item.key,
            item.title,
            item.poster_url,
            item.source_id,
            item.vod_id,
            item.detail_url,
            route_name,
            max(0, int(episode_index)),
            episode_name,
            episode_url,
            max(0, int(position_ms)),
            max(0, int(duration_ms)),
            now,
        )

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(
                    conn,
                    """
                    INSERT INTO watch_history (
                        item_key, title, poster_url, source_id, vod_id, detail_url,
                        route_name, episode_index, episode_name, episode_url,
                        position_ms, duration_ms, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(item_key) DO UPDATE SET
                        title=excluded.title,
                        poster_url=CASE WHEN excluded.poster_url != '' THEN excluded.poster_url ELSE watch_history.poster_url END,
                        source_id=excluded.source_id,
                        vod_id=excluded.vod_id,
                        detail_url=excluded.detail_url,
                        route_name=excluded.route_name,
                        episode_index=excluded.episode_index,
                        episode_name=excluded.episode_name,
                        episode_url=excluded.episode_url,
                        position_ms=excluded.position_ms,
                        duration_ms=excluded.duration_ms,
                        updated_at=excluded.updated_at
                    """,
                    params,
                )

        with self._lock:
            try:
                self._run_locked(_op)
            finally:
                self._invalidate_history_cache_locked()
        self._invalidate_peer_caches(history=True)

    def get_progress(self, item_key: str) -> WatchHistoryEntry | None:
        row = self._run_locked(
            lambda conn: _query_one(conn, "SELECT * FROM watch_history WHERE item_key = ?", (item_key,))
        )
        if row is None:
            return None
        return WatchHistoryEntry(**dict(row))

    def find_progress(
        self,
        item_key: str = "",
        *,
        title: str = "",
        year: str = "",
        vod_id: str = "",
        source_id: str = "",
    ) -> WatchHistoryEntry | None:
        """Look up watch history by exact key, then (source_id, vod_id), then normalized title/year.

        Curated Douban items often carry no year (``key='片名'``) while MacCMS search results
        carry a year (``key='片名|2026'``); matching the normalized base title bridges both.
        """
        key = str(item_key or "").strip()
        if key:
            exact = self.get_progress(key)
            if exact is not None:
                return exact

        src_s = str(source_id or "").strip()
        vid_s = str(vod_id or "").strip()
        if src_s and vid_s:
            row = self._run_locked(
                lambda conn: _query_one(
                    conn,
                    "SELECT * FROM watch_history WHERE source_id = ? AND vod_id = ? ORDER BY updated_at DESC LIMIT 1",
                    (src_s, vid_s),
                )
            )
            if row is not None:
                return WatchHistoryEntry(**dict(row))

        want_base = ""
        want_year = extract_year(year) or extract_year(title)
        if key:
            k_parts = key.split("|", 1)
            want_base = k_parts[0].strip().lower()
            if not want_year and len(k_parts) == 2:
                want_year = extract_year(k_parts[1])
        elif title:
            t_key = make_item_key(title, "")
            want_base = t_key.split("|", 1)[0].strip().lower() or normalize_cinema_title(title)
        if not want_base:
            return None

        rows = self._run_locked(
            lambda conn: _query_all(
                conn,
                "SELECT * FROM watch_history ORDER BY updated_at DESC LIMIT 200",
            )
        )
        for r in rows:
            entry = WatchHistoryEntry(**dict(r))
            e_parts = str(entry.item_key or "").split("|", 1)
            e_base = e_parts[0].strip().lower() if e_parts else ""
            if not e_base or e_base != want_base:
                continue
            e_year = (extract_year(e_parts[1]) if len(e_parts) == 2 else "") or extract_year(entry.title)
            if want_year and e_year:
                try:
                    if abs(int(want_year) - int(e_year)) > 1:
                        continue
                except ValueError:
                    pass
            return entry
        return None

    def list_history(self, limit: int = 60) -> list[WatchHistoryEntry]:
        lim = max(1, int(limit))
        with self._lock:
            cached = self._history_cache
            if cached is not None and (self._history_cache_complete or lim <= self._history_cache_limit):
                return list(cached[:lim])
            fetch_lim = max(lim, _HISTORY_CACHE_MIN_FETCH)
            rows = self._run_locked(
                lambda conn: _query_all(
                    conn,
                    "SELECT * FROM watch_history ORDER BY updated_at DESC LIMIT ?",
                    (fetch_lim,),
                )
            )
            entries = tuple(WatchHistoryEntry(**dict(r)) for r in rows)
            self._history_cache = entries
            self._history_cache_limit = fetch_lim
            self._history_cache_complete = len(entries) < fetch_lim
            return list(entries[:lim])

    def delete_history(self, item_key: str) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(conn, "DELETE FROM watch_history WHERE item_key = ?", (item_key,))

        with self._lock:
            try:
                self._run_locked(_op)
            finally:
                self._invalidate_history_cache_locked()
        self._invalidate_peer_caches(history=True)

    def clear_all_history(self) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(conn, "DELETE FROM watch_history")

        with self._lock:
            try:
                self._run_locked(_op)
            finally:
                self._invalidate_history_cache_locked()
        self._invalidate_peer_caches(history=True)

    def get_series_prefs(self, item_key: str = "_global_") -> dict[str, object]:
        key = str(item_key or "_global_").strip() or "_global_"

        def _op(conn: sqlite3.Connection) -> tuple[sqlite3.Row | None, sqlite3.Row | None]:
            row = _query_one(conn, "SELECT * FROM series_prefs WHERE item_key = ?", (key,))
            glob = _query_one(conn, "SELECT * FROM series_prefs WHERE item_key = '_global_'")
            return row, glob

        row, glob = self._run_locked(_op)
        base = row if row is not None else glob
        if base is None:
            return {
                "skip_intro_sec": 0,
                "skip_outro_sec": 0,
                "playback_rate": 1.0,
                "aspect_mode": "fit",
                "volume": 85,
                "muted": False,
            }
        vol_src = glob if glob is not None else base
        return {
            "skip_intro_sec": max(0, int(base["skip_intro_sec"] or 0)),
            "skip_outro_sec": max(0, int(base["skip_outro_sec"] or 0)),
            "playback_rate": float(base["playback_rate"] or 1.0),
            "aspect_mode": str(base["aspect_mode"] or "fit"),
            "volume": max(0, min(100, int(vol_src["volume"] if vol_src["volume"] is not None else 85))),
            "muted": bool(vol_src["muted"] or 0),
        }

    def save_series_prefs(
        self,
        item_key: str = "_global_",
        *,
        skip_intro_sec: int | None = None,
        skip_outro_sec: int | None = None,
        playback_rate: float | None = None,
        aspect_mode: str | None = None,
        volume: int | None = None,
        muted: bool | None = None,
    ) -> dict[str, object]:
        key = str(item_key or "_global_").strip() or "_global_"
        with self._lock:
            cur = self.get_series_prefs(key)
            intro = max(0, min(600, int(cur["skip_intro_sec"] if skip_intro_sec is None else skip_intro_sec)))
            outro = max(0, min(600, int(cur["skip_outro_sec"] if skip_outro_sec is None else skip_outro_sec)))
            rate = max(0.5, min(3.0, float(cur["playback_rate"] if playback_rate is None else playback_rate)))
            aspect = str(cur["aspect_mode"] if aspect_mode is None else aspect_mode)
            if aspect not in ("fit", "fill", "16:9", "4:3"):
                aspect = "fit"
            vol = max(0, min(100, int(cur["volume"] if volume is None else volume)))
            is_muted = bool(cur["muted"] if muted is None else muted)
            now = time.time()

            def _op(conn: sqlite3.Connection) -> None:
                with conn:
                    _exec(
                        conn,
                        """
                        INSERT INTO series_prefs (item_key, skip_intro_sec, skip_outro_sec, playback_rate, aspect_mode, volume, muted, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(item_key) DO UPDATE SET
                            skip_intro_sec=excluded.skip_intro_sec,
                            skip_outro_sec=excluded.skip_outro_sec,
                            playback_rate=excluded.playback_rate,
                            aspect_mode=excluded.aspect_mode,
                            volume=excluded.volume,
                            muted=excluded.muted,
                            updated_at=excluded.updated_at
                        """,
                        (key, intro, outro, rate, aspect, vol, 1 if is_muted else 0, now),
                    )

            self._run_locked(_op)
        return {
            "skip_intro_sec": intro,
            "skip_outro_sec": outro,
            "playback_rate": rate,
            "aspect_mode": aspect,
            "volume": vol,
            "muted": is_muted,
        }

    def record_search(self, keyword: str) -> None:
        from .search_history_store import should_record_query

        kw = str(keyword or "").strip()[:48]
        if len(kw) < 2 or not should_record_query(kw):
            return

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                row = _query_one(conn, "SELECT MAX(updated_at) FROM search_history")
                prev = float(row[0] or 0.0) if row else 0.0
                now = max(time.time(), prev + 1e-4)
                _exec(
                    conn,
                    "INSERT INTO search_history (keyword, updated_at) VALUES (?, ?) "
                    "ON CONFLICT(keyword) DO UPDATE SET updated_at=excluded.updated_at",
                    (kw, now),
                )
                _exec(
                    conn,
                    "DELETE FROM search_history WHERE keyword NOT IN "
                    "(SELECT keyword FROM search_history ORDER BY updated_at DESC LIMIT 12)",
                )

        self._run_locked(_op)

    def list_recent_searches(self, limit: int = 8) -> list[str]:
        lim = max(1, int(limit))
        rows = self._run_locked(
            lambda conn: _query_all(
                conn,
                "SELECT keyword FROM search_history ORDER BY updated_at DESC LIMIT ?",
                (lim,),
            )
        )
        return [str(r["keyword"]) for r in rows]

    def delete_recent_search(self, keyword: str) -> None:
        kw = str(keyword or "").strip()[:48]
        if not kw:
            return

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(conn, "DELETE FROM search_history WHERE keyword = ?", (kw,))

        self._run_locked(_op)

    def clear_search_history(self) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(conn, "DELETE FROM search_history")

        self._run_locked(_op)

    def _put_meta_mem_locked(self, key: str, value: dict | None) -> None:
        self._meta_cache[key] = value
        self._meta_cache.move_to_end(key)
        while len(self._meta_cache) > _MAX_META_CACHE_ENTRIES:
            self._meta_cache.popitem(last=False)

    def get_cached_metadata(self, title_key: str, *, max_age_sec: float = 7 * 86400.0) -> dict | None:
        key = str(title_key or "").strip().casefold()
        if not key:
            return None
        with self._lock:
            if key in self._meta_cache:
                cached = self._meta_cache[key]
                self._meta_cache.move_to_end(key)
                if cached is None:
                    return None
                if time.time() - float(cached.get("updated_at") or 0.0) > max_age_sec:
                    return None
                return dict(cached)
            row = self._run_locked(
                lambda conn: _query_one(conn, "SELECT * FROM metadata_cache WHERE title_key = ?", (key,))
            )
            if row is None:
                self._put_meta_mem_locked(key, None)
                return None
            record = dict(row)
            self._put_meta_mem_locked(key, record)
        if time.time() - float(record.get("updated_at") or 0.0) > max_age_sec:
            return None
        return dict(record)

    def save_cached_metadata(
        self,
        title_key: str,
        *,
        rating: str = "",
        poster_url: str = "",
        summary: str = "",
        director: str = "",
        actor: str = "",
    ) -> None:
        key = str(title_key or "").strip().casefold()
        if not key:
            return
        now = time.time()
        r_val = str(rating or "")[:16]
        p_val = str(poster_url or "")[:512]
        s_val = str(summary or "")[:512]
        d_val = str(director or "")[:128]
        a_val = str(actor or "")[:256]
        record = {
            "title_key": key,
            "rating": r_val,
            "poster_url": p_val,
            "summary": s_val,
            "director": d_val,
            "actor": a_val,
            "updated_at": now,
        }
        with self._lock:
            def _op(conn: sqlite3.Connection) -> None:
                with conn:
                    _exec(
                        conn,
                        """
                        INSERT INTO metadata_cache (title_key, rating, poster_url, summary, director, actor, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(title_key) DO UPDATE SET
                            rating=excluded.rating,
                            poster_url=excluded.poster_url,
                            summary=excluded.summary,
                            director=excluded.director,
                            actor=excluded.actor,
                            updated_at=excluded.updated_at
                        """,
                        (key, r_val, p_val, s_val, d_val, a_val, now),
                    )

            self._run_locked(_op)
            self._put_meta_mem_locked(key, record)

    def put_cached_metadata(
        self,
        title_key: str | CachedCinemaMetadata | dict,
        data: CachedCinemaMetadata | dict | None = None,
        *,
        rating: str = "",
        poster_url: str = "",
        summary: str = "",
        director: str = "",
        actor: str = "",
    ) -> None:
        """Persist metadata to SQLite and update the O(1) in-memory metadata cache."""
        if isinstance(title_key, CachedCinemaMetadata):
            self.save_cached_metadata(
                title_key.title_key,
                rating=title_key.rating,
                poster_url=title_key.poster_url,
                summary=title_key.summary,
                director=title_key.director,
                actor=title_key.actor,
            )
            return
        if isinstance(title_key, dict):
            self.save_cached_metadata(
                str(title_key.get("title_key") or ""),
                rating=str(title_key.get("rating") or ""),
                poster_url=str(title_key.get("poster_url") or ""),
                summary=str(title_key.get("summary") or ""),
                director=str(title_key.get("director") or ""),
                actor=str(title_key.get("actor") or ""),
            )
            return
        if isinstance(data, CachedCinemaMetadata):
            self.save_cached_metadata(
                str(title_key or data.title_key),
                rating=data.rating,
                poster_url=data.poster_url,
                summary=data.summary,
                director=data.director,
                actor=data.actor,
            )
            return
        if isinstance(data, dict):
            self.save_cached_metadata(
                str(title_key or data.get("title_key") or ""),
                rating=str(data.get("rating") if data.get("rating") is not None else rating),
                poster_url=str(data.get("poster_url") if data.get("poster_url") is not None else poster_url),
                summary=str(data.get("summary") if data.get("summary") is not None else summary),
                director=str(data.get("director") if data.get("director") is not None else director),
                actor=str(data.get("actor") if data.get("actor") is not None else actor),
            )
            return
        self.save_cached_metadata(
            title_key,
            rating=rating,
            poster_url=poster_url,
            summary=summary,
            director=director,
            actor=actor,
        )

    def close(self) -> None:
        """Flush SQLite WAL and close the persistent connection deterministically."""
        with self._lock:
            self._invalidate_all_caches_locked()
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

    def is_in_watchlist(self, item_key: str) -> bool:
        with self._lock:
            if self._watchlist_keys_cache is not None:
                return item_key in self._watchlist_keys_cache
        row = self._run_locked(
            lambda conn: _query_one(conn, "SELECT 1 FROM watchlist WHERE item_key = ?", (item_key,))
        )
        return row is not None

    def toggle_watchlist(self, item: CinemaItem) -> bool:
        """Toggle watchlist membership. Returns True if now in watchlist, False if removed."""
        now = time.time()

        def _op(conn: sqlite3.Connection) -> bool:
            with conn:
                cur = conn.execute("DELETE FROM watchlist WHERE item_key = ?", (item.key,))
                try:
                    deleted = int(cur.rowcount or 0)
                finally:
                    cur.close()
                if deleted > 0:
                    return False
                _exec(
                    conn,
                    """
                    INSERT INTO watchlist (
                        item_key, title, poster_url, source_id, vod_id, detail_url,
                        category, year, last_remarks, latest_remarks, has_update, added_at, checked_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                    ON CONFLICT(item_key) DO UPDATE SET
                        title=excluded.title,
                        poster_url=excluded.poster_url,
                        source_id=excluded.source_id,
                        vod_id=excluded.vod_id,
                        detail_url=excluded.detail_url,
                        category=excluded.category,
                        year=excluded.year,
                        last_remarks=excluded.last_remarks,
                        latest_remarks=excluded.latest_remarks,
                        added_at=excluded.added_at,
                        checked_at=excluded.checked_at
                    """,
                    (
                        item.key,
                        item.title,
                        item.poster_url,
                        item.source_id,
                        item.vod_id,
                        item.detail_url,
                        item.category,
                        item.year,
                        item.remarks,
                        item.remarks,
                        now,
                        now,
                    ),
                )
                return True

        with self._lock:
            try:
                added = self._run_locked(_op)
            finally:
                self._invalidate_watchlist_cache_locked()
        self._invalidate_peer_caches(watchlist=True)
        return added

    def list_watchlist(self) -> list[WatchlistEntry]:
        with self._lock:
            cached = self._watchlist_cache
            if cached is not None:
                return list(cached)
            rows = self._run_locked(
                lambda conn: _query_all(
                    conn,
                    "SELECT * FROM watchlist ORDER BY has_update DESC, added_at DESC",
                )
            )
            out: list[WatchlistEntry] = []
            updates = 0
            for r in rows:
                d = dict(r)
                has_upd = bool(d.get("has_update"))
                d["has_update"] = has_upd
                if has_upd:
                    updates += 1
                out.append(WatchlistEntry(**d))
            entries = tuple(out)
            self._watchlist_cache = entries
            self._watchlist_keys_cache = frozenset(e.item_key for e in entries)
            self._updates_count_cache = updates
            return list(entries)

    def mark_update(self, item_key: str, latest_remarks: str) -> bool:
        now = time.time()

        def _op(conn: sqlite3.Connection) -> bool:
            with conn:
                row = _query_one(conn, "SELECT last_remarks FROM watchlist WHERE item_key = ?", (item_key,))
                if row is None:
                    return False
                prev = str(row["last_remarks"] or "").strip()
                nxt = str(latest_remarks or "").strip()
                changed = bool(nxt and nxt != prev)
                _exec(
                    conn,
                    "UPDATE watchlist SET latest_remarks = ?, has_update = ?, checked_at = ? WHERE item_key = ?",
                    (nxt or prev, 1 if changed else 0, now, item_key),
                )
                return changed

        with self._lock:
            try:
                changed = self._run_locked(_op)
            finally:
                self._invalidate_watchlist_cache_locked()
        self._invalidate_peer_caches(watchlist=True)
        return changed

    def clear_update_flag(self, item_key: str) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(
                    conn,
                    "UPDATE watchlist SET last_remarks = latest_remarks, has_update = 0 WHERE item_key = ?",
                    (item_key,),
                )

        with self._lock:
            try:
                self._run_locked(_op)
            finally:
                self._invalidate_watchlist_cache_locked()
        self._invalidate_peer_caches(watchlist=True)

    def count_updates(self) -> int:
        with self._lock:
            if self._updates_count_cache is not None:
                return self._updates_count_cache
            if self._watchlist_cache is not None:
                cnt = sum(1 for e in self._watchlist_cache if e.has_update)
                self._updates_count_cache = cnt
                return cnt
            row = self._run_locked(
                lambda conn: _query_one(conn, "SELECT COUNT(*) AS n FROM watchlist WHERE has_update = 1")
            )
            cnt = int(row["n"]) if row else 0
            self._updates_count_cache = cnt
            return cnt
