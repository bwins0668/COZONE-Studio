"""Scheduler policy for unattended operation, exercised WITHOUT worker processes.

``Scheduler._run`` is replaced by a fake that feeds a scripted outcome straight into
``Scheduler._finish`` (the status / retry / platform-policy step), so these tests are fast and
offline.  Covered: download time window (incl. overnight ranges, injected clock), exponential
retry back-off, 429 -> platform cooldown, repeated same-class failures -> one automatic
extractor update + one re-queue, permanent (``core.errors`` keyword fallback) / login failures
untouched, tasks.json compatibility; v0.12: the hidden browser's crash is retried but never a platform change.
"""
from __future__ import annotations

import threading
import time

import pytest

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec

RATE_LIMIT_MSG = "HTTP Error 429: Too Many Requests"


@pytest.fixture(autouse=True)
def _fast(monkeypatch, fresh_appdata):
    monkeypatch.setattr(S, "RETRY_DELAY", 1.0)      # back-off 1, 3, 9, 30 s; rate-limited 6, 18, 30 s


def ts(hour: int, minute: int = 0) -> float:
    """Unix time of today at hour:minute (local time), so time-of-day checks are deterministic."""
    lt = time.localtime()
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hour, minute, 0, 0, 0, -1))


class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


class FakeRuns:
    """Scripted outcomes: ``outcomes[task id or platform] = ("ok",) | ("fail", msg) | ("login", msg)``."""

    def __init__(self):
        self.outcomes: dict[str, tuple] = {}
        self.attempts: dict[str, int] = {}
        self.lock = threading.Lock()

    def __call__(self, sched: S.Scheduler, st: S.TaskState) -> None:
        with self.lock:
            self.attempts[st.id] = self.attempts.get(st.id, 0) + 1
        time.sleep(0.05)
        plan = self.outcomes.get(st.id) or self.outcomes.get(st.spec.platform) or ("ok",)
        if plan[0] == "ok":
            st.total = st.ok = 1
            sched._finish(st, [], False)
        elif plan[0] == "login":
            sched._finish(st, [plan[1]], True)
        else:
            sched._finish(st, [plan[1]], False)


def wait_for(pred, timeout: float = 10.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def spec(url: str, platform: str) -> TaskSpec:
    return TaskSpec(url=url, platform=platform, kind="single", out_dir="x")


@pytest.fixture
def make(monkeypatch):
    runs = FakeRuns()
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: runs(self, st))
    made = []

    def factory(auto_retry=1, clock=None, limits=(4, {})):
        changes = []
        s = S.Scheduler(lambda: limits, changes.append, auto_retry=lambda: auto_retry)
        s.clock = clock or Clock(ts(12, 0))
        s.last_update_time = lambda: 0.0
        s.changes = changes
        made.append(s)
        return s, runs

    yield factory
    for s in made:
        s.shutdown()


# ====================================================================== pure helpers
def test_in_window_plain_overnight_and_whole_day():
    assert S.parse_hhmm("02:30") == 150 and S.parse_hhmm("junk") == 0
    assert S.in_window("02:00", "07:00", 2 * 60) and S.in_window("02:00", "07:00", 6 * 60 + 59)
    assert not S.in_window("02:00", "07:00", 7 * 60) and not S.in_window("02:00", "07:00", 1 * 60 + 59)
    # overnight 23:00 -> 06:00
    for m, inside in ((23 * 60, True), (23 * 60 + 30, True), (0, True), (5 * 60 + 59, True),
                      (6 * 60, False), (12 * 60, False), (22 * 60 + 59, False)):
        assert S.in_window("23:00", "06:00", m) is inside, m
    assert S.in_window("05:00", "05:00", 12 * 60)      # start == end: whole day


