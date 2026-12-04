"""URL lookup stays independent of the loaded table size, and persisted tasks unload only after all owners exit."""
from __future__ import annotations

import threading
from dataclasses import replace

import pytest

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec


def spec(n=1, url=None, task_id=None):
    kw = {} if task_id is None else {"id": task_id}
    return TaskSpec(url or f"https://x.com/reader/status/{10000 + n}", "x", "single", ".", **kw)


@pytest.fixture
def sched(monkeypatch, fresh_appdata):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    changes = []
    s = S.Scheduler(lambda: (0, {}), changes.append)
    s.changes = changes
    yield s
    s.shutdown()


def test_normalized_lookup_and_pause_cancel_retry_resume_remove(sched):
    st = sched.add(spec(url="https://www.instagram.com/NASA/"))
    alias = "https://instagram.com/nasa"
    assert sched.find_active(alias) is st
    assert sched.pause(st.id) and sched.find_active(alias) is st
    assert sched.resume(st.id) and sched.find_active(alias) is st
    sched.cancel(st.id)
    assert sched.find_active(alias) is None
    sched.retry(st.id)
    assert sched.find_active(alias) is st
    sched.remove(st.id)
    assert sched.find_active(alias) is None and st.id not in sched._task_url_keys


@pytest.mark.parametrize("status", [S.QUEUED, S.RUNNING, S.PAUSED, S.DONE, S.FAILED, S.CANCELED,
                                   S.NEED_LOGIN, S.NEED_VERIFY])
def test_index_checks_live_status_without_needing_a_status_mutation_hook(sched, status):
    st = sched.add(spec())
    st.status = status
    assert sched.find_active(st.spec.url) is (st if status in (S.QUEUED, S.RUNNING, S.PAUSED) else None)
    st.status = S.QUEUED
    assert sched.find_active(st.spec.url) is st


def test_refresh_changes_the_key_even_if_its_callback_raises_after_the_change(sched, monkeypatch):
    st = sched.add(spec())
    old, new = st.spec.url, spec(2).url
    st.status = S.FAILED

    def refresh(sp):
        sp.url = new
        raise RuntimeError("a later settings refresh failed")

    monkeypatch.setattr(S, "_scheduler_log", lambda *args: None)
    sched.refresh_spec = refresh
    sched.retry(st.id)
    assert sched.find_active(old) is None and sched.find_active(new) is st
    assert not sched._refreshing


def test_explicit_spec_replacement_and_unannounced_old_key_never_match(sched):
    st = sched.add(spec())
    old, new, third = st.spec.url, spec(2).url, spec(3).url
    st.spec = replace(st.spec, url=new)
    assert sched.reindex_task(st.id)
    assert sched.find_active(new) is st and sched.find_active(old) is None
    st.spec.url = third
    assert sched.find_active(new) is None  # even a caller that forgot the protocol cannot get a false old-key hit
    assert sched.find_active(third) is st
    assert not sched.reindex_task("missing")


def test_same_key_prefers_original_table_order_even_after_reindex_or_reactivation(sched):
    first, second = sched.add(spec()), sched.add(spec(task_id="second"))
    assert sched.find_active(first.spec.url) is first
    first.status = S.DONE
    assert sched.find_active(first.spec.url) is second
    first.spec.url = spec(2).url
    sched.reindex_task(first.id)
    first.spec.url, first.status = second.spec.url, S.PAUSED
    sched.reindex_task(first.id)
    assert sched.find_active(second.spec.url) is first


def test_restoring_the_same_id_replaces_its_key_without_duplicating_display_order(sched):
    old = sched.add(spec(task_id="same"))
    new = S.TaskState(spec(2, task_id="same"), status=S.PAUSED)
    sched.restore(new)
    assert sched.find_active(old.spec.url) is None and sched.find_active(new.spec.url) is new
    assert sched.order.count("same") == 1


def test_direct_dictionary_mutations_and_replacement_keep_the_index_in_step(sched):
    one, two, three = [S.TaskState(spec(i, task_id=str(i))) for i in range(3)]
    sched.tasks[one.id] = one
    sched.tasks.update({two.id: two})
    assert sched.tasks.setdefault(two.id, three) is two
    sched.tasks.setdefault(three.id, three)
    assert all(sched.find_active(t.spec.url) is t for t in (one, two, three))
    assert sched.tasks.pop(one.id) is one and sched.find_active(one.spec.url) is None
    assert sched.tasks.pop("missing", None) is None
    with pytest.raises(KeyError):
        sched.tasks.pop("missing")
    del sched.tasks[two.id]
    assert sched.find_active(two.spec.url) is None
    assert sched.tasks.popitem() == (three.id, three)
    assert not sched._tasks_by_url and not sched._task_positions
    sched.tasks |= {one.id: one}
    retired = sched.tasks
    sched.tasks = {two.id: two}
    retired.clear()
    retired[three.id] = three
    assert sched.find_active(one.spec.url) is None and sched.find_active(three.spec.url) is None
    assert sched.find_active(two.spec.url) is two
    sched.tasks.clear()
    assert not sched._tasks_by_url and not sched._task_url_keys and not sched._task_positions


