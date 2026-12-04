"""Fixed library scopes and atomic metadata edits over real temporary SQLite DBs.

Pure core tests: no Qt, native app, account, platform request, or file opening.
"""
from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from cozone.core.library import (
    Library, LibraryScopeCancelled, LibraryScopeChanged, LibraryScopeUnsupported,
)


def _index(lib, root, work, *, domain="a.example", author="alice", kind="image", new=True):
    path = root / "sites" / domain / author / f"20260101_{work}_1.{('jpg' if kind == 'image' else 'mp4')}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"owned temporary media bytes" * 8)
    added = lib.add_file(path, root=root, meta={
        "platform": "sites", "author": author, "work_id": work, "date": "20260101",
        "caption": "space launch #topic", "url": f"https://{domain}/{author}/{work}",
    }, new=new, src="sub-a")
    assert added is not None
    return lib.row(added["item_id"])


@pytest.fixture(params=["fts", "like"])
def indexed(request, og_tmp):
    root = og_tmp / "downloads"
    lib = Library(og_tmp / "library.db", fts=request.param == "fts", timeout=0.05)
    assert lib.fts is (request.param == "fts")
    rows = {
        "A": _index(lib, root, "A"),
        "B": _index(lib, root, "B", kind="video"),
        "C": _index(lib, root, "C", domain="b.example"),
        "D": _index(lib, root, "D", author="bob", new=False),
    }
    lib.add_tags([row["id"] for row in rows.values()], ["Keep", "Old"])
    lib.set_favorite([rows["A"]["id"], rows["B"]["id"]])
    yield lib, root, rows
    lib.close()


def _state(lib):
    c = lib._conn()
    return {
        "items": [tuple(r) for r in c.execute("SELECT * FROM items ORDER BY id")],
        "tags": [tuple(r) for r in c.execute("SELECT item_id,tag FROM tags ORDER BY item_id,tag")],
        "files": [tuple(r) for r in c.execute("SELECT * FROM files ORDER BY id")],
        "revision": lib.revision,
    }


def test_full_combination_matches_search_without_paging_and_keeps_query_fixed(indexed):
    lib, _root, rows = indexed
    query = dict(text="space launch #topic", platform="sites:a.example", author="a.example\x1falice",
                 date_from="2026-01-01", date_to="2026-12-31", kind="image", favorite=True,
                 tag="keep", new=True, src="sub-a", added_since=time.time() - 60, sort="size")
    expected = {r["id"] for r in lib.search(**query, limit=-1)}
    assert expected == {rows["A"]["id"]}
    scope = lib.capture_scope({**query, "limit": 1, "offset": 999, "after": (999, 999)})
    assert {m.id for m in scope.members} == expected
    assert scope.count == 1 and scope.query_dict() == query
    query["platform"] = "sites:b.example"
    assert scope.query_dict()["platform"] == "sites:a.example"
    receipt = lib.organize_scope(scope, add_tags="New", remove_tags="OLD", favorite=False, mark_seen=True)
    assert (receipt.committed, receipt.count, receipt.changed) == (True, 1, 1)
    assert (receipt.tags_added, receipt.tags_removed, receipt.favorites_changed, receipt.seen_changed) == (1, 1, 1, 1)
    assert lib.tags_of(rows["A"]["id"]) == ["Keep", "New"]
    assert lib.row(rows["B"]["id"])["favorite"] == 1


@pytest.mark.parametrize("kind", ["image", "video", "other"])
def test_size_sort_cannot_expand_the_kind_membership(indexed, kind):
    lib, _root, _rows = indexed
    q = dict(kind=kind, sort="size", author="ALI", author_contains=True)
    assert {m.id for m in lib.capture_scope(q).members} == {r["id"] for r in lib.search(**q, limit=-1)}


