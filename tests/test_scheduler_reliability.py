"""Scheduler & persistence reliability (audit core.md #1/#2/#5/#9/#10, B1/B2; gui.md B2/B3), offline.

Worker processes are replaced by a scripted fake ``Popen`` (so cancel / shutdown races can be hit on
purpose) or ``Scheduler._run`` is short-circuited into ``_finish`` (ErrorKind policy matrix).
Covered:

* ``shutdown()`` leaves RUNNING tasks as QUEUED + "上次未完成，已重新排队" in ``snapshot()`` (tasks.json)
  and never starts another worker afterwards
* one exception inside the scheduler loop (``get_limits`` raising, junk limits) is logged to
  logs/scheduler.log and the thread keeps scheduling
* ``Settings.load`` coerces int / float / bool / str values and falls back to the default
* ``atomic_write_text`` leaves the previous file intact and no ``.tmp`` when ``os.replace`` fails
* ``TaskSpec.from_dict`` / ``TaskState.from_dict`` ignore unknown keys
* ``cancel()`` while ``Popen`` is still running kills the worker as soon as it exists
* ErrorKind consumption: PERMANENT / NEED_LOGIN / NEED_VERIFY / UNSUPPORTED -> no retry, no "platform changed" count;
  RATE_LIMITED -> cooldown + long back-off; TRANSIENT -> back-off and counted; keyword fallback
* ``done`` with ``incomplete`` -> DONE, message prefixed "不完整：", ``TaskState.incomplete``
* a download root on a missing drive: the task waits for it without spawning a worker (v0.12; it used to fail
  PERMANENT) and starts once the drive is back
"""
from __future__ import annotations

import io
import json
import os
import threading
import time

import pytest

from cozone.core import scheduler as S
from cozone.core import settings as SET
from cozone.core.errors import ErrorKind
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.settings import Settings, atomic_write_text, logs_dir


@pytest.fixture(autouse=True)
def _fast(monkeypatch, fresh_appdata):
    monkeypatch.setattr(S, "RETRY_DELAY", 1.0)


