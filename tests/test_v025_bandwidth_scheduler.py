"""External unexecuted draft: real scheduler/Popen ownership; child only emulates event protocol."""

import json
import sys
import time
from pathlib import Path

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.bandwidth_budget import ENV_KEY


CHILD = r"""
import json,os,sys,time
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from cozone.core.events import PREFIX
root=Path(sys.argv[2]);spec=json.loads(sys.stdin.buffer.readline())
(root/(spec['id']+'.json')).write_text(json.dumps({'spec':spec,'lease':os.environ.get(sys.argv[3])}),encoding='utf-8')
print(PREFIX+json.dumps(dict(t='bandwidth_wait',waiting=True,rate_bps=8,wait_s=2)),flush=True)
end=time.monotonic()+15
while not (root/(spec['id']+'.end')).exists():
    if time.monotonic()>end: raise TimeoutError('parent did not finish own child')
    time.sleep(.02)
print(PREFIX+json.dumps(dict(t='done',ok=0,skip=0,fail=0,incomplete=False)),flush=True)
"""


def pump(pred, timeout=10):
    end = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < end
        time.sleep(0.02)


def test_running_old_unlimited_child_keeps_new_budget_pending_and_never_mutates_spec(
    og_tmp, fresh_appdata, monkeypatch
):
    own = og_tmp / "protocol"
    own.mkdir()
    child = own / "worker.py"
    child.write_text(CHILD, encoding="utf-8")
    repo = Path(__file__).resolve().parents[1]
    monkeypatch.setattr(
        S,
        "worker_command",
        lambda: ([sys.executable, "-I", "-B", "-X", "utf8", str(child), str(repo), str(own), ENV_KEY], str(repo)),
    )
    config = dict(global_download_kb=0)
    sched = S.Scheduler(lambda: (2, {"bt": 0}), lambda state: None)
    sched.get_download_policy = lambda: dict(config)
    monkeypatch.setattr(sched, "_local_gates", lambda now: (set(), [], []))
    first = sched.add(TaskSpec("https://www.bilibili.com/video/BV1111111111", "bilibili", "single", str(og_tmp)))
    second = sched.add(TaskSpec("https://www.youtube.com/watch?v=abcdefghijk", "youtube", "single", str(og_tmp)))
    # Start exactly one original worker; the normal queue remains intact.
    sched.get_limits = lambda: (1, {"bt": 0})
    try:
        sched._tick()
        pump(lambda: (own / (first.id + ".json")).exists())
        raw = json.loads((own / (first.id + ".json")).read_text(encoding="utf-8"))
        assert raw["lease"] is None
        config["global_download_kb"] = 1
        sched._tick()
        state = sched.budget_state()
        assert state["pending"] and state["effective_bps"] == 0 and state["requested_bps"] == 1024
        assert second.status == S.QUEUED and not (own / (second.id + ".json")).exists()
        pump(lambda: first.bandwidth_wait is not None)
        assert first.bandwidth_wait == dict(active=True, rate_bps=8, wait_seconds=2.0)
        assert not sched.cooldown_until and not sched.site_cooldown
        (own / (first.id + ".end")).touch()
        pump(lambda: first.status != S.RUNNING)
        # Terminal row alone is insufficient if its original event reader / process has not retired.
        for _ in range(100):
            sched._tick()
            if (own / (second.id + ".json")).exists():
                break
            time.sleep(0.02)
        pump(lambda: (own / (second.id + ".json")).exists())
        outgoing = json.loads((own / (second.id + ".json")).read_text(encoding="utf-8"))
        assert json.loads(outgoing["lease"])["share_bps"] == 1024
        assert "global_download_kb" not in outgoing["spec"]["options"]
        assert first.spec.options.speed_limit_kb == second.spec.options.speed_limit_kb == 0
        assert sched.budget_state()["effective_bps"] == 1024 and not sched.budget_state()["pending"]
    finally:
        for task in (first, second):
            (own / (task.id + ".end")).touch()
        sched.shutdown()
        for threads in tuple(sched._task_threads.values()):
            for thread in tuple(threads):
                thread.join(8)
                assert not thread.is_alive()


def test_opt_in_long_wait_yields_ordinary_platform_without_shortening_real_cooldown(fresh_appdata, og_tmp, monkeypatch):
    from types import SimpleNamespace

    killed = []
    monkeypatch.setattr(S, "_kill_tree", lambda proc: killed.append(proc))
    sched = S.Scheduler(lambda: (1, {}), lambda state: None)
    sched.clock = lambda: 100.0
    spec = TaskSpec("https://x.com/alice/status/123456789", "x", "single", str(og_tmp))
    st = sched.add(spec)
    st.status = S.RUNNING
    st.proc = SimpleNamespace(poll=lambda: 0)
    try:
        sched._download_policy.yield_long_waits = True
        sched.cooldown_until["x"] = 900.0
        original = st.proc
        sched._rate_limit_wait(st, 300)
        assert killed == [original] and st.pausing
        assert sched._yield_until[st.id] == 900.0
        # An explicit user pause wins over the already accepted automatic yield.
        assert sched.pause(st.id)
        assert st.id not in sched._yield_until
        sched._finish_guard(st, [], False, root_ok=True)
        assert st.status == S.PAUSED and not st.canceled
    finally:
        sched.shutdown()


def test_cut_waits_and_protected_account_error_never_auto_yield(fresh_appdata, og_tmp, monkeypatch):
    from types import SimpleNamespace

    killed = []
    monkeypatch.setattr(S, "_kill_tree", lambda proc: killed.append(proc))
    sched = S.Scheduler(lambda: (1, {}), lambda state: None)
    sched.clock = lambda: 100.0
    st = sched.add(TaskSpec("https://x.com/alice/status/123456789", "x", "single", str(og_tmp)))
    st.status = S.RUNNING
    st.proc = SimpleNamespace(poll=lambda: 0)
    try:
        sched._download_policy.yield_long_waits = True
        sched._rate_limit_wait(st, 300, cut=True)
        assert not killed and not st.pausing and st.id not in sched._yield_until
        run = sched._control_run_locked(st)
        run["protected_wait_error"] = True
        sched._rate_limit_wait(st, 300)
        assert not killed and not st.pausing and st.id not in sched._yield_until
        assert sched.cooldown_until["x"] >= 400.0
    finally:
        sched.shutdown()
