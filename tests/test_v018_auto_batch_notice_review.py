"""A delayed login coalescer must not replace an automatic subscription batch's actionable result."""
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cozone.core import login_guard
from cozone.core.errors import ErrorKind
from cozone.core.scheduler import DONE, NEED_LOGIN, VERIFY_NOTICE_TITLE
from cozone.gui import mw_safety as SAF, mw_subscriptions as SUB
from test_subscriptions import app, win, _end, TH  # noqa: F401


def _automatic(w, *urls):
    for url in urls:
        w.subs.add(url)
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (len(urls), 0)
    return {st.spec.url: st for st in w.sched.tasks.values()}


def test_late_login_timer_keeps_the_batch_result_and_failed_action(win):  # noqa: F811
    w = win
    other = "https://www.threads.com/@another"
    tasks = _automatic(w, TH, other)
    _end(w, tasks[TH], NEED_LOGIN, message="需要登录")
    _end(w, tasks[other], DONE, ok=1)
    summary = w.notices.current
    assert summary.startswith(SUB.AUTO_DONE.format(subs=2, files=1))
    balloons = list(w.balloons)
    QTest.qWait(SAF.NOTICE_DELAY_MS + 100)
    assert w.notices.current == summary and w.notices.action_labels == [SUB.ACTION_FAILED]
    assert w.balloons == balloons, "the same automatic login failure must not create a delayed second balloon"
    assert w.notices.trigger_action(0)
    assert {s.url for s in w._subs_dlg.visible_subscriptions()} == {TH}
    w._subs_dlg.close()


def test_a_manual_failure_after_the_batch_still_has_its_login_action(win):  # noqa: F811
    w = win
    tasks = _automatic(w, TH)
    _end(w, tasks[TH], NEED_LOGIN, message="需要登录")
    QTest.qWait(SAF.NOTICE_DELAY_MS + 100)
    from cozone.core.models import TaskSpec
    manual = w.sched.add(TaskSpec("https://www.threads.com/@manual", "threads", "profile", w.s.out_dir))
    _end(w, manual, NEED_LOGIN, message="新的手动任务需要登录")
    QTest.qWait(SAF.NOTICE_DELAY_MS + 100)
    assert w.notices.current == "2 个 Threads 任务需要登录"
    assert w.notices.action_labels == [SAF.ACTION_LOGIN_RETRY.format(label="Threads")]


def test_a_new_challenge_on_the_reported_task_still_holds_and_notifies(win):  # noqa: F811
    w = win
    st = _automatic(w, TH)[TH]
    _end(w, st, NEED_LOGIN, message="需要登录")
    QTest.qWait(SAF.NOTICE_DELAY_MS + 100)
    w.sched._finish(st, ["新的真实 challenge"], False, kind=ErrorKind.NEED_VERIFY)
    QApplication.processEvents()
    QTest.qWait(SAF.NOTICE_DELAY_MS + 100)
    assert login_guard.held("threads") and SAF.login_kind(st) == "verify"
    assert any(e[1] == VERIFY_NOTICE_TITLE for e in w.notices.history)
    assert "处理验证" in w.notices.action_labels