def test_retry_delay_schedule(monkeypatch):
    monkeypatch.setattr(S, "RETRY_DELAY", 20.0)
    assert [S.retry_delay(n) for n in range(1, 7)] == [20, 60, 180, 600, 600, 600]
    assert [S.retry_delay(n, rate_limited=True) for n in range(1, 6)] == [120, 360, 600, 600, 600]
    assert S.retry_delay(0) == 20
    for m in ("HTTP 429", "Too Many Requests", "rate limit exceeded", "接口限流", "操作过于频繁"):
        assert S.is_rate_limited(m), m
    assert not S.is_rate_limited("KeyError: 'items'")


def test_error_class_normalises_ids_urls_numbers():
    a = S.error_class("KeyError: 'edge_owner' https://instagram.com/p/ABC123/ id=1001\nTraceback ...")
    b = S.error_class("KeyError: 'edge_owner'   https://instagram.com/p/XYZ999/  id=2002")
    assert a == b and a.startswith("keyerror: 'edge_owner' <url> id=#")
    assert len(S.error_class("x" * 500)) == 60
    assert S.error_class("") == "" and S.error_class(None) == ""


# ====================================================================== download window
def test_window_gates_queued_tasks_until_open(make):
    clock = Clock(ts(12, 0))
    sched, runs = make(auto_retry=0, clock=clock)
    sched.get_window = lambda: ("02:00", "07:00")
    st = sched.add(spec("https://x.com/a/status/1", "x"))
    time.sleep(1.3)                                    # > 2 scheduler ticks
    assert st.status == S.QUEUED and runs.attempts.get(st.id, 0) == 0
    assert st.message == "等待下载时段 02:00–07:00"
    assert sched.gate_text() == "等待下载时段 02:00–07:00（1 个任务）"
    assert any(c is st and c.message.startswith("等待下载时段") for c in sched.changes)
    # the window opens -> the task starts and finishes
    clock.t = ts(3, 0)
    sched._wake.set()
    assert wait_for(lambda: st.status == S.DONE), (st.status, st.message)
    assert sched.gate_text() == ""
    # overnight range through window_text(): 23:30 and 05:59 open, 06:00 and 12:00 closed
    sched.get_window = lambda: ("23:00", "06:00")
    assert sched.window_text(ts(23, 30)) == "" and sched.window_text(ts(5, 59)) == ""
    assert sched.window_text(ts(6, 0)) == "等待下载时段 23:00–06:00" and sched.window_text(ts(12, 0))
    # feature off -> never gated
    sched.get_window = lambda: None
    assert sched.window_text(ts(12, 0)) == ""


def test_window_does_not_interrupt_running_tasks(make, monkeypatch):
    """A task that started inside the window keeps running when the window closes."""
    clock = Clock(ts(3, 0))
    sched, runs = make(auto_retry=0, clock=clock)
    sched.get_window = lambda: ("02:00", "07:00")
    started = threading.Event()
    release = threading.Event()

    def slow_run(self, st):
        started.set()
        release.wait(5)
        st.total = st.ok = 1
        self._finish(st, [], False)

    monkeypatch.setattr(S.Scheduler, "_run", slow_run)
    st = sched.add(spec("https://x.com/a/status/2", "x"))
    assert started.wait(5) and st.status == S.RUNNING
    clock.t = ts(12, 0)                                # window closes while running
    time.sleep(0.7)
    assert st.status == S.RUNNING and not st.canceled
    release.set()
    assert wait_for(lambda: st.status == S.DONE)


