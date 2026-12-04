"""v0.17 G1 (standing pin, green in every later round): every paste puts the links alone, one per line, on a fresh
line, in one undo step.

The cases are the paste rules of the plan (prototype og\\v017_input\\r4_proto.py): an offscreen QApplication with the
real clipboard, ``QTest.keyClick(box, Key_V, Ctrl)``; checked: the whole text, the cursor's (block, column, at end),
one more undo step and one Ctrl+Z giving the text back.  L1 / L2 / L3 are three different links.  Also: Shift+Insert,
``paste()`` (the context menu's 粘贴), the 粘贴 button then Ctrl+V, the clipboard watch, a drop on the viewport, the
subscription window's 添加 box pasted into twice.  ``router.resolve_short`` is replaced in every test (no network).
"""
from __future__ import annotations

import time

import pytest
from PySide6.QtCore import QMimeData, QPointF, QUrl, Qt
from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent, QGuiApplication, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cozone.core import router
from cozone.core.settings import Settings
from cozone.gui import bulk_input as BI
from cozone.gui import main_window as mw
from cozone.gui.bulk_input import LinkInput, PasteResult
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

L1 = "https://www.instagram.com/nasa/"
L2 = "https://www.instagram.com/esa/"
L3 = "https://x.com/someone/status/1700000000000000001"
L4 = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(router, "resolve_short", lambda url, proxy=None, timeout=15: url)


@pytest.fixture
def ed():
    e = LinkInput()
    e.resize(700, 200)
    e.show()
    e.setFocus()
    QApplication.processEvents()
    e.results = []
    e.pasted.connect(e.results.append)
    e.files = []
    e.files_dropped.connect(e.files.append)
    yield e
    e.close()
    e.deleteLater()