def test_capture_all_matches_over_a_page_then_new_matches_do_not_join(indexed):
    lib, root, _rows = indexed
    for i in range(230):
        _index(lib, root, f"M{i}", author="large")
    scope = lib.capture_scope({"author": "large", "kind": "image"})
    assert scope.count == 230 and len(lib.search(author="large")) == 200
    late = _index(lib, root, "LATE", author="large")
    receipt = lib.organize_scope(scope, add_tags=["Organized"], favorite=True, mark_seen=True)
    assert receipt.count == receipt.changed == 230
    assert receipt.tags_added == receipt.favorites_changed == receipt.seen_changed == 230
    assert lib.tags_of(late["id"]) == [] and lib.row(late["id"])["is_new"] == 1
    assert lib.count(tag="Organized", favorite=True, new=False) == 230


def test_receipt_counts_members_not_tag_pairs_and_noop_does_not_bump_revision(indexed):
    lib, _root, rows = indexed
    scope = lib.capture_scope(rows=[rows["A"], rows["B"], rows["A"]])
    before = lib.revision
    receipt = lib.organize_scope(scope, add_tags=["One", "Two"], remove_tags=["old"], favorite=True)
    assert receipt.count == receipt.changed == 2
    assert receipt.tags_added == 4 and receipt.tags_removed == 2 and receipt.favorites_changed == 0
    assert lib.revision == before + 1
    noop = lib.organize_scope(scope, add_tags=["One", "Two"], remove_tags=["old"], favorite=True)
    assert noop.committed and noop.changed == noop.tags_added == noop.tags_removed == 0
    assert lib.revision == before + 1


def test_real_delete_failure_rolls_back_add_favorite_and_seen(indexed):
    lib, _root, _rows = indexed
    scope = lib.capture_scope()
    before = _state(lib)
    c = lib._conn()
    c.execute("""CREATE TRIGGER fixture_reject_delete BEFORE DELETE ON tags WHEN OLD.tag='Old'
                 BEGIN SELECT RAISE(ABORT,'fixture tag delete failure'); END""")
    c.commit()
    with pytest.raises(sqlite3.IntegrityError, match="fixture tag delete failure"):
        lib.organize_scope(scope, add_tags=["New"], remove_tags=["Old"], favorite=True, mark_seen=True)
    assert _state(lib) == before
    with sqlite3.connect(lib.path) as durable:
        assert durable.execute("SELECT count(*) FROM tags WHERE tag='New'").fetchone()[0] == 0


def test_real_deferred_commit_failure_rolls_back_and_keeps_revision(indexed):
    lib, _root, _rows = indexed
    scope = lib.capture_scope()
    c = lib._conn()
    c.executescript("""CREATE TABLE fixture_parent(id INTEGER PRIMARY KEY);
        CREATE TABLE fixture_child(parent_id INTEGER REFERENCES fixture_parent(id) DEFERRABLE INITIALLY DEFERRED);
        CREATE TRIGGER fixture_deferred AFTER INSERT ON tags WHEN NEW.tag='CommitFail'
        BEGIN INSERT INTO fixture_child VALUES(999); END;""")
    before = _state(lib)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        lib.organize_scope(scope, add_tags=["CommitFail"], favorite=True, mark_seen=True)
    assert _state(lib) == before
    assert c.execute("SELECT count(*) FROM fixture_child").fetchone()[0] == 0
    assert not c.in_transaction


def test_cancel_after_actual_in_transaction_writes_rolls_back(indexed):
    lib, _root, _rows = indexed
    scope = lib.capture_scope()
    before = _state(lib)
    observed_uncommitted = []

    def cancelled():
        n = lib._conn().execute("SELECT count(*) FROM tags WHERE tag='CancelMe'").fetchone()[0]
        if n:
            observed_uncommitted.append(n)
        return bool(n)

    with pytest.raises(LibraryScopeCancelled):
        lib.organize_scope(scope, add_tags=["CancelMe"], favorite=True, mark_seen=True, cancelled=cancelled)
    assert observed_uncommitted, "the cancellation must occur after real SQL writes, not only before BEGIN"
    assert _state(lib) == before


def test_cancel_winning_before_start_and_readback_does_not_write(indexed):
    lib, _root, _rows = indexed
    scope = lib.capture_scope()
    before = _state(lib)
    cancelled = threading.Event()
    cancelled.set()
    for action in (lambda: lib.capture_scope(cancelled=cancelled),
                   lambda: lib.scope_files(scope, cancelled=cancelled),
                   lambda: lib.organize_scope(scope, add_tags="Never", cancelled=cancelled)):
        with pytest.raises(LibraryScopeCancelled):
            action()
    assert _state(lib) == before


