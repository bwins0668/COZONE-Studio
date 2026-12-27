"""Disk-backed bulk imports, separate from the scheduler's bounded resident window.

Only a ready batch is dispatchable. Import chunks and their input checkpoints commit
together; publishing the batch is one final transaction. A killed import can therefore
be resumed without admitting a partial batch to the scheduler. Every public operation
uses its own SQLite connection, so a GUI worker and dispatcher can share this object.
No network requests or TaskSpec/TaskState objects are created here.

v0.16 (contract C10): ``ensure_v016_schema`` (bulk thread only) adds the index (batch_id, platform, status, id), a
``hold`` column on bulk_items and on bulk_batches (constant default: no row is rewritten) and the tables
bulk_platform_holds / bulk_daily; v0.15 ignores all of them.  With them:

* ``claim`` with ``quotas`` / ``blocked`` / ``resident`` is the fair claim: the platform with the fewest resident
  rows takes the next row, batches take turns inside a platform, file order inside one batch's platform.  A plain
  ``claim(n)`` keeps v0.15's order (ready batches in creation order, file order).  Neither ever claims a held row.
* holds: a batch held at a normal start (``hold='startup'``, still 'paused'), rows the user took out of the main list
  (``hold='user_removed'``, still 'pending'), a platform of one batch held by the breaker (bulk_platform_holds).
* ``platform_counts`` / ``page_items(platform=)`` / ``retry_failed(platform=)`` for the bulk manager, and the daily
  start counts of the paced platforms (bulk_daily).

v0.17 (contract C9): ``ensure_v017_schema`` adds four tables (``V017_TABLES``: what the pacing, the breaker and the
「批次完成」 notice must remember across a restart, and the mark of a chunked cancel / delete / retry that is not
finished).
The dispatcher (its own thread) calls ``ensure_v017_schema`` once and from then on writes the pacing (``note_start``),
the breaker's runs (``settle(streak=...)`` - in the transaction that settles the row) and the told batches
(``mark_told``), and reads them back after a restart (``bulk_state``).

Chunked operations (v0.17): 取消 / 移除 / 重试失败 change at most ``OP_CHUNK_ROWS`` rows per transaction
(``begin_op`` / ``step_op``; ``cancel_batch`` / ``delete_batch`` / ``retry_failed`` run them to the end at once), so
the dispatcher can settle and claim between two chunks; an operation cut short (the program was killed) is marked in
bulk_ops and goes on at the next start (``unfinished_ops``).  No new status value: 取消 first sets the batch
'canceled' (a claim only takes rows of 'ready' batches), then turns its pending rows 'canceled' chunk by chunk with
their counts; 移除 does the same, then deletes the rows chunk by chunk and the batch row last; 重试 turns failed rows
pending chunk by chunk (one set-based UPDATE per chunk; a row whose link is active elsewhere stays failed with a note).
Without the v0.17 tables every operation runs in one transaction, as in v0.16.

The dispatcher thread keeps one connection open for all its work (``keep_connection`` / ``drop_connection``); every
other thread opens one per call as before.  ``close`` closes the bulk manager's reader.

v0.18 (contract C6), the seams of 「其他网站」 in a bulk import (the bulk group wires them up):

* ``ensure_v018_schema`` (bulk thread only; nothing calls it as delivered) adds the column ``bulk_items.site`` (the
  registrable domain of a 「其他网站」 row, NULL on every other row: no row is rewritten) and the partial index
  ``V018_INDEX`` over the rows that have one.  v0.17 names its columns and ignores both.
* ``accepts_sites()``: whether 「其他网站」 links go to a bulk import at all (``SITES_IMPORT``, False as delivered).
* ``sources_manifest(batch_id)``: ``<sources_dir>\\<batch id>.json``, what re-imports a batch whose database was lost:
  one object with ``SOURCES_MANIFEST_KEYS``, written through ``durable.atomic_write_text``.
* No status value is new.
"""
from __future__ import annotations

import codecs
import csv
import hashlib
import json
import logging
import math
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterable, Iterator

from . import db_pool_tuning, durable, sites
from .models import LinkKind, Platform
from .media_options import has_selection
from .platforms import keys as _registry_keys
from .router import Route, classify, extract_urls, safe_classify

MAX_PASTE_LINES = 100_000
MAX_FILE_LINES = 1_000_000
MAX_RECORD_CHARS = 1_048_576
CHUNK_SIZE = 1_000
MAX_PAGE_SIZE = 500
ITEM_STATUSES = ("pending", "claimed", "done", "failed", "canceled")
TERMINAL_STATUSES = ("done", "failed", "canceled")
# v0.16 (C10) schema additions (ensure_v016_schema)
V016_INDEX = "bulk_batch_platform"
V016_TABLES = ("bulk_platform_holds", "bulk_daily")
# bulk_batches.hold: 'startup' = held at a normal start (the batch stays 'paused': v0.15's resume_batch goes on with it)
BATCH_HOLDS = ("", "startup")
# bulk_items.hold: 'user_removed' = deleted from the main list while unfinished (never claimed until released)
ITEM_HOLDS = ("", "user_removed")
# bulk_platform_holds.reason: the breaker's refusal classes (the same final refusal 5 times in a row in one batch), or
# the user's
BREAKER_REASONS = ("need_login", "need_verify", "anon_refused")
PLATFORM_HOLD_REASONS = (*BREAKER_REASONS, "user")
# a partial index of the held rows (made together with V016_INDEX; the counts of held rows stay cheap)
HELD_INDEX = "bulk_item_held"
# v0.17 (contract C9) schema additions (ensure_v017_schema): four tables v0.16 ignores.  No status value is new - a
# database a v0.17 operation left half-way reads as before for v0.16.
#   bulk_runtime(platform, last_start, gap)       when the platform's last paced row started, and the gap drawn for it
#   bulk_streak(batch_id, platform, refusal, n)   the breaker's count of the same final refusal in a row
#   bulk_told(batch_id, at)                       the batch's 「批次完成」 was told (never told twice)
#   bulk_ops(batch_id, op, cursor, started)       a cancel / delete / retry done in chunks that is not finished yet
V017_TABLES = ("bulk_runtime", "bulk_streak", "bulk_told", "bulk_ops")
BULK_OPS = ("cancel", "delete", "retry")
RETRY_CONFLICT = "已有同链接任务排队或执行，请结束后重试"     # (a failed row whose link is active elsewhere)
OP_CHUNK_ROWS = 5_000           # a chunked operation changes at most this many rows in one transaction
_LANE_SQL = "SELECT * FROM bulk_items i WHERE batch_id=? AND platform=? AND status='pending'"
# v0.18 (contract C6) schema additions (ensure_v018_schema): what it adds, in the order it reports them.  The index is
# partial (only rows with a site), so building it on a queue of a million other rows writes nothing
V018_COLUMNS = ("bulk_items.site",)
V018_INDEX = "bulk_items_site"
# 「其他网站」 links go to a bulk import only once the per-site pacing is in (accepts_sites)
SITES_IMPORT = True
# bulk_queue_sources\<batch id>.json, one per batch (sources_manifest): the batch row's own fields
SOURCES_MANIFEST_KEYS = ("v", "name", "kind", "source_path", "size", "mtime_ns", "encoding", "template", "created")
SOURCES_MANIFEST_VERSION = 1
CLOCK_TOLERANCE = 1e-6          # tolerance (seconds) for Windows 15.625ms timer granularity & float drift
_log = logging.getLogger("cozone.bulk_queue")


def accepts_sites() -> bool:
    """v0.18: whether a bulk import takes 「其他网站」 links (``SITES_IMPORT``); until it does, the input keeps them out
    of a bulk import."""
    return bool(SITES_IMPORT)


@dataclass(frozen=True)
class BulkItem:
    id: int
    batch_id: str
    task_id: str
    url: str
    platform: str
    kind: str
    key: str
    status: str
    template: dict
    error: str = ""
    snapshot: dict | None = None
    site: str = ""


class _Canceled(Exception):
    pass


def _stopped(cancel) -> bool:
    return bool(cancel and (cancel.is_set() if hasattr(cancel, "is_set") else cancel()))


