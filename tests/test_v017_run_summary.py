"""v0.17 the summary of a run of manual downloads (core/run_summary.py + mw_tray): exactly one notice and - the window
not in front - one balloon when what was started by hand is over; rests, cooldowns and retry waits keep a run going,
a paused queue / platform or a verification hold ends it (the summary says what waits); automatic updates and bulk rows
never make one; the idle tray tooltip tells the last one."""
from __future__ import annotations

import re
import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import run_summary as RS
from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.scheduler import CANCELED, DONE, FAILED, NEED_LOGIN, QUEUED, RUNNING
from cozone.core.settings import Settings
from cozone.core.task_state import PRIORITY_AUTO, PRIORITY_BULK, TaskState
from cozone.gui import main_window as mw
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

T0 = 1_800_000_000.0
IG = "https://www.instagram.com/p{i}/"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _st(i: int, status=QUEUED, platform="instagram", priority=None, **fields) -> TaskState:
    st = TaskState(TaskSpec(url=IG.format(i=i), platform=platform, kind="profile", out_dir="."))
    st.status = status
    if priority is not None:
        st.priority = priority
    for k, v in fields.items():
        setattr(st, k, v)
    return st


def _clock(t: float) -> str:
    return time.strftime("%H:%M", time.localtime(t))


# ====================================================================== the tracker (pure)
def test_twenty_eight_mixed_tasks_make_exactly_one_summary():
    tr = RS.RunTracker(since=T0, quiet=5.0)
    tasks = [_st(i) for i in range(28)]
    outcome = [DONE] * 24 + [FAILED, FAILED, NEED_LOGIN, DONE]
    out = []
    now = T0
    for i, t in enumerate(tasks):
        now += 1
        t.status, t.started = RUNNING, now
        out.append(tr.observe(now, tasks, {"instagram": ("full", None)}))
        now += 30
        t.status, t.ended = outcome[i], now
        t.ok = 10 if outcome[i] == DONE else 0
        if i == 27:
            t.incomplete = True
        out.append(tr.observe(now, tasks, {}))
    for k in range(12):                              # once a second for a while after the end
        out.append(tr.observe(now + k, tasks, {}))
    got = [s for s in out if s is not None]
    assert len(got) == 1
    s = got[0]
    assert s.text == ("本次下载完成：28 个任务，成功 24 · 不完整 1 · 失败 2 · 需要登录 1；"
                      f"新文件 250 个；{_clock(now)} 结束")
    assert (s.total, s.needs, s.new_files) == (28, 4, 250)
    assert s.tip() == f"上次 {_clock(now)} 结束：完成 24 · 需要处理 4"


def test_a_night_of_profiles_with_rests_and_a_cooldown_is_one_run():
    """28 Instagram profiles, a 60-120 s rest after each, a 30 min cooldown (a soft block) in the middle."""
    tr = RS.RunTracker(since=T0, quiet=5.0)
    tasks = [_st(i) for i in range(28)]
    out = []
    now = T0

    def tick(seconds: float, states: dict, events=()):
        nonlocal now
        end = now + seconds
        first = True
        while now < end:
            now += 10
            out.append(tr.observe(now, tasks, states, events if first else ()))
            first = False

    for i, t in enumerate(tasks):
        t.status, t.started = RUNNING, now + 1
        tick(120, {})
        t.status, t.ended, t.ok = DONE, now, 3
        if i == 13:
            tick(1800, {"instagram": ("cooldown", now + 1800)},
                 [("cooldown", "instagram"), ("soft_block", "instagram")])
        elif i < 27:
            tick(60 + (i % 7) * 10, {"instagram": ("rest", now + 90)})
    tick(30, {})
    got = [s for s in out if s is not None]
    assert len(got) == 1, [s.text for s in got]
    assert got[0].total == 28 and got[0].counts["ok"] == 28
    assert got[0].events == "Instagram 冷却 1 次 · 跳回首页 1 次"
    assert "Instagram 冷却 1 次 · 跳回首页 1 次" in got[0].text


@pytest.mark.parametrize("states, paused, want", [
    ({}, True, "还有 3 个任务等「继续队列」"),
    ({"instagram": ("paused", None)}, False, "还有 3 个 Instagram 任务等「继续本平台」"),
    ({"instagram": ("held", None)}, False, "还有 3 个 Instagram 任务等「处理验证」"),
], ids=["queue-paused", "platform-paused", "verify-held"])
def test_what_stops_the_rest_ends_the_run_and_is_told(states, paused, want, monkeypatch):
    from cozone.core import login_guard

    monkeypatch.setattr(login_guard, "carries_login", lambda spec: True)
    tr = RS.RunTracker(since=T0, quiet=5.0)
    tasks = [_st(i) for i in range(5)]
    tasks[0].status, tasks[0].started = RUNNING, T0 + 1
    assert tr.observe(T0 + 2, tasks, {}) is None
    tasks[0].status, tasks[0].ok = DONE, 2
    tasks[1].status, tasks[1].started = CANCELED, T0 + 3
    events = [("auto_pause", "instagram")] if "paused" in str(states) else []
    assert tr.observe(T0 + 4, tasks, states, events, queue_paused=paused) is None
    s = tr.observe(T0 + 10, tasks, states, queue_paused=paused)
    assert s is not None and s.waiting == want and s.text.endswith(want)
    assert s.total == 2 and s.counts["canceled"] == 1
    if events:
        assert "已自动暂停 Instagram" in s.text
    # a wait that ends by itself keeps it going instead
    tr2 = RS.RunTracker(since=T0, quiet=5.0)
    tasks[0].status, tasks[0].started = RUNNING, T0 + 1
    tr2.observe(T0 + 2, tasks, {})
    tasks[0].status = DONE
    for k in range(20):
        assert tr2.observe(T0 + 3 + k, tasks, {"instagram": ("window", None)}) is None


