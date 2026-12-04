"""Atomic admission observations, callback boundaries and the legacy try_add contract."""
from dataclasses import FrozenInstanceError, asdict
import threading

import pytest

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec


PROFILE = "https://www.instagram.com/admission_test/"
REELS = PROFILE + "reels/"


def spec(url=PROFILE):
    return TaskSpec(url, "instagram", "profile", "synthetic-downloads",
                    cookies={"file": "SYNTHETIC-NEVER-READ"})


@pytest.fixture
def sched(monkeypatch, fresh_appdata):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    changes, wakes = [], []
    scheduler = S.Scheduler(lambda: (0, {}), changes.append)
    monkeypatch.setattr(scheduler._wake, "set", lambda: wakes.append(True))
    scheduler.changes, scheduler.wakes = changes, wakes
    yield scheduler
    scheduler.shutdown()


def test_admission_is_a_frozen_value_with_the_created_identity(sched):
    request = spec()
    result = sched.admit(request, priority=S.PRIORITY_AUTO, intent_id="first-intent")
    state = sched.tasks[result.task_id]
    assert isinstance(result, S.TaskAdmission)
    assert asdict(result) == {"created": True, "task_id": request.id, "url": PROFILE}
    assert state.spec is request and state.priority == S.PRIORITY_AUTO
    assert state._input_intent_id == "first-intent"
    assert sched.changes == [state] and sched.wakes == [True]
    with pytest.raises(FrozenInstanceError):
        result.url = REELS


@pytest.mark.parametrize("status", [S.QUEUED, S.RUNNING, S.PAUSED])
def test_existing_other_page_returns_its_locked_url_without_mutation(sched, status):
    assert S._url_key(PROFILE) == S._url_key(REELS)
    owner = sched.try_add(spec(REELS), priority=S.PRIORITY_AUTO, intent_id="owner-intent")
    owner.status = status
    before, order = owner.to_dict(), list(sched.order)
    sched.changes.clear()
    sched.wakes.clear()
    result = sched.admit(spec(PROFILE), intent_id="loser-intent")
    assert asdict(result) == {"created": False, "task_id": owner.id, "url": REELS}
    assert owner.to_dict() == before and sched.order == order
    assert owner._input_intent_id == "owner-intent"
    assert not sched.changes and not sched.wakes
    # This is an observation, not a mutable handle or a lease on future ownership.
    with sched._lock:
        owner.spec.url = "https://www.instagram.com/changed_after_observation/"
        sched.reindex_task(owner.id)
        del sched.tasks[owner.id]
        sched.order.remove(owner.id)
    assert (result.task_id, result.url) == (owner.id, REELS)


def test_two_concurrent_admissions_report_the_same_winner(sched):
    barrier = threading.Barrier(3)
    outcomes, errors = [], []

    def submit(url, token):
        try:
            barrier.wait(2)
            outcomes.append((token, sched.admit(spec(url), intent_id=token)))
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=submit, args=(url, token))
               for url, token in [(PROFILE, "profile-intent"), (REELS, "reels-intent")]]
    for thread in threads:
        thread.start()
    barrier.wait(2)
    for thread in threads:
        thread.join(2)
    assert not any(thread.is_alive() for thread in threads) and not errors
    assert len(outcomes) == 2 and sum(result.created for _, result in outcomes) == 1
    created_token, created = next(row for row in outcomes if row[1].created)
    _, existing = next(row for row in outcomes if not row[1].created)
    assert (existing.task_id, existing.url) == (created.task_id, created.url)
    assert len(sched.tasks) == len(sched.order) == len(sched.changes) == len(sched.wakes) == 1
    assert sched.tasks[created.task_id]._input_intent_id == created_token


def test_creation_callback_runs_unlocked_and_cannot_change_the_observed_snapshot(sched):
    observed, obtained = [], threading.Event()

    def changed(state):
        def mutate():
            with sched._lock:
                observed.append((state.id, state._input_intent_id, sched.tasks[state.id] is state))
                state.spec.url = REELS
                sched.reindex_task(state.id)
                del sched.tasks[state.id]
                sched.order.remove(state.id)
            obtained.set()

        thread = threading.Thread(target=mutate)
        thread.start()
        try:
            assert obtained.wait(1), "on_change must not hold the scheduler lock"
        finally:
            thread.join(2)
        assert not thread.is_alive()

    sched.on_change = changed
    request = spec()
    result = sched.admit(request, intent_id="created-intent")
    assert observed == [(request.id, "created-intent", True)]
    assert asdict(result) == {"created": True, "task_id": request.id, "url": PROFILE}
    assert not sched.tasks and not sched.order and sched.wakes == [True]


@pytest.mark.parametrize("status", [S.DONE, S.FAILED, S.CANCELED, S.NEED_LOGIN, S.NEED_VERIFY])
def test_terminal_record_does_not_take_active_ownership(sched, status):
    previous = sched.try_add(spec(), intent_id="previous-intent")
    previous.status = status
    result = sched.admit(spec(), intent_id="new-intent")
    assert result.created and result.task_id != previous.id and result.url == PROFILE
    assert sched.find_active(PROFILE) is sched.tasks[result.task_id]
    assert previous._input_intent_id == "previous-intent"


def test_old_try_add_keeps_taskstate_or_none_and_callback_before_wakeup(sched):
    observed = []
    sched.on_change = lambda state: observed.append(
        (state, sched.tasks[state.id] is state, state._input_intent_id, list(sched.wakes)))
    state = sched.try_add(spec(), S.PRIORITY_AUTO, intent_id="legacy")
    assert isinstance(state, S.TaskState)
    assert observed == [(state, True, "legacy", [])] and sched.wakes == [True]
    assert sched.try_add(spec(REELS), intent_id="rejected") is None
    assert state._input_intent_id == "legacy" and len(observed) == len(sched.wakes) == 1


@pytest.mark.parametrize("entry", ["try_add", "admit"])
def test_default_call_does_not_create_or_persist_an_intent_marker(sched, entry):
    request = spec()
    result = getattr(sched, entry)(request)
    state = sched.tasks[request.id]
    assert not hasattr(state, "_input_intent_id") and state.priority == S.PRIORITY_NORMAL
    assert "_input_intent_id" not in state.to_dict()
    if entry == "try_add":
        assert result is state
    else:
        assert asdict(result) == {"created": True, "task_id": state.id, "url": PROFILE}


@pytest.mark.parametrize("entry", ["try_add", "admit"])
def test_callback_error_preserves_insert_and_does_not_emit_a_later_wakeup(sched, entry):
    def failed(state):
        assert sched.tasks[state.id] is state and state._input_intent_id == "before-callback"
        raise RuntimeError("synthetic callback failure")

    sched.on_change = failed
    request = spec()
    with pytest.raises(RuntimeError, match="synthetic callback failure"):
        getattr(sched, entry)(request, intent_id="before-callback")
    assert sched.tasks[request.id].spec is request and not sched.wakes


def test_admission_reads_no_cookie_guard_path_or_network(sched, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("admission only observes and inserts memory state")

    for name in ("held_platforms", "platform_states", "gate_text", "_local_gates"):
        monkeypatch.setattr(sched, name, forbidden)
    for name in ("root_available", "net_reachable", "free_space"):
        monkeypatch.setattr(S, name, forbidden)
    monkeypatch.setattr(S._guard, "held", forbidden)
    monkeypatch.setattr(S._guard, "all_held", forbidden, raising=False)
    first = sched.admit(spec(), intent_id="one")
    second = sched.admit(spec(REELS), intent_id="two")
    assert first.created and not second.created and first.task_id == second.task_id