def wait_for(pred, timeout: float = 10.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def spec(url: str, platform: str = "x", out_dir: str = "x") -> TaskSpec:
    return TaskSpec(url=url, platform=platform, kind="single", out_dir=out_dir)


def missing_drive() -> str:
    """A drive letter that does not exist on this machine (the 'unplugged disk' case)."""
    if os.name != "nt":
        pytest.skip("drive letters are a Windows thing")
    for letter in "QRSTUVWXYZ":
        if not os.path.exists(f"{letter}:\\"):
            return f"{letter}:\\"
    pytest.skip("every drive letter Q-Z exists on this machine")


def _log_files():
    return [p for d in logs_dir().iterdir() if d.is_dir() for p in d.iterdir()]


# ====================================================================== fake worker process
class FakeProc:
    """Stands in for ``subprocess.Popen``: emits ``lines`` on stdout, then blocks until killed."""

    def __init__(self, lines: list[bytes], delay: float = 0.0):
        time.sleep(delay)                     # how long the real Popen takes (frozen cold start: 1-3 s)
        self.pid = 4242
        self.stdin = io.BytesIO()
        self._lines = list(lines)
        self._done = threading.Event()
        self.returncode = None
        self.stdout = self._iter()

    def _iter(self):
        for ln in self._lines:
            yield ln
        self._done.wait(15)
        self.returncode = 0

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self._done.wait(15)
        self.returncode = 0
        return 0

    def kill(self):
        self._done.set()


@pytest.fixture
def fake_popen(monkeypatch):
    """Replace Popen + _kill_tree; returns (config, made processes, killed processes)."""
    cfg = {"lines": [], "delay": 0.0}
    made: list[FakeProc] = []
    kills: list[FakeProc] = []

    def popen(cmd, **kw):
        p = FakeProc(cfg["lines"], cfg["delay"])
        made.append(p)
        return p

    monkeypatch.setattr(S.subprocess, "Popen", popen)
    monkeypatch.setattr(S, "_kill_tree", lambda p: (kills.append(p), p.kill()))
    return cfg, made, kills


@pytest.fixture
def sched_factory():
    made = []

    def make(limits=(4, {}), auto_retry=1, get_limits=None):
        changes: list = []
        s = S.Scheduler(get_limits or (lambda: limits), changes.append, auto_retry=lambda: auto_retry)
        s.changes = changes
        s.last_update_time = lambda: 0.0
        made.append(s)
        return s

    yield make
    for s in made:
        s.shutdown()


def ev(**kw) -> bytes:
    return ("@@OG " + json.dumps(kw, ensure_ascii=False) + "\n").encode("utf-8")


# ====================================================================== #1 shutdown -> QUEUED
def test_shutdown_requeues_running_task_in_snapshot(fake_popen, sched_factory):
    cfg, made, kills = fake_popen
    cfg["lines"] = [ev(t="file", status="ok", path="C:\\dl\\x\\a.jpg")]      # one file done, then "hangs"
    sched = sched_factory()
    st = sched.add(spec("https://x.com/a/status/1"))
    assert wait_for(lambda: st.status == S.RUNNING and st.ok == 1 and st.proc is not None), (st.status, st.ok)
    n_changes = len(sched.changes)
    sched.shutdown()
    snap = sched.snapshot()                           # what the GUI writes to tasks.json right after
    assert kills == made, "the worker must be killed"
    assert snap[0]["status"] == S.QUEUED and snap[0]["message"] == S.INTERRUPTED_NOTE, snap[0]
    # soak finding F2: the cut-short attempt's counters are not shown as the next run's result;
    # F1: the next attempt is flagged to ignore "只补新内容" once
    assert snap[0]["ok"] == 0 and snap[0]["interrupted"] is True
    time.sleep(0.5)                                   # _run's _finish runs now (pipe EOF) ...
    assert st.status == S.QUEUED and st.message == S.INTERRUPTED_NOTE, "_finish must not overwrite the re-queue"
    assert len(sched.changes) == n_changes, "no on_change after shutdown (GUI is being destroyed)"
    assert _log_files() == [], "no per-task log for an interrupted task"
    back = S.TaskState.from_dict(snap[0])
    assert back.status == S.QUEUED and back.message == S.INTERRUPTED_NOTE and back.ok == 0 and back.interrupted


def test_shutdown_keeps_cancelled_task_cancelled(fake_popen, sched_factory):
    cfg, made, kills = fake_popen
    sched = sched_factory()
    st = sched.add(spec("https://x.com/a/status/2"))
    assert wait_for(lambda: st.proc is not None)
    with sched._lock:
        st.canceled = True                            # cancel() arrived, worker not yet gone
    sched.shutdown()
    assert sched.snapshot()[0]["status"] == S.CANCELED


def test_no_worker_starts_after_shutdown(fake_popen, sched_factory):
    cfg, made, kills = fake_popen
    sched = sched_factory()
    sched.set_paused(True)
    st = sched.add(spec("https://x.com/a/status/3"))
    sched.shutdown()
    sched.set_paused(False)                           # would start the task if the loop still ran
    sched._wake.set()
    time.sleep(1.2)
    assert st.status == S.QUEUED and made == []
    assert not any(t.name == "scheduler" and t.is_alive() for t in threading.enumerate())


# ====================================================================== #2 loop exception guard
def test_loop_survives_exception_in_get_limits(monkeypatch, sched_factory):
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: (setattr(st, "ok", 1), self._finish(st, [], False)))
    calls = {"n": 0}

    def limits():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise RuntimeError("boom in get_limits")
        if calls["n"] == 3:
            return "4", "not a dict"                  # junk types must not kill the loop either
        return 4, {"x": "junk"}

    sched = sched_factory(get_limits=limits)
    st = sched.add(spec("https://x.com/a/status/4"))
    assert wait_for(lambda: st.status == S.DONE, 8), (st.status, calls)
    assert sched.loop_errors >= 1
    assert any(t.name == "scheduler" and t.is_alive() for t in threading.enumerate())
    log = logs_dir() / "scheduler.log"
    assert log.exists() and "boom in get_limits" in log.read_text("utf-8")
    assert log.read_text("utf-8").count("[loop]") == 1, "identical repeated errors are logged once"
    # a second task still runs
    st2 = sched.add(spec("https://x.com/a/status/5"))
    assert wait_for(lambda: st2.status == S.DONE)


