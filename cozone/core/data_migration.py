"""Publish a verified copy of a legacy profile without changing the source."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import stat
import tempfile
from typing import TYPE_CHECKING, Any

from .durable import atomic_write_text
from .legacy_names import LEGACY_APP_NAME, PRODUCT_NAME, legacy_profile_directory, profile_directory

if TYPE_CHECKING:
    import sqlite3

MARKER = ".migration-complete.json"
PARTIAL_MARKER = ".migration-in-progress"
MARKER_VERSION = 1
EXCLUDED_DIRECTORIES = {"logs", "thumbs", "cache", "probe_tmp"}
DATABASE_SUFFIXES = {".db", ".sqlite", ".sqlite3"}
_PROXY_FILE = Path("proxy", "subscriptions.dpapi")
_LOGGER = logging.getLogger(__name__)


def _get_sqlite3() -> Any:
    mod = globals().get("sqlite3")
    if mod is None:
        import sqlite3 as _sqlite3

        globals()["sqlite3"] = _sqlite3
        mod = _sqlite3
    return mod


def _is_sqlite_error(exc: BaseException) -> bool:
    mod = globals().get("sqlite3")
    if mod is None:
        return False
    return isinstance(exc, mod.Error)


def _get_private_directory() -> Any:
    fn = globals().get("private_directory")
    if fn is None:
        from .proxy_secrets import private_directory as _private_directory

        fn = _private_directory
    return fn


def _get_private_write() -> Any:
    fn = globals().get("private_write")
    if fn is None:
        from .proxy_secrets import private_write as _private_write

        fn = _private_write
    return fn


def __getattr__(name: str) -> Any:
    if name == "sqlite3":
        return _get_sqlite3()
    if name == "private_directory":
        from .proxy_secrets import private_directory as _private_directory

        globals()["private_directory"] = _private_directory
        return _private_directory
    if name == "private_write":
        from .proxy_secrets import private_write as _private_write

        globals()["private_write"] = _private_write
        return _private_write
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@dataclass(frozen=True)
class MigrationResult:
    ready: bool
    copied: int = 0
    reason: str = ""


def _inspect(path: Path) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise OSError("profile contains a link or reparse point")
    return info


def _present(path: Path) -> bool:
    try:
        _inspect(path)
    except FileNotFoundError:
        return False
    return True


def _files(root: Path):
    if not stat.S_ISDIR(_inspect(root).st_mode):
        raise OSError("legacy profile is not a directory")
    for path in sorted(root.iterdir()):
        lower = path.name.casefold()
        if lower in EXCLUDED_DIRECTORIES or lower.endswith(("-wal", "-shm", "-journal")):
            continue
        info = _inspect(path)
        if stat.S_ISDIR(info.st_mode):
            yield from _files(path)
        elif stat.S_ISREG(info.st_mode):
            yield path
        else:
            raise OSError("profile contains a non-regular file")


def _fingerprint(path: Path) -> tuple[int, str]:
    before = _inspect(path)
    if not stat.S_ISREG(before.st_mode):
        raise OSError("profile source is not a regular file")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    after = _inspect(path)
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
        raise OSError("profile file changed while being read")
    return after.st_size, digest


def _copy_file(source: Path, destination: Path) -> None:
    fingerprint = _fingerprint(source)
    shutil.copy2(source, destination, follow_symlinks=False)
    if _fingerprint(destination) != fingerprint or _fingerprint(source) != fingerprint:
        raise OSError("profile copy failed byte verification")


def _snapshot_state(source: Path) -> tuple:
    journal = source.with_name(source.name + "-journal")
    if _present(journal) and _inspect(journal).st_size:
        raise OSError("database has a pending rollback journal")
    wal = source.with_name(source.name + "-wal")
    return _fingerprint(source), _fingerprint(wal) if _present(wal) else None


def _integrity_check(connection: sqlite3.Connection) -> None:
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise OSError("copied database failed integrity check")


def _copy_database(source: Path, destination: Path) -> None:
    # Let SQLite recover the verified WAL in private staging. Opening the
    # original directly could update its shared-memory file, and immutable mode
    # can omit its live WAL. A changing database never produces a published copy.
    source_wal = source.with_name(source.name + "-wal")
    for _ in range(3):
        before = _snapshot_state(source)
        with tempfile.TemporaryDirectory(prefix=".sqlite-copy-", dir=destination.parent) as staging:
            staged = Path(staging) / source.name
            try:
                _copy_file(source, staged)
                if before[1] is not None:
                    _copy_file(source_wal, staged.with_name(staged.name + "-wal"))
            except OSError:
                if _snapshot_state(source) != before:
                    continue
                raise
            if _snapshot_state(source) != before:
                continue
            sql = _get_sqlite3()
            with closing(sql.connect(staged, timeout=10.0)) as original:
                with closing(sql.connect(destination, timeout=10.0)) as target:
                    original.backup(target)
                    _integrity_check(target)
            if _snapshot_state(source) == before:
                return
            destination.unlink()
    raise OSError("database changed during all backup attempts")


def _redirect_path(value: str, old: Path, new: Path) -> str:
    normalized = value.replace("\\", "/")
    prefix = old.as_posix().rstrip("/")
    left, right = (normalized.casefold(), prefix.casefold()) if os.name == "nt" else (normalized, prefix)
    if left == right or left.startswith(right + "/"):
        suffix = value[len(prefix):]
        replacement = new.as_posix() if "/" in value and "\\" not in value else str(new)
        return replacement + suffix
    return value


def _redirect_document(value, old: Path, new: Path):
    if isinstance(value, str):
        return _redirect_path(value, old, new)
    if isinstance(value, list):
        return [_redirect_document(item, old, new) for item in value]
    if isinstance(value, dict):
        rewritten = {_redirect_path(key, old, new): _redirect_document(item, old, new)
                     for key, item in value.items()}
        if len(rewritten) != len(value):
            raise ValueError("profile path rewrite would merge two keys")
        return rewritten
    return value


def _write_json(path: Path, value) -> None:
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))


def _update_settings(value: dict, previous_downloads: Path) -> None:
    old_out = value.get("out_dir")
    if not isinstance(old_out, str) or not old_out.strip() or Path(old_out) == previous_downloads:
        value["out_dir"] = str(previous_downloads)
    actual_downloads = Path(value["out_dir"]).absolute()
    previous_bt = actual_downloads / "bt"
    old_bt = value.get("bt_dir")
    if not isinstance(old_bt, str) or not old_bt.strip():
        value["bt_dir"] = str(previous_bt)


def _rewrite_json(path: Path, source: Path, target: Path, *, settings: bool = False) -> bool:
    value = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
    updated = _redirect_document(value, source, target)
    if settings and isinstance(updated, dict):
        _update_settings(updated, Path.home() / "Downloads" / LEGACY_APP_NAME)
    if updated == value and path.exists():
        return False
    _write_json(path, updated)
    return True


def _identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _rewrite_cell(value, source: Path, target: Path):
    if not isinstance(value, str):
        return value
    directly = _redirect_path(value, source, target)
    if directly != value or not value.startswith(("{", "[")):
        return directly
    try:
        original = json.loads(value)
    except ValueError:
        return value
    updated = _redirect_document(original, source, target)
    return value if updated == original else json.dumps(updated, ensure_ascii=False, separators=(",", ":"))


def _rewrite_database(path: Path, source: Path, target: Path) -> bool:
    changed = False
    sql = _get_sqlite3()
    with closing(sql.connect(path, timeout=10.0)) as connection, connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN")
        connection.execute("PRAGMA defer_foreign_keys=ON")
        for _, name, kind, _, without_rowid, _ in connection.execute("PRAGMA table_list").fetchall():
            if kind != "table" or name.startswith("sqlite_"):
                continue
            table = _identifier(name)
            writable = [row for row in connection.execute(f"PRAGMA table_xinfo({table})") if not row[6]]
            if not writable:
                continue
            names = [row[1] for row in writable]
            columns = [_identifier(name) for name in names]
            if without_rowid:
                identity = [_identifier(row[1]) for row in writable if row[5]]
            else:
                hidden = next((key for key in ("_rowid_", "rowid", "oid") if key not in names), None)
                if hidden is None:
                    raise ValueError("database row identity is shadowed")
                identity = [hidden]
            query = f"SELECT {', '.join(identity + columns)} FROM {table}"
            updates = []
            for row in connection.execute(query):
                key = row[:len(identity)]
                before = row[len(identity):]
                after = [_rewrite_cell(value, source, target) for value in before]
                if tuple(after) != before:
                    updates.append((key, before, after))
            for key, before, after in updates:
                assignments = [f"{column}=?" for column, old, new in zip(columns, before, after) if old != new]
                values = [new for old, new in zip(before, after) if old != new]
                where = " AND ".join(f"{column}=?" for column in identity)
                connection.execute(f"UPDATE {table} SET {', '.join(assignments)} WHERE {where}", (*values, *key))
                changed = True
        _integrity_check(connection)
    return changed


def _proxy_paths() -> tuple[Path, Path]:
    local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")).absolute()
    return local / LEGACY_APP_NAME / _PROXY_FILE, local / PRODUCT_NAME / _PROXY_FILE


def _copy_proxy(source: Path, target: Path) -> bool:
    if not _present(source) or _present(target):
        return False
    for parent in (source.parent, source.parent.parent):
        _inspect(parent)
    before = _fingerprint(source)
    data = source.read_bytes()
    if (len(data), hashlib.sha256(data).hexdigest()) != before or _fingerprint(source) != before:
        raise OSError("proxy subscriptions changed during copy")
    _get_private_write()(target, data)
    if _fingerprint(target) != before:
        raise OSError("copied proxy subscriptions failed byte verification")
    return True


def _clean_partial(base: Path) -> None:
    for partial in base.glob(f"{PRODUCT_NAME}.partial-*"):
        if partial.parent != base or not partial.name.removeprefix(f"{PRODUCT_NAME}.partial-").isdigit():
            continue
        try:
            if not stat.S_ISDIR(_inspect(partial).st_mode):
                continue
            flag = partial / PARTIAL_MARKER
            if _present(flag) and flag.read_text(encoding="utf-8") == str(MARKER_VERSION):
                shutil.rmtree(partial)
        except OSError:
            _LOGGER.warning("无法清理上次的迁移副本")


def _write_marker(target: Path, source: Path | None, count: int, rewrites: list[str], unresolved: list[str]) -> None:
    _write_json(target / MARKER, {"version": MARKER_VERSION, "source": str(source) if source else None,
                                 "files": count, "time": datetime.now(timezone.utc).isoformat(),
                                 "rewritten": rewrites, "unresolved": unresolved})


def _failure(base: Path, reason: str, detail: str) -> MigrationResult:
    _LOGGER.warning("配置迁移失败 [%s]", detail)
    try:
        _inspect(base)
        log = base / "COZONE-migration.log"
        if _present(log) and not stat.S_ISREG(_inspect(log).st_mode):
            raise OSError("migration log is not a regular file")
        atomic_write_text(log, f"{datetime.now(timezone.utc).isoformat()} {detail}\n")
    except OSError:
        pass
    return MigrationResult(False, reason=reason)


def migrate_profile() -> MigrationResult:
    """Copy once, after the caller has excluded old and concurrent GUI instances."""
    source, target = legacy_profile_directory(), profile_directory()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        _inspect(target.parent)
        target_exists = _present(target)
        marker = target / MARKER
        if target_exists and _present(marker):
            if json.loads(marker.read_text(encoding="utf-8")).get("version") != MARKER_VERSION:
                raise OSError("unknown migration marker")
            _clean_partial(target.parent)
            return MigrationResult(True)

        _clean_partial(target.parent)
        proxy_source, proxy_target = _proxy_paths()
        if not _present(source):
            target.mkdir(exist_ok=True)
            copied = int(_copy_proxy(proxy_source, proxy_target))
            _write_marker(target, None, copied, [], [])
            return MigrationResult(True, copied)
        if target_exists and any(target.iterdir()):
            return _failure(target.parent, "occupied", "destination already has unmarked profile data")

        files = list(_files(source))
        required = sum(_inspect(path).st_size for path in files)
        for path in files:
            wal = path.with_name(path.name + "-wal")
            if path.suffix.lower() in DATABASE_SUFFIXES and _present(wal):
                required += _inspect(wal).st_size
        if shutil.disk_usage(target.parent).free < (required * 6 + 4) // 5:
            return _failure(target.parent, "space", "insufficient disk space")

        partial = target.parent / f"{PRODUCT_NAME}.partial-{os.getpid()}"
        partial.mkdir(mode=0o700)
        (partial / PARTIAL_MARKER).write_text(str(MARKER_VERSION), encoding="utf-8")
        _get_private_directory()(partial)
        rewrites, unresolved = [], []
        for path in files:
            relative = path.relative_to(source)
            copy = partial / relative
            copy.parent.mkdir(parents=True, exist_ok=True)
            suffix = copy.suffix.lower()
            if suffix in DATABASE_SUFFIXES:
                _copy_database(path, copy)
            else:
                _copy_file(path, copy)
            try:
                if suffix in DATABASE_SUFFIXES:
                    changed = _rewrite_database(copy, source, target)
                elif suffix == ".json":
                    changed = _rewrite_json(copy, source, target, settings=relative == Path("settings.json"))
                else:
                    changed = False
            except Exception as err:
                if isinstance(err, (ValueError, RecursionError, OSError)) or _is_sqlite_error(err):
                    unresolved.append(relative.as_posix())
                else:
                    raise
            else:
                if changed:
                    rewrites.append(relative.as_posix())
        settings = partial / "settings.json"
        if not settings.exists():
            _rewrite_json(settings, source, target, settings=True)
        copied = len(files) + int(_copy_proxy(proxy_source, proxy_target))
        _write_marker(partial, source, copied, rewrites, unresolved)
        if target_exists:
            target.rmdir()
        os.replace(partial, target)
        try:
            (target / PARTIAL_MARKER).unlink()
        except OSError:
            _LOGGER.warning("迁移完成，但临时标记未能移除")
        return MigrationResult(True, copied)
    except Exception as error:
        if not (isinstance(error, (OSError, ValueError, RuntimeError, AttributeError)) or _is_sqlite_error(error)):
            raise
        code = getattr(error, "winerror", None) or getattr(error, "errno", None)
        detail = f"{type(error).__name__}:{code}" if code else type(error).__name__
        return _failure(target.parent, "copy", detail)
