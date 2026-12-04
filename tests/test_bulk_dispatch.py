"""The SQLite backlog, real scheduler and bounded resident window work together."""
from __future__ import annotations

import pytest
import threading

from cozone.core.bulk_dispatch import BulkDispatcher
from cozone.core.bulk_queue import BulkQueue
from cozone.core.models import TaskSpec
from cozone.core.scheduler import Scheduler
from cozone.core.task_state import DONE, NEED_LOGIN, PAUSED, QUEUED, RUNNING


@pytest.fixture
def system(tmp_path, fresh_appdata):
    store = BulkQueue(tmp_path / "bulk.db")
    scheduler = Scheduler(lambda: (0, {}), lambda st: None)
    scheduler.paused = True  # No network/process may start in these lifecycle tests.
    template = {"platforms": {"instagram": {"out_dir": str(tmp_path / "media"),
                                          "options": {"max_items": 7}}}}
    unloaded = []
    dispatch = BulkDispatcher(store, scheduler, window=7, chunk=3,
                              on_unloaded=lambda ids: unloaded.extend(ids))
    yield store, scheduler, template, dispatch, unloaded
    dispatch.stop()
    scheduler.shutdown()


def links(n, start=0):
    return "\n".join(f"https://www.instagram.com/bulk_dispatch_{i}/" for i in range(start, start + n))


def test_real_queue_drains_without_growing_scheduler(system):
    store, scheduler, template, dispatch, unloaded = system
    batch = store.import_text(links(113), template)
    seen = set()
    max_resident = 0
    for _ in range(100):
        dispatch.tick()
        max_resident = max(max_resident, len(scheduler.tasks))
        assert len(scheduler.tasks) <= 7
        assert dispatch.task_ids == frozenset(scheduler.tasks)
        with scheduler._lock:
            for st in scheduler.tasks.values():
                assert st.spec.options.max_items == 7
                assert st.id not in seen
                seen.add(st.id)
                st.status, st.ok, st.folder = DONE, 2, "saved-folder"
        if store.get_batch(batch["id"])["counts"]["done"] == 113:
            break
    assert len(seen) == len(unloaded) == 113
    assert max_resident <= 7
    assert not scheduler.tasks
    assert store.get_batch(batch["id"])["status"] == "complete"
    items = store.page_items(batch["id"], limit=100)
    assert len(items) == 100
    saved = store.get_item_by_task_id(items[0]["task_id"])
    assert saved.snapshot["ok"] == 2
    assert "spec" not in saved.snapshot


def test_pause_frees_window_and_resume_uses_same_identity(system):
    store, scheduler, template, dispatch, unloaded = system
    first = store.import_text(links(11), template)
    dispatch.tick()
    first_ids = dispatch.task_ids
    dispatch.action(first["id"], "pause")
    dispatch.tick()
    assert not scheduler.tasks
    assert store.get_batch(first["id"])["counts"]["pending"] == 11
    assert store.get_batch(first["id"])["status"] == "paused"
    second = store.import_text(links(2, 100), template)
    dispatch.tick()
    assert len(scheduler.tasks) == 2
    dispatch.action(second["id"], "cancel")
    dispatch.tick()
    assert not scheduler.tasks
    dispatch.action(first["id"], "resume")
    dispatch.tick()
    assert dispatch.task_ids == first_ids
    assert all(st.status == QUEUED for st in scheduler.tasks.values())
    # v0.16: rows that never started went back clean (unload_queued): no 「上次中断」, no full scan
    assert not any(st.interrupted for st in scheduler.tasks.values())


def test_login_failure_is_durable_and_retry_retains_id(system):
    store, scheduler, template, dispatch, unloaded = system
    batch = store.import_text(links(1), template)
    dispatch.tick()
    task_id = next(iter(dispatch.task_ids))
    st = scheduler.tasks[task_id]
    st.status, st.message = NEED_LOGIN, "请登录 Instagram 后重试"
    dispatch.tick()
    assert not scheduler.tasks
    assert store.get_batch(batch["id"])["counts"]["failed"] == 1
    item = store.get_item_by_task_id(task_id)
    assert item.snapshot["status"] == NEED_LOGIN and "登录" in item.error
    dispatch.action(batch["id"], "retry")
    dispatch.tick()
    assert task_id in scheduler.tasks
    assert scheduler.tasks[task_id].status == QUEUED
    assert scheduler.tasks[task_id].retries == 0