def _json(value: dict | None) -> str:
    return json.dumps(value or {}, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _repair_empty_media(options: dict, selection: tuple) -> bool:
    """Repair only an empty choice, retaining sparse/unknown template fields."""
    if len(selection) not in (2, 4) or any(type(value) is not bool for value in selection):
        raise ValueError('媒体选择无效')
    if not any(selection) or has_selection(options):
        return False
    for key, value in zip(('images', 'videos', 'audios', 'documents'), selection):
        if key in ('audios', 'documents') and value:
            options.pop(key, None)  # True is the backward-compatible omitted default.
        else:
            options[key] = value
    return True


def _snapshot(value: dict | None) -> str | None:
    # The immutable spec/config already lives in the batch template and item columns.
    return _json({k: v for k, v in value.items() if k != "spec"}) if value is not None else None


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


class _Halted(Exception):
    """The import stops for the program's exit: the batch stays 'importing' (the next start offers 「恢复整理」)."""


class BulkQueue:
    """A persistent queue; pass an explicit database path in tests and benchmarks."""

    def __init__(self, db_path: str | Path | None = None, *,
                 clock: Callable[[], float] | None = None,
                 monotonic_clock: Callable[[], float] | None = None):
        if db_path is None:
            from .settings import app_dir
            db_path = app_dir() / "bulk_queue.sqlite3"
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.sources_dir = self.path.parent / (self.path.stem + "_sources")
        self._clock = clock
        self._monotonic_clock = monotonic_clock
        self._v016_all: dict | None = None      # schema_v016() once every part exists (parts never go away)
        self.last_ready = 0                      # ready batches with rows, as the last claim saw them
        self._held_index = False                 # HELD_INDEX exists (it never goes away)
        self._hold_at = False                    # bulk_batches.hold_at exists (it never goes away)
        self._read_conn: sqlite3.Connection | None = None      # the counts' long-lived reader (warm page cache)
        self._read_lock = threading.Lock()
        self._tls = threading.local()            # v0.17: the connection a thread keeps (keep_connection)
        self._v017_all = False                   # every v0.17 table exists (they never go away)
        self._db_lock = threading.RLock()
        self._connection_lock = threading.Lock()
        self._connections: set = set()
        self._generation = 0
        self._conn_epoch = 0
        self._has_sites_column = False
        self._op_stamp_ready = None
        self._recovering = False
        self.recovery: dict | None = None
        try:
            self._initialize()
        except sqlite3.DatabaseError:
            if not self.recovery:
                raise

    def _now(self) -> float:
        return float(self._clock()) if self._clock is not None else time.time()

    def _monotonic(self) -> float:
        return float(self._monotonic_clock()) if self._monotonic_clock is not None else time.monotonic()

    def __enter__(self) -> "BulkQueue":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _initialize(self) -> None:
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS bulk_batches (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL,
                    source_kind TEXT NOT NULL, source_path TEXT NOT NULL,
                    source_size INTEGER NOT NULL, source_mtime_ns INTEGER NOT NULL,
                    encoding TEXT NOT NULL, template TEXT NOT NULL,
                    platforms TEXT NOT NULL DEFAULT '{}',
                    cursor INTEGER NOT NULL DEFAULT 0, scanned INTEGER NOT NULL DEFAULT 0,
                    accepted INTEGER NOT NULL DEFAULT 0, duplicates INTEGER NOT NULL DEFAULT 0,
                    invalid INTEGER NOT NULL DEFAULT 0, pending INTEGER NOT NULL DEFAULT 0,
                    claimed INTEGER NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0,
                    failed INTEGER NOT NULL DEFAULT 0, canceled INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bulk_items (
                    id INTEGER PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES bulk_batches(id) ON DELETE CASCADE,
                    task_id TEXT NOT NULL UNIQUE, url TEXT NOT NULL, platform TEXT NOT NULL,
                    kind TEXT NOT NULL, key TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                    error TEXT NOT NULL DEFAULT '', snapshot TEXT,
                    UNIQUE(batch_id, key)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS bulk_active_key ON bulk_items(key)
                    WHERE status IN ('pending', 'claimed');
                CREATE INDEX IF NOT EXISTS bulk_batch_items ON bulk_items(batch_id, status, id);
                CREATE INDEX IF NOT EXISTS bulk_batch_order ON bulk_items(batch_id, id);
                CREATE INDEX IF NOT EXISTS bulk_item_status ON bulk_items(status, id);
                CREATE INDEX IF NOT EXISTS bulk_batch_status ON bulk_batches(status, created_at);
            """)

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
        with self._connection_lock:
            self._connections.add(conn)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA temp_store=MEMORY")
            # Keep per-connection memory fixed even when a database has millions of rows.
            conn.execute("PRAGMA cache_size=-4096")
            conn.execute(f"PRAGMA mmap_size={db_pool_tuning.SECONDARY_MMAP_BYTES}")
            db_pool_tuning.DEFAULT_SQLITE_COORDINATOR.register(conn, "bulk_queue", lock=self._db_lock)
        except BaseException:
            with self._connection_lock:
                self._connections.discard(conn)
            db_pool_tuning.close_connection_safely(conn, checkpoint_truncate=False)
            raise
        return conn

    @contextmanager
    def _connection(self):
        with self._db_lock:
            yield from self._connection_locked()

    def _connection_locked(self):
        tls = self._tls
        if getattr(tls, "keep", False):
            generation = self._generation
            try:
                yield from self._kept(tls)
            except BaseException as exc:
                if self.is_damage(exc) and generation == self._generation and not self._recovering:
                    self.recover_damage(exc)
                raise
            return
        conn = None
        try:
            conn = self._open()
            yield conn
            conn.commit()
        except BaseException as exc:
            if conn is not None:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            if self.is_damage(exc) and not self._recovering:
                self.recover_damage(exc)
            raise
        finally:
            if conn is not None:
                with self._connection_lock:
                    self._connections.discard(conn)
                self._close_sqlite_connection(conn, checkpoint=False)

    def _kept(self, tls):
        """The connection this thread keeps (``keep_connection``): one commit per outermost use; a database error
        that is no lock drops it (the next use opens a new one)."""
        if (getattr(tls, "generation", -1) != self._generation
                or getattr(tls, "conn_epoch", -1) != self._conn_epoch):
            tls.conn = None
            tls.generation = self._generation
            tls.conn_epoch = self._conn_epoch
        conn = getattr(tls, "conn", None)
        if conn is None:
            conn = tls.conn = self._open()
            tls.generation = self._generation
            tls.conn_epoch = self._conn_epoch
        if getattr(tls, "depth", 0):
            yield conn                            # (inside another use on this thread: that one commits)
            return
        tls.depth = 1
        try:
            yield conn
            conn.commit()
        except BaseException as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            low = str(exc).lower()
            if isinstance(exc, sqlite3.DatabaseError) and not ("locked" in low or "busy" in low):
                self._drop_kept(tls)
            if self.is_damage(exc) and not self._recovering:
                self.recover_damage(exc)
            raise
        finally:
            tls.depth = 0

    def _drop_kept(self, tls) -> None:
        with self._db_lock:
            conn = getattr(tls, "conn", None)
            tls.conn = None
            if conn is not None:
                with self._connection_lock:
                    self._connections.discard(conn)
                self._close_sqlite_connection(conn, checkpoint=False)

    def keep_connection(self) -> None:
        """v0.17: the calling thread (the dispatcher's) keeps one connection for all its work until
        ``drop_connection``."""
        self._tls.keep = True

    def drop_connection(self) -> None:
        """The calling thread's kept connection is closed; it opens one per call again."""
        self._tls.keep = False
        self._drop_kept(self._tls)

    @staticmethod
    def _exec_finalize(conn: sqlite3.Connection, sql: str) -> None:
        cur = conn.execute(sql)
        try:
            cur.fetchall()
        finally:
            cur.close()

    @classmethod
    def _close_sqlite_connection(cls, conn: sqlite3.Connection, *, checkpoint: bool = False) -> None:
        db_pool_tuning.DEFAULT_SQLITE_COORDINATOR.unregister(conn)
        try:
            if conn.in_transaction:
                conn.rollback()
        except sqlite3.Error:
            pass
        if checkpoint:
            try:
                cls._exec_finalize(conn, "PRAGMA busy_timeout=0")
            except sqlite3.Error:
                pass
            try:
                cls._exec_finalize(conn, "PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
        try:
            cls._exec_finalize(conn, "PRAGMA mmap_size=0")
        except sqlite3.Error:
            pass
        try:
            conn.close()
        except sqlite3.Error:
            pass

    def _best_effort_wal_truncate_on_disk(self) -> None:
        wal_path = Path(f"{self.path}-wal")
        try:
            if not self.path.is_file() or not wal_path.is_file():
                return
        except OSError:
            return
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(self.path), timeout=0.0, check_same_thread=False)
            self._close_sqlite_connection(conn, checkpoint=True)
            conn = None
        except (sqlite3.Error, OSError):
            if conn is not None:
                self._close_sqlite_connection(conn, checkpoint=False)

    def close(self) -> None:
        """Idempotently run best-effort non-blocking WAL truncation and close all tracked SQLite connections."""
        with self._db_lock, self._read_lock:
            self._conn_epoch += 1
            read_conn, self._read_conn = self._read_conn, None
            self._tls.keep = False
            tls_conn = getattr(self._tls, "conn", None)
            self._tls.conn = None
            self._tls.depth = 0
            with self._connection_lock:
                connections = list(self._connections)
                self._connections.clear()
                if read_conn is not None and read_conn not in connections:
                    connections.append(read_conn)
                if tls_conn is not None and tls_conn not in connections:
                    connections.append(tls_conn)

            rw_conns: list[sqlite3.Connection] = []
            ro_conns: list[sqlite3.Connection] = []
            for conn in connections:
                if conn is read_conn:
                    ro_conns.append(conn)
                else:
                    rw_conns.append(conn)

            # Close read-only handles and secondary RW handles first so the final RW handle can
            # deterministically truncate WAL and release -wal/-shm locks on Windows.
            for conn in ro_conns:
                self._close_sqlite_connection(conn, checkpoint=False)
            checkpoint_conn = rw_conns.pop() if rw_conns else None
            for conn in rw_conns:
                self._close_sqlite_connection(conn, checkpoint=False)
            if checkpoint_conn is not None:
                self._close_sqlite_connection(checkpoint_conn, checkpoint=True)
            else:
                self._best_effort_wal_truncate_on_disk()

    @staticmethod
    def is_damage(exc) -> bool:
        text = str(exc).lower()
        return isinstance(exc, sqlite3.DatabaseError) and any(
            word in text for word in ("malformed", "not a database", "database disk image", "file is encrypted"))

    def check_integrity(self) -> bool:
        """Run on the bulk thread; a damaged database is preserved together with its journals."""
        try:
            with self._connection() as conn:
                result = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
                if result != "ok":
                    raise sqlite3.DatabaseError("database disk image is malformed: " + str(result))
            return True
        except sqlite3.DatabaseError as exc:
            if not self.is_damage(exc):
                raise
            return False

    def recover_damage(self, exc) -> None:
        if not self.is_damage(exc):
            raise exc
        with self._db_lock, self._read_lock:
            if self._recovering:
                raise exc
            self._recovering = True
            moved = []
            try:
                if self._read_conn is not None:
                    with self._connection_lock:
                        self._connections.discard(self._read_conn)
                    self._close_sqlite_connection(self._read_conn, checkpoint=False)
                    self._read_conn = None
                with self._connection_lock:
                    connections, self._connections = self._connections, set()
                for conn in connections:
                    self._close_sqlite_connection(conn, checkpoint=False)
                target = self.path.with_name(self.path.stem + ".damaged-" + time.strftime("%Y%m%d-%H%M%S")
                                             + "-" + uuid.uuid4().hex[:6] + ".db")
                assert target.parent.resolve() == self.path.parent.resolve()
                try:
                    for suffix in ("", "-wal", "-shm"):
                        old, new = Path(str(self.path) + suffix), Path(str(target) + suffix)
                        if old.exists():
                            os.rename(old, new)
                            moved.append((old, new))
                except OSError:
                    for old, new in reversed(moved):
                        os.rename(new, old)
                    raise
                self._generation += 1
                self._conn_epoch += 1
                self._tls.conn, self._tls.depth = None, 0
                self._v016_all, self._v017_all = None, False
                self._has_sites_column = False
                self._op_stamp_ready = None
                self._held_index = self._hold_at = False
                self._initialize()
                self.recovery = {"path": str(target), "files": [str(new) for old, new in moved],
                                 "reason": str(exc), "batches": len(self.recoverable_sources())}
            finally:
                self._recovering = False

    @staticmethod
    def _batch(row) -> dict | None:
        if row is None:
            return None
        result = dict(row)
        result["template"] = json.loads(result["template"])
        result["platforms"] = json.loads(result["platforms"])
        result["invalid_reasons"] = json.loads(result.get("invalid_reasons") or "{}")
        result["undecided"] = int(result.get("undecided") or 0)
        result["total"] = result["accepted"]
        result["counts"] = {s: result[s] for s in ITEM_STATUSES}
        result["counts"]["leased"] = result["claimed"]  # older dialog terminology
        if result.get("hold") == "startup" and "hold_at" in result and \
                float(result.get("updated_at") or 0) > float(result.get("hold_at") or 0) + CLOCK_TOLERANCE:
            result["hold"] = ""                         # (changed since by v0.15: the user's own, see _startup)
        return result

    def get_batch(self, batch_id: str) -> dict | None:
        with self._connection() as conn:
            return self._batch(conn.execute("SELECT * FROM bulk_batches WHERE id=?", (batch_id,)).fetchone())

    def list_batches(self, limit: int = 100, offset: int = 0) -> list[dict]:
        with self._connection() as conn:
            return [self._batch(r) for r in conn.execute(
                "SELECT * FROM bulk_batches ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                (self._limit(limit), max(0, int(offset))))]

    def counts(self, batch_id: str | None = None) -> dict:
        with self._connection() as conn:
            sql = "SELECT " + ",".join(f"COALESCE(SUM({s}),0) AS {s}" for s in ITEM_STATUSES)
            sql += " FROM bulk_batches" + (" WHERE id=?" if batch_id else "")
            row = conn.execute(sql, (batch_id,) if batch_id else ()).fetchone()
            counts = dict(row)
            counts["leased"] = counts["claimed"]
            return counts

    @staticmethod
    def _limit(limit: int) -> int:
        return max(1, min(MAX_PAGE_SIZE, int(limit)))

    def page_items(self, batch_id: str, *, status: str | None = None,
                   limit: int = 100, offset: int = 0, platform: str | None = None) -> list[dict]:
        """One page of a batch's rows in file order.  ``status``: one of ITEM_STATUSES, or 'held' (pending rows the user
        took out of the main list); ``platform``: that platform's rows only (v0.16).  With the hold column each row
        also says its ``hold``."""
        if status == "leased":
            status = "claimed"
        if status is not None and status not in (*ITEM_STATUSES, "held"):
            raise ValueError(f"Unknown bulk item status: {status}")
        with self._connection() as conn:
            schema = self._v016(conn)
            cols = "id,batch_id,task_id,url,platform,kind,key,status,error" + (",hold" if schema["items_hold"] else "")
            index = self._held(conn) if status == "held" else ""
            sql = f"SELECT {cols} FROM bulk_items{index} WHERE batch_id=?"
            args: list = [batch_id]
            if platform:
                clause, values = self._platform_where(platform)
                sql += " AND " + clause
                args.extend(values)
            if status == "held":
                if not schema["items_hold"]:
                    return []
                sql += " AND status='pending' AND hold<>''"
            elif status:
                sql += " AND status=?"
                args.append(status)
            sql += " ORDER BY id LIMIT ? OFFSET ?"
            args.extend((self._limit(limit), max(0, int(offset))))
            return [dict(r) for r in conn.execute(sql, args)]

    def _create(self, source: Path, kind: str, encoding: str, template: dict | None,
                name: str, *, batch_id: str | None = None, receipt_context=None) -> str:
        self.ensure_import_metadata()
        st = source.stat()
        batch_id = batch_id or uuid.uuid4().hex
        now = self._now()
        if receipt_context is not None:
            from .receipt_store import ReceiptStore

            ReceiptStore(self).ensure()
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if receipt_context is not None and receipt_context['intent_id']:
                previous = conn.execute('SELECT payload_hash,new_batch_id FROM bulk_receipt_submissions '
                                        'WHERE operation_id=?', (receipt_context['intent_id'],)).fetchone()
                if previous is not None:
                    if previous['payload_hash'] != receipt_context['payload_hash']:
                        raise ValueError('同一接收操作内容已改变，请作为新的操作提交')
                    if previous['new_batch_id'] is None:
                        raise ValueError('该操作接收的批次已移除，不会自动重新创建')
                    return previous['new_batch_id']
            conn.execute("""INSERT INTO bulk_batches
                (id,name,status,source_kind,source_path,source_size,source_mtime_ns,encoding,template,created_at,updated_at)
                VALUES (?,?,'importing',?,?,?,?,?,?,?,?)""",
                (batch_id, name or source.name, kind, str(source.resolve()), st.st_size,
                 st.st_mtime_ns, encoding, _json(template), now, now))
            if receipt_context is not None:
                ReceiptStore(self).create(conn, batch_id, receipt_context['source_sha256'],
                                          receipt_context['source_generation'], receipt_context['intent_id'])
                if receipt_context['intent_id']:
                    conn.execute('INSERT INTO bulk_receipt_submissions '
                                 '(operation_id,parent_batch_id,payload_hash,new_batch_id,state,created_at) '
                                 'VALUES (?,?,?,?,?,?)', (receipt_context['intent_id'],
                                 receipt_context.get('parent_batch_id'), receipt_context['payload_hash'],
                                 batch_id, 'importing', now))
        self.sources_dir.mkdir(parents=True, exist_ok=True)
        values = (SOURCES_MANIFEST_VERSION, name or source.name, kind, str(source.resolve()),
                  st.st_size, st.st_mtime_ns, encoding, template or {}, now)
        manifest = dict(zip(SOURCES_MANIFEST_KEYS, values, strict=True))
        durable.atomic_write_text(self.sources_manifest(batch_id), _json(manifest), keep_bak=0)
        return batch_id

    def recoverable_sources(self) -> list[dict]:
        out = []
        if not self.sources_dir.is_dir():
            return out
        for path in sorted(self.sources_dir.glob("*.json")):
            try:
                d = json.loads(path.read_text("utf-8"))
                if (isinstance(d, dict) and d.get("v") == SOURCES_MANIFEST_VERSION
                        and set(SOURCES_MANIFEST_KEYS) <= d.keys() and d.get("kind") in ("text", "txt", "csv")):
                    out.append(dict(d, manifest_id=path.stem))
            except (OSError, ValueError):
                continue
        return out

    def reimport_source(self, manifest_id: str, *, allow_changed: bool = False, cancel=None, progress=None,
                        halt=None) -> dict:
        manifest = self.sources_manifest(manifest_id)
        d = json.loads(manifest.read_text("utf-8"))
        if (not isinstance(d, dict) or d.get("v") != SOURCES_MANIFEST_VERSION
                or d.get("kind") not in ("text", "txt", "csv")):
            raise ValueError("批次源清单无法识别，原文件没有改动")
        source = Path(d["source_path"])
        st = source.stat()
        if not allow_changed and (st.st_size != d["size"] or st.st_mtime_ns != d["mtime_ns"]):
            raise ValueError("原文件已改变：重新导入会使用现在的内容，请确认后再导入")
        if d["kind"] == "text":
            return self.import_text(source.read_text(d["encoding"]), d["template"], name=d["name"],
                                    cancel=cancel, progress=progress, halt=halt)
        return self.import_file(source, d["template"], name=d["name"], cancel=cancel, progress=progress, halt=halt)

    def reimport_sources(self, allow_changed=False, *, cancel=None, progress=None, halt=None) -> dict:
        result = {"status": "complete", "accepted": 0, "reimported": [], "skipped": []}
        for source in self.recoverable_sources():
            if _stopped(cancel) or _stopped(halt):
                break
            try:
                batch = self.reimport_source(source["manifest_id"], allow_changed=bool(allow_changed),
                                             cancel=cancel, progress=progress, halt=halt)
                if batch["status"] in ("ready", "paused", "complete"):
                    result["reimported"].append(batch["id"])
                    result["accepted"] += batch["accepted"]
                else:
                    result["skipped"].append(source["name"] + "：" + (batch["error"] or "整理已中断"))
            except (OSError, ValueError) as exc:
                result["skipped"].append(source["name"] + "：" + str(exc))
        return result

    def import_text(self, text: str, template: dict | None = None, *, name: str = "",
                    cancel=None, progress: Callable[[dict], None] | None = None, halt=None,
                    receipt: bool = False, intent_id: str | None = None, receipt_context=None) -> dict:
        """Import pasted links as a new batch.  ``cancel`` (an Event or a callable) cancels it: nothing of it is
        dispatched.  v0.16 ``halt``: stop for the program's exit - the batch stays 'importing' and the next start
        offers 「恢复整理」 (recover_claims marks it 'interrupted')."""
        if not isinstance(text, str):
            raise TypeError("Pasted content must be text")
        batch_id = uuid.uuid4().hex
        self.sources_dir.mkdir(parents=True, exist_ok=True)
        source = self.sources_dir / (batch_id + ".txt")
        # Persist the source as well as checkpoints, so a killed paste import is resumable.
        try:
            with source.open("w", encoding="utf-8", newline="") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            if receipt:
                template = dict(template or {}, _start_paused=True)
                receipt_context = receipt_context or self._receipt_context(source, template, intent_id, cancel)
            actual_id = self._create(source, "text", "utf-8", template, name or "粘贴链接", batch_id=batch_id,
                                     receipt_context=receipt_context)
            if actual_id != batch_id:
                source.unlink(missing_ok=True)  # only our unused newly-created managed text
                batch_id = actual_id
        except BaseException:
            # A manifest failure can occur after the SQLite receipt/submission
            # committed. Never remove the only source referenced by that row.
            try:
                with self._connection() as conn:
                    referenced = conn.execute('SELECT 1 FROM bulk_batches WHERE source_path=?',
                                              (str(source.resolve()),)).fetchone()
            except Exception:
                referenced = True  # inaccessible queue is not proof of ownership
            if not referenced:
                source.unlink(missing_ok=True)
            raise
        batch = self.get_batch(batch_id)
        return self._import(batch_id, cancel, progress, halt) if batch['status'] == 'importing' else batch

    def import_file(self, path: str | Path, template: dict | None = None, *, name: str = "",
                    cancel=None, progress: Callable[[dict], None] | None = None, halt=None,
                    receipt: bool = False, intent_id: str | None = None) -> dict:
        source = Path(path).resolve()
        if source.suffix.lower() not in (".txt", ".csv"):
            raise ValueError("仅支持 TXT / CSV 链接文件")
        stopped = (lambda: _stopped(cancel) or _stopped(halt)) if receipt else cancel
        encoding = self._encoding(source, cancel=stopped) if receipt else self._encoding(source)
        context = None
        if receipt:
            template = dict(template or {}, _start_paused=True)
            context = self._receipt_context(source, template, intent_id, stopped)
        batch_id = self._create(source, source.suffix.lower()[1:], encoding, template, name, receipt_context=context)
        batch = self.get_batch(batch_id)
        return self._import(batch_id, cancel, progress, halt) if batch['status'] == 'importing' else batch

    @staticmethod
    def _receipt_context(source, template, intent_id, cancel=None):
        from .source_records import source_hash

        digest = source_hash(source, cancel)
        payload = _json({'source_sha256': digest, 'template': template})
        return {'source_sha256': digest, 'source_generation': uuid.uuid4().hex,
                'intent_id': str(intent_id or ''), 'payload_hash': hashlib.sha256(payload.encode()).hexdigest()}

    def receipt_summary(self, batch_id):
        """Public optional receipt capability for bulk UI providers (call off the GUI thread)."""
        from .receipt_store import ReceiptStore

        store = ReceiptStore(self)
        return store.summary(batch_id) if store.exists(batch_id) else None

    @staticmethod
    def _encoding(source: Path, cancel=None) -> str:
        with source.open("rb") as stream:
            sample = stream.read(65_536)
            if sample.startswith(codecs.BOM_UTF16_LE) or sample.startswith(codecs.BOM_UTF16_BE):
                return "utf-16"
            if sample.startswith(codecs.BOM_UTF8):
                return "utf-8-sig"
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            legacy = {name: codecs.getincrementaldecoder(name)() for name in ("gb18030", "cp932")}
            bad = multibyte = 0
            while True:
                if _stopped(cancel):
                    raise InterruptedError('已取消读取来源编码，原文件保留')
                text = decoder.decode(sample, final=not sample)
                bad += text.count("\ufffd")
                multibyte += sum(ord(c) > 127 and c != "\ufffd" for c in text)
                for name, dec in list(legacy.items()):
                    try:
                        dec.decode(sample, final=not sample)
                    except UnicodeDecodeError:
                        del legacy[name]
                if not sample:
                    break
                sample = stream.read(65_536)
            # A stray byte must not turn valid UTF-8 share text into GB18030 (which can consume the URL's 'h').
            if bad <= 2 or multibyte > 4 * bad:
                return "utf-8"
            return next(iter(legacy), "utf-8")

    @staticmethod
    def _lines(stream, warnings: list | None = None) -> Iterator[str]:
        line_no = 0
        while True:
            line = stream.readline(MAX_RECORD_CHARS + 1)
            if not line:
                return
            line_no += 1
            if len(line) > MAX_RECORD_CHARS:
                while line and not line.endswith(("\r", "\n")):
                    line = stream.readline(MAX_RECORD_CHARS + 1)
                if warnings is not None and len(warnings) < 10:
                    warnings.append(f"第 {line_no} 行内容过长，超过 1 MiB，已跳过该行；请拆分后单独导入")
                yield "\ufffd\n"              # one invalid source record, never a partial/truncated URL
                continue
            yield line

    def _records(self, batch: dict, warnings: list | None = None) -> Iterator[str]:
        with Path(batch["source_path"]).open("r", encoding=batch["encoding"], errors="replace", newline="") as stream:
            lines = self._lines(stream, warnings)
            if batch["source_kind"] == "csv":
                pending = deque()
                buffered = []
                line_no, start = 0, 1
                exhausted = False
                csv.field_size_limit(MAX_RECORD_CHARS)
                while pending or not exhausted or buffered:
                    if pending:
                        number, line = pending.popleft()
                    else:
                        line = next(lines, None)
                        if line is None:
                            exhausted = True
                            if not buffered:
                                break
                            number = line_no
                        else:
                            line_no += 1
                            number = line_no
                    if line is not None:
                        if not buffered:
                            start = number
                        buffered.append((number, line))
                    try:
                        cells = next(csv.reader([s for _, s in buffered], strict=True))
                        if sum(map(len, cells)) > MAX_RECORD_CHARS:
                            raise csv.Error("record too large")
                    except csv.Error as exc:
                        if ("unexpected end of data" in str(exc) and not exhausted and len(buffered) < 64
                                and sum(len(s) for _, s in buffered) <= MAX_RECORD_CHARS):
                            continue
                        # Replay the rest: one unclosed quote cannot swallow the following good physical lines.
                        if warnings is not None and len(warnings) < 10:
                            warnings.append(f"第 {start} 行 CSV 引号或字段格式异常，已按单行提取链接")
                        yield buffered[0][1]
                        pending.extendleft(reversed(buffered[1:]))
                    except StopIteration:
                        yield ""
                    else:
                        yield "\n".join(cells)
                    buffered = []
            else:
                yield from lines

    def resume_import(self, batch_id: str, *, cancel=None,
                      progress: Callable[[dict], None] | None = None, halt=None) -> dict:
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status FROM bulk_batches WHERE id=?", (batch_id,)).fetchone()
            if row is None or row["status"] != "interrupted":
                raise ValueError("只有中断的导入可以恢复")
            self._batch_change(conn, "UPDATE bulk_batches SET status='importing',error='',updated_at=? WHERE id=?",
                         (self._now(), batch_id))
        return self._import(batch_id, cancel, progress, halt)

    def _notify(self, batch_id: str, progress) -> dict:
        result = self.get_batch(batch_id)
        if progress:
            progress(result)
        return result

    def _import(self, batch_id: str, cancel, progress, halt=None) -> dict:
        self.ensure_import_metadata()
        from .receipt_store import ReceiptStore

        if ReceiptStore(self).exists(batch_id):
            from .receipt_import import run_import

            return run_import(self, batch_id, cancel, progress, halt)
        batch = self.get_batch(batch_id)
        limit = MAX_PASTE_LINES if batch["source_kind"] == "text" else MAX_FILE_LINES
        cursor, scanned, invalid = batch["cursor"], batch["scanned"], 0
        rows: list[tuple] = []
        last_flush = cursor
        warnings: list[str] = []
        try:
            self._check_source(batch)
            self._notify(batch_id, progress)
            for cursor, text in enumerate(self._records(batch, warnings), 1):
                if cursor <= batch["cursor"]:
                    continue
                if _stopped(halt):
                    raise _Halted()
                if _stopped(cancel):
                    raise _Canceled()
                if text.strip():
                    scanned += 1
                    if scanned > limit:
                        unit = "非空行" if batch["source_kind"] != "csv" else "非空记录"
                        raise ValueError(f"本次导入超过 {limit:,} {unit}上限，整批未入队")
                    urls = extract_urls(text)
                    if not urls:
                        invalid += 1
                    for url in urls:
                        from .router import unwrap_share_url

                        url = unwrap_share_url(url)
                        # v0.17: a link classify cannot read is one 「无法识别」 line, never the end of the batch
                        route = safe_classify(url)
                        from .bt_policy import bt_disabled_reason

                        retired = bt_disabled_reason(route)
                        if retired:
                            invalid += 1
                            if retired not in warnings and len(warnings) < 10:
                                warnings.append(retired)
                            continue
                        site = None
                        if route.platform == Platform.UNKNOWN and accepts_sites():
                            from urllib.parse import urlsplit

                            try:
                                u = urlsplit(url)
                                site = (sites.registrable_domain(u.hostname or "")
                                        if u.scheme in ("http", "https") else "")
                            except ValueError:
                                site = ""
                            if site:
                                route = Route(route.url, Platform.SITES, LinkKind.SINGLE, "")
                        if (route is None or route.platform == Platform.UNKNOWN
                                or route.kind == LinkKind.UNKNOWN or route.tab):
                            invalid += 1
                            continue
                        # Exactly core.task_state._url_key, without classifying twice.
                        try:
                            key = sites.url_key(url) if site else (
                                route.key() if route.ident else url.strip().rstrip("/").lower())
                        except (ValueError, TypeError, AttributeError):
                            invalid += 1
                            continue
                        rows.append((batch_id, uuid.uuid4().hex, route.url, route.platform.value,
                                     "unknown" if site else route.kind.value, key, site))
                    # A single record can contain many links. Process them in one bounded
                    # source record (<= 1 MiB); normal one-link lines form fixed-size chunks.
                if len(rows) >= CHUNK_SIZE or cursor - last_flush >= CHUNK_SIZE:
                    self._flush(batch_id, rows, cursor, scanned, invalid)
                    rows.clear()
                    invalid = 0
                    last_flush = cursor
                    self._notify(batch_id, progress)
            self._flush(batch_id, rows, cursor, scanned, invalid)
            if _stopped(halt):
                raise _Halted()
            if _stopped(cancel):
                raise _Canceled()
            self._check_source(batch)
            with self._connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT status,accepted FROM bulk_batches WHERE id=?", (batch_id,)).fetchone()
                if row["status"] != "importing":
                    raise _Canceled()
                self._batch_change(conn, "UPDATE bulk_batches SET status=?,error=?,updated_at=? WHERE id=?",
                             (("paused" if batch["template"].get("_start_paused") else "ready")
                              if row["accepted"] else "complete", "；".join(warnings), self._now(), batch_id))
        except _Halted:
            return self.get_batch(batch_id)
        except _Canceled:
            self.cancel_batch(batch_id)
        except Exception as exc:
            self._fail_import(batch_id, str(exc))
        return self._notify(batch_id, progress)

    @staticmethod
    def _check_source(batch: dict):
        st = Path(batch["source_path"]).stat()
        if st.st_size != batch["source_size"] or st.st_mtime_ns != batch["source_mtime_ns"]:
            raise ValueError("源文件已改变，整批未入队；请重新导入")

    def _flush(self, batch_id: str, rows: list[tuple], cursor: int, scanned: int, invalid: int, *, receipt_chunk=None):
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status,platforms FROM bulk_batches WHERE id=?", (batch_id,)).fetchone()
            if row["status"] != "importing":
                raise _Canceled()
            before = conn.total_changes
            last_id = conn.execute("SELECT COALESCE(MAX(id),0) FROM bulk_items").fetchone()[0]
            conn.executemany("""INSERT OR IGNORE INTO bulk_items
                (batch_id,task_id,url,platform,kind,key,site) VALUES (?,?,?,?,?,?,?)""", rows)
            added = conn.total_changes - before
            platforms = json.loads(row["platforms"])
            for platform, count in conn.execute("SELECT platform,COUNT(*) FROM bulk_items WHERE id>? GROUP BY platform",
                                                (last_id,)):
                platforms[platform] = platforms.get(platform, 0) + count
            undecided = conn.execute("SELECT COUNT(*) FROM bulk_items WHERE id>? AND site IS NOT NULL",
                                     (last_id,)).fetchone()[0]
            self._batch_change(conn, """UPDATE bulk_batches SET cursor=?,scanned=?,accepted=accepted+?,
                pending=pending+?,duplicates=duplicates+?,invalid=invalid+?,platforms=?,
                undecided=undecided+?,updated_at=? WHERE id=?""",
                (cursor, scanned, added, added, len(rows) - added + (receipt_chunk['pre_duplicates'] if receipt_chunk else 0),
                 invalid, _json(platforms), undecided,
                 self._now(), batch_id))
            if receipt_chunk is not None:
                from .receipt_store import ReceiptStore

                ReceiptStore(self).append(conn, batch_id, cursor, receipt_chunk, rows)

    def ensure_import_metadata(self) -> None:
        self.ensure_v018_schema()
        self._has_sites_column = True
        with self._connection() as conn:
            columns = {r["name"] for r in conn.execute("PRAGMA table_info(bulk_batches)")}
            if "invalid_reasons" not in columns:
                conn.execute("ALTER TABLE bulk_batches ADD COLUMN invalid_reasons TEXT NOT NULL DEFAULT '{}'")
            if "undecided" not in columns:
                conn.execute("ALTER TABLE bulk_batches ADD COLUMN undecided INTEGER NOT NULL DEFAULT 0")

    def pending_sites(self, limit: int = 500) -> tuple[str, ...]:
        with self._connection() as conn:
            if "site" not in {r["name"] for r in conn.execute("PRAGMA table_info(bulk_items)")}:
                return ()
            return tuple(r[0] for r in conn.execute(
                "SELECT DISTINCT site FROM bulk_items WHERE site IS NOT NULL AND status='pending' LIMIT ?", (limit,)))

    def judge_site(self, item: BulkItem, route: Route | None = None, *, kind: str = "single",
                   reason: str = "") -> BulkItem:
        """Commit the bulk-thread verdict before creating a task; old versions ignore the extra batch fields."""
        from .bt_policy import require_download_supported

        if route is not None:
            require_download_supported(route)
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT kind FROM bulk_items WHERE id=?", (item.id,)).fetchone()
            if not row:
                raise ValueError("批量任务已经移除")
            if row["kind"] == "unknown":
                self._batch_change(conn, "UPDATE bulk_batches SET undecided=MAX(0,undecided-1) WHERE id=?",
                                   (item.batch_id,))
            if reason:
                row = conn.execute("SELECT invalid_reasons FROM bulk_batches WHERE id=?", (item.batch_id,)).fetchone()
                reasons = json.loads(row[0] or "{}")
                group = next((word for word in ("Meta", "登录", "浏览器指纹", "直播") if word in reason),
                             "不支持的网站")
                reasons[group] = reasons.get(group, 0) + 1
                self._batch_change(conn, "UPDATE bulk_batches SET invalid_reasons=? WHERE id=?",
                                   (_json(reasons), item.batch_id))
            if route is not None:
                changed = conn.execute("UPDATE OR IGNORE bulk_items SET url=?,platform=?,kind=?,key=?,site=NULL "
                                       "WHERE id=?", (route.url, route.platform.value, route.kind.value,
                                                     route.key(), item.id)).rowcount
                if not changed:
                    raise ValueError("同一链接已经在队列中，已保留原任务")
                item = replace(item, url=route.url, platform=route.platform.value, kind=route.kind.value,
                               key=route.key(), site="")
                batch = conn.execute("SELECT platforms FROM bulk_batches WHERE id=?", (item.batch_id,)).fetchone()
                plats = json.loads(batch[0])
                plats["sites"] = max(0, plats.get("sites", 0) - 1)
                plats[item.platform] = plats.get(item.platform, 0) + 1
                self._batch_change(conn, "UPDATE bulk_batches SET platforms=? WHERE id=?",
                                   (_json(plats), item.batch_id))
            else:
                conn.execute("UPDATE bulk_items SET kind=? WHERE id=?", (kind, item.id))
                item = replace(item, kind=kind)
            return item

    def _fail_import(self, batch_id: str, error: str):
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status FROM bulk_batches WHERE id=?", (batch_id,)).fetchone()
            if row is None or row["status"] == "canceled":
                return
            conn.execute("UPDATE bulk_items SET status='canceled' WHERE batch_id=? AND status='pending'", (batch_id,))
            self._batch_change(conn, """UPDATE bulk_batches SET status='failed',error=?,canceled=canceled+pending,
                pending=0,updated_at=? WHERE id=?""", (error[:4000], self._now(), batch_id))

    @staticmethod
    def _item(row, templates: dict | None = None) -> BulkItem:
        templates = templates if templates is not None else {}
        batch_id = row["batch_id"]
        if batch_id not in templates:
            templates[batch_id] = json.loads(row["template"])
        return BulkItem(id=row["id"], batch_id=batch_id, task_id=row["task_id"], url=row["url"],
                        platform=row["platform"], kind=row["kind"], key=row["key"], status=row["status"],
                        template=templates[batch_id], error=row["error"],
                        snapshot=json.loads(row["snapshot"]) if row["snapshot"] else None,
                        site=str(row["site"] or "") if "site" in row.keys() else "")

    def claim(self, limit: int = 100, *, exclude_keys: Iterable[str] = (), quotas: dict | None = None,
              blocked: Iterable[str] = (), resident: dict | None = None) -> list[BulkItem]:
        """Claim up to ``limit`` pending rows of ready batches, skipping ``exclude_keys`` (links active elsewhere), held
        rows and the held platforms of a batch.

        Plain (none of the v0.16 arguments): batches in creation order, file order inside a batch (v0.15).  Fair (v0.16,
        C10; any of them given): ``quotas`` {platform: rows that may still be claimed now; a platform missing from it
        is not limited}, ``blocked`` the platforms not to claim now (Scheduler.platform_states), ``resident``
        {platform: rows resident now}.  The platform with the fewest resident rows takes the next row, the batches of
        a platform take turns, and one batch's rows of a platform come in file order.  The per-platform reads seek the
        index V016_INDEX; until ensure_v016_schema built it (on the bulk thread) they scan a batch's pending rows - the
        slow path, correct but slow on a huge batch."""
        blocked = frozenset(str(p) for p in (blocked or ()))
        fair = quotas is not None or resident is not None or bool(blocked)
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            limit = self._limit(limit)
            schema = self._v016(conn)
            # (how many ready batches have rows: none means the dispatcher may sleep until woken)
            self.last_ready = conn.execute("SELECT COUNT(*) FROM bulk_batches WHERE status='ready' "
                                           "AND pending>0").fetchone()[0]
            # (v0.17: a kept connection keeps its temp table - emptied for each claim)
            conn.execute("CREATE TEMP TABLE IF NOT EXISTS blocked_keys(key TEXT PRIMARY KEY) WITHOUT ROWID")
            conn.execute("DELETE FROM blocked_keys")
            conn.executemany("INSERT OR IGNORE INTO blocked_keys(key) VALUES (?)", ((key,) for key in exclude_keys))
            if fair:
                rows = self._claim_fair(conn, limit, schema, quotas or {}, blocked, resident or {})
            else:
                rows = self._claim_plain(conn, limit, schema)
            groups: dict[str, int] = {}
            for row in rows:
                conn.execute("UPDATE bulk_items SET status='claimed' WHERE id=?", (row["id"],))
                groups[row["batch_id"]] = groups.get(row["batch_id"], 0) + 1
            now = self._now()
            for bid, count in groups.items():
                self._batch_change(conn, "UPDATE bulk_batches SET pending=pending-?,claimed=claimed+?,updated_at=? "
                                   "WHERE id=?",
                             (count, count, now, bid))
            templates = {}
            return [self._item(dict(row, status="claimed"), templates) for row in rows]

    @staticmethod
    def _held_sql(schema: dict, sites_column: bool = False) -> str:
        """The row filter that keeps held rows and the held platforms of a batch out of a claim."""
        sql = " AND i.hold=''" if schema["items_hold"] else ""
        if schema["platform_holds"]:
            site = " OR (i.platform='sites' AND h.platform='sites:'||i.site)" if sites_column else ""
            sql += (" AND NOT EXISTS(SELECT 1 FROM bulk_platform_holds h WHERE h.batch_id=i.batch_id"
                    f" AND (h.platform=i.platform{site}))")
        return sql

    def _site_column(self, conn) -> bool:
        if not self._has_sites_column:
            self._has_sites_column = "site" in {r["name"] for r in conn.execute("PRAGMA table_info(bulk_items)")}
        return self._has_sites_column

    @staticmethod
    def _platform_where(platform: str) -> tuple[str, tuple]:
        platform = str(platform)
        if platform.startswith(sites.RATE_KEY_PREFIX):
            return "platform='sites' AND site=?", (platform[len(sites.RATE_KEY_PREFIX):],)
        return "platform=?", (platform,)

    def _claim_plain(self, conn, limit: int, schema: dict) -> list[dict]:
        from .bt_policy import bt_disabled_reason

        held = self._held_sql(schema, self._site_column(conn))
        known = tuple(key for key in _registry_keys() if not bt_disabled_reason(key))
        allowed = " AND platform IN (" + ",".join("?" for _ in known) + ")"
        rows: list[dict] = []
        # Select a dispatchable batch first. A paused million-row batch must
        # never be scanned on every pump while a later small batch runs.
        for batch in conn.execute("SELECT id,template FROM bulk_batches WHERE status='ready' AND pending>0 "
                                  "ORDER BY created_at,id").fetchall():
            selected = conn.execute(f"""SELECT * FROM bulk_items i WHERE batch_id=? AND status='pending'{held}{allowed}
                AND NOT EXISTS(SELECT 1 FROM blocked_keys k WHERE k.key=i.key) ORDER BY id LIMIT ?""",
                                    (batch["id"], *known, limit - len(rows))).fetchall()
            rows.extend(dict(row, template=batch["template"]) for row in selected)
            if len(rows) == limit:
                break
        return rows

    def _claim_fair(self, conn, limit: int, schema: dict, quotas: dict, blocked: frozenset,
                    resident: dict) -> list[dict]:
        from .bt_policy import bt_disabled_reason

        known = {key for key in _registry_keys() if not bt_disabled_reason(key)}
        held_pairs: set = set()
        if schema["platform_holds"]:
            held_pairs = {(r[0], r[1]) for r in conn.execute("SELECT batch_id,platform FROM bulk_platform_holds")}

        def room(p: str) -> int:
            if p not in known and not p.startswith(sites.RATE_KEY_PREFIX):
                return 0
            q = quotas.get(p)
            return limit if q is None else max(0, _int(q))

        lanes: dict[str, list[str]] = {}         # platform -> its batches, in creation order
        templates: dict[str, str] = {}
        has_sites = self._site_column(conn)
        site_room = room("sites")
        for b in conn.execute("SELECT id,template,platforms FROM bulk_batches WHERE status='ready' AND pending>0 "
                              "ORDER BY created_at,id").fetchall():
            templates[b["id"]] = b["template"]
            try:
                platforms = json.loads(b["platforms"] or "{}")
            except ValueError:
                platforms = {}
            for p in (platforms if isinstance(platforms, dict) else {}):
                if p == "sites" and has_sites:
                    if p in blocked or (b["id"], p) in held_pairs or site_room <= 0:
                        continue
                    for row in conn.execute("SELECT DISTINCT site FROM bulk_items WHERE batch_id=? "
                                            "AND platform='sites' "
                                            "AND site IS NOT NULL AND status='pending'", (b["id"],)):
                        key = sites.RATE_KEY_PREFIX + row[0]
                        if key not in blocked and (b["id"], key) not in held_pairs and room(key) > 0:
                            lanes.setdefault(key, []).append(b["id"])
                    continue
                if p not in blocked and (b["id"], p) not in held_pairs and room(p) > 0:
                    lanes.setdefault(p, []).append(b["id"])
        rank = {p: k for k, p in enumerate(_registry_keys())}
        first = {p: (rank.get(p, len(rank)), p) for p in lanes}       # equal loads: the registry's order
        left = {p: room(p) for p in lanes}
        load = {p: max(0, _int(resident.get(p))) for p in lanes}
        turn = dict.fromkeys(lanes, 0)
        after: dict[tuple, int] = {}
        buffered: dict[tuple, list] = {}
        sql = (_LANE_SQL + self._held_sql(schema, has_sites) +
               " AND NOT EXISTS(SELECT 1 FROM blocked_keys k WHERE k.key=i.key) AND id>? ORDER BY id LIMIT ?")
        rows: list[dict] = []
        while lanes and len(rows) < limit:
            p = min(lanes, key=lambda q: (load[q], first[q]))
            batches = lanes[p]
            row = None
            while batches and row is None:
                k = turn[p] % len(batches)
                pair = (batches[k], p)
                waiting = buffered.get(pair)
                if not waiting:
                    want = max(1, min(left[p], limit - len(rows)))
                    if p.startswith(sites.RATE_KEY_PREFIX):
                        site_sql = sql.replace("AND status='pending'", "AND status='pending' AND site=?")
                        args = (pair[0], "sites", p[len(sites.RATE_KEY_PREFIX):], after.get(pair, 0),
                                min(want, site_room))
                        waiting = buffered[pair] = conn.execute(site_sql, args).fetchall()
                    else:
                        waiting = buffered[pair] = conn.execute(sql, (pair[0], p, after.get(pair, 0), want)).fetchall()
                if waiting:
                    row = waiting.pop(0)
                    after[pair] = row["id"]
                    turn[p] = (k + 1) % len(batches)
                else:
                    batches.pop(k)               # this batch has no claimable row of p left
                    turn[p] = k if k < len(batches) else 0
            if row is None:
                del lanes[p]
                continue
            rows.append(dict(row, template=templates[row["batch_id"]]))
            load[p] += 1
            left[p] -= 1
            if p.startswith(sites.RATE_KEY_PREFIX):
                site_room -= 1
                if site_room <= 0:
                    for key in [key for key in lanes if key.startswith(sites.RATE_KEY_PREFIX) and key != p]:
                        del lanes[key]
            if left[p] <= 0:
                del lanes[p]
            elif p.startswith(sites.RATE_KEY_PREFIX) and site_room <= 0:
                del lanes[p]
        return rows

    def claimed_items(self, task_ids: Iterable[str] | None = None, limit: int = 500) -> list[BulkItem]:
        sql = "SELECT i.*,b.template FROM bulk_items i JOIN bulk_batches b ON b.id=i.batch_id WHERE i.status='claimed'"
        args: list = []
        if task_ids is not None:
            ids = list(task_ids)
            if not ids:
                return []
            # Bound both SQL parameter count and the resident recovery window.
            ids = ids[:MAX_PAGE_SIZE]
            sql += " AND i.task_id IN (" + ",".join("?" for _ in ids) + ")"
            args.extend(ids)
        sql += " ORDER BY i.id LIMIT ?"
        args.append(self._limit(limit))
        with self._connection() as conn:
            templates = {}
            return [self._item(r, templates) for r in conn.execute(sql, args)]

    def get_item_by_task_id(self, task_id: str) -> BulkItem | None:
        with self._connection() as conn:
            row = conn.execute("SELECT i.*,b.template FROM bulk_items i JOIN bulk_batches b "
                               "ON b.id=i.batch_id WHERE i.task_id=?",
                               (task_id,)).fetchone()
            return self._item(row) if row else None

    def count_active(self) -> int:
        return self.counts()["claimed"]

    def contains_key(self, key: str) -> bool:
        with self._connection() as conn:
            return conn.execute("SELECT 1 FROM bulk_items WHERE key=? AND status IN ('pending','claimed') LIMIT 1",
                                (key,)).fetchone() is not None

    def has_active(self, url: str) -> bool:
        route = classify(url)
        key = (route.key() if route.ident else url.strip().rstrip("/").lower()) if route.platform != Platform.UNKNOWN \
            else sites.url_key(url)
        return self.contains_key(key)

    def batch_status(self, batch_id: str) -> str:
        with self._connection() as conn:
            row = conn.execute("SELECT status FROM bulk_batches WHERE id=?", (batch_id,)).fetchone()
            return row[0] if row else ""

    def pause_ready_batches(self) -> int:
        with self._connection() as conn:
            return self._batch_change(conn, "UPDATE bulk_batches SET status='paused',updated_at=? WHERE status='ready'",
                                (self._now(),)).rowcount

    def save_state(self, item_id: int, snapshot: dict):
        with self._connection() as conn:
            conn.execute("UPDATE bulk_items SET snapshot=? WHERE id=?", (_snapshot(snapshot), item_id))

    def settle(self, item_id: int, status: str, error: str = "", snapshot: dict | None = None, *,
               streak: tuple | None = None) -> bool:
        """A claimed row ends with ``status``.  v0.17 ``streak``: ``(batch_id, platform, refusal, n)`` - the breaker's
        run of that batch's platform after this row (n 0: no run), written in the same transaction (with the v0.17
        tables only)."""
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"Not a terminal bulk status: {status}")
        return self._transition(item_id, status, error, snapshot, streak)

    def release(self, item_id: int) -> bool:
        return self._transition(item_id, "pending", "", None)

    def _transition(self, item_id: int, status: str, error: str, snapshot: dict | None,
                    streak: tuple | None = None) -> bool:
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT i.status,i.batch_id,b.status AS batch_status FROM bulk_items i "
                               "JOIN bulk_batches b ON b.id=i.batch_id WHERE i.id=?",
                               (item_id,)).fetchone()
            if streak is not None and self._v017(conn):
                self._write_streak(conn, *streak)
            if not row or row["status"] != "claimed":
                return False
            if status == "pending" and row["batch_status"] == "canceled":
                status = "canceled"
            conn.execute("UPDATE bulk_items SET status=?,error=?,snapshot=COALESCE(?,snapshot) WHERE id=?",
                         (status, error[:4000], _snapshot(snapshot), item_id))
            self._batch_change(conn, f"UPDATE bulk_batches SET claimed=claimed-1,{status}={status}+1,updated_at=? "
                               "WHERE id=?",
                         (self._now(), row["batch_id"]))
            self._complete(conn, row["batch_id"])
            return True

    def _complete(self, conn, batch_id: str):
        self._batch_change(conn, """UPDATE bulk_batches SET status='complete' WHERE id=? AND status='ready'
                        AND pending=0 AND claimed=0""", (batch_id,))

    def pause_batch(self, batch_id: str) -> list[str]:
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._batch_change(conn, "UPDATE bulk_batches SET status='paused',updated_at=? "
                               "WHERE id=? AND status='ready'",
                         (self._now(), batch_id))
            return [r[0] for r in conn.execute("SELECT task_id FROM bulk_items WHERE batch_id=? AND status='claimed'",
                                              (batch_id,))]

    def resume_batch(self, batch_id: str) -> list[str]:
        """「继续」 of a paused batch (also one held at start-up: the hold ends with it).  Returns its claimed tasks."""
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            hold = ",hold=''" if self._v016(conn)["batches_hold"] else ""
            self._batch_change(conn, f"UPDATE bulk_batches SET status='ready'{hold},updated_at=? "
                               "WHERE id=? AND status='paused'",
                         (self._now(), batch_id))
            self._complete(conn, batch_id)
            return [r[0] for r in conn.execute("SELECT task_id FROM bulk_items WHERE batch_id=? AND status='claimed'",
                                              (batch_id,))]

    def cancel_batch(self, batch_id: str) -> list[str]:
        """Cancel a batch now (every chunk, see ``begin_op``); returns its claimed rows' task ids."""
        state = self.begin_op(batch_id, "cancel")
        if state is None:
            return []
        self.run_op(state)
        return list(state["claimed"])

    def recover_claims(self, active_task_ids: Iterable[str] = ()) -> int:
        """Call once at app startup, before starting import/dispatch workers."""
        active = set(active_task_ids)
        recovered = 0
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # A source/checkpoint pair remains available for explicit resume_import.
            self._batch_change(conn, "UPDATE bulk_batches SET status='interrupted',"
                               "error='导入被中断，可恢复',updated_at=? "
                               "WHERE status='importing'",
                         (self._now(),))
            # Only the bounded scheduler window can be claimed, never the million-row backlog.
            for row in conn.execute("SELECT i.id,i.task_id,i.batch_id,i.snapshot,b.status AS batch_status "
                                    "FROM bulk_items i JOIN bulk_batches b ON b.id=i.batch_id "
                                    "WHERE i.status='claimed'").fetchall():
                if row["task_id"] in active:
                    continue
                snapshot = json.loads(row["snapshot"]) if row["snapshot"] else {}
                saved_status = snapshot.get("status", "queued")
                if saved_status in (*TERMINAL_STATUSES, "need_login", "need_verify"):
                    # The worker already ended and its terminal checkpoint committed;
                    # a crash between forget() and settle() must not run it again.
                    status = "failed" if saved_status in ("need_login", "need_verify") else saved_status
                elif row["batch_status"] == "canceled":
                    status = "canceled"
                else:
                    status = "pending"
                    snapshot["interrupted"] = True
                    # Even a snapshot-less/newly-queued claim might already have saved
                    # files before the first periodic checkpoint. Force the existing
                    # TaskState.from_dict running->queued full-rescan/counter reset.
                    if saved_status in ("queued", "running"):
                        snapshot["status"] = "running"
                error = str(snapshot.get("message") or "")[:4000] if status in TERMINAL_STATUSES else ""
                conn.execute("UPDATE bulk_items SET status=?,snapshot=?,error=? WHERE id=?",
                             (status, _snapshot(snapshot), error, row["id"]))
                self._batch_change(conn, f"UPDATE bulk_batches SET claimed=claimed-1,{status}={status}+1,updated_at=? "
                                   "WHERE id=?",
                             (self._now(), row["batch_id"]))
                self._complete(conn, row["batch_id"])
                recovered += 1
        return recovered

    def repair_media_selection(self, batch_id: str, images: bool, videos: bool, *extra: bool) -> bool:
        """Repair four empty types; old two-flag callers only change image/video."""
        selection = (bool(images), bool(videos), *extra)
        if len(selection) not in (2, 4) or any(type(value) is not bool for value in selection):
            raise ValueError('媒体选择无效')
        if not any(selection):
            return False
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT template FROM bulk_batches WHERE id=?", (batch_id,)).fetchone()
            if not row:
                return False
            template = json.loads(row["template"])
            changed = False
            for platform, spec in template.get("platforms", {}).items():
                options = spec.get("options", {})
                if platform != "bt" and _repair_empty_media(options, selection):
                    changed = True
            if changed:
                now = self._now()
                keep = self._keep_hold(conn)
                self._batch_change(conn, f"UPDATE bulk_batches SET template=?,updated_at=?{keep} WHERE id=?",
                             (_json(template), now, *((now,) if keep else ()), batch_id))
            return changed

    def retry_failed(self, batch_id: str, *, platform: str | None = None) -> int:
        """Failed rows of a batch go back to pending (``platform``: that platform's only); returns how many.  v0.17:
        chunk by chunk (``begin_op``), one set-based UPDATE each."""
        state = self.begin_op(batch_id, "retry", platform)
        if state is None:
            return 0
        self.run_op(state)
        return int(state["done"])

    # ---------------------------------------------------------------- v0.17 chunked operations (module docstring)
    def ensure_op_metadata(self) -> None:
        """Audit data-7: one additive REAL column; the frozen v0.17 DDL/return values remain unchanged."""
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._v017(conn):
                return
            if "batch_updated" not in {r["name"] for r in conn.execute("PRAGMA table_info(bulk_ops)")}:
                conn.execute("ALTER TABLE bulk_ops ADD COLUMN batch_updated REAL NOT NULL DEFAULT 0")
        self._op_stamp_ready = True

    def _batch_change(self, conn, sql, args=()):
        """Keep an operation's stamp in step with this version's own batch changes, in the same transaction.

        A mismatching stamp is deliberately left alone: a rollback/other writer changed that batch already.
        """
        if self._op_stamp_ready is None:
            self._op_stamp_ready = "batch_updated" in {r["name"] for r in conn.execute("PRAGMA table_info(bulk_ops)")}
        valid = []
        if self._op_stamp_ready:
            valid = conn.execute("SELECT o.batch_id,o.batch_updated FROM bulk_ops o JOIN bulk_batches b "
                                 "ON b.id=o.batch_id WHERE o.batch_updated=b.updated_at").fetchall()
        result = conn.execute(sql, args)
        for bid, stamp in valid:
            conn.execute("UPDATE bulk_ops SET batch_updated=(SELECT updated_at FROM bulk_batches WHERE id=?) "
                         "WHERE batch_id=? AND batch_updated=? AND EXISTS(SELECT 1 FROM bulk_batches "
                         "WHERE id=? AND updated_at<>?)", (bid, bid, stamp, bid, stamp))
        return result

    def begin_op(self, batch_id: str, op: str, platform: str | None = None) -> dict | None:
        """Start the chunked operation ``op`` (one of ``BULK_OPS``) of a batch; None when the batch refuses it (as in
        v0.16: 移除 of a batch that imports, runs or has claimed rows; 重试 of a batch that is not ready / paused /
        complete).  Returns the state ``step_op`` goes on with: ``batch_id``, ``op``, ``platform``, ``cursor``,
        ``done`` / ``total`` (rows), ``claimed`` (取消: the task ids of the claimed rows; they end with their worker),
        ``finished``.  取消 / 移除 stop the claims at once (the batch is 'canceled' from here)."""
        if op not in BULK_OPS:
            raise ValueError(f"unknown bulk operation: {op}")
        self.ensure_op_metadata()
        now = self._now()
        state = {"batch_id": batch_id, "op": op, "platform": platform, "cursor": 0, "done": 0, "total": 0,
                 "claimed": [], "finished": False, "source": None, "marked": False}
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status,pending,failed,accepted,claimed,source_kind,source_path,updated_at "
                               "FROM bulk_batches WHERE id=?", (batch_id,)).fetchone()
            if op == "cancel":
                state["claimed"] = [r[0] for r in conn.execute(
                    "SELECT task_id FROM bulk_items WHERE batch_id=? AND status='claimed'", (batch_id,))]
                # (no row: nothing to do, as v0.16's cancel)
                self._batch_change(conn, "UPDATE bulk_batches SET status='canceled',updated_at=? WHERE id=?",
                                   (now, batch_id))
                state["total"] = int(row["pending"]) if row else 0
            elif op == "delete":
                if not row or row["claimed"] or row["status"] in ("importing", "ready"):
                    return None
                self._batch_change(conn, "UPDATE bulk_batches SET status='canceled',updated_at=? WHERE id=?",
                                   (now, batch_id))
                state["total"] = int(row["accepted"])
                state["source"] = (row["source_kind"], row["source_path"])
            else:
                if not row or row["status"] not in ("ready", "paused", "complete"):
                    return None
                if platform is None:
                    state["total"] = int(row["failed"])
                else:
                    clause, values = self._platform_where(platform)
                    state["total"] = int(conn.execute("SELECT COUNT(*) FROM bulk_items WHERE batch_id=? AND " + clause +
                                                      " AND status='failed'", (batch_id, *values)).fetchone()[0])
            if not row:
                state["finished"] = True
                return state
            if self._v017(conn) and not (op == "retry" and platform is not None):
                # (a platform's retry is not marked: no column for it - each of its chunks is whole on its own)
                stamp = conn.execute("SELECT updated_at FROM bulk_batches WHERE id=?", (batch_id,)).fetchone()[0]
                conn.execute("INSERT OR REPLACE INTO bulk_ops(batch_id,op,cursor,started,batch_updated) "
                             "VALUES (?,?,0,?,?)",
                             (batch_id, op, now, stamp))
                state["marked"] = True
            state["chunked"] = self._v017(conn)
        return state

    def step_op(self, state: dict, rows: int | None = None) -> bool:
        """One chunk (at most ``rows`` rows, one transaction) of an operation ``begin_op`` started; True when it is
        finished (its bulk_ops mark is gone).  Without the v0.17 tables the whole operation is one chunk."""
        if state.get("finished"):
            return True
        if not state.get("chunked", True):
            rows = 1 << 62
        rows = max(1, int(OP_CHUNK_ROWS if rows is None else rows))
        op, batch_id = state["op"], state["batch_id"]
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if op == "retry":
                finished = self._retry_chunk(conn, state, rows)
            elif op == "cancel" or self._has_pending(conn, batch_id):
                finished = self._cancel_chunk(conn, state, rows) and op == "cancel"
            else:
                finished = self._delete_chunk(conn, state, rows)
            if self._v017(conn) and state.get("marked"):
                if finished:
                    conn.execute("DELETE FROM bulk_ops WHERE batch_id=? AND op=?", (batch_id, op))
                else:
                    conn.execute("UPDATE bulk_ops SET cursor=? WHERE batch_id=? AND op=?",
                                 (state["cursor"], batch_id, op))
        if finished:
            state["finished"] = True
            source = state.get("source")
            if op == "delete":
                self.sources_manifest(batch_id).unlink(missing_ok=True)
                durable.bak_path(self.sources_manifest(batch_id)).unlink(missing_ok=True)
            if op == "delete" and source and source[0] == "text":
                path = Path(source[1])
                if path.parent.resolve() == self.sources_dir.resolve():
                    path.unlink(missing_ok=True)
        return finished

    def run_op(self, state: dict, *, timeout: float | None = None, rows: int | None = None) -> dict:
        """Every chunk of an operation, one after another (or until optional monotonic ``timeout``); returns ``state``."""
        deadline = None if timeout is None else self._monotonic() + max(0.0, float(timeout))
        while not self.step_op(state, rows=rows):
            if deadline is not None and self._monotonic() + CLOCK_TOLERANCE >= deadline:
                break
        return state

    def begin_control_retry(self, batch_id: str, platform: str | None, generation: int,
                            media_selection=None) -> tuple[dict, tuple | None] | None:
        """New runtime request, old retry/mark schema. Preparation and optional media repair commit together."""
        self.ensure_op_metadata()
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if generation != self._generation:
                from .bulk_control import ControlStaleError
                raise ControlStaleError('队列已换代')
            row = conn.execute('SELECT status,template,failed,updated_at FROM bulk_batches WHERE id=?',
                               (batch_id,)).fetchone()
            if not row or row['status'] not in ('ready', 'paused', 'complete'):
                return None
            if conn.execute('SELECT 1 FROM bulk_ops WHERE batch_id=?', (batch_id,)).fetchone():
                return None
            if media_selection and any(media_selection):
                template = json.loads(row['template'])
                changed = False
                for p, spec in template.get('platforms', {}).items():
                    options = spec.get('options', {})
                    if p != 'bt' and _repair_empty_media(options, media_selection):
                        changed = True
                if changed:
                    self._batch_change(conn, 'UPDATE bulk_batches SET template=?,updated_at=? WHERE id=?',
                                       (_json(template), self._now(), batch_id))
            clause, values = self._platform_where(platform) if platform else ('1', ())
            total = conn.execute("SELECT COUNT(*) FROM bulk_items WHERE batch_id=? AND status='failed' AND "
                                 + clause, (batch_id, *values)).fetchone()[0]
            marked = platform is None and self._v017(conn)
            now = self._now()
            if marked:
                stamp = conn.execute('SELECT updated_at FROM bulk_batches WHERE id=?', (batch_id,)).fetchone()[0]
                conn.execute("INSERT INTO bulk_ops(batch_id,op,cursor,started,batch_updated) VALUES (?,'retry',0,?,?)",
                             (batch_id, now, stamp))
            state = dict(batch_id=batch_id, op='retry', platform=platform, cursor=0, done=0, total=int(total),
                         claimed=[], finished=False, source=None, marked=marked, chunked=self._v017(conn))
        return state, ('retry', now) if marked else None

    def step_control_retry(self, state: dict, generation: int, identity: tuple | None) -> bool:
        """Keep runtime cursor/counts unchanged if the chunk's commit fails."""
        from .bulk_control import ControlStaleError

        working = dict(state)
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if generation != self._generation:
                raise ControlStaleError('队列已换代')
            batch = conn.execute('SELECT updated_at FROM bulk_batches WHERE id=?', (state['batch_id'],)).fetchone()
            row = conn.execute('SELECT op,started,cursor,batch_updated FROM bulk_ops WHERE batch_id=?',
                               (state['batch_id'],)).fetchone()
            if (not batch or (tuple(row)[:2] if row else None) != identity
                    or row and (row['cursor'] != state['cursor']
                                or abs(float(row['batch_updated']) - float(batch[0])) > CLOCK_TOLERANCE)):
                raise ControlStaleError('重试断点已变化')
            finished = self._retry_chunk(conn, working, OP_CHUNK_ROWS)
            if state['marked']:
                if finished:
                    conn.execute("DELETE FROM bulk_ops WHERE batch_id=? AND op='retry' AND started=?",
                                 (state['batch_id'], identity[1]))
                else:
                    conn.execute("UPDATE bulk_ops SET cursor=? WHERE batch_id=? AND op='retry' AND started=?",
                                 (working['cursor'], state['batch_id'], identity[1]))
        working['finished'] = bool(finished)
        state.update(working)
        return bool(finished)

    def stop_control_retry(self, state: dict, generation: int, identity: tuple | None) -> bool:
        """Pause and remove ONLY this retry's remaining mark in one transaction. No in-memory mutation on failure."""
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if generation != self._generation:
                from .bulk_control import ControlStaleError
                raise ControlStaleError('队列已换代')
            batch = conn.execute('SELECT status,updated_at FROM bulk_batches WHERE id=?',
                                 (state['batch_id'],)).fetchone()
            if not batch or batch['status'] not in ('ready', 'paused', 'complete'):
                return False
            mark = conn.execute('SELECT op,started,cursor,batch_updated FROM bulk_ops WHERE batch_id=?',
                                (state['batch_id'],)).fetchone()
            actual = (mark['op'], mark['started']) if mark else None
            if actual != identity:
                return False
            if state.get('marked') and (mark is None or mark['op'] != 'retry'
                    or mark['cursor'] != state['cursor']
                    or abs(float(mark['batch_updated']) - float(batch['updated_at'])) > CLOCK_TOLERANCE):
                return False
            self._batch_change(conn, "UPDATE bulk_batches SET status='paused',updated_at=? WHERE id=?",
                               (self._now(), state['batch_id']))
            if state.get('marked'):
                conn.execute('DELETE FROM bulk_ops WHERE batch_id=? AND op=? AND started=?',
                             (state['batch_id'], *identity))
        return True

    def control_user_hold(self, batch_id: str, platform: str, paused: bool, generation: int) -> int | None:
        """Change a user reason only; return affected hold records, None for a stale/missing batch."""
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if generation != self._generation:
                return None
            row = conn.execute('SELECT status FROM bulk_batches WHERE id=?', (batch_id,)).fetchone()
            if not row or row[0] not in ('ready', 'paused', 'complete'):
                return None
            if paused:
                return self._insert_platform_hold(conn, batch_id, platform, 'user', now=self._now())
            return conn.execute("DELETE FROM bulk_platform_holds WHERE batch_id=? AND platform=? AND reason='user'",
                                (batch_id, platform)).rowcount

    @staticmethod
    def _has_pending(conn, batch_id: str) -> bool:
        return conn.execute("SELECT 1 FROM bulk_items WHERE batch_id=? AND status='pending' LIMIT 1",
                            (batch_id,)).fetchone() is not None

    def _cancel_chunk(self, conn, state: dict, rows: int) -> bool:
        """Pending rows of the batch -> canceled, with their counts (取消, and 移除's first part).  True when none is
        left."""
        batch_id = state["batch_id"]
        ids = [r[0] for r in conn.execute("SELECT id FROM bulk_items WHERE batch_id=? AND status='pending' AND id>? "
                                          "ORDER BY id LIMIT ?", (batch_id, state["cursor"], rows))]
        if ids:
            hold = ",hold=''" if self._v016(conn)["items_hold"] else ""
            n = conn.execute(f"UPDATE bulk_items SET status='canceled'{hold} WHERE batch_id=? AND status='pending' "
                             "AND id>? AND id<=?", (batch_id, state["cursor"], ids[-1])).rowcount
            self._batch_change(conn, "UPDATE bulk_batches SET canceled=canceled+?,pending=MAX(0,pending-?),"
                               "updated_at=? "
                               "WHERE id=?",
                         (n, n, self._now(), batch_id))
            state["cursor"] = ids[-1]
            if state["op"] == "cancel":
                state["done"] += n
        if len(ids) >= rows:
            return False
        if self._has_pending(conn, batch_id):
            state["cursor"] = 0                     # (a row went back to pending behind the cursor: once more)
            return False
        # (as v0.16: whatever the count still says is canceled)
        self._batch_change(conn, "UPDATE bulk_batches SET canceled=canceled+pending,pending=0,updated_at=? WHERE id=?",
                     (self._now(), batch_id))
        return True

    def _delete_chunk(self, conn, state: dict, rows: int) -> bool:
        """The rows of the batch go, then (the last chunk) the batch row itself (移除).  True when it is gone."""
        batch_id = state["batch_id"]
        ids = [r[0] for r in conn.execute("SELECT id FROM bulk_items WHERE batch_id=? ORDER BY id LIMIT ?",
                                          (batch_id, rows))]
        if ids:
            n = conn.execute("DELETE FROM bulk_items WHERE batch_id=? AND id<=?", (batch_id, ids[-1])).rowcount
            state["cursor"] = ids[-1]
            state["done"] += n
        if len(ids) >= rows:
            return False
        conn.execute("DELETE FROM bulk_batches WHERE id=?", (batch_id,))
        return True

    def _retry_chunk(self, conn, state: dict, rows: int) -> bool:
        """Failed rows -> pending in one UPDATE (a row whose link is active elsewhere stays failed, with a note), the
        counts in the same transaction (重试失败).  True when none is left or the batch may not retry any more."""
        batch_id, platform = state["batch_id"], state["platform"]
        batch = conn.execute("SELECT status FROM bulk_batches WHERE id=?", (batch_id,)).fetchone()
        if not batch or batch["status"] not in ("ready", "paused", "complete"):
            return True
        clause, values = self._platform_where(platform) if platform is not None else ("", ())
        where = "batch_id=? AND status='failed' AND id>?" + (" AND " + clause if clause else "")
        args: tuple = (batch_id, state["cursor"], *values)
        ids = [r[0] for r in conn.execute(f"SELECT id FROM bulk_items WHERE {where} ORDER BY id LIMIT ?",
                                          (*args, rows))]
        if not ids:
            return True
        n = conn.execute(f"UPDATE OR IGNORE bulk_items SET status='pending',error='' WHERE {where} AND id<=?",
                         (*args, ids[-1])).rowcount
        if n < len(ids):
            conn.execute(f"UPDATE bulk_items SET error='{RETRY_CONFLICT}' WHERE {where} AND id<=?",
                         (*args, ids[-1]))
        if n:
            now = self._now()
            keep = self._keep_hold(conn)
            self._batch_change(conn, "UPDATE bulk_batches SET failed=MAX(0,failed-?),pending=pending+?,status=?,"
                         f"updated_at=?{keep} WHERE id=?",
                         (n, n, "paused" if batch["status"] == "paused" else "ready", now,
                          *((now,) if keep else ()), batch_id))
            if self._v017(conn):
                conn.execute("DELETE FROM bulk_told WHERE batch_id=?", (batch_id,))   # (its end may be told again)
        state["cursor"] = ids[-1]
        state["done"] += n
        return len(ids) < rows

    def unfinished_ops(self) -> list[dict]:
        """The operations a killed program left unfinished (bulk_ops), as ``begin_op`` states to go on with."""
        out: list[dict] = []
        self.ensure_op_metadata()
        with self._connection() as conn:
            if not self._v017(conn):
                return out
            for r in conn.execute("SELECT o.batch_id,o.op,o.cursor,o.batch_updated,b.updated_at,b.status,"
                                  "b.pending,b.failed,b.accepted,b.source_kind,"
                                  "b.source_path FROM bulk_ops o JOIN bulk_batches b ON b.id=o.batch_id "
                                  "ORDER BY o.started").fetchall():
                if (r["op"] == "retry" and r["batch_updated"] <= 0
                        or r["batch_updated"] > 0 and abs(r["updated_at"] - r["batch_updated"]) > CLOCK_TOLERANCE
                        or r["op"] in ("cancel", "delete") and r["status"] != "canceled"):
                    conn.execute("DELETE FROM bulk_ops WHERE batch_id=?", (r["batch_id"],))
                    _log.warning("批次 %s 的旧操作无法确认仍适用，不再自动继续；失败链接保留，可在批量管理重试",
                                 r["batch_id"])
                    continue
                total = {"cancel": r["pending"], "retry": r["failed"], "delete": r["accepted"]}[r["op"]]
                if r["op"] == "retry":
                    total = conn.execute("SELECT COUNT(*) FROM bulk_items WHERE batch_id=? AND status='failed' "
                                         "AND id>?", (r["batch_id"], r["cursor"])).fetchone()[0]
                elif r["op"] == "delete":
                    total = conn.execute("SELECT COUNT(*) FROM bulk_items WHERE batch_id=?",
                                         (r["batch_id"],)).fetchone()[0]
                out.append({"batch_id": r["batch_id"], "op": r["op"], "platform": None,
                            "cursor": int(r["cursor"]) if r["op"] != "delete" else 0, "done": 0, "total": int(total),
                            "claimed": [], "finished": False, "chunked": True, "marked": True,
                            "remaining_only": True,
                            "source": (r["source_kind"], r["source_path"]) if r["op"] == "delete" else None})
        return out

    # ---------------------------------------------------------------- v0.17 what the dispatcher remembers
    def _v017(self, conn) -> bool:
        """Every v0.17 table exists (remembered: they never go away)."""
        if not self._v017_all:
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self._v017_all = all(t in names for t in V017_TABLES)
        return self._v017_all

    @staticmethod
    def _write_streak(conn, batch_id: str, platform: str, refusal: str, n: int) -> None:
        if int(n) > 0:
            conn.execute("INSERT INTO bulk_streak(batch_id,platform,refusal,n) SELECT ?,?,?,? "
                         "WHERE EXISTS(SELECT 1 FROM bulk_batches WHERE id=?) "
                         "ON CONFLICT(batch_id,platform) DO UPDATE SET refusal=excluded.refusal,n=excluded.n",
                         (batch_id, platform, str(refusal), int(n), batch_id))
        else:
            conn.execute("DELETE FROM bulk_streak WHERE batch_id=? AND platform=?", (batch_id, platform))

    def bulk_state(self) -> dict:
        """What the dispatcher wrote before a restart: ``runtime`` {platform: (last_start, gap)}, ``streak``
        {(batch_id, platform): (refusal, n)}, ``told`` {batch ids}.  All empty without the v0.17 tables."""
        out: dict = {"runtime": {}, "streak": {}, "told": set()}
        with self._connection() as conn:
            if not self._v017(conn):
                return out
            for p, last, gap in conn.execute("SELECT platform,last_start,gap FROM bulk_runtime"):
                out["runtime"][p] = (float(last), float(gap))
            for bid, p, refusal, n in conn.execute("SELECT batch_id,platform,refusal,n FROM bulk_streak WHERE n>0"):
                out["streak"][(bid, p)] = (str(refusal), int(n))
            out["told"] = {r[0] for r in conn.execute("SELECT batch_id FROM bulk_told")}
        return out

    def note_start(self, platform: str, last_start: float, gap: float, day: str | None = None) -> int:
        """A paced bulk row of ``platform`` started: its pacing (bulk_runtime) and - with ``day`` - the day's start
        count (bulk_daily, as ``add_daily``) in one transaction.  Returns the day's total (0 without ``day``)."""
        total = 0
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if self._v017(conn):
                conn.execute("INSERT INTO bulk_runtime(platform,last_start,gap) VALUES (?,?,?) ON CONFLICT(platform) "
                             "DO UPDATE SET last_start=excluded.last_start,gap=excluded.gap",
                             (str(platform), float(last_start), float(gap)))
            if day and self._v016(conn)["daily"]:
                try:
                    old = time.strftime("%Y-%m-%d", time.localtime(time.mktime(time.strptime(day, "%Y-%m-%d"))
                                                                   - 8 * 86400))
                except (TypeError, ValueError, OverflowError):
                    old = ""
                conn.execute("INSERT INTO bulk_daily(platform,day,n) VALUES (?,?,1) "
                             "ON CONFLICT(platform,day) DO UPDATE SET n=n+1", (platform, day))
                if old:
                    conn.execute("DELETE FROM bulk_daily WHERE day<?", (old,))
                total = int(conn.execute("SELECT n FROM bulk_daily WHERE platform=? AND day=?",
                                         (platform, day)).fetchone()[0])
        return total

    def mark_told(self, batch_id: str, at: float | None = None) -> None:
        """The end of ``batch_id`` was told (bulk_told): a restart does not tell it again."""
        with self._connection() as conn:
            if self._v017(conn):
                conn.execute("INSERT OR REPLACE INTO bulk_told(batch_id,at) SELECT ?,? "
                             "WHERE EXISTS(SELECT 1 FROM bulk_batches WHERE id=?)",
                             (batch_id, self._now() if at is None else float(at), batch_id))

    def clear_streak(self, batch_id: str | None = None, platform: str | None = None) -> None:
        """The breaker's runs end (a batch's platform lifted, a login saved): their rows go."""
        with self._connection() as conn:
            if not self._v017(conn):
                return
            where, args = [], []
            if batch_id is not None:
                where.append("batch_id=?")
                args.append(batch_id)
            if platform is not None:
                if platform == "sites":
                    where.append("(platform=? OR platform LIKE 'sites:%')")
                else:
                    where.append("platform=?")
                args.append(platform)
            conn.execute("DELETE FROM bulk_streak" + (" WHERE " + " AND ".join(where) if where else ""), args)

    # ------------------------------------------------------------------ v0.16 (contract C10)
    def ensure_v016_schema(self) -> tuple[str, ...]:
        """Add v0.16's schema when it is missing and return what was added: the columns ``bulk_items.hold`` /
        ``bulk_batches.hold`` (TEXT NOT NULL DEFAULT '': no row is rewritten), the tables bulk_platform_holds
        (batch_id, platform, reason, since) and bulk_daily (platform, day, n), then - in a transaction of its own,
        seconds on a million rows - the index ``V016_INDEX`` (batch_id, platform, status, id).  Call it on the bulk
        thread only.  v0.15 opens such a database as before (it names its columns and ignores the rest)."""
        made: list[str] = []
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for table in ("bulk_items", "bulk_batches"):
                if "hold" not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN hold TEXT NOT NULL DEFAULT ''")
                    made.append(f"{table}.hold")
            # (not reported: when a start-up hold was set - a batch v0.15 paused or resumed since is the user's own)
            if "hold_at" not in {r["name"] for r in conn.execute("PRAGMA table_info(bulk_batches)")}:
                conn.execute("ALTER TABLE bulk_batches ADD COLUMN hold_at REAL NOT NULL DEFAULT 0")
                self._batch_change(conn, "UPDATE bulk_batches SET hold_at=updated_at WHERE hold='startup'")
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "bulk_platform_holds" not in tables:
                conn.execute("""CREATE TABLE bulk_platform_holds (
                    batch_id TEXT NOT NULL REFERENCES bulk_batches(id) ON DELETE CASCADE,
                    platform TEXT NOT NULL, reason TEXT NOT NULL, since REAL NOT NULL,
                    PRIMARY KEY (batch_id, platform, reason)) WITHOUT ROWID""")
                made.append("bulk_platform_holds")
            if "bulk_daily" not in tables:
                conn.execute("""CREATE TABLE bulk_daily (
                    platform TEXT NOT NULL, day TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (platform, day)) WITHOUT ROWID""")
                made.append("bulk_daily")
        with self._connection() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (V016_INDEX,)).fetchone():
                conn.execute(f"CREATE INDEX IF NOT EXISTS {V016_INDEX} ON bulk_items(batch_id, platform, status, id)")
                made.append(V016_INDEX)
            # (not reported: a small partial index of the held rows, so counting them never scans a batch)
            conn.execute(f"CREATE INDEX IF NOT EXISTS {HELD_INDEX} ON bulk_items(batch_id, platform, id) "
                         "WHERE hold<>''")
        return tuple(made)

    # ------------------------------------------------------------------ v0.17 (contract C9)
    def ensure_v017_schema(self) -> tuple[str, ...]:
        """Add v0.17's tables when they are missing and return the names of those added (``V017_TABLES`` order).
        ``ensure_v016_schema`` and what it returns are untouched; call this one on the bulk thread too.  v0.16 and
        v0.15 open such a database as before: they never name these tables, and a batch they delete takes its rows
        of bulk_streak / bulk_told / bulk_ops along (ON DELETE CASCADE).

        * ``bulk_runtime``: one row per paced platform - ``last_start`` (wall clock of the last row started) and
          ``gap`` (the seconds drawn for the next one), so the first paced row after a restart still waits;
        * ``bulk_streak``: per batch and platform the last final ``refusal`` and how many came in a row (``n``), so
          the fifth one after a restart still holds the platform;
        * ``bulk_told``: the batches whose completion was told (``at``);
        * ``bulk_ops``: at most one unfinished chunked operation per batch - ``op`` one of ``BULK_OPS``, ``cursor``
          (the id of the last bulk_items row handled, 0 = none yet), ``started``.  The next start goes on from it."""
        ddl = {
            "bulk_runtime": """CREATE TABLE bulk_runtime (
                platform TEXT NOT NULL PRIMARY KEY, last_start REAL NOT NULL DEFAULT 0,
                gap REAL NOT NULL DEFAULT 0) WITHOUT ROWID""",
            "bulk_streak": """CREATE TABLE bulk_streak (
                batch_id TEXT NOT NULL REFERENCES bulk_batches(id) ON DELETE CASCADE, platform TEXT NOT NULL,
                refusal TEXT NOT NULL DEFAULT '', n INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (batch_id, platform)) WITHOUT ROWID""",
            "bulk_told": """CREATE TABLE bulk_told (
                batch_id TEXT NOT NULL PRIMARY KEY REFERENCES bulk_batches(id) ON DELETE CASCADE,
                at REAL NOT NULL) WITHOUT ROWID""",
            "bulk_ops": """CREATE TABLE bulk_ops (
                batch_id TEXT NOT NULL PRIMARY KEY REFERENCES bulk_batches(id) ON DELETE CASCADE,
                op TEXT NOT NULL CHECK(op IN ('cancel', 'delete', 'retry')),
                cursor INTEGER NOT NULL DEFAULT 0, started REAL NOT NULL) WITHOUT ROWID""",
        }
        made: list[str] = []
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for name in V017_TABLES:
                if name not in tables:
                    conn.execute(ddl[name])
                    made.append(name)
        return tuple(made)

    # ------------------------------------------------------------------ v0.18 (contract C6)
    def ensure_v018_schema(self) -> tuple[str, ...]:
        """Add v0.18's schema when it is missing and return what was added (``V018_COLUMNS``, then ``V018_INDEX``):
        the column ``bulk_items.site`` (TEXT, NULL = not a 「其他网站」 row: no row is rewritten), then - in a
        transaction of its own - the partial index ``V018_INDEX`` (batch_id, platform, site, status) of the rows that
        have a site (a query uses it when it says ``site=?`` or ``site IS NOT NULL``).  ``ensure_v016_schema`` /
        ``ensure_v017_schema`` and what they return are untouched; call it on the bulk thread only.  v0.17 opens such
        a database as before (it names its columns)."""
        made: list[str] = []
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if "site" not in {r["name"] for r in conn.execute("PRAGMA table_info(bulk_items)")}:
                conn.execute("ALTER TABLE bulk_items ADD COLUMN site TEXT")
                made.append(V018_COLUMNS[0])
        with self._connection() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (V018_INDEX,)).fetchone():
                conn.execute(f"CREATE INDEX IF NOT EXISTS {V018_INDEX} ON bulk_items(batch_id, platform, site, status) "
                             "WHERE site IS NOT NULL")
                made.append(V018_INDEX)
        return tuple(made)

    def sources_manifest(self, batch_id: str) -> Path:
        """v0.18: where the manifest of batch ``batch_id`` goes - ``<sources_dir>\\<batch id>.json`` (one object with
        ``SOURCES_MANIFEST_KEYS``).  ValueError for an id that is no plain file name."""
        b = str(batch_id or "")
        if not b or b in (".", "..") or any(c in b for c in '\\/:*?"<>|\0'):
            raise ValueError(f"not a batch id: {batch_id!r}")
        return self.sources_dir / (b + ".json")

    def schema_v017(self) -> dict:
        """Which of v0.17's tables this database has (``ensure_v017_schema``): table name -> bool."""
        with self._connection() as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {name: name in tables for name in V017_TABLES}

    def schema_v016(self) -> dict:
        """Which parts of v0.16's schema this database has (``ensure_v016_schema``): ``items_hold``,
        ``batches_hold``, ``platform_holds``, ``daily``, ``platform_index`` -> bool.  The claim takes the slow path
        while ``platform_index`` is False."""
        with self._connection() as conn:
            return self._schema_flags(conn)

    @staticmethod
    def _schema_flags(conn) -> dict:
        items = {r["name"] for r in conn.execute("PRAGMA table_info(bulk_items)")}
        batches = {r["name"] for r in conn.execute("PRAGMA table_info(bulk_batches)")}
        names = {(r[0], r[1]) for r in conn.execute("SELECT type,name FROM sqlite_master")}
        return {"items_hold": "hold" in items, "batches_hold": "hold" in batches,
                "platform_holds": ("table", "bulk_platform_holds") in names, "daily": ("table", "bulk_daily") in names,
                "platform_index": ("index", V016_INDEX) in names}

    def _startup(self, conn) -> str:
        """The SQL condition of a batch held at a start: ``hold='startup'`` and, once ``hold_at`` exists, not changed
        since the hold was set - v0.15 never clears the hold, but its 恢复批次 / 暂停批次 change ``updated_at``, so a
        batch it resumed and paused again (after a rollback) is the user's own paused batch."""
        if not self._hold_at:
            self._hold_at = "hold_at" in {r["name"] for r in conn.execute("PRAGMA table_info(bulk_batches)")}
        return f"hold='startup' AND updated_at<=hold_at+{CLOCK_TOLERANCE}" if self._hold_at else "hold='startup'"

    def _keep_hold(self, conn) -> str:
        """`` ,hold_at=...`` for an UPDATE that sets ``updated_at=?`` on a batch the user did not resume (重试失败,
        the media repair): a start-up hold stays one.  Takes one more ``?`` (the same time), '' without the column."""
        if "hold_at" not in self._startup(conn):
            return ""
        return f",hold_at=CASE WHEN hold='startup' AND updated_at<=hold_at+{CLOCK_TOLERANCE} THEN ? ELSE hold_at END"

    def _held(self, conn) -> str:
        """`` INDEXED BY bulk_item_held`` when that partial index exists (without statistics SQLite may prefer a
        status index and scan half a million rows to find a few held ones), else ''."""
        if not self._held_index:
            self._held_index = conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                                            (HELD_INDEX,)).fetchone() is not None
        return f" INDEXED BY {HELD_INDEX}" if self._held_index else ""

    def _v016(self, conn) -> dict:
        """``schema_v016()`` on an open connection; remembered once every part exists (parts never go away)."""
        if self._v016_all is not None:
            return self._v016_all
        flags = self._schema_flags(conn)
        if all(flags.values()):
            self._v016_all = flags
        return flags

    def platform_counts(self, batch_id: str) -> dict:
        """``{platform: {status: n}}`` of one batch: its rows per ITEM_STATUSES (statuses without rows left out), plus
        ``held`` = the pending rows that are held (taken out of the main list, or their platform held in this batch).
        An index-only count with V016_INDEX; before ensure_v016_schema built it, a scan of the batch."""
        out: dict = {}
        try:
            with self._read_lock:
                reader = self._reader()
                for p, status, n in reader.execute("SELECT platform,status,COUNT(*) FROM bulk_items WHERE batch_id=? "
                                                   "GROUP BY platform,status", (batch_id,)):
                    out.setdefault(p, {})[status] = n
        except sqlite3.DatabaseError as exc:
            if self.is_damage(exc):
                self.recover_damage(exc)
            raise
        with self._connection() as conn:
            schema = self._v016(conn)
            if schema["items_hold"]:
                for p, n in conn.execute(f"SELECT platform,COUNT(*) FROM bulk_items{self._held(conn)} WHERE batch_id=? "
                                         "AND hold<>'' AND status='pending' GROUP BY platform", (batch_id,)):
                    out.setdefault(p, {})["held"] = n
            if schema["platform_holds"]:
                held = {r[0] for r in conn.execute("SELECT DISTINCT platform FROM bulk_platform_holds WHERE batch_id=?",
                                                  (batch_id,))}
                for p in held:
                    if p.startswith(sites.RATE_KEY_PREFIX):
                        if "sites" not in held:
                            clause, values = self._platform_where(p)
                            n = conn.execute("SELECT COUNT(*) FROM bulk_items WHERE batch_id=? AND " + clause +
                                             " AND status='pending'", (batch_id, *values)).fetchone()[0]
                            counts = out.setdefault("sites", {})
                            # Include removed rows once, even when their whole site was also held.
                            overlap = conn.execute("SELECT COUNT(*) FROM bulk_items WHERE batch_id=? AND " + clause +
                                                   " AND status='pending' AND hold<>''",
                                                   (batch_id, *values)).fetchone()[0]
                            counts["held"] = counts.get("held", 0) + n - overlap
                        continue
                    counts = out.setdefault(p, {})
                    counts["held"] = counts.get("pending", 0)       # every pending row of a held platform waits
        return out

    def _reader(self) -> sqlite3.Connection:
        """A long-lived read-only connection for the bulk manager's counts (call it under ``_read_lock``): its page
        cache stays warm, so counting a million rows takes about half as long as on a fresh connection."""
        if self._read_conn is None:
            conn = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
            with self._connection_lock:
                self._connections.add(conn)
            try:
                conn.execute("PRAGMA busy_timeout=30000")
                conn.execute("PRAGMA query_only=1")
                conn.execute("PRAGMA cache_size=-65536")
                conn.execute(f"PRAGMA mmap_size={db_pool_tuning.SECONDARY_MMAP_BYTES}")
                db_pool_tuning.DEFAULT_SQLITE_COORDINATOR.register(
                    conn,
                    "bulk_queue",
                    readonly=True,
                    lock=self._read_lock,
                )
            except BaseException:
                with self._connection_lock:
                    self._connections.discard(conn)
                db_pool_tuning.close_connection_safely(conn, checkpoint_truncate=False)
                raise
            self._read_conn = conn
        return self._read_conn

    def platform_holds(self, batch_id: str | None = None) -> dict:
        """The held platforms: ``{batch_id: {platform: [reasons]}}`` (one batch's only with ``batch_id``)."""
        out: dict = {}
        with self._connection() as conn:
            if not self._v016(conn)["platform_holds"]:
                return out
            sql = "SELECT batch_id,platform,reason FROM bulk_platform_holds"
            args: tuple = ()
            if batch_id is not None:
                sql += " WHERE batch_id=?"
                args = (batch_id,)
            for bid, p, reason in conn.execute(sql + " ORDER BY since", args):
                out.setdefault(bid, {}).setdefault(p, []).append(reason)
        return out

    @staticmethod
    def _insert_platform_hold(conn, batch_id: str, platform: str, reason: str, *, now: float | None = None) -> int:
        """Insert in the caller's write transaction; equal/backwards clocks must not reorder reasons."""
        since = time.time() if now is None else float(now)
        latest = conn.execute('SELECT MAX(since) FROM bulk_platform_holds WHERE batch_id=? AND platform=?',
                              (batch_id, platform)).fetchone()[0]
        if latest is not None and since <= latest:
            since = math.nextafter(latest, math.inf)
        # Keep an existing reason's original stamp and position. No schema change or repair of old tied stamps.
        return conn.execute('INSERT OR IGNORE INTO bulk_platform_holds(batch_id,platform,reason,since) '
                            'VALUES (?,?,?,?)', (batch_id, platform, reason, since)).rowcount

    def hold_platform(self, batch_id: str, platform: str, reason: str) -> int:
        """Hold ``platform`` in batch ``batch_id`` for ``reason`` (PLATFORM_HOLD_REASONS): its pending rows stay pending
        and are not claimed until :meth:`release_platform`.  Returns how many rows of it the batch has left (pending,
        or claimed and about to come back)."""
        if reason not in PLATFORM_HOLD_REASONS:
            raise ValueError(f"Unknown platform hold: {reason}")
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM bulk_batches WHERE id=?", (batch_id,)).fetchone() is None:
                return 0
            self._insert_platform_hold(conn, batch_id, str(platform), reason, now=self._now())
            if str(platform).startswith(sites.RATE_KEY_PREFIX) and self._site_column(conn):
                return conn.execute("SELECT COUNT(*) FROM bulk_items WHERE batch_id=? AND platform='sites' AND site=? "
                                    "AND status IN ('pending','claimed')",
                                    (batch_id, str(platform)[len(sites.RATE_KEY_PREFIX):])).fetchone()[0]
            return conn.execute("SELECT COUNT(*) FROM bulk_items WHERE batch_id=? AND platform=? "
                                "AND status IN ('pending','claimed')", (batch_id, str(platform))).fetchone()[0]

    def release_platform(self, batch_id: str, platform: str, reason: str | None = None) -> int:
        """Lift ``reason``'s hold (None: every hold) of ``platform`` in batch ``batch_id``; returns how many holds."""
        sql = "DELETE FROM bulk_platform_holds WHERE batch_id=? AND platform=?"
        args: list = [batch_id, str(platform)]
        if reason is not None:
            sql += " AND reason=?"
            args.append(reason)
        with self._connection() as conn:
            if not self._v016(conn)["platform_holds"]:
                return 0
            return conn.execute(sql, args).rowcount

    def release_platform_everywhere(self, platform: str, reasons: Iterable[str] = BREAKER_REASONS) -> list[str]:
        """Lift the holds of ``platform`` for ``reasons`` in every batch (a login was saved); returns those batches."""
        reasons = [r for r in reasons if r in PLATFORM_HOLD_REASONS]
        if not reasons:
            return []
        marks = ",".join("?" for _ in reasons)
        with self._connection() as conn:
            if not self._v016(conn)["platform_holds"]:
                return []
            conn.execute("BEGIN IMMEDIATE")
            batches = [r[0] for r in conn.execute(
                f"SELECT DISTINCT batch_id FROM bulk_platform_holds WHERE platform=? AND reason IN ({marks})",
                (str(platform), *reasons))]
            conn.execute(f"DELETE FROM bulk_platform_holds WHERE platform=? AND reason IN ({marks})",
                         (str(platform), *reasons))
            return batches

    def hold_items(self, ids: Iterable[int], reason: str) -> int:
        """Hold rows (``ITEM_HOLDS``: 'user_removed') that are pending or claimed: they stay (or go back to) pending and
        are never claimed until :meth:`release_item_holds`.  Returns how many rows took the hold."""
        if reason not in ITEM_HOLDS or not reason:
            raise ValueError(f"Unknown row hold: {reason}")
        ids = [int(i) for i in ids]
        changed = 0
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for k in range(0, len(ids), MAX_PAGE_SIZE):
                part = ids[k:k + MAX_PAGE_SIZE]
                changed += conn.execute(
                    f"UPDATE bulk_items SET hold=? WHERE id IN ({','.join('?' for _ in part)}) "
                    "AND status IN ('pending','claimed')", (reason, *part)).rowcount
        return changed

    def release_item_holds(self, batch_id: str, platform: str | None = None) -> int:
        """Lift the row holds of a batch (one platform's only, or all); returns how many rows."""
        args: list = [batch_id]
        with self._connection() as conn:
            if not self._v016(conn)["items_hold"]:
                return 0
            sql = f"UPDATE bulk_items{self._held(conn)} SET hold='' WHERE batch_id=? AND hold<>''"
            if platform is not None:
                clause, values = self._platform_where(platform)
                sql += " AND " + clause
                args.extend(values)
            return conn.execute(sql, args).rowcount

    def release_many(self, rows: Iterable[tuple], *, hold: str = "") -> int:
        """Put claimed rows back to pending in one transaction: ``rows`` = [(item_id, snapshot or None)], each saved
        with its snapshot (None keeps the saved one).  ``hold`` (ITEM_HOLDS) holds them as well.  A row of a canceled
        batch becomes canceled, as with :meth:`release`.  Returns how many rows went back to pending."""
        if hold not in ITEM_HOLDS:
            raise ValueError(f"Unknown row hold: {hold}")
        back = 0
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            use_hold = bool(hold) and self._v016(conn)["items_hold"]
            touched = set()
            for item_id, snapshot in rows:
                row = conn.execute("SELECT i.status,i.batch_id,b.status AS batch_status FROM bulk_items i "
                                   "JOIN bulk_batches b ON b.id=i.batch_id WHERE i.id=?", (item_id,)).fetchone()
                if not row or row["status"] != "claimed":
                    continue
                status = "canceled" if row["batch_status"] == "canceled" else "pending"
                conn.execute("UPDATE bulk_items SET status=?,error='',snapshot=COALESCE(?,snapshot) WHERE id=?",
                             (status, _snapshot(snapshot), item_id))
                if use_hold and status == "pending":
                    conn.execute("UPDATE bulk_items SET hold=? WHERE id=?", (hold, item_id))
                self._batch_change(conn, f"UPDATE bulk_batches SET claimed=claimed-1,{status}={status}+1,updated_at=? "
                                   "WHERE id=?",
                             (self._now(), row["batch_id"]))
                touched.add(row["batch_id"])
                back += status == "pending"
            for batch_id in touched:
                self._complete(conn, batch_id)
        return back

    def save_states(self, rows: Iterable[tuple]) -> int:
        """:meth:`save_state` for many rows in one transaction (the dispatcher's checkpoint): [(item_id, snapshot)]."""
        data = [(_snapshot(snapshot), item_id) for item_id, snapshot in rows if snapshot is not None]
        if not data:
            return 0
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany("UPDATE bulk_items SET snapshot=? WHERE id=?", data)
        return len(data)

    # ---------------------------------------------------------------- v0.16 start-up holds
    def hold_ready_batches(self) -> list[tuple[str, int]]:
        """A normal start: every ready batch is paused (``hold='startup'`` where the column exists already; the
        dispatcher marks the others with :meth:`mark_startup_hold` once ensure_v016_schema ran).  Returns
        [(batch_id, pending rows)] of the batches held now."""
        self.ensure_op_metadata()
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            where = "status='ready'"
            pending = self._startup_pending(conn)
            if self._v017(conn):
                where += " OR (status='complete' AND id IN (SELECT batch_id FROM bulk_ops WHERE op='retry'))"
            held = [(r[0], r[1]) for r in conn.execute(f"SELECT id,{pending} FROM bulk_batches WHERE {where} "
                                                      "ORDER BY created_at,id")]
            if held:
                column = self._v016(conn)["batches_hold"]
                now = self._now()
                if column and "hold_at" in self._startup(conn):
                    self._batch_change(conn, "UPDATE bulk_batches SET status='paused',hold='startup',"
                                       "hold_at=?,updated_at=? "
                                 f"WHERE {where}", (now, now))
                else:
                    self._batch_change(conn, "UPDATE bulk_batches SET status='paused'" +
                                       (",hold='startup'" if column else "") +
                                 f",updated_at=? WHERE {where}", (now,))
            return held

    def _startup_pending(self, conn) -> str:
        if not self._v017(conn):
            return "pending"
        return ("pending+COALESCE((SELECT COUNT(*) FROM bulk_items i JOIN bulk_ops o ON o.batch_id=i.batch_id "
                "WHERE o.batch_id=bulk_batches.id AND o.op='retry' AND i.status='failed' AND i.id>o.cursor),0)")

    def mark_startup_hold(self, batch_ids: Iterable[str]) -> int:
        """Mark paused batches as held at start-up (they were paused before the hold column existed)."""
        ids = list(batch_ids)
        if not ids:
            return 0
        with self._connection() as conn:
            if not self._v016(conn)["batches_hold"]:
                return 0
            stamp = ",hold_at=updated_at" if "hold_at" in self._startup(conn) else ""
            return self._batch_change(conn, f"UPDATE bulk_batches SET hold='startup'{stamp} "
                                     "WHERE status='paused' AND hold='' "
                                f"AND id IN ({','.join('?' for _ in ids)})", ids).rowcount

    def startup_held(self) -> list[tuple[str, int]]:
        """[(batch_id, pending rows)] of the batches held at a start (still paused, never resumed by the user)."""
        with self._connection() as conn:
            if not self._v016(conn)["batches_hold"]:
                return []
            return [(r[0], r[1]) for r in conn.execute(
                f"SELECT id,{self._startup_pending(conn)} FROM bulk_batches "
                f"WHERE status='paused' AND {self._startup(conn)} "
                "ORDER BY created_at,id")]

    def resume_held(self, batch_ids: Iterable[str] = ()) -> int:
        """「继续队列」/「继续批量下载」: resume the batches held at start-up (and ``batch_ids``, paused before the hold
        column existed); the user's own paused batches stay paused.  Returns how many pending rows go on."""
        ids = list(batch_ids)
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            column = self._v016(conn)["batches_hold"]
            where = []
            args: list = []
            if column:
                where.append(self._startup(conn))
            if ids:
                where.append(f"id IN ({','.join('?' for _ in ids)})")
                args.extend(ids)
            if not where:
                return 0
            cond = "status='paused' AND (" + " OR ".join(where) + ")"
            found = conn.execute(f"SELECT id,pending FROM bulk_batches WHERE {cond}", args).fetchall()
            self._batch_change(conn, "UPDATE bulk_batches SET status='ready'" + (",hold=''" if column else "") +
                         f",updated_at=? WHERE {cond}", (self._now(), *args))
            for bid, _pending in found:
                self._complete(conn, bid)
            return sum(int(p) for _bid, p in found)

    # ---------------------------------------------------------------- v0.16 daily start counts
    def daily_count(self, platform: str, day: str) -> int:
        with self._connection() as conn:
            if not self._v016(conn)["daily"]:
                return 0
            row = conn.execute("SELECT n FROM bulk_daily WHERE platform=? AND day=?", (platform, day)).fetchone()
            return int(row[0]) if row else 0

    def add_daily(self, platform: str, day: str, n: int = 1) -> int:
        """Count ``n`` more bulk starts of ``platform`` on ``day`` (YYYY-MM-DD); returns the day's total.  Days more
        than a week before ``day`` are dropped on the way."""
        try:
            old = time.strftime("%Y-%m-%d", time.localtime(time.mktime(time.strptime(day, "%Y-%m-%d")) - 8 * 86400))
        except (TypeError, ValueError, OverflowError):
            old = ""
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO bulk_daily(platform,day,n) VALUES (?,?,?) "
                         "ON CONFLICT(platform,day) DO UPDATE SET n=n+excluded.n", (platform, day, int(n)))
            if old:
                conn.execute("DELETE FROM bulk_daily WHERE day<?", (old,))
            return int(conn.execute("SELECT n FROM bulk_daily WHERE platform=? AND day=?",
                                    (platform, day)).fetchone()[0])

    # ---------------------------------------------------------------- v0.16 summary (BulkSummary's database part)
    def summary(self) -> dict:
        """What the bulk queue holds besides the main list: ``pending`` rows (held ones included), ``failed`` rows,
        ``paused_batches`` with rows left, ``ready`` batches with rows left and ``held`` = the pending rows that wait
        for the user (their batch held at start-up, their platform held in the batch, or taken out of the main list)."""
        with self._connection() as conn:
            schema = self._v016(conn)
            row = conn.execute("SELECT COALESCE(SUM(CASE WHEN status IN ('ready','paused','importing') "
                               "THEN pending ELSE 0 END),0),COALESCE(SUM(failed),0),"
                               "COALESCE(SUM(status='paused' AND pending>0),0),"
                               "COALESCE(SUM(status='ready' AND pending>0),0) FROM bulk_batches").fetchone()
            out = {"pending": int(row[0]), "failed": int(row[1]), "paused_batches": int(row[2]), "ready": int(row[3]),
                   "held": 0}
            startup: set = set()
            if schema["batches_hold"]:
                for bid, pending in conn.execute("SELECT id,pending FROM bulk_batches WHERE status='paused' "
                                                 f"AND {self._startup(conn)}"):
                    startup.add(bid)
                    out["held"] += int(pending)
            pairs: set = set()
            if schema["platform_holds"]:
                pairs = {(r[0], r[1]) for r in conn.execute(
                    "SELECT DISTINCT h.batch_id,h.platform FROM bulk_platform_holds h JOIN bulk_batches b "
                    "ON b.id=h.batch_id WHERE b.status IN ('ready','paused') AND b.pending>0")}
                for bid, p in pairs:
                    if bid not in startup and not (p.startswith(sites.RATE_KEY_PREFIX) and (bid, "sites") in pairs):
                        clause, values = self._platform_where(p)
                        out["held"] += conn.execute("SELECT COUNT(*) FROM bulk_items WHERE batch_id=? AND " + clause +
                                                    " AND status='pending'", (bid, *values)).fetchone()[0]
            if schema["items_hold"]:
                site_col = ",site" if self._site_column(conn) else ",NULL"
                grouping = ",site" if self._site_column(conn) else ""
                for bid, p, site, n in conn.execute(f"SELECT batch_id,platform{site_col},COUNT(*) "
                                                   f"FROM bulk_items{self._held(conn)} WHERE hold<>'' "
                                                   f"AND status='pending' GROUP BY batch_id,platform{grouping}"):
                    key = sites.RATE_KEY_PREFIX + site if p == "sites" and site else p
                    if bid not in startup and (bid, p) not in pairs and (bid, key) not in pairs:
                        out["held"] += n
        return out

    def delete_batch(self, batch_id: str) -> bool:
        """Remove a stopped batch, including a private paste source; never delete user files.  v0.17: chunk by
        chunk (``begin_op``), all at once here."""
        state = self.begin_op(batch_id, "delete")
        if state is None:
            return False
        self.run_op(state)
        return True