def reset(e, text="", pos=None):
    e.setPlainText(text)
    c = e.textCursor()
    c.setPosition(len(text.encode("utf-16-le")) // 2 if pos is None else pos)
    e.setTextCursor(c)
    QApplication.processEvents()


def ctrl_v(e, text):
    QGuiApplication.clipboard().setText(text)
    QTest.keyClick(e, Qt.Key_V, Qt.ControlModifier)
    QApplication.processEvents()


def cur(e):
    c = e.textCursor()
    return c.blockNumber(), c.positionInBlock(), c.atEnd()


def pasted_once(e, before: str, steps_before: int) -> None:
    """The paste was one edit block: one Ctrl+Z gives ``before`` back, Ctrl+Y redoes it.  (``availableUndoSteps``
    counts every command inside a block - a paste of text with line breaks is several - so it only has to grow.)"""
    after = e.toPlainText()
    assert e.document().availableUndoSteps() > steps_before
    QTest.keyClick(e, Qt.Key_Z, Qt.ControlModifier)
    QApplication.processEvents()
    assert e.toPlainText() == before
    QTest.keyClick(e, Qt.Key_Y, Qt.ControlModifier)
    QApplication.processEvents()
    assert e.toPlainText() == after


def paste_checked(e, text, want: str, at: tuple) -> None:
    """Ctrl+V of ``text``: the box holds ``want``, the cursor is at ``at``, and it was one undo step."""
    before, steps = e.toPlainText(), e.document().availableUndoSteps()
    ctrl_v(e, text)
    assert (e.toPlainText(), cur(e)) == (want, at)
    pasted_once(e, before, steps)


# ====================================================================== the rules
def test_empty_box_then_a_second_paste(ed):
    reset(ed)
    paste_checked(ed, L1, L1 + "\n", (1, 0, True))
    reset(ed, L1 + "\n")
    paste_checked(ed, L2, f"{L1}\n{L2}\n", (2, 0, True))


def test_the_cursor_inside_a_link_never_splits_it(ed):
    reset(ed, L1, pos=len("https://www.instagram.com/"))
    paste_checked(ed, L2, f"{L1}\n{L2}\n", (2, 0, True))


def test_the_cursor_in_the_middle_of_the_first_line(ed):
    reset(ed, f"{L1}\n{L3}", pos=5)
    paste_checked(ed, L2, f"{L1}\n{L2}\n{L3}", (2, 0, False))


def test_the_cursor_at_the_start_of_a_line(ed):
    reset(ed, f"{L1}\n{L3}", pos=len(L1) + 1)
    paste_checked(ed, L2, f"{L1}\n{L2}\n{L3}", (2, 0, False))


def test_mixed_separators_and_glued_links(ed):
    reset(ed)
    paste_checked(ed, f"{L1}, {L2}，{L3}", f"{L1}\n{L2}\n{L3}\n", (3, 0, True))
    reset(ed)
    paste_checked(ed, f"{L1}{L2}{L3}", f"{L1}\n{L2}\n{L3}\n", (3, 0, True))


def test_share_texts_pasted_three_times(ed):
    reset(ed)
    ctrl_v(ed, "7.94 复制打开抖音，看看【某某的作品】太空视角的地球 # 宇宙  "
               "https://v.douyin.com/iAbCdEf/ W@q.Fb 11/15 oyu:/")
    ctrl_v(ed, "【某某的笔记】标题 😆 AbCdEfGhIj http://xhslink.com/a/AbCdEfGhIj，复制本条信息，打开【小红书】App查看精彩内容！")
    ctrl_v(ed, "【太空视角看地球-哔哩哔哩】 https://b23.tv/AbCdEfG")
    assert ed.toPlainText() == ("https://v.douyin.com/iAbCdEf/\nhttp://xhslink.com/a/AbCdEfGhIj\n"
                                "https://b23.tv/AbCdEfG\n")
    assert cur(ed) == (3, 0, True)


def test_a_selection_is_replaced(ed):
    reset(ed, L1)
    ed.selectAll()
    paste_checked(ed, L2, L2 + "\n", (1, 0, True))
    reset(ed, f"{L1}\n{L3}")
    c = ed.textCursor()
    c.setPosition(0)
    c.movePosition(QTextCursor.EndOfBlock, QTextCursor.KeepAnchor)
    ed.setTextCursor(c)
    paste_checked(ed, L2, f"{L2}\n{L3}", (1, 0, False))


def test_emoji_before_the_cursor(ed):
    reset(ed, "😀 " + L1)
    paste_checked(ed, L2, f"😀 {L1}\n{L2}\n", (2, 0, True))


def test_a_paste_without_links_is_qts_own(ed):
    reset(ed, "https://x.com/", pos=len("https://x.com/"))
    ctrl_v(ed, "nasa")
    assert ed.toPlainText() == "https://x.com/nasa" and cur(ed) == (0, 18, True)
    assert ed.results == []


def test_repeats_are_left_out_and_counted(ed):
    reset(ed)
    ctrl_v(ed, L1)
    steps = ed.document().availableUndoSteps()
    ctrl_v(ed, L1)
    assert ed.toPlainText() == L1 + "\n" and ed.results[-1] == PasteResult(dup=1, duplicate_editor=(L1,))
    assert ed.document().availableUndoSteps() == steps                 # (nothing changed: no undo step)
    ctrl_v(ed, "https://instagram.com/nasa")                           # another spelling
    assert ed.toPlainText() == L1 + "\n" and ed.results[-1].dup == 1
    ctrl_v(ed, f"{L2}\n{L2}\n{L1}")
    assert ed.toPlainText() == f"{L1}\n{L2}\n" and ed.results[-1] == PasteResult(
        links=1, dup=2, duplicate_input=(L2,), duplicate_editor=(L1,))
    ctrl_v(ed, "https://x.com/nasa")
    ctrl_v(ed, "https://x.com/nasa_fan")                               # a prefix is not a repeat
    assert ed.toPlainText().splitlines()[-2:] == ["https://x.com/nasa", "https://x.com/nasa_fan"]
    ctrl_v(ed, "https://twitter.com/NASA/")                            # x.com / twitter.com, case, slash
    assert ed.results[-1] == PasteResult(dup=1, duplicate_editor=('https://twitter.com/NASA/',))
    ctrl_v(ed, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    ctrl_v(ed, "youtu.be/dQw4w9WgXcQ")
    assert ed.results[-1] == PasteResult(dup=1, duplicate_editor=('https://youtu.be/dQw4w9WgXcQ',))


def test_a_bad_link_never_raises(ed):
    reset(ed)
    ctrl_v(ed, "see http://[x and https://x.com/nasa")
    assert "https://x.com/nasa" in ed.toPlainText().splitlines()


def test_after_shift_enter(ed):
    reset(ed, L1)
    QTest.keyClick(ed, Qt.Key_Return, Qt.ShiftModifier)
    assert "\u2028" not in ed.toPlainText() and ed.toPlainText() == L1 + "\n"
    QTest.keyClick(ed, Qt.Key_Enter, Qt.ShiftModifier | Qt.KeypadModifier)
    assert ed.toPlainText() == L1 + "\n\n" and ed.document().blockCount() == 3
    reset(ed, L1)
    QTest.keyClick(ed, Qt.Key_Return, Qt.ShiftModifier)
    ctrl_v(ed, L2)
    assert ed.toPlainText() == f"{L1}\n{L2}\n"


def test_three_hundred_lines_go_in_as_they_are(ed):
    reset(ed, L1)
    big = "\n".join(f"https://www.instagram.com/p/C{i:010d}/" for i in range(300))
    before, steps = ed.toPlainText(), ed.document().availableUndoSteps()
    t0 = time.perf_counter()
    ctrl_v(ed, big)
    dt = time.perf_counter() - t0
    lines = ed.toPlainText().split("\n")
    assert (len(lines), lines[0], lines[1], lines[-2], lines[-1]) == \
        (302, L1, "https://www.instagram.com/p/C0000000000/", "https://www.instagram.com/p/C0000000299/", "")
    assert cur(ed) == (301, 0, True) and ed.results[-1].big
    pasted_once(ed, before, steps)
    ctrl_v(ed, L2)
    assert ed.toPlainText().split("\n")[-2:] == [L2, ""]
    assert dt < 2.0, dt                                                 # (a sanity bound, not the benchmark)


def test_place_links_takes_300_lines_quickly(ed):
    reset(ed)
    text = "\n".join(f"看看 https://www.instagram.com/u{i}/ 这个" for i in range(150))     # (below the big rule)
    t0 = time.perf_counter()
    res = ed.place_links(text)
    dt = time.perf_counter() - t0
    assert res == PasteResult(links=150) and len(ed.toPlainText().splitlines()) == 150
    assert dt < 1.0, dt


def test_the_box_limits_count_the_whole_box(ed, monkeypatch):
    monkeypatch.setattr(BI, "MAX_PASTE_LINES", 3)
    told = []
    ed.rejected.connect(told.append)
    reset(ed, f"{L1}\n{L2}\n{L3}")
    ctrl_v(ed, L4)
    assert ed.toPlainText() == f"{L1}\n{L2}\n{L3}" and told and ed.results[-1:] != [PasteResult(links=1)]


# ====================================================================== the other ways in
def test_shift_insert_and_the_context_menu_paste(ed):
    reset(ed, L1)
    QGuiApplication.clipboard().setText(L2)
    QTest.keyClick(ed, Qt.Key_Insert, Qt.ShiftModifier)
    QApplication.processEvents()
    assert ed.toPlainText() == f"{L1}\n{L2}\n" and cur(ed) == (2, 0, True)
    QGuiApplication.clipboard().setText(L3)
    ed.paste()                                                          # (what 粘贴 in the context menu calls)
    assert ed.toPlainText() == f"{L1}\n{L2}\n{L3}\n" and cur(ed) == (3, 0, True)


def _drop(widget, mime, pos=None):
    pt = QPointF(10, 10) if pos is None else QPointF(*pos)
    acts = Qt.CopyAction | Qt.MoveAction
    for ev in (QDragEnterEvent(pt.toPoint(), acts, mime, Qt.LeftButton, Qt.NoModifier),
               QDragMoveEvent(pt.toPoint(), acts, mime, Qt.LeftButton, Qt.NoModifier),
               QDropEvent(pt, acts, mime, Qt.LeftButton, Qt.NoModifier)):
        QApplication.sendEvent(widget, ev)
    QApplication.processEvents()


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_a_drop_on_the_viewport(ed):
    reset(ed, L1)
    m = QMimeData()
    m.setText(L2)
    _drop(ed.viewport(), m, (ed.cursorRect().center().x(), ed.cursorRect().center().y()))
    assert ed.toPlainText() == f"{L1}\n{L2}\n"
    m = QMimeData()
    m.setText(L3)
    m.setUrls([QUrl(L3)])                                               # a browser drag: text/plain + text/uri-list
    ed.moveCursor(QTextCursor.End)
    _drop(ed.viewport(), m, (ed.cursorRect().center().x(), ed.cursorRect().center().y()))
    assert ed.toPlainText().splitlines() == [L1, L2, L3]
    reset(ed, L1)
    m = QMimeData()
    m.setUrls([QUrl.fromLocalFile(r"C:\tmp\links.txt"), QUrl.fromLocalFile(r"C:\tmp\a.torrent")])
    _drop(ed.viewport(), m)
    assert ed.toPlainText() == L1
    assert [p.replace("/", "\\") for p in ed.files[-1]] == [r"C:\tmp\links.txt", r"C:\tmp\a.torrent"]


def test_paste_at_end_keeps_an_editing_cursor(ed):
    reset(ed, L1)
    assert ed.paste_at_end(L2) == PasteResult(links=1)
    assert ed.toPlainText() == f"{L1}\n{L2}\n" and cur(ed) == (2, 0, True)
    reset(ed, f"{L1}\n{L3}", pos=3)
    before, steps = ed.toPlainText(), ed.document().availableUndoSteps()
    ed.paste_at_end(L2)
    assert ed.toPlainText() == f"{L1}\n{L3}\n{L2}\n" and cur(ed) == (0, 3, False)
    pasted_once(ed, before, steps)


# ====================================================================== in the main window
@pytest.fixture
def win(fresh_appdata, og_tmp):
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    s.max_tasks = 0
    w = MainWindow(s)
    w._set_paused(True)
    w.show()
    QApplication.processEvents()
    yield w
    w.hide()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def test_the_paste_button_then_ctrl_v(win):
    w = win
    QGuiApplication.clipboard().setText("看这个 " + L1)
    w._paste()
    QApplication.processEvents()
    assert w.input.toPlainText() == L1 + "\n" and w.input.hasFocus() and cur(w.input) == (1, 0, True)
    ctrl_v(w.input, L2)
    assert w.input.toPlainText() == f"{L1}\n{L2}\n"
    QGuiApplication.clipboard().setText("没有链接的文字")
    w._paste()
    assert w.input.toPlainText() == f"{L1}\n{L2}\n" and w.notices.current == "剪贴板里没有链接"
    QGuiApplication.clipboard().setText(L1)
    w._paste()
    assert w.input.toPlainText() == f"{L1}\n{L2}\n" and w.notices.current == "这个链接已经在输入框里了"
    QGuiApplication.clipboard().setText(f"{L3}\n{L3}\nhttps://instagram.com/esa")
    ctrl_v(w.input, QGuiApplication.clipboard().text())
    assert w.input.toPlainText() == f"{L1}\n{L2}\n{L3}\n" and w.notices.current == "已去掉 2 个重复的链接"


def test_the_clipboard_watch_appends_on_its_own_line(win):
    w = win
    w.s.watch_clipboard = True
    w.input.setPlainText(L1)
    QGuiApplication.clipboard().setText(L2)
    w._on_clipboard()
    QApplication.processEvents()
    assert w.input.toPlainText() == f"{L1}\n{L2}\n"
    ctrl_v(w.input, L3)
    assert w.input.toPlainText() == f"{L1}\n{L2}\n{L3}\n"


def test_the_subscription_add_box_pasted_into_twice(win, monkeypatch):
    w = win
    w._open_subscriptions()
    dlg = w._subs_dlg
    box = dlg.add_box
    assert isinstance(box, LinkInput)
    box.setFocus()
    ctrl_v(box, "https://www.instagram.com/nasa/")
    ctrl_v(box, "https://www.instagram.com/esa/")
    assert box.toPlainText() == "https://www.instagram.com/nasa/\nhttps://www.instagram.com/esa/\n"
    box.clear()
    ctrl_v(box, "https://www.instagram.com/nasa/https://x.com/nasa")     # (glued: two subscriptions)
    assert box.toPlainText().splitlines() == ["https://www.instagram.com/nasa/", "https://x.com/nasa"]
    dlg._add_from_box()
    assert len(w.subs) == 2
    dlg.close()