def test_existing_normal_tasks_do_not_starve_later_bulk_urls(system):
    store, scheduler, template, dispatch, unloaded = system
    store.import_text(links(20), template)
    for i in range(10):
        scheduler.add(TaskSpec(f"https://www.instagram.com/bulk_dispatch_{i}/", "instagram", "profile", ""))
    dispatch.tick()
    assert len(dispatch.task_ids) == 3
    assert {scheduler.tasks[i].spec.url for i in dispatch.task_ids}.isdisjoint(
        {f"https://www.instagram.com/bulk_dispatch_{i}/" for i in range(10)})


def test_user_removal_does_not_reappear_and_pending_survives_restart(system):
    store, scheduler, template, dispatch, unloaded = system
    batch = store.import_text(links(9), template)
    dispatch.tick()
    removed = next(iter(dispatch.task_ids))
    scheduler.remove(removed)
    dispatch.tick()
    # v0.16 (C10): an unfinished row taken out of the main list waits as pending, held, and is never claimed again
    assert store.get_item_by_task_id(removed).status == "pending"
    assert store.page_items(batch["id"], status="held")[0]["task_id"] == removed
    ids = dispatch.task_ids
    for task_id in ids:
        scheduler.tasks[task_id].status = RUNNING
    # A real shutdown requeues running tasks and marks interruption before checkpoint.
    scheduler.shutdown()
    dispatch.checkpoint()
    assert store.recover_claims() == len(ids)
    again = Scheduler(lambda: (0, {}), lambda st: None)
    again.paused = True
    d2 = BulkDispatcher(store, again, window=7, chunk=7)
    try:
        d2.tick()
        assert ids.issubset(d2.task_ids)
        assert all(again.tasks[i].interrupted for i in ids)
        assert removed not in d2.task_ids
        assert store.get_batch(batch["id"])["accepted"] == 9
    finally:
        again.shutdown()


def test_individual_pause_stays_in_main_window(system):
    store, scheduler, template, dispatch, unloaded = system
    store.import_text(links(1), template)
    dispatch.tick()
    task_id = next(iter(dispatch.task_ids))
    scheduler.pause(task_id)
    dispatch.tick()
    assert scheduler.tasks[task_id].status == PAUSED
    assert task_id in dispatch.task_ids


def test_individual_pause_survives_checkpoint_and_restart(system):
    store, scheduler, template, dispatch, unloaded = system
    store.import_text(links(1), template)
    dispatch.tick()
    task_id = next(iter(dispatch.task_ids))
    scheduler.pause(task_id)
    scheduler.shutdown()
    dispatch.checkpoint()
    store.recover_claims()
    restored = Scheduler(lambda: (0, {}), lambda st: None)
    restored.paused = True
    d2 = BulkDispatcher(store, restored)
    try:
        d2.tick()
        assert restored.tasks[task_id].status == PAUSED
        assert store.get_item_by_task_id(task_id).snapshot["bulk_user_paused"]
    finally:
        restored.shutdown()


def test_legacy_snapshot_is_atomic_with_concurrent_eviction(system, monkeypatch):
    store, scheduler, template, dispatch, unloaded = system
    batch = store.import_text(links(1), template)
    dispatch.tick()
    captured, release = threading.Event(), threading.Event()
    original = scheduler.snapshot
    def delayed_snapshot():
        data = original()
        captured.set()
        assert release.wait(3)
        return data
    monkeypatch.setattr(scheduler, "snapshot", delayed_snapshot)
    result = []
    saver = threading.Thread(target=lambda: result.extend(dispatch.regular_snapshot()))
    saver.start()
    assert captured.wait(2)
    dispatch.action(batch["id"], "pause")
    evictor = threading.Thread(target=dispatch.tick)
    evictor.start()
    release.set()
    saver.join(3)
    evictor.join(3)
    assert not saver.is_alive() and not evictor.is_alive()
    assert result == []
    assert store.get_batch(batch["id"])["status"] == "paused"
