"""v0.16 G4: two behaviours proved in child processes (a crash or a second instance cannot be seen from inside).

* 内核更新: Esc while the version check runs, and Esc while an update is applied, never end the program (exit code
  0; 6c76890 ended with 0xC0000409 - the dialog was deleted with its thread running).  Offline fakes of
  ``updater.check`` / ``apply_updates``: no request is made.
* Single instance (pack-v1): the running instance's GUI thread is blocked for 20 s and the new one is told 「是」:
  it takes over only once the old process has exited - at no time do two instances listen; one that never quits is
  never taken over.
"""
from __future__ import annotations

import subprocess
import sys
import threading
import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.gui import app as appmod
from tests import qt_helpers

UPDATE_CHILD = r'''
import os, sys, threading, time
from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import updater
from cozone.gui import theme, update_dialog as ud

mode = sys.argv[1]
app = QApplication(sys.argv)
theme.bootstrap(app, "dark")
release = threading.Event()
INFO = {"error": None, "gallery_dl": {"current": "1.0", "latest": "2.0", "update_available": True},
        "yt_dlp": {"current": "1.0", "latest": "1.0", "update_available": False}}


def slow_check():
    release.wait(20)                      # (stands for the network: nothing is requested)
    return {k: dict(v) if isinstance(v, dict) else v for k, v in INFO.items()}


def slow_apply(progress, info):
    for i in range(25):
        progress(i * 4, "下载 gallery_dl-2.0.whl  1.0/3.0 MB")
        time.sleep(0.1)
    return {"gallery_dl": {"status": "failed"}, "error": "测试：没有真的安装"}


updater.check = slow_check
updater.apply_updates = slow_apply
updater.refresh_cached = lambda info: info
ud.QMessageBox.warning = lambda *a, **k: None
ud.QMessageBox.information = lambda *a, **k: None
owner = QWidget()
events = []
box = {}


def esc(tag):
    dlg = box["dlg"]
    QTest.keyClick(dlg, Qt.Key_Escape)
    events.append((tag, dlg.isVisible()))
    print(tag, "visible" if dlg.isVisible() else "closed", flush=True)


def open_window():
    # (as mw_dialogs._open_update_dialog, inside the running event loop: the window is deleted right after)
    dlg = box["dlg"] = ud.UpdateDialog(owner)
    if mode == "check":
        QTimer.singleShot(400, lambda: esc("ESC_CHECKING"))
    else:
        release.set()                     # the check answers at once: 更新全部 is offered

        def start():
            dlg.btn_update.click()
            QTimer.singleShot(500, lambda: esc("ESC_APPLYING"))
            QTimer.singleShot(4500, lambda: esc("ESC_AFTER"))

        QTimer.singleShot(600, start)
    QTimer.singleShot(15000, lambda: (print("TIMEOUT", flush=True), dlg.done(0)))
    dlg.exec()
    dlg.deleteLater()
    box.pop("dlg")
    QTimer.singleShot(1000, release.set)  # a detached check ends a while after its window was deleted
    QTimer.singleShot(4000, app.quit)


QTimer.singleShot(0, open_window)
app.exec()
print("EVENTS", events, flush=True)
print("OK", flush=True)
'''


@pytest.mark.parametrize("mode", ["check", "apply"])
def test_esc_in_the_update_window_never_ends_the_program(mode, og_tmp, child_env):
    appdata = og_tmp / "appdata"
    appdata.mkdir()
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", UPDATE_CHILD, mode], env=child_env(appdata),
                       capture_output=True, timeout=120)
    out = p.stdout.decode("utf-8", "replace")
    assert p.returncode == 0, f"exit code {p.returncode:#x}\n{out}\n{p.stderr.decode('utf-8', 'replace')}"
    assert "OK" in out and "TIMEOUT" not in out, out
    if mode == "check":
        assert "ESC_CHECKING closed" in out, "Esc during the check closes the window (the check goes on alone)"
    else:
        assert "ESC_APPLYING visible" in out, "Esc while an update is applied keeps the window"
        assert "ESC_AFTER closed" in out


# ====================================================================== single instance (pack-v1)
OLD_CHILD = r'''
import os, sys, time
from PySide6.QtCore import QCoreApplication, QTimer
from cozone.gui import app as appmod

name, block_s, quits = sys.argv[1], float(sys.argv[2]), sys.argv[3] == "quits"
linger = float(sys.argv[4]) if len(sys.argv) > 4 else 0.0       # (runs on that long after its pipe closed)
app = QCoreApplication(sys.argv)
g = appmod.SingleInstance(name, version="0.15.0", location=r"C:\Old\OmniGrab.exe")
if not g.acquire():
    print("NOT_FIRST", flush=True)
    sys.exit(3)


def on_quit():
    print("QUIT", flush=True)
    if quits:
        g.release()
        QTimer.singleShot(int(linger * 1000), app.quit)


g.quit_requested.connect(on_quit)
print("READY", os.getpid(), flush=True)


def block():
    print("BLOCK", flush=True)
    time.sleep(block_s)                    # the GUI thread is stuck (a long synchronous job)
    print("UNBLOCK", flush=True)


QTimer.singleShot(300, block)
QTimer.singleShot(int((block_s + 40) * 1000), app.quit)
app.exec()
print("EXIT", flush=True)
'''