def test_cancel_is_never_polled_after_the_real_commit(indexed):
    lib, _root, _rows = indexed
    scope = lib.capture_scope()
    committed = threading.Event()
    polled_after_commit = []
    c = lib._conn()
    c.set_trace_callback(lambda sql: committed.set() if sql.strip().upper() == "COMMIT" else None)

    def cancelled():
        if committed.is_set():
            polled_after_commit.append(True)
        return committed.is_set()

    try:
        receipt = lib.organize_scope(scope, add_tags="Committed", cancelled=cancelled)
        assert committed.is_set() and receipt.committed and receipt.changed == scope.count
        assert polled_after_commit == []
        assert lib.count(tag="Committed") == scope.count
    finally:
        c.set_trace_callback(None)


def test_original_member_removal_refuses_the_whole_scope(indexed):
    lib, _root, rows = indexed
    scope = lib.capture_scope()
    lib.forget_files([rows["D"]["first_file"]])
    before = _state(lib)
    for action in (lambda: lib.organize_scope(scope, add_tags="Never", favorite=True, mark_seen=True),
                   lambda: lib.scope_files(scope)):
        with pytest.raises(LibraryScopeChanged):
            action()
    assert _state(lib) == before


def test_old_displayed_rows_and_existing_scope_cannot_adopt_reused_id(indexed):
    lib, root, rows = indexed
    original = rows["D"]                         # highest id: SQLite can reuse it after removal
    scope = lib.capture_scope(rows=[original])
    lib.forget_files([original["first_file"]])
    replacement = _index(lib, root, "REPLACEMENT", author="other")
    assert replacement["id"] == original["id"], "exercise actual SQLite id reuse"
    before = _state(lib)
    for action in (lambda: lib.capture_scope(rows=[original]),
                   lambda: lib.organize_scope(scope, add_tags="Never"), lambda: lib.scope_files(scope)):
        with pytest.raises(LibraryScopeChanged):
            action()
    assert _state(lib) == before


def test_other_library_instance_refuses_a_scope_even_at_same_file(indexed):
    lib, _root, _rows = indexed
    scope = lib.capture_scope()
    other = Library(lib.path)
    try:
        before = _state(other)
        with pytest.raises(LibraryScopeChanged):
            other.organize_scope(scope, add_tags="Never")
        with pytest.raises(LibraryScopeChanged):
            other.scope_files(scope)
        assert _state(other) == before
    finally:
        other.close()


def test_file_database_scope_survives_worker_connection_close(indexed):
    lib, _root, _rows = indexed
    scope = lib.capture_scope()
    result, errors = [], []

    def worker():
        try:
            result.append(lib.organize_scope(scope, add_tags="Worker"))
        except BaseException as error:
            errors.append(error)
        finally:
            lib.close()                         # closes only this worker's connection

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive() and errors == []
    assert len(result) == 1 and result[0].committed and result[0].changed == scope.count
    lib.close()
    assert lib.organize_scope(scope, add_tags="Worker").changed == 0
    assert lib.count(tag="Worker") == scope.count


def test_actual_database_file_replacement_invalidates_original_library(indexed, og_tmp):
    lib, root, _rows = indexed
    scope = lib.capture_scope()
    original_path = type(root)(lib.path)
    lib.close()
    original_path.rename(og_tmp / "original-kept.db")
    replacement = Library(original_path)
    try:
        _index(replacement, root, "NEW_DATABASE")
        before = _state(replacement)
        with pytest.raises(LibraryScopeChanged):
            lib.capture_scope()
        with pytest.raises(LibraryScopeChanged):
            lib.organize_scope(scope, add_tags="Never")
        with pytest.raises(LibraryScopeChanged):
            lib.scope_files(scope)
        assert _state(replacement) == before
    finally:
        lib.close()
        replacement.close()


