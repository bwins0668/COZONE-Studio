"""Offscreen GUI tests for 📚 已下载内容 (gui/library_dialog.py) and its wiring in the main window.

Same in-process Qt pattern as test_gui_tray_filter.py (tests/qt_helpers.py).  Every temp dir comes from
conftest's ``og_tmp`` / ``fresh_appdata`` fixtures, so nothing leaks.  The dialog runs its queries in a
QThread: tests call ``dlg.wait_idle()`` after anything that triggers a refresh.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QDate, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from cozone.core import scheduler as S
from cozone.core.library import Library
from cozone.core.models import TaskSpec
from cozone.core.settings import Settings
from cozone.engines.base import write_caption
from cozone.gui import library_dialog as LD
from cozone.gui import main_window as mw
from cozone.gui import qthreads as QT
from cozone.gui import thumbs as T
from cozone.gui.library_dialog import LibraryDialog
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def isolated_library_state(fresh_appdata):
    """v0.18 remembers author filters; each test starts with its own UI state file."""


def _tree(root: Path) -> Path:
    dl = root / "dl"
    ig = dl / "instagram" / "nasa"
    ig.mkdir(parents=True)
    (ig / "20240101_ABC123_1.jpg").write_bytes(b"j" * 1000)
    (ig / "20240101_ABC123_2.mp4").write_bytes(b"m" * 5000)
    write_caption(ig, "20240101_ABC123", platform="Instagram", author="@nasa", date="20240101",
                  url="https://www.instagram.com/p/ABC123/", text="火箭发射成功 Artemis launch")
    x = dl / "x" / "elonmusk"
    x.mkdir(parents=True)
    (x / "20240215_999_1.jpg").write_bytes(b"x" * 200)
    write_caption(x, "20240215_999", platform="x", author="@elonmusk", date="20240215",
                  url="https://x.com/elonmusk/status/999", text="星舰 Starship flight 3")
    wb = dl / "weibo" / "某人"
    wb.mkdir(parents=True)
    (wb / "20231111_555_1.jpg").write_bytes(b"w" * 10)
    return dl


def _pump(cond, timeout=10.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def _alive(t) -> bool:
    """``isRunning()`` that reads False once the (released) QThread has been deleted."""
    try:
        return t.isRunning()
    except RuntimeError:
        return False


def _cell(dlg, r: int, c: int) -> str:
    """Display text of one list-view cell (the table is a QTableView over the row dicts since v0.7)."""
    return dlg.table.model().index(r, c).data(Qt.DisplayRole)


def _ids(dlg) -> list:
    return [_cell(dlg, r, LD.COL_ID) for r in range(dlg.table.model().rowCount())]


def _refresh(dlg) -> list:
    dlg.refresh()
    assert dlg.wait_idle(10), "query thread did not finish"
    return _ids(dlg)


# ====================================================================== dialog on a prefilled DB
@pytest.fixture
def prefilled(og_tmp):
    dl = _tree(og_tmp)
    lib = Library(og_tmp / "library.db")
    lib.scan(dl)
    yield lib, dl, og_tmp
    lib.close()


def test_dialog_search_and_filters(prefilled):
    lib, dl, tmp = prefilled
    dlg = LibraryDialog(lib, lambda: str(dl))
    assert dlg.busy, "the initial query runs in a worker thread"
    assert dlg.wait_idle(10)
    assert not dlg.isModal() and dlg.windowTitle() == "作品库"
    model = dlg.table.model()
    assert [model.headerData(c, Qt.Horizontal) for c in range(model.columnCount())] == LD.COLUMNS
    assert _ids(dlg) == ["999", "ABC123", "555"]                   # newest first
    assert dlg.status.text() == "共 3 条 · 4 个文件 · 6.1KB"
    assert not dlg.hint.isVisible() or dlg.hint.text() != LD.NO_INDEX_HINT
    assert not dlg.has_more and not dlg.btn_more.isVisible() and dlg.total == 3
    # row contents
    assert _cell(dlg, 1, LD.COL_DATE) == "2024-01-01"
    assert _cell(dlg, 1, LD.COL_PLATFORM) == "Instagram" and _cell(dlg, 1, LD.COL_AUTHOR) == "nasa"
    assert "火箭发射成功" in _cell(dlg, 1, LD.COL_CAPTION)
    assert _cell(dlg, 1, LD.COL_N) == "2" and _cell(dlg, 1, LD.COL_SIZE) == "5.9KB"
    assert _cell(dlg, 1, LD.COL_FILE) == "20240101_ABC123_1.jpg"
    idx = model.index(1, LD.COL_CAPTION)
    assert "火箭发射成功" in idx.data(Qt.ToolTipRole) and "instagram.com/p/ABC123" in idx.data(Qt.ToolTipRole)
    assert model.index(1, LD.COL_FILE).data(Qt.ToolTipRole).endswith("20240101_ABC123_1.jpg")
    assert model.data(idx, LD.ROLE_ROW) is dlg.rows[1]
    assert model.index(1, LD.COL_SIZE).data(Qt.TextAlignmentRole) == int(Qt.AlignRight | Qt.AlignVCenter)
    # typing a query: the debounce timer fires on its own, the result arrives from the worker thread
    dlg.search.setText("火箭")
    assert dlg._search_timer.isActive()
    assert _pump(lambda: _ids(dlg) == ["ABC123"], 5), _ids(dlg)
    assert dlg.count_label.text() == "显示 1 条"
    dlg.search.setText("nothing-here")
    assert _pump(lambda: _ids(dlg) == [], 5)
    dlg.search.clear()
    assert _pump(lambda: len(_ids(dlg)) == 3, 5)
    # platform combo (labels) + author combo follows the platform
    labels = [dlg.platform.itemText(i) for i in range(dlg.platform.count())]
    assert labels == ["全部平台", "Instagram（1）", "X / Twitter（1）", "微博（1）"]
    dlg.platform.setCurrentIndex(dlg.platform.findData("x"))
    assert _refresh(dlg) == ["999"]
    assert [dlg.author.itemText(i) for i in range(dlg.author.count())] == ["全部作者", "elonmusk（1）"]
    dlg.platform.setCurrentIndex(0)
    assert len(_refresh(dlg)) == 3
    assert [dlg.author.itemText(i) for i in range(dlg.author.count())] == ["全部作者", "elonmusk（1）", "nasa（1）", "某人（1）"]
    dlg.author.setCurrentIndex(dlg.author.findData("某人"))
    assert _refresh(dlg) == ["555"]
    # kind
    dlg.author.setCurrentIndex(0)
    dlg.kind.setCurrentIndex([dlg.kind.itemText(i) for i in range(dlg.kind.count())].index("视频"))
    assert _refresh(dlg) == ["ABC123"] and _cell(dlg, 0, LD.COL_N) == "1"
    dlg.kind.setCurrentIndex(0)
    # date range
    dlg.cb_date.setChecked(True)
    assert dlg.date_from.isEnabled() and dlg.date_to.isEnabled()
    dlg.date_from.setDate(QDate(2024, 1, 1))
    dlg.date_to.setDate(QDate(2024, 1, 31))
    assert _refresh(dlg) == ["ABC123"]
    dlg.date_to.setDate(QDate(2023, 1, 1))                         # reversed range is swapped, not empty
    assert _refresh(dlg) == ["ABC123", "555"]
    # 清除筛选
    dlg.btn_clear.click()
    assert dlg.wait_idle(10)
    assert _ids(dlg) == ["999", "ABC123", "555"] and not dlg.cb_date.isChecked() and dlg.search.text() == ""
    # a stale result never overwrites a newer one: fire two queries back to back
    dlg.search.blockSignals(True)
    dlg.search.setText("火箭")
    dlg.search.blockSignals(False)
    dlg.refresh()
    dlg.search.blockSignals(True)
    dlg.search.setText("")
    dlg.search.blockSignals(False)
    dlg.refresh()
    assert dlg.wait_idle(10) and _ids(dlg) == ["999", "ABC123", "555"]
    # selection → buttons, copy link
    dlg.table.selectRow(1)
    assert dlg.btn_file.isEnabled() and dlg.btn_folder.isEnabled() and dlg.btn_copy.isEnabled()
    assert dlg.selected()[0]["work_id"] == "ABC123"
    dlg.btn_copy.click()
    assert QApplication.clipboard().text() == "https://www.instagram.com/p/ABC123/"
    assert dlg.hint.text() == "已复制 1 个链接"
    # programmatic filter used by the main window's context menu
    dlg.set_filter(platform="instagram", author="nasa")
    assert dlg.wait_idle(10)
    assert _ids(dlg) == ["ABC123"] and dlg.author.currentData() == "nasa"
    dlg.set_filter(platform="x", author="unknown_author")          # not a known folder: falls back to text search
    assert dlg.wait_idle(10)
    assert _ids(dlg) == [] and dlg.search.text() == "unknown_author"
    dlg.close()


def test_dialog_rebuild_scans_in_thread_and_first_run_hint(og_tmp):
    dl = _tree(og_tmp)
    lib = Library(og_tmp / "library.db")
    dlg = LibraryDialog(lib, lambda: str(dl))
    assert dlg.wait_idle(10)
    # empty index + files on disk → the hint, in the status area (no message box)
    assert dlg.hint.text() == LD.NO_INDEX_HINT and dlg.status.text().startswith("共 0 条")
    assert _ids(dlg) == []
    dlg.rebuild()
    assert dlg._scan is not None and not dlg.btn_rebuild.isEnabled()
    assert _pump(lambda: dlg._scan is None, 30), "scan thread did not finish"
    assert dlg.wait_idle(10)
    assert dlg.btn_rebuild.isEnabled() and not dlg.progress.isVisible()
    assert dlg.hint.text().startswith("索引完成：检查 4 个文件，新增 4 个文件 / 3 条作品"), dlg.hint.text()
    assert _ids(dlg) == ["999", "ABC123", "555"]
    assert dlg.status.text() == "共 3 条 · 4 个文件 · 6.1KB"
    assert [dlg.platform.itemData(i) for i in range(1, dlg.platform.count())] == ["instagram", "x", "weibo"]
    # a second rebuild after a deletion removes the stale rows
    (dl / "weibo" / "某人" / "20231111_555_1.jpg").unlink()
    dlg.rebuild()
    assert _pump(lambda: dlg._scan is None, 30)
    assert dlg.wait_idle(10)
    assert _ids(dlg) == ["999", "ABC123"] and "移除 2 条失效记录" in dlg.hint.text()
    assert [dlg.platform.itemData(i) for i in range(1, dlg.platform.count())] == ["instagram", "x"], \
        "combos follow the index without extra queries"
    # the background poll refreshes only when the library revision moved
    dlg.show()
    QApplication.processEvents()
    seq = dlg._seq
    dlg._poll_changes()
    assert dlg._seq == seq, "no change -> no query"
    new = dl / "x" / "elonmusk" / "20240301_1234_1.jpg"
    new.write_bytes(b"n" * 5)
    lib.add_file(new, root=dl)
    dlg._poll_changes()
    assert dlg._seq == seq + 1 and dlg.wait_idle(10)
    assert _ids(dlg) == ["1234", "999", "ABC123"]
    dlg._poll_changes()
    assert dlg._seq == seq + 1, "revision unchanged -> the poll must not re-query"
    # empty download dir: no hint
    empty = og_tmp / "empty"
    empty.mkdir()
    lib2 = Library(og_tmp / "lib2.db")
    dlg2 = LibraryDialog(lib2, lambda: str(empty))
    assert dlg2.wait_idle(10)
    assert dlg2.hint.text() == "" and not dlg2.hint.isVisible()
    dlg.close()
    dlg2.close()
    lib.close()
    lib2.close()


# ====================================================================== grid view (thumbnails)
THUMB_GREEN = "#11aa33"


def _png(path: Path, w: int = 240, h: int = 180, color: str = THUMB_GREEN) -> Path:
    img = QImage(w, h, QImage.Format_RGB32)
    img.fill(QColor(color))
    assert img.save(str(path), "PNG")
    return path


def _real_tree(root: Path, many: int = 120) -> Path:
    """Real PNGs (decodable) + fake videos (ffmpeg fails -> placeholder) + many small posts for laziness."""
    dl = root / "dl"
    ig = dl / "instagram" / "nasa"
    ig.mkdir(parents=True)
    _png(ig / "20240101_ABC123_1.png")
    (ig / "20240101_ABC123_2.mp4").write_bytes(b"m" * 5000)
    write_caption(ig, "20240101_ABC123", platform="Instagram", author="@nasa", date="20240101",
                  url="https://www.instagram.com/p/ABC123/", text="火箭发射成功 Artemis launch")
    x = dl / "x" / "elonmusk"
    x.mkdir(parents=True)
    (x / "20240215_999_1.mp4").write_bytes(b"x" * 2000)          # video-only post, undecodable
    wb = dl / "weibo" / "某人"
    wb.mkdir(parents=True)
    for i in range(many):
        _png(wb / f"2023{(i % 12) + 1:02d}{(i % 28) + 1:02d}_{i:04d}_1.png", 60, 40, "#aa3311")
    return dl


def _grid_image(dlg) -> QImage:
    return dlg.grid.viewport().grab().toImage()


def _has_color(img: QImage, color: str, tol: int = 24) -> bool:
    want = QColor(color)
    for y in range(0, img.height(), 3):
        for x in range(0, img.width(), 3):
            c = img.pixelColor(x, y)
            if abs(c.red() - want.red()) < tol and abs(c.green() - want.green()) < tol and abs(c.blue() - want.blue()) < tol:
                return True
    return False


def test_grid_view_lazy_thumbnails_menu_and_persistence(og_tmp, fresh_appdata):
    dl = _real_tree(og_tmp)
    lib = Library(og_tmp / "g.db")
    lib.scan(dl)
    dlg = LibraryDialog(lib, lambda: str(dl))
    assert dlg.wait_idle(10)
    total = len(dlg.rows)
    assert total == 122 and dlg.view == LD.VIEW_LIST and dlg.btn_list.isChecked()
    dlg.resize(720, 440)
    dlg.show()
    assert _pump(lambda: dlg.isVisible(), 5)
    for _ in range(5):
        QApplication.processEvents()
    assert dlg.grid_model.requested == 0 and dlg.loader.pending == 0, "the list view never costs a thumbnail"
    # newest first: rows[0] = x/999 (2024-02-15, video-only fake), rows[1] = instagram/ABC123 (image + fake video)
    assert [r["work_id"] for r in dlg.rows[:2]] == ["999", "ABC123"]
    vid, ig = dlg.rows[0], dlg.rows[1]
    # switch to the grid: the selection carries over, only the visible tiles ask for thumbnails
    dlg.table.selectRow(1)
    dlg.btn_grid.click()
    assert dlg.view == LD.VIEW_GRID and dlg.btn_grid.isChecked() and dlg.stack.currentWidget() is dlg.grid
    assert [r["work_id"] for r in dlg.selected()] == ["ABC123"]
    assert _pump(lambda: dlg.grid_model.requested > 0, 5)
    first_batch = dlg.grid_model.requested
    assert 0 < first_batch < total // 2, f"{first_batch} thumbnails requested for {total} rows at 720x440"
    assert dlg.loader.wait_idle(30), "thumbnail worker did not drain"
    states = {r["work_id"]: dlg.grid_model.state_of(r) for r in dlg.rows}
    assert states["ABC123"] == "ok", "post with a real image + a fake video uses the image"
    assert states["999"] == "failed", "video-only fake file: ffmpeg fails -> placeholder"
    pix = dlg.grid_model.pixmap_for(ig, request=False)
    assert pix is not None and not pix.isNull() and pix.deviceIndependentSize().width() <= LD.TILE
    assert T.cache_path(ig["first_image"]).is_file(), "cached under the redirected APPDATA"
    assert not T.cache_path(vid["first_file"]).exists(), "a failed video caches nothing"
    for _ in range(5):
        QApplication.processEvents()
    shot = _grid_image(dlg)
    assert _has_color(shot, THUMB_GREEN), "the decoded thumbnail is painted"
    assert _has_color(shot, LD.ui_hex("thumb_bg")), "the placeholder tile is painted for the failed video"
    # model roles used by the delegate / tooltip
    idx = dlg.grid_model.index(1, 0)
    tip = dlg.grid_model.data(idx, Qt.ToolTipRole)
    assert "nasa" in tip and "2024-01-01" in tip and "火箭发射成功" in tip and "2 个文件" in tip and "含视频" in tip
    assert dlg.grid_model.data(idx, Qt.DisplayRole) == "nasa" and dlg.grid_model.data(idx, LD.ROLE_ROW) is ig
    assert dlg.grid_model.data(idx, LD.ROLE_STATE) == "ok"
    assert dlg.grid_model.data(dlg.grid_model.index(0, 0), LD.ROLE_STATE) == "failed"
    # scrolling further down requests more (and only then)
    dlg.grid.scrollToBottom()
    assert _pump(lambda: dlg.grid_model.requested > first_batch, 5)
    assert dlg.grid_model.requested < total, "still not every row"
    assert dlg.loader.wait_idle(30)
    # a new query drops queued work and rebuilds the model; cached pixmaps survive the re-query
    dlg.search.setText("nothing-here")
    assert _pump(lambda: dlg.grid_model.rowCount() == 0 and not dlg.busy, 5)
    assert dlg.loader.pending == 0
    dlg.search.clear()
    assert _pump(lambda: dlg.grid_model.rowCount() == total, 5)
    assert dlg.grid_model.state_of(dlg.rows[1]) == "ok"
    # right-click menu: same entries in both views; 只看该作者 filters the dialog
    m = dlg.build_menu([dlg.rows[1]])
    texts = [a.text() for a in m.actions() if not a.isSeparator()]
    # v0.9: 大图浏览 first (= double-click / Enter); the old double-click action is 「用系统程序打开」
    # v0.12: 「文件夹改名…」 (G1) right after 只看该作者
    assert texts == ["大图浏览", "用系统程序打开", "打开文件夹", "复制原链接", "在浏览器打开链接", "收藏", "编辑标签…",
                     "整理所选范围与核对文件…",
                     "只看该作者：nasa", "文件夹改名…", "导出到文件夹…", "删除到回收站…", "按作者删除：nasa…",
                     "切换为列表视图"]
    assert all(a.isEnabled() for a in m.actions() if not a.isSeparator())
    [a for a in m.actions() if a.text().startswith("只看该作者")][0].trigger()
    m.deleteLater()
    assert dlg.wait_idle(10)
    assert dlg.platform.currentData() == "instagram" and dlg.author.currentData() == "nasa"
    assert [r["work_id"] for r in dlg.rows] == ["ABC123"]
    m2 = dlg.build_menu([dlg.rows[0]])
    assert [a.text() for a in m2.actions() if not a.isSeparator()][-1] == "切换为列表视图"
    m2.deleteLater()
    empty = dlg.build_menu([])
    assert not any(a.isEnabled() for a in empty.actions()[:5])
    empty.deleteLater()
    no_url = dlg.build_menu([dict(dlg.rows[0], url="", author="")])
    # (no author: no 只看该作者 / 按作者删除; the post still has its folder, so 「文件夹改名…」 stays)
    assert [a.text() for a in no_url.actions() if not a.isSeparator()] == ["大图浏览", "用系统程序打开", "打开文件夹",
                                                                             "复制原链接", "在浏览器打开链接", "收藏",
                                                                             "编辑标签…", "整理所选范围与核对文件…", "文件夹改名…",
                                                                             "导出到文件夹…", "删除到回收站…",
                                                                             "切换为列表视图"]
    assert not no_url.actions()[3].isEnabled() and not no_url.actions()[4].isEnabled()
    no_url.deleteLater()
    dlg.btn_clear.click()
    assert dlg.wait_idle(10) and len(dlg.rows) == total
    # double-click target and buttons work off the grid selection (the video-only post has no url)
    dlg._select_rows([0])
    dlg._update_buttons()
    assert [r["work_id"] for r in dlg.selected()] == ["999"] and dlg.btn_file.isEnabled() and not dlg.btn_copy.isEnabled()
    # the view choice is remembered in ui_state.ini (same ini as the main window, own group)
    worker = dlg.loader._worker
    dlg.close()
    ini = fresh_appdata / "ui_state.ini"
    assert ini.is_file() and "view=grid" in ini.read_text("utf-8")
    assert dlg.loader._worker is None, "close() retires the thumbnail worker (released, never waited for)"
    assert _pump(lambda: not _alive(worker), 10)
    dlg2 = LibraryDialog(lib, lambda: str(dl))
    assert dlg2.view == LD.VIEW_GRID and dlg2.btn_grid.isChecked()
    assert dlg2.wait_idle(10)
    dlg2.toggle_view()
    assert dlg2.view == LD.VIEW_LIST
    dlg2.close()
    assert "view=list" in ini.read_text("utf-8")
    dlg3 = LibraryDialog(lib, lambda: str(dl))
    assert dlg3.view == LD.VIEW_LIST
    assert dlg3.wait_idle(10)
    dlg3.close()
    lib.close()


def test_esc_reject_runs_the_same_teardown_as_close(og_tmp, fresh_appdata):
    """A1 / C9: Esc -> reject() -> done() never reached closeEvent, so the poll timer kept running, the
    geometry was not saved and the thumbnail worker (a QThread child) was destroyed running when the main
    window deleteLater()'d the dialog -> process abort.  Every close path now ends in shutdown()."""
    dl = _real_tree(og_tmp, many=3)
    lib = Library(og_tmp / "e.db")
    lib.scan(dl)
    dlg = LibraryDialog(lib, lambda: str(dl))
    dlg.show()
    assert dlg.wait_idle(10)
    dlg.set_view(LD.VIEW_GRID)
    dlg.grid_model.pixmap_for(dlg.rows[0])                  # what painting a tile does: starts the worker
    assert _pump(lambda: dlg.loader.running, 10)
    worker = dlg.loader._worker
    assert worker.parent() is None, "worker threads are never children of the dialog"
    assert dlg._poll.isActive()
    dlg.reject()                                            # == Esc
    assert dlg._shut and not dlg._poll.isActive() and not dlg.isVisible()
    assert dlg.loader._worker is None and worker.parent() is None
    assert (fresh_appdata / "ui_state.ini").is_file(), "geometry / view saved on Esc too"
    assert _pump(lambda: not _alive(worker) and QT.orphans() == 0, 10)
    dlg.close()                                             # a second path after the first: no-op
    dlg.shutdown()
    dlg.deleteLater()
    QApplication.processEvents()
    lib.close()


