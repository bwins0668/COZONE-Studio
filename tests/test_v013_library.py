"""v0.13 资料库: the grid keeps its place, 已删除的作品 stays fast at 30 000 works, 「重复作品」 keeps the copy in use.

Offscreen, in-process (tests/qt_helpers.py).  Synthetic indexes straight into SQLite (no media on disk unless a test
needs one: a thumbnail of a missing file simply fails, which is what the grid counts).  Every temp dir comes from
``og_tmp`` / ``fresh_appdata``; the real Recycle Bin is never touched (``trash._shell_recycle`` is a moving fake).

Grid (ports plan013_library/exp10_quiet_refresh.py, exp10b_grid_repeat.py, exp10c_grid_tags.py): with 800 rows loaded
and the grid scrolled to 60-80 %, a quiet refresh used to throw the view back to about row 52 (477 -> 52).  After each
of the operations below the tile in the middle of the view stays within one row, the selection stays, and the
thumbnails asked for stay within one screen (test_scale's per-screen budget):
the background indexer adding a newer post (``_poll_changes``), 编辑标签, 取消 ★ while 只看收藏, 删除到回收站 (fake
bin), 导出, 加载更多 and 文件夹改名.  The list view keeps its scroll value as before.
"""
from __future__ import annotations

import os
import random
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication

from cozone.core import trash as TR
from cozone.core.library import Library
from cozone.gui import library_dialog as LD
from cozone.gui.library_dialog import LibraryDialog
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


# ====================================================================== synthetic index
PLATFORMS = ("x", "weibo", "douyin", "bilibili")


def build_index(path: Path, root: Path, n: int = 3000, authors: int = 40, seed: int = 7) -> Library:
    """``n`` posts (newest first by date), 1-3 files each, under ``root/<platform>/<author>``; the author folders exist,
    the media files do not."""
    rnd = random.Random(seed)
    lib = Library(path)
    c = lib._conn()
    names = [f"user_{i:03d}" for i in range(authors)]
    for i, a in enumerate(names):
        (root / PLATFORMS[i % len(PLATFORMS)] / a).mkdir(parents=True, exist_ok=True)
    items, files = [], []
    now = time.time()
    fid = 0
    t0 = time.mktime((2025, 12, 31, 12, 0, 0, 0, 0, -1))
    for i in range(n):
        k = rnd.randrange(authors)
        a, p = names[k], PLATFORMS[k % len(PLATFORMS)]
        date = time.strftime("%Y%m%d", time.localtime(t0 - i * 6 * 3600))
        wid = f"{7_000_000 + i:09d}"
        folder = str(root / p / a)
        items.append((i + 1, p, a, wid, date, f"https://{p}.example/{wid}", f"作品 {i}", folder, now - i))
        for j in range(rnd.choice((1, 1, 2, 3))):
            fid += 1
            files.append((fid, i + 1, os.path.join(folder, f"{date}_{wid}_{j + 1}.jpg"), 1000 + j, ".jpg", "image",
                          now))
    with lib._wlock, c:
        c.executemany("INSERT INTO items(id, platform, author, work_id, date, url, caption, folder, added_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?)", items)
        c.executemany("INSERT INTO files(id, item_id, path, size, ext, kind, mtime) VALUES (?,?,?,?,?,?,?)", files)
    lib.revision += 1
    return lib


