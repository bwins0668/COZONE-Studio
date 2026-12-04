"""Runtime-only, fixed library organization scopes and transactional metadata edits.

Scopes carry original row identities rather than reusable SQLite ids alone.  They are
not a serialized selection or a promise to recover an unfinished edit after restart.
Filesystem inspection of media is deliberately left to callers, outside the DB lock.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from typing import Callable, Iterable


class LibraryScopeError(RuntimeError):
    """A fixed organization scope cannot be used for this operation."""


class LibraryScopeCancelled(LibraryScopeError):
    """Cancellation won before the edit's commit."""


class LibraryScopeChanged(LibraryScopeError):
    """The original database or one of its original members no longer matches."""


class LibraryScopeUnsupported(LibraryScopeError):
    """The original database cannot perform the requested metadata edit."""


@dataclass(frozen=True)
class LibraryMember:
    id: int
    platform: str
    work_id: str
    folder: str
    added_at: float


@dataclass(frozen=True)
class LibraryScope:
    members: tuple[LibraryMember, ...]
    query: tuple[tuple[str, object], ...]
    _owner: object = field(repr=False)
    _database: tuple = field(repr=False)

    @property
    def count(self) -> int:
        return len(self.members)

    def query_dict(self) -> dict:
        return dict(self.query)


@dataclass(frozen=True)
class LibraryOrganizeReceipt:
    committed: bool
    count: int
    changed: int
    tags_added: int = 0
    tags_removed: int = 0
    favorites_changed: int = 0
    seen_changed: int = 0


_FILTERS = ("text", "platform", "author", "date_from", "date_to", "kind",
            "favorite", "tag", "new", "sort", "src", "added_since", "author_contains")
_PAGING = {"after", "offset", "limit"}
_IDENTITY = "i.id,i.platform,i.work_id,i.folder,i.added_at"
_CHUNK = 400
_NO_SCOPE = object()


def database_file_identity(path: str) -> tuple | None:
    if path == ":memory:":
        return None
    st = os.stat(path)
    return ("file", os.path.normcase(os.path.realpath(os.path.abspath(path))), st.st_dev, st.st_ino)


def _cancel(cancelled) -> None:
    if cancelled is None:
        return
    check = cancelled if callable(cancelled) else getattr(cancelled, "is_set", None)
    if not callable(check):
        raise TypeError("取消条件必须是函数或 Event")
    if check():
        raise LibraryScopeCancelled("已取消，本次整理未提交")


def _database(lib, c) -> tuple:
    if lib.path == ":memory:":
        # A Library has one connection per thread; these are distinct in-memory DBs.
        return ("memory", c)
    try:
        actual = database_file_identity(lib.path)
    except OSError as e:
        raise LibraryScopeChanged("原资料库已不可用，请重新检查范围") from e
    if actual != lib._scope_file_id:
        raise LibraryScopeChanged("原资料库已被替换，请重新检查范围")
    return actual


def _preflight(lib, scope=_NO_SCOPE) -> None:
    """Reject a stale owner/path before _conn can create a DB or set its WAL mode.

    This is an early observation, not an atomic filesystem lease.  Keep the
    transaction's original _validate checks as well, including before commit.
    """
    if scope is not _NO_SCOPE and (
            not isinstance(scope, LibraryScope) or scope._owner is not lib._scope_owner):
        raise LibraryScopeChanged("整理范围来自其他资料库，请重新检查")
    if lib.path == ":memory:":
        if scope is not _NO_SCOPE:
            current = getattr(lib._local, "conn", None)
            if current is None or scope._database != ("memory", current):
                raise LibraryScopeChanged("原资料库连接已变化，请重新检查范围")
        return
    actual = _database(lib, None)  # file identity only; never opens SQLite
    if scope is not _NO_SCOPE and scope._database != actual:
        raise LibraryScopeChanged("原资料库连接已变化，请重新检查范围")