# ====================================================================== #2 Settings.load coercion
def test_settings_load_coerces_and_falls_back(fresh_appdata):
    f = fresh_appdata / "settings.json"
    f.write_text(json.dumps({
        "max_tasks": "6",                       # str -> int (fine)
        "file_workers": "many",                 # -> default, reported
        "sub_last_auto_run": 12,                # int -> float
        "sleep": {"x": "2.5", "weibo": "slow"},  # per-platform float coercion / fallback
        "limits": {"instagram": 2.0, "x": None},
        "autostart": "true", "images": 1, "videos": "maybe",
        "theme": 3, "out_dir": "D:\\dl", "window_start": None,
        "cookies": {"x": "junk"},
        "restore_tasks": False,
        "not_a_setting": 1,
    }, ensure_ascii=False), "utf-8")
    s = Settings.load()
    assert s.max_tasks == 6 and isinstance(s.max_tasks, int)
    assert s.file_workers == Settings().file_workers
    assert s.sub_last_auto_run == 12.0 and isinstance(s.sub_last_auto_run, float)
    assert s.sleep["x"] == 2.5 and s.sleep["weibo"] == SET.DEFAULT_SLEEP["weibo"] and s.sleep["douyin"] == SET.DEFAULT_SLEEP["douyin"]
    assert s.limits["instagram"] == 2 and isinstance(s.limits["instagram"], int) and s.limits["x"] == SET.DEFAULT_LIMITS["x"]
    assert s.autostart is True and s.images is True and s.videos is True      # "maybe" -> default True
    assert s.theme == "system" and s.out_dir == "D:\\dl" and s.window_start == "02:00"
    assert s.cookies["x"] == {"mode": "auto", "file": "", "browser": "firefox"}
    assert s.restore_tasks is False
    bad = " ".join(s.load_errors)
    for key in ("file_workers", "sleep.weibo", "limits.x", "videos", "theme", "window_start", "cookies.x"):
        assert key in bad, (key, s.load_errors)
    for key in ("max_tasks", "sub_last_auto_run", "sleep.x", "limits.instagram", "autostart", "images", "out_dir"):
        assert key + " =" not in bad, (key, s.load_errors)
    assert "load_errors" not in json.loads(json.dumps(SET.asdict(s)))
    # a valid file reports nothing; an unparsable one is kept aside and everything is default
    s.save()
    assert Settings.load().load_errors == []
    f.write_text("{oops", "utf-8")
    # v0.17: the save kept the previous version as settings.json.bak - it is read and written back
    s1 = Settings.load()
    assert s1.load_recovered["source"] == "bak" and s1.out_dir == "D:\\dl" and f.exists()
    assert (fresh_appdata / "settings.json.bad").exists()
    (fresh_appdata / "settings.json.bad").unlink()
    (fresh_appdata / "settings.json.bak").unlink()
    f.write_text("{oops", "utf-8")
    s2 = Settings.load()
    assert s2.max_tasks == Settings().max_tasks and len(s2.load_errors) == 1 and "无法解析" in s2.load_errors[0]
    assert not f.exists() and (fresh_appdata / "settings.json.bad").exists()


# ====================================================================== #3 atomic writes
def test_atomic_write_keeps_old_file_when_replace_fails(fresh_appdata, monkeypatch):
    s = Settings()
    s.max_tasks = 3
    s.save()
    f = fresh_appdata / "settings.json"
    assert f.exists() and not list(fresh_appdata.glob("*.tmp"))

    def boom(src, dst):
        raise OSError("simulated power loss")

    monkeypatch.setattr(SET.os, "replace", boom)
    s.max_tasks = 9
    with pytest.raises(OSError):
        s.save()
    assert json.loads(f.read_text("utf-8"))["max_tasks"] == 3, "the previous file must be intact"
    assert not list(fresh_appdata.glob("*.tmp")), "no partial temp file left behind"
    with pytest.raises(OSError):
        atomic_write_text(fresh_appdata / "tasks.json", "[]")
    assert not (fresh_appdata / "tasks.json").exists() and not list(fresh_appdata.glob("*.tmp"))
    monkeypatch.undo()
    atomic_write_text(fresh_appdata / "tasks.json", "[1]")
    assert (fresh_appdata / "tasks.json").read_text("utf-8") == "[1]" and not list(fresh_appdata.glob("*.tmp"))


# ====================================================================== #4 tolerant from_dict
def test_from_dict_ignores_unknown_keys():
    d = {"url": "https://x.com/a/status/1", "platform": "x", "kind": "single", "out_dir": "o", "id": "abc",
         "future_field": {"deep": 1}, "options": {"max_items": 7, "future_opt": True}}
    sp = TaskSpec.from_dict(d)
    assert sp.id == "abc" and sp.options.max_items == 7 and not hasattr(sp, "future_field")
    assert TaskSpec.from_dict({**d, "options": None}).options == TaskOptions()
    assert TaskSpec.from_dict({**d, "options": "junk"}).options == TaskOptions()
    st = S.TaskState.from_dict({"spec": d, "status": S.DONE, "ok": 3, "brand_new_state_key": 1})
    assert st.status == S.DONE and st.ok == 3 and st.spec.options.max_items == 7
    # the round trip still works and carries the new ``incomplete`` flag
    st.incomplete = True
    back = S.TaskState.from_dict(json.loads(json.dumps(st.to_dict())))
    assert back.incomplete is True and back.spec.id == "abc"


