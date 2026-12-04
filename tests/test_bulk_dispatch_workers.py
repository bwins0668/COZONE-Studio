"""Small offline process-level loops for the durable queue, dispatcher and real Scheduler lifecycle."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from cozone.core import scheduler as S
from cozone.core.bulk_dispatch import BulkDispatcher
from cozone.core.bulk_queue import BulkQueue


# The existing real-worker pattern in test_task_control: read the actual feed_spec, write a local resume point,
# and emit actual worker events. No platform, login, socket, browser or user's filesystem is involved.
WORKER = r'''
import json, os, sys, time
from pathlib import Path
spec = json.loads(sys.stdin.read())
root = Path(spec['out_dir'])
root.mkdir(parents=True, exist_ok=True)
config = json.loads((root / 'worker.json').read_text())
tid = spec['id']
attempt_file = root / (tid + '.attempt')
attempt = int(attempt_file.read_text()) + 1 if attempt_file.exists() else 1
attempt_file.write_text(str(attempt))
part = root / (tid + '.part')
with part.open('ab') as handle:
    handle.write(b'x')
def emit(**event):
    print('@@OG ' + json.dumps(event), flush=True)
emit(t='log', level='info', msg='START ' + tid + ' ' + str(attempt))
emit(t='total', n=1)
emit(t='bytes', name=part.name, done=part.stat().st_size, total=100)
while config.get('hold') and not (root / 'release').exists():
    time.sleep(0.02)
time.sleep(config.get('delay', 0.03))
if config.get('fail_first') and attempt == 1:
    kind = 'need_login' if config.get('login') else 'permanent'
    emit(t='error', msg='test worker first-attempt failure', kind=kind, need_login=kind == 'need_login')
    emit(t='done', ok=0, skip=0, fail=1)
else:
    final = root / (tid + '.bin')
    os.replace(part, final)
    emit(t='file', status='ok', path=str(final))
    emit(t='done', ok=1, skip=0, fail=0)
'''


def wait_until(predicate, timeout=25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.025)
    return bool(predicate())


@pytest.fixture
def systems(monkeypatch, og_tmp, fresh_appdata):
    monkeypatch.setattr(S, "worker_command", lambda: ([sys.executable, "-X", "utf8", "-c", WORKER], None))
    made = []
    gates = []

    def make(*, hold=False, fail_first=False, login=False, db=None, media=None, changed=None):
        root = Path(media or og_tmp / f"media-{len(made)}")
        root.mkdir(parents=True, exist_ok=True)
        (root / "worker.json").write_text(json.dumps({"hold": hold, "fail_first": fail_first, "login": login}))
        store = BulkQueue(db or og_tmp / f"queue-{len(made)}.db")
        box = SimpleNamespace(store=store, media=root, scheduler=None, dispatch=None, unloaded=[],
                              errors=[], max_resident=0, max_running=0, guarded=[], procs={})

        def on_change(st):
            scheduler = box.scheduler
            with scheduler._lock:
                box.max_resident = max(box.max_resident, len(scheduler.tasks))
                box.max_running = max(box.max_running, sum(t.status == S.RUNNING for t in scheduler.tasks.values()))
                if st.proc is not None:
                    box.procs[st.id] = st.proc
                owners = [t for t in scheduler._task_threads.get(st.id, ()) if t.is_alive()]
            if st.status in (S.DONE, S.FAILED, S.CANCELED, S.PAUSED, S.NEED_LOGIN, S.NEED_VERIFY) and owners:
                box.guarded.append(scheduler.forget(st.id, dormant=True))
            if changed is not None:
                changed(box, st)

        scheduler = box.scheduler = S.Scheduler(lambda: (3, {"instagram": 3}), on_change)

        def on_unloaded(ids):
            with scheduler._lock:
                for tid in ids:
                    if any(t.is_alive() for t in scheduler._task_threads.get(tid, ())):
                        box.errors.append(f"unloaded live owner: {tid}")
                    proc = box.procs.get(tid)
                    if proc is not None and proc.poll() is None:
                        box.errors.append(f"unloaded live process: {tid}")
            box.unloaded.extend(ids)

        box.dispatch = BulkDispatcher(store, scheduler, window=7, chunk=3,
                                                 on_unloaded=on_unloaded)
        box.template = {"platforms": {"instagram": {"out_dir": str(root), "options": {"stop_on_existing": 5}}}}
        made.append(box)
        return box

    make.gates = gates
    yield make
    for gate in gates:
        gate.set()
    for box in made:
        box.dispatch.stop()
        box.scheduler.shutdown()
    for box in made:
        with box.scheduler._lock:
            threads = {thread for group in box.scheduler._task_threads.values() for thread in group}
        for thread in threads:
            thread.join(5)


def add(box, count, start=0):
    text = "\n".join(f"https://www.instagram.com/bulk_process_{i}/" for i in range(start, start + count))
    batch = box.store.import_text(text, box.template)
    box.dispatch.start()
    box.dispatch.wake()
    return batch["id"]


def counts(box, batch):
    return box.store.get_batch(batch)["counts"]


def assert_finished(box, batch, expected):
    assert wait_until(lambda: counts(box, batch)["done"] == expected), box.store.get_batch(batch)
    assert wait_until(lambda: not box.dispatch.task_ids and not box.scheduler.tasks)
    assert box.store.get_batch(batch)["status"] == "complete"
    assert box.max_resident <= 7 and box.max_running <= 3
    assert not box.errors and all(value is None for value in box.guarded)


def running_started(box, minimum=1):
    return [st for st in box.scheduler.tasks.values() if st.status == S.RUNNING and
            any(message.startswith("START ") for _, _, message in st.logs)][:minimum]


def test_real_workers_drain_thirty_rows_with_bounded_window_and_safe_terminal_unload(systems):
    box = systems()
    batch = add(box, 30)
    assert_finished(box, batch, 30)
    rows = box.store.page_items(batch, limit=100)
    assert len(rows) == len({r["task_id"] for r in rows}) == len(box.unloaded) == 30
    assert box.guarded and len(list(box.media.glob("*.bin"))) == 30
    assert all(int(path.read_text()) == 1 for path in box.media.glob("*.attempt"))


def test_running_batch_pause_unloads_stopped_workers_and_resume_keeps_identity_and_part(systems):
    box = systems(hold=True)
    batch = add(box, 3)
    assert wait_until(lambda: len(running_started(box, 3)) == 3)
    ids = {st.id for st in box.scheduler.tasks.values()}
    box.dispatch.action(batch, "pause")
    assert wait_until(lambda: box.store.batch_status(batch) == "paused" and not box.dispatch.task_ids)
    assert not box.scheduler.tasks and counts(box, batch)["pending"] == 3
    assert len(list(box.media.glob("*.part"))) == 3
    (box.media / "release").touch()
    box.dispatch.action(batch, "resume")
    assert_finished(box, batch, 3)
    assert {r["task_id"] for r in box.store.page_items(batch, limit=10)} == ids
    assert all(int(path.read_text()) == 2 for path in box.media.glob("*.attempt"))


def test_cancel_running_batch_releases_window_and_does_not_reappear(systems):
    box = systems(hold=True)
    batch = add(box, 3)
    assert wait_until(lambda: len(running_started(box, 3)) == 3)
    box.dispatch.action(batch, "cancel")
    assert wait_until(lambda: counts(box, batch)["canceled"] == 3 and not box.dispatch.task_ids)
    assert not box.scheduler.tasks and box.store.batch_status(batch) == "canceled"
    box.dispatch.wake()
    assert counts(box, batch)["claimed"] == counts(box, batch)["pending"] == 0
    assert not box.errors


def test_stop_checkpoint_recover_uses_same_ids_and_finishes_existing_parts(systems):
    first = systems(hold=True)
    batch = add(first, 3)
    assert wait_until(lambda: len(running_started(first, 3)) == 3)
    ids = first.dispatch.task_ids
    assert first.dispatch.stop()
    first.scheduler.shutdown()
    first.dispatch.checkpoint()
    saved = [first.store.get_item_by_task_id(tid) for tid in ids]
    assert all(row.snapshot["status"] == S.QUEUED and row.snapshot["interrupted"] for row in saved)
    assert first.store.recover_claims() == 3
    (first.media / "release").touch()
    second = systems(hold=True, db=first.store.path, media=first.media)
    second.dispatch.start()
    assert_finished(second, batch, 3)
    assert {r["task_id"] for r in second.store.page_items(batch, limit=10)} == ids
    assert all(int(path.read_text()) == 2 for path in second.media.glob("*.attempt"))


def test_real_failed_workers_retry_under_the_same_durable_identity(systems):
    box = systems(fail_first=True)
    batch = add(box, 3)
    assert wait_until(lambda: counts(box, batch)["failed"] == 3 and not box.dispatch.task_ids)
    before = {r["task_id"] for r in box.store.page_items(batch, limit=10)}
    box.dispatch.action(batch, "retry")
    assert_finished(box, batch, 3)
    assert {r["task_id"] for r in box.store.page_items(batch, limit=10)} == before
    assert all(int(path.read_text()) == 2 for path in box.media.glob("*.attempt"))


def test_resume_while_a_running_pause_is_still_finishing_does_not_leave_a_stuck_paused_row(systems, monkeypatch):
    box = systems(hold=True)
    entered, release = threading.Event(), threading.Event()
    systems.gates.append(release)
    finish = box.scheduler._finish

    def delayed_finish(st, *args, **kwargs):
        if st.pausing and not entered.is_set():
            entered.set()
            release.wait(5)
        return finish(st, *args, **kwargs)

    monkeypatch.setattr(box.scheduler, "_finish", delayed_finish)
    batch = add(box, 1)
    assert wait_until(lambda: running_started(box))
    box.dispatch.action(batch, "pause")
    assert entered.wait(5)
    box.dispatch.action(batch, "resume")
    assert wait_until(lambda: box.store.batch_status(batch) == "ready")
    (box.media / "release").touch()
    release.set()
    assert_finished(box, batch, 1)


@pytest.mark.parametrize("action,login", [("retry", False), ("cancel", True)])
def test_batch_action_during_a_terminal_callback_waits_for_worker_exit_without_losing_intent(systems, action, login):
    entered, release = threading.Event(), threading.Event()
    systems.gates.append(release)

    def changed(box, st):
        if st.status in (S.FAILED, S.NEED_LOGIN) and not entered.is_set():
            entered.set()
            release.wait(5)

    box = systems(fail_first=True, login=login, changed=changed)
    batch = add(box, 1)
    assert entered.wait(5)
    box.dispatch.action(batch, action)
    # The batch action must be processed before the old attempt's thread is allowed to leave.
    if action == "cancel":
        assert wait_until(lambda: box.store.batch_status(batch) == "canceled")
    else:
        assert wait_until(lambda: box.dispatch._actions.empty())
    release.set()
    if action == "retry":
        assert_finished(box, batch, 1)
        assert int(next(box.media.glob("*.attempt")).read_text()) == 2
    else:
        assert wait_until(lambda: not box.dispatch.task_ids and counts(box, batch)["claimed"] == 0)
        assert not box.scheduler.tasks and not box.errors
