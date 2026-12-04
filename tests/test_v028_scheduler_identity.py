"""Stable collection admission uses real Scheduler locks and lifecycle transitions."""
from __future__ import annotations

import copy
import threading

import pytest

from cozone.core import scheduler as S
from cozone.core.collection_intent import collection_identity
from cozone.core.models import TaskOptions, TaskSpec


def intent(*, item="recording-1", option="original.flac", kind="music"):
    return dict(version=1, kind=kind, provider_id="synthetic", item_id=item, option_id=option,
                recording_id="track-1", title="Synthetic recording", format="flac" if kind == "music" else "epub",
                lossless_only=False, quality=None, availability="public", drm=False,
                source_url="https://catalog.example.invalid/item/recording")


def spec(out, *, signature="first", item="recording-1", option="original.flac", kind="music", url=None):
    media = dict(version=1, selected=True, collection=intent(item=item, option=option, kind=kind))
    return TaskSpec(url or "https://media.example.invalid/file?signature=" + signature,
                    "sites", "single", str(out), options=TaskOptions(media=media))


@pytest.fixture
def sched(monkeypatch, fresh_appdata, tmp_path):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    changes = []
    scheduler = S.Scheduler(lambda: (0, {}), changes.append)
    scheduler.changes = changes
    scheduler.out = tmp_path / "synthetic-downloads"
    yield scheduler
    scheduler.shutdown()


def test_rotating_signature_returns_original_owner_without_mutation(sched):
    first = spec(sched.out)
    created = sched.admit(first, intent_id="original-selection")
    owner = sched.tasks[created.task_id]
    sched.changes.clear()
    sched._wake.clear()
    second = spec(sched.out, signature="rotated")
    result = sched.admit(second, intent_id="different-selection")
    assert not result.created and (result.task_id, result.url) == (owner.id, first.url)
    assert owner.spec is first and owner._input_intent_id == "original-selection"
    assert len(sched.tasks) == 1 and not sched.changes and not sched._wake.is_set()
    assert second.id != owner.id and sched.find_active_spec(second) is owner
    assert sched.find_active(second.url) is None  # The old URL-only query remains URL-only.


def test_two_concurrent_signed_urls_admit_exactly_one_uuid(sched):
    requests = [spec(sched.out, signature=signature) for signature in ("one", "two")]
    barrier = threading.Barrier(3)
    results, errors = [], []

    def submit(request):
        try:
            barrier.wait(3)
            results.append(sched.admit(request))
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=submit, args=(request,)) for request in requests]
    for thread in threads:
        thread.start()
    barrier.wait(3)
    for thread in threads:
        thread.join(3)
    assert not errors and not any(thread.is_alive() for thread in threads)
    assert sum(result.created for result in results) == 1
    assert len({(result.task_id, result.url) for result in results}) == 1
    assert len(sched.tasks) == len(sched.order) == len(sched.changes) == 1
    assert results[0].task_id in {request.id for request in requests}
    assert results[0].task_id != collection_identity(requests[0])


@pytest.mark.parametrize("change", ["item", "option", "kind"])
def test_distinct_collection_intents_do_not_merge_even_when_url_matches(sched, change):
    first = spec(sched.out)
    sched.admit(first)
    kwargs = {"item": "different-recording"} if change == "item" else {
        "option": "different-quality"} if change == "option" else {"kind": "ebooks"}
    second = spec(sched.out, url=first.url, **kwargs)
    result = sched.admit(second)
    assert result.created and result.task_id == second.id and result.task_id != first.id
    assert sched.find_active_spec(second).spec is second
    assert len(sched.tasks) == 2


@pytest.mark.parametrize("status", [S.QUEUED, S.RUNNING, S.PAUSED, S.DONE, S.FAILED, S.CANCELED,
                                   S.NEED_LOGIN, S.NEED_VERIFY])
def test_live_status_qualifies_stable_identity_without_full_table_rebuild(sched, status):
    owner = sched.add(spec(sched.out))
    owner.status = status
    query = spec(sched.out, signature="later")
    assert sched.find_active_spec(query) is (owner if owner.unfinished else None)
    owner.status = S.QUEUED
    assert sched.find_active_spec(query) is owner


def test_cancel_retry_terminal_readmission_and_remove_keep_identity(sched):
    owner = sched.add(spec(sched.out))
    query = spec(sched.out, signature="later")
    sched.cancel(owner.id)
    assert sched.find_active_spec(query) is None
    sched.retry(owner.id)
    assert sched.find_active_spec(query) is owner
    sched.cancel(owner.id)
    next_owner = sched.admit(query)
    assert next_owner.created and next_owner.task_id != owner.id
    # An explicit retry cannot revive the older row alongside the new selection.
    sched.retry(owner.id)
    assert owner.status == S.CANCELED and sched.find_active_spec(owner.spec).id == next_owner.task_id
    sched.remove(next_owner.task_id)
    sched.retry(owner.id)
    assert sched.find_active_spec(query) is owner


