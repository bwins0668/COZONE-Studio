"""Shared SQLite WAL/pragma configuration, lock-free retry backoff, and corruption quarantine helpers.

Consolidates identical boilerplate across ``cinema_store``, ``ebook_store``, and ``music_library_store``:
- Deterministic cursor closing (``exec_sql``, ``query_one``, ``query_all``) so Windows file/MMAP
  handles release immediately under ``gc.disable()``.
- Shared WAL / ``busy_timeout`` / ``db_pool_tuning`` PRAGMA configuration.
- ``run_with_lock_retry`` that NEVER calls ``time.sleep()`` while holding a Python threading lock.
- Shared SQLite header validation, corruption detection, sidecar-preserving abort, healthy WAL
  checkpoint close, and non-destructive corruption quarantine (``.corrupt.<ts>.bak`` via
  ``durable.quarantine_corrupt_sqlite`` or ``.corrupt-<ts>`` for legacy ebook quarantine naming).
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import random
import sqlite3
import threading
import time
from typing import Any, Callable, TypeVar

from . import db_pool_tuning
from .durable import quarantine_corrupt_sqlite

_log = logging.getLogger("cozone.sqlite_base")

DEFAULT_BUSY_TIMEOUT_MS = 5000
DEFAULT_LOCK_RETRY_TIMEOUT_SEC = 5.0
SQLITE_MAGIC = b"SQLite format 3\x00"

_T = TypeVar("_T")

_DB_INIT_LOCKS_GUARD = threading.Lock()
_DB_INIT_LOCKS: dict[str, threading.RLock] = {}


def norm_db_path_key(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def get_db_init_lock(db_path: Path | str) -> threading.RLock:
    """Return a per-DB-path reentrant init lock (bounded table)."""
    key = norm_db_path_key(db_path)
    with _DB_INIT_LOCKS_GUARD:
        lock = _DB_INIT_LOCKS.get(key)
        if lock is None:
            if len(_DB_INIT_LOCKS) > 512:
                _DB_INIT_LOCKS.clear()
            lock = threading.RLock()
            _DB_INIT_LOCKS[key] = lock
        return lock


def is_locked_sqlite_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return True
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def is_corrupt_sqlite_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    if is_locked_sqlite_error(exc):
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
            "quick_check",
        )
    )


def exec_sql(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> None:
    cur = conn.execute(sql, params)
    try:
        cur.fetchall()
    finally:
        cur.close()


def query_one(
    conn: sqlite3.Connection,
    sql: str,
    params: tuple[Any, ...] | list[Any] = (),
) -> sqlite3.Row | None:
    cur = conn.execute(sql, params)
    try:
        return cur.fetchone()
    finally:
        cur.close()


def query_all(
    conn: sqlite3.Connection,
    sql: str,
    params: tuple[Any, ...] | list[Any] = (),
) -> list[sqlite3.Row]:
    cur = conn.execute(sql, params)
    try:
        return cur.fetchall()
    finally:
        cur.close()


def has_invalid_sqlite_header(db_path: Path) -> str | None:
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
        if head != SQLITE_MAGIC:
            return "file is not a database"
    except OSError:
        return None
    return None


def register_store_conn(
    conn: sqlite3.Connection,
    subsystem: str,
    *,
    readonly: bool = False,
    lock: Any = None,
) -> str:
    """Register a store connection in ``db_pool_tuning.DEFAULT_SQLITE_COORDINATOR``."""
    return db_pool_tuning.DEFAULT_SQLITE_COORDINATOR.register(
        conn,
        subsystem,
        readonly=readonly,
        lock=lock,
    )


def unregister_store_conn(conn: sqlite3.Connection | None) -> bool:
    """Unregister a store connection from ``db_pool_tuning.DEFAULT_SQLITE_COORDINATOR``."""
    if conn is None:
        return False
    return db_pool_tuning.DEFAULT_SQLITE_COORDINATOR.unregister(conn)


def abort_corrupt_conn(conn: sqlite3.Connection | None, db_path: Path | None = None) -> None:
    """Safely close a corrupt SQLite connection while preserving ``-wal``/``-shm``/``-journal`` sidecars."""
    if conn is None:
        return
    unregister_store_conn(conn)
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
        exec_sql(conn, "PRAGMA mmap_size=0")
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


def close_healthy_conn(conn: sqlite3.Connection | None) -> None:
    """Unregister, unmap MMAP, run safe WAL TRUNCATE, and close a healthy SQLite connection."""
    db_pool_tuning.close_connection_safely(conn, checkpoint_truncate=True)


def retry_locked_op(
    conn: sqlite3.Connection,
    fn: Callable[[sqlite3.Connection], _T],
    *,
    timeout_sec: float = DEFAULT_LOCK_RETRY_TIMEOUT_SEC,
    initial_delay: float = 0.004,
    max_delay: float = 0.05,
) -> _T:
    """Retry a SQLite operation on BUSY/LOCKED errors with jittered exponential backoff."""
    deadline = time.monotonic() + float(timeout_sec)
    delay = float(initial_delay)
    while True:
        try:
            return fn(conn)
        except sqlite3.OperationalError as exc:
            if conn.in_transaction:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            if not is_locked_sqlite_error(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(delay * (0.75 + 0.5 * random.random()))
            delay = min(delay * 1.6, max_delay)


def configure_sqlite_pragmas(
    conn: sqlite3.Connection,
    *,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    foreign_keys: bool = False,
    temp_store_memory: bool = True,
    apply_pool_tuning: bool = True,
    retry_timeout_sec: float = DEFAULT_LOCK_RETRY_TIMEOUT_SEC,
    mmap_bytes: int | None = None,
    subsystem: str | None = None,
) -> None:
    """Apply standard WAL/busy_timeout/synchronous PRAGMAs and optional ``db_pool_tuning`` safely.

    Raises ``sqlite3.DatabaseError`` if the database is corrupt so callers can trigger quarantine.
    Secondary stores default to ``db_pool_tuning.SECONDARY_MMAP_BYTES`` (8 MiB).
    """
    exec_sql(conn, f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    retry_locked_op(conn, lambda c: exec_sql(c, "PRAGMA journal_mode=WAL"), timeout_sec=retry_timeout_sec)
    exec_sql(conn, "PRAGMA synchronous=NORMAL")
    if temp_store_memory:
        exec_sql(conn, "PRAGMA temp_store=MEMORY")
    if foreign_keys:
        exec_sql(conn, "PRAGMA foreign_keys=ON")
    if apply_pool_tuning:
        if mmap_bytes is not None:
            eff_mmap = int(mmap_bytes)
        elif subsystem is not None:
            eff_mmap = db_pool_tuning.default_mmap_bytes_for_subsystem(subsystem)
        else:
            eff_mmap = db_pool_tuning.SECONDARY_MMAP_BYTES
        # Integrates with db_pool_tuning for unified cache_size / mmap_size without masking corruption
        # (journal_mode=WAL above already surfaced corruption before this step).
        db_pool_tuning.apply_studio_sqlite_pragmas(
            conn,
            mmap_bytes=eff_mmap,
            busy_timeout_ms=int(busy_timeout_ms),
        )


def run_with_lock_retry(
    lock: threading.RLock | threading.Lock,
    ensure_conn: Callable[[], sqlite3.Connection],
    fn: Callable[[sqlite3.Connection], _T],
    *,
    is_closed: Callable[[], bool],
    reset_conn: Callable[[], None],
    heal_corrupt: Callable[[BaseException], None],
    timeout_sec: float = DEFAULT_LOCK_RETRY_TIMEOUT_SEC,
    initial_delay: float = 0.004,
    max_delay: float = 0.05,
) -> _T:
    """Execute ``fn(conn)`` under ``lock`` with corruption auto-heal and lock-FREE retry backoff.

    CRITICAL: When SQLite raises ``SQLITE_BUSY`` / ``SQLITE_LOCKED``, ``lock`` is ALWAYS released
    before calling ``time.sleep(...)`` so other threads on this store (cache reads, close, etc.)
    are never stalled by backoff sleeps.
    """
    healed = False
    deadline = time.monotonic() + float(timeout_sec)
    delay = float(initial_delay)
    while True:
        sleep_for: float | None = None
        with lock:
            conn = ensure_conn()
            try:
                return fn(conn)
            except sqlite3.ProgrammingError as exc:
                if "closed" in str(exc).lower() and not is_closed():
                    reset_conn()
                    continue
                raise
            except sqlite3.OperationalError as exc:
                if conn.in_transaction:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                if is_locked_sqlite_error(exc) and time.monotonic() < deadline:
                    sleep_for = delay * (0.75 + 0.5 * random.random())
                    delay = min(delay * 1.6, max_delay)
                elif not healed and is_corrupt_sqlite_error(exc):
                    healed = True
                    heal_corrupt(exc)
                    continue
                else:
                    raise
            except sqlite3.DatabaseError as exc:
                if conn.in_transaction:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                if not healed and is_corrupt_sqlite_error(exc):
                    healed = True
                    heal_corrupt(exc)
                    continue
                raise
        if sleep_for is not None:
            time.sleep(sleep_for)


def quarantine_corrupt_db(
    db_path: Path,
    *,
    style: str = "bak",
    logger: logging.Logger | None = None,
) -> Path | None:
    """Quarantine a corrupt SQLite DB and its ``-wal``/``-shm``/``-journal`` sidecars without overwriting.

    - ``style="bak"``: delegates to :func:`cozone.core.durable.quarantine_corrupt_sqlite`
      (produces ``<name>.corrupt.<ts>.bak``).
    - ``style="dash"``: produces ``<name>.corrupt-<ts>`` (preserving ebook quarantine naming contract).
    """
    if style == "bak":
        return quarantine_corrupt_sqlite(db_path)

    active_log = logger or _log
    side_suffixes = ("-wal", "-shm", "-journal")
    has_main = os.path.lexists(db_path)
    sides = [Path(f"{db_path}{suf}") for suf in side_suffixes if os.path.lexists(f"{db_path}{suf}")]
    if not has_main and not sides:
        return None

    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidates = [stamp] + [f"{stamp}-{i}" for i in range(2, 100)]
    sources = ([db_path] if has_main else []) + sides

    for cand in candidates:
        targets = [src.with_name(f"{src.name}.corrupt-{cand}") for src in sources]
        if any(os.path.lexists(t) for t in targets):
            continue
        moved: list[tuple[Path, Path]] = []
        collision = False
        failed = False
        for src, dst in zip(sources, targets, strict=True):
            if not os.path.lexists(src):
                continue
            try:
                os.rename(src, dst)
                moved.append((src, dst))
            except FileExistsError:
                collision = True
                break
            except FileNotFoundError:
                continue
            except OSError as exc:
                active_log.warning("未能隔离损坏的数据库文件 %s -> %s：%s", src.name, dst.name, exc)
                failed = True
                break
        if collision or failed:
            for orig_src, moved_dst in reversed(moved):
                try:
                    if not os.path.lexists(orig_src) and os.path.lexists(moved_dst):
                        os.rename(moved_dst, orig_src)
                except OSError:
                    pass
            if collision:
                continue
            return None
        if moved:
            return moved[0][1]
        return None
    return None


__all__ = [
    "DEFAULT_BUSY_TIMEOUT_MS",
    "DEFAULT_LOCK_RETRY_TIMEOUT_SEC",
    "SQLITE_MAGIC",
    "abort_corrupt_conn",
    "close_healthy_conn",
    "configure_sqlite_pragmas",
    "exec_sql",
    "get_db_init_lock",
    "has_invalid_sqlite_header",
    "is_corrupt_sqlite_error",
    "is_locked_sqlite_error",
    "norm_db_path_key",
    "quarantine_corrupt_db",
    "query_all",
    "query_one",
    "register_store_conn",
    "retry_locked_op",
    "run_with_lock_retry",
    "unregister_store_conn",
]
