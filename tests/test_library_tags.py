"""v0.8 收藏与标签: ``Library`` favorites / tags (schema user_version 3 and its migration from v0.6 / v0.7.1
databases) and the dialog side - the ★ column, the grid star overlay, ``F``, 「编辑标签…」, the 标签 combo,
「只看收藏」 and ``#标签`` in the search box.

Library tests run over both query paths (FTS5 trigram and the LIKE fallback).  GUI tests use the in-process
offscreen Qt of tests/qt_helpers.py; every temp dir comes from ``og_tmp`` / ``fresh_appdata``.
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cozone.core import library as L
from cozone.core.library import Library, normalize_tags
from cozone.engines.base import write_caption
from cozone.gui import library_dialog as LD
from cozone.gui.library_dialog import LibraryDialog
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def tree(root: Path) -> Path:
    dl = root / "dl"
    ig = dl / "instagram" / "nasa"
    ig.mkdir(parents=True)
    (ig / "20240101_ABC123_1.jpg").write_bytes(b"j" * 1000)
    (ig / "20240101_ABC123_2.mp4").write_bytes(b"m" * 5000)
    write_caption(ig, "20240101_ABC123", platform="Instagram", author="@nasa", date="20240101",
                  url="https://www.instagram.com/p/ABC123/", text="火箭发射成功 #travel Artemis")
    (ig / "20240315_DEF456_1.jpg").write_bytes(b"j" * 300)
    write_caption(ig, "20240315_DEF456", platform="Instagram", author="@nasa", date="20240315",
                  url="https://www.instagram.com/p/DEF456/", text="月球 Moon")
    x = dl / "x" / "elonmusk"
    x.mkdir(parents=True)
    (x / "20240215_999_1.jpg").write_bytes(b"x" * 200)
    write_caption(x, "20240215_999", platform="x", author="@elonmusk", date="20240215",
                  url="https://x.com/elonmusk/status/999", text="星舰 Starship")
    wb = dl / "weibo" / "某人"
    wb.mkdir(parents=True)
    (wb / "20231111_555_1.jpg").write_bytes(b"w" * 10)
    return dl


@pytest.fixture(params=["fts", "like"])
def lib(request, og_tmp):
    use_fts = request.param == "fts"
    lb = Library(og_tmp / f"tags_{request.param}.db", fts=None if use_fts else False)
    if use_fts and not lb.fts:
        pytest.skip("this SQLite has no FTS5 trigram support")
    lb.scan(tree(og_tmp))
    yield lb
    lb.close()


def wid(rows) -> list[str]:
    return [r["work_id"] for r in rows]


def by_wid(lib: Library) -> dict[str, int]:
    return {r["work_id"]: r["id"] for r in lib.search(limit=100)}


# ====================================================================== library API
def test_normalize_tags():
    assert normalize_tags("旅行, 风景，美食、 #夜景 ;  ;a  b ") == ["旅行", "风景", "美食", "夜景", "a b"]
    assert normalize_tags(["Travel", "travel", "TRAVEL,海边"]) == ["Travel", "海边"], "case-insensitive dedupe"
    assert normalize_tags("x" * 50) == ["x" * L.TAG_MAX_LEN]
    assert normalize_tags("") == [] and normalize_tags(" , ，# ") == []


def test_rows_carry_favorite_and_tags(lib):
    rows = lib.search()
    assert all(r["favorite"] == 0 and r["tags"] is None for r in rows)
    ids = by_wid(lib)
    rev = lib.revision
    assert lib.set_favorite([ids["ABC123"], ids["999"]], True) == 2
    assert lib.revision == rev + 1
    assert lib.set_favorite([ids["ABC123"]], True) == 0 and lib.revision == rev + 1, "no change -> no write"
    assert lib.add_tags([ids["ABC123"], ids["555"]], "旅行, 风景") == 4
    assert lib.add_tags(ids["ABC123"], ["风景", "Moon"]) == 1, "already there is not counted"
    assert lib.add_tags([999_999], "ghost") == 0, "unknown posts are ignored (no FK error)"
    assert lib.tags_of(ids["ABC123"]) == ["Moon", "旅行", "风景"]
    row = {r["work_id"]: r for r in lib.search()}
    assert row["ABC123"]["favorite"] == 1 and row["999"]["favorite"] == 1 and row["DEF456"]["favorite"] == 0
    assert row["ABC123"]["tags"] == "Moon,旅行,风景"
    assert row["DEF456"]["tags"] is None
    assert lib.all_tags() == [("旅行", 2), ("风景", 2), ("Moon", 1)]
    assert lib.all_tags(limit=1) == [("旅行", 2)]
    # filters
    assert wid(lib.search(favorite=True)) == ["999", "ABC123"] and lib.count(favorite=True) == 2
    assert wid(lib.search(favorite=False)) == ["DEF456", "555"] and lib.count(favorite=False) == 2
    assert wid(lib.search(tag="旅行")) == ["ABC123", "555"] and lib.count(tag="旅行") == 2
    assert wid(lib.search(tag="moon")) == ["ABC123"], "tag match is case-insensitive"
    assert wid(lib.search(tag="旅行", favorite=True)) == ["ABC123"]
    assert wid(lib.search(tag="旅行", platform="weibo")) == ["555"]
    assert lib.search(tag="nothing") == [] and lib.count(tag="nothing") == 0
    # '#tag' in the text: tagged posts OR captions containing '#tag'
    assert wid(lib.search("#风景")) == ["ABC123", "555"] and lib.count("#风景") == 2
    lib.add_tags(ids["DEF456"], "travel")
    assert wid(lib.search("#travel")) == ["DEF456", "ABC123"], "tag on DEF456 + '#travel' in ABC123's caption"
    assert wid(lib.search("#风景 火箭")) == ["ABC123"], "AND with a plain term"
    assert wid(lib.search("#")) == ["ABC123"], "a bare '#' is no tag, just a text term ('#travel' in the caption)"
    # keyset paging keeps working with the new filters
    page = lib.search(tag="旅行", limit=1)
    assert wid(lib.search(tag="旅行", limit=1, after=(page[0]["date"], page[0]["id"]))) == ["555"]
    # remove
    assert lib.remove_tags([ids["ABC123"], ids["555"]], "旅行") == 2
    assert lib.search(tag="旅行") == [] and ("旅行", 2) not in lib.all_tags()
    assert lib.remove_tags(ids["ABC123"], "MOON") == 1 and "Moon" not in lib.tags_of(ids["ABC123"])
    assert lib.set_favorite(ids["999"], False) == 1 and wid(lib.search(favorite=True)) == ["ABC123"]


def test_favorites_do_not_touch_fts_and_text_search_survives(lib):
    ids = by_wid(lib)
    lib.set_favorite(list(ids.values()), True)
    lib.set_favorite(list(ids.values()), False)
    assert wid(lib.search("火箭发射")) == ["ABC123"] and wid(lib.search("Starship")) == ["999"]
    # a caption update still goes through the (narrowed) trigger
    lib._conn().execute("UPDATE items SET caption='全新文案内容' WHERE id=?", (ids["999"],))
    lib._conn().commit()
    assert wid(lib.search("全新文案")) == ["999"] and lib.search("Starship") == []
    if lib.fts:
        sql = lib._conn().execute("SELECT sql FROM sqlite_master WHERE name='items_au'").fetchone()[0]
        assert "UPDATE OF caption, author, work_id, url" in sql


def test_tags_follow_their_post_out_of_the_index(lib, og_tmp):
    ids = by_wid(lib)
    lib.add_tags([ids["555"], ids["999"]], "删掉")
    lib.set_favorite(ids["555"], True)
    f = og_tmp / "dl" / "weibo" / "某人" / "20231111_555_1.jpg"
    r = lib.forget_files([str(f)])
    assert r == {"files": 1, "items": 1}
    assert lib.all_tags() == [("删掉", 1)] and wid(lib.search(tag="删掉")) == ["999"]
    n = lib._conn().execute("SELECT COUNT(*) FROM tags WHERE item_id=?", (ids["555"],)).fetchone()[0]
    assert n == 0, "ON DELETE CASCADE"
    # remove_missing (rescan) cascades as well
    (og_tmp / "dl" / "x" / "elonmusk" / "20240215_999_1.jpg").unlink()
    lib.remove_missing()
    assert lib.all_tags() == []


def test_bulk_helpers(lib, og_tmp):
    ids = by_wid(lib)
    assert lib.item_ids(platform="instagram", author="nasa") == [ids["DEF456"], ids["ABC123"]]
    assert set(lib.item_ids()) == set(ids.values())
    fl = lib.files_of_items([ids["ABC123"], ids["999"]])
    assert [Path(f["path"]).name for f in fl[ids["ABC123"]]] == ["20240101_ABC123_1.jpg", "20240101_ABC123_2.mp4"]
    assert len(fl[ids["999"]]) == 1
    assert lib.items_usage([ids["ABC123"], ids["999"]]) == {"posts": 2, "files": 3, "bytes": 6200}
    assert [r["work_id"] for r in lib.items_by_id([ids["999"], 123456, ids["555"]])] == ["999", "555"]
    u = lib.usage("author", platform="instagram", author="nasa")
    assert u == [{"name": "nasa", "files": 3, "bytes": 6300, "posts": 2, "last": "20240315"}]
    assert lib.usage("author", author="nobody") == []
    # partial forget: the post keeps its remaining file
    ig = og_tmp / "dl" / "instagram" / "nasa"
    assert lib.forget_files([str(ig / "20240101_ABC123_2.mp4")]) == {"files": 1, "items": 0}
    assert lib.items_usage([ids["ABC123"]]) == {"posts": 1, "files": 1, "bytes": 1000}
    assert lib.forget_files([]) == {"files": 0, "items": 0}


# ====================================================================== schema migration (user_version 3)
_V071 = """
CREATE TABLE items(id INTEGER PRIMARY KEY, platform TEXT NOT NULL, author TEXT NOT NULL DEFAULT '',
  work_id TEXT NOT NULL DEFAULT '', date TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '',
  caption TEXT NOT NULL DEFAULT '', folder TEXT NOT NULL, added_at REAL NOT NULL, UNIQUE(platform, work_id, folder));
