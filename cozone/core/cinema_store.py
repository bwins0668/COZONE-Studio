"""Login-free local SQLite persistence for Cinema watch history (resume) & watchlist."""
from __future__ import annotations

import atexit
from collections import OrderedDict
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Callable, TypeVar
import weakref

from . import sqlite_base as _sqlite_base
from .cinema_curated import _fast_normalize_title, strip_season_suffix
from .cinema_models import CinemaItem, extract_year, make_item_key, normalize_cinema_title
from .settings import app_dir

_log = logging.getLogger("cozone.cinema_store")

CINEMA_DB_FILENAME = "cinema_state.db"
SQLITE_BUSY_TIMEOUT_MS = _sqlite_base.DEFAULT_BUSY_TIMEOUT_MS
_LOCK_RETRY_TIMEOUT_SEC = _sqlite_base.DEFAULT_LOCK_RETRY_TIMEOUT_SEC
_MAX_META_CACHE_ENTRIES = 4096
MAX_METADATA_CACHE_ROWS = 8192
_HISTORY_CACHE_MIN_FETCH = 128
_DEFAULT_WRITE_COALESCE_DELAY_SEC = 0.015

_UPSERT_WATCH_HISTORY_SQL = """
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
"""

_T = TypeVar("_T")

_STORES_LOCK = threading.Lock()
_LIVE_CINEMA_STORES: weakref.WeakSet[CinemaStore] = weakref.WeakSet()

_SQLITE_MAGIC = _sqlite_base.SQLITE_MAGIC
_db_init_lock = _sqlite_base.get_db_init_lock
_is_locked_sqlite_error = _sqlite_base.is_locked_sqlite_error
_is_corrupt_sqlite_error = _sqlite_base.is_corrupt_sqlite_error
_exec = _sqlite_base.exec_sql
_query_one = _sqlite_base.query_one
_query_all = _sqlite_base.query_all
_has_invalid_sqlite_header = _sqlite_base.has_invalid_sqlite_header
_abort_corrupt_conn = _sqlite_base.abort_corrupt_conn
_close_healthy_conn = _sqlite_base.close_healthy_conn


def _close_all_cinema_stores() -> None:
    with _STORES_LOCK:
        stores = list(_LIVE_CINEMA_STORES)
    for st in stores:
        try:
            st.close()
        except Exception:
            pass


def detach_live_cinema_stores_for_path(target_path: Path | str | None = None) -> int:
    """Detach live CinemaStore connections matching ``target_path`` (or all) for safe hot DB replacement."""
    target_key = _sqlite_base.norm_db_path_key(target_path) if target_path is not None else None
    with _STORES_LOCK:
        stores = list(_LIVE_CINEMA_STORES)
    detached = 0
    for st in stores:
        if target_key is not None and st._db_key != target_key:
            continue
        try:
            if st.detach_for_hot_replace():
                detached += 1
        except Exception:
            pass
    return detached


atexit.register(_close_all_cinema_stores)