# ====================================================================== back-off + 429 cooldown
def test_rate_limit_backoff_and_platform_cooldown(make):
    clock = Clock(ts(12, 0))
    sched, runs = make(auto_retry=1, clock=clock)
    runs.outcomes["x"] = ("fail", RATE_LIMIT_MSG)
    a = sched.add(spec("https://x.com/a/status/10", "x"))
    assert wait_for(lambda: a.retries == 1 and a.status == S.QUEUED), (a.status, a.retries, a.message)
    # rate-limited back-off: 6 x RETRY_DELAY(1 s) and a cooldown for the whole platform
    assert a.message.startswith("平台限流，6 秒后自动重试（1/1）"), a.message
    assert a.not_before == pytest.approx(clock.t + 6, abs=0.5)
    assert sched.cooldown_until["x"] == pytest.approx(clock.t + 6, abs=0.5)
    assert any("平台限流" in m for _, _, m in a.logs)
    # a second x task is held back, a weibo task is not
    b = sched.add(spec("https://x.com/b/status/11", "x"))
    c = sched.add(spec("https://weibo.com/1234567890/ABCDEF", "weibo"))
    assert wait_for(lambda: c.status == S.DONE)
    time.sleep(0.7)
    assert b.status == S.QUEUED and runs.attempts.get(b.id, 0) == 0
    assert b.message == "平台限流，等待 6 秒", b.message
    assert sched.cooldown_text("x") == "平台限流，等待 6 秒" and sched.cooldown_text("weibo") == ""
    assert "X / Twitter 限流中，6 秒后恢复" in sched.gate_text()
    # the task in back-off keeps its own retry message (it is not "gated")
    assert a.message.startswith("平台限流，6 秒后自动重试")
    # cooldown over and the platform recovered -> both run and succeed
    runs.outcomes["x"] = ("ok",)
    clock.t += 10
    sched._wake.set()
    assert wait_for(lambda: a.status == S.DONE and b.status == S.DONE), (a.status, b.status)
    assert sched.gate_text() == "" and runs.attempts[a.id] == 2 and runs.attempts[b.id] == 1


def test_normal_failure_backoff_grows(make):
    clock = Clock(ts(12, 0))
    sched, runs = make(auto_retry=3, clock=clock)
    runs.outcomes["weibo"] = ("fail", "ConnectionError: Remote end closed connection")
    st = sched.add(spec("https://weibo.com/1234567890/ABCDEF", "weibo"))
    seen = []
    for n, expect in ((1, 1.0), (2, 3.0), (3, 9.0)):
        assert wait_for(lambda n=n: st.retries == n and st.status == S.QUEUED), (st.status, st.retries)
        seen.append(st.not_before - clock.t)
        assert st.message.startswith(f"失败，{expect:.0f} 秒后自动重试（{n}/3）"), st.message
        assert sched.cooldown_until == {}, "a plain network error must not cool the platform down"
        clock.t += expect + 1
        sched._wake.set()
    assert wait_for(lambda: st.status == S.FAILED and not st.active)
    assert [round(x) for x in seen] == [1, 3, 9] and runs.attempts[st.id] == 4


# ====================================================================== platform-level failures
def _ig_error(i: int) -> str:
    return f"KeyError: 'edge_owner_to_timeline_media' https://www.instagram.com/p/P{i}/ id={1000 + i}"


