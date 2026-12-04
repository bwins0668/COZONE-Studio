"""v0.9 「新内容」: ``Library`` schema 4 (``items.is_new`` / ``items.new_src`` + the partial index ``idx_items_new``,
migration from v0.6 / v0.7.1 / v0.8 databases), counts, mark-seen, the marking rule of the main window (only
subscription *automatic* updates mark posts new), the library dialog (新内容 filter, 「新」 pills, 用系统程序打开 =
seen, 「标为已看」 / 「全部标为已看」), the 订阅 window's unseen counts and the tray-balloon routing.

Library tests run over both query paths (FTS5 trigram and the LIKE fallback).  GUI tests use the in-process
offscreen Qt of tests/qt_helpers.py; every temp dir comes from ``og_tmp`` / ``fresh_appdata``; nothing opens a real
program (``QDesktopServices.openUrl`` is replaced) and no worker process starts (the queue stays paused).
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QDesktopServices, QImage
from PySide6.QtWidgets import QApplication

from cozone.core import library as L
from cozone.core import scheduler as S
from cozone.core.library import AsyncIndexer, Library
from cozone.core.models import TaskSpec
from cozone.core.settings import Settings
from cozone.core.subscriptions import sub_key
from cozone.engines.base import write_caption
from cozone.gui import library_dialog as LD
from cozone.gui import main_window as mw
from cozone.gui import mw_subscriptions as MS
from cozone.gui.library_dialog import LibraryDialog
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

IG = "https://www.instagram.com/nasa/"
TT = "https://www.tiktok.com/@scout2015"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _jpg(path: Path, color: str = "#2266aa", w: int = 64, h: int = 48) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = QImage(w, h, QImage.Format_RGB32)
    img.fill(QColor(color))
    assert img.save(str(path), "JPG")
    return path


def tree(root: Path) -> Path:
    dl = root / "dl"
    ig = dl / "instagram" / "nasa"
    _jpg(ig / "20240101_ABC123_1.jpg")
    _jpg(ig / "20240101_ABC123_2.jpg")
    write_caption(ig, "20240101_ABC123", platform="Instagram", author="@nasa", date="20240101",
                  url="https://www.instagram.com/p/ABC123/", text="火箭发射成功 Artemis")
    _jpg(ig / "20240315_DEF456_1.jpg")
    x = dl / "x" / "elonmusk"
    _jpg(x / "20240215_999_1.jpg")
    wb = dl / "weibo" / "某人"
    _jpg(wb / "20231111_555_1.jpg")
    return dl


@pytest.fixture(params=["fts", "like"])
def lib(request, og_tmp):
    use_fts = request.param == "fts"
    lb = Library(og_tmp / f"new_{request.param}.db", fts=None if use_fts else False)
    if use_fts and not lb.fts:
        pytest.skip("this SQLite has no FTS5 trigram support")
    yield lb
    lb.close()


def wid(rows) -> list[str]:
    return [r["work_id"] for r in rows]


def ids_of(lb: Library) -> dict[str, int]:
    return {r["work_id"]: r["id"] for r in lb.search(limit=100)}


def _pump(cond, timeout=10.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _version(lb: Library) -> int:
    return int(lb._conn().execute("PRAGMA user_version").fetchone()[0])


def _has_index(lb: Library, name: str) -> bool:
    row = lb._conn().execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone()
    return row is not None


# ====================================================================== library: schema + migration
def test_fresh_library_is_schema_4_and_a_scan_marks_nothing(lib, og_tmp):
    lib.scan(tree(og_tmp))
    assert _version(lib) == L.SCHEMA_VERSION == 5 and lib.has_new and _has_index(lib, "idx_items_new")
    rows = lib.search()
    assert len(rows) == 4 and all(r["is_new"] == 0 for r in rows)
    assert lib.count_new() == 0 and lib.new_counts() == {} and lib.search(new=True) == []
    assert lib.count(new=False) == 4


_V08 = """
CREATE TABLE items(id INTEGER PRIMARY KEY, platform TEXT NOT NULL, author TEXT NOT NULL DEFAULT '',
  work_id TEXT NOT NULL DEFAULT '', date TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '',
  caption TEXT NOT NULL DEFAULT '', folder TEXT NOT NULL, added_at REAL NOT NULL,
  favorite INTEGER NOT NULL DEFAULT 0, UNIQUE(platform, work_id, folder));
