"""Snapshot side effects and atomic receipt withdrawal at the real scheduler seam."""
import threading
import time

import pytest

from cozone.core import scheduler as S
from cozone.core.local_wait_view import LocalWaitSnapshot, WaitTask, project
from cozone.core.models import TaskSpec


@pytest.fixture
def sched(monkeypatch):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    scheduler = S.Scheduler(lambda: (1, {}), lambda state: None)
    yield scheduler
    scheduler.shutdown()


def add(sched, **changes):
    spec = TaskSpec(platform="instagram", kind="profile", url="https://www.instagram.com/example/",
                    out_dir=r"C:\downloads", cookies={"file": "FAKE-NEVER-OPENED"})
    for key, value in changes.items():
        setattr(spec, key, value)
    return sched.add(spec)


def test_snapshot_and_projection_never_read_guard_or_probe(sched, monkeypatch):
    task = add(sched)
    task.local_wait = "root"
    sched.paused = True
    sched._platform_pauses["instagram"] = "test pause"
    sched.cooldown_until["instagram"] = time.time() + 300
    sched._holding.add("instagram")
    def forbidden(*args, **kwargs):
        raise AssertionError("snapshot must copy memory only")
    for name in ("held_platforms", "platform_states", "gate_text", "_local_gates"):
        monkeypatch.setattr(sched, name, forbidden)
    monkeypatch.setattr(S._guard, "held", forbidden)
    monkeypatch.setattr(S._guard, "all_held", forbidden)
    monkeypatch.setattr(S, "root_available", forbidden)
    monkeypatch.setattr(S, "net_reachable", forbidden)
    monkeypatch.setattr(sched._probes, "get", forbidden)
    snapshot = sched.peek_wait_snapshot([task.id])
    reasons = project(snapshot)
    assert {r.code for r in reasons} == {"root", "queue_paused", "platform_paused", "cooldown", "verification"}
    assert snapshot.verification_known is False
    assert task.local_wait == "root" and sched._holding == {"instagram"}


def test_local_recheck_only_expires_selected_local_cache(sched, monkeypatch):
    task = add(sched)
    task.local_wait = "disk"
    sched.paused = True
    sched._platform_pauses["instagram"] = "test pause"
    sched._holding.add("instagram")
    sched.cooldown_until["instagram"] = 9999999999
    forgotten = []
    monkeypatch.setattr(sched._probes, "forget", forgotten.append)
    wakes = []
    monkeypatch.setattr(sched._wake, "set", lambda: wakes.append(True))
    assert sched.request_local_recheck([task.id]) == (task.id,)
    assert {key[0] for key in forgotten} == {"root", "disk"}
    assert not wakes
    assert task.local_wait == "disk" and sched.paused
    assert sched._holding == {"instagram"} and sched.cooldown_until["instagram"] == 9999999999
    task.local_wait = "net"
    forgotten.clear()
    assert sched.request_local_recheck([task.id]) == () and not forgotten


def test_withdraw_missing_identity_is_safe(sched):
    assert sched.withdraw_queued({"missing": None}) == ()


@pytest.mark.parametrize("field,value", [("started", 1), ("ended", 1), ("status", S.RUNNING),
                                            ("status", S.PAUSED), ("proc", object()),
                                            ("ctl_proc", object()), ("pausing", True), ("stopping", "cancel"),
                                            ("canceled", True)])
def test_withdraw_refuses_started_running_paused_and_process_objects(sched, field, value):
    task = add(sched)
    setattr(task, field, value)
    assert sched.withdraw_queued({task.id: task}) == ()
    assert sched.tasks[task.id] is task and task.id in sched.order
    # Avoid production shutdown attempting to stop a deliberately fake process.
    task.proc = task.ctl_proc = None
    task.status = S.QUEUED


@pytest.mark.parametrize("attribute", ["_refreshing", "_task_threads", "_worker_threads"])
def test_withdraw_refuses_owned_refresh_or_worker(sched, attribute):
    task = add(sched)
    getattr(sched, attribute)[task.id] = 1 if attribute == "_refreshing" else {threading.current_thread()}
    try:
        assert sched.withdraw_queued({task.id: task}) == ()
    finally:
        getattr(sched, attribute).clear()