def test_same_class_failures_trigger_one_update_and_one_requeue(make):
    sched, runs = make(auto_retry=0)
    calls, notices = [], []
    sched.check_updates = lambda: True
    sched.apply_updates = lambda: calls.append(1) or {
        "gallery_dl": {"status": "updated", "version": "9.9"}, "yt_dlp": {"status": "up_to_date"}, "error": None}
    sched.on_notice = lambda title, text: notices.append((title, text))
    tasks = []
    for i in range(3):
        sp = spec(f"https://www.instagram.com/p/P{i}/", "instagram")
        runs.outcomes[sp.id] = ("fail", _ig_error(i))      # same class, different ids / urls
        tasks.append(sched.add(sp))
    assert wait_for(lambda: all(t.status == S.FAILED and t.auto_updated and runs.attempts.get(t.id) == 2
                                for t in tasks), 20), [(t.status, t.auto_updated, t.message) for t in tasks]
    assert calls == [1], "apply_updates must run exactly once"
    for t in tasks:
        assert t.retries == 1 and S.PLATFORM_FAIL_NOTE in t.message, t.message
        msgs = [m for _, _, m in t.logs]
        assert any("疑似平台改版：自动更新内核后重试" in m for m in msgs), msgs
        assert any("gallery-dl 9.9" in m for m in msgs), msgs
    assert len(notices) == 1 and "Instagram" in notices[0][1] and S.PLATFORM_FAIL_NOTE in notices[0][1]
    # a 4th failure of the same class right after: no second update (6 h cooldown), no second notice
    sp = spec("https://www.instagram.com/p/P9/", "instagram")
    runs.outcomes[sp.id] = ("fail", _ig_error(9))
    t4 = sched.add(sp)
    assert wait_for(lambda: t4.status == S.FAILED and not t4.active)
    assert calls == [1] and len(notices) == 1 and not t4.auto_updated
    assert S.PLATFORM_FAIL_NOTE in t4.message
    # two failures on another platform are below the threshold: nothing happens
    xs = [sched.add(spec(f"https://x.com/u/status/{i}", "x")) for i in range(2)]
    runs.outcomes["x"] = ("fail", "KeyError: 'legacy'")
    assert wait_for(lambda: all(t.status == S.FAILED and not t.active for t in xs))
    assert calls == [1] and not any(t.auto_updated for t in xs)
    assert not any(S.PLATFORM_FAIL_NOTE in t.message for t in xs)


def test_updates_disabled_marks_tasks_without_updating(make):
    sched, runs = make(auto_retry=0)
    calls, notices = [], []
    sched.check_updates = lambda: False
    sched.apply_updates = lambda: calls.append(1) or {}
    sched.on_notice = lambda title, text: notices.append(text)
    runs.outcomes["weibo"] = ("fail", "JSONDecodeError: Expecting value")
    tasks = [sched.add(spec(f"https://weibo.com/1234567890/ABC{i}", "weibo")) for i in range(3)]
    assert wait_for(lambda: all(t.status == S.FAILED and not t.active for t in tasks))
    time.sleep(0.3)
    assert calls == [] and all(not t.auto_updated and t.retries == 0 for t in tasks)
    assert all(S.PLATFORM_FAIL_NOTE in t.message for t in tasks), [t.message for t in tasks]
    assert len(notices) == 1 and "微博" in notices[0]
    assert all(runs.attempts[t.id] == 1 for t in tasks)


def test_the_platform_failure_notice_is_said_again_once_the_platform_worked(make):
    """v0.12: 「平台多次失败」 used to be said once per process -- days later the same platform failing again said
    nothing.  A success of the platform re-arms it (fake clock, automatic updates off)."""
    sched, runs = make(auto_retry=0)
    notices = []
    sched.check_updates = lambda: False
    sched.on_notice = lambda title, text: notices.append(text)
    runs.outcomes["weibo"] = ("fail", "JSONDecodeError: Expecting value")
    first = [sched.add(spec(f"https://weibo.com/1234567890/ABC{i}", "weibo")) for i in range(3)]
    assert wait_for(lambda: all(t.status == S.FAILED and not t.active for t in first))
    assert wait_for(lambda: len(notices) == 1) and "微博" in notices[0]
    sched.clock.t += 60                                         # the same failures again, the same day: not again
    more = [sched.add(spec(f"https://weibo.com/1234567890/ABD{i}", "weibo")) for i in range(3)]
    assert wait_for(lambda: all(t.status == S.FAILED and not t.active for t in more))
    time.sleep(0.3)
    assert len(notices) == 1
    runs.outcomes["weibo"] = ("ok",)                            # the platform works again ...
    ok = sched.add(spec("https://weibo.com/1234567890/OK1", "weibo"))
    assert wait_for(lambda: ok.status == S.DONE) and "weibo" not in sched._notified
    sched.clock.t += 2 * 86400                                  # ... and fails again two days later: said again
    runs.outcomes["weibo"] = ("fail", "JSONDecodeError: Expecting value")
    again = [sched.add(spec(f"https://weibo.com/1234567890/ABE{i}", "weibo")) for i in range(3)]
    assert wait_for(lambda: all(t.status == S.FAILED and not t.active for t in again))
    assert wait_for(lambda: len(notices) == 2) and "微博" in notices[1]


