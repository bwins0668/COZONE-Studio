"""Single-instance guard (gui/app.py, audit gui.md C4), offscreen and without a MainWindow.

The first ``SingleInstance`` listens on a QLocalServer; a second one for the same name connects,
sends "show" and reports ``acquire() is False``; the first emits ``show_requested``.  A name nobody
listens on (stale after a crash) is removed before listening.  A QApplication (not QCoreApplication)
is used so the GUI test modules that may follow in the same pytest process still get a widget app.

v0.11: the og-hello version handshake with two test-only instance names - same version from the same place
(only shown), another version (asked, declined), a v0.10 instance that does not answer (a real child process
with the old server: asked, told to quit, replaced) and one that does not quit (stuck: nothing taken over).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time

import pytest
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication

from cozone.gui import app as appmod


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication(sys.argv)


def pump(qapp, pred=lambda: False, timeout: float = 3.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def test_instance_name_is_per_user_and_appdata(fresh_appdata, og_tmp, monkeypatch):
    name = appmod.instance_name()
    assert re.fullmatch(r"COZONE-[A-Za-z0-9_-]{1,32}-[0-9a-f]{8}", name), name
    assert appmod.instance_name() == name
    monkeypatch.setenv("APPDATA", str(og_tmp / "other_appdata"))
    assert appmod.instance_name() != name, "a different %APPDATA% (tests) must never reach a real instance"


def test_second_instance_tells_first_to_show(qapp, fresh_appdata):
    name = appmod.instance_name() + "-t1"
    first = appmod.SingleInstance(name)
    assert first.acquire() is True
    assert first.server is not None and first.server.isListening()
    shown: list = []
    first.show_requested.connect(lambda: shown.append(1))

    second = appmod.SingleInstance(name)
    assert second.acquire() is False, "a second instance must give up"
    assert second.server is None
    assert pump(qapp, lambda: len(shown) == 1), "the first instance did not receive 'show'"
    # a raw client sending something else does not trigger the window
    sock = QLocalSocket()
    sock.connectToServer(name)
    assert sock.waitForConnected(1000)
    sock.write(b"ping\n")
    sock.flush()
    pump(qapp, timeout=0.3)
    sock.close()
    pump(qapp, timeout=0.2)
    assert shown == [1]
    # every later start also just pokes the first one
    third = appmod.SingleInstance(name)
    assert third.acquire() is False
    assert pump(qapp, lambda: len(shown) == 2)
    first.release()
    assert first.server is None
    pump(qapp, timeout=0.2)
    # with the first gone, the next start becomes the instance
    fourth = appmod.SingleInstance(name)
    assert fourth.acquire() is True
    fourth.release()
    pump(qapp, timeout=0.2)                           # let Qt finish the pipe teardown before the objects die


def test_quit_command_reaches_the_running_instance(qapp, fresh_appdata):
    """``OmniGrab.exe --quit`` (gui.app.request_quit / SingleInstance.send): the running instance gets
    ``quit_requested`` (wired to MainWindow.quit_app) and the sender never becomes an instance itself."""
    name = appmod.instance_name() + "-t3"
    first = appmod.SingleInstance(name)
    assert first.acquire() is True
    quits: list = []
    shown: list = []
    first.quit_requested.connect(lambda: quits.append(1))
    first.show_requested.connect(lambda: shown.append(1))

    sender = appmod.SingleInstance(name)
    assert sender.send(appmod.QUIT_COMMAND) is True, "an instance was running: the command must be delivered"
    assert sender.server is None
    assert pump(qapp, lambda: len(quits) == 1) and shown == [], "quit must not be mistaken for show"
    first.release()
    pump(qapp, timeout=0.2)
    # nobody listening: send() reports False and does not start listening either
    lonely = appmod.SingleInstance(name)
    assert lonely.send(appmod.QUIT_COMMAND) is False and lonely.server is None
    pump(qapp, timeout=0.2)


def test_stale_server_name_is_removed_before_listening(qapp, fresh_appdata, monkeypatch):
    name = appmod.instance_name() + "-t2"
    # a previous instance that died without cleaning up: the name exists, nobody answers
    stale = QLocalServer()
    assert stale.listen(name)
    stale.close()                                   # (on Unix the socket file would linger)

    class Recording(QLocalServer):
        removed: list = []

        @staticmethod
        def removeServer(n):
            Recording.removed.append(n)
            return QLocalServer.removeServer(n)

    monkeypatch.setattr(appmod, "QLocalServer", Recording)
    g = appmod.SingleInstance(name)
    assert g.acquire() is True, "a stale name must not block the new instance"
    assert Recording.removed == [name]
    assert g.server is not None and g.server.isListening()
    g.release()
    assert Recording.removed == [name, name]


# ====================================================================== v0.11: version handshake / takeover
VERSION = "0.11.0"
HERE = r"D:\Tools\OmniGrab-0.11\OmniGrab.exe"
THERE = r"C:\Apps\OmniGrab-0.10\OmniGrab.exe"


# A v0.10 OmniGrab in a child process: the old single-instance server (it only knows "show" / "quit", quit
# first) that exits on quit - or, with "stays", never does.  A real process, so its pipe handles really close.
LEGACY_CHILD = r'''
import sys
import threading
from PySide6.QtCore import QCoreApplication
from PySide6.QtNetwork import QLocalServer

name, quits = sys.argv[1], sys.argv[2] == "quits"
app = QCoreApplication(sys.argv)
QLocalServer.removeServer(name)
server = QLocalServer()
if not server.listen(name):
    print("LISTEN FAILED", flush=True)
    sys.exit(2)


def read(c):
    data = bytes(c.readAll())
    if b"quit" in data:
        print("QUIT", flush=True)
        if quits:
            server.close()
            app.quit()
    elif b"show" in data:
        print("SHOW", flush=True)
    elif data:
        print("IGNORED " + data.decode("utf-8", "replace").strip(), flush=True)


def on_connection():
    while server.hasPendingConnections():
        c = server.nextPendingConnection()
        c.readyRead.connect(lambda c=c: read(c))
        c.disconnected.connect(c.deleteLater)


server.newConnection.connect(on_connection)
print("READY", flush=True)
app.exec()
print("EXIT", flush=True)
'''


class LegacyProcess:
    """The v0.10 child: start, wait for READY, collect its output lines."""

    def __init__(self, name: str, env: dict, quits: bool = True):
        self.lines: list[str] = []
        self.proc = subprocess.Popen([sys.executable, "-X", "utf8", "-c", LEGACY_CHILD, name,
                                      "quits" if quits else "stays"], env=env, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        threading.Thread(target=self._pump, daemon=True).start()
        t0 = time.monotonic()
        while "READY" not in self.lines and time.monotonic() - t0 < 60:
            assert self.proc.poll() is None, f"legacy instance died: {self.lines}"
            time.sleep(0.05)
        assert "READY" in self.lines, self.lines

    def _pump(self) -> None:
        for line in self.proc.stdout:
            self.lines.append(line.strip())

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(10)


def _listen(server, qapp) -> dict:
    """Start ``server`` and record what it is asked to do."""
    assert server.acquire() is True and server.server is not None
    got = {"show": 0, "quit": 0}
    server.show_requested.connect(lambda: got.__setitem__("show", got["show"] + 1))
    server.quit_requested.connect(lambda: got.__setitem__("quit", got["quit"] + 1))
    return got


def test_handshake_same_version_same_place_only_shows(qapp, fresh_appdata):
    name = appmod.instance_name() + "-v1"
    first = appmod.SingleInstance(name, version=VERSION, location=HERE)
    got = _listen(first, qapp)
    second = appmod.SingleInstance(name, version=VERSION, location=HERE.upper())   # same file, other spelling
    peer = second.probe()
    assert peer == {"answered": True, "version": VERSION, "pid": os.getpid(), "location": HERE}
    assert got == {"show": 0, "quit": 0}, "the version query itself must not show / quit anything"
    asked: list = []
    assert second.claim(lambda p: asked.append(p) or True) is False
    assert asked == [], "the same version from the same place is never offered a takeover"
    assert pump(qapp, lambda: got["show"] == 1) and got["quit"] == 0
    assert second.server is None and second.took_over is None
    first.release()
    pump(qapp, timeout=0.2)


def test_handshake_other_version_asks_and_no_keeps_the_running_one(qapp, fresh_appdata):
    name = appmod.instance_name() + "-v2"
    first = appmod.SingleInstance(name, version="0.10.9", location=HERE)
    got = _listen(first, qapp)
    second = appmod.SingleInstance(name, version=VERSION, location=HERE)
    asked: list = []
    assert second.claim(lambda p: asked.append(p) or False) is False
    assert len(asked) == 1 and asked[0]["answered"] and asked[0]["version"] == "0.10.9"
    assert pump(qapp, lambda: got["show"] == 1) and got["quit"] == 0, "declined: the running one shows its window"
    assert first.server is not None and first.server.isListening()
    # the same version from another unpacked copy is offered a takeover too
    third = appmod.SingleInstance(name, version="0.10.9", location=THERE)
    assert appmod.takeover_wanted(third.probe(), "0.10.9", THERE) is True
    assert appmod.takeover_wanted(third.probe(), "0.10.9", HERE.lower()) is False
    assert appmod.takeover_wanted(None, VERSION, HERE) is False
    first.release()
    pump(qapp, timeout=0.2)


def test_handshake_old_instance_without_answer_is_replaced(qapp, fresh_appdata, child_env):
    name = appmod.instance_name() + "-v3"
    old = LegacyProcess(name, child_env())
    try:
        new = appmod.SingleInstance(name, version=VERSION, location=HERE)
        assert new.probe(reply_ms=300) == {"answered": False, "version": "", "pid": 0, "location": ""}
        asked: list = []
        assert new.claim(lambda p: asked.append(p) or True, wait_ms=30_000) is True
        assert len(asked) == 1 and asked[0]["answered"] is False
        assert old.proc.wait(15) == 0
        assert pump(qapp, lambda: "EXIT" in old.lines)
        # the old one saw two version queries (ignored: neither contains 'show' / 'quit') and one quit
        assert [x for x in old.lines if x != "READY"] == ["IGNORED og-hello", "IGNORED og-hello", "QUIT", "EXIT"]
        assert new.server is not None and new.server.isListening() and new.took_over == asked[0]
        # the new instance answers the next start
        later = appmod.SingleInstance(name, version=VERSION, location=HERE)
        assert later.probe()["version"] == VERSION
        new.release()
        pump(qapp, timeout=0.2)
    finally:
        old.close()


def test_handshake_instance_that_does_not_quit(qapp, fresh_appdata, child_env):
    name = appmod.instance_name() + "-v4"
    stuck = LegacyProcess(name, child_env(), quits=False)       # receives quit but never exits
    try:
        new = appmod.SingleInstance(name, version=VERSION, location=HERE)
        stuck_calls: list = []
        assert new.claim(lambda p: True, on_stuck=stuck_calls.append, wait_ms=1500) is False
        assert len(stuck_calls) == 1 and stuck_calls[0]["answered"] is False
        assert new.server is None and new.took_over is None
        assert pump(qapp, lambda: "QUIT" in stuck.lines) and stuck.proc.poll() is None
    finally:
        stuck.close()


def test_takeover_question_text():
    old = appmod.takeover_text({"answered": False}, version=VERSION, location=HERE)
    assert old.startswith(appmod.TAKEOVER_QUESTION) and "可能是旧版本" in old and HERE in old
    assert "重新排队" in old
    other = appmod.takeover_text({"answered": True, "version": "0.10.9", "location": THERE}, VERSION, HERE)
    assert "v0.10.9" in other and THERE in other and f"v{VERSION}" in other
    assert appmod.TAKEOVER_QUESTION == "另一个位置的程序（可能是旧版本）正在后台运行：退出它并启动当前版本？"
    assert b"show" not in appmod.HELLO_COMMAND and b"quit" not in appmod.HELLO_COMMAND