def test_shutdown_lets_busy_query_and_scan_threads_go_without_waiting(og_tmp, fresh_appdata):
    """A1 / A2: a query stuck on a locked database or a scan on a slow disk must not hold the close
    (closeEvent used to wait(1500) per thread and delete the dialog anyway)."""
    dl = _real_tree(og_tmp, many=3)
    lib = Library(og_tmp / "s.db")
    lib.scan(dl)
    dlg = LibraryDialog(lib, lambda: str(dl))
    dlg.show()
    assert dlg.wait_idle(10)
    gate = {"open": False}
    real_search, real_scan = lib.search, lib.scan

    def slow_search(*a, **k):
        t0 = time.monotonic()
        while not gate["open"] and time.monotonic() - t0 < 20:
            time.sleep(0.02)
        return real_search(*a, **k)

    def slow_scan(root, progress_cb=None, stop=None):
        t0 = time.monotonic()
        while not (stop and stop()) and not gate["open"] and time.monotonic() - t0 < 20:
            time.sleep(0.02)
        return real_scan(root, progress_cb=progress_cb, stop=stop)

    lib.search, lib.scan = slow_search, slow_scan
    orphans0 = QT.orphans()
    dlg.refresh()
    dlg.rebuild()
    QApplication.processEvents()
    q, sc = dlg._queries[0], dlg._scan
    assert q.isRunning() and sc.isRunning() and q.parent() is None and sc.parent() is None
    t0 = time.monotonic()
    dlg.reject()
    assert time.monotonic() - t0 < 0.5, "Esc must not block on the threads"
    assert dlg._queries == [] and dlg._scan is None and QT.orphans() == orphans0 + 2
    assert _pump(lambda: not _alive(sc), 10), "the scan honours cancel()"
    gate["open"] = True
    assert _pump(lambda: not _alive(q) and QT.orphans() <= orphans0, 10), "orphans are drained when finished"
    QApplication.processEvents()
    assert dlg.status.text() and "失败" not in dlg.status.text()
    lib.search, lib.scan = real_search, real_scan
    dlg.deleteLater()
    QApplication.processEvents()
    lib.close()


