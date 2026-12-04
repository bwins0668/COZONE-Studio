"""Offscreen GUI tests for restore / shutdown / download-root handling in the main window (audit gui.md
C1, C5, B1/B2, B4, D2; core.md #1):

* ``--tray`` start with unfinished tasks: the queue is NOT paused, a tray balloon says so, restored specs
  use the current out_dir / proxy
* visible start: queue paused, hint sticky until 继续队列
* closing while a task runs saves it as QUEUED + "上次未完成，已重新排队"
* a download dir on a missing drive: 打开下载目录 / double-click / 开始下载 show a notice and offer the
  settings dialog instead of raising
* invalid settings.json values are reported once and the corrected file is saved
* 重试失败 refreshes out_dir / proxy / cookies

Qt runs inside the pytest process (tests/qt_helpers.py); every test gets its own %APPDATA% via
``fresh_appdata`` and a download dir via ``og_tmp``, so nothing leaks.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.scheduler import CANCELED, FAILED, QUEUED, RUNNING, TaskState
from cozone.core.settings import Settings, scheduler_state_file, tasks_file
from cozone.gui import main_window as mw
from cozone.gui import task_archive as ta        # archive_split reads MAX_SAVED_TASKS here
from cozone.gui.main_window import MainWindow
from cozone.gui.mw_tray import TRAY_START_HINT
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)
REAL_TRAY_MESSAGE = MainWindow._tray_message                 # (the tray_stub fixture replaces it in every test)

OLD_ROOT = "E:\\old_root"
IG = "https://www.instagram.com/nasa/"
TT = "https://www.tiktok.com/@scout2015"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def tray_stub(monkeypatch, fresh_appdata):
    """Tray always 'available'; balloons are recorded instead of shown."""
    shown: list = []
    monkeypatch.setattr(MainWindow, "_tray_available", staticmethod(lambda: True))
    monkeypatch.setattr(MainWindow, "_tray_message",
                        lambda self, title, text, force=False: shown.append((title, text)))
    yield shown
    QApplication.instance().setQuitOnLastWindowClosed(True)


@pytest.fixture
def make_window(og_tmp):
    """Build MainWindows for one test; the fixture shuts them down afterwards."""
    made: list[MainWindow] = []

    def settings(**kw) -> Settings:
        s = Settings.load()
        s.out_dir = str(og_tmp / "dl")
        s.restore_tasks = True
        s.check_updates = False
        s.max_tasks = 0                      # nothing may actually start in these tests
        s.load_errors = []
        for k, v in kw.items():
            setattr(s, k, v)
        return s

    def make(s: Settings | None = None, **kw) -> MainWindow:
        w = MainWindow(s or settings(), **kw)
        made.append(w)
        return w

    make.settings = settings
    yield make
    for w in made:
        w._shutdown()
        w.hide()
        w.deleteLater()
    qt_helpers.flush_deferred_deletes()


def _write_tasks(*states: TaskState) -> None:
    tasks_file().write_text(json.dumps([st.to_dict() for st in states], ensure_ascii=False), "utf-8")


def _two_unfinished() -> None:
    a = TaskState(TaskSpec(url=IG, platform="instagram", kind="profile", out_dir=OLD_ROOT, proxy="http://old:1"),
                  status=QUEUED)
    b = TaskState(TaskSpec(url=TT, platform="tiktok", kind="profile", out_dir=OLD_ROOT), status=RUNNING, ok=3)
    _write_tasks(a, b)


def missing_drive() -> str:
    if os.name != "nt":
        pytest.skip("drive letters are a Windows thing")
    for letter in "QRSTUVWXYZ":
        if not os.path.exists(f"{letter}:\\"):
            return f"{letter}:\\"
    pytest.skip("every drive letter Q-Z exists on this machine")


# ====================================================================== --tray restore (C1)
def test_tray_start_restores_without_pausing(tray_stub, make_window):
    _two_unfinished()
    s = make_window.settings()
    w = make_window(s, start_in_tray=True)
    assert w.unattended and w.start_hidden
    assert not w.sched.paused, "--tray must not park the restored tasks in a paused queue"
    assert w.pause_act.text() == "暂停队列"
    assert tray_stub == [], "the restore balloon waits for show_initial() (one balloon, not two)"
    w.show_initial()
    assert tray_stub == [("COZONE", mw.RESTORE_TRAY_HINT.format(n=2) + "\n" + TRAY_START_HINT)], tray_stub
    assert w.statusBar().currentMessage() == ""
    tasks = {t.spec.url: t for t in w.sched.tasks.values()}
    assert len(tasks) == 2 and all(t.status == QUEUED for t in tasks.values())
    assert tasks[TT].message == S.INTERRUPTED_NOTE and tasks[TT].ok == 0 and tasks[TT].interrupted  # soak F1/F2
    # the saved out_dir / proxy are replaced by the current settings (C5)
    for t in tasks.values():
        assert t.spec.out_dir == s.out_dir and t.spec.proxy == s.effective_proxy(), (t.spec.out_dir, t.spec.proxy)


def test_visible_start_pauses_with_sticky_hint(tray_stub, make_window):
    _two_unfinished()
    w = make_window()
    assert not w.unattended and w.sched.paused
    assert w.statusBar().currentMessage() == mw.RESTORE_HINT.format(n=2)
    assert w.pause_act.text() == "继续队列"
    assert not any("已恢复" in text for _, text in tray_stub)
    w._toggle_pause()                                   # 继续队列 clears the hint
    assert not w.sched.paused and w.statusBar().currentMessage() == "" and w._restore_hint == ""


def test_start_after_a_takeover_continues_the_old_instance_tasks(tray_stub, make_window):
    """A visible start that took over a running OmniGrab (upgrade): the takeover question promised 「它正在下载的任务会
    重新排队，由当前版本继续」, so the restored tasks are not parked in a paused queue (hiding the window to the tray
    must not stall the downloads and the automatic updates)."""
    _two_unfinished()
    w = make_window(resume_restored=True)
    assert not w.unattended and not w.sched.paused and w.pause_act.text() == "暂停队列"
    assert w.statusBar().currentMessage() == mw.RESTORE_TAKEOVER_HINT.format(n=2)
    # v0.12: neutral -- the other instance may be the same version (or a newer one)
    assert mw.RESTORE_TAKEOVER_HINT.format(n=2) == "已接管另一个 COZONE 的 2 个未完成任务"
    assert w._restore_hint == "" and not any("已恢复" in text for _, text in tray_stub)
    from cozone.gui import app as gui_app

    assert "由当前版本继续" in gui_app.takeover_text({"answered": False}, "0.11.0", "C:\\new")


def test_the_real_desktop_checklist_quotes_the_takeover_text_shown_now():
    """(final review upgrade-4 / ux-7) docs/真机核对清单.md §3 asks the user to look for the takeover text: it must be
    the one this version shows (it quoted v0.11's 「已接管旧版本的 N 个未完成任务并继续下载」)."""
    checklist = (Path(__file__).resolve().parents[1] / "docs" / "真机核对清单.md").read_text("utf-8")
    assert mw.RESTORE_TAKEOVER_HINT.format(n="N") in checklist and "已接管旧版本" not in checklist
    # (ux-2 / ux-3) no step that points the subscriptions at an empty download directory and lets them run
    assert "下载目录下的一个平台文件夹" not in checklist and "托盘「立即更新全部订阅」加几个订阅任务" not in checklist


def test_tray_restore_names_a_platform_held_for_verification(tray_stub, make_window):
    from cozone.core import login_guard
    from cozone.core.settings import login_cookie_file

    f = login_cookie_file("tiktok")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("# Netscape HTTP Cookie File\n.tiktok.com\tTRUE\t/\tTRUE\t0\tsessionid\tdummy\n", "utf-8")
    login_guard.hold("tiktok", "滑块", TT)
    try:
        _two_unfinished()
        w = make_window(start_in_tray=True)
        w.show_initial()
        text = mw.RESTORE_TRAY_HINT.format(n=2) + mw.RESTORE_HELD.format(platforms="TikTok")
        assert ("COZONE", text + "\n" + TRAY_START_HINT) in tray_stub, tray_stub
    finally:
        login_guard.release("tiktok")


def _hold_tiktok():
    from cozone.core import login_guard
    from cozone.core.settings import login_cookie_file

    f = login_cookie_file("tiktok")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("# Netscape HTTP Cookie File\n.tiktok.com\tTRUE\t/\tTRUE\t0\tsessionid\tdummy\n", "utf-8")
    login_guard.hold("tiktok", "滑块", TT)


def test_tray_restore_balloon_keeps_its_verify_route_through_show_initial(tray_stub, make_window, monkeypatch):
    """scheduler-2, through the real ``_tray_message``: show_initial()'s own 「已在后台启动」 balloon used to replace
    the restore balloon right away and drop what a click on it does (处理验证 for the held platform)."""
    from cozone.core import login_guard

    shown: list = []

    def balloon(self, title, text, force=False):
        shown.append((title, text))
        REAL_TRAY_MESSAGE(self, title, text, force)
    monkeypatch.setattr(MainWindow, "_tray_message", balloon)
    _hold_tiktok()
    try:
        _two_unfinished()
        w = make_window(start_in_tray=True)
        w.show_initial()
        assert len(shown) == 1, shown
        assert "TikTok 需要人工验证" in shown[0][1] and "已在后台启动" in shown[0][1]
        assert w._tray_route == "verify:tiktok"
        calls: list = []
        monkeypatch.setattr(w, "_verify_from_notice", lambda p: calls.append(p))
        w._balloon_clicked()
        assert calls == ["tiktok"] and w._tray_route is None
    finally:
        login_guard.release("tiktok")


def test_unattended_start_without_a_tray_says_it_in_the_notice_bar(tray_stub, make_window, monkeypatch):
    from cozone.core import login_guard

    monkeypatch.setattr(MainWindow, "_tray_available", staticmethod(lambda: False))
    _hold_tiktok()
    try:
        _two_unfinished()
        w = make_window(start_in_tray=True)
        assert w.unattended and not w.start_hidden and not w.sched.paused
        assert w.notices.current.startswith(mw.RESTORE_TRAY_HINT.format(n=2)) and "TikTok" in w.notices.current
        assert w.notices.action_labels == ["处理验证"] and tray_stub == []
    finally:
        login_guard.release("tiktok")


def test_takeover_keeps_the_old_instances_cooldown_throttle_and_paused_queue(tray_stub, make_window):
    """scheduler-1: the old instance's scheduler_state.json (written at its exit, seconds ago)."""
    _two_unfinished()
    now = time.time()
    scheduler_state_file().write_text(json.dumps({
        "saved": now - 3, "paused": True, "cooldown_until": {"instagram": now + 120},
        "throttle": {"instagram": 1}, "throttle_raised": {"instagram": now - 10}}), "utf-8")
    w = make_window(resume_restored=True)
    assert w.sched.paused and w.statusBar().currentMessage() == mw.RESTORE_HINT.format(n=2)
    assert w.sched.cooldown_until["instagram"] > now + 100 and w.sched.throttle == {"instagram": 1}
    # read once: v0.16 writes the file again at once with this instance's own state (saved now), so the cooldown it
    # took over survives a crash of this run too - the old instance's file is gone
    d = json.loads(scheduler_state_file().read_text("utf-8"))
    assert d["saved"] > now - 1, "read once"
    assert d["cooldown_until"]["instagram"] > now + 100 and d["throttle"] == {"instagram": 1}
    # its own exit writes the file again for the next start
    w._save_waits()
    d = json.loads(scheduler_state_file().read_text("utf-8"))
    assert d["paused"] is True and d["cooldown_until"]["instagram"] > now + 100 and d["throttle"] == {"instagram": 1}


def test_takeover_of_an_instance_that_saved_no_waits_cools_rate_limited_platforms_down(tray_stub, make_window):
    """An old version (v0.10) saves no scheduler state: a platform its queued tasks were waiting out a rate limit for
    gets one cooldown before anything of it starts again (not right after a 412 / 429); the queue keeps going."""
    a = TaskState(TaskSpec(url=IG, platform="instagram", kind="profile", out_dir=OLD_ROOT), status=QUEUED,
                  message="平台限流，120 秒后自动重试（1/3）：HTTP 429")
    b = TaskState(TaskSpec(url=TT, platform="tiktok", kind="profile", out_dir=OLD_ROOT), status=RUNNING, ok=3)
    _write_tasks(a, b)
    w = make_window(resume_restored=True)
    assert not w.sched.paused
    assert w.sched.cooldown_until.get("instagram", 0) > time.time() + 60 and "tiktok" not in w.sched.cooldown_until
    # a normal visible start does not guess: the queue is paused anyway
    _write_tasks(a, b)
    w2 = make_window()
    assert w2.sched.paused and "instagram" not in w2.sched.cooldown_until


def test_takeover_of_a_v010_instance_ignores_an_older_scheduler_state(tray_stub, make_window):
    """review: v0.10 neither reads nor removes scheduler_state.json.  One an earlier v0.11 run left before v0.10 ran
    (and wrote this tasks.json at its exit) is not the state of the instance just taken over: it used to suppress the
    one cooldown of its rate-limited platforms and to park the queue as that earlier run's 暂停队列 had."""
    now = time.time()
    scheduler_state_file().write_text(json.dumps({
        "saved": now - 300, "paused": True, "cooldown_until": {}, "throttle": {}, "throttle_raised": {}}), "utf-8")
    a = TaskState(TaskSpec(url=IG, platform="instagram", kind="profile", out_dir=OLD_ROOT), status=QUEUED,
                  message="平台限流，120 秒后自动重试（1/3）：HTTP 429")
    b = TaskState(TaskSpec(url=TT, platform="tiktok", kind="profile", out_dir=OLD_ROOT), status=RUNNING, ok=3)
    _write_tasks(a, b)                                  # v0.10, at its exit (after that state file)
    w = make_window(resume_restored=True)
    assert not w.sched.paused and w.statusBar().currentMessage() == mw.RESTORE_TAKEOVER_HINT.format(n=2)
    assert w.sched.cooldown_until.get("instagram", 0) > time.time() + 60 and "tiktok" not in w.sched.cooldown_until


def test_restore_without_unfinished_tasks_does_not_pause(tray_stub, make_window):
    done = TaskState(TaskSpec(url=IG, platform="instagram", kind="profile", out_dir=OLD_ROOT), status=S.DONE, ok=5)
    _write_tasks(done)
    w = make_window()
    assert not w.sched.paused and w.statusBar().currentMessage() == ""
    st = next(iter(w.sched.tasks.values()))
    assert st.status == S.DONE and st.spec.out_dir == OLD_ROOT, "finished tasks keep their history"
    assert st.id in w._sub_skip


def test_corrupt_tasks_json_is_set_aside(tray_stub, make_window):
    tasks_file().write_text("[{broken", "utf-8")
    w = make_window()
    assert len(w.sched.tasks) == 0 and not tasks_file().exists()
    assert tasks_file().with_suffix(".json.bad").exists()
    assert "tasks.json.bad" in w.statusBar().currentMessage()


# ====================================================================== shutdown -> QUEUED (core #1)
def test_shutdown_saves_running_task_as_queued(tray_stub, make_window, fresh_appdata):
    w = make_window()
    w._set_paused(True)
    w.input.setPlainText(IG + "\n" + TT)
    w._add_tasks()
    QApplication.processEvents()
    a, b = list(w.sched.tasks.values())
    with w.sched._lock:
        a.status, a.ok = RUNNING, 2                 # as if a worker were busy (no process: nothing to kill)
        b.status = S.DONE
    w._shutdown()
    data = {d["spec"]["url"]: d for d in json.loads(tasks_file().read_text("utf-8"))}
    assert data[IG]["status"] == QUEUED and data[IG]["message"] == S.INTERRUPTED_NOTE
    assert data[IG]["ok"] == 0 and data[IG]["interrupted"] is True          # soak F1/F2
    assert data[TT]["status"] == S.DONE
    assert not list(Path(fresh_appdata).glob("*.tmp"))
    # ... and the next start re-queues exactly that task
    w2 = make_window()
    t = {t.spec.url: t for t in w2.sched.tasks.values()}
    assert t[IG].status == QUEUED and t[IG].message == S.INTERRUPTED_NOTE and t[TT].status == S.DONE
    assert w2.sched.paused


def test_save_cap_keeps_unfinished_tasks(tray_stub, make_window, monkeypatch):
    monkeypatch.setattr(ta, "MAX_SAVED_TASKS", 3)
    w = make_window(make_window.settings(restore_tasks=False))
    w._set_paused(True)
    first = w.sched.add(TaskSpec(url=IG, platform="instagram", kind="profile", out_dir=w.s.out_dir))
    for i in range(4):
        st = w.sched.add(TaskSpec(url=f"https://x.com/u/status/{i}", platform="x", kind="single", out_dir=w.s.out_dir))
        st.status = S.DONE
    w._save_tasks(force=True)
    saved = json.loads(tasks_file().read_text("utf-8"))
    assert len(saved) == 3 and saved[0]["spec"]["id"] == first.id and saved[0]["status"] == QUEUED
    assert [d["spec"]["url"] for d in saved[1:]] == ["https://x.com/u/status/2", "https://x.com/u/status/3"]


# ====================================================================== missing download root (B1 / B2)
def test_missing_download_root_shows_notice_instead_of_raising(tray_stub, make_window, monkeypatch, og_tmp):
    root = missing_drive()
    w = make_window(make_window.settings(restore_tasks=False, out_dir=root + "OmniGrab"))
    w._set_paused(True)
    opened: list = []
    monkeypatch.setattr(w, "_open_settings", lambda: opened.append(1))
    monkeypatch.setattr(mw.QDesktopServices, "openUrl", lambda url: opened.append(("url", url)))
    w._open_out_dir()                                   # used to raise FileNotFoundError [WinError 3]
    assert w.statusBar().currentMessage() == mw.OUT_DIR_MISSING.format(path=w.s.out_dir)
    assert opened == [1], "the settings dialog is offered (question box answered Yes)"
    w._open_task_folder(None)
    assert opened == [1, 1]
    st = TaskState(TaskSpec(url=IG, platform="instagram", kind="profile", out_dir=w.s.out_dir), status=FAILED)
    w._open_task_folder(st)
    assert opened == [1, 1, 1]
    # v0.19 accepts the intent, then the existing background gate waits for the missing root.
    from cozone.gui import mw_input
    monkeypatch.setattr(mw_input, "root_available", lambda *_a: pytest.fail("admission probed the root on GUI"))
    monkeypatch.setattr(S, "root_available", lambda *_a: False)
    w.input.setPlainText(IG)
    w._add_tasks()
    assert len(w.sched.tasks) == 1 and opened == [1, 1, 1]
    task = next(iter(w.sched.tasks.values()))
    assert w._experience_receipt.items[0].status == "added" and not w.input.toPlainText()
    w._set_paused(False)
    until = time.monotonic() + 5
    while time.monotonic() < until:
        QApplication.processEvents()
        if task.local_wait == "root" and "等待保存位置" in w.input_experience.waits.text():
            break
        time.sleep(.015)
    assert task.local_wait == "root" and "等待保存位置" in w.input_experience.waits.text()
    assert task.status == QUEUED and task.proc is None
    # an existing dir opens normally
    w.s.out_dir = str(og_tmp / "dl2")
    w._open_out_dir()
    assert opened[-1][0] == "url" and os.path.isdir(w.s.out_dir)


# ====================================================================== settings errors reported once (D2)
def test_invalid_settings_are_reported_once_and_corrected(tray_stub, make_window):
    s = make_window.settings(restore_tasks=False)
    s.load_errors = ["max_tasks = 'six'（已恢复默认 6）"]
    w = make_window(s)
    w._set_paused(True)
    for _ in range(5):
        QApplication.processEvents()
        time.sleep(0.02)
    assert w.statusBar().currentMessage().startswith("设置文件有误：以下设置无效，已恢复默认：max_tasks") \
        or "max_tasks = 'six'" in w.statusBar().currentMessage(), w.statusBar().currentMessage()
    assert any(title == "设置文件有误" and "max_tasks = 'six'" in text for title, text in tray_stub), tray_stub
    assert s.load_errors == []
    assert Settings.load().load_errors == [], "the corrected settings were saved"
    w._report_settings_errors()                         # a second report does nothing
    assert sum(1 for t, _ in tray_stub if t == "设置文件有误") == 1


# ====================================================================== retry refreshes the spec (C5)
def test_retry_refreshes_out_dir_proxy_and_cookies(tray_stub, make_window, og_tmp):
    w = make_window(make_window.settings(restore_tasks=False))
    w._set_paused(True)
    w.input.setPlainText(IG + "\n" + TT)
    w._add_tasks()
    QApplication.processEvents()
    a, b = list(w.sched.tasks.values())
    assert a.spec.out_dir == w.s.out_dir
    a.status = b.status = FAILED
    w.s.out_dir = str(og_tmp / "moved")
    w.s.proxy = "http://127.0.0.1:1"
    w._retry_failed()                                   # toolbar 重试失败
    assert a.status == QUEUED and a.spec.out_dir == w.s.out_dir and a.spec.proxy == "http://127.0.0.1:1"
    b.status = CANCELED
    w.s.proxy = "http://127.0.0.1:2"
    w.sched.retry(b.id)                                 # context-menu 重试 goes through the scheduler hook
    assert b.spec.out_dir == w.s.out_dir and b.spec.proxy == "http://127.0.0.1:2"
