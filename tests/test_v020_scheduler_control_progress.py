"""Attempt-bound progress observes real scheduler event/control/wait paths with an in-memory process."""
import copy
import threading

import pytest

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.task_control import task_identity, task_scope_identity


@pytest.fixture
def sched(monkeypatch, fresh_appdata):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    scheduler = S.Scheduler(lambda: (0, {}), lambda state: None)
    yield scheduler
    scheduler.shutdown()


def add(sched, status=S.QUEUED):
    st = sched.add(TaskSpec("https://example.test/progress", "sites", "single", "synthetic"))
    st.status = status
    return st


def prepare(sched, st, action="pause", **kwargs):
    return sched.prepare_control(action, sched.capture_control_refs([st.id]), **kwargs)


def test_identity_pure_reads_distinguish_copy_replacement_and_membership(sched):
    st = add(sched)
    owner, membership, epoch = task_scope_identity(st)
    assert owner and membership and epoch == 0
    assert task_identity(st) == (owner, epoch)
    clone = copy.deepcopy(st)
    assert task_identity(clone)[0] == ""
    sched.tasks.pop(st.id)
    sched.tasks[st.id] = st
    assert task_scope_identity(st)[0] == owner and task_scope_identity(st)[1] != membership
    sched.tasks[st.id] = clone
    assert task_identity(clone)[0] not in ("", owner)
    assert not any(k.startswith("_control") for k in st.to_dict())


@pytest.mark.parametrize("action", ["pause", "resume", "retry"])
def test_empty_fixed_scope_never_becomes_all_tasks(sched, action):
    st = add(sched)
    result = sched.apply_control(sched.prepare_control(action, ()))
    assert result.items == () and st.status == S.QUEUED


def test_policy_is_detached_lock_free_and_per_item_hold_is_atomic(sched):
    st = add(sched, S.NEED_LOGIN)
    original = st.spec
    calls = []

    def policy(snapshot, kind):
        assert snapshot is not st and snapshot.spec is not original and not sched._lock._is_owned()
        assert snapshot.logs is not st.logs and snapshot.saved_folders is not st.saved_folders
        assert snapshot.proc is None and snapshot.ctl_proc is None
        calls.append(kind)
        return "", "first-login-choice"

    sched.control_retry_policy = policy
    sched.paused = True
    sched.cooldown_until["sites"] = 100000
    sched._platform_pauses["sites"] = {"reason": "user", "since": 1}
    result = sched.apply_control(prepare(sched, st, "retry", full_scan=True))
    assert calls == ["selected"] and result.items[0].outcome == "applied"
    assert st.status == S.PAUSED and st.message == "first-login-choice" and st.interrupted
    assert st.spec is original and sched.paused and sched.cooldown_until["sites"] == 100000
    assert sched._platform_pauses["sites"] == {"reason": "user", "since": 1}


def test_policy_skip_never_refreshes_or_requeues(sched):
    st = add(sched, S.NEED_VERIFY)
    sched.control_retry_policy = lambda snapshot, kind: ("verification_required", "")
    sched.refresh_spec = lambda spec: pytest.fail("skipped policy refreshed cookies")
    result = sched.apply_control(prepare(sched, st, "retry", command_kind="failed"))
    assert result.items[0].outcome == "skipped" and result.items[0].reason == "verification_required"
    assert st.status == S.NEED_VERIFY


@pytest.mark.parametrize("status", [S.DONE, S.PAUSED, S.CANCELED])
def test_failed_command_does_not_gain_selected_only_qualifications(sched, status):
    st = add(sched, status)
    result = sched.apply_control(prepare(sched, st, "retry", command_kind="failed"))
    assert result.items[0].outcome == "skipped" and st.status == status


def test_stop_during_detached_refresh_preserves_old_state_and_result(sched):
    st = add(sched, S.PAUSED)
    p = prepare(sched, st, "resume")
    sched.refresh_spec = lambda spec: sched.stop_control_remaining(p.operation_id)
    result = sched.apply_control(p)
    assert result.state == "stopped" and result.items[0].outcome == "skipped"
    assert st.status == S.PAUSED and getattr(st, "_attempt_epoch", 0) == 0


def test_preparation_exception_is_failed_without_live_mutation(sched, monkeypatch):
    st = add(sched, S.FAILED)
    before = st.to_dict()
    monkeypatch.setattr(S, "_scheduler_log", lambda *args: None)

    def refresh(spec):
        spec.out_dir = "invalid-new-root"
        raise OSError("synthetic refresh failure")

    sched.refresh_spec = refresh
    result = sched.apply_control(prepare(sched, st, "retry"))
    assert result.items[0].outcome == "failed" and st.to_dict() == before


def test_partial_poll_and_duplicate_apply_never_repeat_first_transition(sched):
    st = add(sched)
    p = prepare(sched, st)
    snapshots, duplicates = [], []

    def changed(state):
        snapshots.append(sched.poll_control(p.operation_id))
        duplicates.append(sched.apply_control(p))

    sched.on_change = changed
    result = sched.apply_control(p)
    assert st.status == S.PAUSED and len(snapshots) == len(duplicates) == 1
    assert duplicates[0].state == "applying" and result.items[0].outcome == "applied"
    assert snapshots[0].result.items == result.items == duplicates[0].items
    assert sched.apply_control(p) is result