CREATE TABLE files(id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  path TEXT NOT NULL UNIQUE, size INTEGER NOT NULL DEFAULT 0, ext TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT 'other', mtime REAL NOT NULL DEFAULT 0);
CREATE INDEX idx_files_item ON files(item_id);
CREATE INDEX idx_items_date ON items(date DESC, id DESC);
CREATE INDEX idx_items_plat_author ON items(platform, author);
CREATE INDEX idx_items_plat_date ON items(platform, date DESC, id DESC);
CREATE INDEX idx_items_author_date ON items(author, date DESC, id DESC);
"""
_V071_FTS = """
CREATE VIRTUAL TABLE items_fts USING fts5(caption, author, work_id, url, content='items', content_rowid='id', tokenize='trigram');
CREATE TRIGGER items_ai AFTER INSERT ON items BEGIN
    INSERT INTO items_fts(rowid, caption, author, work_id, url) VALUES (new.id, new.caption, new.author, new.work_id, new.url);
END;
CREATE TRIGGER items_ad AFTER DELETE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, caption, author, work_id, url) VALUES ('delete', old.id, old.caption, old.author, old.work_id, old.url);
END;
CREATE TRIGGER items_au AFTER UPDATE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, caption, author, work_id, url) VALUES ('delete', old.id, old.caption, old.author, old.work_id, old.url);
    INSERT INTO items_fts(rowid, caption, author, work_id, url) VALUES (new.id, new.caption, new.author, new.work_id, new.url);