def test_grid_rows_without_files_and_thumb_source():
    assert LD.thumb_source({"first_image": "a.png", "first_file": "a.mp4"}) == "a.png"
    assert LD.thumb_source({"first_image": None, "first_file": "a.mp4"}) == "a.mp4"
    assert LD.thumb_source({}) == ""
    assert LD.has_video({"kinds": "image,video"}) and not LD.has_video({"kinds": "image"}) and not LD.has_video({})


# ====================================================================== main window wiring
@pytest.fixture()
def win(app, fresh_appdata, og_tmp):
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    w = MainWindow(s)
    w._set_paused(True)
    yield w
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def test_main_window_has_library_button_and_dialog(win, fresh_appdata):
    w = win
    acts = {a.text(): a for a in w.toolbar.actions() if not a.isSeparator()}
    assert "内容" in acts and "订阅" in acts, list(acts)
    assert "已下载内容" in acts["内容"].toolTip() and "Ctrl+L" in acts["内容"].toolTip()
    assert w.library is not None and w.library.path == str(fresh_appdata / "library.db")
    assert w.sched.on_file == w._on_file_saved
    assert w._lib_dlg is None
    dlg = w._open_library()
    assert isinstance(dlg, LibraryDialog) and w._lib_dlg is dlg and dlg.isVisible() and not dlg.isModal()
    assert w._open_library() is dlg                       # re-open raises the same window
    assert dlg.wait_idle(10)
    dlg.close()
    QApplication.processEvents()
    assert w._lib_dlg is None


