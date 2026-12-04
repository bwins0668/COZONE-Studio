"""core.scheduler without any GUI (ported from sched_test.py / t_sched.py).

Offline: TaskState persistence round-trip, duplicate detection, permanent failure (no retry),
transient failure -> one automatic retry, per-platform concurrency limit, one log file per task.
Network (--network): a non-existent Instagram user, a real small Threads download with byte tracking.

Every test gets a fresh %APPDATA% (``fresh_appdata``) so the per-task log folder starts empty.

v0.12: a proxy that refuses connections is this machine's problem now (「连不上自己设的代理」: the task waits for it,
test_net_wait.py), so the transient failure comes from a loopback "proxy" that accepts every connection and closes it
without an answer -- 「Connection aborted / RemoteDisconnected」, the other side's problem (pinned below).
"""
from __future__ import annotations

import socket
import threading
import time

import pytest

from cozone.core import errors as E
from cozone.core import scheduler as S
from cozone.core import task_state as TS
from cozone.core import worker
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.settings import logs_dir


class ClosingProxy:
    """A "proxy" on 127.0.0.1 that reads each request (the CONNECT) and closes the connection without an answer."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.accepted = 0
        threading.Thread(target=self._serve, daemon=True, name="closing-proxy").start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return                                  # closed
            self.accepted += 1
            conn.settimeout(2)
            try:
                conn.recv(65536)
            except OSError:
                pass
            conn.close()

    def close(self) -> None:
        self.sock.close()


@pytest.fixture
def closing_proxy(monkeypatch):
    # (inherited by the worker child: with a *_PROXY variable set, requests takes its proxy settings from the
    # environment -- the registry's bypass list would make it look the platform's name up)
    monkeypatch.setenv("NO_PROXY", "localhost")
    p = ClosingProxy()
    yield p
    p.close()


@pytest.fixture(autouse=True)
def _fast_retry(monkeypatch, fresh_appdata):
    monkeypatch.setattr(S, "RETRY_DELAY", 1.0)


class _Waiter:
    """on_change callback that wakes the test when a task leaves the active states."""

    def __init__(self):
        self.ev = threading.Event()
        self.seen = []

    def __call__(self, st):
        self.seen.append((st.id, st.status))
        if not st.active:
            self.ev.set()

    def wait_until(self, pred, timeout):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if pred():
                return True
            self.ev.wait(1)
            self.ev.clear()
        return pred()


@pytest.fixture
def sched_factory():
    made = []

    def make(limits=(4, {}), auto_retry=1, waiter=None):
        w = waiter or _Waiter()
        s = S.Scheduler(lambda: limits, w, auto_retry=lambda: auto_retry)
        made.append(s)
        return s, w

    yield make
    for s in made:
        s.shutdown()


def _log_files():
    return [p for d in logs_dir().iterdir() if d.is_dir() for p in d.iterdir()]


# ====================================================================== offline
def test_task_state_roundtrip_requeues_interrupted_task():
    spec = TaskSpec(url="https://www.instagram.com/nasa/", platform="instagram", kind="profile", out_dir="x",
                    options=TaskOptions(max_items=3, stop_on_existing=10))
    st = S.TaskState(spec, status=S.RUNNING, total=5, ok=2, skip=1, fail=0, message="下载中", folder="x/instagram/nasa",
                     started=1.0, ended=0.0, bytes_done=12345)
    back = S.TaskState.from_dict(st.to_dict())
    assert back.status == S.QUEUED and back.message == "上次未完成，已重新排队"
    # soak F1/F2: the counters of the cut-short attempt are dropped and the next run is a full scan
    assert (back.ok, back.skip, back.total, back.bytes_done, back.folder) == (0, 0, 0, 0, "x/instagram/nasa")
    assert back.interrupted is True
    assert back.spec.id == spec.id and back.spec.options.max_items == 3 and back.spec.options.stop_on_existing == 10
    done = S.TaskState(spec, status=S.DONE)
    assert S.TaskState.from_dict(done.to_dict()).status == S.DONE


def test_find_active_dedups_same_link_different_spelling(sched_factory):
    sched, w = sched_factory()
    sched.set_paused(True)                       # nothing may actually start
    st = sched.add(TaskSpec(url="https://www.instagram.com/nasa/", platform="instagram", kind="profile", out_dir="x"))
    assert sched.find_active("https://instagram.com/NASA") is st
    assert sched.find_active("https://www.instagram.com/esa/") is None
    assert sched.find_active("https://www.instagram.com/p/ABC123/") is None     # a post, not the profile
    snap = sched.snapshot()
    assert len(snap) == 1 and snap[0]["status"] == S.QUEUED
    sched.cancel(st.id)
    assert st.status == S.CANCELED and sched.find_active("https://www.instagram.com/nasa/") is None
    assert sched.snapshot()[0]["status"] == S.CANCELED


def test_permanent_failure_is_not_retried(sched_factory, og_tmp):
    """An unrecognised link fails in the worker with '无法识别…' -> FAILED, no automatic retry, one log file."""
    sched, w = sched_factory(auto_retry=1)
    st = sched.add(TaskSpec(url="https://example.com/not/a/supported/page", platform="unknown", kind="unknown",
                            out_dir=str(og_tmp / "dl")))
    assert w.wait_until(lambda: not st.active, 90), (st.status, st.message)
    print("permanent failure:", st.status, "retries =", st.retries, "|", st.message[:70])
    assert st.status == S.FAILED and st.retries == 0
    assert "无法识别" in st.message
    logs = _log_files()
    assert len(logs) == 1, [p.name for p in logs]
    txt = logs[0].read_text("utf-8")
    assert "链接:" in txt and "状态:" in txt and "失败" in txt


def test_a_proxy_that_drops_the_connection_is_not_this_machines_problem(closing_proxy):
    """Pinned: what requests says through a reachable proxy that closes the connection (HTTPS: the CONNECT gets no
    answer) is no network that is down -- an ordinary TRANSIENT error, in the worker's event as well."""
    import requests

    s = requests.Session()
    s.trust_env = False
    s.proxies = {"https": closing_proxy.url}
    with pytest.raises(requests.exceptions.ConnectionError) as ei:
        s.get("https://og-target.invalid/", timeout=5)     # (the name is the proxy's business: never looked up here)
    err = ei.value
    assert "Connection aborted" in str(err) and "RemoteDisconnected" in str(err), str(err)
    assert not E.is_network_down(err) and E.local_kind(err) == "" and not E.is_disk_full(err)
    ev = worker.refined_event(worker.error_event_for(err), err)
    assert ev["kind"] == E.ErrorKind.TRANSIENT.value and "local" not in ev
    assert E.classify_message(ev["msg"]) is E.ErrorKind.TRANSIENT
    assert TS.net_reachable(TS.net_target("threads", closing_proxy.url)) is True, "the proxy itself answers"
    t0 = time.monotonic()
    while closing_proxy.accepted < 2 and time.monotonic() - t0 < 5:      # (its thread counts the probe's connection)
        time.sleep(0.01)
    assert closing_proxy.accepted == 2