def test_a_crashed_hidden_browser_is_retried_but_never_a_platform_change(make):
    """v0.12: 抖音 / 小红书 report a hidden browser whose page died before anything was saved as
    ``TransientError(BROWSER_CRASHED)``: retried like any TRANSIENT failure, but three of them within FAILURE_WINDOW are
    no 「平台多次失败」 and no automatic extractor update (an update cannot help a crash).  Control: three ordinary
    TRANSIENT failures of the same platform still are (fake clock)."""
    from cozone.core.errors import BROWSER_CRASHED
    from cozone.engines import dy_sign

    assert dy_sign.BROWSER_CRASHED == BROWSER_CRASHED and str(dy_sign.BrowserCrashed()) == BROWSER_CRASHED
    sched, runs = make(auto_retry=1)
    calls, notices = [], []
    sched.check_updates = lambda: True
    sched.apply_updates = lambda: calls.append(1) or {}
    sched.on_notice = lambda title, text: notices.append(text)
    runs.outcomes["douyin"] = ("fail", BROWSER_CRASHED)
    crashed = [sched.add(spec(f"https://www.douyin.com/user/MS4wLjABAAAA{i}", "douyin")) for i in range(3)]
    assert wait_for(lambda: all(t.retries == 1 and t.status == S.QUEUED for t in crashed)), \
        [(t.status, t.retries, t.message) for t in crashed]
    assert all(t.message.startswith("失败，1 秒后自动重试（1/1）") for t in crashed), "retried like TRANSIENT"
    sched.clock.t += 5
    sched._wake.set()
    assert wait_for(lambda: all(t.status == S.FAILED and not t.active for t in crashed))
    time.sleep(0.3)
    assert calls == [] and notices == [] and "douyin" not in sched._failures
    for t in crashed:
        assert t.message == BROWSER_CRASHED and not t.auto_updated and t.error_kind == "transient"
        assert any("不算平台改版" in m for _, _, m in t.logs) and runs.attempts[t.id] == 2
    # control: three ordinary TRANSIENT failures within the window are a platform change (v0.16: 抖音's own engine
    # cannot be updated - 「平台多次失败」 once, no automatic update)
    runs.outcomes["douyin"] = ("fail", "JSONDecodeError: Expecting value")
    others = [sched.add(spec(f"https://www.douyin.com/video/7{i}", "douyin")) for i in range(3)]
    assert wait_for(lambda: all(t.retries == 1 and t.status == S.QUEUED for t in others))
    sched.clock.t += 5
    sched._wake.set()
    assert wait_for(lambda: all(t.status == S.FAILED and not t.active for t in others), 20), \
        [(t.status, t.message) for t in others]
    assert calls == [] and len(notices) == 1 and "抖音" in notices[0]
    assert all(S.PLATFORM_FAIL_NOTE in t.message and not t.auto_updated for t in others)


def test_recent_update_blocks_automatic_update(make):
    sched, runs = make(auto_retry=0)
    calls = []
    sched.check_updates = lambda: True
    sched.apply_updates = lambda: calls.append(1) or {}
    sched.last_update_time = lambda: sched.clock() - 3600       # updated an hour ago
    runs.outcomes["weibo"] = ("fail", "JSONDecodeError: Expecting value")
    tasks = [sched.add(spec(f"https://weibo.com/1234567890/ABC{i}", "weibo")) for i in range(3)]
    assert wait_for(lambda: all(t.status == S.FAILED and not t.active for t in tasks))
    time.sleep(0.3)
    assert calls == [] and all(not t.auto_updated for t in tasks)


