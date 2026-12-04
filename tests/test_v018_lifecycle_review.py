"""Independent reproductions for startup races, error storms and crash evidence."""
from __future__ import annotations

import json
import logging
import subprocess
import sys
import time
import uuid
import zipfile
from pathlib import Path

import pytest

from tests import qt_helpers


@pytest.fixture
def qapp(request):
    return qt_helpers.qapp(request)


def test_a_closed_pipe_does_not_release_live_instance_ownership(qapp):
    from cozone.gui.app import SingleInstance

    name = "og-v018-lease-" + uuid.uuid4().hex
    owner, later = SingleInstance(name), SingleInstance(name)
    try:
        assert owner.acquire()
        owner.server.close()  # a live process winding down, or pipe not yet listening
        assert not later.acquire(), "a live owner must exclude another writer even without a listening pipe"
        owner.release()
        assert later.acquire()
    finally:
        owner.release()
        later.release()


RACE_CHILD = r'''
import json, sys, time
from pathlib import Path
from PySide6.QtWidgets import QApplication
from cozone.gui.app import SingleInstance
from tests.qt_helpers import end_process
root, index, name = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
app = QApplication([])
guard = SingleInstance(name)
(root / (index + '.ready')).touch()
deadline = time.monotonic() + 25
while not (root / 'go').exists() and time.monotonic() < deadline:
    time.sleep(.005)
won = guard.acquire(timeout_ms=100)
(root / (index + '.result')).write_text(json.dumps(won))
while not (root / 'done').exists() and time.monotonic() < deadline:
    app.processEvents()
    time.sleep(.005)
guard.release()
end_process(0)
'''


