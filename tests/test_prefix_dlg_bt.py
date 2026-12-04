"""prefix dlg (audit017 dialogs-10): BT 选择要下载的文件 - Esc in a 「筛选文件名…」 box with text empties it first.

Offscreen, temp %APPDATA%, no network; the torrent is the suite's own generated one.  Before the fix Esc went straight
to QDialog.reject: pick_files returned None and a dropped multi-file .torrent was not added at all.
"""
from __future__ import annotations

import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _spin(s: float = 0.2) -> None:
    end = time.monotonic() + s
    while time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(0.01)


def _dialog(og_tmp):
    from cozone.core import torrent_meta as TM
    from cozone.gui import bt_files_dialog as BF
    from tests.test_gui_v014_input import multi_torrent

    info = TM.read_torrent(multi_torrent(4))
    return BF.BtFilesDialog(info, str(og_tmp / "bt"), out_dir=str(og_tmp), selected=[0, 1])


def _rows(dlg) -> int:
    top = dlg.proxy.index(0, 0)
    return dlg.proxy.rowCount(top)


def test_esc_empties_the_filter_first_and_closes_only_from_an_empty_box(fresh_appdata, og_tmp):
    dlg = _dialog(og_tmp)
    try:
        dlg.show()
        _spin()
        every = _rows(dlg)
        dlg.filter.setText("说明")
        _spin()
        assert _rows(dlg) < every, "the filter hides files"
        QTest.keyClick(dlg.filter, Qt.Key_Escape)
        _spin()
        assert dlg.isVisible() and dlg.result() == 0, "the first Esc keeps the window (the torrent is still added)"
        assert dlg.filter.text() == "" and _rows(dlg) == every, "it empties the filter: every file shows again"
        assert dlg.selection() == [0, 1], "and ticks nothing"
        QTest.keyClick(dlg.filter, Qt.Key_Escape)
        _spin()
        assert not dlg.isVisible() and dlg.result() == QDialog.Rejected, "Esc in the empty box closes the window"
    finally:
        dlg.deleteLater()


def test_esc_in_the_file_list_still_closes_the_window(fresh_appdata, og_tmp):
    dlg = _dialog(og_tmp)
    try:
        dlg.show()
        _spin()
        dlg.filter.setText("说明")
        QTest.keyClick(dlg.tree, Qt.Key_Escape)
        _spin()
        assert not dlg.isVisible() and dlg.result() == QDialog.Rejected, "Esc in the file list closes as before"
    finally:
        dlg.deleteLater()