# ====================================================================== #5 cancel race
def test_cancel_during_popen_still_kills_worker(fake_popen, sched_factory):
    cfg, made, kills = fake_popen
    cfg["delay"] = 0.8                                # Popen takes a while (frozen cold start)
    sched = sched_factory()
    st = sched.add(spec("https://x.com/a/status/6"))
    assert wait_for(lambda: st.status == S.RUNNING)
    assert st.proc is None, "the race: RUNNING but Popen has not returned yet"
    sched.cancel(st.id)
    assert st.canceled and st.message == "取消中…" and st.status == S.RUNNING
    assert wait_for(lambda: st.status == S.CANCELED, 5), (st.status, st.message)
    assert len(made) == 1 and kills == made, "the worker created after cancel() must be killed by _run"
    assert made[0].poll() is not None and st.message == "已取消"


def test_cancel_before_popen_skips_worker(fake_popen, sched_factory, monkeypatch):
    cfg, made, kills = fake_popen
    sched = sched_factory()
    sched.set_paused(True)
    st = sched.add(spec("https://x.com/a/status/7"))
    # pretend the loop picked it (RUNNING) and _run starts after the user cancelled
    st.canceled = True
    st.status = S.RUNNING
    sched._run(st)
    assert st.status == S.CANCELED and made == []


# ====================================================================== #7 ErrorKind matrix
class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def scripted(monkeypatch, sched_factory):
    """Scheduler whose _run feeds ``plan[task id]`` = (errors, need_login, kind, incomplete, ok) into _finish."""
    plan: dict[str, tuple] = {}
    attempts: dict[str, int] = {}

    def run(self, st):
        attempts[st.id] = attempts.get(st.id, 0) + 1
        time.sleep(0.03)
        errors, need_login, kind, incomplete, ok = plan.get(st.id) or plan.get(st.spec.platform) or ([], False, None, False, 1)
        st.ok = ok
        st.total = max(ok, 1)
        self._finish(st, list(errors), need_login, kind=kind, incomplete=incomplete)

    monkeypatch.setattr(S.Scheduler, "_run", run)

    def make(auto_retry=1):
        s = sched_factory(auto_retry=auto_retry)
        s.clock = Clock(1_800_000_000.0)
        s.calls = []
        s.notices = []
        s.check_updates = lambda: True
        s.apply_updates = lambda: s.calls.append(1) or {}
        s.on_notice = lambda title, text: s.notices.append(text)
        return s, plan, attempts

    return make


@pytest.mark.parametrize("kind", [ErrorKind.PERMANENT, ErrorKind.NEED_LOGIN, ErrorKind.NEED_VERIFY,
                                  ErrorKind.UNSUPPORTED])
def test_final_kinds_never_retry_nor_count(scripted, kind):
    sched, plan, attempts = scripted(auto_retry=2)
    tasks = []
    for i in range(3):                               # three "dead links" of one platform, same error text
        sp = spec(f"https://x.com/u{i}/status/{i}", "x")
        plan[sp.id] = ([f"HTTPError: 404 Client Error for url https://x.com/u{i}/status/{i}"], False, kind, False, 0)
        tasks.append(sched.add(sp))
    assert wait_for(lambda: all(not t.active for t in tasks))
    time.sleep(0.3)
    expect = {ErrorKind.NEED_LOGIN: S.NEED_LOGIN, ErrorKind.NEED_VERIFY: S.NEED_VERIFY}.get(kind, S.FAILED)
    for t in tasks:
        assert t.status == expect and t.retries == 0 and attempts[t.id] == 1, (t.status, t.retries)
        assert t.message.startswith("HTTPError") and S.PLATFORM_FAIL_NOTE not in t.message
        assert not t.auto_updated
    assert sched.cooldown_until == {} and sched._failures == {}, "final kinds are not a platform change"
    # v0.11 G4: a need_verify holds the platform and says so once (the tray reminder), never a 多次失败 notice
    assert sched.calls == [] and [n for n in sched.notices if "人工验证" not in n] == []
    assert len(sched.notices) == (1 if kind == ErrorKind.NEED_VERIFY else 0)
    assert len(_log_files()) == 3


