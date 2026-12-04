"""v0.8 导出: ``gui.library_export.export_posts`` (tree / flat, identical files skipped, different ones never
overwritten, cancel leaves no half file) and the dialog's 「导出到文件夹…」 in its background worker."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core.library import Library
from cozone.engines.base import write_caption
from cozone.gui import library_export as E
from cozone.gui import qthreads as QT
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
                  url="https://www.instagram.com/p/ABC123/", text="火箭发射成功")
    x = dl / "x" / "elonmusk"
    x.mkdir(parents=True)
    (x / "20240215_999_1.jpg").write_bytes(b"x" * 200)
    write_caption(x, "20240215_999", platform="x", author="@elonmusk", date="20240215",
                  url="https://x.com/elonmusk/status/999", text="星舰")
    bl = dl / "bilibili" / "up主"
    bl.mkdir(parents=True)
    (bl / "20230505_BV1xx_标题.mp4").write_bytes(b"b" * 3000)                 # per-file caption stem
    write_caption(bl, "20230505_BV1xx_标题", platform="bilibili", author="up主", date="20230505",
                  url="https://www.bilibili.com/video/BV1xx", title="标题", text="")
    return dl


@pytest.fixture
def lib(og_tmp):
    lb = Library(og_tmp / "e.db")
    lb.scan(tree(og_tmp))
    yield lb
    lb.close()


def all_ids(lib) -> list[int]:
    return [r["id"] for r in lib.search(limit=100)]


def listing(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)).replace("\\", "/") for p in root.rglob("*") if p.is_file())


def test_export_keeps_the_tree_and_skips_identical_files(lib, og_tmp):
    out = og_tmp / "out"
    seen = []
    r = E.export_posts(lib, all_ids(lib), out, keep_tree=True, progress=lambda d, t, n: seen.append((d, t)))
    assert listing(out) == ["bilibili/up主/20230505_BV1xx_标题.mp4", "bilibili/up主/20230505_BV1xx_标题.txt",
                            "instagram/nasa/20240101_ABC123.txt", "instagram/nasa/20240101_ABC123_1.jpg",
                            "instagram/nasa/20240101_ABC123_2.mp4", "x/elonmusk/20240215_999.txt",
                            "x/elonmusk/20240215_999_1.jpg"]
    assert r["copied"] == 7 and r["skipped"] == 0 and not r["failed"] and not r["cancelled"] and r["files"] == 7
    assert (out / "instagram" / "nasa" / "20240101_ABC123_2.mp4").read_bytes() == b"m" * 5000
    src = og_tmp / "dl" / "instagram" / "nasa" / "20240101_ABC123_1.jpg"
    assert abs(os.path.getmtime(out / "instagram" / "nasa" / src.name) - os.path.getmtime(src)) < 2, "copy2 semantics"
    assert seen and seen[-1][0] == seen[-1][1], "progress ends at 100 %"
    assert not list(out.rglob("*" + E.PART_SUFFIX))
    # second run: everything already there and identical
    r2 = E.export_posts(lib, all_ids(lib), out, keep_tree=True)
    assert r2["copied"] == 0 and r2["skipped"] == 7 and len(listing(out)) == 7
    # identical content with a different mtime is still recognised (byte comparison)
    t = out / "x" / "elonmusk" / "20240215_999_1.jpg"
    os.utime(t, (1_000_000, 1_000_000))
    r3 = E.export_posts(lib, all_ids(lib), out, keep_tree=True)
    assert r3["skipped"] == 7 and len(listing(out)) == 7


def test_export_flat_never_overwrites_a_different_file(lib, og_tmp):
    out = og_tmp / "flat"
    out.mkdir()
    (out / "20240215_999_1.jpg").write_bytes(b"someone else's photo")
    r = E.export_posts(lib, all_ids(lib), out, keep_tree=False)
    files = listing(out)
    assert "20240215_999_1.jpg" in files and "20240215_999_1 (2).jpg" in files
    assert (out / "20240215_999_1.jpg").read_bytes() == b"someone else's photo", "the existing file is untouched"
    assert (out / "20240215_999_1 (2).jpg").read_bytes() == b"x" * 200
    assert all("/" not in f for f in files) and r["copied"] == 7
    r2 = E.export_posts(lib, all_ids(lib), out, keep_tree=False)
    assert r2["skipped"] == 7 and r2["copied"] == 0, "'(2)' is found again as the identical copy"


def test_export_missing_source_and_cancel(lib, og_tmp, monkeypatch):
    (og_tmp / "dl" / "x" / "elonmusk" / "20240215_999_1.jpg").unlink()
    out = og_tmp / "out2"
    r = E.export_posts(lib, all_ids(lib), out)
    assert [(Path(p).name, why) for p, why in r["failed"]] == [("20240215_999_1.jpg", "源文件不存在")]
    # cancel in the middle of a file: no half file under the real name, no .ogpart left
    monkeypatch.setattr(E, "CHUNK", 512)
    calls = {"n": 0}

    def stop():
        calls["n"] += 1
        return calls["n"] > 4
    out3 = og_tmp / "out3"
    r = E.export_posts(lib, all_ids(lib), out3, stop=stop)
    assert r["cancelled"]
    assert not list(out3.rglob("*" + E.PART_SUFFIX))
    for f in out3.rglob("*"):
        if f.is_file():
            src = next((og_tmp / "dl").rglob(f.name))
            assert f.read_bytes() == src.read_bytes(), f"{f.name} is complete"


def test_inside():
    assert E.inside(r"D:\dl\x", r"D:\dl") and E.inside(r"D:\DL", r"d:\dl\\")
    assert not E.inside(r"D:\dl2", r"D:\dl") and not E.inside(r"D:\other", r"D:\dl")


# ====================================================================== dialog
def test_dialog_export_runs_in_the_background(lib, og_tmp, fresh_appdata):
    dl = og_tmp / "dl"
    dlg = LibraryDialog(lib, lambda: str(dl))
    dlg.show()
    try:
        assert dlg.wait_idle(10)
        assert not dlg.btn_export.isEnabled(), "nothing selected"
        dlg._select_rows([0, 1])
        assert dlg.btn_export.isEnabled()
        # a folder inside the download dir is refused (it would be indexed again)
        assert not dlg.export_selected(dest=str(dl / "export"), keep_tree=True)
        assert "不能放在下载目录里面" in dlg.hint.text() and not (dl / "export").exists()
        out = og_tmp / "picked"
        assert dlg.export_selected(dest=str(out), keep_tree=False)
        assert dlg.op_running and dlg._op.parent() is None and dlg.op_progress.isVisible()
        assert dlg.wait_op(20)
        kind, res, err = dlg.last_op
        assert kind == "export" and err is None and res["copied"] == 5
        assert listing(out) == ["20240101_ABC123.txt", "20240101_ABC123_1.jpg", "20240101_ABC123_2.mp4",
                                "20240215_999.txt", "20240215_999_1.jpg"]
        assert dlg.hint.text().startswith("导出完成：复制 5 个文件") and str(out) in dlg.hint.text()
        assert not dlg.op_progress.isVisible()
        ini = (fresh_appdata / "ui_state.ini").read_text("utf-8")
        assert "export_dir=" in ini and "export_tree=false" in ini, "the choice is remembered"
        assert dlg._export_state() == (str(out), False)
        # again: skipped as identical
        assert dlg.export_selected(dest=str(out), keep_tree=False) and dlg.wait_op(20)
        assert "跳过 5 个已存在的相同文件" in dlg.hint.text()
    finally:
        dlg.close()


def test_closing_during_an_export_cancels_and_releases(lib, og_tmp, fresh_appdata, monkeypatch):
    dl = og_tmp / "dl"
    gate = {"open": False}
    real_copy = E._copy

    def slow_copy(src, dst, stop, on_bytes):
        t0 = time.monotonic()
        while not gate["open"] and not (stop and stop()) and time.monotonic() - t0 < 10:
            time.sleep(0.02)
        return real_copy(src, dst, stop, on_bytes)

    monkeypatch.setattr(E, "_copy", slow_copy)
    dlg = LibraryDialog(lib, lambda: str(dl))
    dlg.show()
    assert dlg.wait_idle(10)
    orphans0 = QT.orphans()
    out = og_tmp / "slow"
    assert dlg.export_selected(list(dlg.rows), dest=str(out), keep_tree=True)
    w = dlg._op
    QApplication.processEvents()
    assert w.isRunning()
    t0 = time.monotonic()
    dlg.close()                                                # × while copying: never waits
    assert time.monotonic() - t0 < 0.5 and dlg._op is None and QT.orphans() == orphans0 + 1
    t0 = time.monotonic()
    while QT.orphans() > orphans0 and time.monotonic() - t0 < 10:
        QApplication.processEvents()
        time.sleep(0.01)
    assert QT.orphans() <= orphans0, "the cancelled export ended on its own"
    assert not list(out.rglob("*" + E.PART_SUFFIX)) and len(listing(out)) < 7
    # showing the window again: clean state, a new export works
    dlg.show()
    assert dlg.wait_idle(10) and not dlg.op_progress.isVisible() and not dlg.op_running
    gate["open"] = True
    assert dlg.export_selected(list(dlg.rows), dest=str(out), keep_tree=True) and dlg.wait_op(20)
    assert len(listing(out)) == 7
    dlg.close()