def test_on_file_hook_indexes_through_fake_worker(win, monkeypatch, fresh_appdata):
    """A real Scheduler run (fake worker process printing @@OG events) → on_file → AsyncIndexer → library.db."""
    w = win
    folder = Path(w.s.out_dir) / "threads" / "zuck"
    folder.mkdir(parents=True)
    media = folder / "20240501_T1_1.jpg"
    media.write_bytes(b"t" * 123)
    write_caption(folder, "20240501_T1", platform="Threads", author="@zuck", date="20240501",
                  url="https://www.threads.com/@zuck/post/T1", text="Threads 测试文案")
    skipped = folder / "20240501_T1_2.jpg"
    skipped.write_bytes(b"s" * 7)
    failed = str(folder / "20240501_T1_3.jpg")               # reported as failed: never indexed
    code = (
        "import sys, json\n"
        "sys.stdin.read()\n"
        "def ev(d): print('@@OG ' + json.dumps(d), flush=True)\n"
        "ev({'t': 'total', 'n': 3})\n"
        f"ev({{'t': 'file', 'status': 'ok', 'path': {str(media)!r}}})\n"
        f"ev({{'t': 'file', 'status': 'skip', 'path': {str(skipped)!r}, 'msg': '已存在'}})\n"
        f"ev({{'t': 'file', 'status': 'fail', 'path': {failed!r}, 'msg': 'boom'}})\n"
        "ev({'t': 'done', 'ok': 1, 'skip': 1, 'fail': 1})\n")
    monkeypatch.setattr(S, "worker_command", lambda: ([sys.executable, "-X", "utf8", "-c", code], None))
    seen: list = []
    orig = w._on_file_saved
    monkeypatch.setattr(w, "_on_file_saved", lambda st, status, path: seen.append((status, path)) or orig(st, status, path))
    w.sched.on_file = w._on_file_saved
    st = w.sched.add(TaskSpec(url="https://www.threads.com/@zuck", platform="threads", kind="profile",
                              out_dir=w.s.out_dir))
    w._set_paused(False)
    assert _pump(lambda: not st.active, 60), (st.status, st.message)
    assert st.status == S.DONE and (st.ok, st.skip, st.fail) == (1, 1, 1)
    assert sorted(seen) == sorted([("ok", str(media)), ("skip", str(skipped))]), seen
    assert st.folder == str(folder)
    lib = w.library
    assert _pump(lambda: lib.stats()["files"] == 2, 10), lib.stats()
    rows = lib.search("测试文案")
    assert len(rows) == 1 and rows[0]["work_id"] == "T1" and rows[0]["author"] == "zuck" and rows[0]["n_files"] == 2
    assert rows[0]["platform"] == "threads" and rows[0]["url"].endswith("/post/T1")
    assert lib.search("T1_3") == [] and lib.stats()["items"] == 1
    # the dialog shows it; the context-menu helper filters on this task's author folder
    dlg = w._open_library()
    assert dlg.wait_idle(10)
    assert _ids(dlg) == ["T1"]
    w._show_user_in_library(st)
    assert dlg.wait_idle(10)
    assert dlg.platform.currentData() == "threads" and dlg.author.currentData() == "zuck" and _ids(dlg) == ["T1"]
    dlg.close()
    # the persisted task list is unaffected by the hook
    w._save_tasks(force=True)
    data = json.loads((fresh_appdata / "tasks.json").read_text("utf-8"))
    assert data and data[-1]["spec"]["url"] == "https://www.threads.com/@zuck"
    isolated_root = Path(os.environ['OG_TEST_ORIGINAL_LOCALAPPDATA']) / 'Temp' / 'og'
    assert fresh_appdata.resolve().is_relative_to(isolated_root.resolve())
    assert Path(os.environ['APPDATA']).resolve().is_relative_to(isolated_root.resolve())


