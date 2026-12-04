"""Independent lifecycle acceptance: real process leases, hooks, locks, native session query and exit UI."""
from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from cozone.gui import app as A
from tests import qt_helpers
from tests.tools.fault_inject import hold_open
from test_v018_e2e import world as e2e_world  # noqa: F401 - real Qt/scheduler harness fixture


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def world(request):
    return request.getfixturevalue("e2e_world")


def test_real_owner_death_releases_lease_but_closed_pipe_does_not(og_tmp, child_env):
    name = "og-v018-independent-" + uuid.uuid4().hex
    ready = og_tmp / "lease-ready"
    script = ("import sys,time; from pathlib import Path; from cozone.gui.app import _InstanceLease; "
              "lease=_InstanceLease(sys.argv[1]); assert lease.acquire(); Path(sys.argv[2]).touch(); time.sleep(20)")
    child = subprocess.Popen([sys.executable, "-X", "utf8", "-c", script, name, str(ready)],
                             env=child_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    guard = A.SingleInstance(name)
    try:
        deadline = time.monotonic() + 8
        while not ready.exists() and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(.02)
        assert ready.exists() and child.poll() is None
        assert not guard.acquire(timeout_ms=50), "no pipe is not permission to become a second owner"
        child.terminate()
        child.communicate(timeout=8)
        assert guard.acquire(timeout_ms=50), "OS lease must release after actual owner process death"
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=8)
        guard.release()


