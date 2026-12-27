"""Zero-intrusion SQLite PRAGMA tuning, page-cache shrinking, and WAL-draining connection coordinator.

Covers all 7 Studio SQLite subsystems:
  - ``library.db``
  - ``cinema_state.db``
  - ``music_library.db``
  - ``ebook_library.db``
  - ``comic_state.db``
  - ``resource_results.sqlite3``
  - ``bulk_queue.sqlite3``

Every helper closes its own ``sqlite3.Cursor`` handles deterministically and keeps zero cyclic
references so closing connections under ``gc.disable()`` immediately releases Windows file and
MMAP section handles.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from typing import Any
from urllib.parse import quote as _url_quote

_log = logging.getLogger("cozone.db_pool_tuning")

DEFAULT_MMAP_BYTES = 67_108_864  # 64 MiB (primary library.db)
SECONDARY_MMAP_BYTES = 8 * 1024 * 1024  # 8 MiB (secondary subsystem DBs)
DEFAULT_CACHE_KIB = 8_192        # 8 MiB (PRAGMA cache_size = -8192)
DEFAULT_BUSY_TIMEOUT_MS = 5_000
DEFAULT_SYNCHRONOUS = "NORMAL"
DEFAULT_TEMP_STORE = "MEMORY"
TUNING_PROFILE_NAME = "studio_mmap_wal_v110"

PRIMARY_SUBSYSTEM_NAMES: frozenset[str] = frozenset({"library"})

STUDIO_SUBSYSTEM_DBS: tuple[tuple[str, str], ...] = (
    ("library", "library.db"),
    ("cinema", "cinema_state.db"),
    ("music", "music_library.db"),
    ("ebook", "ebook_library.db"),
    ("comic", "comic_state.db"),
    ("resource", "resource_results.sqlite3"),
    ("bulk_queue", "bulk_queue.sqlite3"),
)
STUDIO_DB_TO_SUBSYSTEM: dict[str, str] = {fname.lower(): sub for sub, fname in STUDIO_SUBSYSTEM_DBS}
STUDIO_SUBSYSTEM_NAMES: frozenset[str] = frozenset(sub for sub, _fname in STUDIO_SUBSYSTEM_DBS)

_SAFE_SUBSYSTEM_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def normalize_subsystem_name(name: str | None, *, default: str = "default") -> str:
    """Normalize a subsystem tag without permitting paths, URLs, or high-cardinality user text."""
    raw = str(name or "").strip().lower()
    if not raw:
        return default
    mapped = STUDIO_DB_TO_SUBSYSTEM.get(raw)
    if mapped is not None:
        return mapped
    if _SAFE_SUBSYSTEM_RE.fullmatch(raw):
        return raw
    return default


def infer_subsystem_from_path(db_path: Path | str | None) -> str:
    """Map one of the 7 Studio SQLite filenames to its canonical subsystem key."""
    if db_path is None:
        return "default"
    leaf = str(db_path).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].strip().lower()
    if not leaf:
        return "default"
    return STUDIO_DB_TO_SUBSYSTEM.get(leaf, "custom")


def default_mmap_bytes_for_subsystem(subsystem: str | None) -> int:
    """Return 64 MiB for the primary library DB and 8 MiB for all secondary Studio DBs."""
    sub = normalize_subsystem_name(subsystem)
    return DEFAULT_MMAP_BYTES if sub in PRIMARY_SUBSYSTEM_NAMES else SECONDARY_MMAP_BYTES


def _clamp_nonneg_int(val: Any, default: int) -> int:
    if isinstance(val, bool):
        return default
    try:
        num = int(val)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(0, num)


def _is_closed_error(exc: BaseException) -> bool:
    if isinstance(exc, sqlite3.ProgrammingError):
        msg = str(exc).lower()
        return "closed" in msg
    return False


def _is_busy_or_locked(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.Error):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return True
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _is_readonly_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.Error):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    ro_code = getattr(sqlite3, "SQLITE_READONLY", 8)
    if isinstance(code, int) and (code & 0xFF) == ro_code:
        return True
    msg = str(exc).lower()
    return "readonly" in msg or "read-only" in msg or "query_only" in msg


def _exec_one_row(conn: sqlite3.Connection, sql: str) -> tuple[Any, ...] | None:
    cur = conn.execute(sql)
    try:
        row = cur.fetchone()
        return tuple(row) if row is not None else None
    finally:
        cur.close()


def _exec_drain(conn: sqlite3.Connection, sql: str) -> list[tuple[Any, ...]]:
    cur = conn.execute(sql)
    try:
        rows = cur.fetchall()
        return [tuple(r) for r in rows]
    finally:
        cur.close()


def _pragma_int(conn: sqlite3.Connection, sql: str, default: int = 0) -> int:
    try:
        row = _exec_one_row(conn, sql)
        if row is not None and row[0] is not None:
            return int(row[0])
    except (sqlite3.Error, TypeError, ValueError):
        pass
    return default


def _pragma_str(conn: sqlite3.Connection, sql: str, default: str = "") -> str:
    try:
        row = _exec_one_row(conn, sql)
        if row is not None and row[0] is not None:
            return str(row[0]).strip()
    except sqlite3.Error:
        pass
    return default


def apply_studio_sqlite_pragmas(
    conn: sqlite3.Connection,
    *,
    readonly: bool = False,
    mmap_bytes: int = DEFAULT_MMAP_BYTES,
    cache_kib: int = DEFAULT_CACHE_KIB,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
) -> dict[str, Any]:
    """Apply unified WAL/MMAP/page-cache/busy_timeout PRAGMAs with safe readonly/lock fallback.

    Never raises ``sqlite3.OperationalError`` when a connection is read-only or temporarily locked;
    degrades non-essential write PRAGMAs cleanly while applying connection-local cache/timeout settings.
    """
    if conn is None or not hasattr(conn, "execute"):
        raise TypeError("conn must be a sqlite3.Connection-compatible object")

    safe_mmap = _clamp_nonneg_int(mmap_bytes, DEFAULT_MMAP_BYTES)
    safe_cache_kib = _clamp_nonneg_int(cache_kib, DEFAULT_CACHE_KIB)
    safe_busy = _clamp_nonneg_int(busy_timeout_ms, DEFAULT_BUSY_TIMEOUT_MS)

    errors: list[str] = []
    degraded = False
    effective_readonly = bool(readonly)

    try:
        _exec_drain(conn, f"PRAGMA busy_timeout={safe_busy}")
    except sqlite3.Error as exc:
        closed = _is_closed_error(exc)
        err_tag = f"busy_timeout:{type(exc).__name__}"
        del exc
        errors.append(err_tag)
        if closed:
            return {
                "ok": False,
                "closed": True,
                "readonly": effective_readonly,
                "degraded": True,
                "journal_mode": "",
                "synchronous": -1,
                "temp_store": 0,
                "mmap_bytes": 0,
                "cache_size": 0,
                "cache_kib": 0,
                "busy_timeout_ms": 0,
                "query_only": effective_readonly,
                "errors": errors,
            }
        degraded = True

    if effective_readonly:
        try:
            _exec_drain(conn, "PRAGMA query_only=ON")
        except sqlite3.Error as exc:
            err_tag = f"query_only:{type(exc).__name__}"
            del exc
            errors.append(err_tag)
            degraded = True
    else:
        already_qonly = bool(_pragma_int(conn, "PRAGMA query_only", 0))
        if already_qonly:
            effective_readonly = True
            degraded = True
        else:
            try:
                _exec_drain(conn, "PRAGMA journal_mode=WAL")
            except sqlite3.Error as exc:
                is_ro = _is_readonly_error(exc)
                err_tag = f"journal_mode:{type(exc).__name__}"
                del exc
                errors.append(err_tag)
                degraded = True
                if is_ro:
                    effective_readonly = True
            if not effective_readonly:
                try:
                    _exec_drain(conn, f"PRAGMA synchronous={DEFAULT_SYNCHRONOUS}")
                except sqlite3.Error as exc:
                    is_ro = _is_readonly_error(exc)
                    err_tag = f"synchronous:{type(exc).__name__}"
                    del exc
                    errors.append(err_tag)
                    degraded = True
                    if is_ro:
                        effective_readonly = True

    try:
        _exec_drain(conn, f"PRAGMA temp_store={DEFAULT_TEMP_STORE}")
    except sqlite3.Error as exc:
        err_tag = f"temp_store:{type(exc).__name__}"
        del exc
        errors.append(err_tag)
        degraded = True

    if safe_cache_kib > 0:
        try:
            _exec_drain(conn, f"PRAGMA cache_size=-{safe_cache_kib}")
        except sqlite3.Error as exc:
            err_tag = f"cache_size:{type(exc).__name__}"
            del exc
            errors.append(err_tag)
            degraded = True

    try:
        _exec_drain(conn, f"PRAGMA mmap_size={safe_mmap}")
    except sqlite3.Error as exc:
        err_tag = f"mmap_size:{type(exc).__name__}"
        del exc
        errors.append(err_tag)
        degraded = True

    actual_busy = _pragma_int(conn, "PRAGMA busy_timeout", safe_busy)
    actual_mmap = _pragma_int(conn, "PRAGMA mmap_size", 0)
    actual_cache = _pragma_int(conn, "PRAGMA cache_size", 0)
    actual_temp = _pragma_int(conn, "PRAGMA temp_store", 0)
    actual_qonly = bool(_pragma_int(conn, "PRAGMA query_only", 1 if effective_readonly else 0))
    actual_jmode = _pragma_str(conn, "PRAGMA journal_mode", "").lower()
    actual_sync = _pragma_int(conn, "PRAGMA synchronous", -1)

    return {
        "ok": True,
        "closed": False,
        "readonly": bool(effective_readonly or actual_qonly),
        "degraded": degraded,
        "journal_mode": actual_jmode,
        "synchronous": actual_sync,
        "temp_store": actual_temp,
        "mmap_bytes": actual_mmap,
        "cache_size": actual_cache,
        "cache_kib": abs(actual_cache) if actual_cache < 0 else 0,
        "busy_timeout_ms": actual_busy,
        "query_only": actual_qonly,
        "errors": errors,
    }


def shrink_sqlite_memory(conn: sqlite3.Connection, *, checkpoint: bool = True) -> dict[str, Any]:
    """Release connection page cache via ``PRAGMA shrink_memory`` and passive ``wal_checkpoint(PASSIVE)``.

    Safely degrades without raising when ``conn`` is read-only, busy/locked, inside a transaction,
    or already closed.
    """
    if conn is None or not hasattr(conn, "execute"):
        return {
            "ok": False,
            "closed": True,
            "shrunk": False,
            "checkpointed": False,
            "readonly": False,
            "busy": False,
            "degraded": True,
            "wal_busy": 0,
            "wal_log_frames": 0,
            "wal_checkpointed_frames": 0,
            "errors": ["invalid_connection"],
        }

    errors: list[str] = []
    shrunk = False
    checkpointed = False
    readonly = False
    busy = False
    degraded = False
    wal_busy = 0
    wal_log = 0
    wal_ckpt = 0

    try:
        _exec_drain(conn, "PRAGMA shrink_memory")
        shrunk = True
    except sqlite3.Error as exc:
        closed = _is_closed_error(exc)
        is_busy = _is_busy_or_locked(exc)
        err_tag = f"shrink_memory:{type(exc).__name__}"
        del exc
        errors.append(err_tag)
        degraded = True
        if is_busy:
            busy = True
        if closed:
            return {
                "ok": False,
                "closed": True,
                "shrunk": False,
                "checkpointed": False,
                "readonly": False,
                "busy": False,
                "degraded": True,
                "wal_busy": 0,
                "wal_log_frames": 0,
                "wal_checkpointed_frames": 0,
                "errors": errors,
            }

    if checkpoint:
        qonly = bool(_pragma_int(conn, "PRAGMA query_only", 0))
        if qonly:
            readonly = True
            degraded = True
        else:
            try:
                row = _exec_one_row(conn, "PRAGMA wal_checkpoint(PASSIVE)")
                if row is not None and len(row) >= 3:
                    wal_busy = int(row[0] or 0)
                    wal_log = int(row[1] if row[1] is not None else -1)
                    wal_ckpt = int(row[2] if row[2] is not None else -1)
                    if wal_busy != 0 or (wal_log > 0 and wal_ckpt < wal_log):
                        busy = True
                        degraded = True
                        checkpointed = wal_ckpt > 0
                    elif wal_log < 0 or wal_ckpt < 0:
                        jmode = _pragma_str(conn, "PRAGMA journal_mode", "").lower()
                        if jmode == "wal":
                            readonly = True
                            degraded = True
                    else:
                        checkpointed = True
                else:
                    checkpointed = True
            except sqlite3.Error as exc:
                is_ro = _is_readonly_error(exc)
                is_busy = _is_busy_or_locked(exc)
                err_tag = f"wal_checkpoint:{type(exc).__name__}"
                del exc
                errors.append(err_tag)
                degraded = True
                if is_ro:
                    readonly = True
                if is_busy:
                    busy = True

    return {
        "ok": shrunk or checkpointed,
        "closed": False,
        "shrunk": shrunk,
        "checkpointed": checkpointed,
        "readonly": readonly,
        "busy": busy,
        "degraded": degraded,
        "wal_busy": wal_busy,
        "wal_log_frames": wal_log,
        "wal_checkpointed_frames": wal_ckpt,
        "errors": errors,
    }


def _acquire_optional_lock(lock: Any, timeout_s: float) -> bool:
    if lock is None:
        return True
    acquire = getattr(lock, "acquire", None)
    if not callable(acquire):
        return True
    try:
        if timeout_s <= 0:
            return bool(acquire(blocking=False))
        return bool(acquire(timeout=timeout_s))
    except TypeError:
        try:
            return bool(acquire(False))
        except Exception:
            return False


def _release_optional_lock(lock: Any) -> None:
    if lock is None:
        return
    release = getattr(lock, "release", None)
    if callable(release):
        try:
            release()
        except RuntimeError:
            pass


@dataclass(slots=True)
class _RegisteredConnection:
    token: str
    conn: sqlite3.Connection | None
    subsystem: str
    readonly: bool
    lock: Any
    registered_at: float


class SqliteMemoryCoordinator:
    """Thread-safe registry of Studio SQLite connections for page-switch cache shrink & shutdown WAL drain."""

    def __init__(self) -> None:
        self._guard = threading.RLock()
        self._entries: dict[str, _RegisteredConnection] = {}
        self._conn_id_to_token: dict[int, str] = {}
        self._shrink_runs = 0
        self._close_all_runs = 0
        self._last_shrink_at = 0.0

    def register(
        self,
        conn_or_subsystem: sqlite3.Connection | str,
        subsystem: sqlite3.Connection | str = "default",
        *,
        readonly: bool = False,
        lock: Any = None,
    ) -> str:
        """Register a SQLite connection under a subsystem name and return its registration token.

        Accepts either ``register(conn, "cinema")`` / ``register(conn, subsystem="cinema")``
        or ``register("cinema", conn)``.
        """
        if isinstance(conn_or_subsystem, str) and not isinstance(subsystem, str):
            sub_name = normalize_subsystem_name(conn_or_subsystem)
            conn = subsystem
        else:
            conn = conn_or_subsystem  # type: ignore[assignment]
            sub_name = normalize_subsystem_name(str(subsystem) if isinstance(subsystem, str) else "default")

        if conn is None or not hasattr(conn, "execute") or not hasattr(conn, "close"):
            raise TypeError("SqliteMemoryCoordinator.register requires a sqlite3.Connection-compatible object")

        cid = id(conn)
        now = time.time()
        with self._guard:
            existing_tok = self._conn_id_to_token.get(cid)
            if existing_tok is not None and existing_tok in self._entries:
                rec = self._entries[existing_tok]
                if rec.conn is conn:
                    rec.subsystem = sub_name
                    rec.readonly = bool(readonly)
                    rec.lock = lock
                    return existing_tok
            tok = f"sqlconn_{secrets.token_hex(8)}"
            self._entries[tok] = _RegisteredConnection(
                token=tok,
                conn=conn,
                subsystem=sub_name,
                readonly=bool(readonly),
                lock=lock,
                registered_at=now,
            )
            self._conn_id_to_token[cid] = tok
            return tok

    def unregister(self, conn_or_token: sqlite3.Connection | str) -> bool:
        """Remove a registered connection by token or connection reference."""
        with self._guard:
            if isinstance(conn_or_token, str):
                rec = self._entries.pop(conn_or_token, None)
                if rec is None:
                    return False
                if rec.conn is not None:
                    self._conn_id_to_token.pop(id(rec.conn), None)
                rec.conn = None
                rec.lock = None
                return True
            cid = id(conn_or_token)
            tok = self._conn_id_to_token.pop(cid, None)
            if tok is None:
                return False
            rec = self._entries.pop(tok, None)
            if rec is not None:
                rec.conn = None
                rec.lock = None
            return True

    def registered_count(self) -> int:
        with self._guard:
            return len(self._entries)

    def registered_subsystems(self) -> list[str]:
        with self._guard:
            return sorted({rec.subsystem for rec in self._entries.values() if rec.conn is not None})

    def open_tuned_connection(
        self,
        db_path: Path | str,
        *,
        subsystem: str | None = None,
        readonly: bool = False,
        mmap_bytes: int | None = None,
        cache_kib: int = DEFAULT_CACHE_KIB,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        register: bool = True,
        check_same_thread: bool = False,
    ) -> sqlite3.Connection:
        """Open a SQLite connection with Studio PRAGMAs applied and optional coordinator registration."""
        target = Path(db_path)
        sub = normalize_subsystem_name(subsystem) if subsystem else infer_subsystem_from_path(target)
        eff_mmap = default_mmap_bytes_for_subsystem(sub) if mmap_bytes is None else mmap_bytes
        timeout_s = max(1.0, float(_clamp_nonneg_int(busy_timeout_ms, DEFAULT_BUSY_TIMEOUT_MS)) / 1000.0)
        if readonly:
            abs_p = Path(os.path.abspath(os.fspath(target)))
            posix = abs_p.as_posix()
            if not posix.startswith("/"):
                posix = "/" + posix
            uri = f"file:{_url_quote(posix, safe='/:')}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=timeout_s, check_same_thread=check_same_thread)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(os.fspath(target), timeout=timeout_s, check_same_thread=check_same_thread)
        try:
            apply_studio_sqlite_pragmas(
                conn,
                readonly=readonly,
                mmap_bytes=eff_mmap,
                cache_kib=cache_kib,
                busy_timeout_ms=busy_timeout_ms,
            )
            if register:
                self.register(conn, sub, readonly=readonly)
            return conn
        except BaseException:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            raise

    def shrink_inactive(
        self,
        active_subsystems: str | Iterable[str] | None = None,
        *,
        checkpoint: bool = True,
        lock_timeout_s: float = 0.05,
    ) -> dict[str, Any]:
        """Shrink page caches and passively checkpoint WAL for all connections outside ``active_subsystems``."""
        if isinstance(active_subsystems, str):
            norm_active = {normalize_subsystem_name(active_subsystems)} if active_subsystems.strip() else set()
        elif active_subsystems is not None:
            norm_active = {
                normalize_subsystem_name(item)
                for item in active_subsystems
                if isinstance(item, str) and item.strip()
            }
        else:
            norm_active = set()

        with self._guard:
            snapshot = [
                (rec.token, rec.conn, rec.subsystem, rec.readonly, rec.lock)
                for rec in self._entries.values()
                if rec.conn is not None
            ]

        shrunk_count = 0
        checkpointed_count = 0
        skipped_active = 0
        skipped_busy = 0
        degraded_count = 0
        pruned_tokens: list[str] = []
        shrunk_subs: set[str] = set()

        for tok, conn, sub, is_ro, lock in snapshot:
            if conn is None:
                continue
            if sub in norm_active:
                skipped_active += 1
                continue
            if not _acquire_optional_lock(lock, lock_timeout_s):
                skipped_busy += 1
                continue
            try:
                res = shrink_sqlite_memory(conn, checkpoint=(checkpoint and not is_ro))
            finally:
                _release_optional_lock(lock)

            if res.get("closed"):
                pruned_tokens.append(tok)
                continue
            if res.get("shrunk"):
                shrunk_count += 1
                shrunk_subs.add(sub)
            if res.get("checkpointed"):
                checkpointed_count += 1
            if res.get("busy"):
                skipped_busy += 1
            if res.get("degraded"):
                degraded_count += 1

        if pruned_tokens:
            with self._guard:
                for tok in pruned_tokens:
                    rec = self._entries.pop(tok, None)
                    if rec is not None:
                        if rec.conn is not None:
                            self._conn_id_to_token.pop(id(rec.conn), None)
                        rec.conn = None
                        rec.lock = None

        now = time.time()
        with self._guard:
            self._shrink_runs += 1
            self._last_shrink_at = now

        # Explicitly drop local connection references before returning (gc.disable() friendly)
        del snapshot
        return {
            "shrunk_count": shrunk_count,
            "checkpointed_count": checkpointed_count,
            "skipped_active": skipped_active,
            "skipped_busy": skipped_busy,
            "degraded_count": degraded_count,
            "pruned_closed": len(pruned_tokens),
            "subsystems_shrunk": sorted(shrunk_subs),
        }

    release_inactive_caches = shrink_inactive

    def shrink_all(self, *, checkpoint: bool = True) -> dict[str, Any]:
        """Shrink page caches across every registered connection."""
        return self.shrink_inactive(None, checkpoint=checkpoint)

    def close_all_registered(
        self,
        *,
        truncate_wal: bool = True,
        lock_timeout_s: float = 2.0,
    ) -> dict[str, Any]:
        """Drain WAL, unmap MMAP views, close all registered SQLite connections, and clear references."""
        with self._guard:
            records = list(self._entries.values())
            self._entries.clear()
            self._conn_id_to_token.clear()
            self._close_all_runs += 1

        closed_count = 0
        checkpointed_count = 0
        skipped_busy = 0
        degraded_count = 0
        error_count = 0
        subsystems: set[str] = set()

        for rec in records:
            conn = rec.conn
            lock = rec.lock
            sub = rec.subsystem
            is_ro = rec.readonly
            rec.conn = None
            rec.lock = None
            if conn is None:
                continue
            subsystems.add(sub)
            acquired = _acquire_optional_lock(lock, lock_timeout_s)
            if lock is not None and not acquired:
                skipped_busy += 1
                _log.debug(
                    "close_all_registered skipped locked SQLite connection (subsystem=%s, timeout=%.2fs)",
                    sub,
                    float(lock_timeout_s),
                )
                del conn
                del lock
                continue
            try:
                try:
                    if getattr(conn, "in_transaction", False):
                        conn.rollback()
                except sqlite3.Error:
                    pass

                # Unmap Windows MapViewOfFile section before WAL truncation & close
                try:
                    _exec_drain(conn, "PRAGMA mmap_size=0")
                except sqlite3.Error:
                    pass

                if truncate_wal and not is_ro:
                    qonly = bool(_pragma_int(conn, "PRAGMA query_only", 0))
                    if not qonly:
                        try:
                            row = _exec_one_row(conn, "PRAGMA wal_checkpoint(TRUNCATE)")
                            busy_flag = int(row[0] or 0) if row is not None and len(row) >= 1 else 0
                            if busy_flag != 0:
                                degraded_count += 1
                                _exec_one_row(conn, "PRAGMA wal_checkpoint(PASSIVE)")
                            else:
                                checkpointed_count += 1
                        except sqlite3.Error:
                            degraded_count += 1

                try:
                    conn.close()
                    closed_count += 1
                except sqlite3.Error:
                    error_count += 1
            finally:
                if acquired:
                    _release_optional_lock(lock)
            del conn
            del lock

        records.clear()
        del records
        return {
            "closed": closed_count,
            "closed_count": closed_count,
            "checkpointed_count": checkpointed_count,
            "skipped_busy": skipped_busy,
            "degraded_count": degraded_count,
            "error_count": error_count,
            "subsystems": sorted(subsystems),
        }

    def profile_snapshot(self) -> dict[str, Any]:
        """Return a path-free, credential-free tuning and coordinator state snapshot for diagnostics."""
        with self._guard:
            by_sub: dict[str, int] = {}
            ro_count = 0
            for rec in self._entries.values():
                if rec.conn is None:
                    continue
                by_sub[rec.subsystem] = by_sub.get(rec.subsystem, 0) + 1
                if rec.readonly:
                    ro_count += 1
            reg_total = sum(by_sub.values())
            shrink_runs = self._shrink_runs
            close_runs = self._close_all_runs
        return {
            "profile": TUNING_PROFILE_NAME,
            "subsystem_count": len(STUDIO_SUBSYSTEM_DBS),
            "subsystems": [sub for sub, _fname in STUDIO_SUBSYSTEM_DBS],
            "defaults": {
                "journal_mode": "wal",
                "synchronous": DEFAULT_SYNCHRONOUS,
                "temp_store": DEFAULT_TEMP_STORE,
                "mmap_bytes": DEFAULT_MMAP_BYTES,
                "cache_kib": DEFAULT_CACHE_KIB,
                "busy_timeout_ms": DEFAULT_BUSY_TIMEOUT_MS,
            },
            "coordinator": {
                "registered_connections": reg_total,
                "readonly_connections": ro_count,
                "registered_by_subsystem": dict(sorted(by_sub.items())),
                "shrink_runs": shrink_runs,
                "close_all_runs": close_runs,
            },
        }


DEFAULT_SQLITE_COORDINATOR = SqliteMemoryCoordinator()


def close_connection_safely(
    conn: sqlite3.Connection | None,
    *,
    checkpoint_truncate: bool = True,
    coordinator: SqliteMemoryCoordinator | None = None,
) -> None:
    """Unregister, unmap MMAP, run safe non-blocking WAL TRUNCATE, and close a SQLite handle.

    Gracefully degrades on read-only, busy/locked, or already-closed handles so Windows
    ``gc.disable()`` directory cleanup always succeeds immediately.
    """
    if conn is None:
        return
    coord = DEFAULT_SQLITE_COORDINATOR if coordinator is None else coordinator
    try:
        coord.unregister(conn)
    except Exception:
        pass
    try:
        if getattr(conn, "in_transaction", False):
            conn.rollback()
    except sqlite3.Error:
        pass
    try:
        _exec_drain(conn, "PRAGMA busy_timeout=0")
    except sqlite3.Error:
        pass
    try:
        _exec_drain(conn, "PRAGMA mmap_size=0")
    except sqlite3.Error:
        pass
    if checkpoint_truncate:
        try:
            if not bool(_pragma_int(conn, "PRAGMA query_only", 0)):
                _exec_one_row(conn, "PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
    try:
        conn.close()
    except sqlite3.Error:
        pass


def get_sqlite_memory_coordinator() -> SqliteMemoryCoordinator:
    """Return the process-wide default ``SqliteMemoryCoordinator``."""
    return DEFAULT_SQLITE_COORDINATOR


def studio_db_tuning_profile(coordinator: SqliteMemoryCoordinator | None = None) -> dict[str, Any]:
    """Return the diagnostic ``db_tuning_profile`` dict without touching disk or leaking paths."""
    coord = DEFAULT_SQLITE_COORDINATOR if coordinator is None else coordinator
    return coord.profile_snapshot()


__all__ = [
    "DEFAULT_BUSY_TIMEOUT_MS",
    "DEFAULT_CACHE_KIB",
    "DEFAULT_MMAP_BYTES",
    "DEFAULT_SQLITE_COORDINATOR",
    "DEFAULT_SYNCHRONOUS",
    "DEFAULT_TEMP_STORE",
    "PRIMARY_SUBSYSTEM_NAMES",
    "SECONDARY_MMAP_BYTES",
    "STUDIO_DB_TO_SUBSYSTEM",
    "STUDIO_SUBSYSTEM_DBS",
    "STUDIO_SUBSYSTEM_NAMES",
    "TUNING_PROFILE_NAME",
    "SqliteMemoryCoordinator",
    "apply_studio_sqlite_pragmas",
    "close_connection_safely",
    "default_mmap_bytes_for_subsystem",
    "get_sqlite_memory_coordinator",
    "infer_subsystem_from_path",
    "normalize_subsystem_name",
    "shrink_sqlite_memory",
    "studio_db_tuning_profile",
]