def _member(row) -> LibraryMember:
    try:
        member = LibraryMember(int(row["id"]), str(row["platform"]), str(row["work_id"]),
                               str(row["folder"]), float(row["added_at"]))
    except (KeyError, IndexError, TypeError, ValueError) as e:
        raise LibraryScopeChanged("作品身份不完整，请重新检查范围") from e
    if member.id <= 0 or not math.isfinite(member.added_at):
        raise LibraryScopeChanged("作品身份无效，请重新检查范围")
    return member


def _query(query) -> dict:
    q = dict(query or {})
    if set(q) - set(_FILTERS) - _PAGING:
        raise ValueError("整理范围包含未知筛选条件")
    q = {key: value for key, value in q.items() if key not in _PAGING}
    for value in q.values():
        if value is not None and type(value) not in (str, int, float, bool):
            raise TypeError("整理范围筛选条件必须是简单值")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("整理范围筛选值无效")
    return q


def _parts(values):
    for start in range(0, len(values), _CHUNK):
        yield values[start:start + _CHUNK]


def _begin(c, write=False) -> None:
    # Never commit or roll back a transaction owned by an existing caller (e.g. scan).
    if c.in_transaction:
        raise LibraryScopeUnsupported("资料库正在处理其他事务，请稍后重试")
    c.execute("BEGIN IMMEDIATE" if write else "BEGIN")


def _validate(lib, c, scope: LibraryScope, cancelled=None) -> None:
    if not isinstance(scope, LibraryScope) or scope._owner is not lib._scope_owner:
        raise LibraryScopeChanged("整理范围来自其他资料库，请重新检查")
    if _database(lib, c) != scope._database:
        raise LibraryScopeChanged("原资料库连接已变化，请重新检查范围")
    ids = [m.id for m in scope.members]
    if len(ids) != len(set(ids)):
        raise LibraryScopeChanged("整理范围存在重复作品身份")
    for chunk in _parts(scope.members):
        _cancel(cancelled)
        marks = ",".join("?" * len(chunk))
        found = {_member(row) for row in c.execute(
            f"SELECT {_IDENTITY} FROM items i WHERE i.id IN ({marks}) "
            "AND EXISTS(SELECT 1 FROM files f WHERE f.item_id=i.id)", [m.id for m in chunk])}
        if found != set(chunk):
            raise LibraryScopeChanged("原范围内的作品已变化，请重新检查后再整理")


def capture_scope(lib, query: dict | None = None, rows: Iterable[dict] | None = None,
                  cancelled: Callable[[], bool] | None = None) -> LibraryScope:
    q = _query(query)
    selected = None
    if rows is not None:
        unique = {}
        for row in rows:
            _cancel(cancelled)
            member = _member(row)
            if member.id in unique and unique[member.id] != member:
                raise LibraryScopeChanged("同一作品编号对应了不同作品，请重新检查范围")
            unique[member.id] = member
        selected = tuple(unique.values())
    _cancel(cancelled)
    with lib._wlock:
        _cancel(cancelled)
        _preflight(lib)
        c = lib._conn()
        db = _database(lib, c)
        _begin(c)
        try:
            if selected is None:
                # Membership does not depend on sorting or paging.  In particular,
                # sort=size makes _where omit EXISTS because search adds a size JOIN;
                # this identity-only SELECT must use the normal kind EXISTS instead.
                where, params, _join = lib._where(
                    q.get("text", ""), q.get("platform"), q.get("author"), q.get("date_from"),
                    q.get("date_to"), q.get("kind"), favorite=q.get("favorite"), tag=q.get("tag"),
                    new=q.get("new"), src=q.get("src"), added_since=q.get("added_since"),
                    author_contains=q.get("author_contains", False))
                cursor = c.execute(f"SELECT {_IDENTITY} FROM items i{where} ORDER BY i.date DESC,i.id DESC",
                                   params)
                captured = []
                while True:
                    _cancel(cancelled)
                    batch = cursor.fetchmany(_CHUNK)
                    if not batch:
                        break
                    captured.extend(_member(row) for row in batch)
                selected = tuple(captured)
            scope = LibraryScope(selected, tuple(sorted(q.items())), lib._scope_owner, db)
            _validate(lib, c, scope, cancelled)
            _cancel(cancelled)
            return scope
        finally:
            c.rollback()                    # read transaction only; no caller transaction was entered


