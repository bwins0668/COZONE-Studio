"""v0.11 ``ErrorKind.NEED_VERIFY`` (a logged-in run hit a human verification) is handled like 需要登录, offline:

* scheduler (real ``_run`` / ``_finish``, worker faked): status 需要验证, never retried automatically, never a
  cooldown or a "platform change"; a ``need_verify`` error anywhere in an attempt decides the outcome unless
  NEED_LOGIN came last; a partial run keeps its files (DONE, error_kind need_verify); verification words without
  the kind stay an ordinary retried failure
* task table: label, colour, the 需要验证 status filter, the status-bar count, 重试全部失败 and the
  「登录 … 后重试」 entry of the context menu
* subscription bookkeeping (``last_error_kind`` need_verify) and the health / subscription texts
"""
from __future__ import annotations

import pytest
from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtWidgets import QApplication

from cozone.core import health as H
from cozone.core import scheduler as S
from cozone.core.errors import ErrorKind, NeedVerifyError
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.settings import Settings
from cozone.core.subscriptions import ERROR_KIND_LABELS, kind_label
from cozone.core.worker import error_event_for
from cozone.gui import main_window as mw
from cozone.gui import mw_tasks as mwt
from cozone.gui import task_model as TM
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

XHS = "https://www.xiaohongshu.com/user/profile/5f3c1a2b0000000001001234"
VERIFY_MSG = "小红书要求人工验证（461）"
VERIFY_EV = {"t": "error", **error_event_for(NeedVerifyError(VERIFY_MSG))}
DONE_EV = {"t": "done", "ok": 0, "skip": 0, "fail": 0, "incomplete": False}


def _spec(out_dir: str, url: str = XHS) -> TaskSpec:
    return TaskSpec(url=url, platform="xiaohongshu", kind="profile", out_dir=out_dir, options=TaskOptions())


# ====================================================================== scheduler
@pytest.fixture
def run_sched(monkeypatch, og_tmp, fresh_appdata):
    """``sched.run(st, events)`` drives one attempt through the real ``_run`` / ``_finish`` with the worker faked
    at the module seams (as in test_audit2_core.py).  Automatic retries are on (2), the queue is paused."""
    box = {"events": []}

    class _Proc:
        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(S, "spawn_worker", lambda job=None: _Proc())
    monkeypatch.setattr(S, "feed_spec", lambda proc, spec: None)
    monkeypatch.setattr(S, "iter_events", lambda proc: iter(list(box["events"])))
    sched = S.Scheduler(lambda: (1, {}), lambda st: None, auto_retry=lambda: 2)
    sched.set_paused(True)
    sched.calls = []
    sched.check_updates = lambda: True
    sched.apply_updates = lambda: sched.calls.append(1) or {}

    def run(st, events):
        box["events"] = events
        st.status = S.RUNNING
        sched._run(st)

    sched.run = run
    try:
        yield sched
    finally:
        sched.shutdown()


def test_need_verify_ends_as_need_verify_and_is_never_retried(run_sched, og_tmp):
    s = run_sched
    st = s.add(_spec(str(og_tmp)))
    s.run(st, [VERIFY_EV, DONE_EV])
    assert (st.status, st.error_kind, st.message) == (S.NEED_VERIFY, "need_verify", VERIFY_MSG)
    assert st.retries == 0 and st.not_before == 0 and not st.unfinished
    assert S.STATUS_LABELS[S.NEED_VERIFY] == "需要验证" and S.NEED_VERIFY not in S.FINISHED_STATUSES
    assert s.cooldown_until == {} and s._failures == {} and s.calls == [], "no cooldown, no platform change"
    back = S.TaskState.from_dict(st.to_dict())
    assert (back.status, back.error_kind) == (S.NEED_VERIFY, "need_verify"), "tasks.json keeps it"
    s.retry(st.id)                                           # 重试 by hand works like for any failure
    assert st.status == S.QUEUED and st.error_kind == ""


@pytest.mark.parametrize("later, status, kind", [
    ({"t": "error", "msg": "ConnectionError: reset", "kind": "transient"}, S.NEED_VERIFY, "need_verify"),
    ({"t": "error", "msg": "HTTP 429", "kind": "rate_limited"}, S.NEED_VERIFY, "need_verify"),
    ({"t": "error", "msg": "登录已失效", "kind": "need_login", "need_login": True}, S.NEED_LOGIN, "need_login"),
], ids=["then-transient", "then-rate-limited", "then-need-login"])
def test_a_verification_anywhere_in_the_attempt_decides_it(run_sched, og_tmp, later, status, kind):
    s = run_sched
    st = s.add(_spec(str(og_tmp)))
    s.run(st, [VERIFY_EV, later, DONE_EV])
    assert (st.status, st.error_kind, st.retries) == (status, kind, 0), st.message
    assert s.cooldown_until == {} and s.throttle == {}, "a verification is no rate limit"


def test_need_verify_flag_without_kind_counts_too(run_sched, og_tmp):
    s = run_sched
    st = s.add(_spec(str(og_tmp)))
    s.run(st, [{"t": "error", "msg": "滑块", "kind": None, "need_verify": True}, DONE_EV])
    assert (st.status, st.error_kind) == (S.NEED_VERIFY, "need_verify")


