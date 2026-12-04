"""Completed-row readmission keeps its identity without bypassing a competing URL owner."""
import threading
from dataclasses import FrozenInstanceError

import pytest

from cozone.core import scheduler as S
from cozone.core.models import TaskOptions, TaskSpec


PROFILE = "https://www.instagram.com/readmission_test/"
REELS = PROFILE + "reels/"


def spec(url=PROFILE):
    return TaskSpec(url, "instagram", "profile", "synthetic-before", cookies={"synthetic": "before"})


@pytest.fixture
def sched(monkeypatch, fresh_appdata):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    scheduler = S.Scheduler(lambda: (1, {"instagram": 1}), lambda state: None)
    changes, wakes = [], []
    scheduler.on_change = changes.append
    monkeypatch.setattr(scheduler._wake, "set", lambda: wakes.append(True))
    scheduler.changes, scheduler.wakes = changes, wakes
    yield scheduler
    scheduler.shutdown()


def history(sched):
    state = sched.add(spec())
    state.status, state.started, state.ended = S.DONE, 10, 20
    state._input_intent_id = "previous"
    state.logs.append(("00:00", "info", "completed history"))
    sched.changes.clear()
    sched.wakes.clear()
    return state


def readmit(sched, state, **kwargs):
    return sched.readmit_done(state, expected_url=PROFILE, options=TaskOptions(max_items=7),
                              priority=S.PRIORITY_NORMAL, intent_id="current", **kwargs)


def test_readmission_preserves_state_and_spec_identity_and_moves_to_tail_atomically(sched):
    state = history(sched)
    original_spec = state.spec
    other = sched.add(spec("https://www.instagram.com/other_queue/"))
    options = TaskOptions(max_items=7)
    seen = []

    def refreshed(detached):
        assert detached is not original_spec
        assert state.status == S.QUEUED and state._input_intent_id == "current"
        assert sched._refreshing[state.id] > 0
        detached.out_dir, detached.cookies = "synthetic-refreshed", {"synthetic": "refreshed"}

    sched.refresh_spec = refreshed
    sched.on_change = lambda task: seen.append((task, task.spec, list(sched.order), task._input_intent_id))
    sched.wakes.clear()
    result = sched.readmit_done(state, expected_url=PROFILE, options=options,
                               priority=S.PRIORITY_NORMAL, intent_id="current")
    assert isinstance(result, S.DoneReadmission)
    assert (result.outcome, result.task_id, result.url) == ("requeued", state.id, PROFILE)
    assert sched.tasks[state.id] is state and state.spec is original_spec
    assert state.spec.options is not options and state.spec.options.max_items == 7
    assert state.spec.out_dir == "synthetic-refreshed" and state.spec.cookies == {"synthetic": "refreshed"}
    assert seen == [(state, original_spec, [other.id, state.id], "current")]
    assert state.order > other.order and sched.wakes == [True]
    assert not sched._refreshing and not sched._readmitting
    with pytest.raises(FrozenInstanceError):
        result.outcome = "created"


@pytest.mark.parametrize("winner_url", [PROFILE, REELS])
def test_other_owner_wins_without_changing_the_done_candidate(sched, winner_url):
    state = history(sched)
    winner = sched.try_add(spec(winner_url), intent_id="winner")
    before, order = state.to_dict(), list(sched.order)
    sched.changes.clear()
    sched.wakes.clear()
    sched.refresh_spec = lambda value: pytest.fail("a competing owner prevents refresh")
    result = readmit(sched, state)
    assert (result.outcome, result.task_id, result.url) == ("existing", winner.id, winner_url)
    assert state.to_dict() == before and state._input_intent_id == "previous" and sched.order == order
    assert winner._input_intent_id == "winner"
    assert not sched.changes and not sched.wakes and not sched._refreshing


@pytest.mark.parametrize("change", ["removed", "replacement", "url", S.FAILED, S.CANCELED, S.NEED_LOGIN])
def test_changed_candidate_is_stale_and_is_never_replaced_with_a_new_task(sched, change):
    state = history(sched)
    if change == "removed":
        del sched.tasks[state.id]
        sched.order.remove(state.id)
    elif change == "replacement":
        sched.tasks[state.id] = S.TaskState(state.spec, status=S.DONE)
    elif change == "url":
        state.spec.url = "https://www.instagram.com/changed_history/"
        sched.reindex_task(state.id)
    else:
        state.status = change
    before = sched.snapshot()
    sched.refresh_spec = lambda value: pytest.fail("a stale candidate cannot refresh")
    result = readmit(sched, state)
    assert (result.outcome, result.task_id, result.url) == ("stale", "", "")
    assert sched.snapshot() == before and state._input_intent_id == "previous"
    assert not sched.changes and not sched.wakes and not sched._refreshing