def test_paused_duplicate_from_permissive_restore_cannot_resume_twice(sched):
    owner = sched.add(spec(sched.out))
    duplicate = S.TaskState(spec(sched.out, signature="restored"), status=S.PAUSED)
    sched.restore(duplicate)  # Explicit restore retains the old permissive table contract.
    assert not sched.resume(duplicate.id) and duplicate.status == S.PAUSED
    assert sched.find_active_spec(owner.spec) is owner


def test_persisted_restore_and_try_restore_use_stable_identity(sched):
    owner = sched.add(spec(sched.out))
    saved = owner.to_dict()
    sched.tasks.clear()
    sched.order.clear()
    restored = sched.restore(S.TaskState.from_dict(saved))
    candidate = S.TaskState(spec(sched.out, signature="new-signature"))
    assert sched.try_restore(candidate) is None and candidate.order is None
    result = sched.admit(candidate.spec)
    assert not result.created and result.task_id == restored.id


def test_structural_replacement_pop_clear_and_reindex_remove_stale_keys(sched):
    owner = sched.add(spec(sched.out))
    old_query = spec(sched.out, signature="rotated")
    owner.spec.options.media["collection"] = intent(item="changed")
    # A stale bucket can never claim the old identity; it repairs the observed row.
    assert sched.find_active_spec(old_query) is None
    new_query = spec(sched.out, item="changed", signature="new")
    assert sched.find_active_spec(new_query) is owner
    replacement = S.TaskState(spec(sched.out, item="replacement"))
    sched.tasks = {replacement.id: replacement}
    assert sched.find_active_spec(new_query) is None
    assert sched.find_active_spec(replacement.spec) is replacement
    sched.tasks.pop(replacement.id)
    assert sched.find_active_spec(replacement.spec) is None
    assert not sched._tasks_by_collection and not sched._task_collection_keys
    sched.restore(owner)
    sched.tasks.clear()
    assert not sched._tasks_by_collection and not sched._task_collection_keys


def test_collection_lookup_never_scans_unrelated_task_history(sched, monkeypatch):
    for index in range(256):
        sched.add(spec(sched.out, item=f"different-{index}", signature=str(index)))
    with monkeypatch.context() as guard:
        guard.setattr(sched.tasks, "values", lambda: pytest.fail("collection lookup scanned task history"))
        guard.setattr(sched.tasks, "items", lambda: pytest.fail("collection lookup scanned task history"))
        for index in range(32):
            assert sched.find_active_spec(spec(sched.out, item="absent", signature=str(index))) is None


@pytest.mark.parametrize("bad", [None, {}, {"version": 1}, "not-an-intent", ["not-an-intent"]])
def test_malformed_collection_stays_inert_and_intact_for_worker_refusal(sched, bad):
    request = spec(sched.out)
    request.options.media["collection"] = copy.deepcopy(bad)
    original_media = copy.deepcopy(request.options.media)
    created = sched.admit(request)
    assert created.created and sched.tasks[created.task_id].spec.options.media == original_media
    assert S._safe_collection_key(request) is None
    assert not sched._tasks_by_collection


def test_normal_tasks_keep_url_normalization_and_legacy_retry_behavior(sched):
    ordinary = TaskSpec("https://www.instagram.com/NASA/", "instagram", "profile", str(sched.out))
    first = sched.admit(ordinary)
    alias = TaskSpec("https://instagram.com/nasa/reels/", "instagram", "profile", str(sched.out))
    result = sched.admit(alias)
    assert not result.created and result.task_id == first.task_id
    previous = sched.tasks[first.task_id]
    previous.status = S.FAILED
    other = sched.admit(alias)
    sched.retry(previous.id)
    assert other.created and previous.status == S.QUEUED  # Legacy retry is intentionally permissive.


def test_collection_can_share_a_legacy_url_without_losing_its_own_identity(sched):
    url = "https://media.example.invalid/shared-file"
    ordinary = sched.admit(TaskSpec(url, "sites", "single", str(sched.out)))
    selected = spec(sched.out, url=url)
    collection = sched.admit(selected)
    assert collection.created and collection.task_id != ordinary.task_id
    assert sched.find_active_spec(selected).id == collection.task_id
    assert not sched.admit(TaskSpec(url, "sites", "single", str(sched.out))).created
    sched.remove(ordinary.task_id)
    assert sched.find_active_spec(selected).id == collection.task_id
    assert sched.find_active(url).id == collection.task_id
    assert collection.task_id in sched.tasks


def test_done_readmission_reserves_prospective_identity_during_refresh(sched):
    previous = sched.add(spec(sched.out, item="old"))
    previous.status = S.DONE
    options = TaskOptions(media=dict(version=1, selected=True, collection=intent(item="selected")))
    entered, release = threading.Event(), threading.Event()
    results = []

    def refresh(_detached):
        entered.set()
        assert release.wait(3)

    sched.refresh_spec = refresh
    thread = threading.Thread(target=lambda: results.append(sched.readmit_done(
        previous, expected_url=previous.spec.url, options=options, intent_id="selected-again")))
    thread.start()
    try:
        assert entered.wait(3)
        contender = sched.admit(spec(sched.out, item="selected", signature="rotated"))
        assert not contender.created and contender.task_id == previous.id
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and results[0].outcome == "requeued"