def test_reads_are_stable_snapshots_while_the_dispatcher_changes_the_table(sched):
    one = sched.add(spec())
    values, keys, items, iterator, copied = (sched.tasks.values(), sched.tasks.keys(), sched.tasks.items(),
                                            iter(sched.tasks), sched.tasks.copy())
    done = threading.Event()

    def mutate():
        sched.tasks.clear()
        sched.tasks["new"] = S.TaskState(spec(2, task_id="new"))
        done.set()

    thread = threading.Thread(target=mutate)
    thread.start()
    assert done.wait(2)
    thread.join(2)
    assert tuple(values) == (one,) and tuple(keys) == (one.id,) and tuple(items) == ((one.id, one),)
    assert list(iterator) == [one.id] and copied == {one.id: one}


def test_missing_lookup_does_not_scan_or_normalize_the_loaded_tasks(sched, monkeypatch):
    states = [sched.add(spec(i)) for i in range(256)]
    real_key, seen = S._url_key, []

    def normalize(url):
        seen.append(url)
        return real_key(url)

    with monkeypatch.context() as mp:
        mp.setattr(S, "_url_key", normalize)
        mp.setattr(sched.tasks, "values", lambda: pytest.fail("find_active scanned the table"))
        for _ in range(32):
            assert sched.find_active(spec(1000).url) is None
        assert len(seen) == 32
        assert sched.find_active(states[-1].spec.url) is states[-1] and len(seen) == 34


@pytest.mark.parametrize("status", [S.DONE, S.FAILED, S.CANCELED])
def test_forget_unloads_finished_state_without_cancel_change_or_wakeup(sched, status):
    st = sched.add(spec())
    st.status = status
    sched.changes.clear()
    sched._wake.clear()
    sched._wait_refreshed[st.id] = 1.0
    assert sched.forget(st.id) is st
    assert st.id not in sched.tasks and st.id not in sched.order and st.id not in sched._task_positions
    assert st.id not in sched._wait_refreshed and not sched.changes and not sched._wake.is_set()
    assert st.status == status and not st.canceled and sched.forget(st.id) is None


@pytest.mark.parametrize("status", [S.PAUSED, S.NEED_LOGIN, S.NEED_VERIFY])
def test_forget_requires_explicit_dormant_for_parked_or_login_tasks(sched, status):
    st = sched.add(spec())
    st.status = status
    assert sched.forget(st.id) is None
    assert sched.forget(st.id, dormant=True) is st


@pytest.mark.parametrize("status", [S.QUEUED, S.RUNNING])
def test_forget_never_unloads_queued_or_running_tasks(sched, status):
    st = sched.add(spec())
    st.status = status
    assert sched.forget(st.id) is None and sched.forget(st.id, dormant=True) is None


@pytest.mark.parametrize("field,value", [("proc", object()), ("ctl_proc", object()),
                                        ("pausing", True), ("stopping", "pause")])
def test_forget_keeps_a_terminal_task_while_control_or_process_ownership_remains(sched, field, value):
    st = sched.add(spec())
    st.status = S.DONE
    setattr(st, field, value)
    assert sched.forget(st.id, dormant=True) is None
    setattr(st, field, False if field == "pausing" else "" if field == "stopping" else None)


@pytest.mark.parametrize("status", [S.DONE, S.PAUSED, S.NEED_LOGIN, S.NEED_VERIFY])
def test_terminal_notification_does_not_allow_forget_before_the_owning_thread_exits(sched, status):
    st = sched.add(spec())
    notified, release = threading.Event(), threading.Event()
    attempts = []

    def finish():
        st.status, st.proc = status, None
        attempts.append(sched.forget(st.id, dormant=True))
        notified.set()
        release.wait(3)

    thread = sched._start_task_thread((st.id,), finish)
    try:
        assert notified.wait(2) and attempts == [None]
        assert sched.forget(st.id, dormant=True) is None
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and sched.forget(st.id, dormant=True) is st


def test_shared_update_thread_holds_all_of_its_tasks_until_it_exits(sched):
    first, second = sched.add(spec()), sched.add(spec(2))
    first.status = second.status = S.FAILED
    entered, release = threading.Event(), threading.Event()

    def update():
        entered.set()
        release.wait(3)

    thread = sched._start_task_thread((first.id, second.id), update, name="og-auto-update")
    try:
        assert entered.wait(2)
        assert sched.forget(first.id) is None and sched.forget(second.id) is None
    finally:
        release.set()
        thread.join(3)
    assert sched.forget(first.id) is first and sched.forget(second.id) is second


