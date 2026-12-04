"""Scheduler: cancelling a RUNNING task kills the worker process tree and ends in CANCELED.

The worker is a fake: a small Python program (``worker_command`` is monkey-patched) that reads the
TaskSpec from stdin, spawns a grandchild (stands in for ffmpeg / the second interpreter of a venv
stub), reports both pids as ``@@OG`` log events and then sleeps.  No network, no engines.
"""
from __future__ import annotations

import re
import subprocess
import sys
import threading
import time

import pytest

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.settings import logs_dir

SLOW_WORKER = r"""
import json, os, subprocess, sys, time
sys.stdin.read()
def ev(d): print('@@OG ' + json.dumps(d), flush=True)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
ev({'t': 'log', 'level': 'info', 'msg': 'PIDS %d %d' % (os.getpid(), child.pid)})
ev({'t': 'total', 'n': 1})
for i in range(1200):
    ev({'t': 'bytes', 'name': 'big.mp4', 'done': i * 1000, 'total': 10_000_000})
    time.sleep(0.1)
ev({'t': 'file', 'status': 'ok', 'path': 'never.mp4'})
ev({'t': 'done', 'ok': 1, 'skip': 0, 'fail': 0})
"""


def _alive(pid: int) -> bool:
    if sys.platform != "win32":
        try:
            import os
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    return str(pid) in out


def _wait(pred, timeout: float) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


@pytest.fixture
def slow_sched(monkeypatch, fresh_appdata):
    monkeypatch.setattr(S, "worker_command", lambda: ([sys.executable, "-X", "utf8", "-c", SLOW_WORKER], None))
    monkeypatch.setattr(S, "RETRY_DELAY", 0.5)
    changes: list[tuple[str, str]] = []
    ev = threading.Event()

    def on_change(st):
        changes.append((st.id, st.status))
        ev.set()

    sched = S.Scheduler(lambda: (4, {}), on_change, auto_retry=lambda: 2)
    yield sched, changes
    sched.shutdown()


def _pids_from_logs(st) -> tuple[int, int]:
    for _, _, msg in st.logs:
        m = re.match(r"PIDS (\d+) (\d+)", msg)
        if m:
            return int(m.group(1)), int(m.group(2))
    raise AssertionError(f"worker never reported its pids: {st.logs}")


def test_cancel_running_task_kills_process_tree_and_ends_canceled(slow_sched, og_tmp):
    sched, changes = slow_sched
    st = sched.add(TaskSpec(url="https://www.bilibili.com/video/BV1GJ411x7h7", platform="bilibili", kind="single",
                            out_dir=str(og_tmp / "dl")))
    assert _wait(lambda: st.status == S.RUNNING and st.proc is not None and st.proc.poll() is None, 30), st.status
    assert _wait(lambda: any(m.startswith("PIDS") for _, _, m in st.logs), 30), st.logs
    worker_pid, child_pid = _pids_from_logs(st)
    assert _alive(worker_pid) and _alive(child_pid)
    assert _wait(lambda: st.bytes_done > 0, 10), "progress events should be flowing before the cancel"
    proc = st.proc

    t0 = time.time()
    sched.cancel(st.id)
    assert _wait(lambda: not st.active, 30), (st.status, st.message)
    took = time.time() - t0
    assert st.status == S.CANCELED and st.message == "已取消"
    assert st.canceled is True
    assert st.retries == 0, "a cancelled task must not be scheduled for an automatic retry"
    assert _wait(lambda: proc.poll() is not None, 10), "worker process still running after cancel"
    assert _wait(lambda: not _alive(child_pid), 10), "grandchild (ffmpeg stand-in) survived taskkill /T"
    assert not _alive(worker_pid)
    assert took < 25, f"cancel took {took:.1f}s"
    # the task's log file was written once, with the cancelled state
    logs = [p for d in logs_dir().iterdir() if d.is_dir() for p in d.iterdir()]
    assert len(logs) == 1, [p.name for p in logs]
    txt = logs[0].read_text("utf-8")
    assert "状态: 已取消" in txt and "PIDS" in txt
    # it is no longer "active" for duplicate detection and stays CANCELED in the snapshot
    assert sched.find_active("https://www.bilibili.com/video/BV1GJ411x7h7") is None
    assert sched.snapshot()[0]["status"] == S.CANCELED
    assert (st.id, S.CANCELED) in changes


def test_canceled_running_task_can_be_retried(slow_sched, og_tmp):
    sched, _ = slow_sched
    st = sched.add(TaskSpec(url="https://www.bilibili.com/video/BV1GJ411x7h7", platform="bilibili", kind="single",
                            out_dir=str(og_tmp / "dl")))
    assert _wait(lambda: st.status == S.RUNNING and st.proc is not None, 30)
    sched.cancel(st.id)
    assert _wait(lambda: st.status == S.CANCELED, 30), st.status
    first_proc = st.proc
    sched.retry(st.id)
    assert st.canceled is False and st.logs == []
    assert _wait(lambda: st.status == S.RUNNING and st.proc is not None and st.proc is not first_proc, 30), st.status
    sched.cancel(st.id)
    assert _wait(lambda: st.status == S.CANCELED, 30)


def test_shutdown_kills_running_workers(monkeypatch, fresh_appdata, og_tmp):
    monkeypatch.setattr(S, "worker_command", lambda: ([sys.executable, "-X", "utf8", "-c", SLOW_WORKER], None))
    sched = S.Scheduler(lambda: (4, {}), lambda st: None, auto_retry=lambda: 0)
    st = sched.add(TaskSpec(url="https://x.com/nasa/status/1", platform="x", kind="single", out_dir=str(og_tmp / "dl")))
    assert _wait(lambda: st.status == S.RUNNING and st.proc is not None and st.proc.poll() is None, 30)
    assert _wait(lambda: any(m.startswith("PIDS") for _, _, m in st.logs), 30)
    worker_pid, child_pid = _pids_from_logs(st)
    proc = st.proc
    sched.shutdown()
    assert _wait(lambda: proc.poll() is not None, 10)
    assert _wait(lambda: not _alive(child_pid) and not _alive(worker_pid), 10)