# ====================================================================== v0.11: orders, filters, Explorer, 整理
@pytest.fixture
def explorer(monkeypatch):
    """Records what Explorer would have been asked to select (nothing is launched)."""
    calls: list[str] = []
    monkeypatch.setattr(LD, "_launch_explorer", lambda path: calls.append(path))
    return calls


def _set_added(lib: Library, work_id: str, t: float) -> None:
    with lib._wlock:
        lib._conn().execute("UPDATE items SET added_at=? WHERE work_id=?", (t, work_id))
        lib._conn().commit()
        lib.revision += 1


def test_dialog_sort_recent_and_source_filters(og_tmp, fresh_appdata, monkeypatch):
    dl = _tree(og_tmp)
    lib = Library(og_tmp / "s.db")
    lib.scan(dl)
    now = time.time()
    added = {"999": now - 30, "ABC123": now - 60, "555": now - 10 * 86400}     # 999 downloaded last
    for w, t in added.items():
        _set_added(lib, w, t)
    ids = {r["work_id"]: r["id"] for r in lib.search()}
    lib.mark_new([ids["ABC123"]], src="instagram:profile:nasa")
    lib.mark_new([ids["999"]], src="x:profile:elonmusk")
    lib.mark_seen([ids["999"]])
    dlg = LibraryDialog(lib, lambda: str(dl))
    dlg.show()
    try:
        assert dlg.wait_idle(10) and _ids(dlg) == ["999", "ABC123", "555"]
        assert [dlg.sort.itemText(i) for i in range(dlg.sort.count())] == [t for t, _ in LD.SORT_CHOICES]
        assert dlg.table.isColumnHidden(LD.COL_ADDED) and not dlg.table.isColumnHidden(LD.COL_FILE)
        # 来自订阅 lists the subscriptions that brought posts (seen or not), most posts first
        assert [dlg.source.itemData(i) for i in range(dlg.source.count())] == \
            [None, "instagram:profile:nasa", "x:profile:elonmusk"]
        assert dlg.source.itemText(1) == "Instagram · nasa（1）"
        # 排序: 大小 (biggest first), 下载时间 (shows its column instead of 首个文件), 作者
        dlg.set_sort("size")
        assert dlg._search_timer.isActive() and _pump(lambda: _ids(dlg) == ["ABC123", "999", "555"], 5)
        assert dlg.count_label.text() == "", "an order is not a filter"
        dlg.set_sort("added")
        assert _pump(lambda: _ids(dlg) == ["999", "ABC123", "555"], 5)
        assert not dlg.table.isColumnHidden(LD.COL_ADDED) and dlg.table.isColumnHidden(LD.COL_FILE)
        assert _cell(dlg, 0, LD.COL_ADDED) == time.strftime("%Y-%m-%d %H:%M", time.localtime(now - 30))
        dlg.set_sort("author")
        assert _pump(lambda: _ids(dlg) == ["999", "ABC123", "555"], 5)        # elonmusk, nasa, 某人
        # Manual paging follows the order (keyset of 大小), one row per page.
        # Visible underfilled viewports intentionally auto-fetch; hide it while
        # checking explicit page boundaries, then verify automatic filling below.
        dlg.hide()
        monkeypatch.setattr(LD, "PAGE", 1)
        dlg.set_sort("size")
        assert _pump(lambda: not dlg._search_timer.isActive() and not dlg.busy and _ids(dlg) == ["ABC123"], 5)
        for want in (["ABC123", "999"], ["ABC123", "999", "555"]):
            dlg.load_more()
            assert dlg.wait_idle(10) and _ids(dlg) == want
        dlg.set_sort("added")
        assert _pump(lambda: not dlg._search_timer.isActive() and not dlg.busy and _ids(dlg) == ["999"], 5)
        dlg.show()
        assert _pump(lambda: not dlg.busy and _ids(dlg) == ["999", "ABC123", "555"], 5)
        dlg.set_sort("size")
        monkeypatch.setattr(LD, "PAGE", 200)
        # 最近下载: today / this week by the time the post was indexed (local midnight / Monday 00:00)
        for choice in ("week", "today"):
            since = LD.recent_since(choice)
            want = sorted(w for w, t in added.items() if t >= since)
            dlg.recent.setCurrentIndex(dlg.recent.findData(choice))
            assert _pump(lambda want=want: sorted(_ids(dlg)) == want, 5), (choice, _ids(dlg))
            assert dlg.count_label.text() == f"显示 {len(want)} 条"
        lt = time.localtime(now)
        assert time.localtime(LD.recent_since("today", now))[:6] == (lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0)
        assert time.localtime(LD.recent_since("week", now)).tm_wday == 0 and LD.recent_since(None) is None
        assert now - 7 * 86400 < LD.recent_since("week", now) <= LD.recent_since("today", now) <= now
        # 来自订阅
        dlg.source.setCurrentIndex(dlg.source.findData("x:profile:elonmusk"))
        assert _pump(lambda: _ids(dlg) == ["999"], 5)
        # 清除筛选 resets the filters, the order stays (it is remembered, also for the next window)
        dlg.clear_filters()
        assert dlg.wait_idle(10) and dlg.recent.currentIndex() == 0 and dlg.source.currentIndex() == 0
        assert dlg.sort.currentData() == "size" and _ids(dlg) == ["ABC123", "999", "555"]
        # show_new(src): only that subscription's new works; a key without posts gets its own entry
        dlg.show_new(src="instagram:profile:nasa")
        assert dlg.wait_idle(10) and dlg.cb_new.isChecked() and _ids(dlg) == ["ABC123"]
        dlg.show_new(src="x:profile:elonmusk")
        assert dlg.wait_idle(10) and _ids(dlg) == [], "seen: not 新 any more"
        dlg.show_new(src="douyin:profile:nobody")
        assert dlg.wait_idle(10) and dlg.source.currentData() == "douyin:profile:nobody" and _ids(dlg) == []
        assert dlg.source.currentText() == "抖音 · nobody"
        dlg.show_new()
        assert dlg.wait_idle(10) and dlg.source.currentIndex() == 0 and _ids(dlg) == ["ABC123"]
    finally:
        dlg.close()
    dlg2 = LibraryDialog(lib, lambda: str(dl))
    try:
        assert dlg2.wait_idle(10) and dlg2.sort.currentData() == "size" and _ids(dlg2) == ["ABC123", "999", "555"]
    finally:
        dlg2.close()
        lib.close()


