"""Fixed-scope control uses locked identities, immutable acceptance and detached refresh."""
import copy
import threading
from dataclasses import FrozenInstanceError

import pytest

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.task_control import TaskControlRef


@pytest.fixture
def sched(monkeypatch, fresh_appdata):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    scheduler = S.Scheduler(lambda: (0, {}), lambda state: None)
    yield scheduler
    scheduler.shutdown()


def task(sched, status=S.QUEUED):
    st = sched.add(TaskSpec("https://example.test/control", "sites", "single", "synthetic"))
    st.status = status
    return st


def plan(sched, st, action="pause", **kwargs):
    return sched.prepare_control(action, sched.capture_control_refs([st.id]), **kwargs)


def test_capture_is_pure_frozen_and_deduplicates_without_expanding_missing_ids(sched):
    st = task(sched)
    refs = sched.capture_control_refs([st.id, "missing", st.id])
    assert len(refs) == 1 and isinstance(refs[0], TaskControlRef)
    assert refs[0].owner_token and refs[0].status == S.QUEUED
    with pytest.raises(FrozenInstanceError):
        refs[0].status = S.DONE
    assert sched.capture_control_refs([]) == ()


@pytest.mark.parametrize("change", ["replacement", "spec", "membership", "epoch", "intent", "url"])
def test_changed_capture_never_controls_a_new_identity(sched, change):
    st = task(sched)
    p = plan(sched, st)
    if change == "replacement":
        sched.tasks[st.id] = copy.deepcopy(st)
    elif change == "spec":
        st.spec = copy.deepcopy(st.spec)
    elif change == "membership":
        sched.tasks.pop(st.id)
        sched.tasks[st.id] = st
    elif change == "epoch":
        st._attempt_epoch = 1
    elif change == "intent":
        st._input_intent_id = "new"
    else:
        st.spec.url += "/other"
    result = sched.apply_control(p)
    assert result.items[0].outcome == "stale"
    assert sched.tasks[st.id].status == S.QUEUED


@pytest.mark.parametrize("status", [S.FAILED, S.NEED_LOGIN, S.NEED_VERIFY, S.CANCELED, S.PAUSED, S.DONE])
def test_selected_retry_retains_all_six_old_qualifications(sched, status):
    st = task(sched, status)
    result = sched.apply_control(plan(sched, st, "retry"))
    assert result.items[0].outcome == "applied" and st.status == S.QUEUED


def test_running_without_process_is_requested_and_never_reported_settled(sched):
    st = task(sched, S.RUNNING)
    p = plan(sched, st)
    result = sched.apply_control(p)
    assert result.items[0].outcome == "requested" and st.pausing
    progress = sched.poll_control(p.operation_id).progress[0]
    assert progress.phase == "requested" and not progress.process_exited and not progress.final_status
    assert sched.apply_control(p) is result


def test_refresh_keeps_terminal_state_and_revalidates_before_commit(sched):
    st = task(sched, S.FAILED)
    old = st.spec
    entered, release = threading.Event(), threading.Event()
    results = []

    def refresh(detached):
        assert not sched._lock._is_owned() and detached is not old and st.status == S.FAILED
        entered.set()
        assert release.wait(2)
        detached.out_dir = "should-not-commit"

    sched.refresh_spec = refresh
    p = plan(sched, st, "retry")
    t = threading.Thread(target=lambda: results.append(sched.apply_control(p)))
    t.start()
    try:
        assert entered.wait(2)
        st._input_intent_id = "another-intent"
    finally:
        release.set()
        t.join(2)
    assert not t.is_alive() and st.status == S.FAILED and st.spec is old
    assert st.spec.out_dir == "synthetic" and results[0].items[0].outcome == "stale"


def test_callback_failure_after_commit_does_not_rewrite_applied_fact(sched, monkeypatch):
    st = task(sched)
    monkeypatch.setattr(S, "_scheduler_log", lambda *args: None)

    def changed(state):
        assert not sched._lock._is_owned()
        raise RuntimeError("synthetic callback")

    sched.on_change = changed
    result = sched.apply_control(plan(sched, st))
    assert st.status == S.PAUSED and result.items[0].outcome == "applied"


def test_stop_remaining_preserves_first_acceptance_and_skips_only_uncommitted(sched):
    first = task(sched)
    second = sched.add(TaskSpec("https://example.test/second", "sites", "single", "synthetic"))
    p = sched.prepare_control("pause", sched.capture_control_refs([first.id, second.id]))
    sched.on_change = lambda state: sched.stop_control_remaining(p.operation_id)
    result = sched.apply_control(p)
    assert [i.outcome for i in result.items] == ["applied", "skipped"]
    assert result.items[1].reason == "operation_stopped"
    assert (first.status, second.status) == (S.PAUSED, S.QUEUED)
