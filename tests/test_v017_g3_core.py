"""v0.17 G3, the core side of 「坏了能救」 (no window):

* settings.json keeps its previous version as .bak at every save; read from the backup it is written back at once;
  held by another program it is never written;
* login_guard.json: a held file is never changed; v0.18 temporarily protects Instagram until it can be read;
  a hold that could not be written joins the file once it can be read;
* the scheduler's rests and pacing sessions survive a restart (export -> JSON -> import, a fake clock);
  ``on_health`` after a run of failed passes and once it works again; one task that cannot be looked at stops alone;
  a paused platform's queued tasks lose a stale 「平台限流，等待」 note;
* 维护清理 lists settings.json.bad-<time> and never a .bak; old logs go folder by folder; _kill_tree never hangs;
  .og_account and the user data snapshot go through durable.fsync_replace.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from cozone.core import cleanup
from cozone.core import durable
from cozone.core import login_guard as LG
from cozone.core import scheduler as S
from cozone.core import task_state
from cozone.core import userdata
from cozone.core import worker_proc
from cozone.core.models import TaskSpec
from cozone.core.settings import Settings, app_dir
from cozone.engines import accounts
from tests.test_contracts_v017_formats import waits_problems

_spec = importlib.util.spec_from_file_location("fault_inject", Path(__file__).parent / "tools" / "fault_inject.py")
FI = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(FI)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(durable, "_sleep", lambda s: None)
    LG._state = LG._sig = None
    yield
    LG._state = LG._sig = None


# ====================================================================== settings.json
def test_every_save_keeps_the_previous_version_and_a_backup_load_writes_the_file_back(fresh_appdata):
    s = Settings()
    s.out_dir = "D:\\first"
    s.save()
    assert not durable.bak_path(app_dir() / "settings.json").exists()       # (nothing to keep yet)
    s.out_dir = "D:\\second"
    s.save()
    f = app_dir() / "settings.json"
    assert json.loads(durable.bak_path(f).read_text("utf-8"))["out_dir"] == "D:\\first"
    FI.damage(f, "zero")
    s2 = Settings.load()
    assert s2.out_dir == "D:\\first" and s2.load_recovered["source"] == "bak"
    assert s2.load_recovered["aside"] == "settings.json.bad" and s2.load_errors == []
    assert json.loads(f.read_text("utf-8"))["out_dir"] == "D:\\first", "written back at once"
    assert Settings.load().load_recovered is None                            # the next start reads the file


def test_a_missing_settings_file_with_a_backup_comes_back_without_a_bad_file(fresh_appdata):
    s = Settings()
    s.save()
    s.out_dir = "D:\\x"
    s.save()
    f = app_dir() / "settings.json"
    f.unlink()
    s2 = Settings.load()
    assert s2.load_recovered["source"] == "bak" and s2.load_recovered["aside"] == "" and f.exists()
    assert not list(app_dir().glob("settings.json.bad*"))


def test_a_held_settings_file_is_never_written(fresh_appdata):
    s = Settings()
    s.save()
    s.save()
    f = app_dir() / "settings.json"
    before = f.read_bytes()
    with FI.hold_open(f, share_read=False, share_write=False):
        s2 = Settings.load()
        assert s2.read_only and s2.load_recovered["source"] == "locked" and s2.load_recovered["at"] is not None
        with pytest.raises(OSError):
            s2.save()
    assert f.read_bytes() == before and not list(app_dir().glob("settings.json.bad*"))


# ====================================================================== login_guard.json
def test_a_held_guard_file_changes_nothing_and_is_read_again_later(fresh_appdata, monkeypatch):
    LG.hold("douyin", "滑块")
    LG._state = LG._sig = None
    f = LG.guard_file()
    original = f.read_bytes()
    with FI.hold_open(f, share_read=False, share_write=False):
        assert set(LG.all_held()) == {"instagram"} and LG.is_locked() and LG.damage_report() is None
        assert LG.held("instagram")["reason"] == LG.LOCKED_REASON
        assert "instagram" not in (LG._pending or {}), "the unreadable-file protection is temporary, not a saved hold"
        assert not list(app_dir().glob("login_guard.json.bad*"))
    assert f.read_bytes() == original
    monkeypatch.setattr(LG, "LOCKED_RETRY_S", 0.0)
    assert set(LG.all_held()) == {"douyin"} and not LG.is_locked()


def test_a_hold_that_could_not_be_written_joins_the_file_later(fresh_appdata, monkeypatch):
    LG.hold("douyin", "滑块")
    f = LG.guard_file()
    with FI.hold_open(f):                                      # (reads work, the replace fails)
        assert LG.hold("x", "验证") is True
        assert set(LG.all_held()) == {"douyin", "x"}
    assert set(json.loads(f.read_text("utf-8"))) == {"douyin"}
    time.sleep(0.02)
    f.write_text(json.dumps({"bilibili": {"since": 1, "reason": "r", "url": ""}}), "utf-8")
    held = set(LG.all_held())
    assert {"bilibili", "x"} <= held
    assert set(json.loads(f.read_text("utf-8"))) == held


def test_a_damaged_guard_file_is_reported_once_per_process(fresh_appdata):
    f = LG.guard_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text('{"tiktok": {"since": 1, "re', "utf-8")
    rep = LG.damage_report()
    assert rep["platforms"] == ["instagram", "tiktok"] and rep["added"] == ["instagram"]
    assert rep["aside"] == "login_guard.json.bad" and (app_dir() / "login_guard.json.bad").exists()
    assert set(json.loads(f.read_text("utf-8"))) == {"instagram", "tiktok"}
    assert LG.held("tiktok")["reason"] == LG.RECOVERED_REASON
    assert LG.held("instagram")["reason"] == LG.DAMAGED_REASON


# ====================================================================== the scheduler across a restart
def _sched(clock):
    s = S.Scheduler(lambda: (0, {}), lambda st: None)
    s.paused = True
    s.clock = clock
    return s


def test_a_rest_and_a_pacing_session_survive_a_restart(fresh_appdata, og_tmp):
    now = [1_800_000_000.0]
    clock = lambda: now[0]  # noqa: E731
    one = _sched(clock)
    try:
        one.rest("instagram", 600, "主页之间休息")
        one._pace_session["instagram"] = {"since": now[0] - 2 * 3600 - 55 * 60, "last": now[0]}
        doc = json.loads(json.dumps(one.export_waits()))
    finally:
        one.shutdown()
    assert waits_problems(doc, now[0]) == []
    assert doc["rest_until"] == {"instagram": now[0] + 600}
    now[0] += 60
    two = _sched(clock)
    try:
        two.import_waits(doc)
        assert two.platform_block("instagram") == "rest"
        assert two.rest_until["instagram"] == pytest.approx(now[0] - 60 + 600)
        st = S.TaskState(TaskSpec(url="https://www.instagram.com/nasa/", platform="instagram", kind="profile",
                                  out_dir=str(og_tmp)))
        cfg = {"mode": "on", "rest_s": [30, 90], "session_h": 3, "session_rest_min": 20, "after_block_h": 24}
        secs, why = two._pace_rest(st, cfg, now[0] + 600, begun=now[0])
        assert secs == 1200 and why.startswith("连续下载 3 小时"), (secs, why)
    finally:
        two.shutdown()


def test_an_old_or_overlong_saved_rest_is_not_taken_over(fresh_appdata):
    now = [1_800_000_000.0]
    two = _sched(lambda: now[0])
    try:
        two.import_waits({"saved": now[0] - 100, "rest_until": {"instagram": now[0] - 1, "x": now[0] + 999_999,
                                                                 "nope": now[0] + 50},
                          "pace_session": {"instagram": {"since": 1.0, "last_end": now[0] - S.SOFT_BLOCK_KEEP - 1}}})
        assert "instagram" not in two.rest_until and "nope" not in two.rest_until
        assert two.rest_until["x"] <= now[0] + S.REST_WAIT_MAX
        assert "instagram" not in two._pace_session
    finally:
        two.shutdown()


def test_the_loop_tells_its_health(fresh_appdata, monkeypatch):
    monkeypatch.setattr(S, "LOOP_HEALTH_AFTER", 3)
    s = S.Scheduler(lambda: (0, {}), lambda st: None)
    seen: list = []
    s.on_health = lambda state, text: seen.append((state, text))
    broken = [True]

    def watchdog():
        if broken[0]:
            raise RuntimeError("测试出错")
        return []

    s._watchdog = watchdog
    try:
        end = time.monotonic() + 6
        while time.monotonic() < end and not seen:
            s._wake.set()
            time.sleep(0.05)
        assert seen and seen[0][0] == "loop_error" and "测试出错" in seen[0][1]
        broken[0] = False
        end = time.monotonic() + 3
        while time.monotonic() < end and len(seen) < 2:
            s._wake.set()
            time.sleep(0.05)
        assert seen[1:] == [("ok", "")]
    finally:
        s.shutdown()


def test_one_task_that_cannot_be_looked_at_stops_alone(fresh_appdata, og_tmp, monkeypatch):
    s = S.Scheduler(lambda: (6, {"x": 0}), lambda st: None)
    s.paused = True
    try:
        good = s.add(TaskSpec(url="https://x.com/a/status/1", platform="x", kind="single", out_dir=str(og_tmp)))
        bad = s.add(TaskSpec(url="https://x.com/a/status/2", platform="x", kind="single", out_dir=str(og_tmp)))
        real = s._held_here

        def held_here(st):
            if st is bad:
                raise KeyError("broken")
            return real(st)

        monkeypatch.setattr(s, "_held_here", held_here)
        for _ in range(S.TICK_STRIKES):
            s._tick()
        assert bad.status == S.FAILED and "调度这个任务时出错（KeyError）" in bad.message
        assert good.status == S.QUEUED
        monkeypatch.setattr(s, "_held_here", lambda st: (_ for _ in ()).throw(KeyError("all")))
        for i in range(3):
            s.add(TaskSpec(url=f"https://x.com/a/status/{10 + i}", platform="x", kind="single", out_dir=str(og_tmp)))
        with pytest.raises(KeyError):
            s._tick()                                          # (several at once: the pass itself is broken)
    finally:
        s.shutdown()


def test_a_paused_platform_loses_a_stale_cooldown_note(fresh_appdata, og_tmp):
    s = S.Scheduler(lambda: (6, {"x": 2}), lambda st: None)
    s.paused = True
    try:
        st = s.add(TaskSpec(url="https://x.com/a/status/1", platform="x", kind="single", out_dir=str(og_tmp)))
        st.message = "平台限流，等待 30 秒"
        s._platform_pauses["x"] = {"reason": "user", "since": time.time()}
        s._tick()
        assert st.message == "" and st.status == S.QUEUED
    finally:
        s.shutdown()


# ====================================================================== small fixes
def test_cleanup_lists_the_later_bad_files_and_never_a_backup(og_tmp):
    app = og_tmp / "app"
    app.mkdir()
    for name in ("settings.json.bad", "settings.json.bad-20261112-041000", "settings.json.bad-20261112-041000-2",
                 "settings.json.bak", "tasks.json.bak", "settings.json.badx"):
        (app / name).write_text("x", "utf-8")
    plan = cleanup.scan("", app)
    names = sorted(Path(i.path).name for i in plan.get("settings_bad").items)
    assert names == ["settings.json.bad", "settings.json.bad-20261112-041000", "settings.json.bad-20261112-041000-2"]
    res = cleanup.apply(plan, ["settings_bad"])
    assert res.removed == 3 and (app / "settings.json.bak").exists() and (app / "tasks.json.bak").exists()


def test_old_logs_go_folder_by_folder(fresh_appdata):
    logs = task_state.logs_dir()
    old = time.time() - 30 * 86400
    for name in ("a", "b"):
        d = logs / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "t.log").write_text("x", "utf-8")
        os.utime(d, (old, old))
    with FI.hold_open(logs / "a" / "t.log", share_read=False, share_write=False):
        os.utime(logs / "a", (old, old))
        assert task_state.prune_logs() == 1
    assert (logs / "a").exists() and not (logs / "b").exists()


def test_kill_tree_never_waits_longer_than_its_timeout(monkeypatch):
    killed: list = []

    class Proc:
        pid = 1234

        def kill(self):
            killed.append(True)

    def slow(*a, **kw):
        assert kw.get("timeout") == worker_proc.KILL_TREE_TIMEOUT
        raise subprocess.TimeoutExpired(a[0], kw["timeout"])

    monkeypatch.setattr(worker_proc.os, "name", "nt")
    monkeypatch.setattr(worker_proc.subprocess, "run", slow)
    worker_proc._kill_tree(Proc())
    assert killed == [True]


def test_the_account_mark_and_the_user_data_snapshot_are_flushed(og_tmp, monkeypatch):
    calls: list = []
    real = durable.fsync_replace
    monkeypatch.setattr(durable, "fsync_replace", lambda tmp, path: (calls.append(Path(path).name), real(tmp, path)))
    assert accounts.add_key(og_tmp, "ig:12345", "nasa") in (True, False)
    userdata._write(og_tmp / "snap.json", {"posts": []})
    assert accounts.ACCOUNT_FILE in calls and "snap.json" in calls
    assert json.loads((og_tmp / "snap.json").read_text("utf-8")) == {"posts": []}
