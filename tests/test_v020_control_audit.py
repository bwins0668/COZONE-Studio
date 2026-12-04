"""Adversarial controls must not duplicate an active owner or turn missing exit evidence into success."""
import threading

import pytest

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from tests.test_v020_scheduler_control_progress import add, prepare, sched  # noqa: F401


@pytest.mark.parametrize('status,action', [(S.FAILED, 'retry'), (S.DONE, 'retry'), (S.PAUSED, 'resume')])
def test_control_does_not_requeue_a_history_row_over_another_active_owner(sched, status, action):  # noqa: F811
    old = add(sched, status)
    # A failed/DONE history can coexist with a new input task; legacy restored rows can also duplicate PAUSED.
    winner = sched.add(TaskSpec(old.spec.url, old.spec.platform, old.spec.kind, 'current-owner-root'))
    assert winner is not old and winner.status == S.QUEUED
    before = old.to_dict()
    result = sched.apply_control(prepare(sched, old, action))
    assert result.items[0].outcome == 'skipped' and result.items[0].reason == 'owner_conflict'
    assert old.to_dict() == before and winner.status == S.QUEUED


def test_control_retry_waits_for_a_previous_native_worker_thread_to_finish(sched):  # noqa: F811
    old = add(sched, S.FAILED)
    entered, leave = threading.Event(), threading.Event()

    def finishing():
        entered.set()
        assert leave.wait(2)

    worker = threading.Thread(target=finishing)
    sched._task_threads[old.id] = {worker}
    worker.start()
    try:
        assert entered.wait(2)
        result = sched.apply_control(prepare(sched, old, 'retry'))
        assert result.items[0].outcome == 'skipped' and result.items[0].reason == 'worker_finishing'
        assert old.status == S.FAILED
    finally:
        leave.set()
        worker.join(2)
    assert not worker.is_alive()


def test_a_new_input_winning_during_retry_preparation_keeps_the_old_history_unchanged(sched):  # noqa: F811
    old = add(sched, S.FAILED)
    before = old.to_dict()
    winners = []

    def refresh(detached):
        assert not sched._lock._is_owned()
        winners.append(sched.try_add(TaskSpec(old.spec.url, old.spec.platform, old.spec.kind, 'winning-root')))
        detached.out_dir = 'discarded-stale-root'

    sched.refresh_spec = refresh
    result = sched.apply_control(prepare(sched, old, 'retry'))
    assert winners[0] is not None and winners[0].status == S.QUEUED
    assert result.items[0].outcome == 'skipped' and result.items[0].reason == 'owner_conflict'
    assert old.to_dict() == before


def test_broken_worker_output_is_not_settled_until_its_process_exit_is_confirmed(sched, monkeypatch):  # noqa: F811
    entered, break_output = threading.Event(), threading.Event()
    kills = []

    class Process:
        def poll(self):
            return None

        def wait(self, timeout=None):
            raise RuntimeError('exit has not been observed')

    process = Process()
    monkeypatch.setattr(S, 'root_available', lambda path: True)
    monkeypatch.setattr(S, 'spawn_worker', lambda job: process)
    monkeypatch.setattr(S, 'feed_spec', lambda *args: None)
    monkeypatch.setattr(S, '_kill_tree', kills.append)

    def events(proc):
        entered.set()
        assert break_output.wait(2)
        raise OSError('synthetic broken stdout before process exit')
        yield  # pragma: no cover - make the real scheduler consume a failing event iterator

    monkeypatch.setattr(S, 'iter_events', events)
    old = add(sched, S.RUNNING)
    plan = prepare(sched, old)
    worker = threading.Thread(target=sched._run, args=(old,))
    worker.start()
    try:
        assert entered.wait(2)
        result = sched.apply_control(plan)
        assert result.items[0].outcome == 'requested'
    finally:
        break_output.set()
        worker.join(2)
    assert not worker.is_alive() and kills == [process]
    progress = sched.poll_control(plan.operation_id).progress[0]
    assert not progress.process_exited and not progress.stopped_event
    assert progress.phase != 'settled'
    assert sched.apply_control(plan) is result
