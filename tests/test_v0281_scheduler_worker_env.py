"""Opaque connection capabilities cross the real Popen boundary, never task persistence.

The native Python child uses the production Emitter but only observes its
environment. This tests Scheduler/worker launch plumbing, not a browser session
or authenticated media transfer.
"""
from __future__ import annotations

import copy
from functools import partial
import hashlib
import json
from pathlib import Path
import sys
import threading
import time
import uuid

import pytest

from cozone.core import scheduler as S
from cozone.core import worker as W
from cozone.core.bandwidth_budget import ENV_KEY
from cozone.core.collection_connection import ConnectionSelection, create_connection_spec
from cozone.core.errors import UnsupportedError
from cozone.core.models import TaskOptions, TaskSpec


PIPE = S._CONNECTION_PIPE_ENV
NONCE = S._CONNECTION_NONCE_ENV
CAPABILITY = {PIPE: "\\\\.\\pipe\\og-collection-" + "c" * 32, NONCE: "d" * 64}
CHILD = r'''
import hashlib,json,os,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from cozone.core.events import Emitter
spec=json.loads(sys.stdin.buffer.readline())
keys=('COZONE_COLLECTION_PIPE','COZONE_COLLECTION_NONCE')
record={'spec':spec,'argv':sys.argv,'capabilities':{
    key:hashlib.sha256(os.environ[key].encode()).hexdigest() if key in os.environ else None for key in keys},
    'budget':json.loads(os.environ[sys.argv[3]]) if sys.argv[3] in os.environ else None,
    'pid':os.getpid(),'parent_pid':os.getppid()}
(Path(sys.argv[2])/(spec['id']+'.json')).write_text(json.dumps(record),encoding='utf-8')
em=Emitter()
em.file('ok','')
em.done()
'''


def connected_spec(out, *, item="book", option="pdf"):
    selection = ConnectionSelection(
        kind="ebooks", provider_id="synthetic", item_id=item, option_id=option,
        title="Synthetic connection file", format="pdf", mime="application/pdf",
        source_url="https://catalog.example.invalid/book", origin="https://catalog.example.invalid",
        connection_id="a" * 32, grant_id="b" * 32, request_id=1, generation=2,
        expires_at=time.monotonic() + 300, spec_id=uuid.uuid4().hex)
    return create_connection_spec(selection, str(out), selected=True)


@pytest.fixture
def sched(monkeypatch, fresh_appdata, og_tmp):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    scheduler = S.Scheduler(lambda: (1, {}), lambda state: None, auto_retry=lambda: 3)
    scheduler.out = og_tmp / "new-files"
    scheduler.out.mkdir()
    yield scheduler
    scheduler.shutdown()
    for threads in tuple(scheduler._task_threads.values()):
        for thread in tuple(threads):
            thread.join(8)
            assert not thread.is_alive()


@pytest.fixture
def native_child(monkeypatch, og_tmp):
    root = og_tmp / "environment-observation"
    root.mkdir()
    script = root / "worker.py"
    script.write_text(CHILD, encoding="utf-8")
    repo = Path(__file__).resolve().parents[1]
    command = [sys.executable, "-I", "-B", "-X", "utf8", str(script), str(repo), str(root), ENV_KEY]
    monkeypatch.setattr(S, "worker_command", lambda: (list(command), str(repo)))
    return root


def ready_state(sched, request, *, budget=False):
    state = sched.add(request)
    state.status = S.RUNNING
    with sched._lock:
        run = sched._control_run_locked(state)
        if budget:
            sched._download_policy.refresh({"global_download_kb": 1, "max_tasks": 1}, 1, {})
            assert sched._download_policy.reserve(state, run) is not None
    return state, run


def assert_no_capability_in_task_or_logs(sched, state, fresh_appdata):
    text = json.dumps(state.to_dict(), ensure_ascii=False) + json.dumps(sched.snapshot(), ensure_ascii=False)
    text += "\n".join(path.read_text("utf-8", errors="replace") for path in fresh_appdata.rglob("*.log"))
    assert CAPABILITY[PIPE] not in text and CAPABILITY[NONCE] not in text


