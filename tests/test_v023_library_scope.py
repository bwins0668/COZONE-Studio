"""v0.23 library organization: real SQLite failure through the existing Qt editor.

Only owned temporary indexes and media are used.  The trigger aborts the real DELETE;
neither the library's tag methods nor SQLite commit/rollback are replaced.
"""
from __future__ import annotations

import sqlite3

import pytest
from PySide6.QtGui import QImage

from cozone.core.library import Library
from cozone.gui.library_dialog import LibraryDialog, VIEW_LIST
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.mark.parametrize("query_path", ["fts", "like"])
def test_edit_tags_delete_failure_rolls_back_the_whole_edit(query_path, og_tmp, fresh_appdata):
    """Adding new and removing shared tags is one user edit, including after reopen."""
    root = og_tmp / "downloads"
    folder = root / "instagram" / "alice"
    folder.mkdir(parents=True)
    for work in ("A", "B"):
        image = QImage(12, 12, QImage.Format_RGB32)
        image.fill(0xFF2277AA)
        assert image.save(str(folder / f"20260101_{work}_1.png"))

    db = og_tmp / f"atomic-tags-{query_path}.db"
    lib = Library(db, fts=query_path == "fts")
    dlg = None
    reopened = None
    try:
        assert lib.fts is (query_path == "fts"), "exercise the requested real query implementation"
        lib.scan(root)
        rows = lib.search(limit=10)
        assert len(rows) == 2
        ids = [int(row["id"]) for row in rows]
        lib.add_tags(ids, ["共有保留", "待移除"])
        for row in rows:
            lib.add_tags(int(row["id"]), [f"独有{row['work_id']}"])
        lib.set_favorite(ids[0])
        lib.mark_new(ids, src="fixture-subscription")

        dlg = LibraryDialog(lib, lambda: str(root))
        dlg.set_view(VIEW_LIST, persist=False)
        dlg.show()
        assert dlg.wait_idle(10)
        assert {row["id"] for row in dlg.rows} == set(ids)

        before_tags = {item_id: lib.tags_of(item_id) for item_id in ids}
        before_revision = lib.revision
        before_metadata = [tuple(row) for row in lib._conn().execute(
            "SELECT id,favorite,is_new,new_src FROM items ORDER BY id")]
        c = lib._conn()
        c.execute("""CREATE TRIGGER fixture_reject_tag_removal BEFORE DELETE ON tags
                     WHEN OLD.tag = '待移除'
                     BEGIN SELECT RAISE(ABORT, 'fixture refuses tag removal'); END""")
        c.commit()

        result = dlg.edit_tags(list(dlg.rows), text="共有保留, 新标签")
        assert result is False, "the real SQLite DELETE rejection must reach the existing editor"
        assert "fixture refuses tag removal" in dlg.hint.text()

        # Read all oracles before asserting so a failure still records the durable state.
        live_tags = {item_id: lib.tags_of(item_id) for item_id in ids}
        after_revision = lib.revision
        with sqlite3.connect(db) as check:
            durable_tags = {
                item_id: [row[0] for row in check.execute(
                    "SELECT tag FROM tags WHERE item_id=? ORDER BY tag", (item_id,))]
                for item_id in ids
            }
            after_metadata = list(check.execute(
                "SELECT id,favorite,is_new,new_src FROM items ORDER BY id"))
        dlg.close()
        lib.close()
        reopened = Library(db, fts=query_path == "fts")
        reopened_tags = {item_id: reopened.tags_of(item_id) for item_id in ids}
        assert {
            "live_tags": live_tags,
            "durable_tags": durable_tags,
            "reopened_tags": reopened_tags,
            "revision": after_revision,
            "metadata": after_metadata,
        } == {
            "live_tags": before_tags,
            "durable_tags": before_tags,
            "reopened_tags": before_tags,
            "revision": before_revision,
            "metadata": before_metadata,
        }, "a failed edit must not leave its earlier tag additions committed"
    finally:
        if dlg is not None:
            dlg.close()
            dlg.deleteLater()
        if reopened is not None:
            reopened.close()
        lib.close()