def test_rate_limited_kind_cools_platform_and_backs_off(scripted):
    sched, plan, attempts = scripted(auto_retry=1)
    plan["x"] = (["blocked"], False, ErrorKind.RATE_LIMITED, False, 0)      # text alone would be TRANSIENT
    a = sched.add(spec("https://x.com/a/status/1", "x"))
    assert wait_for(lambda: a.retries == 1 and a.status == S.QUEUED), (a.status, a.message)
    assert a.message.startswith("平台限流，6 秒后自动重试（1/1）"), a.message
    assert sched.cooldown_until["x"] == pytest.approx(sched.clock.t + 6, abs=0.5)
    assert sched.cooldown_text("x").startswith("平台限流，等待")
    b = sched.add(spec("https://x.com/b/status/2", "x"))
    time.sleep(0.7)
    assert b.status == S.QUEUED and attempts.get(b.id, 0) == 0, "other x tasks wait for the cooldown"
    # every further 429 renews the cooldown: step the clock past it until both tasks are final
    for _ in range(6):
        sched.clock.t += 10
        sched._wake.set()
        if wait_for(lambda: a.status == S.FAILED and not a.active and b.status == S.FAILED and not b.active, 1.5):
            break
    assert a.status == S.FAILED and b.status == S.FAILED and b.retries == 1, (a.status, b.status, b.message)
    assert attempts[a.id] == 2 and attempts[b.id] == 2
    assert sched._failures == {} and sched.calls == [], "rate limits never count as a platform change"


def test_transient_kind_backs_off_and_counts_toward_platform_failure(scripted):
    sched, plan, attempts = scripted(auto_retry=1)
    # (v0.16: a platform whose kernel the automatic update can renew - X runs on gallery-dl)
    plan["x"] = (["KeyError: 'cards'"], False, ErrorKind.TRANSIENT, False, 0)
    tasks = [sched.add(spec(f"https://x.com/u/status/{100 + i}", "x")) for i in range(3)]
    assert wait_for(lambda: all(t.retries == 1 for t in tasks))
    assert all(t.message.startswith("失败，1 秒后自动重试（1/1）") for t in tasks), [t.message for t in tasks]
    assert sched.cooldown_until == {}
    sched.clock.t += 5
    sched._wake.set()
    # 3 same-class final failures -> one automatic update + one re-queue each (auto_updated)
    assert wait_for(lambda: all(t.auto_updated and attempts[t.id] == 3 and not t.active for t in tasks), 15), \
        [(t.status, t.retries, attempts.get(t.id), t.message) for t in tasks]
    assert sched.calls == [1] and len(sched.notices) == 1


def test_keyword_fallback_when_event_has_no_kind(scripted):
    sched, plan, attempts = scripted(auto_retry=1)
    cases = {
        "lite": (["RuntimeError: 精简版不支持抖音主页下载，请使用完整版"], S.FAILED, 0, False),   # UNSUPPORTED
        "dead": (["HTTPError: 404 Client Error: Not Found"], S.FAILED, 0, False),                # PERMANENT
        "gone": (["ExtractorError: Video unavailable"], S.FAILED, 0, False),                    # PERMANENT
        "login": (["该内容需要登录后才能下载"], S.NEED_LOGIN, 0, False),                          # NEED_LOGIN
        "rate": (["HTTP Error 429: Too Many Requests"], S.QUEUED, 1, True),                     # RATE_LIMITED
        "url429": (["KeyError: 'data' https://x.com/u/status/429"], S.QUEUED, 1, False),         # TRANSIENT (no cooldown)
    }
    tasks = {}
    for i, (name, (errs, *_)) in enumerate(cases.items()):
        sp = spec(f"https://www.bilibili.com/video/BV{i}{name}", "bilibili")
        plan[sp.id] = (errs, False, None, False, 0)
        tasks[name] = sched.add(sp)
    assert wait_for(lambda: all(t.status != S.RUNNING and (t.status != S.QUEUED or t.retries == 1)
                                for t in tasks.values()), 15), {k: (t.status, t.message) for k, t in tasks.items()}
    for name, (errs, status, retries, cooled) in cases.items():
        t = tasks[name]
        assert (t.status, t.retries) == (status, retries), (name, t.status, t.retries, t.message)
    assert "bilibili" in sched.cooldown_until, "HTTP 429 cools the platform down"
    # the URL-only 429 did not: its back-off is the plain one
    assert tasks["url429"].message.startswith("失败，"), tasks["url429"].message
    assert tasks["rate"].message.startswith("平台限流，"), tasks["rate"].message
    assert sched.calls == [], "no automatic update for dead links / lite hints"


