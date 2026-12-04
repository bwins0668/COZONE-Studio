"""core/login_guard.py (v0.11): per-platform 「需要人工验证」 holds in ``<app_dir>/login_guard.json``, offline.

held / hold / release / all_held, ``since`` kept on a repeated hold, persistence across processes, a file changed
by another process is re-read, a missing / corrupt / junk file holds nothing, atomic writes (a failed replace keeps
the old file, leaves no .tmp and the new state still applies in this process), concurrent callers, platform enums.
Every test runs on its own %APPDATA% (``fresh_appdata``); the real one is never touched.

v0.11 G4, the scheduler and the task table around it (event sequences of a faked worker, like tests/soak's fake
engine): a logged-in need_verify -- even after some files -- holds the platform (one tray notice), a rebuilt
Scheduler still holds it, only tasks with login cookies wait, 「处理验证」 releases it and the tasks go on; an
anonymous captcha stays a rate-limit retry; 「先跳过再 need_login」 counts as 「需要登录」.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time

import pytest

from cozone.core import login_guard as LG
from cozone.core import settings as SET
from cozone.core.models import Platform

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def guard(fresh_appdata):
    assert LG.guard_file() == fresh_appdata / "login_guard.json"
    return LG.guard_file()


def test_nothing_is_held_without_a_file(guard):
    assert not guard.exists()
    assert LG.held("douyin") is None and LG.all_held() == {}
    assert LG.release("douyin") is False
    assert not guard.exists(), "reading never creates the file"


def test_hold_release_round_trip(guard):
    assert LG.hold("douyin", "抖音要求滑块验证", "https://www.douyin.com/user/abc", now=1_800_000_000.0) is True
    h = LG.held("douyin")
    assert h == {"since": 1_800_000_000.0, "reason": "抖音要求滑块验证", "url": "https://www.douyin.com/user/abc"}
    assert LG.held("xiaohongshu") is None
    assert json.loads(guard.read_text("utf-8")) == {"douyin": h}
    h["reason"] = "changed by the caller"
    assert LG.held("douyin")["reason"] == "抖音要求滑块验证", "callers get copies"
    # a second hold keeps ``since`` and replaces a non-empty reason / url (False: not new)
    assert LG.hold("douyin", "又一次验证", now=1_800_000_500.0) is False
    assert LG.held("douyin") == {"since": 1_800_000_000.0, "reason": "又一次验证",
                                 "url": "https://www.douyin.com/user/abc"}
    assert LG.hold("douyin", "", "https://www.douyin.com/user/def") is False
    assert LG.held("douyin")["reason"] == "又一次验证" and LG.held("douyin")["url"].endswith("/def")
    assert LG.hold("xiaohongshu", "461") is True
    assert set(LG.all_held()) == {"douyin", "xiaohongshu"}
    assert LG.release("douyin") is True and LG.release("douyin") is False
    assert LG.held("douyin") is None and set(LG.all_held()) == {"xiaohongshu"}
    assert json.loads(guard.read_text("utf-8")).keys() == {"xiaohongshu"}
    assert not list(guard.parent.glob("*.tmp")), "no temp file left behind"


def test_platform_enum_and_empty_names(guard):
    assert LG.hold(Platform.XIAOHONGSHU, "x") is True
    assert LG.held("xiaohongshu") is not None and LG.held(Platform.XIAOHONGSHU) is not None
    assert list(LG.all_held()) == ["xiaohongshu"]
    with pytest.raises(ValueError):
        LG.hold("", "x")
    assert LG.held("") is None and LG.held(None) is None and LG.release("") is False


def test_long_texts_are_capped(guard):
    LG.hold("douyin", "r" * 5000, "u" * 5000)
    h = LG.held("douyin")
    assert len(h["reason"]) == LG.MAX_REASON and len(h["url"]) == LG.MAX_URL


def test_holds_survive_a_restart_and_reach_other_processes(guard, fresh_appdata, child_env):
    LG.hold("douyin", "滑块", "https://www.douyin.com/user/abc", now=123.0)
    LG._state = LG._sig = None                    # as if this process had just started
    assert LG.held("douyin")["since"] == 123.0
    code = ("import json; from cozone.core import login_guard as LG; "
            "print(json.dumps(LG.all_held())); LG.hold('xiaohongshu', 'child')")
    out = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=ROOT, capture_output=True, text=True,
                         encoding="utf-8", env=child_env(fresh_appdata.parent), timeout=60)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == {
        "douyin": {"since": 123.0, "reason": "滑块", "url": "https://www.douyin.com/user/abc"}}
    # the child's write is seen here without a restart (the file changed on disk)
    assert LG.held("xiaohongshu")["reason"] == "child" and set(LG.all_held()) == {"douyin", "xiaohongshu"}


def test_file_edited_on_disk_is_re_read(guard):
    LG.hold("douyin", "a")
    guard.write_text(json.dumps({"bilibili": {"since": 5, "reason": "edited elsewhere", "url": ""}}), "utf-8")
    assert LG.held("douyin") is None and LG.held("bilibili")["reason"] == "edited elsewhere"


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", "null", "", '"text"'])
def test_corrupt_file_holds_nothing_and_is_replaced_by_the_next_hold(guard, content):
    # v0.17: a damaged file is read on the safe side - Instagram is held (and written back at once), nothing else
    guard.write_text(content, "utf-8")
    assert set(LG.all_held()) == {"instagram"} and LG.held("douyin") is None
    assert set(json.loads(guard.read_text("utf-8"))) == {"instagram"}
    assert LG.hold("douyin", "x") is True
    assert set(json.loads(guard.read_text("utf-8"))) == {"douyin", "instagram"}


def test_junk_entries_are_dropped_or_cleaned(guard):
    guard.write_text(json.dumps({"douyin": "yes", "": {"since": 1}, "x": [],
                                 "xiaohongshu": {"since": "abc", "reason": 5},
                                 "tiktok": {"since": float("nan")}, "bilibili": {"since": 7.5, "url": None}}), "utf-8")
    assert LG.all_held() == {"xiaohongshu": {"since": 0.0, "reason": "5", "url": ""},
                             "tiktok": {"since": 0.0, "reason": "", "url": ""},
                             "bilibili": {"since": 7.5, "reason": "", "url": ""}}


def test_a_bom_written_by_an_editor_is_fine(guard):
    guard.write_bytes(json.dumps({"douyin": {"since": 1, "reason": "x", "url": ""}}).encode("utf-8-sig"))
    assert LG.held("douyin") == {"since": 1.0, "reason": "x", "url": ""}


def test_failed_write_keeps_the_old_file_and_the_new_state_applies_here(guard, monkeypatch, caplog):
    LG.hold("douyin", "first")
    before = guard.read_bytes()

    def boom(src, dst):
        raise PermissionError("locked by a virus scanner")

    with monkeypatch.context() as m, caplog.at_level(logging.WARNING, logger="cozone"):
        m.setattr(SET.os, "replace", boom)
        assert LG.hold("xiaohongshu", "second") is True, "never raises"
        assert guard.read_bytes() == before and not list(guard.parent.glob("*.tmp"))
        assert set(LG.all_held()) == {"douyin", "xiaohongshu"}, "this process still sees the new hold"
    assert any("login_guard.json" in r.getMessage() for r in caplog.records)
    assert LG.release("douyin") is True
    assert set(json.loads(guard.read_text("utf-8"))) == {"xiaohongshu"}, "the next good write saves everything"


def test_concurrent_callers(guard):
    platforms = [f"p{i}" for i in range(8)]
    errors: list = []

    def work(p):
        try:
            for k in range(25):
                LG.hold(p, f"r{k}")
                assert LG.held(p) is not None
                if k % 2:
                    LG.release(p)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=work, args=(p,)) for p in platforms]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == []
    # 25 rounds: the last one (k = 24) holds
    assert set(LG.all_held()) == set(platforms)
    assert set(json.loads(guard.read_text("utf-8"))) == set(platforms)


# ====================================================================== v0.11 G4: the scheduler around the holds
def test_carries_login_and_blocks(guard):
    from cozone.core.models import TaskSpec

    sp = TaskSpec(url="u", platform="xiaohongshu", kind="profile", out_dir=".", cookies={"file": "c.txt"})
    assert LG.carries_login(sp) and LG.carries_login({"browser": "firefox"})
    assert not LG.carries_login(None) and not LG.carries_login({}) and not LG.carries_login({"file": ""})
    assert not LG.blocks("xiaohongshu", sp)
    LG.hold("xiaohongshu", "x")
    assert LG.blocks("xiaohongshu", sp) and not LG.blocks("xiaohongshu", {"file": ""})
    assert not LG.blocks("douyin", sp)


XHS_PROFILE = "https://www.xiaohongshu.com/user/profile/5f3c1a2b0000000001001234"
DONE_EV = {"t": "done", "ok": 0, "skip": 0, "fail": 0, "incomplete": False}


def _ok_file(out_dir: str, name: str = "a.jpg", status: str = "ok") -> dict:
    return {"t": "file", "status": status, "path": os.path.join(out_dir, "xiaohongshu", "u", name), "msg": ""}


@pytest.fixture
def workers(monkeypatch, fresh_appdata, og_tmp):
    """Schedulers whose worker is faked at the module seams: script[url] = the events of a task's attempt
    (default: one saved file).  The queue stays paused; tick(s) runs one scheduling pass by hand and waits."""
    from cozone.core import scheduler as S

    script: dict = {}

    class _Proc:
        spec = None

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    def feed(proc, spec):
        proc.spec = spec

    def events(proc):
        out_dir = proc.spec.out_dir
        default = [_ok_file(out_dir, f"{proc.spec.id}.jpg"), dict(DONE_EV, ok=1)]
        evs = script.get(proc.spec.url, default)
        return iter(list(evs(out_dir) if callable(evs) else evs))

    monkeypatch.setattr(S, "spawn_worker", lambda job=None: _Proc())
    monkeypatch.setattr(S, "feed_spec", feed)
    monkeypatch.setattr(S, "iter_events", events)
    made: list = []

    def make():
        s = S.Scheduler(lambda: (8, {}), lambda st: None, auto_retry=lambda: 2)
        s.set_paused(True)
        s.notices = []
        s.on_notice = lambda title, text: s.notices.append((title, text))
        made.append(s)
        return s

    def tick(s):
        s._tick()
        t0 = time.time()
        while any(t.status == S.RUNNING for t in s.tasks.values()) and time.time() - t0 < 10:
            time.sleep(0.02)

    yield S, script, make, tick, og_tmp
    for s in made:
        s.shutdown()


def _spec(url: str, out_dir, platform: str = "xiaohongshu", login: bool = True):
    from pathlib import Path

    from cozone.core.models import TaskOptions, TaskSpec

    out_dir = Path(out_dir)
    return TaskSpec(url=url, platform=platform, kind="profile", out_dir=str(out_dir),
                    cookies={"file": str(out_dir / f"{platform}.txt")} if login else None,
                    options=TaskOptions(stop_on_existing=5))


def _verify_events(out_dir: str) -> list:
    from cozone.core.worker import error_event_for
    from cozone.engines import xiaohongshu_engine as XE
    from cozone.engines import xiaohongshu_parse as X

    err = XE.browse_error(X.PageIssue("captcha", "461"), None, logged_in=True)      # what the engine raises
    return [_ok_file(out_dir, "old.jpg", "skip"), {"t": "error", **error_event_for(err)},
            {"t": "done", "ok": 0, "skip": 1, "fail": 0, "incomplete": True}]


def test_need_verify_holds_the_platform_across_a_restart_until_released(workers, guard):
    S, script, make, tick, og_tmp = workers
    s1 = make()
    first = _spec(XHS_PROFILE + "?first", og_tmp)
    script[first.url] = _verify_events
    t1 = s1.add(first)
    tick(s1)
    # files were seen (skip) -> DONE, but the attempt ended with need_verify: the platform is held
    assert (t1.status, t1.error_kind, t1.incomplete) == (S.DONE, "need_verify", True), t1.message
    assert t1.login_problem == "need_verify" and t1.retries == 0
    h = LG.held("xiaohongshu")
    assert h is not None and h["url"] == first.url and "验证码 461" in h["reason"]
    assert [t for t, _ in s1.notices] == ["需要人工验证"] and "「处理验证」" in s1.notices[0][1]
    assert "小红书 需要人工验证（带登录的任务已暂停）" in s1.gate_text()
    # only tasks with login cookies of that platform wait; anonymous ones and other platforms run
    logged = s1.add(_spec(XHS_PROFILE + "?logged", og_tmp))
    anon = s1.add(_spec(XHS_PROFILE + "?anon", og_tmp, login=False))
    other = s1.add(_spec("https://www.douyin.com/user/MS4wLjABAAAAx", og_tmp, platform="douyin"))
    tick(s1)
    assert logged.status == S.QUEUED and logged.message == S.VERIFY_GATE
    assert anon.status == S.DONE and other.status == S.DONE
    # another verification of the held platform: no second notice
    again = s1.add(_spec(XHS_PROFILE + "?again", og_tmp))
    again.status = S.RUNNING
    s1._finish(again, ["小红书要求安全验证（验证码 461）"], False, kind=S.ErrorKind.NEED_VERIFY)
    assert again.status == S.NEED_VERIFY and len(s1.notices) == 1
    # restart: a new process / Scheduler reads the hold from login_guard.json
    saved = logged.to_dict()
    s1.shutdown()
    LG._state = LG._sig = None
    s2 = make()
    restored = s2.restore(S.TaskState.from_dict(saved))
    tick(s2)
    assert restored.status == S.QUEUED and restored.message == S.VERIFY_GATE
    # 「处理验证」 done: release -> the waiting task starts
    assert s2.release_verify("xiaohongshu") is True and LG.held("xiaohongshu") is None
    assert s2.release_verify("xiaohongshu") is False
    tick(s2)
    assert restored.status == S.DONE and "需要人工验证" not in s2.gate_text()


def test_hold_is_set_in_the_scheduler_before_the_file_is_written(workers, guard, monkeypatch):
    """No logged-in task of the platform may start between the outcome and the guard file write."""
    S, script, make, tick, og_tmp = workers
    s = make()
    seen: list = []
    real = LG.hold

    def slow_hold(platform, reason, url="", now=None):
        seen.append(set(s.held_platforms()))          # already held from the scheduler's point of view
        return real(platform, reason, url, now)
    monkeypatch.setattr(S._guard, "hold", slow_hold)
    st = s.add(_spec(XHS_PROFILE, og_tmp))
    st.status = S.RUNNING
    s._finish(st, ["验证"], False, kind=S.ErrorKind.NEED_VERIFY)
    assert seen == [{"xiaohongshu"}] and s._holding == set() and LG.held("xiaohongshu") is not None


def test_tick_sees_a_hold_set_after_its_snapshot(workers, guard, monkeypatch):
    """_finish may mark a hold (``_holding``) after _tick took its snapshot of the holds and before it locks, or
    while it refreshes the chosen tasks: the logged-in task must still wait (review fix)."""
    S, script, make, tick, og_tmp = workers
    s = make()
    monkeypatch.setattr(s, "held_platforms", lambda: {})          # the snapshot was taken just before the hold
    st = s.add(_spec(XHS_PROFILE, og_tmp))
    s._holding.add("xiaohongshu")                                  # _finish, between the snapshot and the lock
    tick(s)
    assert st.status == S.QUEUED and st.message == S.VERIFY_GATE
    s._holding.clear()
    # the hold arrives while the chosen task is being refreshed (outside the lock)
    s.refresh_spec = lambda spec: s._holding.add("xiaohongshu")
    tick(s)
    assert st.status == S.QUEUED and st.message == S.VERIFY_GATE
    s.refresh_spec = None
    s._holding.clear()
    tick(s)
    assert st.status == S.DONE
    # a hold written to login_guard.json (and dropped from _holding) while the chosen task is being refreshed;
    # a new Scheduler: its held_platforms is the real one (only ``s`` was patched above)
    s2 = make()
    st2 = s2.add(_spec(XHS_PROFILE + "?refresh", og_tmp))
    s2.refresh_spec = lambda spec: LG.hold("xiaohongshu", "461")
    tick(s2)
    assert st2.status == S.QUEUED and st2.message == S.VERIFY_GATE and LG.held("xiaohongshu") is not None


def test_anonymous_captcha_stays_a_rate_limit_retry(workers, guard):
    from cozone.core.worker import error_event_for
    from cozone.engines import xiaohongshu_engine as XE
    from cozone.engines import xiaohongshu_parse as X

    S, script, make, tick, og_tmp = workers
    s = make()
    err = XE.browse_error(X.PageIssue("captcha", "461"), None, logged_in=False)
    sp = _spec(XHS_PROFILE, og_tmp, login=False)
    script[sp.url] = [{"t": "error", **error_event_for(err)}, DONE_EV]
    st = s.add(sp)
    tick(s)
    assert st.status == S.QUEUED and st.retries == 1 and "平台限流" in st.message
    assert s.cooldown_until.get("xiaohongshu", 0) > 0 and LG.held("xiaohongshu") is None and s.notices == []


def test_skip_then_need_login_counts_as_need_login(workers, guard):
    from cozone.gui.mw_tasks import need_counts

    S, script, make, tick, og_tmp = workers
    s = make()
    sp = _spec(XHS_PROFILE, og_tmp)
    msg = "小红书登录状态无效（网页把当前登录当成游客，可能已过期或在别处退出）：请在「登录管理」里重新登录小红书后重试"
    script[sp.url] = [_ok_file(sp.out_dir, "x.jpg", "skip"),
                      {"t": "error", "msg": msg, "kind": "need_login", "need_login": True, "need_verify": False},
                      {"t": "done", "ok": 0, "skip": 1, "fail": 0, "incomplete": True}]
    st = s.add(sp)
    tick(s)
    assert (st.status, st.error_kind, st.incomplete) == (S.DONE, "need_login", True)
    assert st.login_problem == "need_login" and LG.held("xiaohongshu") is None
    assert need_counts([st]) == (1, 0)
    plain = s.add(_spec(XHS_PROFILE + "?plain", og_tmp))
    tick(s)
    assert plain.status == S.DONE and plain.login_problem == "" and need_counts([st, plain]) == (1, 0)


# ====================================================================== the task table (in-process GUI)
@pytest.fixture
def win(request, fresh_appdata, og_tmp):
    from tests import qt_helpers

    qt_helpers.qapp(request)
    from cozone.core.settings import Settings
    from cozone.gui import main_window as mw
    from cozone.gui.main_window import MainWindow

    qt_helpers.silence_message_boxes(mw)
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    s.max_tasks = 0                              # nothing may start
    w = MainWindow(s)
    w._set_paused(True)
    yield w
    w._health_timer.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def test_task_table_handle_verify_and_scrubbed_log(win, monkeypatch):
    from PySide6.QtCore import QItemSelectionModel
    from PySide6.QtWidgets import QApplication

    from cozone.core import cookies as CK
    from cozone.core import scheduler as S
    from cozone.gui import mw_tasks as mwt

    w = win
    CK.write_login_meta("xiaohongshu", nickname="我的小号", confirmed=True, saved_at=1.0)
    st = w.sched.add(_spec(XHS_PROFILE, w.s.out_dir))
    st.status = S.RUNNING
    st.logs.append(("12:00:00", "info", "登录账号：我的小号"))
    w.sched._finish(st, ["小红书要求安全验证（验证码 461）"], False, kind=S.ErrorKind.NEED_VERIFY)
    QApplication.processEvents()
    assert st.status == S.NEED_VERIFY and LG.held("xiaohongshu") is not None
    # a DONE task whose login stopped working half-way counts as 需要登录
    half = w.sched.add(_spec(XHS_PROFILE + "?half", w.s.out_dir, login=False))
    half.status, half.skip = S.RUNNING, 2
    w.sched._finish(half, ["登录状态失效"], True, kind=S.ErrorKind.NEED_LOGIN)
    QApplication.processEvents()
    assert half.status == S.DONE and half.login_problem == "need_login"
    w._update_status()
    assert "1 个任务需要登录" in w.status_text and "1 个任务需要验证" in w.status_text
    # context menu: 处理验证 + 登录后重试 + 复制日志（已脱敏）
    row = w.model._index[st.id]
    sm = w.table.selectionModel()
    sm.select(w.proxy.mapFromSource(w.model.index(row, 0)), QItemSelectionModel.Select | QItemSelectionModel.Rows)
    QApplication.processEvents()

    class _Menu(mwt.QMenu):
        last = None

        def exec(self, *a, **k):
            _Menu.last = self

    monkeypatch.setattr(mwt, "QMenu", _Menu)
    w._context_menu(w.table.viewport().rect().center())
    acts = [a.text().split("\t")[0] for a in _Menu.last.actions() if not a.isSeparator()]
    assert "处理验证（小红书）" in acts and "登录 小红书 后重试" in acts and "复制日志（已脱敏）" in acts
    text = w._copy_log_scrubbed(st)
    assert "我的小号" not in text and "登录账号：<昵称>" in text
    assert QApplication.clipboard().text() == text
    # 「处理验证」: the window (faked) reports the verification done -> hold released, task retried
    opened: list = []

    class _Dlg:
        def __init__(self, platform, parent=None, settings=None, url=None, verify=False):
            opened.append((platform, url, verify))

        def exec(self):
            return 1

        def deleteLater(self):
            pass

    monkeypatch.setattr(mwt, "LoginBrowser", _Dlg)
    monkeypatch.setattr(mwt, "webengine_available", lambda: True)
    assert w._handle_verify("xiaohongshu", [st]) == 1
    assert opened == [("xiaohongshu", XHS_PROFILE, True)]
    assert LG.held("xiaohongshu") is None and st.status == S.QUEUED
    # closing the window without finishing changes nothing
    LG.hold("xiaohongshu", "again")

    class _No(_Dlg):
        def exec(self):
            return 0
    monkeypatch.setattr(mwt, "LoginBrowser", _No)
    assert w._handle_verify("xiaohongshu", [st]) == -1 and LG.held("xiaohongshu") is not None