class OldInstance:
    def __init__(self, name: str, env: dict, block_s: float, quits: bool = True, linger: float = 0.0):
        self.lines: list[tuple[float, str]] = []
        self.proc = subprocess.Popen([sys.executable, "-X", "utf8", "-c", OLD_CHILD, name, str(block_s),
                                      "quits" if quits else "stays", str(linger)], env=env, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        threading.Thread(target=self._pump, daemon=True).start()
        assert self.wait_for("BLOCK", 60), self.lines

    def _pump(self) -> None:
        for line in self.proc.stdout:
            self.lines.append((time.monotonic(), line.strip()))

    def wait_for(self, word: str, timeout: float) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if any(x.startswith(word) for _t, x in self.lines):
                return True
            assert self.proc.poll() is None or word in ("EXIT",), f"old instance died: {self.lines}"
            time.sleep(0.05)
        return any(x.startswith(word) for _t, x in self.lines)

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(10)


@pytest.fixture(scope="module")
def qapp(request):
    return qt_helpers.qapp(request)


def test_a_blocked_instance_is_taken_over_only_once_it_exited(qapp, fresh_appdata, child_env):
    name = appmod.instance_name() + "-g4a"
    old = OldInstance(name, child_env(), block_s=20, linger=2.0)     # (its pipe closes 2 s before it exits)
    try:
        new = appmod.SingleInstance(name, version="0.16.0", location=r"C:\New\OmniGrab.exe")
        asked: list = []
        t0 = time.monotonic()
        got = new.claim(lambda p: asked.append(p) or True, wait_ms=90_000)
        took = time.monotonic() - t0
        assert got is True and asked and asked[0]["answered"] is False, (got, asked, old.lines)
        # (it never answered, but Windows named the pipe's owner: listening only once that process has ended; a
        # venv's python.exe is a launcher that ends a moment after it)
        alive = appmod.pid_alive(new.server_pid)
        assert new.server_pid and alive is False, f"two instances: listening while the old one runs {old.lines}"
        assert old.proc.wait(10) is not None
        assert old.wait_for("EXIT", 5) and any(x == "QUIT" for _t, x in old.lines)
        assert took >= 15, f"it waited for the blocked instance ({took:.1f} s)"
        assert new.server is not None and new.server.isListening()
        new.release()
        QApplication.processEvents()
    finally:
        old.close()


def test_an_instance_that_never_quits_is_never_taken_over(qapp, fresh_appdata, child_env):
    name = appmod.instance_name() + "-g4b"
    old = OldInstance(name, child_env(), block_s=3, quits=False)
    try:
        new = appmod.SingleInstance(name, version="0.16.0", location=r"C:\New\OmniGrab.exe")
        stuck: list = []
        assert new.claim(lambda p: True, on_stuck=stuck.append, wait_ms=12_000) is False
        assert stuck and new.server is None, "never a second listener"
        assert old.proc.poll() is None
    finally:
        old.close()


def _exhaust(g: appmod.SingleInstance) -> None:
    """Use up every pipe instance of a stuck instance (what a long wait_gone does): connects then fail as busy."""
    for _ in range(200):
        if g.pipe_state() == "busy":
            return
    pytest.fail("the stuck instance's pipe never got busy")


@pytest.mark.parametrize("answer", [False, True])
def test_a_stuck_instance_with_a_busy_pipe_is_never_a_free_name(answer, qapp, fresh_appdata, child_env):
    """A start while the stuck instance's pipe accepts nobody any more (a takeover that gave up, several starts):
    asked like an instance that does not answer - never listening while the old process runs."""
    name = appmod.instance_name() + ("-g4e" if answer else "-g4d")
    old = OldInstance(name, child_env(), block_s=25 if answer else 40)
    try:
        new = appmod.SingleInstance(name, version="0.16.0", location=r"C:\New\OmniGrab.exe")
        _exhaust(new)
        asked: list = []
        got = new.claim(lambda p: asked.append(p) or answer, wait_ms=90_000)
        assert asked and asked[0].get("busy") is True and asked[0]["answered"] is False, (asked, old.lines)
        assert appmod.takeover_text(asked[0]).startswith(appmod.TAKEOVER_BUSY)
        if not answer:
            assert got is False and new.server is None, "never a second listener"
            assert old.proc.poll() is None
        else:
            alive = appmod.pid_alive(new.server_pid)
            assert got is True and new.server_pid and alive is False, f"two instances {old.lines}"
            assert old.proc.wait(10) is not None
            assert any(x == "QUIT" for _t, x in old.lines), "the quit was delivered once it ran again"
            new.release()
            QApplication.processEvents()
    finally:
        old.close()


def test_a_lingering_old_process_is_waited_for(qapp, fresh_appdata, child_env):
    """The old instance answered (its process id is known), got 「quit」 and closed its pipe, but its process runs on a
    few seconds (threads winding down): the new one listens only once that process has ended."""
    name = appmod.instance_name() + "-g4f"
    old = OldInstance(name, child_env(), block_s=0, linger=4.0)
    try:
        new = appmod.SingleInstance(name, version="0.16.0", location=r"C:\New\OmniGrab.exe")
        asked: list = []
        got = new.claim(lambda p: asked.append(p) or True, wait_ms=30_000)
        # (a venv's python.exe is a launcher: the pid that answered is its child's; the launcher ends a moment later)
        assert got is True and asked and asked[0]["answered"] is True and asked[0]["pid"] > 0, asked
        alive = appmod.pid_alive(asked[0]["pid"])
        assert alive is False, f"listening while the old process still runs {old.lines}"
        assert old.proc.wait(10) is not None
        new.release()
        QApplication.processEvents()
    finally:
        old.close()


def test_claim_probes_again_before_it_listens(qapp, monkeypatch):
    """Another instance that came up while the old one was quitting answers the second probe: no listening."""
    g = appmod.SingleInstance(appmod.instance_name() + "-g4c", version="0.16.0", location=r"C:\New\OmniGrab.exe")
    peers = [{"answered": False, "version": "", "pid": 0, "location": ""},
             {"answered": True, "version": "0.16.0", "pid": 1, "location": r"C:\Other\OmniGrab.exe"}]
    monkeypatch.setattr(g, "probe", lambda *a, **k: peers.pop(0) if peers else None)
    monkeypatch.setattr(g, "_send_held", lambda *a, **k: None)
    monkeypatch.setattr(g, "wait_gone", lambda *a, **k: True)
    sent: list = []
    monkeypatch.setattr(g, "send", lambda command, *a, **k: sent.append(command) or True)
    monkeypatch.setattr(g, "acquire", lambda *a, **k: pytest.fail("listened while another instance answered"))
    assert g.claim(lambda p: True) is False and sent == [appmod.SHOW_COMMAND] and g.took_over is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process handles")
def test_a_process_this_user_cannot_open_still_runs():
    assert appmod.pid_alive(4) is True, "System (pid 4) refuses OpenProcess (access denied) but runs"


def test_pipe_state_and_pid():
    assert appmod.pid_alive(0) is None and appmod.pid_alive(None) is None
    import os

    assert appmod.pid_alive(os.getpid()) is True
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait(30)
    assert appmod.pid_alive(p.pid) is False


# ====================================================================== P1: uncaught exceptions
HOOK_CHILD = r'''
import sys, threading, time
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from cozone.core.logsetup import setup_logging
from cozone.core.settings import logs_dir
from cozone.gui import app as appmod

app = QApplication(sys.argv)
setup_logging()
bridge = appmod.install_exception_hooks()
got = []
bridge.error.connect(lambda summary, details: got.append(summary))


def boom_slot():
    raise ValueError("界面线程里的错误")


def boom_thread():
    raise KeyError("线程里的错误")


QTimer.singleShot(50, boom_slot)
QTimer.singleShot(60, boom_slot)                 # (the same error again: one notice per kind)
threading.Thread(target=boom_thread, name="测试线程").start()
end = time.monotonic() + 3
while time.monotonic() < end and len(got) < 2:
    app.processEvents()
    time.sleep(0.01)
app.processEvents()
print("GOT", sorted(x.split(":")[0] for x in got), flush=True)
log = (logs_dir() / "app.log").read_text("utf-8", errors="replace")
print("LOGGED", log.count("未处理的异常"), flush=True)
print("CRASHLOG", (logs_dir() / "crash.log").exists(), flush=True)
appmod.remove_exception_hooks()
print("OK", flush=True)
'''


def test_uncaught_errors_reach_the_log_and_one_notice_each(og_tmp, child_env):
    appdata = og_tmp / "appdata"
    appdata.mkdir()
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", HOOK_CHILD], env=child_env(appdata),
                       capture_output=True, timeout=120)
    out = p.stdout.decode("utf-8", "replace")
    assert p.returncode == 0 and "OK" in out, out + p.stderr.decode("utf-8", "replace")
    assert "GOT ['KeyError', 'ValueError']" in out, out
    assert "LOGGED 2" in out, "v0.18 logs each traceback once; immediate repeats wait for a counted summary"
    assert "CRASHLOG True" in out