def test_done_readmission_observes_existing_prospective_collection_owner(sched):
    previous = sched.add(spec(sched.out, item="old"))
    previous.status = S.DONE
    owner = sched.add(spec(sched.out, item="selected", signature="other"))
    options = TaskOptions(media=dict(collection=intent(item="selected")))
    before = previous.to_dict()
    result = sched.readmit_done(previous, expected_url=previous.spec.url, options=options, intent_id="again")
    assert result.outcome == "existing" and result.task_id == owner.id
    assert previous.to_dict() == before


def test_control_checks_refreshed_collection_before_commit(sched):
    previous = sched.add(spec(sched.out, item="old"))
    previous.status = S.FAILED
    owner = sched.add(spec(sched.out, item="selected", signature="other"))

    def refresh(detached):
        detached.options.media["collection"] = intent(item="selected")

    sched.refresh_spec = refresh
    plan = sched.prepare_control("retry", sched.capture_control_refs([previous.id]))
    result = sched.apply_control(plan)
    assert result.items[0].outcome == "skipped" and result.items[0].reason == "owner_conflict"
    assert previous.status == S.FAILED and sched.find_active_spec(owner.spec) is owner


def test_collection_refresh_never_exposes_a_changed_identity_in_place(sched, monkeypatch):
    previous = sched.add(spec(sched.out))
    previous.status = S.FAILED
    original_spec = previous.spec
    entered, release = threading.Event(), threading.Event()

    def refresh(detached):
        assert detached is not original_spec
        detached.options.media["collection"] = intent(item="different")
        detached.out_dir = "must-not-commit-with-changed-identity"
        entered.set()
        assert release.wait(3)

    monkeypatch.setattr(S, "_scheduler_log", lambda *_: None)
    sched.refresh_spec = refresh
    thread = threading.Thread(target=lambda: sched.retry(previous.id))
    thread.start()
    try:
        assert entered.wait(3)
        assert previous.spec is original_spec and original_spec.options.media["collection"]["item_id"] == "recording-1"
        contender = sched.admit(spec(sched.out, signature="during-refresh"))
        assert not contender.created and contender.task_id == previous.id
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and original_spec.options.media["collection"]["item_id"] == "recording-1"
    assert original_spec.out_dir == str(sched.out)


def test_collection_refresh_copy_failure_releases_preparation_reservation(sched, monkeypatch):
    owner = sched.add(spec(sched.out))
    real_copy = copy.deepcopy
    called = []

    def failed_copy(value, *args, **kwargs):
        if value is owner.spec:
            raise RuntimeError("synthetic detached copy failure")
        return real_copy(value, *args, **kwargs)

    monkeypatch.setattr(S.copy, "deepcopy", failed_copy)
    monkeypatch.setattr(S, "_scheduler_log", lambda *_: None)
    sched.refresh_spec = called.append
    sched._refresh(owner)
    assert not called and not sched._refreshing
    assert sched.find_active_spec(spec(sched.out, signature="after-copy-failure")) is owner
    assert owner.status == S.QUEUED


def test_finish_callback_failure_cannot_auto_retry_beside_new_collection_owner(sched, monkeypatch):
    previous = sched.add(spec(sched.out))
    previous.status = S.RUNNING
    previous.ok = 1  # The controlled worker outcome completed one file.
    admitted = []

    def changed(state):
        if state is previous and state.status == S.DONE:
            admitted.append(sched.admit(spec(sched.out, signature="new-after-done")))
            raise RuntimeError("synthetic owner callback failure")

    monkeypatch.setattr(S, "_scheduler_log", lambda *_: None)
    sched.on_change = changed
    sched._finish_guard(previous, [], False, completed=True)
    assert len(admitted) == 1 and admitted[0].created
    assert previous.status == S.FAILED
    assert sched.find_active_spec(previous.spec).id == admitted[0].task_id


def test_auto_update_does_not_park_a_terminal_collection_with_another_owner(sched):
    previous = sched.add(spec(sched.out))
    previous.status = S.FAILED
    owner = sched.add(spec(sched.out, signature="new-owner"))
    sched.apply_updates = lambda: {}
    sched._auto_update_and_requeue("sites", [previous])
    assert previous.status == S.FAILED and sched.find_active_spec(owner.spec) is owner


def test_stable_admission_does_not_read_guard_storage_or_network(sched, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("collection admission must only read in-memory intent")

    for name in ("root_available", "net_reachable", "free_space"):
        monkeypatch.setattr(S, name, forbidden)
    monkeypatch.setattr(S._guard, "held", forbidden)
    first = sched.admit(spec(sched.out))
    second = sched.admit(spec(sched.out, signature="later"))
    assert first.created and not second.created and first.task_id == second.task_id