def test_concurrent_real_thread_exceptions_are_bounded_and_keep_distinct_causes(fresh_appdata, monkeypatch, caplog):
    now = [100.0]
    monkeypatch.setattr(A, "_hook_clock", lambda: now[0])
    bridge = A.install_exception_hooks()
    received = []
    bridge.error.connect(lambda *args: received.append(args))
    def broken():
        raise RuntimeError("independent thread fixture")
    try:
        with caplog.at_level(logging.CRITICAL, logger="cozone"):
            threads = [threading.Thread(target=broken) for _ in range(24)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(2)
                assert not thread.is_alive()
            QApplication.processEvents()
            now[0] += 61
            thread = threading.Thread(target=broken)
            thread.start()
            thread.join(2)
            QApplication.processEvents()
        messages = [record.getMessage() for record in caplog.records if record.name == "cozone"]
        assert sum("Traceback" in message for message in messages) == 1
        assert sum("重复 24 次" in message for message in messages) == 1
        assert len(received) == 1
        try:
            raise ValueError("a different independent cause")
        except ValueError:
            sys.excepthook(*sys.exc_info())
        QApplication.processEvents()
        assert len(received) == 2
    finally:
        A.remove_exception_hooks()


@pytest.mark.skipif(sys.platform != "win32", reason="real Windows exclusive file handle")
def test_locked_previous_crash_rotation_preserves_evidence_and_later_recovers(fresh_appdata):
    logs = fresh_appdata / "logs"
    logs.mkdir(exist_ok=True)
    crash, old = logs / "crash.log", logs / "crash.log.1"
    crash.write_bytes(b"independent crash evidence\n" * 12000)
    old.write_bytes(b"previous evidence")
    try:
        with hold_open(old, share_read=False, share_write=False):
            assert A.install_exception_hooks() is not None
            assert A._hooks.get("crash_file") is not None
            A.remove_exception_hooks()
        preserved = crash.read_bytes()
        assert old.read_bytes() == b"previous evidence"
        A.install_exception_hooks()
        assert old.read_bytes() == preserved and crash.stat().st_size < 1024
    finally:
        A.remove_exception_hooks()


def test_bt_exit_saving_text_never_becomes_unread_history(world, monkeypatch):
    from cozone.gui import mw_tray
    from cozone.gui.notice_bar import NoticeBar

    window = world.start()
    window.notices.mark_read()
    monkeypatch.setattr(window.sched, "stop_long", lambda why: None)
    monkeypatch.setattr(window.sched, "long_alive", lambda: 1)
    monkeypatch.setattr(mw_tray, "EXIT_WAIT_S", .02)
    assert window._save_long_tasks() >= .02
    assert window.status_label.text() == mw_tray.EXIT_SAVING_TEXT
    window.notices.flush()
    reopened = NoticeBar()
    try:
        reopened.attach_store()
        assert reopened.unread() == 0
        assert not any(mw_tray.EXIT_SAVING_TEXT in line for line in reopened.all_lines())
    finally:
        reopened.deleteLater()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native session query")
def test_hidden_real_run_gui_session_query_persists_queue_and_cooldown(og_tmp, child_env):
    env = child_env(og_tmp / "session-profile")
    env["QT_QPA_PLATFORM"] = "windows"
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    result_file = og_tmp / "session-result.json"
    script = r'''
import ctypes, json, sys, time, traceback
from pathlib import Path
from ctypes import wintypes
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QSystemTrayIcon
from cozone import __version__
from cozone.core.settings import Settings, tasks_file, scheduler_state_file
from cozone.core.models import TaskSpec
from cozone.gui import app as A
from cozone.gui.studio.window import StudioWindow
from tests import site_server as SS
from tests.qt_helpers import end_process
settings=Settings()
settings.out_dir=str(Path(sys.argv[1]).parent/'downloads')
Path(settings.out_dir).mkdir()
settings.max_tasks=0
settings.health_probe=False
settings.check_updates=False
settings.last_seen_version=__version__
settings.save()
QSystemTrayIcon.isSystemTrayAvailable=staticmethod(lambda:True)
QSystemTrayIcon.show=lambda self:None
QSystemTrayIcon.isVisible=lambda self:True
original=StudioWindow.show_initial
def show(self):
    def failed(kind, value, tb):
        traceback.print_exception(kind, value, tb)
        self.shutdown()
        QApplication.instance().exit(1)
    sys.excepthook=failed
    self.setAttribute(Qt.WA_DontShowOnScreen)
    self.sched.set_paused(True)
    task=self.sched.add(TaskSpec(url='https://www.instagram.com/session_fixture/',platform='instagram',kind='profile',out_dir=self.s.out_dir))
    self.sched.cooldown_until['instagram']=time.time()+600
    original(self)
    def query():
        assert self.testAttribute(Qt.WA_WState_Created), 'hidden Studio has no native session window'
        user32=ctypes.WinDLL('user32',use_last_error=True)
        user32.SendMessageTimeoutW.argtypes=(wintypes.HWND,wintypes.UINT,wintypes.WPARAM,wintypes.LPARAM,wintypes.UINT,wintypes.UINT,ctypes.POINTER(ctypes.c_size_t))
        user32.SendMessageTimeoutW.restype=ctypes.c_ssize_t
        answer=ctypes.c_size_t()
        assert user32.SendMessageTimeoutW(int(self.winId()),0x11,0,0,2,2000,ctypes.byref(answer))
        QApplication.processEvents()
        saved=json.loads(tasks_file().read_text('utf-8'))
        waits=json.loads(scheduler_state_file().read_text('utf-8'))
        assert any(row['spec']['id']==task.id for row in saved)
        assert waits['cooldown_until']['instagram']>time.time()+500
        assert not self.isVisible()
        Path(sys.argv[1]).write_text(json.dumps({'saved':len(saved),'native':self.testAttribute(Qt.WA_WState_Created),'hidden':not self.isVisible()}))
        self.shutdown()
        QApplication.instance().quit()
    QTimer.singleShot(0,self,query)
StudioWindow.show_initial=show
with SS.local_only():
    code=A.run_gui(start_in_tray=True)
sys.stdout.flush()
sys.stderr.flush()
end_process(code)
'''
    result = subprocess.run([sys.executable, "-X", "utf8", "-c", script, str(result_file)],
                            env=env, capture_output=True, timeout=30)
    assert result.returncode == 0, (result.stdout, result.stderr)
    evidence = json.loads(result_file.read_text("utf-8"))
    assert evidence == {"saved": 1, "native": True, "hidden": True}