@pytest.mark.parametrize("budget", [False, True])
def test_native_target_receives_capability_and_normal_next_child_does_not(
        sched, native_child, monkeypatch, fresh_appdata, budget):
    # A stale parent value is intentionally synthetic and must never become a fallback.
    monkeypatch.setenv(PIPE, "\\\\.\\pipe\\og-collection-" + "e" * 32)
    monkeypatch.setenv(NONCE, "f" * 64)
    before_parent = {key: S.os.environ[key] for key in (PIPE, NONCE)}
    requested = connected_spec(sched.out)
    calls, processes, guards = [], [], []
    real_spawn = S.spawn_worker

    def observed_spawn(*args, **kwargs):
        process = real_spawn(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(S, "spawn_worker", observed_spawn)

    def provider(detached):
        assert not sched._lock._is_owned() and detached is not requested
        assert detached.to_dict() == requested.to_dict()
        calls.append(detached.id)
        guard = sched.capture_connection_owner_guard(detached)
        assert guard()
        guards.append(guard)
        return dict(CAPABILITY)

    sched.connection_worker_environment = provider
    state, run = ready_state(sched, requested, budget=budget)
    sched._run(state)
    assert state.status == S.DONE and run["exited"] and run["finished"]
    record = json.loads((native_child / (state.id + ".json")).read_text("utf-8"))
    # Windows venv python.exe may start the real interpreter as its child.
    # Bind the observed interpreter to the actual Popen, not an assumed PPID.
    assert len(processes) == 1 and record["pid"] > 0
    assert record["pid"] == processes[0].pid or record["parent_pid"] == processes[0].pid
    assert not guards[0]()
    assert record["capabilities"] == {key: hashlib.sha256(value.encode()).hexdigest()
                                      for key, value in CAPABILITY.items()}
    assert (record["budget"] is not None) is budget
    if budget:
        assert record["budget"]["share_bps"] == 1024 and record["budget"]["version"] == 1
    assert not any(value in json.dumps(record["argv"]) for value in CAPABILITY.values())
    assert_no_capability_in_task_or_logs(sched, state, fresh_appdata)
    ordinary = TaskSpec("https://public.example.invalid/file", "sites", "single", str(sched.out))
    public_state, _ = ready_state(sched, ordinary, budget=budget)
    sched._run(public_state)
    public = json.loads((native_child / (public_state.id + ".json")).read_text("utf-8"))
    assert public_state.status == S.DONE and all(value is None for value in public["capabilities"].values())
    assert calls == [state.id]
    assert {key: S.os.environ[key] for key in (PIPE, NONCE)} == before_parent
    assert not sched._download_policy.runs and sched.budget_state()["leased_slots"] == 0


def test_independent_native_probe_strips_stale_parent_capability(native_child, monkeypatch):
    monkeypatch.setenv(PIPE, CAPABILITY[PIPE])
    monkeypatch.setenv(NONCE, CAPABILITY[NONCE])
    request = TaskSpec("https://public.example.invalid/probe", "sites", "single", str(native_child))
    process = S.spawn_worker()
    try:
        S.feed_spec(process, request)
        events = tuple(S.iter_events(process))
        assert process.wait(timeout=8) == 0
        assert any(event.get("t") == "done" for event in events)
        record = json.loads((native_child / (request.id + ".json")).read_text("utf-8"))
        assert all(value is None for value in record["capabilities"].values())
    finally:
        S.close_control(process)
        process.stdout.close()
        if process.poll() is None:
            S.kill_tree(process)
        process.wait(timeout=8)


@pytest.mark.parametrize("bad", [None, {}, {PIPE: CAPABILITY[PIPE]}, {NONCE: CAPABILITY[NONCE]},
                                  {**CAPABILITY, ENV_KEY: "must-not-override-budget"},
                                  {**CAPABILITY, "PATH": "must-not-override-process-path"},
                                  {**CAPABILITY, PIPE: "http://not-a-local-pipe"},
                                  {**CAPABILITY, PIPE: CAPABILITY[PIPE] + "\n"},
                                  {**CAPABILITY, NONCE: "D" * 64},
                                  {**CAPABILITY, NONCE: "d" * 63},
                                  {**CAPABILITY, NONCE: 1}])
def test_invalid_provider_environment_fails_before_popen_and_releases_budget(sched, monkeypatch, bad, fresh_appdata):
    monkeypatch.setattr(S, "spawn_worker", lambda *_args, **_kwargs: pytest.fail("invalid connection launched a worker"))
    sched.connection_worker_environment = lambda _spec: bad
    state, _ = ready_state(sched, connected_spec(sched.out), budget=True)
    sched._run(state)
    assert state.status == S.FAILED and state.error_kind == S.ErrorKind.PERMANENT.value and state.retries == 0
    assert not sched._download_policy.runs and sched.budget_state()["leased_slots"] == 0
    assert_no_capability_in_task_or_logs(sched, state, fresh_appdata)


def test_missing_or_throwing_hook_never_logs_provider_exception_or_launches(sched, monkeypatch, fresh_appdata):
    monkeypatch.setattr(S, "spawn_worker", lambda *_args, **_kwargs: pytest.fail("unconnected task launched a worker"))
    for provider in (None, lambda _spec: (_ for _ in ()).throw(RuntimeError(CAPABILITY[NONCE]))):
        sched.connection_worker_environment = provider
        state, _ = ready_state(sched, connected_spec(sched.out), budget=True)
        sched._run(state)
        assert state.status == S.FAILED and "重新连接" in state.message and state.retries == 0
        assert_no_capability_in_task_or_logs(sched, state, fresh_appdata)
    assert not sched._download_policy.runs


def test_ordinary_task_never_calls_the_optional_provider(sched, native_child):
    sched.connection_worker_environment = lambda _spec: pytest.fail("ordinary task acquired a session")
    state, _ = ready_state(sched, TaskSpec("https://public.example.invalid/file", "sites", "single", str(sched.out)))
    sched._run(state)
    assert state.status == S.DONE


@pytest.mark.parametrize("mutation", ["outgoing", "live", "replacement", "membership"])
def test_provider_cannot_change_or_retarget_the_reserved_attempt(sched, monkeypatch, mutation):
    request = connected_spec(sched.out)
    state, run = ready_state(sched, request, budget=True)
    replacement = None
    monkeypatch.setattr(S, "spawn_worker", lambda *_args, **_kwargs: pytest.fail("changed task launched a worker"))

    def provider(outgoing):
        nonlocal replacement
        if mutation == "outgoing":
            outgoing.out_dir += "-unapproved"
        elif mutation == "live":
            state.spec.out_dir += "-changed"
        elif mutation == "replacement":
            replacement = S.TaskState(copy.deepcopy(state.spec))
            sched.tasks[state.id] = replacement
        else:
            sched.tasks.pop(state.id)
            sched.tasks[state.id] = state
        return dict(CAPABILITY)

    sched.connection_worker_environment = provider
    sched._run(state)
    assert not sched._download_policy.runs and run["finished"]
    if mutation in ("outgoing", "live"):
        assert state.status == S.FAILED
    elif replacement is not None:
        assert sched.tasks[state.id] is replacement and replacement.status == S.QUEUED


def test_cancel_during_provider_export_never_starts_a_child(sched, monkeypatch):
    state, _ = ready_state(sched, connected_spec(sched.out), budget=True)
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(S, "spawn_worker", lambda *_args, **_kwargs: pytest.fail("cancelled task launched a worker"))

    def provider(_spec):
        entered.set()
        assert release.wait(4)
        return dict(CAPABILITY)

    sched.connection_worker_environment = provider
    thread = threading.Thread(target=sched._run, args=(state,))
    thread.start()
    try:
        assert entered.wait(4)
        sched.cancel(state.id)
    finally:
        release.set()
        thread.join(8)
    assert not thread.is_alive() and state.status == S.CANCELED and not sched._download_policy.runs


@pytest.mark.parametrize("change", ["replacement", "membership", "cancel"])
def test_actual_delayed_popen_child_is_reaped_without_feeding_a_stale_spec(
        sched, native_child, monkeypatch, change):
    state, run = ready_state(sched, connected_spec(sched.out), budget=True)
    entered, release = threading.Event(), threading.Event()
    processes, fed = [], []
    real_spawn = S.spawn_worker
    sched.connection_worker_environment = lambda _spec: dict(CAPABILITY)

    def delayed_spawn(*args, **kwargs):
        process = real_spawn(*args, **kwargs)  # This is an actual child assigned to the original Job.
        processes.append(process)
        entered.set()
        assert release.wait(4)
        return process

    monkeypatch.setattr(S, "spawn_worker", delayed_spawn)
    monkeypatch.setattr(S, "feed_spec", lambda *_: fed.append(True))
    thread = threading.Thread(target=sched._run, args=(state,))
    thread.start()
    replacement = None
    try:
        assert entered.wait(4)
        if change == "replacement":
            replacement = S.TaskState(copy.deepcopy(state.spec))
            sched.tasks[state.id] = replacement
        elif change == "membership":
            sched.tasks.pop(state.id)
            sched.tasks[state.id] = state
        else:
            sched.cancel(state.id)
    finally:
        release.set()
        thread.join(15)
    assert not thread.is_alive() and len(processes) == 1 and not fed
    assert processes[0].poll() is not None and processes[0].stdin.closed and processes[0].stdout.closed
    assert run["exited"] and run["finished"] and not sched._download_policy.runs
    assert state.proc is None
    if replacement is not None:
        assert sched.tasks[state.id] is replacement and replacement.status == S.QUEUED and replacement.proc is None
    if change == "cancel":
        assert state.status == S.CANCELED


def test_connection_and_public_collection_share_stable_identity_without_changing_task_id(sched):
    selected = connected_spec(sched.out)
    public = TaskSpec("https://public.example.invalid/file.pdf", "sites", "single", str(sched.out), options=TaskOptions(
        media={"version": 1, "selected": True, "collection": dict(
            version=1, kind="ebooks", provider_id="synthetic", item_id="book", option_id="pdf", recording_id="",
            title="Synthetic public file", format="pdf", lossless_only=False, quality=None,
            availability="public", drm=False, source_url="https://public.example.invalid/book")}))
    owner = sched.admit(public)
    result = sched.admit(selected)
    assert not result.created and result.task_id == owner.task_id and selected.id != owner.task_id


def test_connection_worker_route_never_calls_the_anonymous_candidate_validator(sched, monkeypatch):
    from cozone.core import media_admission

    monkeypatch.setattr(media_admission, "candidate_from_spec", lambda *_args, **_kwargs: pytest.fail("connection downgraded"))
    request = connected_spec(sched.out)
    route = W._captured_media_route(request)
    assert route.url == request.url and route.platform.value == "sites" and route.kind.value == "single"
    request.options.media["candidate"] = {}
    with pytest.raises(UnsupportedError, match="重新连接"):
        W._captured_media_route(request)


def test_malformed_connection_cannot_fall_back_to_an_ordinary_launch(sched, monkeypatch):
    request = connected_spec(sched.out)
    request.options.media["connection"] = {}
    monkeypatch.setattr(S, "spawn_worker", lambda *_args, **_kwargs: pytest.fail("malformed connection spawned"))
    sched.connection_worker_environment = lambda _spec: pytest.fail("malformed connection called provider")
    state, _ = ready_state(sched, request)
    sched._run(state)
    assert state.status == S.FAILED and "重新连接" in state.message
    with pytest.raises(UnsupportedError):
        W._captured_media_route(request)


@pytest.mark.parametrize("change", ["canceled", "pausing", "stopping", "status", "shutdown", "exiting",
                                     "finished", "exited", "epoch", "input_intent", "run", "spec",
                                     "output", "connection", "replacement", "membership"])
def test_connection_owner_guard_rejects_changes_and_never_adopts_a_later_owner(sched, change):
    state, run = ready_state(sched, connected_spec(sched.out))
    detached = copy.deepcopy(state.spec)
    guard = sched.capture_connection_owner_guard(detached)
    assert guard() and guard()
    restore = None
    with sched._lock:
        if change in ("canceled", "pausing"):
            setattr(state, change, True)
            restore = partial(setattr, state, change, False)
        elif change == "stopping":
            state.stopping = "cancel"
            restore = partial(setattr, state, "stopping", "")
        elif change == "status":
            state.status = S.PAUSED
            restore = partial(setattr, state, "status", S.RUNNING)
        elif change in ("shutdown", "exiting"):
            attr = "_stop" if change == "shutdown" else "_exiting"
            setattr(sched, attr, True)
            restore = partial(setattr, sched, attr, False)
        elif change in ("finished", "exited"):
            run[change] = True
            restore = partial(run.update, {change: False})
        elif change == "epoch":
            state._attempt_epoch = getattr(state, "_attempt_epoch", 0) + 1
        elif change == "input_intent":
            state._input_intent_id = "new-input-intent"
        elif change == "run":
            state._control_run_record = dict(run)
        elif change == "spec":
            state.spec = copy.deepcopy(state.spec)
        elif change == "output":
            state.spec.out_dir += "-another-target"
        elif change == "connection":
            state.spec.options.media["connection"]["grant_id"] = "c" * 32
        elif change == "replacement":
            sched.tasks[state.id] = S.TaskState(copy.deepcopy(state.spec))
        else:
            sched.tasks.pop(state.id)
            sched.tasks[state.id] = state
    assert not guard()
    if restore is not None:
        with sched._lock:
            restore()
        assert not guard()  # One observed revocation is irreversible for this grant.


@pytest.mark.parametrize("unavailable", ["absent", "ordinary", "queued", "no_run", "malformed",
                                          "changed_selection", "changed_target", "old_spec_run", "old_epoch_run",
                                          "empty_run", "invalid_run_token"])
def test_connection_owner_capture_is_fail_closed_and_never_creates_a_run(sched, unavailable):
    request = (TaskSpec("https://public.example.invalid/file", "sites", "single", str(sched.out))
               if unavailable == "ordinary" else connected_spec(sched.out))
    if unavailable == "absent":
        state = None
    elif unavailable in ("queued", "no_run"):
        state = sched.add(request)
        if unavailable == "no_run":
            state.status = S.RUNNING
    else:
        state, _ = ready_state(sched, request)
    detached = copy.deepcopy(request)
    if unavailable == "malformed":
        detached.options.media["connection"] = {}
    elif unavailable == "changed_selection":
        detached.options.media["connection"]["grant_id"] = "c" * 32
    elif unavailable == "changed_target":
        detached.out_dir += "-unapproved"
    elif unavailable == "old_spec_run":
        state.spec = copy.deepcopy(state.spec)
    elif unavailable == "old_epoch_run":
        state._attempt_epoch = getattr(state, "_attempt_epoch", 0) + 1
    elif unavailable == "empty_run":
        state._control_run_record = {}
    elif unavailable == "invalid_run_token":
        state._control_run_record["token"] = ""
    old_run = getattr(state, "_control_run_record", None)
    guard = sched.capture_connection_owner_guard(detached)
    assert not guard() and not guard()
    assert getattr(state, "_control_run_record", None) is old_run


def test_real_cancel_retry_uses_a_fresh_guard_not_the_previous_attempt(sched):
    state, run = ready_state(sched, connected_spec(sched.out))
    old_guard = sched.capture_connection_owner_guard(copy.deepcopy(state.spec))
    assert old_guard()
    assert sched.cancel(state.id)
    assert not old_guard()
    sched._finish_guard(state, [], False)
    assert state.status == S.CANCELED
    sched.retry(state.id)
    assert state.status == S.QUEUED
    state.status = S.RUNNING
    with sched._lock:
        replacement_run = sched._control_run_locked(state)
    assert replacement_run is not run and not old_guard()
    fresh_guard = sched.capture_connection_owner_guard(copy.deepcopy(state.spec))
    assert fresh_guard()