def test_tick_registers_its_real_worker_before_the_terminal_callback(sched, monkeypatch):
    st = sched.add(spec())
    notified, release = threading.Event(), threading.Event()
    attempts = []
    sched.get_limits = lambda: (1, {"x": 1})
    monkeypatch.setattr(sched, "_local_gates", lambda now: (set(), [], []))
    monkeypatch.setattr(sched, "held_platforms", lambda: set())

    def run(state):
        state.status, state.proc = S.DONE, None
        attempts.append(sched.forget(state.id))
        notified.set()
        release.wait(3)

    monkeypatch.setattr(sched, "_run", run)
    sched._tick()
    try:
        assert notified.wait(2) and attempts == [None]
    finally:
        release.set()
        for thread in tuple(sched._task_threads.get(st.id, ())):
            thread.join(3)
    assert sched.forget(st.id) is st


def test_bt_stop_helper_remains_an_owner_after_proc_and_control_are_cleared(sched, monkeypatch):
    st = sched.add(spec())
    st.status = S.DONE
    entered, release = threading.Event(), threading.Event()

    class Proc:
        def wait(self, timeout):
            entered.set()
            release.wait(3)

        def poll(self):
            return 0

    proc = Proc()
    st.ctl_proc = proc
    monkeypatch.setattr(S, "send_control", lambda *args: True)
    sched._stop_worker(st, proc, "pause")
    try:
        assert entered.wait(2)
        st.ctl_proc = None  # _finish cleared the handles before the stop helper returned
        assert sched.forget(st.id) is None
    finally:
        release.set()
        for thread in tuple(sched._task_threads.get(st.id, ())):
            thread.join(3)
    assert sched.forget(st.id) is st


def test_refresh_in_progress_prevents_unloading_the_task(sched):
    st = sched.add(spec())
    st.status = S.DONE
    entered, release = threading.Event(), threading.Event()

    def refresh(sp):
        entered.set()
        release.wait(3)
        sp.url = spec(2).url

    sched.refresh_spec = refresh
    thread = threading.Thread(target=sched._refresh, args=(st,))
    thread.start()
    try:
        assert entered.wait(2) and sched.forget(st.id) is None
    finally:
        release.set()
        thread.join(3)
    assert not sched._refreshing and sched.forget(st.id) is st


@pytest.mark.parametrize("use_restore", [False, True])
@pytest.mark.parametrize("urls", [
    ("https://www.instagram.com/NASA/", "https://instagram.com/nasa"),
    ("https://x.com/reader/status/10001", "https://twitter.com/reader/status/10001"),
])
def test_atomic_admission_has_one_winner_for_twenty_concurrent_normalized_duplicates(sched, use_restore, urls):
    ready = threading.Barrier(20)
    results, errors = [], []

    def add(n):
        try:
            candidate = S.TaskState(spec(n, url=urls[n % 2]))
            ready.wait(5)
            result = sched.try_restore(candidate) if use_restore else sched.try_add(candidate.spec)
            results.append((candidate, result))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=add, args=(n,)) for n in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(6)
    assert not errors and not any(thread.is_alive() for thread in threads)
    winners = [result for _, result in results if result is not None]
    assert len(results) == 20 and len(winners) == len(sched.tasks) == len(sched.order) == len(sched.changes) == 1
    assert sched._seq == 1 and sched.find_active(urls[0]) is winners[0]
    if use_restore:
        assert all(candidate.order is None for candidate, result in results if result is None)


def test_atomic_admission_allows_finished_duplicates_but_keeps_legacy_restore_permissive(sched):
    first = sched.try_add(spec())
    assert first is not None
    first.status = S.PAUSED
    assert sched.try_add(spec(task_id="rejected")) is None
    first.status = S.DONE
    second = sched.try_add(spec(task_id="second"), priority=S.PRIORITY_AUTO)
    assert second is not None and second.priority == S.PRIORITY_AUTO
    third = sched.add(spec(task_id="third"))
    fourth = sched.restore(S.TaskState(spec(task_id="fourth")))
    assert third is not None and fourth is not None and len(sched.tasks) == 4


@pytest.mark.parametrize("method", ["add", "restore", "try_add", "try_restore"])
def test_admission_notification_runs_outside_the_scheduler_lock(sched, method):
    observations = []

    def changed(st):
        entered = threading.Event()

        def read_from_another_thread():
            with sched._lock:
                entered.set()

        probe = threading.Thread(target=read_from_another_thread)
        probe.start()
        observations.append(entered.wait(2))
        probe.join(2)

    sched.on_change = changed
    candidate = S.TaskState(spec())
    argument = candidate if "restore" in method else candidate.spec
    assert getattr(sched, method)(argument) is not None
    assert observations == [True]