def test_partial_run_keeps_its_files_like_need_login(run_sched, og_tmp):
    s = run_sched
    st = s.add(_spec(str(og_tmp)))
    path = str(og_tmp / "xiaohongshu" / "u" / "20240101_abc_1.jpg")
    s.run(st, [{"t": "file", "status": "ok", "path": path, "msg": ""}, VERIFY_EV,
               {"t": "done", "ok": 1, "skip": 0, "fail": 0, "incomplete": True}])
    assert (st.status, st.error_kind, st.retries) == (S.DONE, "need_verify", 0)
    assert st.incomplete and st.message.startswith(S.INCOMPLETE_PREFIX + "完成：新下载 1"), st.message


def test_verification_words_without_the_kind_stay_an_ordinary_failure(run_sched, og_tmp):
    s = run_sched
    st = s.add(_spec(str(og_tmp)))
    s.run(st, [{"t": "error", "msg": "请完成滑块验证 captcha"}, DONE_EV])
    assert st.status == S.QUEUED and st.retries == 1, "keyword fallback never yields NEED_VERIFY: retried"


def test_texts_for_need_verify():
    assert kind_label("need_verify") == kind_label(ErrorKind.NEED_VERIFY) == "需要验证"
    assert ERROR_KIND_LABELS["need_verify"] == "需要验证"
    assert H.kind_text("need_verify") == "需要验证"
    r = H.ProbeResult(False, ErrorKind.NEED_VERIFY.value, "滑块")
    assert H.failure_text("xiaohongshu", r).startswith("小红书 探针失败（需要验证），该平台要求人工验证")


# ====================================================================== GUI
@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def win(app, fresh_appdata, og_tmp):
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    s.max_tasks = 0                              # nothing may start
    w = MainWindow(s)
    w._set_paused(True)
    yield w
    w._health_timer.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


class _Menu(mw.QMenu):
    """A QMenu whose exec() returns at once and remembers the last built menu."""
    last = None

    def exec(self, *a, **k):
        _Menu.last = self
        return None


def _verify_task(w, url: str = XHS):
    st = w.sched.add(_spec(w.s.out_dir, url))
    st.status = S.RUNNING
    w.sched._finish(st, [VERIFY_MSG], False, kind=ErrorKind.NEED_VERIFY)
    QApplication.processEvents()
    assert st.status == S.NEED_VERIFY
    return st


def test_task_table_treats_need_verify_like_need_login(win, monkeypatch):
    w = win
    st = _verify_task(w)
    row = w.model._index[st.id]
    assert w.model.data(w.model.index(row, TM.COL_STATUS)) == "需要验证"
    col = w.model.data(w.model.index(row, TM.COL_STATUS), Qt.ForegroundRole)
    assert col == TM.status_color(S.NEED_LOGIN) and col.isValid(), "the same amber as 需要登录"
    # status filter: its own entry right after 需要登录
    labels = [w.filter_status.itemText(k) for k in range(w.filter_status.count())]
    assert labels.index("需要验证") == labels.index("需要登录") + 1
    w.filter_status.setCurrentIndex(labels.index("需要验证"))
    assert w.proxy.rowCount() == 1
    w.filter_status.setCurrentIndex(labels.index("需要登录"))
    assert w.proxy.rowCount() == 0
    w.filter_clear.click()
    # status bar
    w._update_status()
    assert "1 个任务需要验证（右键任务「处理验证」）" in w.status_text
    # context menu: 重试 is enabled and 「登录 小红书 后重试」 is offered
    sm = w.table.selectionModel()
    sm.select(w.proxy.mapFromSource(w.model.index(row, 0)), QItemSelectionModel.Select | QItemSelectionModel.Rows)
    QApplication.processEvents()
    monkeypatch.setattr(mwt, "QMenu", _Menu)
    w._context_menu(w.table.viewport().rect().center())
    acts = {a.text().split("\t")[0]: a for a in _Menu.last.actions() if not a.isSeparator()}
    assert acts["重试"].isEnabled() and "登录 小红书 后重试" in acts, list(acts)
    # 重试全部失败 leaves it while its verification waits (v0.17); 「仍然全部重试」 of the notice re-queues it
    w._retry_failed()
    QApplication.processEvents()
    assert st.status == S.NEED_VERIFY and "仍然全部重试" in w.notices.action_labels, w.notices.current
    w.notices.trigger_action(w.notices.action_labels.index("仍然全部重试"))
    QApplication.processEvents()
    assert st.status == S.QUEUED
    w._update_status()
    assert "需要验证" not in w.status_text


def test_subscription_records_need_verify(win):
    w = win
    w.subs.add(XHS)
    sub = w.subs.find(XHS)
    st = _verify_task(w)
    assert (sub.last_ok, sub.fail_streak, sub.last_error_kind) == (False, 1, "need_verify")
    assert sub.last_error == VERIFY_MSG
    # a task restored without error_kind still records need_verify from its status
    st.status, st.error_kind = S.QUEUED, ""
    w.bridge.changed.emit(st)
    QApplication.processEvents()
    st.status, st.message = S.NEED_VERIFY, "需要验证"
    w.bridge.changed.emit(st)
    QApplication.processEvents()
    assert (sub.fail_streak, sub.last_error_kind) == (2, "need_verify")
