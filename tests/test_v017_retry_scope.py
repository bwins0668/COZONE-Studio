"""v0.17 「重试失败」 queues only what may work now (task_display.retry_skip / retryable): network, rate limits, this
machine, a lost worker, unknown causes, a 需要登录 whose platform carries a login now, a 需要验证 whose hold is lifted.
Private / deleted / unsupported tasks, an unsolved verification, a soft block while its platform cools down and a
需要登录 without a login are left and named, with 「仍然全部重试」.  The toolbar, the 更多 menu and the platform chip's
menu act alike; the first-login gate still holds an anonymous 抖音 / 小红书 listing."""
from __future__ import annotations

import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import task_display as TD
from cozone.core.models import TaskSpec
from cozone.core.scheduler import DONE, FAILED, NEED_LOGIN, NEED_VERIFY, PAUSED, QUEUED
from cozone.core.settings import Settings
from cozone.core.task_state import TaskState
from cozone.gui import main_window as mw
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def win(app, fresh_appdata, og_tmp):
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), False, False
    w = mw.MainWindow(s)
    w._set_paused(True)
    yield w
    w.sched.shutdown()
    w._save_tasks(force=True)
    if w._indexer is not None:
        w._indexer.stop()


# (name, platform, status, error_kind, error_reason, queued again by default)
ROWS = [
    ("network", "instagram", FAILED, "transient", "", True),
    ("rate-limit", "instagram", FAILED, "rate_limited", "", True),
    ("this-machine", "instagram", FAILED, "local", "", True),
    ("unknown", "instagram", FAILED, "", "", True),
    ("worker-lost", "instagram", FAILED, "transient", "process_lost", True),
    ("private", "instagram", FAILED, "permanent", "private", False),
    ("deleted", "instagram", FAILED, "permanent", "", False),
    ("unsupported", "weibo", FAILED, "unsupported", "", False),
    ("soft-block-cooling", "instagram", FAILED, "rate_limited", "soft_block", False),
    ("verify-held", "xiaohongshu", NEED_VERIFY, "need_verify", "challenge", False),
    ("verify-lifted", "douyin", NEED_VERIFY, "need_verify", "challenge", True),
    ("login-logged-in", "x", NEED_LOGIN, "need_login", "", True),
    ("login-no-login", "threads", NEED_LOGIN, "need_login", "login_expired", False),
]
URLS = {"instagram": "https://www.instagram.com/u{i}/", "weibo": "https://weibo.com/u/{i}",
        "xiaohongshu": "https://www.xiaohongshu.com/user/profile/5f00000000000000000000{i:02d}",
        "douyin": "https://www.douyin.com/user/MS4wLjABAAAA{i}", "x": "https://x.com/u{i}/status/{i}",
        "threads": "https://www.threads.com/@u{i}"}


def _add(w, platform, i, status, kind="", reason=""):
    st = w.sched.add(TaskSpec(url=URLS[platform].format(i=i), platform=platform, kind="profile",
                              out_dir=w.s.out_dir))
    st.status, st.error_kind, st.error_reason, st.ended = status, kind, reason, time.time()
    w.bridge.changed.emit(st)
    return st


def _setup(w, monkeypatch):
    """Instagram cools down, 小红书 is held for a verification, X carries a login, Threads none."""
    monkeypatch.setattr(type(w), "_gate_retry_note", lambda self, t: "")
    monkeypatch.setattr(type(w), "_login_in_use", lambda self, p: p in ("x", "instagram"))
    monkeypatch.setattr(w.sched, "held_platforms", lambda: {"xiaohongshu": {"since": 1.0}})
    w.sched.cooldown_until["instagram"] = w.sched.clock() + 900
    rows = {name: _add(w, p, i, status, kind, reason) for i, (name, p, status, kind, reason, _ok) in enumerate(ROWS)}
    QApplication.processEvents()
    return rows


