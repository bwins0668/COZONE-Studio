"""v0.17 contract step, C14: the two questions of the 订阅 window really open again.

v0.16 gave the task list a ``_confirm(title, text, ok_text, danger=False)``; the main window found that one first,
so 「修改链接」 to another account and the 「文件夹改名」 question after it - both asked with
``_confirm(title, text)`` - raised TypeError.  The 订阅 window's question is ``_confirm_sub`` now.  The older tests
replace it with a lambda (as they replaced ``_confirm``); the tests here do not: the real question opens and a timer
answers it.

Other test modules of the same process replace ``QMessageBox.question`` for good (``qt_helpers.silence_message_boxes``
answers 是 without a box).  ``_a_question_that_opens`` puts a question that really opens back for these tests.
"""
from __future__ import annotations

import inspect
from pathlib import Path

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from cozone.core import relocate
from cozone.core.settings import Settings
from cozone.gui import mw_subscriptions as MS
from cozone.gui import mw_tasks
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

OLD, NEW = "https://x.com/oldname", "https://x.com/NewName"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _ask(parent, title, text, buttons=QMessageBox.Yes | QMessageBox.No, default=QMessageBox.NoButton):
    """What ``QMessageBox.question`` does: a modal question box over ``parent``, the clicked button as the answer."""
    box = QMessageBox(QMessageBox.Question, title, text, buttons, parent)
    if default != QMessageBox.NoButton:
        box.setDefaultButton(default)
    try:
        return QMessageBox.StandardButton(box.exec())
    finally:
        box.deleteLater()


@pytest.fixture(autouse=True)
def _a_question_that_opens(monkeypatch):
    """``QMessageBox.question`` opens a box in these tests, whatever ran before in this process: Qt's own static
    method when it is still there, else (a Python stand-in took its place) one that does the same."""
    if inspect.isfunction(QMessageBox.question):
        monkeypatch.setattr(QMessageBox, "question", staticmethod(_ask))


@pytest.fixture()
def win(app, fresh_appdata, og_tmp):
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), False, False
    w = MainWindow(s)
    w._set_paused(True)
    yield w
    w._health_timer.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def _answer_questions(seen: list, answers: dict, tries: int = 500) -> None:
    """Answer the modal questions that open from now on by their window title (``answers``: title -> button), each
    once; ``seen`` gets ``(title, text, parent)``.  A question nobody answers is closed when the tries run out, so a
    failing test never waits for a click."""
    def look(left: int) -> None:
        box = QApplication.activeModalWidget()
        if isinstance(box, QMessageBox):
            title = box.windowTitle()
            if title in answers and title not in [t for t, _text, _p in seen]:
                seen.append((title, box.text(), box.parentWidget()))
                box.button(answers[title]).click()
            elif left <= 0:
                box.reject()
        if left > 0 and len(seen) < len(answers):
            QTimer.singleShot(10, lambda: look(left - 1))

    QTimer.singleShot(0, lambda: look(tries))


def test_the_two_mixins_keep_their_own_questions():
    assert MainWindow._confirm is mw_tasks.TasksMixin._confirm
    assert MainWindow._confirm_sub is MS.SubscriptionsMixin._confirm_sub
    assert "_confirm" not in vars(MS.SubscriptionsMixin), "the name the task list took in v0.16"
    assert list(inspect.signature(MS.SubscriptionsMixin._confirm_sub).parameters) == ["self", "title", "text"]
    assert list(inspect.signature(MainWindow._confirm).parameters) == ["self", "title", "text", "ok_text", "danger"]
    src = Path(MS.__file__).read_text("utf-8")
    assert src.count("self._confirm_sub(") == 2 and "self._confirm(" not in src


def test_relink_to_another_account_really_asks_and_no_keeps_the_link(win):
    w = win
    sub, _ = w.subs.add(OLD)
    seen: list = []
    _answer_questions(seen, {"修改链接": QMessageBox.No})
    msg = w._relink_subscription(sub, NEW)              # (raised TypeError in v0.16.0)
    assert msg == MS.RELINK_CANCELLED
    assert (sub.key, sub.url, sub.ident) == ("x:profile:oldname", OLD, "oldname") and len(w.subs) == 1
    assert [(t, text) for t, text, _p in seen] == [("修改链接", MS.RELINK_ASK.format(old="oldname", new="NewName"))]
    assert seen[0][2] is w, "without the 订阅 window the main window is the question's parent"


def test_both_questions_open_over_the_subscriptions_window(win, monkeypatch):
    """是 to 「修改链接」 goes on to the 「文件夹改名」 question (it raised too); 否 there keeps the folder."""
    w = win
    sub, _ = w.subs.add(OLD)
    (Path(w.s.out_dir) / "x" / "oldname").mkdir(parents=True)
    monkeypatch.setattr(relocate, "rename_folder", lambda *a, **k: pytest.fail("the folder question was answered 否"))
    dlg = w._open_subscriptions()
    QApplication.processEvents()
    seen: list = []
    _answer_questions(seen, {"修改链接": QMessageBox.Yes, "文件夹改名": QMessageBox.No})
    msg = w._relink_subscription(sub, NEW)
    assert [t for t, _text, _p in seen] == ["修改链接", "文件夹改名"]
    assert all(p is dlg for _t, _text, p in seen), "both questions belong to the 订阅 window"
    assert seen[1][1] == MS.FOLDER_ASK.format(old="oldname", new="NewName")
    assert sub.key == "x:profile:newname" and msg.endswith(MS.FOLDER_KEPT.format(old="oldname"))
    assert (Path(w.s.out_dir) / "x" / "oldname").is_dir()
    dlg.close()
    QApplication.processEvents()