def test_incomplete_done_keeps_task_done_with_prefix_and_flag(scripted):
    sched, plan, attempts = scripted(auto_retry=1)
    sp = spec("https://www.instagram.com/nasa/", "instagram")
    plan[sp.id] = ([], False, None, True, 2)                      # 2 files, listing cut short
    st = sched.add(sp)
    assert wait_for(lambda: st.status == S.DONE)
    assert st.incomplete is True and st.message.startswith(S.INCOMPLETE_PREFIX + "完成：新下载 2"), st.message
    assert st.to_dict()["incomplete"] is True and S.TaskState.from_dict(st.to_dict()).incomplete is True
    # an INCOMPLETE *error* that downloaded nothing is retried like a transient one ...
    sp2 = spec("https://www.instagram.com/esa/", "instagram")
    plan[sp2.id] = (["列表被限流中断"], False, ErrorKind.INCOMPLETE, False, 0)
    st2 = sched.add(sp2)
    assert wait_for(lambda: st2.retries == 1 and st2.status == S.QUEUED), (st2.status, st2.message)
    assert st2.incomplete is False
    # ... and a manual retry clears the flag
    sched.set_paused(True)
    sched.retry(st.id)
    assert st.incomplete is False and st.status == S.QUEUED


# ====================================================================== #10 missing download root
def test_missing_root_waits_without_spawning_and_goes_on_when_it_is_back(fake_popen, sched_factory, monkeypatch):
    """v0.12: an unplugged disk / a share that is not there: every task waits for it (「下载目录不可用，等待中」,
    announced once) -- no worker, no retry used, never a failure or a suspected platform change -- and starts once
    the drive is back (it used to fail PERMANENT 「链接失效或不存在」 and back the subscriptions off)."""
    cfg, made, kills = fake_popen
    root = missing_drive()
    sched = sched_factory(limits=(4, {"x": 4}), auto_retry=2)
    sched._probes.ttl = 0.2
    calls, locals_ = [], []
    sched.check_updates = lambda: True
    sched.apply_updates = lambda: calls.append(1) or {}
    sched.on_local = lambda what, text: locals_.append((what, text))
    tasks = [sched.add(spec(f"https://x.com/u/status/{i}", "x", out_dir=root + "dl")) for i in range(3)]
    assert wait_for(lambda: all(t.local_wait == "root" for t in tasks)), [(t.status, t.message) for t in tasks]
    time.sleep(0.5)
    for t in tasks:
        assert t.status == S.QUEUED and t.retries == 0 and t.unfinished
        assert t.message == S.ROOT_WAIT, t.message
        assert S.PLATFORM_FAIL_NOTE not in t.message
    assert made == [], "no worker process for a missing drive"
    assert calls == [] and sched._failures == {}
    assert [w for w, _ in locals_] == ["root"] and f"{root}dl" in locals_[0][1]
    assert S.root_available(root) is False and S.root_available("relative/dir") and S.root_available(os.getcwd())
    # the drive comes back: the tasks start (the fake worker answers nothing)
    monkeypatch.setattr(S, "root_available", lambda out_dir: True)
    assert wait_for(lambda: len(made) == 3), [(t.status, t.message) for t in tasks]
    assert all(t.local_wait == "" for t in tasks)


def test_worker_oserror_on_missing_root_waits_for_the_drive(sched_factory):
    """Fallback for workers without ``kind``: an OSError text + a missing drive -> the task waits for the drive."""
    root = missing_drive()
    sched = sched_factory(auto_retry=2)
    sched.set_paused(True)
    st = sched.add(spec("https://x.com/u/status/9", "x", out_dir=root + "dl"))
    st.status = S.RUNNING
    sched._finish(st, ["FileNotFoundError: [WinError 3] 系统找不到指定的路径。: 'Q:\\\\dl\\\\x'"], False)
    assert (st.status, st.retries, st.local_wait, st.error_kind) == (S.QUEUED, 0, "root", "local")
    assert st.message == S.ROOT_WAIT
    assert any(m == f"下载目录不可用：{root}dl" for _, _, m in st.logs)