def test_retry_skip_table():
    """The pure rule, one row per error kind / reason."""
    held = {"xiaohongshu"}
    cooling = {"instagram"}
    logged = {"x", "instagram"}
    for name, p, status, kind, reason, ok in ROWS:
        st = TaskState(TaskSpec(url=URLS[p].format(i=1), platform=p, kind="profile", out_dir="."))
        st.status, st.error_kind, st.error_reason = status, kind, reason
        assert TD.retryable(st, p in logged, held=p in held, cooling=p in cooling) is ok, name
    st = TaskState(TaskSpec(url=URLS["x"].format(i=1), platform="x", kind="single", out_dir="."))
    for status in (DONE, QUEUED, PAUSED):
        st.status = status
        assert not TD.retryable(st, True), "only failed rows are retried"
    st.status, st.error_kind = FAILED, "permanent"
    assert TD.retry_skip(st, True) == "manual" and TD.RETRY_SKIP_LABELS["manual"] == "需手动处理"


def test_retry_failed_queues_exactly_the_rows_that_may_work(win, monkeypatch):
    w = win
    rows = _setup(w, monkeypatch)
    n = w._retry_failed_scoped()
    queued = {name for name, st in rows.items() if st.status == QUEUED}
    assert queued == {name for name, *_x, ok in ROWS if ok}, queued
    assert n == len(queued) == 7
    assert w.notices.current == ("已重新排队 7 个；跳过 5 个（私密 1 · 不支持 1 · 待验证 1 · 冷却中 1 · 需手动处理 1）、"
                                 "1 个需要登录（右键「登录 Threads 并重试」）")
    assert w.notices.action_labels == ["仍然全部重试"]
    # 「仍然全部重试」: the ones left too
    assert w.notices.trigger_action(0)
    QApplication.processEvents()
    assert all(st.status == QUEUED for st in rows.values())


def test_toolbar_more_menu_and_chip_menu_act_alike(win, monkeypatch):
    w = win
    rows = _setup(w, monkeypatch)
    # the 更多 menu's 重试全部失败
    w._fill_more_menu()
    act = next(a for a in w.more_menu.actions() if a.text() == "重试全部失败")
    act.trigger()
    QApplication.processEvents()
    assert rows["private"].status == FAILED and rows["network"].status == QUEUED
    assert rows["login-no-login"].status == NEED_LOGIN
    # the chip menu path (a platform's failed rows): the same rule
    more = _add(w, "instagram", 50, FAILED, "permanent", "private")
    other = _add(w, "instagram", 51, FAILED, "transient", "")
    assert w._retry_failed([more, other]) == 1
    assert more.status == FAILED and other.status == QUEUED
    assert w.notices.current.startswith("已重新排队 1 个；跳过 1 个（私密 1）")


def test_nothing_retryable_says_so(win, monkeypatch):
    w = win
    monkeypatch.setattr(type(w), "_gate_retry_note", lambda self, t: "")
    monkeypatch.setattr(type(w), "_login_in_use", lambda self, p: False)
    a = _add(w, "instagram", 1, FAILED, "permanent", "private")
    b = _add(w, "instagram", 2, NEED_LOGIN, "need_login", "")
    assert w._retry_failed() == 0
    assert (a.status, b.status) == (FAILED, NEED_LOGIN)
    assert w.notices.current == ("没有可以直接重试的任务；跳过 1 个（私密 1）、"
                                 "1 个需要登录（右键「登录 Instagram 并重试」）")
    w._retry_failed(everything=True)
    assert (a.status, b.status) == (QUEUED, QUEUED)


def test_the_first_login_gate_still_holds(win, monkeypatch):
    """An anonymous 抖音 listing retried while the first-login choice waits: re-queued and paused (v0.13 gate)."""
    from cozone.gui import mw_subscriptions as MS

    w = win
    dy = _add(w, "douyin", 2, FAILED, "transient", "")
    ig = _add(w, "instagram", 3, FAILED, "transient", "")
    w._gates()["douyin"] = {"tasks": set(), "subs": [], "at": time.time()}
    monkeypatch.setattr(type(w), "_login_in_use", lambda self, p: p == "douyin")
    monkeypatch.setattr(type(w), "_gate_notice", lambda self, p, got=None: None)
    assert w._retry_failed() == 2
    assert ig.status == QUEUED
    assert dy.status == PAUSED and dy.message in MS.GATE_WAIT_NOTES, (dy.status, dy.message)