def test_withdraw_replacement_and_start_race(sched):
    task = add(sched)
    expected = {task.id: task}
    replacement = S.TaskState(task.spec)
    sched.tasks[task.id] = replacement
    assert sched.withdraw_queued(expected) == ()
    assert sched.tasks[task.id] is replacement
    sched.tasks[task.id] = task
    # Start holds the same mutex as withdrawal. Withdrawal loses and must preserve it.
    ready = threading.Event()
    release = threading.Event()
    def start():
        with sched._lock:
            task.started = 123
            task.status = S.RUNNING
            ready.set()
            release.wait(2)
    thread = threading.Thread(target=start)
    thread.start()
    assert ready.wait(1)
    timer = threading.Timer(.05, release.set)
    timer.start()
    assert sched.withdraw_queued(expected) == ()
    thread.join(2)
    timer.join(2)
    task.status = S.QUEUED


def test_withdraw_removes_exact_new_object_without_cancelling(sched, monkeypatch):
    task = add(sched)
    monkeypatch.setattr(sched, "remove", lambda *a, **k: pytest.fail("not cancellation"))
    monkeypatch.setattr(sched, "cancel", lambda *a, **k: pytest.fail("not cancellation"))
    assert sched.withdraw_queued({task.id: task}) == (task.id,)
    assert task.id not in sched.tasks and task.id not in sched.order
    assert not sched._tasks_by_url
    assert sched.withdraw_queued({task.id: task}) == ()


def test_expected_cancel_refuses_old_receipt_replacement(sched):
    original = add(sched)
    replacement = S.TaskState(original.spec)
    sched.tasks[original.id] = replacement
    assert sched.cancel(original.id, expected=original) is False
    assert not original.canceled and not replacement.canceled
    assert sched.cancel(original.id, expected=replacement) is True
    assert replacement.status == S.CANCELED and replacement.canceled
    assert sched.cancel(original.id, expected=replacement) is False


def test_expected_cancel_never_holds_scheduler_lock_during_kill(sched, monkeypatch):
    original = add(sched)
    original.status = S.RUNNING
    class Process:
        def poll(self):
            return None
    process = original.proc = Process()
    killing, release = threading.Event(), threading.Event()
    controlled = []
    def kill(proc):
        controlled.append(proc)
        killing.set()
        assert release.wait(2)
    monkeypatch.setattr(S, "_kill_tree", kill)
    worker = threading.Thread(target=lambda: sched.cancel(original.id, expected=original))
    worker.start()
    assert killing.wait(1)
    # The native stop is blocked, yet another owner can obtain the lock and replace this ID.
    assert sched._lock.acquire(timeout=.2)
    try:
        replacement = S.TaskState(original.spec)
        sched.tasks[original.id] = replacement
    finally:
        sched._lock.release()
        release.set()
    worker.join(2)
    assert not worker.is_alive() and controlled == [process]
    assert not replacement.canceled and replacement.status == S.QUEUED
    original.proc = None


def test_receipt_intent_rejects_same_object_new_manual_admission(sched):
    task = add(sched)
    task._input_intent_id = "first-receipt"
    expected = {task.id: task}
    # A different explicit admission can reuse this TaskState; identity alone is insufficient.
    task._input_intent_id = "new-manual-receipt"
    assert sched.withdraw_queued(expected, intent_id="first-receipt") == ()
    assert sched.cancel(task.id, expected=task, intent_id="first-receipt") is False
    assert task.status == S.QUEUED and not task.canceled
    assert sched.cancel(task.id, expected=task, intent_id="new-manual-receipt") is True


def test_matching_intent_can_withdraw_and_missing_marker_refuses(sched):
    task = add(sched)
    assert sched.withdraw_queued({task.id: task}, intent_id="receipt") == ()
    task._input_intent_id = "receipt"
    assert sched.withdraw_queued({task.id: task}, intent_id="receipt") == (task.id,)


