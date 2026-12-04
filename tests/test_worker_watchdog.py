"""v0.11 scheduler watchdog: a RUNNING task whose worker went silent is killed, marked interrupted and retried.

Like test_scheduler_cancel.py the worker is a fake Python program (``worker_command`` patched): it reads the
TaskSpec, starts a grandchild (stands in for ffmpeg / a hidden browser), reports both pids and then, depending on
its link and attempt, goes silent or finishes.  ``WATCHDOG_SECS`` is shortened to 2 s.  Checked: the process
tree goes away, the task is re-queued as an automatic retry with 「下载进程 … 无响应，已结束，稍后自动重试」, the
next attempt ignores 「只补新内容」 (full scan), the platform slot is released at once (a second task of the
platform starts), a rate-limit wait announced by the worker is not mistaken for a hang, and the policy itself
(unit level, no process): paused queue, cooldown + grace, no retries left.
"""
from __future__ import annotations

import re
import subprocess
import sys
import threading
import time

import pytest

from cozone.core import scheduler as S
from cozone.core.models import TaskOptions, TaskSpec

# attempt 1 of a "hang" link: one saved file, then silence; every other run: one file and done
WORKER = r"""
import json, os, subprocess, sys, time
spec = json.loads(sys.stdin.read())
def ev(d): print('@@OG ' + json.dumps(d), flush=True)
out = spec["out_dir"]
os.makedirs(out, exist_ok=True)
cnt = os.path.join(out, spec["id"] + ".n")
n = int(open(cnt).read()) + 1 if os.path.exists(cnt) else 1
open(cnt, "w").write(str(n))
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
ev({'t': 'log', 'level': 'info', 'msg': 'PIDS %d %d' % (os.getpid(), child.pid)})
ev({'t': 'log', 'level': 'info', 'msg': 'ATTEMPT %d stop_on_existing=%s' % (n, spec["options"]["stop_on_existing"])})
url = spec["url"]
ev({'t': 'file', 'status': 'ok', 'path': os.path.join(out, 'f%d.jpg' % n), 'msg': ''})
if 'hang' in url and n == 1:
    time.sleep(120)
if 'ratewait' in url:
    ev({'t': 'rate_limited', 'wait': 3, 'msg': '429'})
    time.sleep(4.5)                          # silent longer than the watchdog limit, shorter than wait + grace
ev({'t': 'done', 'ok': 1, 'skip': 0, 'fail': 0})
child.kill()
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


def _pids(st) -> tuple[int, int]:
    for _, _, msg in st.logs:
        m = re.match(r"PIDS (\d+) (\d+)", msg)
        if m:
            return int(m.group(1)), int(m.group(2))
    raise AssertionError(f"worker never reported its pids: {st.logs}")


def _spec(url: str, out_dir, **opts) -> TaskSpec:
    return TaskSpec(url=url, platform="bilibili", kind="profile", out_dir=str(out_dir), options=TaskOptions(**opts))


@pytest.fixture
def wd_sched(monkeypatch, fresh_appdata):
    monkeypatch.setattr(S, "worker_command", lambda: ([sys.executable, "-X", "utf8", "-c", WORKER], None))
    monkeypatch.setattr(S, "RETRY_DELAY", 0.5)              # first automatic retry after 0.5 s
    monkeypatch.setattr(S, "WATCHDOG_SECS", 2.0)
    monkeypatch.setattr(S, "WATCHDOG_EVERY", 0.2)
    monkeypatch.setattr(S, "WATCHDOG_GRACE", 2.0)
    starts: list[tuple[str, int]] = []
    lock = threading.Lock()

    def on_change(st):
        if st.status == S.RUNNING:
            with lock:
                if not starts or starts[-1] != (st.id, st.retries):
                    starts.append((st.id, st.retries))

    sched = S.Scheduler(lambda: (4, {"bilibili": 1}), on_change, auto_retry=lambda: 2)
    sched.starts = starts
    yield sched
    sched.shutdown()


def test_silent_worker_is_killed_retried_with_a_full_scan_and_frees_the_slot(wd_sched, og_tmp):
    sched = wd_sched
    a = sched.add(_spec("https://space.bilibili.com/1/hang", og_tmp / "dl", stop_on_existing=5))
    b = sched.add(_spec("https://space.bilibili.com/2", og_tmp / "dl"))        # waits for the platform slot (1)
    assert _wait(lambda: a.status == S.RUNNING and any(m.startswith("PIDS") for _, _, m in a.logs), 30), a.logs
    worker_pid, child_pid = _pids(a)
    proc = a.proc
    assert b.status == S.QUEUED, "limit 1: the second task waits"
    # ~2 s without an event: the watchdog kills the tree and the task goes back to the queue as a retry
    assert _wait(lambda: a.retries == 1, 30), (a.status, a.message, a.logs[-5:])
    assert _wait(lambda: proc.poll() is not None, 10), "worker still running"
    assert _wait(lambda: not _alive(child_pid) and not _alive(worker_pid), 15), "the process tree survived"
    logs = "\n".join(m for _, _, m in a.logs)
    assert "下载进程 2 秒没有任何输出，结束进程" in logs and "下次运行将忽略「只补新内容」" in logs
    # the platform slot is free at once: the queued task of the same platform runs (and finishes)
    assert _wait(lambda: b.status == S.DONE, 30), (b.status, b.message)
    # the retry of the hung task scans everything once, then finishes normally
    assert _wait(lambda: a.status == S.DONE, 30), (a.status, a.message)
    logs = "\n".join(m for _, _, m in a.logs)
    assert "ATTEMPT 2 stop_on_existing=0" in logs, logs
    assert "上次运行被中断：本次忽略「只补新内容」做一次完整扫描" in logs
    assert not a.interrupted, "the completed full scan lets the incremental mode resume"
    order = [tid for tid, _ in sched.starts]
    assert order.index(b.id) < len(order) - 1 - order[::-1].index(a.id), sched.starts   # b ran before a's retry
    assert sched.cooldown_until == {} and not a.stalled


def test_rate_limit_wait_is_no_hang(wd_sched, og_tmp):
    """The worker announces a 3 s rate-limit wait and is silent 4.5 s (> WATCHDOG_SECS 2 s): the deadline is the
    end of the wait plus the grace (2 s), so it is left alone and finishes."""
    sched = wd_sched
    st = sched.add(_spec("https://space.bilibili.com/3/ratewait", og_tmp / "dl"))
    assert _wait(lambda: st.status == S.DONE, 40), (st.status, st.message, st.logs[-5:])
    logs = "\n".join(m for _, _, m in st.logs)
    assert "无响应" not in logs and "没有任何输出" not in logs and st.retries == 0
    assert "限流" in logs


# ====================================================================== the policy, without processes
class _Proc:
    def __init__(self):
        self.killed = 0

    def poll(self):
        return None if not self.killed else 1


@pytest.fixture
def bare(monkeypatch, fresh_appdata):
    """A Scheduler without its loop thread (``_watchdog`` / ``_finish`` are driven by hand) and a fake kill."""
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    monkeypatch.setattr(S, "WATCHDOG_SECS", 10.0)
    monkeypatch.setattr(S, "WATCHDOG_GRACE", 300.0)
    killed: list = []

    def kill(proc):
        proc.killed += 1
        killed.append(proc)
    monkeypatch.setattr(S, "_kill_tree", kill)
    changes: list = []
    sched = S.Scheduler(lambda: (4, {}), changes.append, auto_retry=lambda: 1)
    sched.clock = lambda: 1_800_000_000.0
    sched.killed, sched.changes = killed, changes
    return sched


def _running(sched, og_tmp, idle: float, **opts) -> S.TaskState:
    st = sched.add(_spec("https://space.bilibili.com/9", og_tmp / "dl", **opts))
    st.status, st.proc = S.RUNNING, _Proc()
    st.ok = 2
    st.last_event_at = S.time.monotonic() - idle          # (the scheduler's clock: a test may shift it)
    return st


class _ShiftedTime:
    """``time`` inside the scheduler module with its monotonic clock ``shift`` seconds ahead: a PC up for days.  (On
    one up for less than half an hour, ``monotonic() - 31 min`` is negative, which no real pass can be.)"""

    def __init__(self, shift: float):
        self._shift = shift

    def monotonic(self) -> float:
        return time.monotonic() + self._shift

    def __getattr__(self, name):
        return getattr(time, name)


def test_watchdog_policy(bare, og_tmp):
    sched = bare
    st = _running(sched, og_tmp, idle=5, stop_on_existing=3)
    sched.paused = True                                      # a paused queue still watches running tasks
    assert sched._watchdog() == [] and not sched.killed       # 5 s < 10 s
    st.last_event_at = time.monotonic() - 11
    sched._last_watch = 0.0
    assert sched._watchdog() == [st] and sched.killed == [st.proc] and st.stalled
    assert sched._watchdog() == [], "throttled: at most one pass per WATCHDOG_EVERY"
    sched._last_watch = 0.0
    assert sched._watchdog() == [] and len(sched.killed) == 1, "a task is killed once"
    # the worker is gone: _finish turns it into an automatic retry with a full scan next time
    sched._finish(st, [], False)
    assert st.status == S.QUEUED and st.retries == 1 and st.interrupted and not st.stalled
    assert st.message.startswith(S.stall_message()) and "1/1" in st.message
    assert S.stall_message() == "下载进程 10 秒无响应，已结束，稍后自动重试"
    assert sched.cooldown_until == {} and st.error_kind == ""
    # no retry left: FAILED, and the text drops 「稍后自动重试」
    st.status, st.proc, st.stalled = S.RUNNING, _Proc(), True
    sched._finish(st, [], False)
    assert st.status == S.FAILED and st.message.startswith(S.stall_message(retry=False))
    assert "稍后自动重试" not in st.message and st.error_kind == "transient"


def test_watchdog_waits_for_a_rate_limit_and_ignores_finished_workers(bare, og_tmp):
    sched = bare
    st = _running(sched, og_tmp, idle=60)
    sched.cooldown_until["bilibili"] = sched.clock() + 100            # the worker waits out a 429
    assert sched._watchdog() == []
    sched._last_watch = 0.0
    sched.cooldown_until["bilibili"] = sched.clock() - 100            # wait over, but within the grace (300 s)
    assert sched._watchdog() == []
    sched._last_watch = 0.0
    sched.cooldown_until["bilibili"] = sched.clock() - 400            # wait + grace over: a hang
    assert sched._watchdog() == [st]
    # the worker managed to finish on its own right then: its own outcome wins
    sched._finish(st, [], False, completed=True)
    assert st.status == S.DONE and st.retries == 0 and not st.stalled
    # cancelled / paused tasks are not the watchdog's business
    st2 = _running(sched, og_tmp, idle=60)
    st2.canceled = True
    st3 = _running(sched, og_tmp, idle=60)
    st3.pausing = True
    sched.cooldown_until.clear()
    sched._last_watch = 0.0
    assert sched._watchdog() == []


def test_last_event_time_is_runtime_only(og_tmp):
    st = S.TaskState(_spec("https://space.bilibili.com/9", og_tmp))
    st.last_event_at, st.stalled = 123.0, True
    st.saved_folders["C:\\x"] = None
    d = st.to_dict()
    assert "last_event_at" not in d and "stalled" not in d and "saved_folders" not in d
    back = S.TaskState.from_dict(d)
    assert back.last_event_at == 0.0 and back.stalled is False and back.saved_folders == {}


# ====================================================================== v0.11 final
def test_watchdog_restarts_the_deadlines_after_the_pc_slept(bare, og_tmp, monkeypatch):
    """The monotonic clock (GetTickCount64 on Windows) counts a suspend: on wake every running worker looks silent for
    the whole sleep.  A pass that comes far later than due means this thread was frozen too: the deadlines restart
    instead of killing every download (lifecycle-1); a worker that then really stays silent is still killed.
    (v0.16: on a fake clock a week ahead - the real one made the test fail on a PC up for less than 31 minutes.)"""
    sched = bare
    monkeypatch.setattr(S, "time", _ShiftedTime(7 * 86400.0))
    clock = S.time
    slept = 31 * 60.0
    st = _running(sched, og_tmp, idle=slept, stop_on_existing=3)          # last event right before the sleep
    sched._last_watch = clock.monotonic() - slept                         # ... and so was the last pass
    assert sched._watchdog() == [] and not sched.killed and st.status == S.RUNNING
    assert clock.monotonic() - st.last_event_at < 5, "the deadline starts again on wake"
    st.last_event_at = clock.monotonic() - 11                             # silent for real afterwards (10 s)
    sched._last_watch = clock.monotonic() - S.WATCHDOG_EVERY              # a normal pass
    assert sched._watchdog() == [st]
    assert any(m.endswith("结束进程（稍后自动重试）") for _, _, m in st.logs)
    # no retry left: the log line no longer promises one
    sched.auto_retry = lambda: 0
    st2 = _running(sched, og_tmp, idle=11)
    sched._last_watch = clock.monotonic() - S.WATCHDOG_EVERY
    assert sched._watchdog() == [st2]
    assert [m for _, _, m in st2.logs if "没有任何输出" in m] == ["下载进程 10 秒没有任何输出，结束进程"]


def test_cut_short_attempts_mark_the_author_folder(bare, og_tmp):
    """取消 / 暂停 / the watchdog (no retry left) / exit kill a profile attempt that saved new files: the author folder
    gets the incomplete marker, so the next *new* task for it -- a subscription update -- scans everything once too,
    not only 重试 / 继续 of the killed task (downloads-1).  Nothing new saved, or a worker that finished: no marker."""
    from cozone.engines.common import CUT_SHORT_REASON, IncompleteMarker

    sched = bare
    sched.auto_retry = lambda: 0

    def attempt(name, ok=2, **flags):
        folder = og_tmp / "dl" / "bilibili" / name
        folder.mkdir(parents=True)
        st = _running(sched, og_tmp, idle=0, stop_on_existing=3)
        st.ok = ok
        if ok:
            st.saved_folders[str(folder)] = None                          # what _run records per new file
        for k, v in flags.items():
            setattr(st, k, v)
        return st, IncompleteMarker(folder)

    st, m = attempt("cancel", canceled=True)
    sched._finish(st, [], False)
    assert st.status == S.CANCELED and m.forces_full_scan() and CUT_SHORT_REASON in m.text()
    assert "作者文件夹已记下「未完整」：之后重试或订阅更新都会完整扫描一次补齐" in [x for _, _, x in st.logs]
    st, m = attempt("watchdog", stalled=True)
    sched._finish(st, [], False)
    assert st.status == S.FAILED and m.forces_full_scan()
    st, m = attempt("pause", pausing=True)
    sched._finish(st, [], False)
    assert st.status == S.PAUSED and m.forces_full_scan()
    st, m = attempt("nothing-new", ok=0, canceled=True)
    sched._finish(st, [], False)
    assert not m.exists()
    st, m = attempt("finished", canceled=True)
    sched._finish(st, [], False, completed=True)
    assert not m.exists()
    st, m = attempt("exit")                                               # still running when the app quits
    sched.shutdown()
    assert m.forces_full_scan() and st.status == S.QUEUED and st.interrupted


def test_mark_cut_short_keeps_a_marker_that_forces_a_scan_and_the_cap(og_tmp):
    from cozone.engines import common

    folder = og_tmp / "author"
    assert not common.mark_cut_short(folder), "a folder that is not there is not created"
    folder.mkdir()
    m = common.IncompleteMarker(folder)
    m.set("上次扫描未完整", "")
    before = m.text()
    assert not common.mark_cut_short(folder) and m.text() == before, "it forces the same full scan already"
    # a failed marker: the cut-short gap goes on record with its failed files and their rounds (engines-6)
    m.set("1 个文件下载失败", common.FAILED, 1, ["a.jpg"])
    assert common.mark_cut_short(folder)
    st = m.read()
    assert st["kind"] == common.INTERRUPTED and st["failed"] == ["a.jpg"] and st["rounds"] == 1
    m.set("未登录：抖音只提供了最新的部分作品", common.CAP)
    assert common.mark_cut_short(folder)
    st = m.read()
    assert st["kind"] == common.INTERRUPTED and st["cap"] == "未登录：抖音只提供了最新的部分作品"
    assert m.forces_full_scan(logged_in=False)
    # the next run says why it scans everything (not 「被限流或接口中断」: the user stopped it)
    assert common.full_scan_note(folder) == common.CUT_SHORT_REASON + "，本次忽略「只补新内容」做一次完整扫描"


def test_root_check_of_a_failed_attempt_never_holds_the_lock(bare, og_tmp, monkeypatch):
    """A dead network share answers os.path.exists only after its timeout: the GUI's snapshot() / pause / cancel must
    not wait for it (lifecycle-10)."""
    sched = bare
    st = _running(sched, og_tmp, idle=0)
    inside = threading.Event()

    def slow_root(path):
        inside.set()
        time.sleep(1.0)
        return True
    monkeypatch.setattr(S, "root_available", slow_root)
    t = threading.Thread(target=sched._finish, args=(st, ["HTTP 500"], False))
    t.start()
    assert inside.wait(5)
    t0 = time.monotonic()
    sched.snapshot()
    waited = time.monotonic() - t0
    t.join(5)
    assert waited < 0.5, f"snapshot() waited {waited:.2f} s for the root check"
    assert st.status == S.DONE and "HTTP 500" in st.message          # (2 files saved, then the error)


def test_platform_change_victims_wait_unfinished_during_the_update(bare, og_tmp):
    """While the automatic extractor update runs, the victims are queued tasks that cannot start yet: the GUI does not
    count them as failed subscriptions nor close an automatic batch with them (lifecycle-5).  Afterwards they are
    re-queued with 「内核已是最新，重新排队」 (no doubled 「内核」); one the user paused meanwhile stays paused and
    starts normally once resumed."""
    sched = bare
    seen: list = []
    sched.on_change = lambda st: seen.append((st.id, st.status, st.message))
    victims = []
    for i in range(3):
        st = sched.add(_spec(f"https://space.bilibili.com/{i + 1}", og_tmp / "dl"))
        st.status, st.message = S.FAILED, "HTTP 500"
        victims.append(st)
    during: list = []

    def update():
        during.extend((v.status, v.message, v.unfinished) for v in victims)
        sched.pause(victims[0].id)
        return {}                                                  # nothing to install: 「内核已是最新」
    sched.apply_updates = update
    seen.clear()
    sched._auto_update_and_requeue("bilibili", victims)
    assert during == [(S.QUEUED, S.AUTO_UPDATE_NOTE, True)] * 3
    assert all(status != S.FAILED for _, status, _ in seen), seen
    assert victims[0].status == S.PAUSED
    for v in victims[1:]:
        assert v.status == S.QUEUED and v.message == "内核已是最新，重新排队" and v.not_before == 0.0
        assert v.retries == 1 and v.auto_updated
    assert sched.resume(victims[0].id) and victims[0].not_before == 0.0


def test_stale_verify_note_goes_with_the_hold(bare, og_tmp, monkeypatch):
    """处理验证 lifted the hold: the waiting tasks lose 「需要人工验证…」 at once, also while the queue is paused or
    full (they were only cleared when the scheduler reached them as candidates, lifecycle-8)."""
    from cozone.core import login_guard

    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: None)          # nothing really starts
    sched = bare
    sched.get_limits = lambda: (2, {})
    login_guard.hold("xiaohongshu", "滑块", "https://www.xiaohongshu.com/user/profile/1")
    waiting = []
    for i in range(3):
        t = sched.add(TaskSpec(url=f"https://www.xiaohongshu.com/user/profile/{i + 2}", platform="xiaohongshu",
                               kind="profile", out_dir=str(og_tmp / "dl"), cookies={"file": "xhs.txt"}))
        waiting.append(t)
    sched._tick()
    assert all(t.message == S.VERIFY_GATE for t in waiting)
    for i in range(2):                                                        # the queue is full now
        r = sched.add(_spec(f"https://space.bilibili.com/{i + 50}", og_tmp / "dl"))
        r.status = S.RUNNING
    sched.paused = True
    assert sched.release_verify("xiaohongshu")
    assert [t.message for t in waiting] == ["", "", ""] and sched.gate_text() == ""
    login_guard.hold("xiaohongshu", "滑块", "")
    for t in waiting:
        t.message = S.VERIFY_GATE
    login_guard.release("xiaohongshu")                                        # released elsewhere: next pass
    sched.paused = False
    sched._tick()
    assert [t.message for t in waiting] == ["", "", ""]


# ====================================================================== final round 2 (scheduler-1 / -3 / -4 / -5)
def test_shutdown_kills_the_workers_before_it_writes_the_markers(bare, og_tmp, monkeypatch):
    """scheduler-3: the folder markers of cut-short tasks used to be written (one folder after another, maybe on a slow
    share) while every worker kept downloading; now the workers are gone first."""
    from cozone.engines import common

    sched = bare
    order: list = []
    fake_kill = S._kill_tree
    monkeypatch.setattr(S, "_kill_tree", lambda proc: (order.append("kill"), fake_kill(proc)))
    monkeypatch.setattr(common, "mark_cut_short", lambda folder, reason="", options=None: order.append("mark") or True)
    for i in range(3):
        st = _running(sched, og_tmp, idle=0)
        st.saved_folders[str(og_tmp / "dl" / f"a{i}")] = None
    sched.shutdown()
    assert order == ["kill"] * 3 + ["mark"] * 3


def test_a_stalled_attempt_on_a_vanished_download_root_waits_for_the_drive(bare, og_tmp, monkeypatch):
    """scheduler-4 / v0.12: the watchdog killed a worker that hung on a drive / share that is gone: the task waits for
    the drive (「下载目录不可用，等待中」, QUEUED) -- no automatic retry used, never a failure, never counted as a
    suspected platform change; the killed worker marked nothing, so the scheduler marks the author folders it saved
    files in; the drive back -> it starts again."""
    sched = bare
    checked: list = []
    root = {"ok": False}
    monkeypatch.setattr(S, "root_available", lambda path: checked.append(path) or root["ok"])
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: None)          # nothing really starts
    marks: list = []
    monkeypatch.setattr(sched, "_mark_cut_short", lambda st, folders: marks.append(list(folders)))
    changes: list = []
    monkeypatch.setattr(sched, "_platform_failure", lambda st, err: changes.append(err) or False)
    locals_: list = []
    sched.on_local = lambda what, text: locals_.append((what, text))
    st = _running(sched, og_tmp, idle=0)
    st.saved_folders[str(og_tmp / "dl" / "bilibili" / "up")] = None
    st.stalled = True
    sched._finish(st, [], False)
    assert checked == [st.spec.out_dir]
    assert (st.status, st.local_wait, st.error_kind, st.retries) == (S.QUEUED, "root", "local", 0)
    assert st.message == S.ROOT_WAIT == "下载目录不可用，等待中" and st.interrupted and not changes
    assert marks == [[str(og_tmp / "dl" / "bilibili" / "up")]]
    assert [w for w, _ in locals_] == ["root"] and st.spec.out_dir in locals_[0][1]
    assert "下载目录不可用，等待中（1 个任务）" in sched.gate_text()
    sched._probes.ttl = 0.0
    sched._tick()
    assert st.status == S.QUEUED and st.local_wait == "root", "still gone: still waiting"
    root["ok"] = True
    sched._tick()
    assert st.status == S.RUNNING and st.local_wait == "", "the drive is back: it starts"
    assert len(locals_) == 1 and sched.gate_text() == ""
    # the drive is there: the usual automatic retry of a hang
    st = _running(sched, og_tmp, idle=0)
    st.stalled = True
    sched._finish(st, [], False)
    assert st.status == S.QUEUED and st.retries == 1 and st.message.startswith(S.stall_message())


def test_a_short_link_resolved_to_a_profile_is_marked_when_cut_short(bare, og_tmp, monkeypatch):
    """v0.12: a share short link the worker resolved to a profile (its ``route`` event) counts as a profile for the
    cut-short marker: paused after saving a file -> its author folder gets the interrupted marker (that gap used to be
    lost: the task's own kind stays "short").  A short link that never said what it is: no marker, as before."""
    from cozone.engines.common import CUT_SHORT_REASON, IncompleteMarker

    sched = bare
    folder = og_tmp / "dl" / "douyin" / "someone"
    folder.mkdir(parents=True)
    box: dict = {}

    class _Proc:
        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    def events(proc):
        st = box["st"]
        if box["route"]:
            yield {"t": "route", "url": "https://www.douyin.com/user/MS4wLjABAAAA" + "q" * 40, "kind": "profile"}
        yield {"t": "file", "status": "ok", "path": str(folder / f"{st.id}.mp4"), "msg": ""}
        st.pausing = True                                   # 暂停 while it runs (the kill ends the stream)

    monkeypatch.setattr(S, "spawn_worker", lambda job=None: _Proc())
    monkeypatch.setattr(S, "feed_spec", lambda proc, spec: None)
    monkeypatch.setattr(S, "iter_events", events)
    for route in (False, True):
        m = IncompleteMarker(folder)
        m.clear()
        st = sched.add(TaskSpec(url="https://v.douyin.com/abcdEFG/", platform="douyin", kind="short",
                                out_dir=str(og_tmp / "dl")))
        box.update(st=st, route=route)
        st.status = S.RUNNING
        sched._run(st)
        assert st.status == S.PAUSED and st.resolved_kind == ("profile" if route else "")
        assert m.exists() is route, route
    assert m.forces_full_scan() and CUT_SHORT_REASON in m.text()


def test_the_worker_says_what_a_short_link_resolved_to(og_tmp, monkeypatch):
    import io

    import cozone.engines as eng
    from cozone.core import worker
    from cozone.core.events import Emitter, parse_line

    target = "https://www.douyin.com/user/MS4wLjABAAAA" + "q" * 40
    monkeypatch.setattr(worker, "resolve_short", lambda url, proxy=None: target)
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)

    class Engine:
        def run(self, spec, em):
            pass

    monkeypatch.setattr(eng, "get_engine", lambda p: Engine())
    buf = io.StringIO()
    worker.run_worker(TaskSpec(url="https://v.douyin.com/abcdEFG/", platform="douyin", kind="short",
                               out_dir=str(og_tmp)), Emitter(buf))
    routes = [e for e in (parse_line(ln) for ln in buf.getvalue().splitlines()) if e.get("t") == "route"]
    assert routes == [{"t": "route", "url": target, "kind": "profile"}]


