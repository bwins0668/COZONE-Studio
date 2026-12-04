"""Adaptive per-platform throttle of the scheduler (v0.9), offline, without worker processes.

A task attempt that ends RATE_LIMITED raises its platform's level (x2 / x4 / x8 request interval, one task at
a time, spaced starts); clean successes step it back down; everything stays in memory.  ``Scheduler._run`` is
replaced by scripted outcomes (as in test_scheduler_policy.py) except in the test that checks what the worker
is actually fed.
"""
from __future__ import annotations

import io
import json
import threading
import time

import pytest

from cozone.core import scheduler as S
from cozone.core.models import TaskOptions, TaskSpec

RATE_MSG = "B站风控暂时拦截了投稿列表请求（HTTP 412）"


@pytest.fixture(autouse=True)
def _fast(monkeypatch, fresh_appdata):
    monkeypatch.setattr(S, "RETRY_DELAY", 1.0)        # start gap at level 1 = 0.5 s


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def spec(url: str, platform: str = "bilibili", sleep: float = 0.0) -> TaskSpec:
    return TaskSpec(url=url, platform=platform, kind="profile", out_dir="x", options=TaskOptions(sleep=sleep))


def wait_for(pred, timeout: float = 10.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


class Runs:
    """Scripted ``_run``: ``plan[platform or id]`` = "ok" | "rate" | "fail" | "incomplete"; records start /
    end (monotonic) per task so concurrency and spacing can be checked."""

    def __init__(self, hold: float = 0.05):
        self.plan: dict[str, str] = {}
        self.hold = hold
        self.spans: dict[str, list[tuple[float, float]]] = {}
        self.lock = threading.Lock()

    def __call__(self, sched: S.Scheduler, st: S.TaskState) -> None:
        t0 = time.monotonic()
        time.sleep(self.hold)
        with self.lock:
            self.spans.setdefault(st.id, []).append((t0, time.monotonic()))
        what = self.plan.get(st.id) or self.plan.get(st.spec.platform) or "ok"
        if what == "ok":
            st.total = st.ok = 1
            sched._finish(st, [], False)
        elif what == "incomplete":
            st.total = st.ok = 1
            sched._finish(st, [], False, incomplete=True, completed=True)
        elif what == "rate":
            sched._finish(st, [RATE_MSG], False)
        else:
            sched._finish(st, ["ConnectionError: reset"], False)


@pytest.fixture
def make(monkeypatch):
    runs = Runs()
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: runs(self, st))
    made = []

    def factory(limits=(6, {"bilibili": 3, "weibo": 3}), clock=None):
        s = S.Scheduler(lambda: limits, lambda st: None, auto_retry=lambda: 0)
        s.clock = clock or Clock()
        s.last_update_time = lambda: 0.0
        made.append(s)
        return s, runs

    yield factory
    for s in made:
        s.shutdown()


def finished(*sts) -> bool:
    return all(st.status in (S.DONE, S.FAILED) for st in sts)


# ====================================================================== helpers
def test_throttle_sleep_and_gap():
    assert S.throttle_sleep(0, 1) == 2.0 and S.throttle_sleep(None, 2) == 4.0     # 0 -> base THROTTLE_MIN_SLEEP
    assert S.throttle_sleep(2, 1) == 4.0 and S.throttle_sleep(1.5, 3) == 12.0
    assert S.throttle_sleep(1, 9) == 8.0, "never more than x8 of the configured value"
    assert S.throttle_sleep("junk", 1) == 2.0 and S.throttle_sleep(3, 0) == 3.0
    assert S.throttle_gap(0) == 0.0
    assert [S.throttle_gap(n) for n in (1, 2, 3, 4)] == [0.5, 1.0, 2.0, 2.0]       # RETRY_DELAY = 1 here
    S.RETRY_DELAY = 20.0
    try:
        assert [S.throttle_gap(n) for n in (1, 2, 3)] == [10.0, 20.0, 40.0]
    finally:
        S.RETRY_DELAY = 1.0


# ====================================================================== raise / debounce / cap
def test_rate_limited_task_raises_level_once_per_burst(make, caplog):
    clock = Clock()
    sched, runs = make(clock=clock)
    runs.plan["bilibili"] = "rate"
    caplog.set_level("INFO", logger="cozone.scheduler")
    a = sched.add(spec("https://space.bilibili.com/1"))
    assert wait_for(lambda: finished(a)), a.status
    assert a.status == S.FAILED and sched.throttle == {"bilibili": 1}
    assert any(m == "哔哩哔哩 最近被限流，请求间隔临时调为 2 秒" for _, _, m in a.logs), a.logs
    assert sum("最近被限流，请求间隔临时调为" in r.getMessage() for r in caplog.records) == 1
    assert sched.throttled_sleep(spec("u")) == 2.0
    assert sched.throttled_sleep(spec("u", sleep=1.5)) == 3.0
    assert sched.throttled_sleep(spec("u", platform="weibo")) is None, "other platforms are not slowed down"
    # a second rate limit at the same moment (the same burst) does not raise again
    st = S.TaskState(spec("https://space.bilibili.com/2"))
    with sched._lock:
        sched._throttle_raise(st)
    assert sched.throttle["bilibili"] == 1 and not st.logs
    # later ones do, up to x8
    for want in (2, 3, 3):
        clock.t += S.THROTTLE_DEBOUNCE + 1
        with sched._lock:
            sched._throttle_raise(st)
        assert sched.throttle["bilibili"] == want
    assert sched.throttled_sleep(spec("u", sleep=1.0)) == 8.0
    assert [m for _, _, m in st.logs] == ["哔哩哔哩 最近被限流，请求间隔临时调为 4 秒",
                                          "哔哩哔哩 最近被限流，请求间隔临时调为 8 秒"]