def test_old_receipt_cancel_during_retry_cannot_cancel_new_intent(sched, monkeypatch):
    task = add(sched)
    task.status, task.started = S.DONE, 123
    task._input_intent_id = "old"
    requeued, release = threading.Event(), threading.Event()
    original = sched._requeue
    def blocked_requeue(*args, **kwargs):
        original(*args, **kwargs)
        requeued.set()
        assert release.wait(2)
    monkeypatch.setattr(sched, "_requeue", blocked_requeue)
    retry = threading.Thread(target=lambda: sched.retry(task.id, intent_id="new"))
    retry.start()
    assert requeued.wait(1)
    cancelled = []
    cancel = threading.Thread(target=lambda: cancelled.append(sched.cancel(task.id, expected=task, intent_id="old")))
    cancel.start()
    release.set()
    retry.join(2)
    cancel.join(2)
    assert not retry.is_alive() and not cancel.is_alive()
    assert cancelled == [False] and task._input_intent_id == "new"
    assert task.status == S.QUEUED and not task.canceled


def test_ordinary_retry_keeps_marker_and_early_return_cannot_restamp(sched):
    task = add(sched)
    task._input_intent_id = "old"
    sched.retry(task.id, intent_id="must-not-apply")  # Already queued.
    assert task._input_intent_id == "old"
    task.status = S.RUNNING
    sched.retry(task.id, intent_id="must-not-apply")
    assert task._input_intent_id == "old"
    task.status = S.DONE
    sched.retry(task.id)
    assert task.status == S.QUEUED and task._input_intent_id == "old"
    assert "_input_intent_id" not in task.to_dict()


def test_admission_and_retry_marker_exist_before_callbacks(sched):
    observed = []
    sched.on_change = lambda st: observed.append(getattr(st, "_input_intent_id", None))
    spec = TaskSpec("https://www.instagram.com/example/", "instagram", "profile", "C:\\")
    task = sched.try_add(spec, intent_id="first")
    assert task is not None and observed == ["first"]
    assert sched.try_add(spec, intent_id="duplicate") is None
    assert task._input_intent_id == "first" and observed == ["first"]
    task.status = S.DONE
    refreshed = []
    sched.refresh_spec = lambda spec: refreshed.append(task._input_intent_id)
    sched.retry(task.id, intent_id="second")
    assert observed == ["first", "second"] and refreshed == ["second"]
    assert "_input_intent_id" not in task.to_dict()


def test_wait_projection_keeps_domains_separate_and_groups_queue_pause():
    tasks = (WaitTask("a", "sites", "C:\\", S.QUEUED, site_key="one.example"),
             WaitTask("b", "sites", "C:\\", S.QUEUED, site_key="two.example"),
             WaitTask("c", "instagram", "C:\\", S.QUEUED))
    snapshot = LocalWaitSnapshot(100, tasks, queue_paused=True,
                                 site_cooldowns=(("one.example", 200), ("two.example", 200)))
    reasons = project(snapshot)
    cooldowns = [r for r in reasons if r.code == "cooldown"]
    assert len(cooldowns) == 2
    assert {r.task_ids for r in cooldowns} == {("a",), ("b",)}
    assert any("one.example" in r.text for r in cooldowns)
    assert [r.task_ids for r in reasons if r.code == "queue_paused"] == [("a", "b", "c")]


@pytest.mark.parametrize("change", ["withdraw", "replace"])
def test_real_tick_chosen_object_cannot_start_after_ownership_change(sched, monkeypatch, change):
    task = add(sched)
    selected, release = threading.Event(), threading.Event()
    started, refreshed = [], []
    monkeypatch.setattr(sched, "held_platforms", lambda: {})
    monkeypatch.setattr(sched, "_local_gates", lambda now: ({}, [], []))
    original = sched._refresh
    def blocked_refresh(st):
        selected.set()
        assert release.wait(2)
        original(st)
    monkeypatch.setattr(sched, "_refresh", blocked_refresh)
    sched.refresh_spec = lambda spec: refreshed.append(spec)
    monkeypatch.setattr(sched, "_start_task_thread", lambda *args, **kwargs: started.append(args))
    worker = threading.Thread(target=sched._tick)
    worker.start()
    assert selected.wait(1)
    try:
        if change == "withdraw":
            assert sched.withdraw_queued({task.id: task}) == (task.id,)
        else:
            with sched._lock:
                replacement = S.TaskState(task.spec)
                sched.tasks[task.id] = replacement
            assert sched.withdraw_queued({task.id: task}) == ()
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive() and not started and not refreshed
    assert task.started == 0 and task.status == S.QUEUED
    if change == "replace":
        assert sched.tasks[task.id] is replacement and replacement.status == S.QUEUED