def test_transient_failure_is_retried_once(sched_factory, og_tmp, closing_proxy, monkeypatch):
    """A proxy that drops every connection -> transient failure -> retried once (separator in the log) -> FAILED.
    The network probe after each failure is the real one here (a TCP connection to that proxy: it answers)."""
    monkeypatch.setattr(S, "net_reachable", TS.net_reachable)
    sched, w = sched_factory(auto_retry=1)
    st = sched.add(TaskSpec(url="https://www.threads.com/@zuck", platform="threads", kind="profile",
                            out_dir=str(og_tmp / "dl"), proxy=closing_proxy.url,
                            options=TaskOptions(max_items=1, timeout=5)))
    assert w.wait_until(lambda: st.status == S.FAILED and st.retries == 1 and not st.active, 60), \
        (st.status, st.retries, st.message)
    print("retry test:", st.status, "retries =", st.retries, "|", st.message[:70])
    assert st.status == S.FAILED and st.retries == 1 and st.error_kind == "transient" and st.local_wait == ""
    assert "Connection aborted" in st.message, st.message
    assert any("自动重试" in m for _, _, m in st.logs), "retry separator missing in logs"
    assert not any("本机问题" in m or "网络不可用" in m for _, _, m in st.logs), "the proxy answered: no wait"
    logs = _log_files()
    assert len(logs) == 1, [p.name for p in logs]      # written once, after the final attempt
    assert "自动重试" in logs[0].read_text("utf-8")


def test_per_platform_limit_serialises_tasks(sched_factory, og_tmp):
    """limits {"x": 1}: two x tasks never run at the same time, the weibo task is independent."""
    sched, w = sched_factory(limits=(4, {"x": 1, "weibo": 3}), auto_retry=0)
    # platform is what the scheduler counts; the worker re-classifies the link and fails fast ("无法识别")
    specs = [TaskSpec(url=f"https://example.com/fail/{i}", platform=p, kind="single", out_dir=str(og_tmp / "dl"))
             for i, p in enumerate(("x", "x", "weibo"))]
    sts = [sched.add(sp) for sp in specs]
    assert w.wait_until(lambda: all(not st.active for st in sts), 180), [(st.status, st.message) for st in sts]
    for st in sts:
        print(st.spec.platform, st.status, st.message[:60], "| started", round(st.started, 2), "ended", round(st.ended, 2))
        assert st.status == S.FAILED and st.started > 0 and st.ended >= st.started
    a, b = sts[0], sts[1]
    assert max(a.started, b.started) >= min(a.ended, b.ended), "the two x tasks overlapped despite limits['x'] == 1"
    assert len(_log_files()) == 3


# ====================================================================== network
@pytest.mark.network
def test_net_nonexistent_instagram_user_fails_permanently(sched_factory, og_tmp):
    sched, w = sched_factory(auto_retry=1)
    st = sched.add(TaskSpec(url="https://www.instagram.com/this_user_does_not_exist_zz9183/", platform="instagram",
                            kind="profile", out_dir=str(og_tmp / "dl"), options=TaskOptions(max_items=1)))
    assert w.wait_until(lambda: not st.active, 120), (st.status, st.message)
    print("permanent failure:", st.status, "retries =", st.retries, "|", st.message[:70])
    assert st.status == S.FAILED and st.retries == 0


@pytest.mark.network
def test_net_small_threads_download_tracks_bytes(sched_factory, og_tmp):
    sched, w = sched_factory(auto_retry=1)
    st = sched.add(TaskSpec(url="https://www.threads.com/@zuck", platform="threads", kind="profile",
                            out_dir=str(og_tmp / "dl"), options=TaskOptions(max_items=2)))
    assert w.wait_until(lambda: not st.active, 180), (st.status, st.message)
    print("download test:", st.status, "ok =", st.ok, "skip =", st.skip, "bytes =", st.bytes_done)
    assert st.status == S.DONE and st.ok + st.skip > 0
    assert st.bytes_done > 0 or st.ok == 0, "bytes were not tracked"
    logs = _log_files()
    assert len(logs) == 1
    txt = logs[0].read_text("utf-8")
    assert "链接:" in txt and "状态:" in txt