def test_no_retry_and_login_failures_are_untouched(make):
    sched, runs = make(auto_retry=2)
    calls = []
    sched.check_updates = lambda: True
    sched.apply_updates = lambda: calls.append(1) or {}
    runs.outcomes["bilibili"] = ("fail", "视频不存在或已删除")
    runs.outcomes["threads"] = ("login", "该内容需要登录")
    perm = [sched.add(spec(f"https://www.bilibili.com/video/BV1{i}", "bilibili")) for i in range(3)]
    login = [sched.add(spec(f"https://www.threads.com/@user{i}", "threads")) for i in range(3)]
    assert wait_for(lambda: all(not t.active for t in perm + login))
    time.sleep(0.3)
    assert all(t.status == S.FAILED and t.retries == 0 and not t.auto_updated for t in perm)
    assert all(S.PLATFORM_FAIL_NOTE not in t.message for t in perm)
    assert all(t.status == S.NEED_LOGIN and t.retries == 0 for t in login)
    assert calls == [] and sched.cooldown_until == {}
    assert all(runs.attempts[t.id] == 1 for t in perm + login)


# ====================================================================== persistence
def test_to_from_dict_with_and_without_new_fields():
    sp = spec("https://www.instagram.com/nasa/", "instagram")
    st = S.TaskState(sp, status=S.FAILED, message="x", retries=2, auto_updated=True)
    d = st.to_dict()
    assert d["retries"] == 2 and d["auto_updated"] is True
    back = S.TaskState.from_dict(d)
    assert back.retries == 2 and back.auto_updated is True and back.status == S.FAILED
    # an old tasks.json entry has neither key
    old = {k: v for k, v in d.items() if k not in ("retries", "auto_updated")}
    back = S.TaskState.from_dict(old)
    assert back.retries == 0 and back.auto_updated is False and back.message == "x"
    assert S.TaskState.from_dict({"spec": d["spec"]}).status == S.QUEUED
    # a manual retry resets the policy bookkeeping
    s = S.Scheduler(lambda: (1, {}), lambda st: None)
    try:
        s.set_paused(True)
        st = s.restore(S.TaskState(sp, status=S.FAILED, retries=3, auto_updated=True))
        s.retry(st.id)
        assert st.status == S.QUEUED and st.retries == 0 and st.auto_updated is False
    finally:
        s.shutdown()


def test_the_new_files_of_every_attempt_of_a_run_count():
    """v0.12 integration: a wait at a gate of this machine, an automatic retry or 继续 start the next attempt with the
    counters at 0; ``ok_run`` keeps what the earlier attempts saved (the batch notice and 上次新增 read it), while
    ``ok`` and the task's message stay the last attempt's.  重试 is a new run: 0 again.  Never saved."""
    s = S.Scheduler(lambda: (0, {}), lambda st: None)
    try:
        s.set_paused(True)
        st = s.restore(S.TaskState(spec("https://weibo.com/u/1", "weibo"), status=S.RUNNING, ok=2))
        s._requeue(st, keep_logs=True, note="本机问题（磁盘空间不足），等待后继续")
        assert (st.ok, st.ok_before, st.ok_run) == (0, 2, 2)
        st.ok, st.skip = 2, 2
        s._requeue(st, keep_logs=True)                              # an automatic retry
        assert (st.ok, st.ok_before, st.ok_run) == (0, 4, 4)
        st.status, st.ok = S.PAUSED, 1
        assert s.resume(st.id) and (st.ok, st.ok_run) == (0, 5)     # 继续
        st.status, st.ok = S.DONE, 3
        assert st.ok_run == 8 and "ok_before" not in st.to_dict()
        s.retry(st.id)                                              # a new run
        assert (st.ok, st.ok_before, st.ok_run) == (0, 0, 0)
    finally:
        s.shutdown()