def test_open_folder_selects_the_file_in_explorer(prefilled, fresh_appdata, explorer, monkeypatch):
    lib, dl, tmp = prefilled
    opened: list[str] = []
    monkeypatch.setattr(LD.QDesktopServices, "openUrl", staticmethod(lambda url: opened.append(url.toLocalFile())))
    dlg = LibraryDialog(lib, lambda: str(dl))
    try:
        assert dlg.wait_idle(10)
        abc = next(r for r in dlg.rows if r["work_id"] == "ABC123")
        if sys.platform == "win32":
            assert dlg.open_folders([abc]) == 1
            assert [os.path.basename(p) for p in explorer] == ["20240101_ABC123_1.jpg"]
            # the viewer passes the file it shows; two posts of one folder open one window
            assert dlg.open_folders([abc, abc], select=str(dl / "instagram" / "nasa" / "20240101_ABC123_2.mp4")) == 1
            assert os.path.basename(explorer[-1]) == "20240101_ABC123_2.mp4" and opened == []
            # a vanished file: its folder is opened instead
            (dl / "x" / "elonmusk" / "20240215_999_1.jpg").unlink()
            assert dlg.open_folders([r for r in dlg.rows if r["work_id"] == "999"]) == 1
            assert os.path.normcase(opened[-1]) == os.path.normcase(str(dl / "x" / "elonmusk"))
        assert dlg.btn_folder.toolTip().startswith("在资源管理器中选中作品文件")
    finally:
        dlg.close()