CREATE TABLE tags(item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  tag TEXT NOT NULL COLLATE NOCASE, PRIMARY KEY(item_id, tag)) WITHOUT ROWID;
CREATE INDEX idx_tags_tag ON tags(tag, item_id);
CREATE TABLE files(id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  path TEXT NOT NULL UNIQUE, size INTEGER NOT NULL DEFAULT 0, ext TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT 'other', mtime REAL NOT NULL DEFAULT 0);
CREATE INDEX idx_files_item ON files(item_id);
CREATE INDEX idx_items_date ON items(date DESC, id DESC);
CREATE INDEX idx_items_plat_author ON items(platform, author);
CREATE INDEX idx_items_plat_date ON items(platform, date DESC, id DESC);
CREATE INDEX idx_items_author_date ON items(author, date DESC, id DESC);
CREATE INDEX idx_items_fav ON items(date DESC, id DESC) WHERE favorite = 1;
"""
_V08_FTS = """
CREATE VIRTUAL TABLE items_fts USING fts5(caption, author, work_id, url, content='items', content_rowid='id',
  tokenize='trigram');
CREATE TRIGGER items_ai AFTER INSERT ON items BEGIN
  INSERT INTO items_fts(rowid, caption, author, work_id, url)
  VALUES (new.id, new.caption, new.author, new.work_id, new.url);
END;
CREATE TRIGGER items_ad AFTER DELETE ON items BEGIN
  INSERT INTO items_fts(items_fts, rowid, caption, author, work_id, url)
  VALUES ('delete', old.id, old.caption, old.author, old.work_id, old.url);
END;
CREATE TRIGGER items_au AFTER UPDATE OF caption, author, work_id, url ON items BEGIN
  INSERT INTO items_fts(items_fts, rowid, caption, author, work_id, url)
  VALUES ('delete', old.id, old.caption, old.author, old.work_id, old.url);
  INSERT INTO items_fts(rowid, caption, author, work_id, url)
  VALUES (new.id, new.caption, new.author, new.work_id, new.url);