def organize_scope(lib, scope: LibraryScope, *, add_tags=(), remove_tags=(), favorite: bool | None = None,
                   mark_seen: bool = False, cancelled=None) -> LibraryOrganizeReceipt:
    from .library import normalize_tags

    if favorite is not None and type(favorite) is not bool:
        raise TypeError("收藏操作必须为保持、收藏或取消收藏")
    if type(mark_seen) is not bool:
        raise TypeError("标为已看操作必须是布尔值")
    add, remove = normalize_tags(add_tags), normalize_tags(remove_tags)
    if {t.casefold() for t in add} & {t.casefold() for t in remove}:
        raise ValueError("同一标签不能同时添加和移除")
    _cancel(cancelled)
    with lib._wlock:
        _cancel(cancelled)
        _preflight(lib, scope)
        c = lib._conn()
        _begin(c, write=True)
        try:
            _validate(lib, c, scope, cancelled)
            if favorite is not None and not lib.has_favorite:
                raise LibraryScopeUnsupported("当前资料库不支持收藏整理")
            if mark_seen and not lib.has_new:
                raise LibraryScopeUnsupported("当前资料库不支持标为已看")
            if (add or remove) and not all(lib._has_column(c, "tags", col) for col in ("item_id", "tag")):
                raise LibraryScopeUnsupported("当前资料库不支持标签整理")
            changed = set()
            n_add = n_remove = n_favorite = n_seen = 0
            for members in _parts(scope.members):
                _cancel(cancelled)
                ids = [m.id for m in members]
                marks = ",".join("?" * len(ids))
                for tag in add:
                    actual = c.execute(
                        "INSERT OR IGNORE INTO tags(item_id,tag) SELECT id,? FROM items "
                        f"WHERE id IN ({marks}) RETURNING item_id", [tag, *ids]).fetchall()
                    n_add += len(actual)
                    changed.update(row[0] for row in actual)
                for tag in remove:
                    actual = c.execute(f"DELETE FROM tags WHERE tag=? AND item_id IN ({marks}) RETURNING item_id",
                                       [tag, *ids]).fetchall()
                    n_remove += len(actual)
                    changed.update(row[0] for row in actual)
                if favorite is not None:
                    value = int(favorite)
                    actual = c.execute(f"UPDATE items SET favorite=? WHERE favorite<>? AND id IN ({marks}) "
                                       "RETURNING id", [value, value, *ids]).fetchall()
                    n_favorite += len(actual)
                    changed.update(row[0] for row in actual)
                if mark_seen:
                    actual = c.execute(f"UPDATE items SET is_new=0 WHERE is_new=1 AND id IN ({marks}) RETURNING id",
                                       ids).fetchall()
                    n_seen += len(actual)
                    changed.update(row[0] for row in actual)
            _validate(lib, c, scope, cancelled)
            _cancel(cancelled)               # the last cancellation point is strictly before commit
            receipt = LibraryOrganizeReceipt(True, scope.count, len(changed), n_add, n_remove, n_favorite, n_seen)
            c.commit()
            if changed:
                lib.revision += 1
            return receipt                 # never report cancellation after a successful commit
        except BaseException:
            c.rollback()
            raise


def scope_files(lib, scope: LibraryScope, cancelled=None) -> tuple[dict, ...]:
    _cancel(cancelled)
    with lib._wlock:
        _cancel(cancelled)
        _preflight(lib, scope)
        c = lib._conn()
        _begin(c)
        try:
            _validate(lib, c, scope, cancelled)
            result = []
            for members in _parts(scope.members):
                _cancel(cancelled)
                ids = [m.id for m in members]
                marks = ",".join("?" * len(ids))
                result.extend(dict(row) for row in c.execute(
                    "SELECT id,item_id,path,size,ext,kind,mtime FROM files "
                    f"WHERE item_id IN ({marks}) ORDER BY item_id,path", ids))
            _validate(lib, c, scope, cancelled)
            _cancel(cancelled)
            return tuple(result)
        finally:
            c.rollback()