@pytest.mark.parametrize("status", [S.QUEUED, S.RUNNING, S.PAUSED])
def test_candidate_already_active_returns_its_owner_snapshot_without_restamping(sched, status):
    state = history(sched)
    state.status = status
    before = state.to_dict()
    result = readmit(sched, state)
    assert (result.outcome, result.task_id, result.url) == ("existing", state.id, PROFILE)
    assert state.to_dict() == before and state._input_intent_id == "previous"
    assert not sched.changes and not sched.wakes


def launch_readmission(sched, state):
    results, errors = [], []

    def run():
        try:
            results.append(readmit(sched, state))
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, results, errors


def test_a_real_tick_cannot_refresh_or_start_while_detached_refresh_is_pending(sched, monkeypatch):
    state = history(sched)
    entered, release = threading.Event(), threading.Event()
    hooks, started = [], []

    def refresh(detached):
        hooks.append(detached)
        entered.set()
        assert release.wait(2)
        detached.out_dir = "refreshed-before-any-worker"

    sched.refresh_spec = refresh
    monkeypatch.setattr(sched, "held_platforms", lambda: set())
    monkeypatch.setattr(sched, "_local_gates", lambda now: (set(), [], []))
    monkeypatch.setattr(sched, "_start_task_thread", lambda *args, **kwargs: started.append(args))
    thread, results, errors = launch_readmission(sched, state)
    try:
        assert entered.wait(1)
        assert state.status == S.QUEUED and sched._refreshing[state.id] > 0
        sched._tick()
        assert state.status == S.QUEUED and len(hooks) == 1 and not started
        assert sched.withdraw_queued({state.id: state}, intent_id="current") == ()
    finally:
        release.set()
        thread.join(2)
    assert not thread.is_alive() and not errors and results[0].outcome == "requeued"
    assert not sched._refreshing and not sched._readmitting


@pytest.mark.parametrize("change", ["removed", "replacement", "token", "cancelled", "spec", "url", "paused", "shutdown"])
def test_late_detached_refresh_cannot_write_to_a_changed_owner_or_notify_it(sched, change):
    state = history(sched)
    original_spec = state.spec
    entered, release = threading.Event(), threading.Event()

    def refresh(detached):
        entered.set()
        assert release.wait(2)
        detached.out_dir, detached.cookies = "stale-result", {"synthetic": "stale"}

    sched.refresh_spec = refresh
    thread, results, errors = launch_readmission(sched, state)
    try:
        assert entered.wait(1)
        with sched._lock:
            if change == "removed":
                del sched.tasks[state.id]
                sched.order.remove(state.id)
            elif change == "replacement":
                sched.tasks[state.id] = S.TaskState(spec(), status=S.QUEUED)
            elif change == "token":
                state._input_intent_id = "newer-explicit-intent"
            elif change == "spec":
                state.spec = spec()
            elif change == "url":
                state.spec.url = REELS
                sched.reindex_task(state.id)
            elif change == "paused":
                state.status = S.PAUSED
            elif change == "shutdown":
                sched._stop = True
            else:
                state.status, state.canceled = S.CANCELED, True
        # Ignore other operations' notifications; the old readmission may add none after release.
        sched.changes.clear()
        sched.wakes.clear()
    finally:
        release.set()
        thread.join(2)
    assert not thread.is_alive() and not errors
    assert (results[0].outcome, results[0].task_id, results[0].url) == ("stale", "", "")
    assert original_spec.out_dir == "synthetic-before" and original_spec.cookies == {"synthetic": "before"}
    assert state.spec.out_dir != "stale-result" and not sched.changes and not sched.wakes
    assert not sched._refreshing and not sched._readmitting


def test_callback_and_refresh_are_both_outside_the_scheduler_lock(sched):
    state = history(sched)
    observed = []

    def observe(stage):
        acquired = threading.Event()

        def reader():
            with sched._lock:
                observed.append(stage)
            acquired.set()

        thread = threading.Thread(target=reader)
        thread.start()
        try:
            assert acquired.wait(1), stage
        finally:
            thread.join(2)
        assert not thread.is_alive()

    sched.refresh_spec = lambda detached: observe("refresh")
    sched.on_change = lambda task: observe("on_change")
    assert readmit(sched, state).outcome == "requeued"
    assert observed == ["refresh", "on_change"]


