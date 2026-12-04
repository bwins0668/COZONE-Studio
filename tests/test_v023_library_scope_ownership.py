"""A rejected old scope must not open/create/change the database at its former path.

Pure core: real SQLite files under og_tmp, no Qt, mocks or platform traffic.
The replacement is deliberately created by sqlite3, NOT Library (which enables
WAL itself and would hide the effect these tests are intended to observe).
"""
from __future__ import annotations

import hashlib
import sqlite3
import pytest

from cozone.core.library import Library, LibraryScopeChanged


def _owned_scope(root):
    db = root / "library.db"
    lib = Library(db, fts=False)
    try:
        downloads = root / "downloads"
        media = downloads / "x" / "owner" / "20260101_371_1.jpg"
        media.parent.mkdir(parents=True)
        media.write_bytes(b"owned indexed media; decoding is outside this core test")
        added = lib.add_file(media, root=downloads, meta={
            "platform": "x", "author": "owner", "work_id": "371", "date": "20260101",
            "caption": "preserve indexed ownership", "url": "https://x.com/owner/status/371"})
        assert added is not None
        scope = lib.capture_scope(rows=[lib.row(added["item_id"])])
        assert scope.count == 1
        lib.close()
        kept = root / "original-kept.db"
        db.rename(kept)
        assert not db.exists()
        return lib, scope, db, kept
    except BaseException:
        lib.close()
        raise


def _invoke(lib, scope, api):
    if api == "capture":
        return lib.capture_scope()
    if api == "organize":
        return lib.organize_scope(scope, add_tags="MustNeverReachAnotherDatabase")
    return lib.scope_files(scope)


def _snapshot(root, db):
    contents = db.read_bytes() if db.exists() else None
    return {
        "exists": contents is not None,
        "header": None if contents is None else contents[:100].hex(),
        "sha256": None if contents is None else hashlib.sha256(contents).hexdigest(),
        "entries": tuple(sorted(str(path.relative_to(root)) for path in root.rglob("*"))),
        "sidecars": tuple(sorted(path.name for path in root.iterdir()
                                 if path.name in {db.name + suffix for suffix in ("-wal", "-shm", "-journal")})),
    }


@pytest.mark.parametrize("api", ["capture", "organize", "files"])
def test_missing_original_database_is_not_recreated_before_scope_rejection(og_tmp, api):
    lib, scope, db, kept = _owned_scope(og_tmp)
    original_bytes = kept.read_bytes()
    before = _snapshot(og_tmp, db)
    assert before["exists"] is False and before["sidecars"] == ()
    try:
        with pytest.raises(LibraryScopeChanged):
            _invoke(lib, scope, api)
        while_connected = _snapshot(og_tmp, db)
        lib.close()
        after_close = _snapshot(og_tmp, db)
        assert kept.read_bytes() == original_bytes
        assert {"before_close": while_connected, "after_close": after_close} == {
            "before_close": before, "after_close": before,
        }, "rejecting an obsolete scope must not recreate the absent DB or any sidecar"
    finally:
        lib.close()


@pytest.mark.parametrize("api", ["capture", "organize", "files"])
def test_raw_delete_mode_replacement_bytes_and_sidecars_are_untouched(og_tmp, api):
    lib, scope, db, kept = _owned_scope(og_tmp)
    original_bytes = kept.read_bytes()
    replacement = sqlite3.connect(db)
    try:
        assert replacement.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        replacement.execute("CREATE TABLE sentinel(id INTEGER PRIMARY KEY, value TEXT)")
        replacement.execute("INSERT INTO sentinel VALUES(91, 'unrelated replacement must stay byte exact')")
        replacement.commit()
    finally:
        replacement.close()
    before_bytes = db.read_bytes()
    # SQLite header bytes 18/19 are the write/read journal format: DELETE=1.
    assert before_bytes[:16] == b"SQLite format 3\x00" and before_bytes[18:20] == b"\x01\x01"
    before = _snapshot(og_tmp, db)
    assert before["sidecars"] == ()
    try:
        with pytest.raises(LibraryScopeChanged):
            _invoke(lib, scope, api)
        while_connected = _snapshot(og_tmp, db)
        connected_bytes_equal = db.read_bytes() == before_bytes
        lib.close()
        after_close = _snapshot(og_tmp, db)
        closed_bytes_equal = db.read_bytes() == before_bytes
        assert kept.read_bytes() == original_bytes
        assert {
            "before_close": while_connected, "after_close": after_close,
            "connected_bytes_equal": connected_bytes_equal, "closed_bytes_equal": closed_bytes_equal,
        } == {
            "before_close": before, "after_close": before,
            "connected_bytes_equal": True, "closed_bytes_equal": True,
        }, "scope rejection must precede opening a foreign DB, journal-mode writes and sidecar creation"
    finally:
        lib.close()