@pytest.mark.parametrize("capability", ["favorite", "new", "tags"])
def test_unsupported_capability_refuses_all_other_changes(indexed, capability):
    lib, _root, _rows = indexed
    scope = lib.capture_scope()
    if capability == "tags":
        lib._conn().execute("DROP TABLE tags")
        lib._conn().commit()
        before = [tuple(row) for row in lib._conn().execute("SELECT * FROM items ORDER BY id")]
    else:
        setattr(lib, f"has_{capability}", False)
        before = _state(lib)
    revision = lib.revision
    with pytest.raises(LibraryScopeUnsupported):
        lib.organize_scope(scope, add_tags="Never", favorite=True, mark_seen=True)
    assert lib.revision == revision
    if capability == "tags":
        assert [tuple(row) for row in lib._conn().execute("SELECT * FROM items ORDER BY id")] == before
    else:
        assert _state(lib) == before


def test_real_write_lock_has_no_partial_effect(indexed):
    lib, _root, _rows = indexed
    scope = lib.capture_scope()
    before = _state(lib)
    blocker = sqlite3.connect(lib.path)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            lib.organize_scope(scope, add_tags="Never", favorite=True, mark_seen=True)
        assert blocker.in_transaction
    finally:
        blocker.rollback()
        blocker.close()
    assert _state(lib) == before


def test_existing_caller_transaction_is_not_committed_or_rolled_back(indexed):
    lib, _root, rows = indexed
    scope = lib.capture_scope()
    c = lib._conn()
    c.execute("INSERT INTO tags(item_id,tag) VALUES(?, 'CallerPending')", (rows["A"]["id"],))
    try:
        for action in (lambda: lib.capture_scope(), lambda: lib.scope_files(scope),
                       lambda: lib.organize_scope(scope, add_tags="Never")):
            with pytest.raises(LibraryScopeUnsupported):
                action()
            assert c.in_transaction
        assert c.execute("SELECT count(*) FROM tags WHERE tag='CallerPending'").fetchone()[0] == 1
        with sqlite3.connect(lib.path) as check:
            assert check.execute("SELECT count(*) FROM tags WHERE tag='CallerPending'").fetchone()[0] == 0
    finally:
        c.rollback()


def test_missing_media_readback_is_non_destructive_and_returns_detached_rows(indexed):
    lib, root, rows = indexed
    scope = lib.capture_scope(rows=[rows["A"]])
    type(root)(rows["A"]["first_file"]).unlink()
    before = _state(lib)
    files = lib.scope_files(scope)
    assert len(files) == 1 and files[0]["item_id"] == rows["A"]["id"]
    files[0]["path"] = "modified caller snapshot"
    assert lib.scope_files(scope)[0]["path"] == rows["A"]["first_file"]
    assert _state(lib) == before
    assert lib.organize_scope(scope, add_tags="KeepMissing").changed == 1
    assert lib.tags_of(rows["A"]["id"]) == ["Keep", "KeepMissing", "Old"]


def test_empty_scope_is_valid_without_changes(indexed):
    lib, _root, _rows = indexed
    scope = lib.capture_scope(rows=[])
    before = _state(lib)
    receipt = lib.organize_scope(scope, add_tags="Nothing")
    assert receipt.committed and receipt.count == receipt.changed == 0
    assert lib.scope_files(scope) == () and _state(lib) == before


def test_memory_scope_is_bound_to_actual_thread_local_connection(og_tmp):
    lib = Library(":memory:", fts=False)
    result = []
    try:
        row = _index(lib, og_tmp / "memory-media", "A")
        scope = lib.capture_scope(rows=[row])

        def worker():
            try:
                for action in (lambda: lib.organize_scope(scope, add_tags="Never"),
                               lambda: lib.scope_files(scope)):
                    try:
                        action()
                    except LibraryScopeChanged:
                        result.append("different memory database rejected")
            finally:
                lib.close()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        thread.join(5)
        assert not thread.is_alive() and len(result) == 2
        assert lib.tags_of(row["id"]) == []
        lib.close()
        with pytest.raises(LibraryScopeChanged):
            lib.organize_scope(scope, add_tags="Never")
    finally:
        lib.close()
