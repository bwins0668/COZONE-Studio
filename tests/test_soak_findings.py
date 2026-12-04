"""Regressions for the v0.7 soak findings (docs/soak/2026-11-01-soak.md), offline.

F1  a task interrupted by an exit / crash (RUNNING -> QUEUED) runs its next attempt as a FULL scan
    (``stop_on_existing`` 0) so an incremental stop cannot close the gap left by the cut-short first run;
    the flag persists in tasks.json and clears once a complete run finished.
F2  the interrupted task's counters (ok / skip / bytes) are zeroed instead of being shown as the result of
    the new run.
F4  automatic subscription updates back off from a subscription that keeps failing
    (10 min x 2^streak, capped at 6 h) instead of re-hitting the platform on every tick.
F9  ``TaskState.proc`` is dropped when an attempt is over (handle growth).
"""
from __future__ import annotations

import time

import pytest

from cozone.core import scheduler as SM
from cozone.core import subscriptions as S
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.scheduler import DONE, INTERRUPTED_NOTE, QUEUED, RUNNING, TaskState

OUT = ""      # set by the fixture (an existing directory: _run fails fast on a missing root)


def _state(**kw) -> TaskState:
    spec = TaskSpec(url="https://www.threads.com/@nasa", platform="threads", kind="profile", out_dir=OUT or "C:/",
                    options=TaskOptions(stop_on_existing=10))
    st = TaskState(spec)
    for k, v in kw.items():
        setattr(st, k, v)
    return st


@pytest.fixture
def fake_scheduler(monkeypatch, og_tmp):
    """A Scheduler whose worker is faked at the module seams: ``spawn_worker`` / ``feed_spec`` /
    ``iter_events``.  ``run_once(st, events)`` drives one attempt through the real ``_run`` / ``_finish``."""
    global OUT
    OUT = str(og_tmp)
    fed: list[TaskSpec] = []
    box = {"events": []}

    class _Proc:
        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(SM, "spawn_worker", lambda job=None: _Proc())
    monkeypatch.setattr(SM, "feed_spec", lambda proc, spec: fed.append(spec))
    monkeypatch.setattr(SM, "iter_events", lambda proc: iter(list(box["events"])))
    sched = SM.Scheduler(lambda: (1, {}), lambda st: None)
    sched.set_paused(True)                      # the loop never picks tasks up; run_once drives them

    def run_once(st: TaskState, events: list[dict]) -> None:
        box["events"] = events
        st.status = RUNNING
        sched._run(st)

    sched.run_once = run_once
    try:
        yield sched, fed
    finally:
        sched.shutdown()


def test_interrupted_running_task_is_requeued_with_zero_counters_and_flag():
    st = _state(status=RUNNING, ok=3191, skip=5, total=4000, bytes_done=12345, message="新下载 3191 …")
    d = st.to_dict()
    back = TaskState.from_dict(d)
    assert back.status == QUEUED and back.message == INTERRUPTED_NOTE
    assert back.interrupted is True
    assert (back.ok, back.skip, back.fail, back.total, back.bytes_done) == (0, 0, 0, 0, 0)
    # the flag itself round-trips, a finished task keeps it False
    assert TaskState.from_dict(back.to_dict()).interrupted is True
    assert TaskState.from_dict(_state(status=DONE, ok=2).to_dict()).interrupted is False


def test_interrupted_flag_forces_full_scan_once(monkeypatch, fake_scheduler):
    """Scheduler._run feeds a spec with stop_on_existing=0 while ``interrupted`` is set, and the flag is
    cleared by a complete (non-incomplete) DONE."""
    sched, fed = fake_scheduler
    st = sched.add(_state().spec)
    st.mark_interrupted()
    sched.run_once(st, events=[{"t": "file", "status": "ok", "path": "C:/x/threads/nasa/a.jpg"},
                               {"t": "done", "incomplete": False}])
    assert fed[-1].options.stop_on_existing == 0, "the attempt after an interruption must scan everything"
    assert st.spec.options.stop_on_existing == 10, "the saved spec keeps the user's incremental setting"
    assert st.status == DONE and st.interrupted is False
    # a normal run afterwards is incremental again
    sched.run_once(st, events=[{"t": "file", "status": "skip", "path": "C:/x/threads/nasa/a.jpg"},
                               {"t": "done", "incomplete": False}])
    assert fed[-1].options.stop_on_existing == 10


def test_interrupted_flag_survives_an_incomplete_run(fake_scheduler):
    sched, fed = fake_scheduler
    st = sched.add(_state().spec)
    st.mark_interrupted()
    sched.run_once(st, events=[{"t": "file", "status": "ok", "path": "C:/x/threads/nasa/a.jpg"},
                               {"t": "done", "incomplete": True}])
    assert st.status == DONE and st.incomplete and st.interrupted is True, "still not a complete listing"
    assert st.proc is None, "F9: the Popen is released once the attempt is over"


def test_subscription_backoff_grows_with_the_streak_and_caps():
    sub = S.Subscription(url="https://space.bilibili.com/1", platform="bilibili", ident="1")
    assert S.backoff_seconds(sub) == 0
    sub.last_ok, sub.fail_streak = False, 1
    assert S.backoff_seconds(sub) == 0, "one failure is retried on the next tick"
    sub.fail_streak = 2
    assert S.backoff_seconds(sub) == 40 * 60
    sub.fail_streak = 5
    assert S.backoff_seconds(sub) == 320 * 60
    sub.fail_streak = 9
    assert S.backoff_seconds(sub) == 6 * 3600, "capped"
    now = time.time()
    sub.last_run = now - 10 * 60
    assert S.sub_backoff_active(sub, now) is True
    sub.last_run = now - 7 * 3600
    assert S.sub_backoff_active(sub, now) is False
    sub.last_ok = True
    sub.last_run = now
    assert S.sub_backoff_active(sub, now) is False, "a healthy subscription is never skipped"