END;
"""


def _v08_database(path: Path, folder: Path, fts: bool) -> None:
    """A v0.8.0 library (user_version 3): favorites + tags, no 新内容 columns."""
    c = sqlite3.connect(path)
    c.executescript(_V08)
    if fts:
        c.executescript(_V08_FTS)
    posts = (("B1", "20240101", "老数据 火箭发射", 1), ("B2", "20240102", "第二条 moon", 0),
             ("B3", "20240103", "第三条", 0))
    for i, (w, day, cap, fav) in enumerate(posts, 1):
        c.execute("INSERT INTO items(id, platform, author, work_id, date, caption, folder, added_at, favorite) "
                  "VALUES (?,'threads','zuck',?,?,?,?,1,?)", (i, w, day, cap, str(folder), fav))
        c.execute("INSERT INTO files(item_id, path, size, kind) VALUES (?,?,10,'image')",
                  (i, str(folder / f"{day}_{w}_1.jpg")))
    c.execute("INSERT INTO tags(item_id, tag) VALUES (2, '旅行')")
    c.execute("PRAGMA user_version=3")
    c.commit()
    c.close()


def _fts5_trigram() -> bool:
    probe = sqlite3.connect(":memory:")
    try:
        probe.execute("CREATE VIRTUAL TABLE t USING fts5(a, tokenize='trigram')")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        probe.close()


@pytest.mark.parametrize("fts", [True, False])
def test_v08_database_migrates_to_v4_without_a_flood_of_new(og_tmp, fts):
    if fts and not _fts5_trigram():
        pytest.skip("no FTS5 trigram")
    folder = og_tmp / "dl" / "threads" / "zuck"
    folder.mkdir(parents=True)
    db = og_tmp / f"v08_{fts}.db"
    _v08_database(db, folder, fts)
    lb = Library(db, fts=None if fts else False)
    try:
        c = lb._conn()
        assert _version(lb) == L.SCHEMA_VERSION and lb.revision == 0, "two columns + an index: no data change"
        assert lb.has_new and Library._has_column(c, "items", "is_new") and Library._has_column(c, "items", "new_src")
        assert _has_index(lb, "idx_items_new") and _has_index(lb, "idx_items_fav")
        rows = lb.search()
        assert wid(rows) == ["B3", "B2", "B1"] and [r["is_new"] for r in rows] == [0, 0, 0], "old rows stay seen"
        assert lb.count_new() == 0 and lb.search(new=True) == []
        assert wid(lb.search(favorite=True)) == ["B1"] and wid(lb.search(tag="旅行")) == ["B2"], "v0.8 data intact"
        assert wid(lb.search("火箭发射")) == ["B1"]
        # the new columns work, without touching the full-text row
        assert lb.mark_new([rows[0]["id"], rows[2]["id"]], src="threads:profile:zuck") == 2
        assert wid(lb.search(new=True)) == ["B3", "B1"] and lb.count(new=True) == 2 and lb.count_new() == 2
        assert lb.new_counts() == {"threads:profile:zuck": 2}
        assert wid(lb.search("火箭发射", new=True)) == ["B1"], "FTS still in sync"
        plan = " ".join(str(r[-1]) for r in c.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM items i WHERE i.is_new = 1 ORDER BY i.date DESC, i.id DESC LIMIT 5"))
        assert "idx_items_new" in plan, plan
    finally:
        lb.close()
    lb2 = Library(db, fts=None if fts else False)
    assert lb2.revision == 0 and _version(lb2) == L.SCHEMA_VERSION, "reopening: nothing to migrate"
    assert lb2.count_new() == 2 and wid(lb2.search(new=True)) == ["B3", "B1"]
    lb2.close()


def test_v06_and_v071_databases_still_open_and_reach_v4(og_tmp):
    from tests.test_library import _v06_database
    from tests.test_library_tags import _v071_database

    f6 = og_tmp / "dl" / "threads" / "nasa"
    f6.mkdir(parents=True)
    _v06_database(og_tmp / "v06.db", f6)
    lb = Library(og_tmp / "v06.db")
    assert _version(lb) == L.SCHEMA_VERSION and lb.has_new and lb.count_new() == 0
    assert wid(lb.search()) == ["W2", "W0"] and [r["is_new"] for r in lb.search()] == [0, 0]
    assert lb.mark_new(lb.search()[0]["id"]) == 1 and wid(lb.search(new=True)) == ["W2"]
    lb.close()
    f7 = og_tmp / "dl" / "threads" / "zuck"
    f7.mkdir(parents=True)
    _v071_database(og_tmp / "v071.db", f7, fts=False)
    lb = Library(og_tmp / "v071.db", fts=False)
    assert _version(lb) == L.SCHEMA_VERSION and lb.revision == 0 and lb.count_new() == 0
    assert lb.mark_seen([1, 2]) == 0 and lb.mark_all_seen() == 0 and lb.revision == 0
    lb.close()


def test_failed_v4_migration_keeps_a_usable_read_path(og_tmp):
    """A database the v4 migration could not alter (read-only medium): reads say "not new", writes do nothing."""
    lb = Library(og_tmp / "ro.db")
    lb.scan(tree(og_tmp))
    lb.has_new = False                                   # what _init_schema concludes when the ALTER failed
    assert [r["is_new"] for r in lb.search()] == [0, 0, 0, 0]
    assert lb.search(new=True) == [] and len(lb.search(new=False)) == 4 and lb.count(new=True) == 0
    assert lb.count_new() == 0 and lb.new_counts() == {}
    assert lb.mark_new([1]) == 0 and lb.mark_seen([1]) == 0 and lb.mark_all_seen() == 0
    r = lb.add_file(og_tmp / "dl" / "x" / "elonmusk" / "20240215_999_1.jpg", root=og_tmp / "dl", new=True)
    assert r is not None and r["marked"] is False
    lb.close()


# ====================================================================== library: marking / counting / seen
def test_add_file_new_marks_the_post_and_seen_clears_it(lib, og_tmp):
    dl = tree(og_tmp)
    lib.scan(dl)
    ig = dl / "instagram" / "nasa"
    rev = lib.revision
    r = lib.add_file(ig / "20240101_ABC123_1.jpg", root=dl, new=True, src="instagram:profile:nasa")
    assert r["marked"] and not r["new_file"], "an existing file row (重建索引 came first) still marks"
    assert lib.revision > rev
    new_post = _jpg(ig / "20240401_NEW1_1.jpg")
    r2 = lib.add_file(new_post, root=dl, new=True, src="instagram:profile:nasa")
    assert r2["marked"] and r2["new_item"]
    r3 = lib.add_file(_jpg(dl / "x" / "elonmusk" / "20240402_777_1.jpg"), root=dl, new=True)   # no source
    assert r3["marked"]
    assert wid(lib.search(new=True)) == ["777", "NEW1", "ABC123"] and lib.count_new() == 3 == lib.count(new=True)
    assert lib.new_counts() == {"instagram:profile:nasa": 2, "": 1}
    assert wid(lib.search(platform="instagram", new=True)) == ["NEW1", "ABC123"]
    assert wid(lib.search("火箭", new=True)) == ["ABC123"], "combines with the text search"
    # a plain add (rescan, caption retry) never clears or sets the mark
    lib.add_file(ig / "20240101_ABC123_2.jpg", root=dl)
    lib.add_file(ig / "20240315_DEF456_1.jpg", root=dl)
    assert lib.count_new() == 3 and ids_of(lib)["DEF456"] not in {x["id"] for x in lib.search(new=True)}
    lib.scan(dl)
    assert lib.count_new() == 3, "重建索引 marks nothing and clears nothing"
    # a caption .txt never marks anything
    write_caption(ig, "20240315_DEF456", platform="Instagram", author="@nasa", date="20240315", url="", text="月球")
    rc = lib.add_file(ig / "20240315_DEF456.txt", root=dl, new=True)
    assert rc["caption"] and rc["marked"] is False and lib.count_new() == 3
    # seen: only rows that were new count, the revision moves only on a change
    d = ids_of(lib)
    rev = lib.revision
    assert lib.mark_seen([d["ABC123"], d["DEF456"]]) == 1 and lib.revision == rev + 1
    assert lib.mark_seen([d["ABC123"]]) == 0 and lib.revision == rev + 1
    assert wid(lib.search(new=True)) == ["777", "NEW1"]
    assert lib.mark_all_seen() == 2 and lib.count_new() == 0 and lib.new_counts() == {}
    assert lib.mark_all_seen() == 0
    # mark_new reports only posts that were not new; the source is kept per post
    assert lib.mark_new([d["999"], d["555"]], src="x:profile:elonmusk") == 2
    assert lib.mark_new([d["999"]], src="x:profile:elonmusk") == 0
    assert lib.new_counts() == {"x:profile:elonmusk": 2}
    row = lib.row(d["999"])
    assert row["is_new"] == 1 and row["n_files"] == 1 and row["work_id"] == "999"
    # forgetting a post (回收站) takes its mark along
    lib.forget_files([p["path"] for p in lib.files_of(d["999"])])
    assert lib.count_new() == 1 and lib.row(d["999"]) is None


def test_async_indexer_marks_on_the_first_attempt_only(og_tmp):
    """The caption retry (attempt 1) must not make a post new again that the user opened in between."""
    dl = og_tmp / "dl"
    folder = dl / "threads" / "zuck"
    media = _jpg(folder / "20240501_T1_1.jpg")
    lb = Library(og_tmp / "ix.db")
    ix = AsyncIndexer(lb, root=lambda: str(dl), retry_after=0.6)
    try:
        ix.push(str(media), new=True, src="threads:profile:zuck")
        assert _pump(lambda: ix.processed >= 1, 10)
        assert lb.count_new() == 1 and ix.marked == 1 and lb.new_counts() == {"threads:profile:zuck": 1}
        lb.mark_seen([r["id"] for r in lb.search()])          # the user looked at it before the retry
        assert _pump(lambda: ix.processed >= 2, 10), "no caption yet: one retry"
        assert lb.count_new() == 0 and ix.marked == 1, "the retry carries no mark"
        ix.push(str(media))                                   # a plain push never marks
        assert _pump(lambda: ix.processed >= 3, 10) and lb.count_new() == 0
    finally:
        ix.stop()
        lb.close()


def test_count_new_is_an_index_walk_at_50000_posts(og_tmp):
    """``count_new`` / the 新内容 page stay cheap on a 50 000-post library (partial index, no table scan)."""
    lb = Library(og_tmp / "big.db")
    c = lb._conn()
    n = 50_000
    items = [(i, "instagram", f"user_{i % 997}", f"W{i:06d}", f"2024{1 + i % 12:02d}{1 + i % 28:02d}",
              "", "", f"D:\\dl\\instagram\\user_{i % 997}", 1.0, 1 if i % 50 == 0 else 0) for i in range(1, n + 1)]
    files = [(i, i, f"D:\\dl\\instagram\\user_{i % 997}\\x_W{i:06d}_1.jpg", 1000, ".jpg", "image", 1.0)
             for i in range(1, n + 1)]
    with lb._wlock, c:
        c.executemany("INSERT INTO items(id, platform, author, work_id, date, url, caption, folder, added_at, is_new) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?)", items)
        c.executemany("INSERT INTO files(id, item_id, path, size, ext, kind, mtime) VALUES (?,?,?,?,?,?,?)", files)
    lb.revision += 1
    plan = " ".join(str(r[-1]) for r in c.execute("EXPLAIN QUERY PLAN SELECT COUNT(*) FROM items WHERE is_new = 1"))
    assert "idx_items_new" in plan, plan
    best = min(_timed(lb.count_new) for _ in range(3))
    assert lb.count_new() == n // 50
    assert best < 0.05, f"count_new took {best * 1000:.1f} ms"
    t0 = time.perf_counter()
    page = lb.search(new=True, limit=200)
    total = lb.count(new=True)
    took = time.perf_counter() - t0
    assert len(page) == 200 and total == n // 50 and all(r["is_new"] for r in page)
    assert took < 0.5, f"新内容 page + count took {took * 1000:.1f} ms"
    t0 = time.perf_counter()
    assert lb.mark_all_seen() == n // 50
    assert time.perf_counter() - t0 < 1.0 and lb.count_new() == 0
    lb.close()


def _timed(fn) -> float:
    t0 = time.perf_counter()
    fn()
    return time.perf_counter() - t0


# ====================================================================== library dialog
def _dialog(og_tmp, view=LD.VIEW_LIST) -> tuple[LibraryDialog, Library, Path]:
    dl = tree(og_tmp)
    lb = Library(og_tmp / "dlg.db")
    lb.scan(dl)
    dlg = LibraryDialog(lb, lambda: str(dl))
    dlg.resize(1020, 620)
    dlg.set_view(view, persist=False)
    dlg.show()
    QApplication.processEvents()
    assert dlg.wait_idle(10)
    return dlg, lb, dl


def _row(dlg, work_id) -> dict:
    return next(r for r in dlg.rows if r["work_id"] == work_id)


def test_dialog_new_filter_pills_seen_on_open_and_seen_all(og_tmp, fresh_appdata, monkeypatch):
    dlg, lb, dl = _dialog(og_tmp)
    opened: list[str] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", staticmethod(lambda url: opened.append(url.toLocalFile()) or True))
    emitted: list[int] = []
    dlg.new_changed.connect(lambda: emitted.append(1))
    try:
        assert dlg.cb_new.text() == "新内容（0）" and not dlg.btn_seen_all.isEnabled()
        d = ids_of(lb)
        lb.mark_new([d["ABC123"], d["999"]], src="instagram:profile:nasa")
        dlg.refresh()
        assert dlg.wait_idle(10)
        assert dlg.cb_new.text() == "新内容（2）" and dlg.btn_seen_all.isEnabled() and dlg.n_new == 2
        model = dlg.table.model()
        assert LD.COLUMNS[LD.COL_NEW] == "新"
        cells = {dlg.rows[r]["work_id"]: model.index(r, LD.COL_NEW).data() for r in range(model.rowCount())}
        assert cells == {"DEF456": "", "999": "新", "ABC123": "新", "555": ""}
        r_abc = dlg.rows.index(_row(dlg, "ABC123"))
        assert "订阅下载后未打开" in model.index(r_abc, LD.COL_NEW).data(Qt.ToolTipRole)
        assert model.index(dlg.rows.index(_row(dlg, "555")), LD.COL_NEW).data(Qt.ToolTipRole) is None
        assert LD.NEW_TIP in LD._tooltip(_row(dlg, "ABC123"))
        # the pill is really painted (white on the light theme's error red) in the list ...
        dlg.table.viewport().update()
        QApplication.processEvents()
        assert _has_color(dlg.table.viewport().grab().toImage(), LD.ui_hex("error", dark=False))
        # ... and on the grid tile
        dlg.set_view(LD.VIEW_GRID, persist=False)
        _pump(lambda: False, 0.2)
        assert _has_color(dlg.grid.viewport().grab().toImage(), LD.ui_hex("error", dark=False))
        dlg.set_view(LD.VIEW_LIST, persist=False)
        # 新内容 filter
        dlg.cb_new.setChecked(True)
        assert _pump(lambda: not dlg._search_timer.isActive() and not dlg.busy and len(dlg.rows) == 2)
        assert wid(dlg.rows) == ["999", "ABC123"] and dlg.query()["new"] is True
        assert dlg.count_label.text() == "显示 2 条"
        # 用系统程序打开 = seen: the row stays in the list (no pill), the count and the signal follow
        dlg._select_rows([1])
        dlg.btn_file.click()
        assert [Path(p).name for p in opened] == ["20240101_ABC123_1.jpg"]
        assert lb.count_new() == 1 and _row(dlg, "ABC123")["is_new"] == 0 and wid(dlg.rows) == ["999", "ABC123"]
        assert dlg.cb_new.text() == "新内容（1）" and emitted == [1]
        _pump(lambda: False, 0.1)
        assert not dlg.busy, "its own write does not re-query the list"
        # the context menu offers 标为已看 only for new posts
        m = dlg.build_menu([_row(dlg, "ABC123")])
        assert "标为已看" not in [a.text() for a in m.actions()]
        m.deleteLater()
        m = dlg.build_menu([_row(dlg, "999")])
        [a for a in m.actions() if a.text() == "标为已看"][0].trigger()
        m.deleteLater()
        assert lb.count_new() == 0 and dlg.cb_new.text() == "新内容（0）" and not dlg.btn_seen_all.isEnabled()
        # 全部标为已看 empties the 新内容 list at once
        lb.mark_new([d["DEF456"], d["555"]])
        dlg.refresh()
        assert dlg.wait_idle(10) and wid(dlg.rows) == ["DEF456", "555"] and dlg.btn_seen_all.isEnabled()
        dlg.btn_seen_all.click()
        assert dlg.wait_idle(10)
        assert lb.count_new() == 0 and dlg.rows == [] and dlg.hint.text() == "已把 2 条作品标为已看"
        # clear_filters unticks 新内容
        dlg.clear_filters()
        assert dlg.wait_idle(10) and not dlg.cb_new.isChecked() and len(dlg.rows) == 4
        # show_new (tray balloon): other filters cleared, 新内容 on
        lb.mark_new([d["999"]])
        dlg.search.setText("火箭")
        dlg.show_new()
        assert dlg.wait_idle(10) and dlg.cb_new.isChecked() and dlg.search.text() == "" and wid(dlg.rows) == ["999"]
    finally:
        dlg.close()
        lb.close()


def _has_color(img: QImage, color: str, tol: int = 30) -> bool:
    want = QColor(color)
    for y in range(0, img.height(), 2):
        for x in range(0, img.width(), 2):
            c = img.pixelColor(x, y)
            if abs(c.red() - want.red()) < tol and abs(c.green() - want.green()) < tol and \
                    abs(c.blue() - want.blue()) < tol:
                return True
    return False


# ====================================================================== main window: the marking rule + tray
@pytest.fixture()
def win(app, fresh_appdata, og_tmp, monkeypatch):
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    s.tray_notify = True
    w = MainWindow(s)
    w._set_paused(True)                                  # no worker process ever starts
    balloons: list = []
    monkeypatch.setattr(w.tray, "showMessage", lambda *a, **k: balloons.append(a[:2]))
    w.balloons = balloons
    yield w
    w._health_timer.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def _files(w) -> dict[str, Path]:
    dl = Path(w.s.out_dir)
    return {"A1_1": _jpg(dl / "instagram" / "nasa" / "20240101_A1_1.jpg"),
            "A1_2": _jpg(dl / "instagram" / "nasa" / "20240101_A1_2.jpg"),
            "B2_1": _jpg(dl / "instagram" / "nasa" / "20240102_B2_1.jpg"),
            "C3_1": _jpg(dl / "instagram" / "nasa" / "20240103_C3_1.jpg"),
            "M1_1": _jpg(dl / "x" / "elon" / "20240104_M1_1.jpg"),
            "R1_1": _jpg(dl / "tiktok" / "scout2015" / "20240105_R1_1.jpg")}


def _new_ids(w) -> set[str]:
    return {r["work_id"] for r in w.library.search(new=True, limit=100)}


def _finish(w, st, status, ok=0):
    st.status, st.ok, st.ended = status, ok, time.time()
    w.bridge.changed.emit(st)
    QApplication.processEvents()


def test_only_subscription_automatic_updates_mark_new(win):
    w = win
    f = _files(w)
    w.subs.add(IG)
    w.subs.add(TT)
    added, _skipped = w.update_subscriptions([w.subs.find(IG)], auto=True)
    assert added == 1
    auto = next(t for t in w.sched.tasks.values() if "instagram" in t.spec.url)
    assert auto.priority == S.PRIORITY_AUTO and auto.id in w._auto_ids and w._marks_new(auto)
    manual_sub = w.update_subscriptions([w.subs.find(TT)], auto=False)
    assert manual_sub == (1, 0)
    by_hand = next(t for t in w.sched.tasks.values() if "tiktok" in t.spec.url)
    pasted = w.sched.add(TaskSpec(url="https://x.com/elon", platform="x", kind="profile", out_dir=w.s.out_dir))
    assert not w._marks_new(by_hand) and not w._marks_new(pasted)
    w._on_file_saved(auto, "ok", str(f["A1_1"]))
    w._on_file_saved(auto, "ok", str(f["A1_2"]))
    w._on_file_saved(auto, "skip", str(f["B2_1"]))         # already on disk: not new
    w._on_file_saved(by_hand, "ok", str(f["R1_1"]))         # the 订阅 window's 更新: by hand
    w._on_file_saved(pasted, "ok", str(f["M1_1"]))          # a pasted link
    assert _pump(lambda: w._indexer.processed >= 5, 10)
    assert _new_ids(w) == {"A1"}
    assert w.library.new_counts() == {sub_key(IG): 1}
    # 置顶 makes an automatic task "manual" for the queue, it still marks what it downloads
    w.sched.move_to_front([auto.id])
    assert auto.priority == S.PRIORITY_NORMAL and w._marks_new(auto)
    w._on_file_saved(auto, "ok", str(f["C3_1"]))
    assert _pump(lambda: w._indexer.processed >= 6, 10) and _new_ids(w) == {"A1", "C3"}
    # an automatic task restored from tasks.json (priority saved) marks as well
    restored = S.TaskState(TaskSpec(url=IG, platform="instagram", kind="profile", out_dir=w.s.out_dir),
                           priority=S.PRIORITY_AUTO)
    assert restored.id not in w._auto_ids and w._marks_new(restored)
    # removing tasks forgets their bookkeeping
    w._forget({auto.id})
    assert auto.id not in w._auto_ids and auto.id not in w._new_src_of


def test_auto_batch_balloon_counts_new_posts_and_click_opens_new(win):
    w = win
    f = _files(w)
    w.subs.add(IG)
    w.update_subscriptions(list(w.subs.items), auto=True)
    st = next(iter(w.sched.tasks.values()))
    assert w._auto_batch == {st.id}
    for k in ("A1_1", "A1_2", "B2_1"):
        w._on_file_saved(st, "ok", str(f[k]))
    w._on_file_saved(st, "skip", str(f["C3_1"]))
    assert _pump(lambda: w._indexer.processed >= 4, 10)
    w.balloons.clear()
    _finish(w, st, S.DONE, ok=3)
    assert w.notices.current == MS.AUTO_DONE_NEW.format(subs=1, files=3, works=2)
    assert w.notices.current == ("订阅自动更新完成：1 个订阅，新增 3 个文件"
                                 "（2 条新作品，在「已下载内容」勾选「新内容」查看）")
    assert w.balloons == [(MS.AUTO_NEW_TITLE, "1 个订阅，2 条新作品（3 个文件）。点击这里查看「新内容」。")]
    assert w._tray_route == MS.TRAY_ROUTE_NEW and w._new_works == {}
    # a click on that balloon: the window and 已下载内容 on 新内容
    w.hide()
    w.tray.messageClicked.emit()
    QApplication.processEvents()
    dlg = w._lib_dlg
    assert w.isVisible() and dlg is not None and dlg.isVisible() and w._tray_route is None
    assert dlg.wait_idle(10) and dlg.cb_new.isChecked() and wid(dlg.rows) == ["B2", "A1"]
    dlg.close()
    QApplication.processEvents()
    assert w._lib_dlg is None
    # any later balloon replaces the route: a click only shows the window again (old behaviour)
    w._on_sched_notice("平台", "B站 多次失败")
    assert w._tray_route is None and w.balloons[-1] == ("平台", "B站 多次失败")
    w.hide()
    w.tray.messageClicked.emit()
    QApplication.processEvents()
    assert w.isVisible() and w._lib_dlg is None
    # v0.12: a batch without new posts (and no problem) pops no balloon - one merged line in the history instead
    n_balloons = len(w.balloons)
    w.update_subscriptions(list(w.subs.items), auto=True)
    st2 = next(t for t in w.sched.tasks.values() if t.id != st.id)
    w._on_file_saved(st2, "skip", str(f["A1_1"]))
    _finish(w, st2, S.DONE, ok=0)
    assert len(w.balloons) == n_balloons and w._tray_route is None
    assert w.notices.current == MS.AUTO_QUIET.format(n=1) == "当天自动更新 1 批，均无新内容"
    # 托盘气泡提示 off: the notice bar still says it, no balloon, so nothing to route a click for
    w.s.tray_notify = False
    n_balloons = len(w.balloons)
    w.update_subscriptions(list(w.subs.items), auto=True)
    st3 = next(t for t in w.sched.tasks.values() if t.id not in (st.id, st2.id))
    w._on_file_saved(st3, "ok", str(f["C3_1"]))
    _finish(w, st3, S.DONE, ok=1)
    assert w.notices.current == MS.AUTO_DONE_NEW.format(subs=1, files=1, works=1)
    assert len(w.balloons) == n_balloons and w._tray_route is None


def test_subscriptions_window_shows_unseen_counts(win):
    w = win
    f = _files(w)
    w.subs.add(IG, "NASA")
    w.subs.add(TT, "scout")
    w.update_subscriptions([w.subs.find(IG)], auto=True)
    st = next(iter(w.sched.tasks.values()))
    for k in ("A1_1", "B2_1"):
        w._on_file_saved(st, "ok", str(f[k]))
    assert _pump(lambda: w._indexer.processed >= 2, 10)
    w._open_subscriptions()
    sd = w._subs_dlg
    assert sd.unseen_of(w.subs.find(IG)) == 2 and sd.unseen_of(w.subs.find(TT)) == 0
    from cozone.gui import subscriptions_dialog as SD

    rows = {sd.table.item(r, SD.COL_NAME).text(): r for r in range(sd.table.rowCount())}
    assert rows.keys() == {"NASA", "scout"}, "the name text itself is unchanged (rename keeps working)"
    assert "2 条订阅自动更新下载的新作品" in sd.table.item(rows["NASA"], SD.COL_NAME).toolTip()
    assert sd.table.item(rows["scout"], SD.COL_NAME).toolTip() == SD.NAME_TIP
    heads = [sd.table.horizontalHeaderItem(c).text() for c in range(sd.table.columnCount())]
    assert heads[SD.COL_NAME] == "名称" and heads[-1] == "链接", "column layout unchanged"
    sd.table.viewport().update()
    QApplication.processEvents()
    assert _has_color(sd.table.viewport().grab().toImage(), LD.ui_hex("error", dark=False)), "the pill is painted"
    # looking at them in 已下载内容 updates the window that is open
    dlg = w._open_library()
    assert dlg.wait_idle(10)
    dlg.mark_seen([r for r in dlg.rows if r["work_id"] == "A1"])
    assert sd.unseen_of(w.subs.find(IG)) == 1
    dlg.mark_all_seen()
    assert sd.unseen_of(w.subs.find(IG)) == 0
    dlg.close()
    sd.close()
    QApplication.processEvents()


def test_open_library_new_takes_a_subscription_source(win, monkeypatch):
    """v0.11 contract: ``MainWindow._open_library_new(src=sub_key)`` - a dialog whose ``show_new`` cannot filter by
    source yet shows every new work (the old behaviour, no error); one that takes ``src`` receives it."""
    w = win
    f = _files(w)
    w.subs.add(IG)
    w.update_subscriptions(list(w.subs.items), auto=True)
    st = next(iter(w.sched.tasks.values()))
    w._on_file_saved(st, "ok", str(f["A1_1"]))
    assert _pump(lambda: w._indexer.processed >= 1, 10)
    dlg = w._open_library_new(src=sub_key(IG))
    assert dlg is not None and dlg.wait_idle(10) and dlg.cb_new.isChecked() and wid(dlg.rows) == ["A1"]
    seen: list = []
    orig = LD.LibraryDialog.show_new

    def show_new(self, src=None):
        seen.append(src)
        orig(self)

    monkeypatch.setattr(LD.LibraryDialog, "show_new", show_new)
    assert w._open_library_new(src=sub_key(IG)) is dlg and seen == [sub_key(IG)]
    w._open_library_new()                                  # the tray balloon: no source
    assert seen == [sub_key(IG), None]
    dlg.close()
    QApplication.processEvents()


def test_open_library_new_shows_only_that_subscriptions_new_works(win):
    """v0.11 G3: the 订阅 window's 「新 N」 (``_open_library_new(src=sub_key)``) lists that subscription's new works
    only (the dialog's 来自订阅 filter); the tray balloon (no source) still lists every new work."""
    w = win
    f = _files(w)
    for url in (IG, TT):
        w.subs.add(url)
    w.update_subscriptions(list(w.subs.items), auto=True)
    by_url = {st.spec.url: st for st in w.sched.tasks.values()}
    st_ig = next(st for u, st in by_url.items() if "instagram" in u)
    st_tt = next(st for u, st in by_url.items() if "tiktok" in u)
    w._on_file_saved(st_ig, "ok", str(f["A1_1"]))
    w._on_file_saved(st_ig, "ok", str(f["B2_1"]))
    w._on_file_saved(st_tt, "ok", str(f["R1_1"]))
    assert _pump(lambda: w._indexer.processed >= 3 and len(_new_ids(w)) == 3, 10)
    dlg = w._open_library_new(src=sub_key(IG))
    assert dlg.wait_idle(10) and dlg.cb_new.isChecked() and dlg.source.currentData() == sub_key(IG)
    assert wid(dlg.rows) == ["B2", "A1"]
    assert w._open_library_new(src=sub_key(TT)) is dlg and dlg.wait_idle(10) and wid(dlg.rows) == ["R1"]
    w._open_library_new()
    assert dlg.wait_idle(10) and dlg.source.currentIndex() == 0 and wid(dlg.rows) == ["R1", "B2", "A1"]
    # the 来自订阅 list names them by platform and author folder
    labels = [dlg.source.itemText(i) for i in range(1, dlg.source.count())]
    assert labels == ["Instagram · nasa（2）", "TikTok · scout2015（1）"]
    dlg.close()
    QApplication.processEvents()