def _retry_locked_op(conn: sqlite3.Connection, fn: Callable[[sqlite3.Connection], _T]) -> _T:
    return _sqlite_base.retry_locked_op(conn, fn, timeout_sec=_LOCK_RETRY_TIMEOUT_SEC)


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

    def __init__(
        self,
        base_dir: Path | str | None = None,
        *,
        db_path: Path | str | None = None,
        write_coalesce_delay_sec: float = _DEFAULT_WRITE_COALESCE_DELAY_SEC,
    ):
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
        self._meta_gen: int = 0
        self._meta_ratings_snapshot: dict[str, tuple[str, float]] = {}
        self._history_cache: tuple[WatchHistoryEntry, ...] | None = None
        self._history_cache_limit: int = 0
        self._history_cache_complete: bool = False
        self._history_by_key: dict[str, WatchHistoryEntry] = {}
        self._history_by_src_vod: dict[tuple[str, str], WatchHistoryEntry] = {}
        self._history_by_base: dict[str, list[tuple[str, WatchHistoryEntry]]] = {}
        self._history_gen: int = 0
        self._watchlist_cache: tuple[WatchlistEntry, ...] | None = None
        self._watchlist_keys_cache: frozenset[str] | None = None
        self._updates_count_cache: int | None = None
        self._watchlist_gen: int = 0
        self._series_prefs_cache: dict[str, dict[str, object]] = {}
        self._series_prefs_gen: int = 0
        # Coalesced single-thread background write queue for non-blocking watch-progress updates
        self._write_cond = threading.Condition(threading.Lock())
        self._pending_writes: OrderedDict[tuple[str, ...], tuple[int, tuple[Any, ...]]] = OrderedDict()
        self._pending_by_item_key: dict[str, tuple[str, ...]] = {}
        self._write_enqueued_seq: int = 0
        self._write_flushed_seq: int = 0
        self._writer_in_flight: bool = False
        self._flush_requested: bool = False
        self._writer_stop: bool = False
        self._writer_thread: threading.Thread | None = None
        self._write_coalesce_delay_sec: float = max(0.0, float(write_coalesce_delay_sec))
        self._writer_coalesced_count: int = 0
        self._writer_committed_batches: int = 0
        self._writer_committed_rows: int = 0
        with _STORES_LOCK:
            _LIVE_CINEMA_STORES.add(self)
        self._ensure_schema()

    def _invalidate_history_cache_locked(self) -> None:
        self._history_cache = None
        self._history_cache_limit = 0
        self._history_cache_complete = False
        self._history_by_key = {}
        self._history_by_src_vod = {}
        self._history_by_base = {}
        self._history_gen += 1

    def _invalidate_watchlist_cache_locked(self) -> None:
        self._watchlist_cache = None
        self._watchlist_keys_cache = None
        self._updates_count_cache = None
        self._watchlist_gen += 1

    def _invalidate_series_prefs_cache_locked(self) -> None:
        self._series_prefs_cache.clear()
        self._series_prefs_gen += 1

    def _invalidate_all_caches_locked(self) -> None:
        self._invalidate_history_cache_locked()
        self._invalidate_watchlist_cache_locked()
        self._invalidate_series_prefs_cache_locked()
        self._meta_cache.clear()
        self._meta_gen += 1
        self._meta_ratings_snapshot = {}

    def _invalidate_peer_caches(
        self,
        *,
        history: bool = False,
        watchlist: bool = False,
        series_prefs: bool = False,
    ) -> None:
        with _STORES_LOCK:
            peers = [st for st in _LIVE_CINEMA_STORES if st is not self and st._db_key == self._db_key]
        for peer in peers:
            with peer._lock:
                if history:
                    peer._invalidate_history_cache_locked()
                if watchlist:
                    peer._invalidate_watchlist_cache_locked()
                if series_prefs:
                    peer._invalidate_series_prefs_cache_locked()

    def _open_raw_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _configure_and_create_schema(conn: sqlite3.Connection) -> None:
        _sqlite_base.configure_sqlite_pragmas(
            conn,
            busy_timeout_ms=SQLITE_BUSY_TIMEOUT_MS,
            retry_timeout_sec=_LOCK_RETRY_TIMEOUT_SEC,
            subsystem="cinema",
        )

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
                    "CREATE INDEX IF NOT EXISTS idx_watch_history_updated_at ON watch_history(updated_at DESC)",
                )
                _exec(
                    c,
                    "CREATE INDEX IF NOT EXISTS idx_watch_history_src_vod ON watch_history(source_id, vod_id, updated_at DESC)",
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
                    "CREATE INDEX IF NOT EXISTS idx_watchlist_order ON watchlist(has_update DESC, added_at DESC)",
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
                _exec(
                    c,
                    "CREATE INDEX IF NOT EXISTS idx_metadata_cache_updated ON metadata_cache(updated_at DESC)",
                )

        _retry_locked_op(conn, _create_tables)

    def _quarantine_and_log_locked(self, exc: BaseException) -> Path | None:
        self._invalidate_all_caches_locked()
        quarantined = _sqlite_base.quarantine_corrupt_db(self.db_path, style="bak")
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
                    self._load_meta_ratings_snapshot_locked(conn)
                    self._load_history_cache_locked(conn)
                    self._conn = conn
                    self._closed = False
                    _sqlite_base.register_store_conn(conn, "cinema", lock=self._lock)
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

    def _reset_conn_locked(self) -> None:
        _sqlite_base.unregister_store_conn(self._conn)
        self._conn = None

    def _run_locked(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        return _sqlite_base.run_with_lock_retry(
            self._lock,
            self._ensure_conn_locked,
            fn,
            is_closed=lambda: self._closed,
            reset_conn=self._reset_conn_locked,
            heal_corrupt=self._heal_corrupt_locked,
            timeout_sec=_LOCK_RETRY_TIMEOUT_SEC,
        )

    def _connect(self) -> sqlite3.Connection:
        with self._lock:
            return self._ensure_conn_locked()

    def _ensure_schema(self) -> None:
        with self._lock:
            self._ensure_conn_locked()

    @staticmethod
    def _index_meta_rating_entry(
        target: dict[str, tuple[str, float]],
        exact_keys: set[str],
        title_key: str,
        rating: str,
        updated_at: float,
    ) -> None:
        raw = str(title_key or "").strip()
        r = str(rating or "").strip()
        if not raw or not r:
            return
        val = (r, float(updated_at or 0.0))
        cf = raw.casefold()
        norm = _fast_normalize_title(raw)
        for ek in (raw, cf, norm):
            if ek:
                target[ek] = val
                exact_keys.add(ek)
        base_raw = strip_season_suffix(raw)
        base_norm = _fast_normalize_title(base_raw) if (base_raw and base_raw != raw) else ""
        base_from_norm = strip_season_suffix(norm) if norm else ""
        for bk in (base_raw, base_raw.casefold() if base_raw else "", base_norm, base_from_norm):
            if len(bk) >= 2 and bk not in exact_keys:
                target.setdefault(bk, val)

    def _load_meta_ratings_snapshot_locked(self, conn: sqlite3.Connection) -> None:
        rows = _retry_locked_op(
            conn,
            lambda c: _query_all(
                c,
                "SELECT title_key, rating, updated_at FROM metadata_cache WHERE rating != ''",
            ),
        )
        snap: dict[str, tuple[str, float]] = {}
        exact: set[str] = set()
        for row in rows:
            self._index_meta_rating_entry(
                snap,
                exact,
                str(row["title_key"] or ""),
                str(row["rating"] or ""),
                float(row["updated_at"] or 0.0),
            )
        self._meta_ratings_snapshot = snap

    def _set_history_cache_locked(
        self,
        entries: tuple[WatchHistoryEntry, ...],
        *,
        complete: bool,
        limit: int,
    ) -> None:
        by_key: dict[str, WatchHistoryEntry] = {}
        by_src_vod: dict[tuple[str, str], WatchHistoryEntry] = {}
        by_base: dict[str, list[tuple[str, WatchHistoryEntry]]] = {}
        for entry in entries:
            ek = str(entry.item_key or "").strip()
            if ek:
                by_key[ek] = entry
            src_s = str(entry.source_id or "").strip()
            vid_s = str(entry.vod_id or "").strip()
            if src_s and vid_s and (src_s, vid_s) not in by_src_vod:
                by_src_vod[(src_s, vid_s)] = entry
            e_parts = ek.split("|", 1) if ek else [""]
            e_base = e_parts[0].strip().lower() if e_parts else ""
            e_year = (extract_year(e_parts[1]) if len(e_parts) == 2 else "") or extract_year(entry.title)
            bases: list[str] = []
            if e_base:
                bases.append(e_base)
            if entry.title:
                t_key = make_item_key(entry.title, "")
                t_base = t_key.split("|", 1)[0].strip().lower() or normalize_cinema_title(entry.title)
                if t_base and t_base not in bases:
                    bases.append(t_base)
            for b in bases:
                by_base.setdefault(b, []).append((e_year, entry))
        self._history_cache = entries
        self._history_cache_limit = limit
        self._history_cache_complete = complete
        self._history_by_key = by_key
        self._history_by_src_vod = by_src_vod
        self._history_by_base = by_base

    def _load_history_cache_locked(self, conn: sqlite3.Connection) -> tuple[WatchHistoryEntry, ...]:
        rows = _retry_locked_op(
            conn,
            lambda c: _query_all(
                c,
                "SELECT * FROM watch_history ORDER BY updated_at DESC",
            ),
        )
        entries = tuple(WatchHistoryEntry(**dict(r)) for r in rows)
        self._set_history_cache_locked(entries, complete=True, limit=len(entries))
        return entries

    def _apply_progress_batch_to_cache_locked(self, batch: list[tuple[Any, ...]]) -> None:
        if self._history_cache is None or not self._history_cache_complete:
            self._invalidate_history_cache_locked()
            return
        merged = dict(self._history_by_key)
        for params in batch:
            k = str(params[0])
            prev = merged.get(k)
            poster = str(params[2] or "")
            if not poster and prev is not None:
                poster = prev.poster_url
            merged[k] = WatchHistoryEntry(
                item_key=k,
                title=str(params[1]),
                poster_url=poster,
                source_id=str(params[3]),
                vod_id=str(params[4]),
                detail_url=str(params[5]),
                route_name=str(params[6]),
                episode_index=int(params[7]),
                episode_name=str(params[8]),
                episode_url=str(params[9]),
                position_ms=int(params[10]),
                duration_ms=int(params[11]),
                updated_at=float(params[12]),
            )
        ordered = tuple(sorted(merged.values(), key=lambda e: e.updated_at, reverse=True))
        self._history_gen += 1
        self._set_history_cache_locked(ordered, complete=True, limit=len(ordered))

    @staticmethod
    def _normalize_progress_payload(
        item: CinemaItem | None = None,
        *,
        item_key: str = "",
        title: str = "",
        poster_url: str = "",
        source_id: str = "",
        vod_id: str = "",
        detail_url: str = "",
        route_name: str = "",
        episode_index: int = 0,
        episode_name: str = "",
        episode_url: str = "",
        position_ms: int = 0,
        duration_ms: int = 0,
    ) -> tuple[tuple[str, ...], str, tuple[Any, ...]]:
        if item is not None:
            k = str(item_key or item.key or "").strip()
            t = str(title or item.title or "").strip()
            poster = str(poster_url or item.poster_url or "")
            src = str(source_id or item.source_id or "").strip()
            vid = str(vod_id or item.vod_id or "").strip()
            durl = str(detail_url or item.detail_url or "")
        else:
            src = str(source_id or "").strip()
            vid = str(vod_id or "").strip()
            t = str(title or "").strip()
            k = str(item_key or "").strip()
            poster = str(poster_url or "")
            durl = str(detail_url or "")
        if not k:
            if t:
                k = make_item_key(t, "", f"{src}:{vid}" if (src or vid) else "")
            elif src or vid:
                k = f"{src}:{vid}"
        if not k:
            raise ValueError("save_progress requires item, item_key, title, or (source_id, vod_id)")
        if not t:
            t = k
        coalesce_key: tuple[str, ...] = ("sv", src, vid) if (src and vid) else ("key", k)
        now = time.time()
        params = (
            k,
            t,
            poster,
            src,
            vid,
            durl,
            str(route_name or ""),
            max(0, int(episode_index)),
            str(episode_name or ""),
            str(episode_url or ""),
            max(0, int(position_ms)),
            max(0, int(duration_ms)),
            now,
        )
        return coalesce_key, k, params

    def _commit_progress_batch(self, batch: list[tuple[Any, ...]]) -> None:
        if not batch:
            return

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                if len(batch) == 1:
                    _exec(conn, _UPSERT_WATCH_HISTORY_SQL, batch[0])
                else:
                    cur = conn.executemany(_UPSERT_WATCH_HISTORY_SQL, batch)
                    try:
                        cur.fetchall()
                    finally:
                        cur.close()

        committed = False
        try:
            self._run_locked(_op)
            committed = True
        finally:
            with self._lock:
                if committed and not self._closed:
                    self._apply_progress_batch_to_cache_locked(batch)
                else:
                    self._invalidate_history_cache_locked()
        self._invalidate_peer_caches(history=True)

    def _cancel_pending_writes(
        self,
        *,
        item_key: str | None = None,
        coalesce_key: tuple[str, ...] | None = None,
        clear_all: bool = False,
    ) -> None:
        """Drop superseded queued async writes and wait for any active in-flight batch to finish."""
        with self._write_cond:
            if clear_all:
                self._pending_writes.clear()
                self._pending_by_item_key.clear()
            else:
                if coalesce_key is not None:
                    old = self._pending_writes.pop(coalesce_key, None)
                    if old is not None:
                        old_ik = str(old[1][0])
                        if self._pending_by_item_key.get(old_ik) == coalesce_key:
                            self._pending_by_item_key.pop(old_ik, None)
                if item_key:
                    ck = self._pending_by_item_key.pop(item_key, None)
                    if ck is not None:
                        self._pending_writes.pop(ck, None)
            if not self._pending_writes and not self._writer_in_flight:
                if self._write_flushed_seq < self._write_enqueued_seq:
                    self._write_flushed_seq = self._write_enqueued_seq
                self._write_cond.notify_all()
                return
            # Wait briefly if the background writer is actively committing a batch so an older
            # in-flight batch cannot overwrite this newer synchronous write/delete.
            deadline = time.monotonic() + _LOCK_RETRY_TIMEOUT_SEC
            while self._writer_in_flight:
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    break
                self._write_cond.wait(timeout=rem)

    def _writer_loop(self) -> None:
        me = threading.current_thread()
        try:
            while True:
                batch: list[tuple[Any, ...]] = []
                batch_max_seq = 0
                with self._write_cond:
                    while not self._pending_writes and not self._writer_stop:
                        self._write_cond.wait()
                    if not self._pending_writes and self._writer_stop:
                        if self._writer_thread is me:
                            self._writer_thread = None
                        return
                    delay = self._write_coalesce_delay_sec
                    if delay > 0.0 and not self._writer_stop and not self._flush_requested:
                        deadline = time.monotonic() + delay
                        while not self._writer_stop and not self._flush_requested:
                            rem = deadline - time.monotonic()
                            if rem <= 0.0:
                                break
                            self._write_cond.wait(timeout=rem)
                    if not self._pending_writes:
                        if self._writer_stop:
                            if self._writer_thread is me:
                                self._writer_thread = None
                            return
                        continue
                    for seq, params in self._pending_writes.values():
                        batch.append(params)
                        if seq > batch_max_seq:
                            batch_max_seq = seq
                    self._pending_writes.clear()
                    self._pending_by_item_key.clear()
                    self._writer_in_flight = True

                try:
                    self._commit_progress_batch(batch)
                except Exception as exc:  # noqa: BLE001
                    _log.warning("后台写入观影进度失败（%d 条）：%s", len(batch), exc)
                finally:
                    with self._write_cond:
                        self._writer_in_flight = False
                        if batch_max_seq > self._write_flushed_seq:
                            self._write_flushed_seq = batch_max_seq
                        self._writer_committed_batches += 1
                        self._writer_committed_rows += len(batch)
                        if not self._pending_writes:
                            self._flush_requested = False
                        self._write_cond.notify_all()
        finally:
            with self._write_cond:
                if self._writer_thread is me:
                    self._writer_thread = None
                self._write_cond.notify_all()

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
        coalesce_key, item_key, params = self._normalize_progress_payload(
            item,
            route_name=route_name,
            episode_index=episode_index,
            episode_name=episode_name,
            episode_url=episode_url,
            position_ms=position_ms,
            duration_ms=duration_ms,
        )
        if self._pending_writes or self._writer_in_flight:
            self._cancel_pending_writes(item_key=item_key, coalesce_key=coalesce_key)
        self._commit_progress_batch([params])

    def save_progress(
        self,
        item: CinemaItem | None = None,
        *,
        item_key: str = "",
        title: str = "",
        poster_url: str = "",
        source_id: str = "",
        vod_id: str = "",
        detail_url: str = "",
        route_name: str = "",
        episode_index: int = 0,
        episode_name: str = "",
        episode_url: str = "",
        position_ms: int = 0,
        duration_ms: int = 0,
    ) -> None:
        """Immediate synchronous watch-progress persistence (accepts CinemaItem or direct fields)."""
        coalesce_key, k, params = self._normalize_progress_payload(
            item,
            item_key=item_key,
            title=title,
            poster_url=poster_url,
            source_id=source_id,
            vod_id=vod_id,
            detail_url=detail_url,
            route_name=route_name,
            episode_index=episode_index,
            episode_name=episode_name,
            episode_url=episode_url,
            position_ms=position_ms,
            duration_ms=duration_ms,
        )
        if self._pending_writes or self._writer_in_flight:
            self._cancel_pending_writes(item_key=k, coalesce_key=coalesce_key)
        self._commit_progress_batch([params])

    def save_progress_async(
        self,
        item: CinemaItem | None = None,
        *,
        item_key: str = "",
        title: str = "",
        poster_url: str = "",
        source_id: str = "",
        vod_id: str = "",
        detail_url: str = "",
        route_name: str = "",
        episode_index: int = 0,
        episode_name: str = "",
        episode_url: str = "",
        position_ms: int = 0,
        duration_ms: int = 0,
    ) -> None:
        """Enqueue a watch-progress update onto the coalesced single-thread background writer.

        Never touches SQLite or blocks the calling Qt UI thread. Rapid updates sharing the same
        ``(source_id, vod_id)`` (or ``item_key`` when source/vod IDs are empty) coalesce in O(1)
        so only the latest progress snapshot is written to SQLite.
        """
        coalesce_key, k, params = self._normalize_progress_payload(
            item,
            item_key=item_key,
            title=title,
            poster_url=poster_url,
            source_id=source_id,
            vod_id=vod_id,
            detail_url=detail_url,
            route_name=route_name,
            episode_index=episode_index,
            episode_name=episode_name,
            episode_url=episode_url,
            position_ms=position_ms,
            duration_ms=duration_ms,
        )
        with self._write_cond:
            self._write_enqueued_seq += 1
            seq = self._write_enqueued_seq

            # Preserve non-empty poster across in-memory coalescing, matching SQLite ON CONFLICT semantics
            prev_entry = self._pending_writes.get(coalesce_key)
            if prev_entry is not None:
                self._writer_coalesced_count += 1
                prev_params = prev_entry[1]
                if not params[2] and prev_params[2]:
                    params = (*params[:2], prev_params[2], *params[3:])
                old_ik = str(prev_params[0])
                if old_ik != k and self._pending_by_item_key.get(old_ik) == coalesce_key:
                    self._pending_by_item_key.pop(old_ik, None)

            # If the same item_key was queued under another coalesce key (e.g. route switch), supersede it
            prev_ck = self._pending_by_item_key.get(k)
            if prev_ck is not None and prev_ck != coalesce_key:
                superseded = self._pending_writes.pop(prev_ck, None)
                if superseded is not None:
                    self._writer_coalesced_count += 1
                    if not params[2] and superseded[1][2]:
                        params = (*params[:2], superseded[1][2], *params[3:])

            self._pending_writes[coalesce_key] = (seq, params)
            self._pending_writes.move_to_end(coalesce_key)
            self._pending_by_item_key[k] = coalesce_key

            self._writer_stop = False
            if self._writer_thread is None or not self._writer_thread.is_alive():
                t = threading.Thread(
                    target=self._writer_loop,
                    name="cozone-cinema-writer",
                    daemon=True,
                )
                self._writer_thread = t
                t.start()
            self._write_cond.notify_all()

    record_progress_async = save_progress_async

    def flush_pending_writes(self, timeout: float = 5.0) -> bool:
        """Wait until all currently queued async watch-progress writes are persisted to SQLite."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        leftover: list[tuple[Any, ...]] = []
        leftover_seq = 0
        with self._write_cond:
            target_seq = self._write_enqueued_seq
            if self._write_flushed_seq >= target_seq and not self._pending_writes and not self._writer_in_flight:
                return True
            self._flush_requested = True
            self._write_cond.notify_all()
            while self._write_flushed_seq < target_seq and (bool(self._pending_writes) or self._writer_in_flight):
                t = self._writer_thread
                if t is None or not t.is_alive():
                    break
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    return False
                self._write_cond.wait(timeout=rem)
            if self._write_flushed_seq >= target_seq:
                return True
            if self._pending_writes and (self._writer_thread is None or not self._writer_thread.is_alive()):
                for seq, params in self._pending_writes.values():
                    leftover.append(params)
                    if seq > leftover_seq:
                        leftover_seq = seq
                self._pending_writes.clear()
                self._pending_by_item_key.clear()
                self._flush_requested = False
            else:
                return not self._pending_writes and not self._writer_in_flight

        if leftover:
            self._commit_progress_batch(leftover)
            with self._write_cond:
                if leftover_seq > self._write_flushed_seq:
                    self._write_flushed_seq = leftover_seq
                self._writer_committed_batches += 1
                self._writer_committed_rows += len(leftover)
                self._write_cond.notify_all()
        return True

    def pending_write_count(self) -> int:
        with self._write_cond:
            return len(self._pending_writes)

    def async_write_stats(self) -> dict[str, int]:
        with self._write_cond:
            return {
                "pending": len(self._pending_writes),
                "coalesced": self._writer_coalesced_count,
                "committed_batches": self._writer_committed_batches,
                "committed_rows": self._writer_committed_rows,
            }

    def _get_history_indexes(
        self,
    ) -> tuple[
        dict[str, WatchHistoryEntry],
        dict[tuple[str, str], WatchHistoryEntry],
        dict[str, list[tuple[str, WatchHistoryEntry]]],
    ]:
        with self._lock:
            if self._conn is not None and self._history_cache is not None and self._history_cache_complete:
                return self._history_by_key, self._history_by_src_vod, self._history_by_base

        def _op(conn: sqlite3.Connection) -> tuple[
            dict[str, WatchHistoryEntry],
            dict[tuple[str, str], WatchHistoryEntry],
            dict[str, list[tuple[str, WatchHistoryEntry]]],
        ]:
            if self._history_cache is None or not self._history_cache_complete:
                self._load_history_cache_locked(conn)
            return self._history_by_key, self._history_by_src_vod, self._history_by_base

        return self._run_locked(_op)

    def get_progress(self, item_key: str) -> WatchHistoryEntry | None:
        key = str(item_key or "").strip()
        if not key:
            return None
        by_key, _by_sv, _by_base = self._get_history_indexes()
        return by_key.get(key)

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

        Served directly from the in-memory ``_history_cache`` with zero SQLite table scans.
        Curated Douban items often carry no year (``key='片名'``) while MacCMS search results
        carry a year (``key='片名|2026'``); matching the normalized base title bridges both.
        """
        by_key, by_src_vod, by_base = self._get_history_indexes()
        key = str(item_key or "").strip()
        if key:
            exact = by_key.get(key)
            if exact is not None:
                return exact

        src_s = str(source_id or "").strip()
        vid_s = str(vod_id or "").strip()
        if src_s and vid_s:
            sv_hit = by_src_vod.get((src_s, vid_s))
            if sv_hit is not None:
                return sv_hit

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

        candidates = by_base.get(want_base)
        if not candidates and title:
            t_key = make_item_key(title, "")
            t_base = t_key.split("|", 1)[0].strip().lower() or normalize_cinema_title(title)
            if t_base and t_base != want_base:
                candidates = by_base.get(t_base)
        if not candidates:
            return None

        for e_year, entry in candidates:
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
            if self._conn is not None and cached is not None and (
                self._history_cache_complete or lim <= self._history_cache_limit
            ):
                return list(cached[:lim])

        def _op(conn: sqlite3.Connection) -> list[WatchHistoryEntry]:
            if self._history_cache is None or not self._history_cache_complete:
                entries = self._load_history_cache_locked(conn)
            else:
                entries = self._history_cache
            return list(entries[:lim])

        return self._run_locked(_op)

    def delete_history(self, item_key: str) -> None:
        if self._pending_writes or self._writer_in_flight:
            self._cancel_pending_writes(item_key=item_key)

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(conn, "DELETE FROM watch_history WHERE item_key = ?", (item_key,))

        try:
            self._run_locked(_op)
        finally:
            with self._lock:
                self._invalidate_history_cache_locked()
        self._invalidate_peer_caches(history=True)

    def clear_all_history(self) -> None:
        if self._pending_writes or self._writer_in_flight:
            self._cancel_pending_writes(clear_all=True)

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(conn, "DELETE FROM watch_history")

        try:
            self._run_locked(_op)
        finally:
            with self._lock:
                self._invalidate_history_cache_locked()
        self._invalidate_peer_caches(history=True)

    def get_series_prefs(self, item_key: str = "_global_") -> dict[str, object]:
        key = str(item_key or "_global_").strip() or "_global_"
        with self._lock:
            if self._conn is not None and key in self._series_prefs_cache:
                return dict(self._series_prefs_cache[key])
            gen = self._series_prefs_gen

        def _op(conn: sqlite3.Connection) -> tuple[sqlite3.Row | None, sqlite3.Row | None]:
            row = _query_one(conn, "SELECT * FROM series_prefs WHERE item_key = ?", (key,))
            glob = _query_one(conn, "SELECT * FROM series_prefs WHERE item_key = '_global_'")
            return row, glob

        row, glob = self._run_locked(_op)
        base = row if row is not None else glob
        if base is None:
            result: dict[str, object] = {
                "skip_intro_sec": 0,
                "skip_outro_sec": 0,
                "playback_rate": 1.0,
                "aspect_mode": "fit",
                "volume": 85,
                "muted": False,
            }
        else:
            vol_src = glob if glob is not None else base
            result = {
                "skip_intro_sec": max(0, int(base["skip_intro_sec"] or 0)),
                "skip_outro_sec": max(0, int(base["skip_outro_sec"] or 0)),
                "playback_rate": float(base["playback_rate"] or 1.0),
                "aspect_mode": str(base["aspect_mode"] or "fit"),
                "volume": max(0, min(100, int(vol_src["volume"] if vol_src["volume"] is not None else 85))),
                "muted": bool(vol_src["muted"] or 0),
            }
        with self._lock:
            if self._series_prefs_gen == gen and not self._closed:
                self._series_prefs_cache[key] = dict(result)
        return result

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
        now = time.time()

        def _op(conn: sqlite3.Connection) -> dict[str, object]:
            with conn:
                row = _query_one(conn, "SELECT * FROM series_prefs WHERE item_key = ?", (key,))
                glob = _query_one(conn, "SELECT * FROM series_prefs WHERE item_key = '_global_'")
                base = row if row is not None else glob
                if base is None:
                    cur = {
                        "skip_intro_sec": 0,
                        "skip_outro_sec": 0,
                        "playback_rate": 1.0,
                        "aspect_mode": "fit",
                        "volume": 85,
                        "muted": False,
                    }
                else:
                    vol_src = glob if glob is not None else base
                    cur = {
                        "skip_intro_sec": max(0, int(base["skip_intro_sec"] or 0)),
                        "skip_outro_sec": max(0, int(base["skip_outro_sec"] or 0)),
                        "playback_rate": float(base["playback_rate"] or 1.0),
                        "aspect_mode": str(base["aspect_mode"] or "fit"),
                        "volume": max(0, min(100, int(vol_src["volume"] if vol_src["volume"] is not None else 85))),
                        "muted": bool(vol_src["muted"] or 0),
                    }
                intro = max(0, min(600, int(cur["skip_intro_sec"] if skip_intro_sec is None else skip_intro_sec)))
                outro = max(0, min(600, int(cur["skip_outro_sec"] if skip_outro_sec is None else skip_outro_sec)))
                rate = max(0.5, min(3.0, float(cur["playback_rate"] if playback_rate is None else playback_rate)))
                aspect = str(cur["aspect_mode"] if aspect_mode is None else aspect_mode)
                if aspect not in ("fit", "fill", "16:9", "4:3"):
                    aspect = "fit"
                vol = max(0, min(100, int(cur["volume"] if volume is None else volume)))
                is_muted = bool(cur["muted"] if muted is None else muted)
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
                return {
                    "skip_intro_sec": intro,
                    "skip_outro_sec": outro,
                    "playback_rate": rate,
                    "aspect_mode": aspect,
                    "volume": vol,
                    "muted": is_muted,
                }

        try:
            return self._run_locked(_op)
        finally:
            with self._lock:
                self._invalidate_series_prefs_cache_locked()
            self._invalidate_peer_caches(series_prefs=True)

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
            gen = self._meta_gen
        row = self._run_locked(
            lambda conn: _query_one(conn, "SELECT * FROM metadata_cache WHERE title_key = ?", (key,))
        )
        if row is None:
            with self._lock:
                if self._meta_gen == gen and not self._closed:
                    self._put_meta_mem_locked(key, None)
            return None
        record = dict(row)
        with self._lock:
            if self._meta_gen == gen and not self._closed:
                self._put_meta_mem_locked(key, record)
        if time.time() - float(record.get("updated_at") or 0.0) > max_age_sec:
            return None
        return dict(record)

    @staticmethod
    def _prune_metadata_cache_conn(conn: sqlite3.Connection, max_rows: int | None = None) -> int:
        cap = max(1, int(MAX_METADATA_CACHE_ROWS if max_rows is None else max_rows))
        cnt_row = _query_one(conn, "SELECT COUNT(*) AS n FROM metadata_cache")
        total = int(cnt_row[0] or 0) if cnt_row is not None else 0
        if total <= cap:
            return 0
        cur = conn.execute(
            """
            DELETE FROM metadata_cache
            WHERE title_key NOT IN (
                SELECT title_key FROM metadata_cache
                ORDER BY updated_at DESC, rowid DESC
                LIMIT ?
            )
            """,
            (cap,),
        )
        try:
            return max(0, int(cur.rowcount or 0))
        finally:
            cur.close()

    def prune_metadata_cache(self, max_rows: int | None = None) -> int:
        """Prune oldest SQLite ``metadata_cache`` rows to stay within bounded capacity (default 8192)."""
        def _op(conn: sqlite3.Connection) -> int:
            with conn:
                return self._prune_metadata_cache_conn(conn, max_rows=max_rows)

        removed = self._run_locked(_op)
        if removed > 0:
            with self._lock:
                self._meta_gen += 1
        return removed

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
                self._prune_metadata_cache_conn(conn)

        self._run_locked(_op)
        with self._lock:
            self._meta_gen += 1
            if not self._closed:
                self._put_meta_mem_locked(key, record)
                new_snap = dict(self._meta_ratings_snapshot)
                if r_val:
                    exact: set[str] = set()
                    self._index_meta_rating_entry(new_snap, exact, key, r_val, now)
                else:
                    new_snap.pop(key, None)
                    norm_k = _fast_normalize_title(key)
                    if norm_k:
                        new_snap.pop(norm_k, None)
                self._meta_ratings_snapshot = new_snap

    def snapshot_metadata_ratings(self, *, max_age_sec: float = 7 * 86400.0) -> dict[str, str]:
        """Batch-read all non-expired SQLite metadata ratings once and refresh the lock-free snapshot."""
        rows = self._run_locked(
            lambda conn: _query_all(
                conn,
                "SELECT title_key, rating, updated_at FROM metadata_cache WHERE rating != ''",
            )
        )
        now = time.time()
        snap: dict[str, tuple[str, float]] = {}
        exact: set[str] = set()
        out: dict[str, str] = {}
        for row in rows:
            tk = str(row["title_key"] or "").strip()
            rv = str(row["rating"] or "").strip()
            ts = float(row["updated_at"] or 0.0)
            if not tk or not rv:
                continue
            if now - ts > max_age_sec:
                continue
            out[tk] = rv
            self._index_meta_rating_entry(snap, exact, tk, rv, ts)
        with self._lock:
            if not self._closed:
                self._meta_ratings_snapshot = snap
        return out

    def get_cached_rating_fast(
        self,
        title: str,
        *,
        year: str = "",
        max_age_sec: float = 7 * 86400.0,
    ) -> str:
        """O(1) lock-free, zero-SQLite rating lookup from the in-memory metadata snapshot."""
        snap = self._meta_ratings_snapshot
        if not snap or not title:
            return ""
        raw = title.strip() if isinstance(title, str) else str(title or "").strip()
        if not raw:
            return ""
        cf = raw.casefold()
        hit: tuple[str, float] | None = None
        yr = str(year).strip() if year else ""
        if yr:
            hit = snap.get(f"{raw}|{yr}") or snap.get(f"{cf}|{yr}")
        if hit is None:
            hit = snap.get(raw) or snap.get(cf)
        if hit is None:
            stripped = strip_season_suffix(raw)
            if stripped and stripped != raw:
                if yr:
                    hit = snap.get(f"{stripped}|{yr}") or snap.get(f"{stripped.casefold()}|{yr}")
                if hit is None:
                    hit = snap.get(stripped) or snap.get(stripped.casefold())
        if hit is None:
            norm = _fast_normalize_title(raw)
            if norm:
                if yr:
                    hit = snap.get(f"{norm}|{yr}")
                if hit is None:
                    hit = snap.get(norm)
                if hit is None:
                    base = strip_season_suffix(norm)
                    if base and base != norm and len(base) >= 2:
                        if yr:
                            hit = snap.get(f"{base}|{yr}")
                        if hit is None:
                            hit = snap.get(base)
        if hit is None:
            return ""
        rating, ts = hit
        if ts and (time.time() - ts) > max_age_sec:
            return ""
        return rating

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

    def detach_for_hot_replace(self) -> bool:
        """Unmap MMAP, close the active SQLite handle, and clear caches without marking the store closed.

        The next read/write transparently reconnects and re-hydrates caches via ``_ensure_conn_locked()``.
        """
        writer: threading.Thread | None = None
        with self._write_cond:
            self._writer_stop = True
            self._flush_requested = True
            self._write_cond.notify_all()
            writer = self._writer_thread
        if writer is not None and writer is not threading.current_thread():
            writer.join(timeout=5.0)
        with self._write_cond:
            if self._writer_thread is writer and (writer is None or not writer.is_alive()):
                self._writer_thread = None
            self._pending_writes.clear()
            self._pending_by_item_key.clear()
            self._write_flushed_seq = self._write_enqueued_seq
            self._flush_requested = False
            self._writer_stop = False
            self._write_cond.notify_all()
        with self._lock:
            self._invalidate_all_caches_locked()
            conn = self._conn
            self._conn = None
            if conn is None:
                return False
            _close_healthy_conn(conn)
            return True

    def close(self) -> None:
        """Drain pending async writes, flush SQLite WAL, and close the persistent connection deterministically."""
        # Step 1: Signal & join background writer OUTSIDE self._lock to avoid lock-order deadlock
        writer: threading.Thread | None = None
        with self._write_cond:
            self._writer_stop = True
            self._flush_requested = True
            self._write_cond.notify_all()
            writer = self._writer_thread
        if writer is not None and writer is not threading.current_thread():
            writer.join(timeout=5.0)
        leftover: list[tuple[Any, ...]] = []
        with self._write_cond:
            if self._writer_thread is writer and (writer is None or not writer.is_alive()):
                self._writer_thread = None
            if self._pending_writes:
                for _seq, params in self._pending_writes.values():
                    leftover.append(params)
                self._pending_writes.clear()
                self._pending_by_item_key.clear()
                self._write_flushed_seq = self._write_enqueued_seq
                self._flush_requested = False
                self._write_cond.notify_all()
        if leftover:
            try:
                self._commit_progress_batch(leftover)
            except Exception as exc:  # noqa: BLE001
                _log.warning("关闭影院数据库时刷新观影进度失败：%s", exc)
        # Step 2: Deterministically unmap MMAP, truncate WAL, and close SQLite connection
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

        try:
            added = self._run_locked(_op)
        finally:
            with self._lock:
                self._invalidate_watchlist_cache_locked()
        self._invalidate_peer_caches(watchlist=True)
        return added

    def list_watchlist(self) -> list[WatchlistEntry]:
        with self._lock:
            cached = self._watchlist_cache
            if cached is not None:
                return list(cached)
            gen = self._watchlist_gen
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
        with self._lock:
            if self._watchlist_gen == gen and not self._closed:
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

        try:
            changed = self._run_locked(_op)
        finally:
            with self._lock:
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

        try:
            self._run_locked(_op)
        finally:
            with self._lock:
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
            gen = self._watchlist_gen
        row = self._run_locked(
            lambda conn: _query_one(conn, "SELECT COUNT(*) AS n FROM watchlist WHERE has_update = 1")
        )
        cnt = int(row["n"]) if row else 0
        with self._lock:
            if self._watchlist_gen == gen and not self._closed:
                self._updates_count_cache = cnt
        return cnt