def test_delete_confirmation_says_updates_will_not_download_them(prefilled, fresh_appdata, monkeypatch):
    from cozone.core import trash as TR

    lib, dl, tmp = prefilled
    monkeypatch.setattr(TR, "_shell_recycle", lambda paths: 0)
    dlg = LibraryDialog(lib, lambda: str(dl))
    try:
        assert dlg.wait_idle(10)
        asked = []
        monkeypatch.setattr(dlg, "_confirm", lambda title, text: asked.append(text) or False)
        assert not dlg.delete_selected(dlg.rows[:1]) and not dlg.delete_author("instagram", "nasa")
        assert len(asked) == 2 and all(LD.DELETE_NOTE in t and "可能会被重新下载" not in t for t in asked)
        assert [a.text() for a in dlg.tools_menu.actions() if not a.isSeparator()] == \
            ["整理范围与核对文件…", "重复作品…", "已删除的作品…", LD.UD_EXPORT, LD.UD_IMPORT]
    finally:
        dlg.close()


def _dup_tree(root: Path) -> Path:
    dl = root / "dl"
    old, new = dl / "douyin" / "旧名字", dl / "douyin" / "新名字"
    for d in (old, new):
        d.mkdir(parents=True)
        (d / "20240101_7001_1.jpg").write_bytes(b"a" * 100)
        (d / "20240101_7001_2.jpg").write_bytes(b"b" * 200)
        (d / "20240202_7002_1.mp4").write_bytes(b"v" * 1000)
        write_caption(d, "20240101_7001", platform="douyin", author=d.name, date="20240101",
                      url="https://www.douyin.com/video/7001", text="同一个作品")
    (new / "20240303_7003_1.jpg").write_bytes(b"n" * 50)
    return dl


def test_duplicates_window_moves_the_extra_copies_to_the_bin(og_tmp, fresh_appdata, monkeypatch):
    from cozone.core import trash as TR
    from cozone.engines.base import file_exists

    moved: list[str] = []
    bin_dir = og_tmp / "bin"
    bin_dir.mkdir()

    def fake_bin(paths):
        for p in paths:
            os.replace(p, bin_dir / f"{len(moved)}_{os.path.basename(p)}")
            moved.append(p)
        return 0

    monkeypatch.setattr(TR, "_shell_recycle", fake_bin)
    monkeypatch.setattr(TR, "recycle_guard", lambda path, size=None, _cache=None: None)
    dl = _dup_tree(og_tmp)
    lib = Library(og_tmp / "d.db")
    lib.scan(dl)
    old, new = dl / "douyin" / "旧名字", dl / "douyin" / "新名字"
    with lib._wlock:                                    # the old folder was downloaded long ago
        lib._conn().execute("UPDATE items SET added_at=? WHERE folder=?", (time.time() - 86400 * 30, str(old)))
        lib._conn().commit()
    dlg = LibraryDialog(lib, lambda: str(dl))
    dlg.show()
    try:
        assert dlg.wait_idle(10)
        first = dlg.open_duplicates()
        assert first is not None and first.isVisible() and not first.isModal()
        d = dlg.open_duplicates()
        assert d is not first and dlg._dups is d, "re-opening reads the index again (one window)"
        assert d.tree.topLevelItemCount() == 2 and len(d.groups) == 2
        assert d.tree.topLevelItem(0).text(0).startswith("抖音 · 作品 ")
        # default: keep the newest download under the download folder (the renamed author's folder)
        assert all(os.path.basename(g[k]["folder"]) == "新名字" for g, k in zip(d.groups, d.keep, strict=True))
        top = d.tree.topLevelItem(0)
        assert sorted(top.child(k).text(4) for k in range(top.childCount())) == ["保留", "移到回收站"]
        assert "2 组重复作品" in d.summary.text() and "2 份多余副本" in d.summary.text()
        # keep the old copy of the second group instead, and leave the first group out
        gi = 1
        k_old = next(k for k, c in enumerate(d.groups[gi]) if os.path.basename(c["folder"]) == "旧名字")
        d.tree.setCurrentItem(d.tree.topLevelItem(gi).child(k_old))
        assert d.btn_keep.isEnabled() and d.keep_selected() and d.keep[gi] == k_old
        assert d.tree.topLevelItem(gi).child(k_old).text(4) == "保留"
        d.set_checked(0, False)
        extra = d.extra_copies()
        assert len(extra) == 1 and os.path.basename(extra[0]["folder"]) == "新名字"
        asked = []
        monkeypatch.setattr(dlg, "_confirm", lambda title, text: asked.append((title, text)) or True)
        monkeypatch.setattr(dlg, "_op", object())          # another export / delete still runs: the window says so
        d.btn_trash.click()
        assert asked == [] and d.isVisible() and d.summary.text() == LD.BUSY_OP
        monkeypatch.setattr(dlg, "_op", None)
        d.btn_trash.click()
        assert asked and asked[0][0] == "移走重复作品" and LD.DELETE_NOTE in asked[0][1]
        assert dlg.wait_op(20) and dlg.wait_idle(10) and not d.isVisible()
        kind, res, err = dlg.last_op
        assert kind == "delete" and err is None and res["posts"] == 1
        assert moved and all(os.path.normcase(os.path.dirname(p)) == os.path.normcase(str(new)) for p in moved)
        assert all(not Path(p).exists() and file_exists(Path(p)) for p in moved), \
            "gone, and remembered in that folder: an update will not download it there again"
        assert len(lib.duplicate_groups()) == 1 and len(dlg.open_duplicates().groups) == 1
    finally:
        dlg.close()
        lib.close()


def test_deleted_window_lists_and_allows_redownload(og_tmp, fresh_appdata, monkeypatch):
    from cozone.core import trash as TR
    from cozone.engines.base import file_exists

    bin_dir = og_tmp / "bin"
    bin_dir.mkdir()

    def fake_bin(paths):
        for p in paths:
            os.replace(p, bin_dir / os.path.basename(p))
        return 0

    monkeypatch.setattr(TR, "_shell_recycle", fake_bin)
    monkeypatch.setattr(TR, "recycle_guard", lambda path, size=None, _cache=None: None)
    dl = _tree(og_tmp)
    lib = Library(og_tmp / "del.db")
    lib.scan(dl)
    dlg = LibraryDialog(lib, lambda: str(dl))
    dlg.show()
    try:
        assert dlg.wait_idle(10)
        empty = dlg.open_deleted()
        assert empty.table.rowCount() == 0 and empty.status.text() == "没有已删除的作品"
        rows = [r for r in dlg.rows if r["work_id"] in ("ABC123", "999")]
        assert dlg.delete_selected(rows, confirm=False) and dlg.wait_op(20) and dlg.wait_idle(10)
        abc = dl / "instagram" / "nasa" / "20240101_ABC123_2.mp4"
        assert file_exists(abc) and not abc.exists()
        d = dlg.open_deleted()
        assert d is empty and d.table.rowCount() == 2, "re-opening refreshes the same window"

        def cell(r, c, role=Qt.DisplayRole):
            return d.model.index(r, c).data(role)
        texts = sorted(tuple(cell(r, c) for c in (1, 2)) for r in range(2))
        assert texts == [("elonmusk", "999"), ("nasa", "ABC123")], "the work id as the files spell it"
        assert d.status.text() == "共 2 个作品不再下载"
        d.search.setText("nasa")
        assert d._filter_timer.isActive() and len(d.visible_rows()) == 2, "(v0.13) filtered once typing pauses"
        assert _pump(lambda: len(d.visible_rows()) == 1)
        r = d.visible_rows()[0]
        assert cell(r, 3) == "3" and "20240101_ABC123_2.mp4" in cell(r, 3, Qt.ToolTipRole)
        assert d.status.text() == "显示 1 / 2 个作品"
        d.table.selectRow(r)
        assert d.btn_allow.isEnabled() and d.allow() == 1
        assert not file_exists(abc), "allowed: the next update downloads it again"
        assert len(d.records) == 1 and d.table.rowCount() == 0, "(the search box still says nasa)"
        assert "已允许重新下载 1 个作品" in d.status.text()
        assert file_exists(dl / "x" / "elonmusk" / "20240215_999_1.jpg"), "the other one is still remembered"
    finally:
        dlg.close()
        lib.close()


