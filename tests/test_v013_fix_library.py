"""v0.13 final review, 已下载内容 (library-1 … library-9, ux_docs-5, ux_docs-8 d) - offscreen Qt, temporary APPDATA,
no network.

* library-1: 「重复作品」's clean-up hands the ★ / 标签 / 「新」 / earlier 下载时间 of the copies that go to the copy
  each group keeps (a changed download folder, a renamed author).
* library-2: 一键恢复 rebuilds the posts of an earlier download folder too (the snapshot's absolute folders).
* library-3: 一键恢复 with the download folder missing (a drive not connected) changes nothing and says why; with no
  file at all while the snapshot has posts it asks first (「仍然恢复」).
* library-4: a copy whose files are no longer on disk is never kept by default over the one that has them, and a kept
  copy that lost a file before the click leaves its group alone.
* library-5: a quiet refresh with more than 5000 rows loaded keeps the grid's place and the selection.
* library-6: importing what is there already says so and changes no 下载时间.
* library-7: 原尺寸 of a picture beyond Qt's allocation limit goes back to fit and says why.
* library-8: a daily snapshot that fails is tried again an hour later, not every minute.
* library-9: a -wal that cannot be set aside stops 一键恢复 before anything changed.
* ux_docs-5: a group whose kept copy lacks files moves nothing until the user picked the copy to keep.
* ux_docs-8 d: a failed 一键恢复 names the file and the reason, not the exception with escaped paths.

v0.13 regression check:

* r_lib-1: 一键恢复 also scans an earlier 下载目录 that holds the current one, and the snapshot's own root (the day
  下载目录 changed).
* r_lib-2: an earlier 下载目录 is scanned through its platform folders only (a drive root's own photos, $RECYCLE.BIN),
  nested ones each with their own root.
* r_cross-1: an author folder named like a platform is no earlier 下载目录.
* r_lib-3: the click checks the kept copy's files the window found on disk (one deleted before it opened is no
  reason to leave the group alone).
* r_lib-4 / r_cross-2: opening 重复作品 lists only folders holding many of its paths (a stat per path otherwise).
* r_lib-5: after a missing drive the button says 「一键恢复」 again and an empty folder is asked about again.

v0.13 light check:

* l_lib_gate-1: 「仍然恢复」 is the answer for the folder it was asked about: another one picked in 设置 since (empty
  too) is asked about again, and so is the same one after the folder went missing while the restore started.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import time
from pathlib import Path

import pytest
from PySide6.QtGui import QColor, QImage, QImageReader
from PySide6.QtWidgets import QApplication

from cozone.core import settings
from cozone.core import userdata as U
from cozone.core.library import Library
from cozone.gui import library_dialog as LD
from cozone.gui.library_dialog import LibraryDialog
import test_v013_library as L13
from tests import qt_helpers
from test_v013_library import W, WD, _cell_h, _middle, _settled, _wait, add_newer_post, build_index, dup_world

fake_bin = L13.fake_bin                     # (the fixture of test_v013_library)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def _fresh_day():
    U._reset_for_tests()
    yield
    U._reset_for_tests()


def _dialog(lib: Library, root: Path, owners=None) -> LibraryDialog:
    dlg = LibraryDialog(lib, lambda: str(root), owners=owners)
    dlg.show()
    assert dlg.wait_idle(10)
    return dlg


def _decorate(lib: Library, ids: list[int], tag: str = "收藏夹A") -> None:
    lib.set_favorite(ids, True)
    lib.add_tags(ids, tag)
    lib.mark_new(ids, src="douyin:profile:MS4wLjABAAAAtest")
    with lib._wlock:
        lib._conn().execute(f"UPDATE items SET added_at = 1000 + id WHERE id IN ({','.join('?' * len(ids))})", ids)
        lib._conn().commit()
    lib.revision += 1


def _user(lib: Library, folder: Path) -> list[tuple]:
    c = lib._conn()
    return [(r["work_id"], r["favorite"], r["is_new"], r["new_src"], r["added_at"], tuple(lib.tags_of(r["id"])))
            for r in c.execute("SELECT * FROM items WHERE folder = ? ORDER BY work_id", (str(folder),))]


# ====================================================================== library-1
def test_a_changed_download_folder_keeps_every_star_through_the_duplicates_clean_up(og_tmp, fresh_appdata, fake_bin):
    """5 works starred, tagged and 「新」 in old_dl; 下载目录 changed to new_dl, everything downloaded again there;
    重复作品 with the default choice keeps the new_dl copies - and they take over the ★, the tags, 「新」 with its
    source and the earlier 下载时间 of the copies that go to the recycle bin."""
    old_root, new_root = og_tmp / "old_dl", og_tmp / "new_dl"
    for root in (old_root, new_root):
        a = root / "douyin" / "作者A"
        a.mkdir(parents=True)
        for k in range(5):
            (a / f"2025010{k + 1}_74000000000000{k:05d}_1.jpg").write_bytes(b"x" * 10)
    lib = Library(og_tmp / "two.db")
    lib.scan(old_root)
    old_ids = lib.item_ids()
    _decorate(lib, old_ids)
    lib.scan(new_root)
    dlg = _dialog(lib, new_root)
    try:
        d = dlg.open_duplicates()
        assert len(d.groups) == 5 and all(d.groups[g][d.keep[g]]["folder"].startswith(str(new_root)) for g in range(5))
        assert dlg.delete_duplicates(d.extra_ids(), confirm=False) and dlg.wait_op(20) and dlg.wait_idle(10)
        assert len(fake_bin) == 5 and lib.count() == 5
        kept = _user(lib, new_root / "douyin" / "作者A")
        assert [k[1:4] for k in kept] == [(1, 1, "douyin:profile:MS4wLjABAAAAtest")] * 5
        assert [k[5] for k in kept] == [("收藏夹A",)] * 5 and lib.all_tags() == [("收藏夹A", 5)]
        assert sorted(k[4] for k in kept) == sorted(1000.0 + i for i in old_ids), "the earlier 下载时间"
    finally:
        dlg.close()
        lib.close()


def test_a_renamed_authors_stars_go_to_the_copy_in_use(og_tmp, fresh_appdata, fake_bin):
    """The ★ is on the old copy (作者A_旧, v0.11's), the copy in use (作者A) is kept: it gets the ★ and the tag."""
    root, a, old = dup_world(og_tmp)
    lib = Library(og_tmp / "dup.db")
    lib.scan(root)
    wid = next(r["id"] for r in lib.search(limit=50) if r["work_id"] == W and r["folder"] == str(old))
    lib.set_favorite([wid], True)
    lib.add_tags([wid], "旅行")
    dlg = _dialog(lib, root)
    try:
        d = dlg.open_duplicates()
        assert os.path.basename(d.groups[0][d.keep[0]]["folder"]) == "作者A" and d.checked == [True]
        assert d.extra_pairs() == [(wid, int(d.groups[0][d.keep[0]]["id"]))]
        assert dlg.delete_duplicates(d.extra_ids(), confirm=False) and dlg.wait_op(20) and dlg.wait_idle(10)
        [kept] = [r for r in lib.search(limit=50) if r["work_id"] == W]
        assert kept["folder"] == str(a) and kept["favorite"] == 1 and lib.tags_of(kept["id"]) == ["旅行"]
    finally:
        dlg.close()
        lib.close()


def test_the_hand_over_only_adds(og_tmp, fresh_appdata):
    root, a, old = dup_world(og_tmp)
    lib = Library(og_tmp / "h.db")
    lib.scan(root)
    ids = {r["folder"]: r["id"] for r in lib.search(limit=50) if r["work_id"] == W}
    lib.add_tags([ids[str(a)]], "已有")
    assert lib.hand_over([(ids[str(old)], ids[str(a)])]) == 0, "nothing to give: nothing taken away either"
    assert lib.tags_of(ids[str(a)]) == ["已有"] and lib.hand_over([]) == 0
    lib.close()


# ====================================================================== library-2 / library-3 / library-9
def _tree(root: Path, folder: str, wid: str) -> Path:
    d = root / "douyin" / folder
    d.mkdir(parents=True)
    (d / f"20240101_{wid}_1.jpg").write_bytes(b"x" * 100)
    return d


def _snapshot_then_damage(og_tmp: Path, roots) -> Path:
    good = Library(og_tmp / "good.db")
    for r in roots:
        good.scan(r)
    ids = {r["work_id"]: r["id"] for r in good.search(limit=50)}
    good.set_favorite(list(ids.values()), True)
    if "2222222222" in ids:
        good.add_tags([ids["2222222222"]], "旧目录")
    assert U.snapshot(good, now=time.mktime((2026, 11, 1, 9, 0, 0, 0, 0, -1)), root=str(roots[-1])) is not None
    good.close()
    path = settings.app_dir() / "library.db"
    path.write_bytes(b"this is not a database at all " * 200)
    return path


def test_a_restore_rebuilds_the_posts_of_an_earlier_download_folder_too(og_tmp, fresh_appdata):
    old_dl, new_dl = og_tmp / "old_dl", og_tmp / "new_dl"
    _tree(old_dl, "作者旧", "2222222222")
    _tree(new_dl, "作者新", "3333333333")
    gone = og_tmp / "gone_dl"
    _tree(gone, "作者无", "4444444444")
    path = _snapshot_then_damage(og_tmp, [gone, old_dl, new_dl])
    shutil.rmtree(gone)                                         # (an earlier folder that is not there any more)
    res = U.restore_library(path, str(new_dl), lambda p: Library(p))
    lib = res["lib"]
    try:
        got = {r["work_id"]: r for r in lib.search(limit=50)}
        assert set(got) == {"2222222222", "3333333333"} and all(r["favorite"] for r in got.values())
        assert lib.tags_of(got["2222222222"]["id"]) == ["旧目录"]
        assert res["extra"] == [str(old_dl)] and res["applied"]["missed"] == 1
        assert res["text"] == ("从 2026-11-01 的快照接回了 2 个作品的收藏 / 标签 / 新（1 个作品在资料库里没有找到）"
                               + U.EARLIER_ROOTS.format(roots=str(old_dl)))
        assert not any((old_dl / "douyin" / "作者旧").glob(".*")), "nothing written into the earlier folder"
    finally:
        lib.close()


def _untouched(path: Path, raw: bytes) -> None:
    assert path.read_bytes() == raw
    left = sorted(p.name for p in path.parent.iterdir() if p.name.startswith("library"))
    assert left == ["library.db"], left


def test_a_restore_without_the_download_folder_changes_nothing(og_tmp, fresh_appdata):
    drive = og_tmp / "E_drive"
    _tree(drive, "作者", "5555555555")
    path = _snapshot_then_damage(og_tmp, [drive])
    raw = path.read_bytes()
    drive.rename(og_tmp / "E_drive_unplugged")
    with pytest.raises(U.RestoreRefused):
        U.restore_library(path, str(drive), lambda p: Library(p))
    _untouched(path, raw)
    adopted = []
    d = LD.RestoreDialog(path, lambda: str(drive), "file is not a database", Library, adopted.append)
    try:
        assert d.start() is False and not d.running
        assert d.status.text() == f"下载目录不存在：{drive}，连接外接硬盘或网络盘后再点「恢复索引」"
        assert d.btn_go.isEnabled() and d.result is None and adopted == []
        _untouched(path, raw)
        (og_tmp / "E_drive_unplugged").rename(drive)            # (connected again: the next click restores)
        assert d.start() and d.wait(60) and d.result is not None and adopted
        assert adopted[0].count(favorite=True) == 1
    finally:
        for lib in adopted:
            lib.close()
        d.close()


def test_a_download_folder_without_any_file_asks_before_it_restores(og_tmp, fresh_appdata):
    full = og_tmp / "dl"
    _tree(full, "作者", "6666666666")
    path = _snapshot_then_damage(og_tmp, [full])
    raw = path.read_bytes()
    empty = og_tmp / "empty_dl"
    empty.mkdir()
    with pytest.raises(U.RestoreEmpty):
        U.restore_library(path, str(empty), lambda p: Library(p))
    _untouched(path, raw)
    adopted = []
    d = LD.RestoreDialog(path, lambda: str(empty), "file is not a database", Library, adopted.append)
    try:
        assert d.start() and d.wait(60) and d.result is None and adopted == []
        assert d.status.text() == U.NO_FILES.format(root=str(empty)) and d.btn_go.text() == LD.RESTORE_ANYWAY
        _untouched(path, raw)
        assert d.start() and d.wait(60) and d.result is not None and adopted, "「仍然恢复」"
        # (v0.13 regression check r_lib-1: the snapshot was taken while 下载目录 was ``full`` - that earlier folder is
        # scanned too, its post keeps its ★)
        assert adopted[0].count() == 1 and adopted[0].count(favorite=True) == 1 and d.result["extra"] == [str(full)]
    finally:
        for lib in adopted:
            lib.close()
        d.close()


def test_a_wal_that_cannot_be_set_aside_stops_the_restore_before_anything_changed(og_tmp, fresh_appdata, monkeypatch):
    """A hot -wal next to the damaged library.db that another program holds: SQLite would read it into the new index
    (it applies any valid -wal beside a database).  Nothing changes - library.db and its -wal stay, byte for byte - and
    a later restore works."""
    dl = og_tmp / "dl"
    _tree(dl, "现在", "7100000000")
    work = og_tmp / "work"
    work.mkdir()
    a = Library(work / "library.db")
    c = a._conn()
    c.execute("PRAGMA wal_autocheckpoint = 0")
    for i in range(300):
        c.execute("INSERT INTO items(platform, author, work_id, date, folder, added_at) VALUES (?,?,?,?,?,?)",
                  ("x", "old", f"OLD{i:05d}", "20240101", r"D:\old\x\old", 1.0))
    c.commit()
    path = settings.app_dir() / "library.db"
    shutil.copyfile(work / "library.db", path)                 # (what a crash leaves: the index and its hot -wal)
    shutil.copyfile(str(work / "library.db") + "-wal", str(path) + "-wal")
    a.close()
    raw, wal = path.read_bytes(), Path(str(path) + "-wal").read_bytes()
    real = os.rename

    def rename(src, dst, *args, **kw):
        if str(src).endswith("-wal"):
            raise PermissionError(13, "另一个程序正在使用此文件，进程无法访问。", str(src), None, 32)
        return real(src, dst, *args, **kw)
    monkeypatch.setattr(U.os, "rename", rename)
    with pytest.raises(OSError):
        U.set_aside(path)
    with pytest.raises(OSError):
        U.restore_library(path, str(dl), lambda p: Library(p))
    assert path.read_bytes() == raw and Path(str(path) + "-wal").read_bytes() == wal
    assert sorted(p.name for p in path.parent.iterdir() if p.name.startswith("library")) == [
        "library.db", "library.db-wal"]
    monkeypatch.setattr(U.os, "rename", real)
    res = U.restore_library(path, str(dl), lambda p: Library(p))
    lib = res["lib"]
    try:
        assert lib.count() == 1 and not lib._conn().execute(
            "SELECT 1 FROM items WHERE work_id LIKE 'OLD%'").fetchone(), "nothing of the old -wal in the new index"
        assert Path(res["moved"] + "-wal").read_bytes() == wal, "the -wal went with its index"
    finally:
        lib.close()


def test_a_failed_restore_names_the_file_and_the_reason(og_tmp, fresh_appdata, monkeypatch):
    """(ux_docs-8 d) 「没能恢复（library.db 被别的程序占用（WinError 32））…」 - not the exception with its escaped
    paths."""
    dl = og_tmp / "dl"
    _tree(dl, "作者", "8888888888")
    path = _snapshot_then_damage(og_tmp, [dl])

    def held(p):
        raise PermissionError(13, "另一个程序正在使用此文件，进程无法访问。", str(p), 32, str(p) + ".x")
    monkeypatch.setattr(U, "set_aside", held)
    d = LD.RestoreDialog(path, lambda: str(dl), "file is not a database", Library, lambda lib: lib.close())
    try:
        assert d.start() and d.wait(60) and d.result is None
        assert d.error == "library.db 被别的程序占用（WinError 32）" and "\\\\" not in d.status.text()
        assert d.status.text().startswith("恢复失败（library.db 被别的程序占用（WinError 32）），数据未更改")
    finally:
        d.close()
    assert U.os_error_text(FileNotFoundError(2, "系统找不到指定的文件。", "C:\\x\\library.db")) == \
        "无法改名：library.db（系统找不到指定的文件。）"


# ====================================================================== library-4 / ux_docs-5
def _delete_w(folder: Path) -> None:
    for p in folder.glob(f"{WD}_{W}_*.jpg"):
        p.unlink()                                              # (deleted in Explorer: no 重建索引 since)


def test_a_copy_in_use_whose_files_are_gone_is_never_kept_over_the_real_one(og_tmp, fresh_appdata, fake_bin):
    root, a, old = dup_world(og_tmp)
    lib = Library(og_tmp / "s.db")
    lib.scan(root)
    _delete_w(a)
    dlg = _dialog(lib, root)
    try:
        d = dlg.open_duplicates()
        assert d.checked == [False] and d.missing == [3] and d.extra_ids() == []
        copy = d.groups[0][d.keep[0]]
        assert copy["folder"] == str(a) and copy["n_files"] == 0 and copy["gone"] == 3
        d.set_checked(0, True)
        assert d.extra_ids() == [], "ticked, but nobody picked the copy to keep yet"
        assert len(list(old.glob(f"*_{W}_*.jpg"))) == 3 and fake_bin == []
    finally:
        dlg.close()
        lib.close()


def test_a_stale_newest_copy_without_owners_is_not_the_one_kept(og_tmp, fresh_appdata, fake_bin):
    root, a, old = dup_world(og_tmp, account=False, newer=0)
    lib = Library(og_tmp / "s2.db")
    lib.scan(root)
    with lib._wlock:                                            # (作者A: the newer download - v0.11's rule keeps it)
        lib._conn().execute("UPDATE items SET added_at = added_at + 3600 WHERE folder = ?", (str(a),))
        lib._conn().commit()
    lib.revision += 1
    _delete_w(a)                                                # (... and its files gone)
    dlg = _dialog(lib, root, owners=lambda platform, folder: ([], None))
    try:
        d = dlg.open_duplicates()
        assert os.path.basename(d.groups[0][d.keep[0]]["folder"]) == "作者A_旧" and d.checked == [True]
        assert dlg.delete_duplicates(d.extra_ids(), confirm=False) and dlg.wait_op(20) and dlg.wait_idle(10)
        assert len(list(old.glob(f"*_{W}_*.jpg"))) == 3, "the only copy on disk stays"
        assert not [p for p in fake_bin if os.path.dirname(p) == str(old)]
    finally:
        dlg.close()
        lib.close()


def test_a_kept_copy_that_lost_a_file_before_the_click_leaves_its_group_alone(og_tmp, fresh_appdata, fake_bin):
    root, a, old = dup_world(og_tmp)
    lib = Library(og_tmp / "s3.db")
    lib.scan(root)
    dlg = _dialog(lib, root)
    try:
        d = dlg.open_duplicates()
        assert os.path.basename(d.groups[0][d.keep[0]]["folder"]) == "作者A" and d.checked == [True]
        _delete_w(a)                                            # (meanwhile, in Explorer)
        assert dlg.delete_duplicates(d.extra_ids(), confirm=False) and dlg.wait_op(20)
        assert fake_bin == [] and len(list(old.glob(f"*_{W}_*.jpg"))) == 3
        assert LD.KEPT_LOST.format(n=1) in dlg.hint.text()
    finally:
        dlg.close()
        lib.close()


def test_a_group_whose_kept_copy_lacks_files_waits_for_the_users_pick(og_tmp, fresh_appdata, fake_bin):
    """(ux_docs-5) The copy in use lacks a file of the older copy: 「请先选保留哪份」 on every copy, and ticking the
    group alone moves nothing; once the user picked the older copy, ticking moves the copy in use only."""
    root, a, old = dup_world(og_tmp, in_use_files=(1, 2), old_files=(1, 2, 3))
    lib = Library(og_tmp / "s4.db")
    lib.scan(root)
    dlg = _dialog(lib, root)
    try:
        d = dlg.open_duplicates()
        top = d.tree.topLevelItem(0)
        assert [top.child(k).text(4) for k in range(top.childCount())] == [LD.PICK_FIRST] * 2
        d.set_checked(0, True)
        assert d.extra_ids() == [] and not d.btn_trash.isEnabled()
        assert LD.PICK_FIRST_SUMMARY.format(n=1) in d.summary.text()
        k_old = next(k for k, c in enumerate(d.groups[0]) if c["folder"] == str(old))
        assert d.set_keep(0, k_old)
        assert {top.child(k).text(4) for k in range(top.childCount())} == {"保留", "移到回收站"}
        assert dlg.delete_duplicates(d.extra_ids(), confirm=False) and dlg.wait_op(20)
        assert sorted(os.path.dirname(p) for p in fake_bin) == [str(a)] * 2
        assert len(list(old.glob(f"*_{W}_*.jpg"))) == 3
    finally:
        dlg.close()
        lib.close()


def test_the_default_copy_of_a_waiting_group_can_be_confirmed(og_tmp, fresh_appdata):
    root, a, old = dup_world(og_tmp, in_use_files=(1, 2), old_files=(1, 2, 3))
    lib = Library(og_tmp / "s5.db")
    lib.scan(root)
    dlg = _dialog(lib, root)
    try:
        d = dlg.open_duplicates()
        k = d.keep[0]
        assert d.set_keep(0, k) and not d.set_keep(0, k), "the copy in use, picked as it is"
        d.set_checked(0, True)
        assert d.extra_ids() == [int(c["id"]) for j, c in enumerate(d.groups[0]) if j != k]
    finally:
        dlg.close()
        lib.close()


# ====================================================================== library-5
def test_a_quiet_refresh_beyond_5000_loaded_rows_keeps_the_place_and_the_selection(og_tmp, fresh_appdata):
    root = og_tmp / "dl"
    lib = build_index(og_tmp / "g.db", root, n=6000)
    dlg = LibraryDialog(lib, lambda: str(root))
    dlg.resize(1020, 620)
    dlg.set_view(LD.VIEW_GRID, persist=False)
    dlg.show()
    try:
        _settled(dlg)
        while len(dlg.rows) < 5400:
            dlg.load_more()
            _settled(dlg, 60)
        sb = dlg.grid.verticalScrollBar()
        sb.setValue(int(sb.maximum() * 0.95))
        _wait(lambda: False, 0.3)
        row0, id0, top0 = _middle(dlg)
        dlg._select_rows([row0])
        for k in range(2):                                      # (two polls of a running batch)
            add_newer_post(lib, root, wid=f"99999999{k}")
            dlg._keep_at = 0.0
            dlg._poll_changes()
            _settled(dlg, 60)
        assert len(dlg.rows) == 5400 and dlg.rows[0]["work_id"] == "999999991", "every loaded row read again"
        k = next(i for i, r in enumerate(dlg.rows) if r["id"] == id0)
        rect = dlg.grid.visualRect(dlg.grid.model().index(k, 0))
        assert rect.isValid() and abs(rect.top() - top0) <= _cell_h(dlg), "the grid stays where it was"
        assert [r["id"] for r in dlg.selected()] == [id0], "the selection stays"
        n = len(dlg.rows)
        add_newer_post(lib, root, wid="999999992")
        dlg._poll_changes()                                     # (a long list: not again within KEEP_SLOW_S)
        assert not dlg.busy and len(dlg.rows) == n
    finally:
        dlg.shutdown()
        dlg.deleteLater()
        lib.close()


# ====================================================================== library-6
def test_importing_what_is_there_already_brings_nothing_back(og_tmp, fresh_appdata):
    dl = og_tmp / "dl"
    folder = dl / "douyin" / "作者"
    folder.mkdir(parents=True)
    lib = Library(og_tmp / "i.db")
    for k in range(40):
        p = folder / f"2024{k // 28 + 1:02d}{k % 28 + 1:02d}_{7000 + k}_1.jpg"
        p.write_bytes(b"x")
        lib.add_file(p, root=dl)                                # (one by one: each its own time.time() stamp)
    lib.set_favorite(lib.item_ids(), True)
    before = {r["id"]: r["added_at"] for r in lib._conn().execute("SELECT id, added_at FROM items")}
    out = og_tmp / "export.json"
    U.export(lib, out, root=str(dl))
    res = U.import_file(lib, out)
    assert res == {"entries": 40, "matched": 40, "posts": 0, "missed": 0}
    assert U.summary(res, "「export.json」") == "「export.json」里的 40 个作品的收藏 / 标签 / 新都已在资料库里"
    assert {r["id"]: r["added_at"] for r in lib._conn().execute("SELECT id, added_at FROM items")} == before
    with lib._wlock:                                            # (an index rebuilt hours later: the earlier time back)
        lib._conn().execute("UPDATE items SET added_at = added_at + 3 * 3600")
        lib._conn().commit()
    lib.revision += 1
    U.import_file(lib, out)
    after = {r["id"]: r["added_at"] for r in lib._conn().execute("SELECT id, added_at FROM items")}
    assert all(abs(after[i] - before[i]) <= 0.05 for i in before)
    lib.close()


# ====================================================================== library-7
def test_a_picture_beyond_the_allocation_limit_goes_back_to_fit_and_says_why(og_tmp, fresh_appdata):
    from cozone.gui import viewer as V

    folder = og_tmp / "dl" / "weibo" / "大图"
    folder.mkdir(parents=True)
    big = folder / "20240105_4999999999999999_1.jpg"
    img = QImage(3000, 2400, QImage.Format_RGB32)
    img.fill(QColor("#336699"))
    assert img.save(str(big), "JPG", 60)
    del img
    lib = Library(og_tmp / "v.db")
    lib.scan(og_tmp / "dl")
    old = QImageReader.allocationLimit()
    QImageReader.setAllocationLimit(16)                         # (28 MB as RGB32: beyond it; the fitted one is not)
    dlg = LibraryDialog(lib, lambda: str(og_tmp / "dl"))
    dlg.show()
    try:
        assert dlg.wait_idle(10)
        v = dlg.open_viewer(0)
        v.resize(1000, 700)
        assert v.decoder.wait_idle(30)
        QApplication.processEvents()
        assert v.zoom_to(1.0) and v.zoomed
        assert _wait(lambda: v._full_worker is None and not v.zoomed, 30)
        assert v.full_image is None and V.ZOOM_TOO_BIG in v.status.text()
        v.close()
    finally:
        QImageReader.setAllocationLimit(old)
        dlg.close()
        lib.close()


# ====================================================================== library-8
@pytest.mark.parametrize("how", ["index", "disk"])
def test_a_failed_daily_snapshot_is_tried_again_an_hour_later(og_tmp, fresh_appdata, monkeypatch, how):
    lib = Library(og_tmp / "d.db")
    calls = []
    if how == "index":
        def broken():
            calls.append(1)
            raise sqlite3.DatabaseError("database disk image is malformed")
        monkeypatch.setattr(lib, "user_data", broken)
    else:
        (settings.app_dir() / U.SNAP_DIR).write_text("a file where the folder should be", "utf-8")
        real = U.collect
        monkeypatch.setattr(U, "collect", lambda *a, **k: calls.append(1) or dict(real(*a, **k), posts=[{"p": "x"}]))
    t0 = time.mktime((2026, 11, 5, 8, 0, 0, 0, 0, -1))
    for m in range(10):
        assert U.daily(lib, now=t0 + m * 60) is None
    assert len(calls) == 1, "not on every tick"
    U.daily(lib, now=t0 + U.RETRY_S + 1)
    assert len(calls) == 2, "an hour later"
    U.daily(lib, now=time.mktime((2026, 11, 6, 0, 1, 0, 0, 0, -1)))
    assert len(calls) == 3, "the next day at once"
    lib.close()


# ============================================================ v0.13 regression check (r_lib-1 … r_lib-5, r_cross-1/2)
T_SNAP = time.mktime((2026, 11, 1, 9, 0, 0, 0, 0, -1))


def _jpg(p: Path) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\xff\xd8\xff" + b"x" * 50)
    return p


def _star_then_damage(og_tmp: Path, files_roots, snap_root: Path, tag: str = "收藏夹") -> Path:
    """The files indexed as they were downloaded (each under its 下载目录 of then), every post ★ and tagged, the
    day's snapshot taken with ``snap_root`` as the 下载目录, then library.db damaged."""
    good = Library(og_tmp / "good.db")
    for f, r in files_roots:
        good.add_file(f, root=r)
    ids = [x["id"] for x in good.search(limit=200)]
    good.set_favorite(ids, True)
    good.add_tags(ids, tag)
    assert U.snapshot(good, now=T_SNAP, root=str(snap_root)) is not None
    good.close()
    path = settings.app_dir() / "library.db"
    path.write_bytes(b"this is not a database at all " * 200)
    return path


def _restored(path: Path, root: Path):
    res = U.restore_library(path, str(root), lambda p: Library(p))
    lib = res["lib"]
    try:
        got = sorted((r["platform"], r["work_id"], int(r["favorite"]), tuple(lib.tags_of(r["id"])))
                     for r in lib.search(limit=200))
        return res, got, lib.platforms(), lib.duplicate_groups()
    finally:
        lib.close()


def test_a_restore_scans_an_earlier_download_folder_that_holds_the_current_one(og_tmp, fresh_appdata):
    """(r_lib-1 A) 下载目录 was E:\\ and is E:\\OmniGrab now: E:\\'s platform folders are scanned too (its walk never
    enters E:\\OmniGrab again) - both posts come back with ★ and tag, each under its platform."""
    e = og_tmp / "E_drive"
    cur = e / "OmniGrab"
    a = _jpg(e / "douyin" / "作者旧" / "20240101_2222222222_1.jpg")
    b = _jpg(cur / "x" / "作者新" / "20240101_3333333333_1.jpg")
    path = _star_then_damage(og_tmp, [(a, e), (b, cur)], cur)
    res, got, plats, _dups = _restored(path, cur)
    assert got == [("douyin", "2222222222", 1, ("收藏夹",)), ("x", "3333333333", 1, ("收藏夹",))], got
    assert res["extra"] == [str(e)] and res["applied"]["missed"] == 0 and plats == ["douyin", "x"]


def test_a_restore_the_day_the_download_folder_changed_scans_the_snapshots_own_folder(og_tmp, fresh_appdata):
    """(r_lib-1 B) The day's snapshot was taken while 下载目录 was old_dl (its folders relative to it), then 下载目录
    became new_dl: old_dl is scanned too, its post keeps ★ and tag; nothing is written there."""
    old, cur = og_tmp / "old_dl", og_tmp / "new_dl"
    a = _jpg(old / "douyin" / "作者旧" / "20240101_2222222222_1.jpg")
    path = _star_then_damage(og_tmp, [(a, old)], old)
    assert U.newest()[1]["posts"][0]["f"] == os.path.join("douyin", "作者旧"), "relative to the snapshot's root"
    _jpg(cur / "douyin" / "作者新" / "20240101_3333333333_1.jpg")
    res, got, _plats, _dups = _restored(path, cur)
    assert ("douyin", "2222222222", 1, ("收藏夹",)) in got and res["extra"] == [str(old)]
    assert not any((old / "douyin" / "作者旧").glob(".*")), "nothing written into the earlier folder"


def test_an_earlier_drive_root_is_scanned_through_its_platform_folders_only(og_tmp, fresh_appdata):
    """(r_lib-2) An earlier 下载目录 that was a drive root (E:\\, with the user's own photos and a $RECYCLE.BIN): only
    E:\\douyin etc. are scanned - no 'photos' / '$recycle.bin' posts, no 重复作品 offering the user's own photo."""
    e, cur = og_tmp / "E_drive", og_tmp / "C_dl"
    a = _jpg(e / "douyin" / "作者旧" / "20240101_7100000000000000001_1.jpg")
    b = _jpg(cur / "douyin" / "作者新" / "20240102_7100000000000000002_1.jpg")
    _jpg(e / "Photos" / "2019" / "20190101_123456.jpg")
    _jpg(e / "Photos" / "备份" / "20190101_123456.jpg")
    _jpg(e / "$RECYCLE.BIN" / "S-1-5-21-1-2-3-1001" / "$RXYZ123.jpg")
    path = _star_then_damage(og_tmp, [(a, e), (b, cur)], cur)
    res, got, plats, dups = _restored(path, cur)
    assert plats == ["douyin"] and dups == [] and [g[2] for g in got] == [1, 1], (got, plats)
    assert res["extra"] == [str(e)]


def test_nested_earlier_download_folders_keep_their_platforms(og_tmp, fresh_appdata):
    """(r_lib-2) Two earlier 下载目录 inside each other (E:\\, later E:\\OmniGrab_old - the inner one first in the
    snapshot): each is scanned with its own root - both posts keep their platform and ★."""
    e = og_tmp / "E_drive"
    inner, cur = e / "OmniGrab_old", og_tmp / "C_dl"
    a = _jpg(inner / "douyin" / "作者旧" / "20240101_7100000000000000001_1.jpg")
    w = _jpg(e / "weibo" / "某人" / "20230101_4800000000000001_1.jpg")
    b = _jpg(cur / "douyin" / "作者新" / "20240102_7100000000000000002_1.jpg")
    path = _star_then_damage(og_tmp, [(a, inner), (w, e), (b, cur)], cur)
    res, got, plats, _dups = _restored(path, cur)
    assert [(g[0], g[2]) for g in got] == [("douyin", 1), ("douyin", 1), ("weibo", 1)], got
    assert sorted(res["extra"]) == sorted([str(inner), str(e)])


def test_an_earlier_folder_inside_another_ones_platform_folder_keeps_its_own_root(og_tmp, fresh_appdata):
    """(r_lib-2) An earlier 下载目录 inside a platform folder of another earlier one (E:\\douyin\\old, scanned first,
    and E:\\): E:\\'s walk leaves it out - its X post stays an X post with its ★."""
    e = og_tmp / "E_drive"
    old, cur = e / "douyin" / "old", og_tmp / "C_dl"
    x = _jpg(old / "x" / "某人" / "20240101_1700000000000000001_1.jpg")
    w = _jpg(e / "weibo" / "某人" / "20230101_4800000000000001_1.jpg")
    b = _jpg(cur / "douyin" / "作者新" / "20240102_7100000000000000002_1.jpg")
    path = _star_then_damage(og_tmp, [(x, old), (w, e), (b, cur)], cur)
    assert U.earlier_roots(U.newest()[1], str(cur)) == [str(old), str(e)]
    _res, got, _plats, _dups = _restored(path, cur)
    assert [(g[0], g[2]) for g in got] == [("douyin", 1), ("weibo", 1), ("x", 1)], got


@pytest.mark.parametrize("case", ["all", "list_only"])
def test_an_author_named_like_a_platform_is_no_download_folder(og_tmp, fresh_appdata, case):
    """(r_cross-1) An earlier 下载目录 with B站 UP主 「X」 (a works video and one in 「我的合集」) and 「普通UP」 (one
    in 「合集_日常」) - or X's 合集 video alone: only old_dl is scanned again - every post stays a B站 post with its ★
    and tags."""
    old, cur = og_tmp / "old_dl", og_tmp / "new_dl"
    up, norm = old / "bilibili" / "X", old / "bilibili" / "普通UP"
    files = [_jpg(up / "我的合集" / "20240101_BV1xx411c7aa_1.jpg")]
    if case == "all":
        files += [_jpg(up / "20240102_BV1xx411c7bb_1.jpg"), _jpg(norm / "20240104_BV1xx411c7dd_1.jpg"),
                  _jpg(norm / "合集_日常" / "20240105_BV1xx411c7ee_1.jpg")]
    b = _jpg(cur / "bilibili" / "别人" / "20240103_BV1xx411c7cc_1.jpg")
    path = _star_then_damage(og_tmp, [(f, old) for f in files] + [(b, cur)], cur)
    assert U.earlier_roots(U.newest()[1], str(cur)) == [str(old)]
    res, got, plats, _dups = _restored(path, cur)
    assert plats == ["bilibili"] and len(got) == len(files) + 1, got
    assert all(g[2:] == (1, ("收藏夹",)) for g in got), got
    assert res["extra"] == [str(old)] and res["applied"]["missed"] == 0
    assert res["text"].endswith(U.EARLIER_ROOTS.format(roots=str(old)))


@pytest.mark.parametrize("case", ["x_alone", "tiktok", "own"])
def test_earlier_roots_of_authors_named_like_a_platform(og_tmp, case):
    """(r_cross-1) B站 UP主 「X」 whose 合集 is the only post on record; an 抖音 author 「TikTok」 with a 合集 folder;
    an UP主 「bilibili」 (his own platform's name) with a 合集 next to 普通UP: the earlier 下载目录 is old_dl, never
    a platform folder inside it."""
    old, cur = og_tmp / "old_dl", og_tmp / "new_dl"
    cur.mkdir()
    if case == "x_alone":
        posts = [{"p": "bilibili", "f": str(old / "bilibili" / "X" / "我的合集")}]
    elif case == "tiktok":
        posts = [{"p": "douyin", "f": str(old / "douyin" / "TikTok" / "合集A")},
                 {"p": "douyin", "f": str(old / "douyin" / "普通作者" / "日常合集")}]
    else:
        posts = [{"p": "bilibili", "f": str(old / "bilibili" / "bilibili" / "合集")},
                 {"p": "bilibili", "f": str(old / "bilibili" / "普通UP" / "合集_日常")}]
    for p in posts:
        Path(p["f"]).mkdir(parents=True)
    assert U.earlier_roots({"posts": posts}, str(cur)) == [str(old)]


def test_a_kept_copy_whose_file_was_deleted_before_the_window_opened_is_moved_over(og_tmp, fresh_appdata, fake_bin):
    """(r_lib-3) 作者A (in use) had W_1..3, 作者A_旧 W_1..2; W_3 of 作者A was deleted in Explorer before 重复作品 was
    opened: the window keeps 作者A (2 files on disk each) and the click moves 作者A_旧 - its ★ / 标签 go to 作者A
    (the click checks the files the window found, not the index's)."""
    root, a, old = dup_world(og_tmp, in_use_files=(1, 2, 3), old_files=(1, 2))
    lib = Library(og_tmp / "r3.db")
    lib.scan(root)
    olds = [r["id"] for r in lib.search(limit=50) if r["folder"] == str(old)]
    _decorate(lib, olds)
    (a / f"{WD}_{W}_3.jpg").unlink()
    dlg = _dialog(lib, root)
    try:
        d = dlg.open_duplicates()
        assert os.path.basename(d.groups[0][d.keep[0]]["folder"]) == "作者A" and d.checked == [True]
        assert dlg.delete_duplicates(d.extra_ids(), confirm=False) and dlg.wait_op(20) and dlg.wait_idle(10)
        assert sorted(os.path.dirname(p) for p in fake_bin) == [str(old)] * 2
        assert LD.KEPT_LOST.format(n=1) not in dlg.hint.text()
        kept = [u for u in _user(lib, a) if u[0] == W]
        assert kept and kept[0][1] == 1 and kept[0][5] == ("收藏夹A",), kept
    finally:
        dlg.close()
        lib.close()


def test_opening_duplicates_lists_only_the_folders_that_hold_many_of_its_paths(og_tmp, monkeypatch):
    """(r_lib-4 / r_cross-2) 50 groups, one duplicated post each in two 40-file author folders, and a renamed author
    whose 10 works are all duplicated: the 100 small folders are not listed (a stat per path), the renamed author's
    two folders once each; files gone are found either way."""
    groups = []
    for i in range(50):
        g = []
        for side in ("a", "b"):
            d = og_tmp / side / f"作者{i:02d}"
            for k in range(40):
                _jpg(d / f"20240101_{1000 + k}_1.jpg")
            g.append({"id": len(groups) * 2 + len(g), "paths": [str(d / "20240101_1000_1.jpg")], "n_files": 1})
        groups.append(g)
    for k in range(10):
        groups.append([{"id": 1000 + 2 * k + j, "n_files": 1,
                        "paths": [str(_jpg(og_tmp / side / "改名作者" / f"20240201_{2000 + k}_1.jpg"))]}
                       for j, side in enumerate(("a", "b"))])
    os.remove(og_tmp / "a" / "作者07" / "20240101_1000_1.jpg")
    os.remove(og_tmp / "b" / "改名作者" / "20240201_2003_1.jpg")
    calls: list[str] = []
    real = os.scandir
    monkeypatch.setattr(os, "scandir", lambda p: calls.append(str(p)) or real(p))
    LD._on_disk(groups)
    assert sorted(calls) == sorted([str(og_tmp / "a" / "改名作者"), str(og_tmp / "b" / "改名作者")]), calls
    assert (groups[7][0]["n_files"], groups[7][0]["gone"], groups[7][0]["present"]) == (0, 1, [])
    assert (groups[53][1]["n_files"], groups[53][1]["gone"]) == (0, 1)
    assert groups[8][0]["present"] == [str(og_tmp / "a" / "作者08" / "20240101_1000_1.jpg")]
    assert "gone" not in groups[52][1] and len(groups[52][1]["present"]) == 1


def test_a_restore_after_a_missing_drive_asks_about_an_empty_folder_again(og_tmp, fresh_appdata):
    """(r_lib-5) 「仍然恢复」 was offered for an empty folder; then the drive is missing: the button says 「一键恢复」
    again, and the folder connected next (still empty) is asked about again before anything changes."""
    full = og_tmp / "dl"
    _tree(full, "作者", "6666666666")
    path = _snapshot_then_damage(og_tmp, [full])
    raw = path.read_bytes()
    drive = og_tmp / "E_drive"
    adopted = []
    d = LD.RestoreDialog(path, lambda: str(drive), "file is not a database", Library, adopted.append)
    try:
        assert d.start() is False and d.btn_go.text() == LD.RESTORE_ACTION, "the drive is missing"
        drive.mkdir()
        assert d.start() and d.wait(60) and d.result is None
        assert d.status.text() == U.NO_FILES.format(root=str(drive)) and d.btn_go.text() == LD.RESTORE_ANYWAY
        drive.rename(og_tmp / "E_unplugged")
        assert d.start() is False and d.status.text().startswith("下载目录不存在：")
        assert d.btn_go.text() == LD.RESTORE_ACTION and d._allow_empty is False
        (og_tmp / "E_unplugged").rename(drive)
        assert d.start() and d.wait(60) and d.result is None and adopted == []
        assert d.status.text() == U.NO_FILES.format(root=str(drive)), "asked again"
        _untouched(path, raw)
        assert d.start() and d.wait(60) and d.result is not None and adopted, "the next click restores"
    finally:
        for lib in adopted:
            lib.close()
        d.close()


# ====================================================================== v0.13 light check (l_lib_gate-1)
def test_another_download_folder_picked_after_no_files_is_asked_about_again(og_tmp, fresh_appdata):
    """(l_lib_gate-1) 「仍然恢复」 was offered for the empty folder A; the user picks another folder B in 设置 (what
    NO_FILES asks to check), empty too: the click asks about B before anything changes (it restored an empty index at
    once); the next click restores - also when 设置 writes B another way (case, a trailing backslash)."""
    full = og_tmp / "dl"
    _tree(full, "作者", "6666666666")
    path = _snapshot_then_damage(og_tmp, [full])
    raw = path.read_bytes()
    a, b = og_tmp / "wrong_A", og_tmp / "wrong_B"
    a.mkdir()
    b.mkdir()
    setting = {"dir": str(a)}                                   # (设置's 下载目录, read at each click)
    adopted = []
    d = LD.RestoreDialog(path, lambda: setting["dir"], "file is not a database", Library, adopted.append)
    try:
        assert d.start() and d.wait(60) and d.result is None
        assert d.status.text() == U.NO_FILES.format(root=str(a)) and d.btn_go.text() == LD.RESTORE_ANYWAY
        setting["dir"] = str(b)
        assert d.start() and d.wait(60) and d.result is None and adopted == [], "B is asked about first"
        assert d.status.text() == U.NO_FILES.format(root=str(b)) and d.btn_go.text() == LD.RESTORE_ANYWAY
        _untouched(path, raw)
        setting["dir"] = str(b).upper() + os.sep                 # (the same folder)
        assert d.start() and d.wait(60) and d.result is not None and adopted, "the next click restores"
        assert adopted[0].count(favorite=True) == 1 and d.result["extra"] == [str(full)]
    finally:
        for lib in adopted:
            lib.close()
        d.close()


def test_a_folder_gone_while_the_restore_starts_takes_the_answer_back(og_tmp, fresh_appdata, monkeypatch):
    """(l_lib_gate-1) The worker's own check finds the folder gone (RestoreRefused after start()'s check passed): the
    button says 「一键恢复」 under the NO_ROOT text, and the folder (back, still empty) is asked about again."""
    full = og_tmp / "dl"
    _tree(full, "作者", "6666666666")
    path = _snapshot_then_damage(og_tmp, [full])
    raw = path.read_bytes()
    empty = og_tmp / "empty_dl"
    empty.mkdir()
    adopted = []
    d = LD.RestoreDialog(path, lambda: str(empty), "file is not a database", Library, adopted.append)
    try:
        assert d.start() and d.wait(60) and d.btn_go.text() == LD.RESTORE_ANYWAY
        real = U.restore_library

        def gone(*a, **kw):
            raise U.RestoreRefused(U.NO_ROOT.format(root=str(empty)))
        monkeypatch.setattr(U, "restore_library", gone)
        assert d.start() and d.wait(60) and d.result is None
        assert d.status.text().startswith("下载目录不存在：") and d.btn_go.text() == LD.RESTORE_ACTION
        monkeypatch.setattr(U, "restore_library", real)
        assert d.start() and d.wait(60) and d.result is None and adopted == []
        assert d.status.text() == U.NO_FILES.format(root=str(empty)), "asked again"
        _untouched(path, raw)
    finally:
        for lib in adopted:
            lib.close()
        d.close()