def test_automatic_updates_and_bulk_rows_never_make_a_summary():
    tr = RS.RunTracker(since=T0, quiet=1.0)
    tasks = [_st(1, priority=PRIORITY_AUTO), _st(2, priority=PRIORITY_BULK), _st(3)]
    for t in tasks[:2]:
        t.status, t.started = RUNNING, T0 + 1
    assert tr.observe(T0 + 2, tasks, {}) is None
    for t in tasks[:2]:
        t.status = DONE
    assert all(tr.observe(T0 + 3 + k, tasks, {}) is None for k in range(10))
    # a manual task skipped by the window (an automatic update's id) neither
    tr2 = RS.RunTracker(since=T0, quiet=1.0)
    tasks[2].status, tasks[2].started = DONE, T0 + 2
    assert all(tr2.observe(T0 + 3 + k, tasks, {}, skip=lambda i: i == tasks[2].id) is None for k in range(10))


def test_restored_tasks_belong_to_no_run_until_they_start():
    tr = RS.RunTracker(since=T0, quiet=1.0)
    old = _st(1, DONE, started=T0 - 3600)
    assert all(tr.observe(T0 + k, [old], {}) is None for k in range(5))


# ====================================================================== the window (real _run / _finish, fake worker)
@pytest.fixture()
def worker(monkeypatch):
    script: dict = {}

    class _Proc:
        returncode = 0
        spec = None

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    def feed(proc, spec):
        proc.spec = spec

    def events(proc):
        return iter(list(script.get(proc.spec.url, [])))

    monkeypatch.setattr(S, "spawn_worker", lambda job=None: _Proc())
    monkeypatch.setattr(S, "feed_spec", feed)
    monkeypatch.setattr(S, "iter_events", events)
    return script


def _wait(cond, timeout=30.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return bool(cond())


def test_the_window_tells_one_summary_and_one_balloon(app, fresh_appdata, og_tmp, worker):
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates, s.tray_notify, s.auto_retry = str(og_tmp / "dl"), False, False, True, 0
    s.max_tasks = 6
    w = mw.MainWindow(s)
    balloons = []
    w._tray_message = lambda title, text, force=False: balloons.append((title, text))
    try:
        w._set_paused(True)
        w._run_tracker_obj = RS.RunTracker(quiet=0.3)
        ok = [{"t": "file", "status": "skip", "path": "a.jpg"}, {"t": "done", "incomplete": False}]
        bad = [{"t": "error", "msg": "该作品已删除", "kind": "permanent"}, {"t": "done"}]
        login = [{"t": "error", "msg": "需要登录", "kind": "need_login", "need_login": True}, {"t": "done"}]
        urls = [f"https://x.com/u{i}/status/{i}" for i in range(28)]
        for i, u in enumerate(urls):
            worker[u] = bad if i in (3, 9) else login if i == 17 else ok
            st = w.sched.add(TaskSpec(url=u, platform="x", kind="single", out_dir=w.s.out_dir))
            w.bridge.changed.emit(st)
        assert not w.isVisible()
        w._set_paused(False)
        assert _wait(lambda: all(not t.unfinished for t in w.sched.tasks.values())), \
            [(t.status, t.message) for t in w.sched.tasks.values() if t.unfinished]
        assert _wait(lambda: any(x[0] == "本次下载完成" for x in balloons), 10.0)
        _wait(lambda: False, 2.5)                      # nothing more comes
        texts = [x for x in w.notices.texts() if x.startswith("本次下载完成")]
        mine = [x for x in balloons if x[0] == "本次下载完成"]
        # (the login notice of the 需要登录 task has its own balloon, as in v0.16)
        assert len(texts) == 1 and len(mine) == 1, (texts, balloons)
        balloons[:] = mine
        want = r"本次下载完成：28 个任务，成功 25 · 失败 2 · 需要登录 1；新文件 0 个；\d\d:\d\d 结束"
        assert re.fullmatch(want, texts[0]), texts[0]
        assert balloons[0][0] == "本次下载完成" and balloons[0][1].startswith("28 个任务，成功 25")
        assert w.notices.count_of(RS.SUMMARY_KEY) == 1
        assert w.notices.action_labels == ["查看需要处理（3）", "打开下载目录"]
        assert w._tray_route == "attention"
        # the idle tray tooltip; the balloon's click opens 需要处理
        w._update_status()
        assert re.search(r"上次 \d\d:\d\d 结束：完成 25 · 需要处理 3$", w.tray.toolTip()), w.tray.toolTip()
        w._balloon_clicked()
        assert w.status_facets.selection() == frozenset({"action"})
    finally:
        w.sched.shutdown()
        if w._indexer is not None:
            w._indexer.stop()