def test_registry_is_bounded_and_shutdown_clears_memory_only_controls(sched):
    plans = [sched.prepare_control("pause", (), operation_id=str(i)) for i in range(64)]
    with pytest.raises(RuntimeError, match="busy"):
        sched.prepare_control("pause", ())
    sched.apply_control(plans[0])
    sched.prepare_control("pause", ())
    assert len(sched._controls) == 64 and sched.poll_control("0") is None
    sched.shutdown()
    assert not sched._controls


def test_concurrent_plans_revalidate_after_refresh_and_cannot_double_requeue(sched):
    st = add(sched, S.PAUSED)
    first, second = prepare(sched, st, "resume"), prepare(sched, st, "resume")
    barrier = threading.Barrier(2)
    outcomes = []
    sched.refresh_spec = lambda detached: barrier.wait(2)
    threads = [threading.Thread(target=lambda p=p: outcomes.append(sched.apply_control(p)))
               for p in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(2)
    assert not any(thread.is_alive() for thread in threads)
    assert sorted(result.items[0].outcome for result in outcomes) == ["applied", "stale"]
    assert st.status == S.QUEUED and st._attempt_epoch == 1


def test_aftercommit_wake_error_preserves_recorded_acceptance(sched, monkeypatch):
    st = add(sched, S.FAILED)
    monkeypatch.setattr(S, "_scheduler_log", lambda *args: None)

    def wake():
        raise RuntimeError("synthetic aftercommit wake")

    with monkeypatch.context() as patch:
        patch.setattr(sched._wake, "set", wake)
        result = sched.apply_control(prepare(sched, st, "retry"))
    assert st.status == S.QUEUED and result.items[0].outcome == "applied"


@pytest.mark.parametrize("mutation", ["id", "url"])
def test_invalid_detached_identity_is_failed_before_any_live_commit(sched, mutation):
    st = add(sched, S.FAILED)
    before = st.to_dict()
    sched.refresh_spec = lambda detached: setattr(detached, mutation, "invalid")
    result = sched.apply_control(prepare(sched, st, "retry"))
    assert st.to_dict() == before and result.items[0].outcome == "failed"


def test_old_control_progress_cannot_borrow_new_attempt_ack_or_final_state(sched):
    st = add(sched, S.RUNNING)
    p = prepare(sched, st)
    accepted = sched.apply_control(p)
    old = st._control_run_record
    st.status = S.PAUSED
    sched.retry(st.id)
    st.status = S.RUNNING
    with sched._lock:
        new = sched._control_run_locked(st)
        new.update(stopped=True, exited=True, finished=True, final=S.PAUSED)
    progress = sched.poll_control(p.operation_id).progress[0]
    assert old is not new and progress.phase == "superseded" and progress.reason == "task_changed"
    assert not progress.stopped_event and not progress.process_exited and not progress.final_status
    assert sched.apply_control(p) is accepted


@pytest.mark.parametrize("stopped", [True, False])
def test_real_event_and_wait_paths_separate_attempt_ack_exit_and_settlement(sched, monkeypatch, stopped):
    entered, send, emit_done, after_done, exit_event = [threading.Event() for _ in range(5)]
    kills = []

    class Process:
        def poll(self):
            return 0 if exit_event.is_set() else None

        def wait(self, timeout=None):
            assert exit_event.wait(2)
            return 0

    proc = Process()
    monkeypatch.setattr(S, "root_available", lambda path: True)
    monkeypatch.setattr(S, "spawn_worker", lambda job: proc)
    monkeypatch.setattr(S, "feed_spec", lambda *args: None)
    monkeypatch.setattr(S, "close_control", lambda *args: None)
    monkeypatch.setattr(S, "send_control", lambda *args: pytest.fail("ordinary workers do not use graceful control"))

    def force_stop(process):
        kills.append(process)
        send.set()  # The ordinary path requested a kill; that is not proof of process exit.

    monkeypatch.setattr(S, "_kill_tree", force_stop)

    def events(process):
        entered.set()
        assert emit_done.wait(2)
        if not stopped:
            yield {"t": "file", "status": "ok", "path": ""}
        yield {"t": "done", "stopped": stopped}
        after_done.set()

    monkeypatch.setattr(S, "iter_events", events)
    # BT transport is retired. Exercise the ordinary worker's real force-stop path
    # while preserving the attempt-bound ACK, wait and settlement observations.
    st = sched.add(TaskSpec("https://example.test/control-lifecycle", "sites", "single", "synthetic"))
    st.status = S.RUNNING
    p = prepare(sched, st)
    thread = threading.Thread(target=sched._run, args=(st,))
    thread.start()
    try:
        assert entered.wait(2)
        accepted = sched.apply_control(p)
        assert accepted.items[0].outcome == "requested" and send.wait(2)
        first = sched.poll_control(p.operation_id).progress[0]
        assert first.force_attempted and not first.control_sent
        assert not first.stopped_event and not first.process_exited
        emit_done.set()
        assert after_done.wait(2)
        ack = sched.poll_control(p.operation_id).progress[0]
        assert ack.stopped_event is stopped and not ack.process_exited and ack.phase != "settled"
    finally:
        emit_done.set()
        exit_event.set()
        thread.join(2)
    assert not thread.is_alive() and kills == [proc]
    final = sched.poll_control(p.operation_id).progress[0]
    assert final.ack_scope == "attempt" and final.process_exited and final.exit_code == 0
    assert final.phase == "settled" and final.final_status == (S.PAUSED if stopped else S.DONE)
    assert final.reason == ("" if stopped else "finished_before_stop")
    assert sched.apply_control(p) is accepted
