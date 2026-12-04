"""An owned startup callback or event-pipe failure cannot strand a budget lease."""

import pytest

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from tests import test_v025_download_policy_behavior as behavior


@pytest.fixture
def owned_scheduler(og_tmp, fresh_appdata, monkeypatch):
    yield from behavior.policy_scheduler.__wrapped__(og_tmp, fresh_appdata, monkeypatch)


def test_actual_startup_callback_fault_retires_the_never_spawned_attempt(og_tmp, fresh_appdata):
    raised = []

    def callback(state):
        if state.status == S.RUNNING and not raised:
            raised.append("own startup callback fault")
            raise RuntimeError(raised[-1])

    sched = S.Scheduler(lambda: (1, {"bt": 0}), callback)
    sched.get_download_policy = lambda: dict(global_download_kb=1)
    state = sched.add(TaskSpec("https://www.bilibili.com/video/BV1Q541167Qg", "bilibili", "single", str(og_tmp)))
    try:
        sched._tick()
        behavior.until(
            lambda: (
                bool(raised)
                and not any(thread.is_alive() for threads in sched._task_threads.values() for thread in threads)
            )
        )
        assert state.status != S.RUNNING, "a failed startup callback must not strand the task"
        assert state.proc is None and sched.budget_state()["leased_slots"] == 0
    finally:
        sched.shutdown()


def test_actual_event_pipe_fault_stops_and_reaps_its_original_child_before_releasing_budget(
    owned_scheduler, monkeypatch
):
    sched, config, own = owned_scheduler
    config["global_download_kb"] = 1
    state = behavior.add(sched, "bilibili", 91, own)
    originals = []

    def broken_pipe(proc):
        behavior.until(lambda: (own / (state.id + ".ready")).exists())
        originals.append(proc)
        raise OSError("owned event pipe fault")
        yield  # keep the production event-iterator calling convention

    monkeypatch.setattr(S, "iter_events", broken_pipe)
    sched._tick()
    behavior.until(lambda: bool(originals) and state.status != S.RUNNING)
    assert originals[0].poll() is not None, "a terminal row is not proof its old download process exited"
    assert sched.budget_state()["leased_slots"] == 0