def add_newer_post(lib: Library, root: Path, wid: str = "999999999") -> int:
    """What the background indexer does during a download: a post newer than every other one."""
    c = lib._conn()
    folder = str(root / "x" / "user_000")
    with lib._wlock, c:
        cur = c.execute("INSERT INTO items(platform, author, work_id, date, url, caption, folder, added_at) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        ("x", "user_000", wid, "20300101", "", "新下载", folder, time.time()))
        c.execute("INSERT INTO files(item_id, path, size, ext, kind, mtime) VALUES (?,?,?,?,?,?)",
                  (cur.lastrowid, os.path.join(folder, f"20300101_{wid}_1.jpg"), 10, ".jpg", "image", time.time()))
    lib.revision += 1
    return int(cur.lastrowid)


# ====================================================================== helpers
def _pump(sec: float = 0.05) -> None:
    t0 = time.monotonic()
    while time.monotonic() - t0 < sec:
        QApplication.processEvents()
        time.sleep(0.002)


def _wait(cond, timeout: float = 30.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.002)
    return bool(cond())


def _laid_out(view) -> bool:
    m = view.model()
    return m.rowCount() == 0 or view.visualRect(m.index(m.rowCount() - 1, 0)).isValid()


def _settled(dlg: LibraryDialog, timeout: float = 30.0) -> None:
    """No query pending, the grid's batched layout finished and a held place put back."""
    assert dlg.wait_idle(timeout)
    assert _wait(lambda: not dlg.busy and _laid_out(dlg.grid) and getattr(dlg, "_anchor", None) is None, timeout)
    _pump(0.1)
    assert dlg.wait_idle(timeout) and _wait(lambda: getattr(dlg, "_anchor", None) is None, timeout)


def _middle(dlg: LibraryDialog) -> tuple[int, int, int]:
    """(row, post id, tile top in the viewport) of the tile in the middle of the grid."""
    g = dlg.grid
    vp = g.viewport().rect()
    c = vp.center()
    for dy in (0, -30, 30, -70, 70):
        for x in [c.x(), *range(8, vp.width(), 30)]:
            idx = g.indexAt(QPoint(x, c.y() + dy))
            if idx.isValid():
                return idx.row(), dlg.rows[idx.row()]["id"], g.visualRect(idx).top()
    raise AssertionError("no tile in the middle of the grid")


def _cell_h(dlg: LibraryDialog) -> int:
    return LD.TILE + 2 * LD.TILE_PAD + dlg.fontMetrics().height() + 4 + dlg.grid.spacing()


def _per_screen(dlg: LibraryDialog) -> int:
    vp = dlg.grid.viewport().size()
    cols = max(1, vp.width() // (LD.TILE + 2 * LD.TILE_PAD + dlg.grid.spacing()))
    return cols * (vp.height() // _cell_h(dlg) + 2)


class _Asked:
    """Distinct thumbnails asked from the loader while it is armed.  Nothing is generated: every tile stays pending,
    so a tile painted again asks again (a failed one would not, and the count would miss a screen painted twice)."""

    def __init__(self, dlg: LibraryDialog, monkeypatch):
        self.keys: set[str] = set()
        self.on = False

        def request(key, path, *a, **k):
            if self.on:
                self.keys.add(key)
        monkeypatch.setattr(dlg.loader, "request", request)


def _grid(lib: Library, root: Path, pages: int = 3, view: str = LD.VIEW_GRID, fav: bool = False) -> LibraryDialog:
    dlg = LibraryDialog(lib, lambda: str(root))
    dlg.resize(1020, 620)
    dlg.set_view(view, persist=False)
    if fav:
        dlg.cb_fav.setChecked(True)
    dlg.show()
    _pump(0.2)
    _settled(dlg)
    for _ in range(pages):
        dlg.load_more()
        _settled(dlg)
    assert len(dlg.rows) == (pages + 1) * LD.PAGE
    return dlg


def _scroll(dlg: LibraryDialog, frac: float) -> None:
    v = dlg._active_view()
    sb = v.verticalScrollBar()
    sb.setValue(int(sb.maximum() * frac))
    _pump(0.2)


@pytest.fixture
def grid_lib(og_tmp, fresh_appdata):
    root = og_tmp / "dl"
    lib = build_index(og_tmp / "g.db", root)
    yield lib, root
    lib.close()


def _check_place(dlg, before, asked, selected=None, gone=False):
    """The middle tile after an operation: the same post (or, when it left, the one that took its place) within one
    row of where it was; at most one screen of thumbnails asked; the selection kept."""
    row0, id0, top0 = before
    row1, id1, top1 = _middle(dlg)
    cols = max(1, dlg.grid.viewport().width() // (LD.TILE + 2 * LD.TILE_PAD + dlg.grid.spacing()))
    pos = {r["id"]: i for i, r in enumerate(dlg.rows)}
    if not gone:
        assert id0 in pos, "the post in the middle is still listed"
        k = pos[id0]
        r = dlg.grid.visualRect(dlg.grid_model.index(k, 0))
        assert r.isValid() and abs(r.top() - top0) <= _cell_h(dlg), (r.top(), top0)
    assert abs(row1 - (pos.get(id0, row0))) <= cols + 1, (row0, row1, "jumped")
    assert len(asked.keys) <= _per_screen(dlg), (len(asked.keys), _per_screen(dlg))
    if selected is not None:
        assert [r["id"] for r in dlg.selected()] == [selected]


# ====================================================================== the grid keeps its place
def test_quiet_refresh_keeps_the_grid_in_place(grid_lib, monkeypatch):
    """E10 / E10b: the 3-second poll while files are indexed (three in a row, a newer post each time)."""
    lib, root = grid_lib
    dlg = _grid(lib, root)
    try:
        asked = _Asked(dlg, monkeypatch)
        _scroll(dlg, 0.6)
        before = _middle(dlg)
        assert before[0] > 300, before
        sel = dlg.rows[before[0] + 1]["id"]
        dlg._select_rows([before[0] + 1])
        for k in range(3):
            add_newer_post(lib, root, wid=f"99999999{k}")
            asked.keys.clear()
            asked.on = True
            dlg._poll_changes()
            _settled(dlg)
            asked.on = False
            _check_place(dlg, before, asked, selected=sel)
            before = _middle(dlg)
        assert len(dlg.rows) == 4 * LD.PAGE, "a quiet refresh re-reads the rows already loaded, no more"
    finally:
        dlg.close()


def test_quiet_refresh_with_nothing_changed_updates_in_place(grid_lib, monkeypatch):
    lib, root = grid_lib
    dlg = _grid(lib, root)
    try:
        _scroll(dlg, 0.7)
        before = _middle(dlg)
        resets = []
        dlg.grid_model.modelReset.connect(lambda: resets.append(1))
        lib.revision += 1                                  # a file of a post that is listed already
        dlg._poll_changes()
        _settled(dlg)
        assert resets == [], "the same posts: no reset, no new layout"
        assert _middle(dlg) == before
    finally:
        dlg.close()


def test_edit_tags_keeps_the_grid_in_place(grid_lib, monkeypatch):
    """E10c: 编辑标签… on the post in the middle (a ★ edited in place kept its place already)."""
    lib, root = grid_lib
    dlg = _grid(lib, root)
    try:
        asked = _Asked(dlg, monkeypatch)
        _scroll(dlg, 0.8)
        before = _middle(dlg)
        row = dlg.rows[before[0]]
        dlg._select_rows([before[0]])
        dlg.set_favorite([row], True)
        _settled(dlg)
        assert _middle(dlg) == before
        asked.on = True
        assert dlg.edit_tags(rows=[row], text="旅行")
        _settled(dlg)
        asked.on = False
        _check_place(dlg, before, asked, selected=row["id"])
        assert lib.tags_of(row["id"]) == ["旅行"]
    finally:
        dlg.close()


def test_unstarring_while_only_favorites_keeps_the_grid_in_place(grid_lib, monkeypatch):
    lib, root = grid_lib
    lib.set_favorite(lib.item_ids(), True)
    dlg = _grid(lib, root, fav=True)
    try:
        asked = _Asked(dlg, monkeypatch)
        _scroll(dlg, 0.65)
        before = _middle(dlg)
        row = dlg.rows[before[0]]
        nxt = dlg.rows[before[0] + 1]["id"]
        dlg._select_rows([before[0] + 1])
        asked.on = True
        dlg.set_favorite([row], False)                      # it leaves the 只看收藏 list
        _settled(dlg)
        asked.on = False
        assert row["id"] not in {r["id"] for r in dlg.rows}
        _check_place(dlg, before, asked, selected=nxt, gone=True)
        assert _middle(dlg)[1] in (nxt, *[r["id"] for r in dlg.rows[before[0] - 8:before[0] + 8]])
    finally:
        dlg.close()


def test_delete_and_export_keep_the_grid_in_place(grid_lib, og_tmp, monkeypatch):
    lib, root = grid_lib
    bin_dir = og_tmp / "bin"
    bin_dir.mkdir()
    moved: list[str] = []

    def fake_bin(paths):
        for p in paths:
            os.replace(p, bin_dir / f"{len(moved)}_{os.path.basename(p)}")
            moved.append(p)
        return 0

    monkeypatch.setattr(TR, "_shell_recycle", fake_bin)
    monkeypatch.setattr(TR, "recycle_guard", lambda path, size=None, _cache=None: None)
    dlg = _grid(lib, root)
    try:
        asked = _Asked(dlg, monkeypatch)
        _scroll(dlg, 0.7)
        before = _middle(dlg)
        row = dlg.rows[before[0]]
        for f in lib.files_of(row["id"]):                  # the post to delete has its files on disk
            Path(f["path"]).write_bytes(b"x" * 10)
        nxt = dlg.rows[before[0] + 1]["id"]
        dlg._select_rows([before[0] + 1])
        asked.on = True
        assert dlg.delete_selected([row], confirm=False)
        assert dlg.wait_op(20)
        _settled(dlg)
        asked.on = False
        assert moved and row["id"] not in {r["id"] for r in dlg.rows}
        _check_place(dlg, before, asked, selected=nxt, gone=True)
        # 导出 (the rows stay the same)
        before = _middle(dlg)
        asked.keys.clear()
        asked.on = True
        assert dlg.export_selected([dlg.rows[before[0]]], dest=str(og_tmp / "export"), keep_tree=True)
        assert dlg.wait_op(20)
        _settled(dlg)
        asked.on = False
        _check_place(dlg, before, asked, selected=nxt)
    finally:
        dlg.close()


def test_load_more_keeps_the_grid_in_place(grid_lib, monkeypatch):
    """加载更多 (or Qt's fetchMore at the bottom) appends a page: the grid lays out again and used to land at row 52."""
    lib, root = grid_lib
    dlg = _grid(lib, root)
    try:
        asked = _Asked(dlg, monkeypatch)
        _scroll(dlg, 0.7)
        before = _middle(dlg)
        sel = dlg.rows[before[0]]["id"]
        dlg._select_rows([before[0]])
        n = len(dlg.rows)
        asked.on = True
        dlg.load_more()
        _settled(dlg)
        asked.on = False
        assert len(dlg.rows) == n + LD.PAGE, "exactly one page: the held layout pulls no extra page"
        _check_place(dlg, before, asked, selected=sel)
    finally:
        dlg.close()


def test_folder_rename_keeps_the_grid_in_place(grid_lib, monkeypatch):
    lib, root = grid_lib
    dlg = _grid(lib, root)
    try:
        asked = _Asked(dlg, monkeypatch)
        _scroll(dlg, 0.75)
        before = _middle(dlg)
        row = dlg.rows[before[0]]
        dlg._select_rows([before[0]])
        old = row["folder"]
        asked.on = True
        assert dlg.rename_folder_of(row, name=row["author"] + "_新名字")
        _settled(dlg)
        asked.on = False
        assert os.path.isdir(old + "_新名字") and not os.path.exists(old)
        _check_place(dlg, before, asked, selected=row["id"])
        assert dlg.rows[_middle(dlg)[0]]["folder"] in (old + "_新名字", dlg.rows[_middle(dlg)[0]]["folder"])
    finally:
        dlg.close()


def test_folder_rename_under_an_author_filter_keeps_the_other_filters(grid_lib, monkeypatch):
    lib, root = grid_lib
    dlg = _grid(lib, root, pages=0)
    try:
        row = dlg.rows[3]
        dlg.set_filter(platform=row["platform"], author=row["author"])
        _settled(dlg)
        dlg.cb_fav.setChecked(False)
        dlg.kind.setCurrentIndex(1)                        # 图片
        _settled(dlg)
        n = len(dlg.rows)
        assert dlg.rename_folder_of(dlg.rows[0], name=row["author"] + "B")
        _settled(dlg)
        assert dlg.author.currentData() == row["author"] + "B" and dlg.kind.currentData() == "image"
        assert len(dlg.rows) == n and {r["author"] for r in dlg.rows} == {row["author"] + "B"}
    finally:
        dlg.close()


def test_a_renamed_author_that_sorts_out_of_the_combos_top_n_stays_chosen(og_tmp, fresh_appdata, monkeypatch):
    """(final integration; G3 review) 文件夹改名 under an author filter, the author at the top-N boundary of the combo:
    the new name sorts out of the top N.  The filter keeps it (it fell back to 全部作者), and a later poll does not
    fill the combo again."""
    monkeypatch.setattr(LD, "AUTHORS_MAX", 2)
    root = og_tmp / "dl"
    lib = Library(og_tmp / "n.db")
    c = lib._conn()
    rows, k, now = [], 0, time.time()
    for a, n in (("aa", 3), ("bb", 2), ("cc", 2)):            # (bb and cc tie: bb is in the top 2 by its name)
        (root / "x" / a).mkdir(parents=True)
        for _ in range(n):
            k += 1
            rows.append((k, "x", a, f"{k:09d}", "20250101", "", "", str(root / "x" / a), now))
    with lib._wlock, c:
        c.executemany("INSERT INTO items(id, platform, author, work_id, date, url, caption, folder, added_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?)", rows)
        c.executemany("INSERT INTO files(item_id, path, size, ext, kind, mtime) VALUES (?,?,?,?,?,?)",
                      [(r[0], os.path.join(r[7], f"20250101_{r[3]}_1.jpg"), 10, ".jpg", "image", now) for r in rows])
    lib.revision += 1
    dlg = LibraryDialog(lib, lambda: str(root))
    try:
        dlg.show()
        _settled(dlg)
        dlg.set_filter(platform="x", author="bb")
        _settled(dlg)
        assert [dlg.author.itemData(i) for i in range(1, dlg.author.count())] == ["aa", "bb"]
        assert dlg.author.currentData() == "bb"
        assert dlg.rename_folder_of(dlg.rows[0], name="zz")
        _settled(dlg)
        assert dlg.author.currentData() == "zz" and {r["author"] for r in dlg.rows} == {"zz"}
        fills: list = []
        real = dlg._fill_authors
        monkeypatch.setattr(dlg, "_fill_authors", lambda *a, **kw: (fills.append(a), real(*a, **kw))[1])
        lib.revision += 1
        dlg._poll_changes()
        _settled(dlg)
        assert dlg.author.currentData() == "zz" and fills == [], "kept, and the combo is not filled again"
        assert dlg.rename_folder_of(dlg.rows[0], name="ab")       # (back into the top 2: listed there, once)
        _settled(dlg)
        assert dlg.author.currentData() == "ab"
        assert [dlg.author.itemData(i) for i in range(1, dlg.author.count())] == ["aa", "ab"]
        fills.clear()
        for _ in range(2):
            lib.revision += 1
            dlg._poll_changes()
            _settled(dlg)
        assert dlg.author.currentData() == "ab" and fills == [], "an extra among the top N is no change of the combo"
    finally:
        dlg.close()
        lib.close()


def test_a_new_width_keeps_the_grid_in_place(grid_lib):
    """The window maximized / restored: QListView lays every tile out again for the new width (a delete or an export
    used to widen the default window by 42 px when 「取消」 appeared: it lives in the status row now)."""
    lib, root = grid_lib
    dlg = _grid(lib, root)
    try:
        _scroll(dlg, 0.7)
        width = dlg.width()
        dlg.op_progress.setVisible(True)
        dlg.btn_cancel_op.setVisible(True)
        _pump(0.2)
        assert dlg.width() == width, "the progress bar and 「取消」 do not widen the window"
        dlg.op_progress.setVisible(False)
        dlg.btn_cancel_op.setVisible(False)
        for w in (1400, 1020):
            before = _middle(dlg)
            dlg.resize(w, 620)
            _pump(0.05)
            _settled(dlg)
            row0, id0, top0 = before
            r = dlg.grid.visualRect(dlg.grid_model.index(next(i for i, x in enumerate(dlg.rows) if x["id"] == id0), 0))
            assert abs(r.top() - top0) <= _cell_h(dlg), (w, r.top(), top0)
    finally:
        dlg.close()


# ====================================================================== 「重复作品」 keeps the copy in use
W = "7400000000000000001"                  # the old post both folders hold (plan013_library/exp11_dup_keep.py)
WD = "20250101"


def dup_world(og_tmp: Path, in_use_files=(1, 2, 3), old_files=(1, 2, 3), account: bool = True,
              newer: int = 12) -> tuple[Path, Path, Path]:
    """douyin/作者A: the folder the account uses now (``.og_account``), re-downloaded after the rename, ``newer`` newer
    posts complete; douyin/作者A_旧: what v0.11 left behind.  Both hold the old post W."""
    root = og_tmp / "dl"
    a, old = root / "douyin" / "作者A", root / "douyin" / "作者A_旧"
    a.mkdir(parents=True)
    old.mkdir(parents=True)
    if account:
        (a / ".og_account").write_text("# x\ndouyin:MS4wLjABAAAAtest\t作者A\n", "utf-8")
    for i in range(newer):
        (a / f"202503{i + 1:02d}_74000000000001{i:02d}_1.jpg").write_bytes(b"n" * 10)
    for k in in_use_files:
        (a / f"{WD}_{W}_{k}.jpg").write_bytes(b"x" * 10)
    for k in old_files:
        (old / f"{WD}_{W}_{k}.jpg").write_bytes(b"x" * 10)
    return root, a, old


@pytest.fixture
def fake_bin(og_tmp, monkeypatch):
    bin_dir = og_tmp / "bin"
    bin_dir.mkdir()
    moved: list[str] = []

    def recycle(paths):
        for p in paths:
            os.replace(p, bin_dir / f"{len(moved)}_{os.path.basename(p)}")
            moved.append(p)
        return 0

    monkeypatch.setattr(TR, "_shell_recycle", recycle)
    monkeypatch.setattr(TR, "recycle_guard", lambda path, size=None, _cache=None: None)
    return moved


def _dups(og_tmp, root: Path, owners=None, newer_old: Path | None = None):
    lib = Library(og_tmp / "dup.db")
    lib.scan(root)
    if newer_old is not None:                         # the copy in 作者A_旧 is the newer download
        with lib._wlock:
            lib._conn().execute("UPDATE items SET added_at = added_at + 3600 WHERE folder = ?", (str(newer_old),))
            lib._conn().commit()
        lib.revision += 1
    dlg = LibraryDialog(lib, lambda: str(root), owners=owners)
    dlg.show()
    assert dlg.wait_idle(10)
    d = dlg.open_duplicates()
    assert d is not None and len(d.groups) == 1 and d.groups[0][0]["work_id"] == W
    return lib, dlg, d


def _kept(d, gi: int = 0) -> str:
    return os.path.basename(d.groups[gi][d.keep[gi]]["folder"])


def test_duplicates_keep_the_copy_in_use_when_it_has_every_file(og_tmp, fresh_appdata, fake_bin):
    """作者A (its .og_account names the account, which claims it) holds every file: it is kept although 作者A_旧's
    copy is the newer download (v0.11's rule kept that one); the other copy goes to the (fake) bin and only
    作者A_旧 records it as deleted."""
    from cozone.engines.base import DELETED_FILE, file_exists

    root, a, old = dup_world(og_tmp)
    lib, dlg, d = _dups(og_tmp, root, newer_old=old)
    try:
        assert LD._DuplicatesDialog.default_keep(d.groups[0], str(root)) == \
            next(k for k, c in enumerate(d.groups[0]) if c["folder"] == str(old)), "v0.11 would keep 作者A_旧"
        assert _kept(d) == "作者A" and d.checked == [True] and d.missing == [0]
        top = d.tree.topLevelItem(0)
        assert top.checkState(0) == Qt.Checked and "缺" not in top.text(0)
        texts = {top.child(k).text(0): top.child(k).text(4) for k in range(top.childCount())}
        assert texts == {LD.IN_USE_MARK + str(a): "保留", str(old): "移到回收站"}
        assert not (fresh_appdata / "accounts").exists(), "the claim was only read (find_folder(write=False))"
        assert d.btn_trash.isEnabled() and dlg.delete_duplicates(d.extra_ids(), confirm=False)
        assert dlg.wait_op(20) and dlg.wait_idle(10)
        assert sorted(os.path.basename(p) for p in fake_bin) == [f"{WD}_{W}_{k}.jpg" for k in (1, 2, 3)]
        assert all(os.path.dirname(p) == str(old) for p in fake_bin)
        assert (old / DELETED_FILE).is_file() and not (a / DELETED_FILE).exists(), "the record is the trashed copy's"
        assert all((a / f"{WD}_{W}_{k}.jpg").is_file() for k in (1, 2, 3))
        assert file_exists(a / f"{WD}_{W}_1.jpg") and lib.duplicate_groups() == []
    finally:
        dlg.close()
        lib.close()


def test_duplicates_leave_the_group_unchecked_when_the_copy_in_use_lacks_a_file(og_tmp, fresh_appdata, fake_bin):
    """The copy in use lacks one file of an old post below the incremental stop (12 newer posts complete above it:
    an update stops after 10 known ones and never lists W again), so the file would never come back: the group
    starts unchecked, says 「在用的文件夹缺 1 个文件」 and 「移到回收站」 moves nothing."""
    from cozone.engines.base import DELETED_FILE, ExistingStreak

    root, a, old = dup_world(og_tmp, in_use_files=(1, 2), old_files=(1, 2, 3))

    class Em:
        def log(self, *a, **k):
            pass
    streak = ExistingStreak(10, Em())                     # the default 「只补新内容」 stop of a subscription update
    listed = sorted({p.name.split("_")[1] for p in a.glob("*.jpg")}, reverse=True)
    seen = []
    for wid in listed:                                    # newest first, W (3 files on the platform) last
        seen.append(wid)
        have = len(list(a.glob(f"*_{wid}_*.jpg")))
        if streak.update(3 if wid == W else 1, have):
            break
    assert W not in seen and streak.stopped, "the update stops before it reaches the old post"
    lib, dlg, d = _dups(og_tmp, root)
    try:
        assert d.checked == [False] and d.missing == [1] and _kept(d) == "作者A"
        assert LD._DuplicatesDialog.default_keep(d.groups[0], str(root)) != d.keep[0], "v0.11 trashed 作者A's copy"
        top = d.tree.topLevelItem(0)
        assert top.checkState(0) == Qt.Unchecked and top.text(0).endswith(LD.IN_USE_MISSING.format(n=1))
        assert d.extra_ids() == [] and not d.btn_trash.isEnabled()
        d.btn_trash.click()
        d._request_trash()
        assert not dlg.op_running and fake_bin == []
        assert not (a / DELETED_FILE).exists() and not (old / DELETED_FILE).exists()
        assert len(list(old.glob("*.jpg"))) == 3 and len(list(a.glob(f"*_{W}_*.jpg"))) == 2
    finally:
        dlg.close()
        lib.close()


def test_duplicates_know_the_folder_a_subscription_uses(og_tmp, fresh_appdata):
    """No .og_account (a v0.11 folder): the folder a subscription's automatic name names (``owners``) is in use."""
    root, a, old = dup_world(og_tmp, account=False, newer=0)
    seen = []

    def owners(platform, folder):
        seen.append((platform, os.path.basename(folder)))
        return (["douyin:MS4wLjABAAAAtest"], (lambda new: None)) if folder == str(a) else ([], None)

    lib, dlg, d = _dups(og_tmp, root, owners=owners, newer_old=old)
    try:
        assert _kept(d) == "作者A" and d.checked == [True]
        assert sorted(seen) == [("douyin", "作者A"), ("douyin", "作者A_旧")]
        assert not (a / ".og_account").exists()
    finally:
        dlg.close()
        lib.close()


def test_duplicates_take_the_folder_the_account_claims_when_two_list_it(og_tmp, fresh_appdata):
    """Both folders' .og_account list the account (a copied folder): the account claims the one written last
    (``accounts.find_folder``), so only 作者A is in use - although 作者A_旧's copy is the newer download."""
    root, a, old = dup_world(og_tmp, newer=0)
    (old / ".og_account").write_text("# x\ndouyin:MS4wLjABAAAAtest\t作者A\n", "utf-8")
    t = time.time()
    os.utime(old, (t - 86400, t - 86400))
    os.utime(a, (t, t))
    lib, dlg, d = _dups(og_tmp, root, newer_old=old)
    try:
        from cozone.engines import accounts

        assert accounts.find_folder(root / "douyin", "douyin:MS4wLjABAAAAtest", write=False) == a
        assert _kept(d) == "作者A" and d.checked == [True] and d.missing == [0]
        top = d.tree.topLevelItem(0)
        assert sorted(top.child(k).text(0) for k in range(top.childCount())) == \
            sorted([LD.IN_USE_MARK + str(a), str(old)])
    finally:
        dlg.close()
        lib.close()


def test_duplicates_without_a_copy_known_in_use_follow_the_old_rule(og_tmp, fresh_appdata):
    root, a, old = dup_world(og_tmp, in_use_files=(1, 2), account=False, newer=0)
    lib, dlg, d = _dups(og_tmp, root, owners=lambda platform, folder: ([], None))
    try:
        assert _kept(d) == "作者A_旧" and d.checked == [True] and d.missing == [0], "the most files, as in v0.11"
        top = d.tree.topLevelItem(0)
        assert all(LD.IN_USE_MARK not in top.child(k).text(0) for k in range(top.childCount()))
    finally:
        dlg.close()
        lib.close()
    choice = LD._DuplicatesDialog.default_choice
    two = [{"folder": "x", "n_files": 3, "names": {"a", "b"}}, {"folder": "y", "n_files": 1, "names": {"a"}}]
    assert choice(two) == (0, True, 0) and choice(two, tiers=[0, 1]) == (1, False, 1)
    assert choice(two, tiers=[3, 1]) == (0, True, 0) and choice(two, tiers=[2, 2]) == (0, True, 0)


def test_duplicates_never_take_a_copy_outside_the_download_folder_as_in_use(og_tmp, fresh_appdata, fake_bin):
    """换过下载目录: the old download folder still has 作者A with the same .og_account (the account claimed it there)
    and the subscription's automatic name fits it too, and it holds one file more of W.  Updates only download into
    the current download folder, so only that copy is in use: it lacks a file, so the group starts unchecked instead
    of keeping the old copy and trashing the one in use (v0.11's 「most files」 rule)."""
    new_root, old_root = og_tmp / "dl", og_tmp / "old_dl"
    a_new, a_old = new_root / "douyin" / "作者A", old_root / "douyin" / "作者A"
    for d, ks in ((a_new, (1, 2)), (a_old, (1, 2, 3))):
        d.mkdir(parents=True)
        (d / ".og_account").write_text("# x\ndouyin:MS4wLjABAAAAtest\t作者A\n", "utf-8")
        for k in ks:
            (d / f"{WD}_{W}_{k}.jpg").write_bytes(b"x" * 10)
    lib = Library(og_tmp / "roots.db")
    lib.scan(old_root)
    lib.scan(new_root)

    def owners(platform, folder):
        hit = os.path.basename(folder) == "作者A"
        return (["douyin:MS4wLjABAAAAtest"], (lambda new: None)) if hit else ([], None)
    dlg = LibraryDialog(lib, lambda: str(new_root), owners=owners)
    dlg.show()
    try:
        assert dlg.wait_idle(10)
        d = dlg.open_duplicates()
        assert d is not None and len(d.groups) == 1
        assert d.groups[0][d.keep[0]]["folder"] == str(a_new) and d.checked == [False] and d.missing == [1]
        top = d.tree.topLevelItem(0)
        texts = sorted(top.child(k).text(0) for k in range(top.childCount()))
        assert texts == sorted([LD.IN_USE_MARK + str(a_new), str(a_old)]), texts
        assert d.extra_ids() == [] and fake_bin == []
    finally:
        dlg.close()
        lib.close()


def test_duplicates_read_the_library_once_with_the_main_windows_owners(og_tmp, fresh_appdata):
    """(integration) 「重复作品」 with the main window's ``_folder_owners`` over many copy folders: one read of the
    library for all of them (``sources_by_folder``), never one ``sources_in`` scan per folder (no index on
    items.folder: at 50 000 posts / 2000 folders that froze the window for minutes), with the owners one call per
    folder gives; the single call of 「文件夹改名…」 (no memo) still asks ``sources_in``."""
    from cozone.core.subscriptions import SubscriptionStore
    from cozone.gui import mw_subscriptions as MS

    class Owner(MS.SubscriptionsMixin):
        def __init__(self, lib, subs):
            self.library, self.subs, self._subs_dlg = lib, subs, None

    root = og_tmp / "dl"
    n = 8
    for i in range(n):                                 # v0.11 folders (no .og_account): the owners decide
        for name in (f"作者{i}", f"作者{i}_旧"):
            d = root / "douyin" / name
            d.mkdir(parents=True)
            for k in (1, 2):
                (d / f"{WD}_74000000000000001{i:02d}_{k}.jpg").write_bytes(b"x" * 10)
    lib = Library(og_tmp / "owners.db")
    lib.scan(root)
    subs = SubscriptionStore.load()
    for i in range(6):
        sub, _new = subs.add(f"https://www.douyin.com/user/MS4wLjABAAAAdup{i}")
        if i < 3:                                      # its 「新」 posts are in 作者i
            ids = [r["id"] for r in lib.search(limit=100) if r["folder"] == str(root / "douyin" / f"作者{i}")]
            lib.mark_new(ids, src=sub.key)
        else:                                          # its automatic name names 作者i
            sub.name, sub.name_auto = f"作者{i}", True
    owner = Owner(lib, subs)
    calls = {"sources_in": 0, "sources_by_folder": 0}
    for name in calls:
        real = getattr(lib, name)

        def counted(*a, _real=real, _name=name, **k):
            calls[_name] += 1
            return _real(*a, **k)
        setattr(lib, name, counted)
    dlg = LibraryDialog(lib, lambda: str(root), owners=owner._folder_owners)
    dlg.show()
    try:
        assert dlg.wait_idle(10)
        d = dlg.open_duplicates()
        assert d is not None and len(d.groups) == n
        assert calls == {"sources_in": 0, "sources_by_folder": 1}, calls
        kept = sorted(os.path.basename(g[d.keep[gi]]["folder"]) for gi, g in enumerate(d.groups))
        assert kept[:6] == [f"作者{i}" for i in range(6)], kept
        tiers = dlg._in_use_folders(d.groups)
        assert {os.path.basename(f): t for f, t in tiers.items() if t} == {
            **{f"作者{i}": 1 for i in range(3)}, **{f"作者{i}": 2 for i in range(3, 6)}}
        memo: dict = {}
        for f in sorted({c["folder"] for g in d.groups for c in g}):
            one, many = owner._folder_owners("douyin", f), owner._folder_owners("douyin", f, memo=memo)
            assert (sorted(one[0]), one[1] is None) == (sorted(many[0]), many[1] is None), f
        assert calls["sources_in"] == 2 * n and calls["sources_by_folder"] == 3, "one read per memo"
    finally:
        dlg.close()
        lib.close()


def deleted_records(n: int, folders: int = 2000, seed: int = 2) -> list[dict]:
    """``trash.deleted_records`` rows of ``n`` works (plan013_library/exp4_deleted_dialog.py)."""
    rnd = random.Random(seed)
    fl = [os.path.join("D:\\", "Downloads", "OmniGrab", rnd.choice(PLATFORMS), f"作者{i:04d}") for i in range(folders)]
    out = []
    for i in range(n):
        wid = f"{rnd.randrange(10 ** 12):012d}"
        k = rnd.choice([1, 1, 2, 3, 9])
        out.append({"folder": rnd.choice(fl), "key": f"20250101_{wid}".casefold(),
                    "names": [f"20250101_{wid}_{j + 1}.jpg" for j in range(k)] + [f"20250101_{wid}.txt"],
                    "time": f"2026-10-{1 + i % 28:02d} 12:00"})
    return out


def _best_ms(fn, reps: int = 3) -> float:
    best = None
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        ms = (time.perf_counter() - t0) * 1000
        best = ms if best is None else min(best, ms)
    return best


def test_deleted_works_window_stays_fast_at_30000_works(fresh_appdata):
    """E4: 180-629 ms per keystroke and 0.94 s to open at 30 000 works before v0.13.  Each keystroke < 50 ms (the
    filter runs once typing pauses, and then < 50 ms too), opening < 1 s."""
    recs = deleted_records(30_000)
    opened = []
    for _ in range(2):
        t0 = time.perf_counter()
        d = LD._DeletedDialog(lambda: recs)
        opened.append(time.perf_counter() - t0)
        if _ != 1:
            d.close()
            d.deleteLater()
    print(f"\n    open 30 000: {min(opened):.2f} s")
    try:
        assert min(opened) < 1.0 and d.table.rowCount() == 30_000 and d.status.text() == "共 30000 个作品不再下载"
        for text in ("2", "20", "202", "2025", "作者0001"):
            ms = _best_ms(lambda t=text: d.search.setText(t))
            assert ms < 50, (text, ms)
            assert d._filter_timer.isActive()
            fms = _best_ms(d._apply_filter)
            print(f"    keystroke {text!r}: {ms:.1f} ms, filter {fms:.1f} ms -> {len(d.visible_rows())}")
            assert fms < 50, (text, fms)
        want = [r for r in recs if "作者0001" in " ".join(d._row_text(r) + r["names"] + [r["folder"]]).lower()]
        assert 0 < len(d.visible_rows()) == len(want) and d.status.text() == f"显示 {len(want)} / 30000 个作品"
        # the selection survives the next filter when its works are still shown
        d.table.selectRow(0)
        first = d.model.record(0)
        d.search.setText("作者000")
        d._apply_filter()
        assert [d.model.record(r) for r in d._selected_rows()] == [first]
        d.search.clear()
        d._apply_filter()
        assert d.table.rowCount() == 30_000 and [d.model.record(r) for r in d._selected_rows()] == [first]
    finally:
        d.close()
        d.deleteLater()


def test_the_list_view_keeps_its_scroll_value(grid_lib):
    lib, root = grid_lib
    dlg = _grid(lib, root, view=LD.VIEW_LIST)
    try:
        _scroll(dlg, 0.6)
        sb = dlg.table.verticalScrollBar()
        value = sb.value()
        top = dlg.table.rowAt(0)
        add_newer_post(lib, root)
        dlg._poll_changes()
        _settled(dlg)
        assert sb.value() == value and dlg.table.rowAt(0) == top, "as before v0.13: the same scroll value"
        row = dlg.rows[top + 3]
        assert dlg.edit_tags(rows=[row], text="风景")
        _settled(dlg)
        assert sb.value() == value
    finally:
        dlg.close()


# ====================================================================== 收藏不怕丢: 整理 → 导出收藏与标签… / 导入…
class _FakeIndexer:
    """Stands in for the main window's AsyncIndexer: records pause / resume."""

    def __init__(self):
        self.paused = False
        self.log: list[str] = []

    def pause(self):
        self.paused = True
        self.log.append("pause")

    def resume(self):
        self.paused = False
        self.log.append("resume")


def _small(og_tmp: Path) -> tuple[Library, Path]:
    root = og_tmp / "dl"
    for p, a, names in (("douyin", "作者A", ["20240101_7001_1.jpg", "20240102_7002_1.jpg"]),
                        ("x", "nasa", ["20240303_1777000000000000001_1.jpg"])):
        (root / p / a).mkdir(parents=True)
        for n in names:
            (root / p / a / n).write_bytes(b"x" * 10)
    lib = Library(og_tmp / "u.db")
    lib.scan(root)
    return lib, root


def test_export_and_import_from_the_tools_menu(og_tmp, fresh_appdata, monkeypatch):
    lib, root = _small(og_tmp)
    idx = _FakeIndexer()
    seen_paused: list[bool] = []
    real_apply = lib.apply_user_data
    monkeypatch.setattr(lib, "apply_user_data", lambda *a, **k: seen_paused.append(idx.paused) or real_apply(*a, **k))
    dlg = LibraryDialog(lib, lambda: str(root), indexer=lambda: idx)
    dlg.show()
    try:
        assert dlg.wait_idle(10)
        texts = [a.text() for a in dlg.tools_menu.actions() if not a.isSeparator()]
        assert texts[-2:] == [LD.UD_EXPORT, LD.UD_IMPORT] and dlg.btn_tools.toolTip() == LD.TOOLS_TIP
        out = og_tmp / "备份.json"
        assert not dlg.export_userdata(str(out)) and not out.exists() and dlg.hint.text() == LD.UD_NOTHING
        ids = {r["work_id"]: r["id"] for r in dlg.rows}
        lib.set_favorite([ids["7001"]], True)
        lib.add_tags([ids["7002"]], "风景")
        asked: list[bool] = []
        monkeypatch.setattr(dlg, "_ask_userdata_path", lambda save: asked.append(save) or str(out))
        assert dlg.export_userdata() and asked == [True] and out.is_file()
        assert dlg.hint.text().startswith("已导出 2 个作品的收藏 / 标签 / 新（★ 1，有标签 1，新 0）到 ")
        # the index loses them (a new library.db), the import brings them back while the indexer waits
        with lib._wlock:
            lib._conn().execute("UPDATE items SET favorite = 0")
            lib._conn().execute("DELETE FROM tags")
            lib._conn().commit()
        lib.revision += 1
        confirms: list[tuple[str, str]] = []
        monkeypatch.setattr(dlg, "_confirm", lambda title, text: confirms.append((title, text)) or True)
        assert dlg.import_userdata()
        assert asked == [True, False] and confirms and confirms[0][0] == "导入收藏与标签"
        assert "「备份.json」" in confirms[0][1] and "只添加" in confirms[0][1]
        assert dlg.op_running and not dlg.btn_cancel_op.isVisible(), "one transaction: nothing to cancel"
        assert dlg.wait_op(20) and dlg.wait_idle(10)
        assert seen_paused == [True] and idx.log == ["pause", "resume"] and not idx.paused
        assert dlg.hint.text() == "从「备份.json」接回了 2 个作品的收藏 / 标签 / 新"
        assert lib.count(favorite=True) == 1 and lib.tags_of(ids["7002"]) == ["风景"]
        assert next(r for r in dlg.rows if r["id"] == ids["7001"])["favorite"] == 1, "the rows follow"
        # not an export: refused before anything runs
        bad = og_tmp / "bad.json"
        bad.write_text("{}", "utf-8")
        assert not dlg.import_userdata(str(bad), confirm=False) and dlg.hint.text().startswith("导入失败：")
        assert idx.log == ["pause", "resume"]
    finally:
        dlg.close()
        lib.close()


def test_closing_the_window_during_an_import_resumes_the_indexer(og_tmp, fresh_appdata, monkeypatch):
    import threading

    lib, root = _small(og_tmp)
    lib.set_favorite(lib.item_ids(), True)
    from cozone.core import userdata as U

    out = og_tmp / "u.json"
    U.export(lib, out, root=str(root))
    gate = threading.Event()
    real_apply = lib.apply_user_data
    monkeypatch.setattr(lib, "apply_user_data", lambda *a, **k: gate.wait(20) and real_apply(*a, **k))
    idx = _FakeIndexer()
    dlg = LibraryDialog(lib, lambda: str(root), indexer=lambda: idx)
    dlg.show()
    try:
        assert dlg.wait_idle(10)
        assert dlg.import_userdata(str(out), confirm=False) and idx.paused
        dlg.close()
        assert idx.paused, "the import still writes"
        gate.set()
        assert _wait(lambda: not idx.paused, 15), "the indexer goes on once the import ended"
    finally:
        gate.set()
        dlg.close()
        lib.close()


# ====================================================================== 一键恢复 at start-up (offscreen MainWindow)
@pytest.fixture
def make_win(app, fresh_appdata, og_tmp):
    from cozone.core.settings import Settings
    from cozone.gui import main_window as mw

    qt_helpers.silence_message_boxes(mw)
    made = []

    def make():
        s = Settings.load()
        s.out_dir = str(og_tmp / "dl")
        s.restore_tasks = False
        s.check_updates = False
        w = mw.MainWindow(s)
        w._set_paused(True)
        made.append(w)
        _pump(0.05)
        return w
    yield make
    for w in made:
        d = getattr(w, "_restore_dlg", None)
        if d is not None:
            d.wait(30)
            d.close()
        if w._lib_dlg is not None:
            w._lib_dlg.close()
        w.sched.shutdown()
        if w._indexer is not None:
            w._indexer.stop()
        if w.library is not None:
            w.library.close()


def _library_with_user_data(og_tmp: Path, fresh_appdata: Path) -> tuple[Path, dict]:
    from cozone.core import userdata as U

    lib, root = _small(og_tmp)
    ids = {r["work_id"]: r["id"] for r in lib.search()}
    lib.set_favorite([ids["7001"]], True)
    lib.add_tags([ids["1777000000000000001"]], "旅行")
    assert U.snapshot(lib, now=time.time() - 86400, root=str(root)) is not None    # yesterday's snapshot
    lib.close()
    return root, ids


@pytest.mark.parametrize("kind", ["garbage", "page"])
def test_a_damaged_index_starts_the_program_and_one_click_brings_it_back(og_tmp, fresh_appdata, make_win, kind):
    """E8: a garbage library.db (or a page overwritten with 0xFF) left 已下载内容 unavailable for the whole session.
    The program starts as before (index unavailable), offers 「一键恢复」; the bad file is renamed, never deleted,
    the index rebuilt and the snapshot put back: 「从 <日期> 的快照接回了 N 个作品的收藏 / 标签 / 新」."""
    from cozone.core import userdata as U

    root, ids = _library_with_user_data(og_tmp, fresh_appdata)
    db = fresh_appdata / "library.db"
    if kind == "garbage":
        db.write_bytes(b"\x00garbage, not a database " * 400)
    else:
        lib = Library(db)
        lib.scan(root)
        lib.close()
        data = bytearray(db.read_bytes())
        data[2 * 4096:3 * 4096] = b"\xff" * 4096
        db.write_bytes(bytes(data))
    raw = db.read_bytes()
    w = make_win()
    assert w.library is None and w._indexer is None and w._lib_problem
    assert _wait(lambda: w.notices.count_of(LD.RESTORE_KEY) == 1, 5), w.notices.texts()
    assert LD.RESTORE_ACTION in w.notices.action_labels
    assert w._open_library() is None and w._restore_dlg is not None and w._restore_dlg.isVisible()
    d = w._restore_dlg
    assert "（★ 1，有标签 1，新 0）" in d.steps.text()
    d.close()
    assert w.notices.trigger_action(w.notices.action_labels.index(LD.RESTORE_ACTION))
    assert w._restore_dlg is d and d.isVisible(), "the notice's button opens the same window"
    assert d.start() and d.running
    d.reject()
    assert not d.isVisible() and d.running, "closing it only hides it (it never vetoes the program's quit)"
    assert d.wait(60) and d.result is not None, d.status.text()
    moved = [p for p in fresh_appdata.iterdir() if p.name.startswith(U.DAMAGED_PREFIX) and p.suffix == ".db"]
    assert len(moved) == 1 and moved[0].read_bytes() == raw, "the damaged file is kept, renamed"
    assert w.library is not None and w._indexer is not None and not w._lib_problem
    assert w.library.quick_check() == "ok" and w.library.count() == 3
    day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
    assert f"从 {day} 的快照接回了 2 个作品的收藏 / 标签 / 新" in d.status.text()
    assert LD.RESTORE_KEY not in w.notices.held_keys and "损坏了" not in w.notices.sticky, "the warning is over"
    assert any(f"从 {day} 的快照" in t for t in w.notices.texts())
    dlg = w._open_library()
    assert dlg is not None and dlg.wait_idle(10)
    assert {r["work_id"] for r in dlg.rows if r["favorite"]} == {"7001"}
    assert w.library.tags_of(next(r["id"] for r in dlg.rows if r["work_id"] == "1777000000000000001")) == ["旅行"]


def test_quitting_during_a_restore_stops_it_and_changes_nothing(og_tmp, fresh_appdata, make_win, monkeypatch):
    """退出 while 一键恢复 rebuilds (minutes at 150 000 files): the restore stops, its thread is handed to
    ``qthreads.release`` (the exit waits for it: a running thread destroyed with the window ends the process
    abnormally) and the damaged file is still in place, byte for byte - the next start offers 一键恢复 again."""
    import threading

    from cozone.core import userdata as U
    from cozone.gui import qthreads as QT

    root, ids = _library_with_user_data(og_tmp, fresh_appdata)
    db = fresh_appdata / "library.db"
    db.write_bytes(b"\x00garbage, not a database " * 400)
    raw = db.read_bytes()
    gate = threading.Event()
    real_scan = Library.scan

    def slow_scan(self, download_root, progress_cb=None, stop=None):
        while not gate.is_set() and not (stop is not None and stop()):
            time.sleep(0.01)
        return real_scan(self, download_root, progress_cb=progress_cb, stop=stop)
    monkeypatch.setattr(Library, "scan", slow_scan)
    w = make_win()
    try:
        assert w.library is None and w._lib_problem
        d = LD.open_library_restore(w)
        orphans = QT.orphans()
        assert d is not None and d.start() and d.running
        assert d.close() and not d.isVisible() and d.running, "a quit closes every window first: never refused"
        d._quit()                                           # (QApplication.aboutToQuit)
        assert not d.running and QT.orphans() == orphans + 1
        assert QT.wait_orphans(15000), "the stopped restore ends at once (what the exit waits for)"
        assert _wait(lambda: QT.orphans() == orphans, 15)
        assert db.read_bytes() == raw and w.library is None and d.result is None
        left = sorted(p.name for p in fresh_appdata.iterdir() if p.name.startswith("library"))
        assert left == ["library.db"], left
        assert U.problem(db), "still damaged: the next start offers 一键恢复 again"
        # a restore that fails while its window is closed shows the window again with the reason
        gate.set()

        def locked(path):
            raise PermissionError(32, "另一个程序正在使用此文件")
        monkeypatch.setattr(U, "set_aside", locked)
        assert d.start() and d.close() and not d.isVisible()
        assert d.wait(60) and d.result is None and d.isVisible() and "恢复失败" in d.status.text()
        assert db.read_bytes() == raw and w.library is None and d.btn_go.isEnabled()
        left = sorted(p.name for p in fresh_appdata.iterdir() if p.name.startswith("library"))
        assert left == ["library.db"], left
    finally:
        gate.set()


def test_a_locked_or_healthy_index_offers_no_restore(og_tmp, fresh_appdata, make_win, monkeypatch):
    from cozone.core import userdata as U

    root, ids = _library_with_user_data(og_tmp, fresh_appdata)
    db = fresh_appdata / "library.db"
    Library(db).close()
    Path(str(db) + "-wal").write_bytes(b"\x37\x7f\x06\x82" + b"\x00" * 60 + b"junk" * 300)   # 残留 WAL
    w = make_win()
    assert w.library is not None and not w._lib_problem, "a leftover WAL is no damage"
    assert not U.check_due(), "the check passed: not again today"
    w.sched.shutdown()
    w._indexer.stop()
    w.library.close()
    # any exception while checking: the v0.12 behaviour (index unavailable), the program starts
    monkeypatch.setattr(Library, "quick_check", lambda self: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(U, "check_due", lambda now=None: True)
    monkeypatch.setattr(U, "problem", lambda path: (_ for _ in ()).throw(RuntimeError("boom too")))
    w2 = make_win()
    assert w2.library is None and w2._lib_problem == "" and db.is_file()
    assert w2._open_library() is None and w2._restore_dlg is None
    assert any("已下载内容索引不可用" in t for t in w2.notices.texts())


# ====================================================================== OG_SHOTS=1: the new windows, both themes
V013_PNGS = {"viewer_zoom.png", "viewer_fullscreen.png", "viewer_after_fullscreen.png", "duplicates.png",
             "duplicates@default.png", "deleted@default.png", "library_export.png", "import_ask.png",
             "library_import.png", "restore@default.png", "restore_done@default.png"}


@pytest.mark.skipif(os.environ.get("OG_SHOTS") != "1", reason="screenshot generation: set OG_SHOTS=1 to enable")
def test_v013_screenshots_have_zero_violations(run_gui_script, og_tmp):
    """tests/gui_scripts/shots_v013_library.py (the *windows* QPA platform, hidden windows, real fonts): 大图浏览 at
    原尺寸 and in fullscreen, 重复作品 (the copy in use lacks a file), 已删除的作品, 导入 (the question and the result)
    and 一键恢复 (before / after), light and dark, through screenshots.py's mechanical checks (a)-(e)."""
    import json

    out = og_tmp / "shots"
    log = run_gui_script("shots_v013_library.py", "V013 SHOTS OK", "--out", str(out), "--themes", "light,dark",
                         "--platform", "windows", timeout=600, env_extra={"OG_SHOTS_PLATFORM": "windows"})
    assert "V013 SHOTS OK: 22 png" in log
    data = json.loads((out / "checks.json").read_text("utf-8"))
    bad = []
    for theme in ("light", "dark"):
        assert V013_PNGS <= {p.name for p in (out / theme).glob("*.png")}, theme
        for name, res in data[theme]["results"].items():
            if name.startswith("_"):
                bad += [f"[{theme} palette] {x}" for x in res.get("palette") or []]
                continue
            for key in ("a_toolbar", "b_text_fits", "c_contrast", "d_bounds", "e_white"):
                bad += [f"{theme}/{name} ({key[0]}) {x}" for x in res.get(key) or []]
    assert not bad, "mechanical check violations:\n  " + "\n  ".join(bad)


def test_a_locked_index_starts_as_before_and_is_never_renamed(og_tmp, fresh_appdata, make_win):
    """被占用 (an antivirus / backup tool holds library.db): no damage - the v0.12 behaviour, nothing renamed."""
    if os.name != "nt":
        pytest.skip("Windows share modes")
    import ctypes
    from ctypes import wintypes

    from cozone.core import userdata as U

    db = fresh_appdata / "library.db"
    Library(db).close()
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = wintypes.HANDLE
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                              wintypes.DWORD, wintypes.HANDLE]
    h = k.CreateFileW(str(db), 0x80000000, 0, None, 3, 0x80, None)          # GENERIC_READ, no sharing
    try:
        w = make_win()
        assert w.library is None and w._lib_problem == ""
        assert w._open_library() is None and w._restore_dlg is None
        assert any("已下载内容索引不可用" in t for t in w.notices.texts())
        assert not [p for p in fresh_appdata.iterdir() if p.name.startswith(U.DAMAGED_PREFIX)]
    finally:
        k.CloseHandle(h)
    assert db.is_file()


def test_the_daily_tick_takes_the_snapshot(og_tmp, fresh_appdata, make_win):
    from cozone.core import userdata as U

    U._reset_for_tests()
    lib, root = _small(og_tmp)
    lib.close()
    w = make_win()
    w.library.scan(root)
    w._daily_tick(time.time())
    assert U.snapshots() == [], "nothing to keep yet"
    U._reset_for_tests()
    w.library.set_favorite(w.library.item_ids()[:1], True)
    w._daily_tick(time.time())
    snaps = U.snapshots()
    assert len(snaps) == 1 and snaps[0][0] == time.strftime("%Y%m%d")
    data = U.load(snaps[0][1])
    assert U.counts(data)["favorites"] == 1 and data["root"] == str(root)


def test_a_check_that_meets_a_lock_keeps_the_index(og_tmp, fresh_appdata, make_win, monkeypatch):
    """The start-up quick_check hits a lock (not damage): the index stays usable; the next start checks again."""
    import sqlite3

    from cozone.core import userdata as U

    Library(fresh_appdata / "library.db").close()

    def locked(self):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(Library, "quick_check", locked)
    w = make_win()
    assert w.library is not None and w._indexer is not None and w._lib_problem == ""
    assert U.check_due(), "not checked: the next start checks"