END;
"""


def _v071_database(path: Path, folder: Path, fts: bool) -> None:
    c = sqlite3.connect(path)
    c.executescript(_V071)
    if fts:
        c.executescript(_V071_FTS)
    for i, (w, day, cap) in enumerate((("A1", "20240101", "老数据 火箭发射"), ("A2", "20240102", "第二条 moon")), 1):
        c.execute("INSERT INTO items(id, platform, author, work_id, date, caption, folder, added_at) "
                  "VALUES (?,'threads','zuck',?,?,?,?,1)", (i, w, day, cap, str(folder)))
        c.execute("INSERT INTO files(item_id, path, size, kind) VALUES (?,?,10,'image')", (i, str(folder / f"{day}_{w}_1.jpg")))
    c.execute("PRAGMA user_version=2")
    c.commit()
    c.close()


@pytest.mark.parametrize("fts", [True, False])
def test_v071_database_migrates_to_v3_without_a_revision_bump(og_tmp, fts):
    if fts:
        probe = sqlite3.connect(":memory:")
        try:
            probe.execute("CREATE VIRTUAL TABLE t USING fts5(a, tokenize='trigram')")
        except sqlite3.OperationalError:
            pytest.skip("no FTS5 trigram")
        finally:
            probe.close()
    folder = og_tmp / "dl" / "threads" / "zuck"
    folder.mkdir(parents=True)
    db = og_tmp / f"v071_{fts}.db"
    _v071_database(db, folder, fts)
    lib = Library(db, fts=None if fts else False)
    try:
        c = lib._conn()
        # v0.9: the same open continues to schema 4 (新内容 columns + partial index), see test_library_new.py
        assert int(c.execute("PRAGMA user_version").fetchone()[0]) == L.SCHEMA_VERSION == 5
        assert lib.revision == 0, "adding a column / table / index is no data change"
        assert lib.has_favorite and Library._has_column(c, "items", "favorite")
        assert lib.has_new and Library._has_column(c, "items", "is_new") and Library._has_column(c, "items", "new_src")
        assert c.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_items_new'").fetchone()
        assert c.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_items_fav'").fetchone()
        assert c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tags'").fetchone()
        assert lib.fts is fts
        if fts:
            sql = c.execute("SELECT sql FROM sqlite_master WHERE name='items_au'").fetchone()[0]
            assert "UPDATE OF" in sql, "the FTS update trigger was narrowed"
        rows = lib.search()
        assert wid(rows) == ["A2", "A1"] and all(r["favorite"] == 0 for r in rows)
        assert all(r["is_new"] == 0 for r in rows) and lib.count_new() == 0, "old rows are not new"
        assert wid(lib.search("火箭发射")) == ["A1"]
        lib.set_favorite(rows[1]["id"], True)
        lib.add_tags(rows[0]["id"], "老标签")
        assert wid(lib.search(favorite=True)) == ["A1"] and wid(lib.search("#老标签")) == ["A2"]
        assert wid(lib.search("火箭发射")) == ["A1"], "FTS still in sync after the favorite update"
        # the favorite filter uses the partial index
        plan = " ".join(str(r[-1]) for r in c.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM items i WHERE i.favorite = 1 ORDER BY i.date DESC, i.id DESC LIMIT 5"))
        assert "idx_items_fav" in plan, plan
    finally:
        lib.close()
    # reopening: nothing to migrate, data kept
    lib2 = Library(db, fts=None if fts else False)
    assert lib2.revision == 0 and wid(lib2.search(favorite=True)) == ["A1"] and lib2.all_tags() == [("老标签", 1)]
    lib2.close()


def test_v06_database_goes_straight_to_v3(og_tmp):
    """user_version 0 (v0.5 / v0.6): the v2 clean-up runs (revision bump) and the v3 columns arrive in the same open
    (v0.9: and the v4 新内容 columns too)."""
    from tests.test_library import _v06_database

    folder = og_tmp / "dl" / "threads" / "nasa"
    folder.mkdir(parents=True)
    db = og_tmp / "v06.db"
    _v06_database(db, folder)
    lib = Library(db)
    assert lib.revision >= 1 and int(lib._conn().execute("PRAGMA user_version").fetchone()[0]) == L.SCHEMA_VERSION
    assert [r["favorite"] for r in lib.search()] == [0, 0]
    assert [r["is_new"] for r in lib.search()] == [0, 0] and lib.has_new
    lib.set_favorite(lib.search()[0]["id"], True)
    assert lib.count(favorite=True) == 1
    lib.close()


def test_failed_migration_leaves_a_usable_read_path(og_tmp):
    """A database the v3 migration could not alter (read-only medium): search still works, favorite reads 0."""
    folder = og_tmp / "dl" / "threads" / "zuck"
    folder.mkdir(parents=True)
    db = og_tmp / "ro.db"
    _v071_database(db, folder, fts=False)
    lib = Library(db, fts=False)
    lib.has_favorite = False                          # what _init_schema concludes when the ALTER failed
    assert [r["favorite"] for r in lib.search()] == [0, 0]
    assert lib.search(favorite=True) == [] and len(lib.search(favorite=False)) == 2
    assert lib.set_favorite([1], True) == 0
    lib.close()


# ====================================================================== dialog
def _dialog(og_tmp, view=LD.VIEW_LIST) -> tuple[LibraryDialog, Library, Path]:
    dl = tree(og_tmp)
    lib = Library(og_tmp / "dlg.db")
    lib.scan(dl)
    dlg = LibraryDialog(lib, lambda: str(dl))
    dlg.resize(1020, 620)
    dlg.set_view(view, persist=False)
    dlg.show()
    QApplication.processEvents()
    assert dlg.wait_idle(10)
    for _ in range(5):
        QApplication.processEvents()
    return dlg, lib, dl


def _pump(cond, timeout=5.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _row(dlg, work_id) -> dict:
    return next(r for r in dlg.rows if r["work_id"] == work_id)


def test_dialog_star_column_key_and_filters(og_tmp, fresh_appdata):
    dlg, lib, _dl = _dialog(og_tmp)
    try:
        model = dlg.table.model()
        assert LD.COLUMNS[LD.COL_FAV] == "★" and LD.COLUMNS[LD.COL_TAGS] == "标签"
        assert [model.index(r, LD.COL_FAV).data() for r in range(model.rowCount())] == ["☆"] * 4
        # click on the ★ cell of row 1 (ABC123): starred in the index and in the row dict, no re-query
        assert [r["work_id"] for r in dlg.rows] == ["DEF456", "999", "ABC123", "555"]
        seq = dlg._seq
        rect = dlg.table.visualRect(model.index(2, LD.COL_FAV))
        QTest.mouseClick(dlg.table.viewport(), Qt.LeftButton, Qt.NoModifier, rect.center())
        assert _row(dlg, "ABC123")["favorite"] == 1 and model.index(2, LD.COL_FAV).data() == "★"
        assert lib.count(favorite=True) == 1
        assert model.index(2, LD.COL_FAV).data(Qt.ForegroundRole) == LD.ui_color("warn")
        assert "取消收藏" in model.index(2, LD.COL_FAV).data(Qt.ToolTipRole)
        dlg._poll_changes()
        assert dlg._seq == seq, "the window's own write is shown already: the poll does not re-query"
        # F on a selection of two (one starred) stars both; F again unstars both
        dlg.table.setFocus()
        dlg._select_rows([0, 2])
        assert [r["work_id"] for r in dlg.selected()] == ["DEF456", "ABC123"]
        dlg.activateWindow()
        QTest.qWaitForWindowActive(dlg, 1000)
        dlg.table.setFocus()
        QTest.keyClick(dlg.table, Qt.Key_F)                         # the view's WidgetShortcut
        assert lib.count(favorite=True) == 2 and _row(dlg, "DEF456")["favorite"] == 1
        # typing an "f" into the search box is text, not a shortcut
        dlg.search.setFocus()
        QTest.keyClick(dlg.search, Qt.Key_F)
        assert dlg.search.text() == "f" and lib.count(favorite=True) == 2
        dlg.search.blockSignals(True)
        dlg.search.clear()
        dlg.search.blockSignals(False)
        dlg._search_timer.stop()
        dlg.toggle_favorite()
        assert lib.count(favorite=True) == 0
        m = dlg.build_menu(dlg.selected())
        fav = [a for a in m.actions() if a.text() in ("收藏", "取消收藏")][0]
        assert fav.text() == "收藏" and fav.shortcut().toString() == "F"
        fav.trigger()
        m.deleteLater()
        assert lib.count(favorite=True) == 2
        m = dlg.build_menu(dlg.selected())
        assert [a for a in m.actions() if a.text() in ("收藏", "取消收藏")][0].text() == "取消收藏"
        m.deleteLater()
        # 只看收藏
        dlg.cb_fav.setChecked(True)
        assert _pump(lambda: not dlg._search_timer.isActive() and not dlg.busy and len(dlg.rows) == 2)
        assert [r["work_id"] for r in dlg.rows] == ["DEF456", "ABC123"] and dlg.count_label.text() == "显示 2 条"
        dlg.set_favorite([_row(dlg, "DEF456")], False)        # leaves the favorites-only list
        assert dlg.wait_idle(10) and [r["work_id"] for r in dlg.rows] == ["ABC123"]
        # 编辑标签 (programmatic text): tags column, combo with counts, tag filter, #tag search
        dlg.cb_fav.setChecked(False)
        assert _pump(lambda: not dlg._search_timer.isActive() and not dlg.busy and len(dlg.rows) == 4)
        assert dlg.edit_tags([_row(dlg, "ABC123"), _row(dlg, "999")], text="旅行, 风景")
        assert dlg.wait_idle(10)
        assert _row(dlg, "ABC123")["tags"] == "旅行,风景" and LD.tag_list(_row(dlg, "ABC123")) == ["旅行", "风景"]
        r_abc = [r["work_id"] for r in dlg.rows].index("ABC123")
        assert set(model.index(r_abc, LD.COL_TAGS).data().split(", ")) == {"旅行", "风景"}
        items = [(dlg.tag.itemText(i), dlg.tag.itemData(i)) for i in range(dlg.tag.count())]
        assert items[0] == ("全部标签", None) and {d for _t, d in items[1:]} == {"旅行", "风景"}
        assert all(t.endswith("（2）") for t, _d in items[1:])
        # several posts: only the shared tags are prefilled; removing one there removes it everywhere
        dlg.edit_tags([_row(dlg, "999")], text="旅行, 风景, 星舰")
        assert dlg.wait_idle(10)
        assert dlg.edit_tags([_row(dlg, "ABC123"), _row(dlg, "999")], text="旅行")   # 风景 removed from both
        assert dlg.wait_idle(10)
        assert lib.tags_of(_row(dlg, "999")["id"]) == ["旅行", "星舰"] and _row(dlg, "999")["tags"] == "旅行,星舰"
        assert lib.tags_of(_row(dlg, "ABC123")["id"]) == ["旅行"]
        dlg.tag.setCurrentIndex(dlg.tag.findData("星舰"))
        assert _pump(lambda: not dlg._search_timer.isActive() and not dlg.busy and len(dlg.rows) == 1)
        assert [r["work_id"] for r in dlg.rows] == ["999"] and dlg.query()["tag"] == "星舰"
        dlg.btn_clear.click()
        assert dlg.wait_idle(10) and dlg.tag.currentIndex() == 0 and not dlg.cb_fav.isChecked() and len(dlg.rows) == 4
        dlg.search.setText("#旅行")
        assert _pump(lambda: not dlg._search_timer.isActive() and not dlg.busy and len(dlg.rows) == 2)
        assert [r["work_id"] for r in dlg.rows] == ["999", "ABC123"]
        tip = dlg.grid_model.data(dlg.grid_model.index(1, 0), Qt.ToolTipRole)
        assert "标签：旅行" in tip and tip.startswith("★ ")
    finally:
        dlg.close()
        lib.close()


def test_grid_star_overlay_click(og_tmp, fresh_appdata):
    dlg, lib, _dl = _dialog(og_tmp, LD.VIEW_GRID)
    try:
        g = dlg.grid
        idx = dlg.grid_model.index(1, 0)
        rect = g.visualRect(idx)
        assert rect.isValid()
        star = LD._ThumbDelegate.star_rect(rect)
        sel_before = [r["work_id"] for r in dlg.selected()]
        QTest.mouseClick(g.viewport(), Qt.LeftButton, Qt.NoModifier, star.center())   # -> delegate.editorEvent
        assert _row(dlg, "999")["favorite"] == 1 and lib.count(favorite=True) == 1
        assert [r["work_id"] for r in dlg.selected()] == sel_before, "a star click does not change the selection"
        # the tile paints the star (amber of the theme table on the plate)
        for _ in range(3):
            QApplication.processEvents()
        img = g.viewport().grab().toImage()
        want = LD.ui_color("warn", dark=True)
        found = False
        for y in range(star.top(), star.bottom()):
            for x in range(star.left(), star.right()):
                c = img.pixelColor(x, y)
                if abs(c.red() - want.red()) < 40 and abs(c.green() - want.green()) < 40 and abs(c.blue() - want.blue()) < 40:
                    found = True
                    break
            if found:
                break
        assert found, "★ painted in the star corner"
        # a click elsewhere on the tile is a normal selection click
        QTest.mouseClick(g.viewport(), Qt.LeftButton, Qt.NoModifier, rect.center())
        assert _row(dlg, "999")["favorite"] == 1
    finally:
        dlg.close()
        lib.close()