def test_victims_saved_during_the_update_come_back_as_plain_queued_tasks(bare, og_tmp):
    """scheduler-5: quitting while the automatic extractor update runs used to bring the victims back with 「正在更新
    内核」 and ``auto_updated`` (their next failure: 「平台多次失败」 at once, no update ever tried for them)."""
    sched = bare
    victims = []
    for i in range(3):
        st = sched.add(_spec(f"https://space.bilibili.com/{i + 1}", og_tmp / "dl"))
        st.status, st.message, st.retries = S.FAILED, "HTTP 500", 2
        victims.append(st)
    for v in victims:
        v.auto_updated = True
    saved: list = []
    sched.apply_updates = lambda: saved.extend(sched.snapshot()) or {}
    sched._auto_update_and_requeue("bilibili", victims)
    assert [d["message"] for d in saved] == [S.AUTO_UPDATE_NOTE] * 3          # (tasks.json written meanwhile)
    for d in saved:
        st = S.TaskState.from_dict(d)
        assert (st.status, st.message, st.auto_updated, st.retries, st.not_before) == \
            (S.QUEUED, S.AUTO_UPDATE_LOST_NOTE, False, 0, 0.0)


def test_waits_of_the_old_instance_go_on_in_the_new_one(bare, og_tmp, monkeypatch):
    """scheduler-1: platform cooldowns, the adaptive throttle, 暂停队列 (``export_waits`` -> scheduler_state.json) and
    a task's retry wait (``TaskState.not_before``) survive a takeover; expired ones and a stale throttle do not."""
    import json

    old = bare
    now = old.clock()
    old.cooldown_until = {"bilibili": now + 120, "douyin": now - 5}
    old.throttle, old._throttle_raised = {"bilibili": 2}, {"bilibili": now - 30}
    old.paused = True
    d = json.loads(json.dumps(old.export_waits()))
    assert d["paused"] and d["cooldown_until"] == {"bilibili": now + 120} and d["throttle"] == {"bilibili": 2}
    new = S.Scheduler(lambda: (4, {}), lambda st: None)
    new.clock = old.clock
    new.import_waits(d)
    assert new.cooldown_until == {"bilibili": now + 120} and new.throttle == {"bilibili": 2}
    assert new._throttle_raised == {"bilibili": now - 30} and not new.paused, "暂停队列 is the window's call"
    assert new.cooldown_text("bilibili").startswith("平台限流，等待")
    later = S.Scheduler(lambda: (4, {}), lambda st: None)
    later.clock = lambda: now + S.WAITS_KEEP + 200                        # long after: nothing left to wait for
    later.import_waits(d)
    assert later.cooldown_until == {} and later.throttle == {}
    later.import_waits({"cooldown_until": {"x": "garbage"}})              # never raises
    st = S.TaskState(_spec("https://space.bilibili.com/7", og_tmp / "dl"))
    st.not_before = time.time() + 300
    assert S.TaskState.from_dict(st.to_dict()).not_before == st.not_before
    st.not_before = time.time() - 1
    assert S.TaskState.from_dict(st.to_dict()).not_before == 0.0


def test_a_clock_set_back_does_not_stretch_a_saved_cooldown(bare):
    """review: scheduler_state.json holds wall-clock times.  With the system clock set back between exit and start,
    a cooldown that had 2 minutes left was taken over as 6 hours (the platform blocked all that time); it keeps what
    was left of it at exit."""
    old = bare
    now = old.clock()
    old.cooldown_until = {"bilibili": now + 120, "douyin": now + 3 * 3600}
    d = old.export_waits()
    new = S.Scheduler(lambda: (4, {}), lambda st: None)
    new.clock = lambda: now - 86400                                     # set back a day before the next start
    new.import_waits(d)
    assert new.cooldown_until["bilibili"] == pytest.approx(now - 86400 + 120, abs=1)
    assert new.cooldown_until["douyin"] == pytest.approx(now - 86400 + 3 * 3600, abs=1)
    later = S.Scheduler(lambda: (4, {}), lambda st: None)
    later.clock = lambda: now + 60                                      # a normal restart: the same end time
    later.import_waits(d)
    assert later.cooldown_until == {"bilibili": now + 120, "douyin": now + 3 * 3600}
    for s in (new, later):
        s.shutdown()