def test_cancel_then_ordinary_retry_is_detected_even_with_the_same_object_spec_and_token(sched):
    state = history(sched)
    original_spec = state.spec
    entered, release = threading.Event(), threading.Event()
    refresh_calls = []

    def refresh(detached):
        refresh_calls.append(detached)
        entered.set()
        assert release.wait(2)
        detached.out_dir = "old-detached-attempt"

    sched.refresh_spec = refresh
    thread, results, errors = launch_readmission(sched, state)
    try:
        assert entered.wait(1)
        epoch = state._attempt_epoch
        assert sched.cancel(state.id, expected=state, intent_id="current")
        sched.retry(state.id)  # The real legacy API intentionally retains the existing intent marker.
        assert state.spec is original_spec and state._input_intent_id == "current"
        assert state.status == S.QUEUED and not state.canceled and state._attempt_epoch > epoch
        assert len(refresh_calls) == 1
        sched.changes.clear()
        sched.wakes.clear()
    finally:
        release.set()
        thread.join(2)
    assert not thread.is_alive() and not errors and results[0].outcome == "stale"
    assert original_spec.out_dir == "synthetic-before" and not sched.changes and not sched.wakes
    assert not sched._refreshing and not sched._readmitting
    assert "_attempt_epoch" not in state.to_dict()


def test_remove_then_restore_same_object_is_a_new_membership_episode(sched):
    state = history(sched)
    original_spec = state.spec
    entered, release = threading.Event(), threading.Event()

    def refresh(detached):
        entered.set()
        assert release.wait(2)
        detached.out_dir = "from-removed-membership"

    sched.refresh_spec = refresh
    thread, results, errors = launch_readmission(sched, state)
    try:
        assert entered.wait(1)
        epoch, position = state._attempt_epoch, sched._task_positions[state.id]
        with sched._lock:
            del sched.tasks[state.id]
            sched.order.remove(state.id)
            sched.restore(state)
        assert sched.tasks[state.id] is state and state.spec is original_spec
        assert state._attempt_epoch == epoch and state._input_intent_id == "current"
        assert sched._task_positions[state.id] != position
        sched.changes.clear()
        sched.wakes.clear()
    finally:
        release.set()
        thread.join(2)
    assert not thread.is_alive() and not errors and results[0].outcome == "stale"
    assert original_spec.out_dir == "synthetic-before" and not sched.changes and not sched.wakes
    assert not sched._refreshing and not sched._readmitting


def test_post_commit_callback_cannot_rewrite_the_completed_admission_observation(sched):
    state = history(sched)

    def change_after_commit(task):
        task._input_intent_id = "newer-intent-after-commit"

    sched.on_change = change_after_commit
    result = readmit(sched, state)
    assert (result.outcome, result.task_id, result.url) == ("requeued", state.id, PROFILE)
    assert state._input_intent_id == "newer-intent-after-commit" and not sched.wakes


def test_commit_and_hold_release_capture_observation_before_any_later_membership_change(sched):
    state = history(sched)
    actual_lock = sched._lock
    committed, release = threading.Event(), threading.Event()
    readmission_thread, gated = [None], [False]

    class CommitReleaseGate:
        def __enter__(self):
            return actual_lock.__enter__()

        def __exit__(self, *args):
            result = actual_lock.__exit__(*args)
            if (threading.current_thread() is readmission_thread[0] and not gated[0]
                    and state.status == S.QUEUED and not sched._readmitting and not sched._refreshing):
                gated[0] = True
                committed.set()
                assert release.wait(2)
            return result

    sched._lock = CommitReleaseGate()
    results, errors = [], []

    def run():
        readmission_thread[0] = threading.current_thread()
        try:
            results.append(readmit(sched, state))
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert committed.wait(1)
        with sched._lock:
            del sched.tasks[state.id]
            sched.order.remove(state.id)
    finally:
        release.set()
        thread.join(2)
        sched._lock = actual_lock
    assert not thread.is_alive() and not errors
    assert (results[0].outcome, results[0].task_id, results[0].url) == ("requeued", state.id, PROFILE)
    assert not sched.changes and not sched.wakes and not sched.tasks