def test_deleted_window_allows_many_works_in_one_pass(og_tmp, fresh_appdata, monkeypatch):
    """「允许重新下载」 of many works at once (a 按作者删除 undone) rewrites each record file once, not once per work
    (2000 works took ~47 s on the GUI thread that way)."""
    from cozone.core import trash as TR
    from cozone.engines.base import DELETED_FILE, file_exists

    dl = og_tmp / "dl"
    a, b = dl / "douyin" / "作者", dl / "x" / "someone"
    for d in (a, b):
        d.mkdir(parents=True)
    TR.record_deleted([str(a / f"20240101_{7000 + k}_{j}.jpg") for k in range(300) for j in (1, 2)]
                      + [str(a / "cover.jpg"), str(b / "20240202_4242_1.jpg")])
    calls: list = []
    real = TR.forget_deleted
    monkeypatch.setattr(TR, "forget_deleted",
                        lambda folder, names=(), keys=(): calls.append(folder) or real(folder, names, keys))
    lib = Library(og_tmp / "many.db")
    dlg = LibraryDialog(lib, lambda: str(dl))
    try:
        assert dlg.wait_idle(10)
        d = dlg.open_deleted()
        assert d.table.rowCount() == 302
        d.table.selectAll()
        assert d.allow() == 302 and len(calls) == 2, calls
        assert d.table.rowCount() == 0 and d.status.text().startswith("已允许重新下载 302 个作品")
        assert not file_exists(a / "20240101_7000_2.jpg") and not file_exists(a / "cover.jpg")
        assert not (a / DELETED_FILE).exists() and not (b / DELETED_FILE).exists()
    finally:
        dlg.close()
        lib.close()


def test_deleted_window_names_the_platform_of_deeper_folders():
    deep = {"folder": os.path.join("D:\\", "dl", "bilibili", "up主", "合集"), "key": "20240505_bv7",
            "names": ["20240505_BV7_x.mp4"], "time": "2024-05-05 10:00"}
    assert LD._DeletedDialog._row_text(deep) == ["哔哩哔哩", "合集", "BV7", "1", "2024-05-05 10:00"]
    flat = dict(deep, folder=os.path.join("D:\\", "dl", "x", "someone"), key="cover.jpg", names=["cover.jpg"])
    assert LD._DeletedDialog._row_text(flat)[:3] == ["X / Twitter", "someone", "cover.jpg"]


def test_duplicates_default_keeps_the_most_complete_copy(og_tmp):
    """A partial manual copy (fewer files) is never the copy kept by default, even when it is the newer download
    under the download folder; among complete copies the download folder, then the newest download wins."""
    dl = str(og_tmp / "dl")
    orig = {"folder": os.path.join(dl, "douyin", "作者"), "n_files": 3, "size": 900, "added_at": 100.0}
    part = {"folder": os.path.join(dl, "douyin", "作者 - 副本"), "n_files": 1, "size": 300, "added_at": 200.0}
    elsewhere = {"folder": os.path.join(str(og_tmp), "old", "douyin", "作者"), "n_files": 3, "size": 900,
                 "added_at": 300.0}
    renamed = dict(orig, folder=os.path.join(dl, "douyin", "新名字"), added_at=400.0)
    keep = LD._DuplicatesDialog.default_keep
    assert keep([part, orig], dl) == 1
    assert keep([elsewhere, orig, part], dl) == 1, "complete and under the download folder"
    assert keep([elsewhere, part], dl) == 0
    assert keep([orig, renamed], dl) == 1, "the same files: the newest download"


def test_source_list_settles_once_an_extra_entry_gets_posts(og_tmp, fresh_appdata):
    """A subscription chosen through show_new(src) before it had posts gets an entry of its own; once its posts
    are in the index it is an ordinary entry and later results no longer refill the combo."""
    dl = _tree(og_tmp)
    lib = Library(og_tmp / "src.db")
    lib.scan(dl)
    ids = {r["work_id"]: r["id"] for r in lib.search()}
    lib.mark_new([ids["ABC123"]], src="instagram:profile:nasa")
    dlg = LibraryDialog(lib, lambda: str(dl))
    dlg.show()
    try:
        assert dlg.wait_idle(10)
        dlg.show_new(src="x:profile:elonmusk")
        assert dlg.wait_idle(10) and dlg.source.currentData() == "x:profile:elonmusk" and dlg.rows == []
        dlg.show_new()
        assert dlg.wait_idle(10) and dlg.source.currentIndex() == 0
        lib.mark_new([ids["999"]], src="x:profile:elonmusk")
        dlg.refresh()
        assert dlg.wait_idle(10)
        assert [dlg.source.itemData(i) for i in range(dlg.source.count())] == \
            [None, "instagram:profile:nasa", "x:profile:elonmusk"] and dlg._extra_srcs == set()
        fills: list[int] = []
        orig_clear = dlg.source.clear
        dlg.source.clear = lambda: fills.append(1) or orig_clear()
        for _ in range(3):
            dlg.refresh()
            assert dlg.wait_idle(10)
        assert fills == [], "the same result does not rebuild the list"
    finally:
        dlg.close()
        lib.close()