@pytest.mark.parametrize("trial", range(2))
def test_simultaneous_process_starts_have_exactly_one_owner(og_tmp, child_env, trial):
    root = og_tmp / str(trial)
    root.mkdir()
    name = "og-v018-race-" + uuid.uuid4().hex
    env = child_env(root / "profile")
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    children = [subprocess.Popen([sys.executable, "-X", "utf8", "-c", RACE_CHILD, str(root), str(i), name],
                                 env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for i in range(4)]
    try:
        deadline = time.monotonic() + 20
        while len(list(root.glob("*.ready"))) != 4 and time.monotonic() < deadline:
            time.sleep(.02)
        assert len(list(root.glob("*.ready"))) == 4
        (root / "go").touch()
        while len(list(root.glob("*.result"))) != 4 and time.monotonic() < deadline:
            time.sleep(.02)
        results = [json.loads(p.read_text()) for p in root.glob("*.result")]
        assert len(results) == 4 and results.count(True) == 1, results
    finally:
        (root / "done").touch()
        for child in children:
            try:
                out, err = child.communicate(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                out, err = child.communicate()
            assert child.returncode == 0, (out, err)


def test_pipe_listen_failure_never_grants_ownership(qapp, monkeypatch):
    from PySide6.QtNetwork import QLocalServer

    from cozone.gui import app as A

    name = "og-v018-listen-" + uuid.uuid4().hex

    class BrokenServer(QLocalServer):
        def listen(self, name):
            return False

    with monkeypatch.context() as patch:
        patch.setattr(A, "QLocalServer", BrokenServer)
        guard = A.SingleInstance(name)
        assert guard.acquire() is False and guard.server is None
    later = A.SingleInstance(name)
    try:
        assert later.acquire(), "a failed listen must relinquish the lease"
    finally:
        later.release()


@pytest.mark.parametrize(("status", "code"), [("none", 1), ("busy", 2), ("delivered", 0)])
def test_quit_distinguishes_absence_from_failed_delivery(qapp, monkeypatch, status, code):
    from cozone.gui import app as A

    monkeypatch.setattr(A.SingleInstance, "send_status", lambda *args: status)
    assert A.request_quit() == code


def test_exception_storm_logs_one_traceback_and_periodic_summary(qapp, fresh_appdata, monkeypatch, caplog):
    from cozone.gui import app as A

    now = [100.0]
    monkeypatch.setattr(A, "_hook_clock", lambda: now[0])
    bridge = A.install_exception_hooks()
    notices = []
    bridge.error.connect(lambda *args: notices.append(args))
    try:
        with caplog.at_level(logging.CRITICAL, logger="cozone"):
            for i in range(101):
                if i == 100:
                    now[0] += 61
                try:
                    raise RuntimeError("repeated slot error")
                except RuntimeError:
                    sys.excepthook(*sys.exc_info())
        messages = [r.getMessage() for r in caplog.records if r.name == "cozone"]
        assert sum("Traceback" in m for m in messages) == 1, messages
        assert len(messages) == 2 and "重复 100 次" in messages[-1]
        assert len(notices) == 1
    finally:
        A.remove_exception_hooks()


def test_native_crash_logs_and_rotation_enter_scrubbed_diagnostics(fresh_appdata):
    from cozone.core import diagnostics as D

    logs = fresh_appdata / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    home = str(Path.home())
    for suffix in ("", ".1"):
        (logs / ("crash.log" + suffix)).write_text(f"Fatal Python error\n{home}/secret/project.py\n", "utf-8")
    bundle = D.build_bundle(fresh_appdata / "diag", app_dir=fresh_appdata, settings_dict={})
    with zipfile.ZipFile(bundle) as z:
        for name in ("logs/crash.log", "logs/crash.log.1"):
            body = z.read(name).decode("utf-8")
            assert "Fatal Python error" in body and home not in body


def test_large_crash_history_rotates_before_opening_live_handler(qapp, fresh_appdata):
    from cozone.gui import app as A

    logs = fresh_appdata / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    previous = "old crash evidence\n" * 16000
    (logs / "crash.log").write_text(previous, "utf-8")
    try:
        A.install_exception_hooks()
        assert (logs / "crash.log.1").read_text("utf-8") == previous
        assert (logs / "crash.log").stat().st_size < 1024
    finally:
        A.remove_exception_hooks()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native session messages")
def test_tray_only_start_receives_native_session_end_query(og_tmp, child_env):
    env = child_env(og_tmp / "profile")
    env["QT_QPA_PLATFORM"] = "windows"
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    script = r'''
import ctypes
from ctypes import wintypes
from types import SimpleNamespace
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMainWindow
from cozone.gui.mw_tray import TrayMixin
from tests.qt_helpers import end_process
app = QApplication([])
seen = []
app.commitDataRequest.connect(lambda manager: seen.append(True))
class Window(TrayMixin, QMainWindow):
    start_hidden = True
    _pending_restore = None
    def _tray_message(self, *args):
        pass
w = Window()
w.s = SimpleNamespace(tray_notify=False)
w.tray = SimpleNamespace(isVisible=lambda: True)
w.setAttribute(Qt.WA_DontShowOnScreen)
assert not w.testAttribute(Qt.WA_WState_Created)
w.show_initial()
assert not w.isVisible() and w.testAttribute(Qt.WA_WState_Created)
user32 = ctypes.WinDLL('user32', use_last_error=True)
user32.SendMessageTimeoutW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                                      wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t))
user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
result = ctypes.c_size_t()
assert user32.SendMessageTimeoutW(int(w.winId()), 0x11, 0, 0, 2, 2000, ctypes.byref(result))
app.processEvents()
assert seen == [True], seen
end_process(0)
'''
    result = subprocess.run([sys.executable, "-X", "utf8", "-c", script], env=env, capture_output=True, timeout=20)
    assert result.returncode == 0, (result.stdout, result.stderr)


@pytest.mark.parametrize("code", [0, 7])
def test_gui_harness_hard_exit_preserves_failure_code_without_native_crash(og_tmp, child_env, code):
    env = child_env(og_tmp / "profile")
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    script = ("from PySide6.QtWidgets import QApplication, QWidget; "
              "from tests.qt_helpers import end_process; app=QApplication([]); w=QWidget(); "
              f"end_process({code})")
    result = subprocess.run([sys.executable, "-X", "utf8", "-c", script], env=env, capture_output=True, timeout=20)
    assert result.returncode == code and b"fatal" not in result.stderr.lower(), result.stderr
