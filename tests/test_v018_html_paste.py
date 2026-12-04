"""Bounded HTML links and shortcut files use the same paste entry point as Ctrl+V."""
import plistlib

import pytest
from PySide6.QtCore import QMimeData
from PySide6.QtCore import QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtCore import Qt

from cozone.gui.bulk_input import mime_link_text
from cozone.gui.mw_input import shortcut_link
from tests.test_v017_paste import app as app, ed as ed, reset, pasted_once
from tests.test_v017_input import win as win, _drop, _drop_on_window


def test_html_only_ctrl_v_keeps_href_links_and_one_undo(ed):
    reset(ed, "原来的文字")
    mime = QMimeData()
    mime.setHtml('<a href="https://x.com/a/status/1">作品</a><a href="javascript:alert(1)">不要</a>'
                 '<img src="https://image.example/a.jpg"><a href="https://x.com/b">主页</a>')
    QGuiApplication.clipboard().setMimeData(mime)
    steps = ed.document().availableUndoSteps()
    QTest.keyClick(ed, Qt.Key_V, Qt.ControlModifier)
    assert ed.toPlainText() == "原来的文字\nhttps://x.com/a/status/1\nhttps://x.com/b\n"
    assert (ed.textCursor().blockNumber(), ed.textCursor().positionInBlock()) == (3, 0)
    pasted_once(ed, "原来的文字", steps)


def test_plain_links_win_and_html_is_bounded():
    mime = QMimeData()
    mime.setText("https://x.com/a")
    mime.setHtml('<a href="https://x.com/b">b</a>')
    assert mime_link_text(mime) == "https://x.com/a"
    mime.setText("没有链接")
    mime.setHtml('<a href="https://x.com/b">b</a>' * 250)
    assert len(mime_link_text(mime).splitlines()) == 200
    mime.setHtml("x" * 1_048_577)
    assert mime_link_text(mime) == "没有链接"


def test_shortcut_files_are_bounded_and_never_executed(og_tmp):
    url = og_tmp / "作品.url"
    url.write_text('[InternetShortcut]\nURL=https://x.com/a/status/1\nIconFile=evil.exe', encoding="utf-8")
    assert shortcut_link(str(url)) == "https://x.com/a/status/1"
    web = og_tmp / "主页.webloc"
    web.write_bytes(plistlib.dumps({"URL": "https://x.com/alice"}))
    assert shortcut_link(str(web)) == "https://x.com/alice"
    url.write_text('[Other]\nURL=https://x.com/b', encoding="utf-8")
    with pytest.raises(ValueError):
        shortcut_link(str(url))
    url.write_bytes(b"x" * 4097)
    with pytest.raises(ValueError):
        shortcut_link(str(url))


@pytest.mark.parametrize("on_window", [False, True])
def test_shortcuts_drop_on_the_viewport_and_window(win, og_tmp, on_window):
    a, b = og_tmp / "a.url", og_tmp / "b.webloc"
    a.write_text('[InternetShortcut]\nURL=https://x.com/a/status/1', encoding="utf-8")
    b.write_bytes(plistlib.dumps({"URL": "https://x.com/b"}))
    md = QMimeData()
    md.setUrls([QUrl.fromLocalFile(str(a)), QUrl.fromLocalFile(str(b))])
    if on_window:
        _drop_on_window(win, md)
    else:
        _drop(win.input.viewport(), md)
    assert win.input.toPlainText() == "https://x.com/a/status/1\nhttps://x.com/b\n"
    assert win.input.textCursor().positionInBlock() == 0
    win.input.undo()
    assert win.input.toPlainText() == ""