def test_rate_limit_wait_inside_a_worker_also_raises(make):
    sched, _ = make()
    st = S.TaskState(spec("https://x.com/a", platform="x"))
    sched._rate_limit_wait(st, 30.0, "Waiting for 30 seconds (rate limit)")
    assert sched.throttle == {"x": 1} and sched.cooldown_until["x"] > sched.clock()


def test_non_rate_limit_failures_do_not_throttle(make):
    sched, runs = make()
    runs.plan["weibo"] = "fail"
    a = sched.add(spec("https://weibo.com/u/1", platform="weibo"))
    assert wait_for(lambda: finished(a))
    assert sched.throttle == {}


# ====================================================================== one at a time, spaced starts
def test_throttled_platform_runs_one_task_at_a_time_with_a_gap(make):
    clock = Clock()
    sched, runs = make(clock=clock)
    runs.hold = 0.4                                       # long enough to see overlap (or its absence) under load
    with sched._lock:                                     # level 2: gap 1.0 s (RETRY_DELAY 1)
        sched._throttle_raise(S.TaskState(spec("u")))
        clock.t += S.THROTTLE_DEBOUNCE + 1
        sched._throttle_raise(S.TaskState(spec("u")))
    assert sched.throttle["bilibili"] == 2
    bili = [sched.add(spec(f"https://space.bilibili.com/{i}")) for i in range(3)]
    wb = [sched.add(spec(f"https://weibo.com/u/{i}", platform="weibo")) for i in range(3)]
    assert wait_for(lambda: finished(*bili, *wb), timeout=15), [t.status for t in bili + wb]
    spans = sorted(runs.spans[t.id][0] for t in bili)
    for (s0, e0), (s1, _) in zip(spans, spans[1:], strict=False):
        assert s1 >= e0, "never two tasks of a throttled platform at once"
        assert s1 - s0 >= S.throttle_gap(2) * 0.8, "starts are spaced by the gap (thread start jitter allowed)"
    wspans = sorted(runs.spans[t.id][0] for t in wb)
    assert wspans[2][0] < wspans[0][1], "an unthrottled platform keeps its parallel tasks"


# ====================================================================== stepping down
def test_clean_successes_step_the_level_down(make, caplog, monkeypatch):
    monkeypatch.setattr(S, "THROTTLE_GAP", 0.02)          # spacing is tested above; keep this one quick
    clock = Clock()
    sched, runs = make(clock=clock)
    caplog.set_level("INFO", logger="cozone.scheduler")
    with sched._lock:
        sched._throttle_raise(S.TaskState(spec("u")))
        clock.t += S.THROTTLE_DEBOUNCE + 1
        sched._throttle_raise(S.TaskState(spec("u")))
    assert sched.throttle["bilibili"] == 2

    def one(plan: str):
        runs.plan["bilibili"] = plan
        st = sched.add(spec(f"https://space.bilibili.com/{time.monotonic_ns()}"))
        assert wait_for(lambda: finished(st), timeout=10), st.status
        return st

    one("ok")
    one("ok")
    one("incomplete")                                     # not a clean success: neither counts nor resets
    assert sched.throttle["bilibili"] == 2
    one("ok")                                             # third clean success in a row -> level 1
    assert sched.throttle["bilibili"] == 1
    assert any("已连续 3 个任务正常，请求间隔调回 2 秒" in r.getMessage() for r in caplog.records)
    one("ok")
    clock.t += S.THROTTLE_DEBOUNCE + 1
    one("rate")                                           # a rate limit resets the count and raises again
    assert sched.throttle["bilibili"] == 2 and sched._throttle_ok["bilibili"] == 0
    clock.t += 3600                                       # past the platform cooldown of that failure
    for _ in range(6):
        one("ok")
    assert "bilibili" not in sched.throttle and sched.throttled_sleep(spec("u")) is None
    assert any("请求间隔恢复为设置值" in r.getMessage() for r in caplog.records)


# ====================================================================== what the worker gets
class _Proc:
    def __init__(self):
        self.stdin = io.BytesIO()
        self.stdin.close = lambda: None                   # keep the bytes readable for the test
        self.stdout = iter([b'@@OG {"t": "file", "status": "skip", "path": "x/a.mp4", "msg": ""}\n',
                            b'@@OG {"t": "done", "ok": 0, "skip": 1, "fail": 0}\n'])
        self.pid = 1
        self.returncode = 0

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


def test_worker_gets_the_raised_interval_but_the_task_keeps_its_own(monkeypatch, fresh_appdata):
    procs: list[_Proc] = []

    def spawn(job=None):
        procs.append(_Proc())
        return procs[-1]

    monkeypatch.setattr(S, "spawn_worker", spawn)
    sched = S.Scheduler(lambda: (4, {}), lambda st: None)
    try:
        with sched._lock:
            sched._throttle_raise(S.TaskState(spec("u")))
        st = sched.add(spec("https://space.bilibili.com/9", sleep=1.0))
        assert wait_for(lambda: st.status == S.DONE), (st.status, st.message)
        fed = json.loads(procs[0].stdin.getvalue().decode("utf-8"))
        assert fed["options"]["sleep"] == 2.0, "the worker is asked to wait twice as long"
        assert st.spec.options.sleep == 1.0, "the stored task (tasks.json) keeps its configured interval"
        assert any("最近被限流，本任务请求间隔临时调为 2 秒" in m for _, _, m in st.logs)
    finally:
        sched.shutdown()
