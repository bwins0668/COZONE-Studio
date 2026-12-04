"""v0.8 删除到回收站: ``core.trash`` and the dialog's 「删除到回收站…」 / 「按作者删除…」.

The real recycle bin is never touched here: ``trash._shell_recycle`` is replaced by a fake that *moves* the
files into ``<og_tmp>/fake_bin`` (or refuses for names marked as "in use"), and ``trash.recycle_guard`` by a
stub where a test needs it.  The single exception is the opt-in integration test at the bottom
(``OG_TRASH_REAL=1``: one tiny temp file goes to the real bin).
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import trash as T
from cozone.core.library import Library
from cozone.engines.base import write_caption
from cozone.gui import library_dialog as LD
from cozone.gui import qthreads as QT
from cozone.gui.library_dialog import LibraryDialog
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


class FakeBin:
    """Stands in for ``SHFileOperationW``: moves each file into ``bin_dir``; names containing ``busy`` fail
    with 0x20 (sharing violation) and stay; ``calls`` records every batch."""

    def __init__(self, bin_dir: Path, delay: float = 0.0):
        self.dir = bin_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.calls: list[list[str]] = []
        self.delay = delay

    def __call__(self, paths: list[str]) -> int:
        self.calls.append(list(paths))
        if self.delay:
            time.sleep(self.delay)
        rc = 0
        for p in paths:
            if "busy" in os.path.basename(p):
                rc = 0x20
                continue
            dst = self.dir / f"{len(os.listdir(self.dir))}_{os.path.basename(p)}"
            os.replace(p, dst)
        return rc

    def names(self) -> list[str]:
        return sorted(n.split("_", 1)[1] for n in os.listdir(self.dir))


@pytest.fixture
def fake_bin(og_tmp, monkeypatch):
    fb = FakeBin(og_tmp / "fake_bin")
    monkeypatch.setattr(T, "_shell_recycle", fb)
    monkeypatch.setattr(T, "recycle_guard", lambda path, size=None, _cache=None: None)
    return fb


def tree(root: Path) -> Path:
    dl = root / "dl"
    ig = dl / "instagram" / "nasa"
    ig.mkdir(parents=True)
    (ig / "20240101_ABC123_1.jpg").write_bytes(b"j" * 1000)
    (ig / "20240101_ABC123_2.mp4").write_bytes(b"m" * 5000)
    write_caption(ig, "20240101_ABC123", platform="Instagram", author="@nasa", date="20240101",
                  url="https://www.instagram.com/p/ABC123/", text="火箭发射成功")
    (ig / "20240315_DEF456_1.jpg").write_bytes(b"j" * 300)
    write_caption(ig, "20240315_DEF456", platform="Instagram", author="@nasa", date="20240315",
                  url="https://www.instagram.com/p/DEF456/", text="月球")
    (ig / "20240401_BUSY1_1.jpg").write_bytes(b"b" * 70)                  # "in use": cannot go to the bin
    (ig / "20240401_BUSY1_busy.jpg").write_bytes(b"b" * 30)
    write_caption(ig, "20240401_BUSY1", platform="Instagram", author="@nasa", date="20240401", url="", text="被占用")
    x = dl / "x" / "elonmusk"
    x.mkdir(parents=True)
    (x / "20240215_999_1.jpg").write_bytes(b"x" * 200)
    write_caption(x, "20240215_999", platform="x", author="@elonmusk", date="20240215",
                  url="https://x.com/elonmusk/status/999", text="星舰")
    return dl


def ids_of(lib: Library) -> dict[str, int]:
    return {r["work_id"]: r["id"] for r in lib.search(limit=100)}


# ====================================================================== trash_files
def test_trash_files_moves_reports_and_never_deletes(og_tmp, fake_bin):
    d = og_tmp / "files"
    d.mkdir()
    ok = [d / f"a{i}.jpg" for i in range(3)]
    for p in ok:
        p.write_bytes(b"1")
    busy = d / "x_busy.jpg"
    busy.write_bytes(b"2")
    sub = d / "folder"
    sub.mkdir()
    r = T.trash_files([*map(str, ok), str(busy), str(d / "gone.jpg"), str(sub), str(ok[0])])
    assert sorted(map(os.path.basename, r["trashed"])) == ["a0.jpg", "a1.jpg", "a2.jpg"]
    assert [os.path.basename(p) for p in r["missing"]] == ["gone.jpg"]
    failed = {os.path.basename(p): why for p, why in r["failed"]}
    assert failed == {"x_busy.jpg": "文件正被其他程序使用", "folder": "是文件夹，未删除"}
    assert busy.is_file() and sub.is_dir() and not any(p.exists() for p in ok)
    assert fake_bin.names() == ["a0.jpg", "a1.jpg", "a2.jpg"], "moved into the bin, not deleted"
    assert len(fake_bin.calls) == 2 and fake_bin.calls[1] == [str(busy)], "one batch + one retry of the failure"
    assert not r["cancelled"]


def test_trash_files_batches_progress_and_cancel(og_tmp, fake_bin, monkeypatch):
    monkeypatch.setattr(T, "BATCH", 4)
    d = og_tmp / "many"
    d.mkdir()
    paths = []
    for i in range(10):
        p = d / f"f{i:02d}.jpg"
        p.write_bytes(b"x")
        paths.append(str(p))
    seen = []
    r = T.trash_files(paths, progress=lambda done, total, name: seen.append((done, total)))
    assert len(r["trashed"]) == 10 and [len(c) for c in fake_bin.calls] == [4, 4, 2]
    assert seen == [(4, 10), (8, 10), (10, 10)]
    for p in paths:
        Path(p).write_bytes(b"x")
    calls = {"n": 0}

    def stop():
        calls["n"] += 1
        return calls["n"] > 1                      # after the first batch
    r = T.trash_files(paths, stop=stop)
    assert r["cancelled"] and len(r["trashed"]) == 4 and not r["failed"]
    assert sum(Path(p).exists() for p in paths) == 6, "the rest stays where it is"


def test_guard_refusals_keep_the_files(og_tmp, monkeypatch):
    fb = FakeBin(og_tmp / "fb")
    monkeypatch.setattr(T, "_shell_recycle", fb)
    monkeypatch.setattr(T, "recycle_guard", lambda path, size=None, _cache=None:
                        "网络盘没有回收站，文件未删除" if "net" in path else None)
    a, b = og_tmp / "net.jpg", og_tmp / "local.jpg"
    a.write_bytes(b"1")
    b.write_bytes(b"1")
    r = T.trash_files([str(a), str(b)])
    assert [os.path.basename(p) for p, _ in r["failed"]] == ["net.jpg"] and a.is_file() and not b.exists()
    assert fb.calls == [[str(b)]], "a refused file is never handed to the shell"


def test_no_api_means_nothing_is_deleted(og_tmp, monkeypatch):
    monkeypatch.setattr(T, "_shell_recycle", None)
    f = og_tmp / "keep.jpg"
    f.write_bytes(b"1")
    assert not T.available()
    r = T.trash_files([str(f)])
    assert r["trashed"] == [] and r["failed"] == [(str(f), T.NO_BIN)] and f.is_file()
    # a shell call that raises is a refusal too
    monkeypatch.setattr(T, "_shell_recycle", lambda paths: 1 / 0)
    monkeypatch.setattr(T, "recycle_guard", lambda path, size=None, _cache=None: None)
    r = T.trash_files([str(f)])
    assert r["failed"] == [(str(f), T.NO_BIN)] and f.is_file()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows volume checks")
def test_recycle_guard_on_this_machine(og_tmp, monkeypatch):
    f = og_tmp / "g.jpg"
    f.write_bytes(b"1")
    assert T.recycle_guard(r"\\server\share\a.jpg") == "网络位置没有回收站，文件未删除"
    why = T.recycle_guard(str(f))
    assert why is None or "未删除" in why                                # depends on this machine's bin settings
    # volume types and bin settings that would destroy the file are refused
    info = {"root": "Z:\\", "type": T.DRIVE_REMOVABLE, "guid": "", "total": 10 ** 9}
    monkeypatch.setattr(T, "_volume_info", lambda p: dict(info))
    assert "没有回收站" in T.recycle_guard(str(f))
    info["type"] = T.DRIVE_REMOTE
    assert "网络盘" in T.recycle_guard(str(f))
    info["type"] = T.DRIVE_FIXED
    monkeypatch.setattr(T, "_bin_settings", lambda i: {"nuke": True, "max_bytes": None})
    assert "回收站已关闭" in T.recycle_guard(str(f))
    monkeypatch.setattr(T, "_bin_settings", lambda i: {"nuke": False, "max_bytes": 100})
    assert T.recycle_guard(str(f), size=50) is None and "大于回收站容量" in T.recycle_guard(str(f), size=101)
    monkeypatch.setattr(T, "_volume_info", lambda p: 1 / 0)
    assert "无法确认" in T.recycle_guard(str(f)), "when in doubt: refuse"


def test_reason_texts():
    assert T.reason_of(0x20) == "文件正被其他程序使用" and T.reason_of(0x1234) == "系统返回错误 0x1234"


# ====================================================================== trash_posts (library)
def test_trash_posts_files_captions_and_index(og_tmp, fake_bin):
    dl = tree(og_tmp)
    lib = Library(og_tmp / "t.db")
    lib.scan(dl)
    ids = ids_of(lib)
    lib.add_tags([ids["ABC123"], ids["BUSY1"]], "旧")
    lib.set_favorite(ids["ABC123"], True)
    ig = dl / "instagram" / "nasa"
    seen = []
    r = T.trash_posts(lib, [ids["ABC123"], ids["BUSY1"], ids["999"]],
                      progress=lambda d, t, n: seen.append((d, t)))
    assert r["posts"] == 2 and r["files"] == 4 and r["bytes"] == 1000 + 5000 + 70 + 200 and r["captions"] == 2
    assert [os.path.basename(p) for p, _ in r["failed"]] == ["20240401_BUSY1_busy.jpg"]
    assert not r["cancelled"] and seen[-1] == (5, 5)
    # disk: moved to the (fake) bin, captions only for complete posts
    assert fake_bin.names() == sorted(["20240101_ABC123_1.jpg", "20240101_ABC123_2.mp4", "20240101_ABC123.txt",
                                       "20240401_BUSY1_1.jpg", "20240215_999_1.jpg", "20240215_999.txt"])
    assert (ig / "20240401_BUSY1_busy.jpg").is_file() and (ig / "20240401_BUSY1.txt").is_file(), \
        "the post that kept a file keeps its caption"
    assert (ig / "20240315_DEF456_1.jpg").is_file(), "posts not asked for are untouched"
    # index: two posts gone (with their tags), BUSY1 keeps only the file that stayed
    left = ids_of(lib)
    assert set(left) == {"DEF456", "BUSY1"}
    assert [Path(f["path"]).name for f in lib.files_of(left["BUSY1"])] == ["20240401_BUSY1_busy.jpg"]
    assert lib.all_tags() == [("旧", 1)] and lib.count(favorite=True) == 0
    lib.close()


def test_trash_posts_cancel_between_batches(og_tmp, fake_bin):
    dl = tree(og_tmp)
    lib = Library(og_tmp / "c.db")
    lib.scan(dl)
    d = ids_of(lib)
    ids = [d["ABC123"], d["999"], d["DEF456"], d["BUSY1"]]
    n = {"k": 0}

    def stop():
        n["k"] += 1
        return n["k"] > 2
    r = T.trash_posts(lib, ids, stop=stop, posts_per_batch=1)
    assert r["cancelled"] and 1 <= r["posts"] < len(ids)
    assert lib.stats()["items"] == len(ids) - r["posts"], "the index matches what went"
    lib.close()


# ====================================================================== dialog
def _dialog(og_tmp):
    dl = tree(og_tmp)
    lib = Library(og_tmp / "d.db")
    lib.scan(dl)
    dlg = LibraryDialog(lib, lambda: str(dl))
    dlg.show()
    assert dlg.wait_idle(10)
    return dlg, lib, dl


def test_dialog_delete_selected_confirms_with_counts(og_tmp, fake_bin, fresh_appdata, monkeypatch):
    dlg, lib, dl = _dialog(og_tmp)
    try:
        asked = []
        monkeypatch.setattr(dlg, "_confirm", lambda title, text: asked.append((title, text)) or False)
        dlg.kind.setCurrentIndex(dlg.kind.findData("image"))      # the filter shows images only ...
        dlg.refresh()
        assert dlg.wait_idle(10)
        abc = next(r for r in dlg.rows if r["work_id"] == "ABC123")
        assert abc["n_files"] == 1
        assert not dlg.delete_selected([abc])                      # declined: nothing happens
        title, text = asked[0]
        assert title == "删除到回收站" and "2 个文件" in text and "5.9KB" in text, "... the count covers all files"
        assert "回收站" in text and "还原" in text and "文案 .txt" in text
        assert (dl / "instagram" / "nasa" / "20240101_ABC123_2.mp4").is_file() and fake_bin.calls == []
        # accepted: runs in the background, the index and the view follow
        monkeypatch.setattr(dlg, "_confirm", lambda title, text: True)
        dlg.kind.setCurrentIndex(0)
        dlg.refresh()
        assert dlg.wait_idle(10)
        dlg._select_rows([i for i, r in enumerate(dlg.rows) if r["work_id"] in ("ABC123", "999")])
        assert dlg.btn_delete.isEnabled()
        assert dlg.delete_selected()
        assert dlg.op_running and dlg.op_progress.isVisible() and dlg.btn_cancel_op.isVisible()
        assert not dlg.btn_delete.isEnabled() and not dlg.delete_selected(), "one operation at a time"
        assert dlg._op.parent() is None
        assert dlg.wait_op(20) and dlg.wait_idle(10)
        kind, res, err = dlg.last_op
        assert kind == "delete" and err is None and res["posts"] == 2 and res["files"] == 3
        assert sorted(r["work_id"] for r in dlg.rows) == ["BUSY1", "DEF456"]
        assert dlg.hint.text().startswith("已移到回收站：2 条作品 · 3 个文件")
        assert not dlg.op_progress.isVisible() and not dlg.btn_cancel_op.isVisible()
        # a post with a file that cannot go: reported, the file stays and stays indexed
        busy = next(r for r in dlg.rows if r["work_id"] == "BUSY1")
        assert dlg.delete_selected([busy], confirm=False) and dlg.wait_op(20) and dlg.wait_idle(10)
        assert "1 个文件未能移到回收站，仍在原处" in dlg.hint.text()
        assert "20240401_BUSY1_busy.jpg — 文件正被其他程序使用" in dlg.hint.toolTip()
        assert (dl / "instagram" / "nasa" / "20240401_BUSY1_busy.jpg").is_file()
        assert sorted(r["work_id"] for r in dlg.rows) == ["BUSY1", "DEF456"]
    finally:
        dlg.close()
        lib.close()


def test_dialog_delete_by_author_and_keyboard(og_tmp, fake_bin, fresh_appdata, monkeypatch):
    dlg, lib, dl = _dialog(og_tmp)
    try:
        asked = []
        monkeypatch.setattr(dlg, "_confirm", lambda title, text: asked.append((title, text)) or True)
        m = dlg.build_menu([next(r for r in dlg.rows if r["work_id"] == "ABC123")])
        act = [a for a in m.actions() if a.text().startswith("按作者删除")][0]
        assert act.text() == "按作者删除：nasa…"
        del_act = [a for a in m.actions() if a.text() == "删除到回收站…"][0]
        assert del_act.shortcut().toString() == "Del"
        act.trigger()
        m.deleteLater()
        assert dlg.wait_op(20) and dlg.wait_idle(10)
        title, text = asked[0]
        u = 1000 + 5000 + 300 + 70 + 30
        assert title == "按作者删除" and "全部 3 条作品" in text and "5 个文件" in text and LD.fmt_bytes(u) in text
        assert [r["work_id"] for r in dlg.rows] == ["BUSY1", "999"], "everything of nasa but the busy file went"
        assert set(lib.item_ids(author="nasa")) == {next(r["id"] for r in dlg.rows if r["work_id"] == "BUSY1")}
        # Del on the focused view
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        dlg.activateWindow()
        dlg.table.setFocus()
        dlg._select_rows([1])
        QTest.keyClick(dlg.table, Qt.Key_Delete)
        assert len(asked) == 2 and "星舰" not in asked[1][1] and "elonmusk" in asked[1][1]
        assert dlg.wait_op(20) and dlg.wait_idle(10)
        assert [r["work_id"] for r in dlg.rows] == ["BUSY1"]
        # an unknown author: nothing to do
        assert not dlg.delete_author("x", "nobody")
    finally:
        dlg.close()
        lib.close()


def test_dialog_without_recycle_bin_refuses_up_front(og_tmp, fresh_appdata, monkeypatch):
    monkeypatch.setattr(T, "_shell_recycle", None)
    dlg, lib, dl = _dialog(og_tmp)
    try:
        monkeypatch.setattr(dlg, "_confirm", lambda *a: pytest.fail("must not ask"))
        assert not dlg.delete_selected(dlg.rows[:1]) and dlg.hint.text() == T.NO_BIN
        assert not dlg.delete_author("instagram", "nasa") and not dlg.op_running
    finally:
        dlg.close()
        lib.close()


def test_closing_during_a_delete_releases_the_worker(og_tmp, fresh_appdata, monkeypatch):
    fb = FakeBin(og_tmp / "slow_bin", delay=0.3)
    monkeypatch.setattr(T, "_shell_recycle", fb)
    monkeypatch.setattr(T, "recycle_guard", lambda path, size=None, _cache=None: None)
    dlg, lib, dl = _dialog(og_tmp)
    orphans0 = QT.orphans()
    real = T.trash_posts
    monkeypatch.setattr(T, "trash_posts", lambda lib_, ids, stop, report: real(lib_, ids, stop, report,
                                                                                 posts_per_batch=1))
    assert dlg.delete_selected(list(dlg.rows), confirm=False)
    w = dlg._op
    t0 = time.monotonic()
    while not fb.calls and time.monotonic() - t0 < 5:
        QApplication.processEvents()
        time.sleep(0.01)
    t0 = time.monotonic()
    dlg.reject()                                                 # Esc while the worker sits in the shell call
    assert time.monotonic() - t0 < 0.5 and dlg._op is None and not dlg.op_running
    assert QT.orphans() == orphans0 + 1 and w.parent() is None
    t0 = time.monotonic()
    while QT.orphans() > orphans0 and time.monotonic() - t0 < 10:
        QApplication.processEvents()
        time.sleep(0.01)
    assert QT.orphans() <= orphans0, "the cancelled worker finished on its own and was deleted"
    assert lib.stats()["items"] >= 1, "cancel stopped between posts: not everything went"
    dlg.deleteLater()
    QApplication.processEvents()
    lib.close()


# ====================================================================== opt-in: the real recycle bin
@pytest.mark.skipif(os.environ.get("OG_TRASH_REAL") != "1" or sys.platform != "win32",
                    reason="touches the real recycle bin: set OG_TRASH_REAL=1")
def test_real_recycle_bin_one_tiny_file(og_tmp):
    f = og_tmp / f"omnigrab_trash_test_{int(time.time())}.txt"
    f.write_text("OmniGrab test file - safe to delete", "utf-8")
    assert T.available()
    r = T.trash_files([str(f)])
    assert r["trashed"] == [os.path.normpath(str(f))] and not r["failed"] and not f.exists()


# ====================================================================== v0.11: deleted works are not downloaded again
def test_trash_posts_remembers_what_went_and_file_exists_honours_it(og_tmp, fake_bin):
    from cozone.core.library import is_indexable
    from cozone.engines import base as B

    dl = tree(og_tmp)
    lib = Library(og_tmp / "r.db")
    lib.scan(dl)
    ids = ids_of(lib)
    ig, x = dl / "instagram" / "nasa", dl / "x" / "elonmusk"
    r = T.trash_posts(lib, [ids["ABC123"], ids["BUSY1"], ids["999"]])
    assert r["posts"] == 2 and r["files"] == 4
    marker = ig / B.DELETED_FILE
    lines = marker.read_text("utf-8").splitlines()
    assert lines[0] == T.DELETED_HEADER
    names = [ln.split("\t")[0] for ln in lines[1:]]
    assert sorted(names) == ["20240101_ABC123.txt", "20240101_ABC123_1.jpg", "20240101_ABC123_2.mp4",
                             "20240401_BUSY1_1.jpg"], "what went (the busy file stayed, so did its caption)"
    assert all(len(ln.split("\t")[1]) == len("2024-01-01 00:00") for ln in lines[1:])
    assert sorted(n for n, _ in B.parse_deleted((x / B.DELETED_FILE).read_text("utf-8"))) == \
        ["20240215_999.txt", "20240215_999_1.jpg"]
    # the engines' existence check: recorded names, and any other file of a deleted work, count as there
    assert B.file_exists(ig / "20240101_ABC123_1.jpg") and B.file_exists(ig / "20240101_ABC123_2.mp4")
    assert B.file_exists(ig / "20240101_abc123_1.JPG"), "case-insensitive like the file system"
    assert B.file_exists(ig / "20240101_ABC123_3.jpg") and B.file_exists(ig / "20240101_ABC123_1.png"), \
        "another file / extension of the deleted work"
    assert B.file_exists(ig / "20240401_BUSY1_busy.jpg"), "still on disk"
    assert not B.file_exists(ig / "20240315_DEF456_2.jpg"), "a work that was not deleted"
    assert not B.file_exists(ig / "20240101_ABC123_1.jpg.part")
    assert not B.file_exists(ig / "20240101_ABC123_9.mp4.temp")
    assert not B.file_exists(dl / "weibo" / "x" / "20240101_ABC123_1.jpg"), "another folder"
    assert not (ig / "20240101_ABC123_1.jpg").exists(), "really gone (in the fake bin)"
    # the library never indexes the record
    assert lib.add_file(marker) is None and not is_indexable(marker)
    # remember=False records nothing
    before = (x / B.DELETED_FILE).read_text("utf-8")
    (x / "20240301_777_1.jpg").write_bytes(b"7" * 10)
    lib.scan(dl)
    T.trash_posts(lib, [ids_of(lib)["777"]], remember=False)
    assert (x / B.DELETED_FILE).read_text("utf-8") == before and not B.file_exists(x / "20240301_777_1.jpg")
    lib.close()


def test_record_forget_and_list_deleted(og_tmp):
    from cozone.engines import base as B

    root = og_tmp / "dl"
    a = root / "douyin" / "作者A"
    b = root / "x" / "someone"
    deep = root / "bilibili" / "up" / "合集"
    for d in (a, b, deep):
        d.mkdir(parents=True)
    assert T.record_deleted([str(a / "20240101_W1001_1.jpg"), str(a / "20240101_W1001_2.jpg"),
                             str(b / "cover.jpg")]) == 3
    assert T.record_deleted([str(a / "20240101_W1001_1.jpg"), str(a / "20240101_w1001_1.JPG")]) == 0, "known names"
    assert T.record_deleted([str(og_tmp / "gone" / "x.jpg"), "", str(a / "#odd.jpg")]) == 0
    assert B.deleted_work_key("20240101_W1001_3.png") == "20240101_w1001"
    assert B.file_exists(a / "20240101_W1001_3.png") and not B.file_exists(a / "20240102_W1001_1.jpg"), \
        "the same work: same day and id"
    # an Instagram / Threads shortcode with its own "_" (C_ab12…) is cut short: such names match only exactly
    assert T.record_deleted([str(b / "20240101_C_ab12XY9_1.jpg")]) == 1
    assert B.deleted_work_key("20240101_C_ab12XY9_1.jpg") == ""
    assert B.file_exists(b / "20240101_C_ab12XY9_1.jpg") and not B.file_exists(b / "20240101_C_zz98QQ1_1.jpg")
    assert T.forget_deleted(b, names=["20240101_C_ab12XY9_1.jpg"]) == 1
    # a hand-edited file (BOM, comment, no final newline) is appended to correctly
    (deep / B.DELETED_FILE).write_bytes("﻿# 注释\n20230101_BV9_标题.mp4\t2023-01-01 10:00".encode("utf-8"))
    assert T.record_deleted([str(deep / "20240505_BV7_x.mp4")]) == 1
    assert [n for n, _ in B.parse_deleted((deep / B.DELETED_FILE).read_text("utf-8-sig"))] == \
        ["20230101_BV9_标题.mp4", "20240505_BV7_x.mp4"]
    assert B.file_exists(deep / "20230101_BV9_新标题.mp4"), "a changed title is still the same work (BV9)"
    # listing: author folders under the root (one stat each) + the library's own folders for deeper layouts
    found = T.deleted_folders(root)
    assert sorted(os.path.basename(f) for f in found) == ["someone", "作者A"]
    found = T.deleted_folders(root, extra=[str(deep), str(a)])
    assert sorted(os.path.basename(f) for f in found) == ["someone", "作者A", "合集"]
    recs = T.deleted_records(found)
    by = {(os.path.basename(r["folder"]), r["key"]): r for r in recs}
    assert sorted(by) == [("someone", "cover.jpg"), ("作者A", "20240101_w1001"), ("合集", "20230101_bv9"),
                          ("合集", "20240505_bv7")]
    assert sorted(by[("作者A", "20240101_w1001")]["names"]) == ["20240101_W1001_1.jpg", "20240101_W1001_2.jpg"]
    assert recs[-1]["key"] == "20230101_bv9", "oldest deletion last"
    # 允许重新下载: by work key (every file of it) and by name; the record goes when nothing is left
    assert T.forget_deleted(a, keys=["20240101_w1001"]) == 2 and not (a / B.DELETED_FILE).exists()
    assert not B.file_exists(a / "20240101_W1001_1.jpg")
    assert T.forget_deleted(deep, names=["20240505_BV7_x.mp4"]) == 1
    assert [n for n, _ in B.parse_deleted((deep / B.DELETED_FILE).read_text("utf-8"))] == ["20230101_BV9_标题.mp4"]
    assert (deep / B.DELETED_FILE).read_text("utf-8").startswith(T.DELETED_HEADER)
    assert T.forget_deleted(b, names=["nothing.jpg"]) == 0 and T.forget_deleted(og_tmp / "none", keys=["x"]) == 0
    assert T.forget_deleted(b) == 0


def test_a_work_saved_again_only_in_part_keeps_the_record_of_its_other_parts(og_tmp):
    """v0.12: a pasted post link brought back part 1 of a deleted 3-part post (the others failed / were not wanted):
    only part 1 and the caption written again leave the record, so updates keep skipping parts 2 and 3.  v0.11
    dropped the whole work and the next update downloaded parts 2 and 3 again."""
    from cozone.engines import base as B

    folder = og_tmp / "x" / "someone"
    folder.mkdir(parents=True)
    parts = [f"20260101_W123_{i}.jpg" for i in (1, 2, 3)]
    T.record_deleted([str(folder / n) for n in parts] + [str(folder / "20260101_W123.txt")])
    (folder / parts[0]).write_bytes(b"jpg")
    (folder / "20260101_W123.txt").write_text("caption", "utf-8")
    assert T.forget_redownloaded([str(folder / parts[0])]) == 2
    assert sorted(n for r in T.deleted_records([str(folder)]) for n in r["names"]) == parts[1:]
    assert B.file_exists(folder / parts[1]) and B.file_exists(folder / parts[2]), "an update skips them"
    # a failed / dry-run path changes nothing
    assert T.forget_redownloaded([str(folder / "20260101_W123_9.jpg"), ""]) == 0
    # the rest saved again under new names (another format): the old names go too, then the record itself
    new = [folder / "20260101_W123_2.webp", folder / "20260101_W123_3.webp"]
    for p in new:
        p.write_bytes(b"webp")
    assert T.forget_redownloaded([str(new[0])]) == 0, "one new file cannot stand for two recorded parts"
    assert T.forget_redownloaded([str(p) for p in new]) == 2
    assert T.deleted_records([str(folder)]) == [] and not (folder / B.DELETED_FILE).exists()
    # a single-file work whose title changed (B站 date_bvid_title): the old name goes with the new file
    T.record_deleted([str(folder / "20240505_BV7xx_旧标题.mp4")])
    (folder / "20240505_BV7xx_新标题.mp4").write_bytes(b"mp4")
    assert T.forget_redownloaded([str(folder / "20240505_BV7xx_新标题.mp4")]) == 1
    # (review) only the caption came back under the new title (the video failed): the video's record stays
    T.record_deleted([str(folder / "20240606_BV8yy_旧标题.mp4"), str(folder / "20240606_BV8yy_旧标题.txt")])
    (folder / "20240606_BV8yy_新标题.txt").write_text("caption", "utf-8")
    assert T.forget_redownloaded([str(folder / "20240606_BV8yy_新标题.txt")]) == 0
    assert B.file_exists(folder / "20240606_BV8yy_新标题.mp4"), "an update still skips the video"


# ---------------------------------------------------------------------- replay: 微博 incremental update after a delete
UID_WB = "2803301701"


@pytest.fixture
def weibo_run(monkeypatch, og_tmp, fresh_appdata):
    """The 微博 engine against the fake weibo.com of tests/test_weibo_visitor.py (FakeDownloader: nothing fetched,
    existence through ``engines.base.file_exists`` as in a real run)."""
    from test_engine_parsers import FakeDownloader, FakeEm, spec_for

    from cozone.engines import weibo_engine as WBE

    monkeypatch.setattr(WBE.time, "sleep", lambda s: None)
    monkeypatch.setattr(WBE, "MediaDownloader", FakeDownloader)
    root = og_tmp / "wb"

    def go(sess, **opts):
        monkeypatch.setattr(WBE, "make_session", lambda spec, headers=None: sess)
        FakeDownloader.instances.clear()
        em = FakeEm()
        WBE.WeiboEngine().run(spec_for("weibo", f"https://weibo.com/u/{UID_WB}", root, kind="profile", **opts), em)
        return em, FakeDownloader.instances[-1]
    go.root = root
    return go


def test_weibo_update_skips_deleted_posts_and_fetches_them_again_once_allowed(weibo_run, og_tmp, fake_bin):
    from test_weibo_visitor import MIDS, session, statuses

    from cozone.engines import weibo_engine as WBE
    from cozone.engines.base import file_exists

    st = statuses()
    em, dl = weibo_run(session(st))                         # the first, full download
    for _, p, _ in dl.files:
        p.write_bytes(b"x")
    folder = weibo_run.root / "weibo" / "人民日报"
    day = {m: WBE._ymd({"mid": str(m)}) for m in MIDS}
    lib = Library(og_tmp / "wb.db")
    lib.scan(weibo_run.root)
    ids = {r["work_id"]: r["id"] for r in lib.search(limit=100)}
    gone_pics = [folder / f"{day[MIDS[0]]}_{MIDS[0]}_{k}.jpg" for k in (1, 2)]
    gone_video = folder / f"{day[MIDS[1]]}_{MIDS[1]}_1.mp4"
    gone = gone_pics + [gone_video]
    assert all(p.is_file() for p in gone)
    # the user deletes the newest picture post and the newest video post
    r = T.trash_posts(lib, [ids[str(MIDS[0])], ids[str(MIDS[1])]])
    assert r["posts"] == 2 and r["files"] == 3 and not any(p.exists() for p in gone)
    n_posts = lib.count()

    # the next incremental update: nothing is downloaded again, the usual stop after 4 posts that "exist"
    em, dl = weibo_run(session(st), stop_on_existing=4)
    assert "增量更新：连续 4 个作品都已下载过" in em.text()
    assert em.ok == 0 and em.skip == 7, em.files            # the same counts as without the delete
    skipped = {os.path.basename(p) for s, p, _ in em.files if s == "skip"}
    assert {p.name for p in gone} <= skipped
    assert not any(p.exists() for p in gone), "nothing written"
    # 「跳过」 events never bring them back into the library (the files are not there)
    for _s, p, _m in em.files:
        lib.add_file(p, root=weibo_run.root)
    assert lib.count() == n_posts and str(MIDS[0]) not in {x["work_id"] for x in lib.search(limit=100)}

    # 允许重新下载 (整理 → 已删除的作品): the next update fetches exactly those again
    for rec in T.deleted_records([str(folder)]):
        T.forget_deleted(rec["folder"], names=rec["names"], keys=[rec["key"]])
    assert not file_exists(gone_pics[0]) and not file_exists(gone_video)
    em, dl = weibo_run(session(st), stop_on_existing=4)
    got = sorted(os.path.basename(p) for s, p, _ in em.files if s == "ok")
    assert got == sorted(p.name for p in gone), em.files
    assert "增量更新：连续 4 个作品都已下载过" in em.text()
    lib.close()


def test_allowing_an_older_deleted_work_makes_the_next_update_fetch_it(weibo_run, og_tmp, fake_bin):
    """「允许重新下载」 of a work far below where 「只补新内容」 stops (the 6th newest, stop after 4): the 已删除的作品
    window leaves a one-shot full-scan marker, so the next subscription update (incremental) really fetches it back,
    as the window promises; that complete run clears the marker."""
    from test_weibo_visitor import MIDS, session, statuses

    from cozone.engines import common
    from cozone.engines import weibo_engine as WBE

    st = statuses()
    em, dl = weibo_run(session(st))
    for _, p, _ in dl.files:
        p.write_bytes(b"x")
    folder = weibo_run.root / "weibo" / "人民日报"
    day = WBE._ymd({"mid": str(MIDS[5])})
    old = sorted(p.name for p in folder.glob(f"{day}_{MIDS[5]}_*") if p.suffix != ".txt")
    lib = Library(og_tmp / "wb.db")
    lib.scan(weibo_run.root)
    ids = {r["work_id"]: r["id"] for r in lib.search(limit=100)}
    assert old and T.trash_posts(lib, [ids[str(MIDS[5])]])["posts"] == 1
    d = LD._DeletedDialog(lambda: T.deleted_records([str(folder)]))
    assert d.allow(rows=list(range(d.table.rowCount()))) == 1
    assert d.status.text().startswith("已允许重新下载 1 个作品：下次更新订阅")
    d.close()
    assert common.IncompleteMarker(folder).read()["kind"] == common.ALLOWED
    em, dl = weibo_run(session(st), stop_on_existing=4)                 # what a subscription update sends
    got = sorted(os.path.basename(p) for s, p, _ in em.files if s == "ok")
    assert set(old) <= set(got), em.files
    assert "之前删除的作品已「允许重新下载」，本次忽略「只补新内容」做一次完整扫描" in em.text("warn")
    assert not common.IncompleteMarker(folder).exists(), "the complete run clears it"
    lib.close()


def test_tiktok_gallery_dl_update_skips_deleted_posts(og_tmp, fake_bin, monkeypatch):
    """The same through gallery-dl's real TikTok extractors against the fake tiktok.com of
    tests/test_incremental_tiktok.py (dry runs: planned files only, no download)."""
    TT = pytest.importorskip("test_incremental_tiktok")
    from gallery_dl.extractor import common as gcommon
    from gallery_dl.extractor import tiktok as gtt

    from cozone.engines import base as B

    site = TT.FakeTikTok()
    monkeypatch.setattr(gcommon.Extractor, "request", lambda self, url, *a, **kw: site.request(self, url, *a, **kw))
    monkeypatch.setattr(gtt.TiktokExtractor, "rehydration_data_cache", {})
    monkeypatch.setattr(gtt.TiktokExtractor, "rehydration_data_app_context_cache", {})
    monkeypatch.setattr(B, "DRY_RUN", False)
    out = og_tmp / "tt"
    by_post = TT.populate(site, out)                       # a placeholder at every planned path
    lib = Library(og_tmp / "tt.db")
    lib.scan(out)
    gone_ids = TT.ids(site, 0, 3)                          # the newest video post and the photo post
    rows = {r["work_id"]: r["id"] for r in lib.search(limit=100)}
    r = T.trash_posts(lib, [rows[g] for g in gone_ids])
    gone = [p for g in gone_ids for p in by_post[g]]
    assert r["posts"] == 2 and r["files"] == len(gone) > 2 and not any(p.exists() for p in gone)

    em, rec = TT.run(out)                                   # the next incremental update
    assert TT.STOP in rec.logs() and em.ok == 0 and em.fail == 0, rec.files("ok")
    assert site.post_ids() == [], "deleted posts count as complete in the listing check: no post page"
    assert {os.path.basename(p) for p in gone} <= {os.path.basename(p) for p in rec.files("skip")}

    for rec_ in T.deleted_records(T.deleted_folders(out)):  # 允许重新下载
        T.forget_deleted(rec_["folder"], names=rec_["names"], keys=[rec_["key"]])
    site.requests.clear()
    em, rec = TT.run(out)
    assert sorted(os.path.basename(p) for p in rec.files("ok")) == sorted(p.name for p in gone)
    assert sorted(set(site.post_ids())) == sorted(gone_ids), "exactly those posts are fetched again"
    lib.close()