@pytest.mark.parametrize("change", ["remove", "token", "spec"])
def test_a_changed_owner_before_refresh_entry_is_not_passed_to_the_hook(sched, change):
    state = history(sched)
    transaction_finished, release = threading.Event(), threading.Event()
    actual_lock = sched._lock
    readmission_thread = [None]
    gated = [False]

    class ReleaseGate:
        def __enter__(self):
            return actual_lock.__enter__()

        def __exit__(self, *args):
            result = actual_lock.__exit__(*args)
            if (threading.current_thread() is readmission_thread[0] and not gated[0]
                    and state.status == S.QUEUED and sched._refreshing.get(state.id)):
                gated[0] = True
                transaction_finished.set()
                assert release.wait(2)  # Deliberately outside the real lock, before the owner hook.
            return result

    sched._lock = ReleaseGate()
    sched.refresh_spec = lambda detached: pytest.fail("owner changed before refresh entry")
    results, errors = [], []

    def run():
        readmission_thread[0] = threading.current_thread()
        try:
            results.append(readmit(sched, state))
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert transaction_finished.wait(1)
        with sched._lock:
            if change == "remove":
                del sched.tasks[state.id]
                sched.order.remove(state.id)
            elif change == "token":
                state._input_intent_id = "later-intent"
            else:
                state.spec = spec()
    finally:
        release.set()
        thread.join(2)
        sched._lock = actual_lock
    assert not thread.is_alive() and not errors and results[0].outcome == "stale"
    assert not sched.changes and not sched.wakes and not sched._refreshing and not sched._readmitting


def test_refresh_failure_is_logged_without_leaking_the_admission_hold(sched, monkeypatch):
    state = history(sched)
    logged = []
    monkeypatch.setattr(S, "_scheduler_log", lambda *args: logged.append(args))

    def failed(detached):
        raise OSError("synthetic refresh failure")

    sched.refresh_spec = failed
    result = readmit(sched, state)
    assert result.outcome == "requeued" and state.status == S.QUEUED
    assert logged and len(sched.changes) == len(sched.wakes) == 1
    assert not sched._refreshing and not sched._readmitting


@pytest.mark.parametrize("identity", ["id", "url"])
def test_invalid_detached_identity_discards_the_whole_refresh_but_reports_real_readmission(
        sched, monkeypatch, identity):
    state = history(sched)
    original_spec = state.spec
    task_id = state.id
    logged = []

    def refresh(detached):
        setattr(detached, identity, "invalid-detached-id" if identity == "id" else REELS)
        detached.out_dir = "must-not-commit"
        detached.cookies = {"synthetic": "must-not-commit"}
        detached.options.max_items = 999

    def log(where, text):
        acquired = threading.Event()

        def observe():
            with sched._lock:
                logged.append((where, text))
            acquired.set()

        observer = threading.Thread(target=observe)
        observer.start()
        try:
            assert acquired.wait(1), "refresh-error logging must not hold the scheduler lock"
        finally:
            observer.join(2)
        assert not observer.is_alive()

    sched.refresh_spec = refresh
    monkeypatch.setattr(S, "_scheduler_log", log)
    result = readmit(sched, state)
    assert (result.outcome, result.task_id, result.url) == ("requeued", task_id, PROFILE)
    assert sched.tasks[task_id] is state and state.spec is original_spec and state.id == task_id
    assert original_spec.url == PROFILE and original_spec.out_dir == "synthetic-before"
    assert original_spec.cookies == {"synthetic": "before"} and original_spec.options.max_items == 7
    assert state.status == S.QUEUED and state._input_intent_id == "current"
    assert logged and sched.changes == [state] and sched.wakes == [True]
    assert not sched._refreshing and not sched._readmitting


def test_callback_failure_releases_hold_and_preserves_legacy_exception_order(sched):
    state = history(sched)

    def failed(task):
        assert task is state and not sched._refreshing and not sched._readmitting
        raise RuntimeError("synthetic notification failure")

    sched.on_change = failed
    with pytest.raises(RuntimeError, match="synthetic notification failure"):
        readmit(sched, state)
    assert state.status == S.QUEUED and state._input_intent_id == "current" and not sched.wakes
    assert not sched._refreshing and not sched._readmitting


def test_ordinary_retry_keeps_its_default_contract(sched):
    state = history(sched)
    original_spec = state.spec
    observed = []
    sched.refresh_spec = lambda value: observed.append(value)
    assert sched.retry(state.id) is None
    assert state.spec is original_spec and observed == [original_spec]
    assert state._input_intent_id == "previous" and state.status == S.QUEUED
    assert sched.changes == [state] and sched.wakes == [True]
