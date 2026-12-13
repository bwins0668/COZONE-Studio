"""QApplication bootstrap, theming and the single-instance guard.

v0.11 handshake: before giving up, a starting instance asks the running one ``og-hello`` and gets back
``og-instance <TAB> version <TAB> pid <TAB> location``.  Same version from the same place -> it is only asked to
show its window, as before.  A different version or place, or no answer at all (v0.10 knows only ``show`` /
``quit``, and the hello contains neither word) -> the user is asked whether to quit that one; on yes the
running instance gets the old ``quit`` (it re-queues and saves its tasks) and this one takes over once the
name is free.

v0.16: it takes over only once the other instance is really gone - its pipe no longer exists (a pipe that is busy or
does not answer is not gone: a stalled instance's GUI thread just cannot accept) and, when its process id is known,
that process has exited - and it asks once more right before it listens.  A quit that could not be delivered (all
of the busy instance's pipe instances taken) is sent again while waiting.  Never two instances on one profile.
"""
from __future__ import annotations

import getpass
import hashlib
import logging
import os
import re
import sys
import threading
import time
import traceback
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, QLockFile, QObject, Qt, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication

from .. import __version__
from ..core.legacy_names import LEGACY_APP_NAME, LEGACY_PACKAGE, legacy_profile_directory, profile_directory
from ..core.settings import Settings
from . import theme  # noqa: F401
# v0.16: the colours and the theme live in gui/theme.py; the names below stay importable from here
from .theme import (ACCENT, ACCENT_DARK, ACCENT_HOVER, ACCENT_PRESSED, BOX_BORDER, SEMANTIC_COLORS,  # noqa: F401
                    apply_theme, contrast, current_theme, is_dark, palette_is_dark, resolve_dark, ui_color, ui_hex)

SHOW_COMMAND = b"show\n"           # what a second instance sends to the first one
QUIT_COMMAND = b"quit\n"           # ``COZONE.exe --quit``: ask the running instance to exit gracefully
HELLO_COMMAND = b"og-hello\n"      # v0.11: "which version are you, where do you run from?" (no 'show' / 'quit')
HELLO_REPLY = "og-instance"
HELLO_WAIT_MS = 1500               # an instance that has not answered by then is taken for v0.10 or older
TAKEOVER_WAIT_MS = 60_000          # how long the old instance may take to quit (it re-queues and saves)
TAKEOVER_QUESTION = "另一个位置的程序（可能是旧版本）正在后台运行：退出它并启动当前版本？"
TAKEOVER_BUSY = "正在运行的程序没有响应（可能卡住了）：让它退出，再启动当前版本？"
TAKEOVER_STUCK = ("正在运行的程序没有在 {s} 秒内退出。请在托盘图标右键菜单里点「退出」，然后再启动当前版本。")
QUIT_RESEND_S = 1.0                # a quit that could not be delivered is sent again this often while waiting


def _name_taken(err) -> bool:
    """A connect to the instance name failed with ``err``: is the name still held?  Yes unless the pipe does not exist
    (or a stale Unix socket refused): a pipe that does not accept is a stuck instance, not a free name."""
    return err not in (QLocalSocket.ServerNotFoundError, QLocalSocket.ConnectionRefusedError)


def _pipe_server_pid(sock: QLocalSocket) -> int:
    """The process id of the instance whose pipe ``sock`` is connected to (0 = unknown).  Windows knows it even when
    that instance's GUI thread is stuck and it never answers og-hello."""
    if os.name != "nt":
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetNamedPipeServerProcessId.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.ULONG))
        k32.GetNamedPipeServerProcessId.restype = wintypes.BOOL
        handle = int(sock.socketDescriptor())
        if handle in (0, -1):
            return 0
        pid = wintypes.ULONG(0)
        return int(pid.value) if k32.GetNamedPipeServerProcessId(ctypes.c_void_p(handle), ctypes.byref(pid)) else 0
    except Exception:  # noqa: BLE001
        return 0


def pid_alive(pid) -> bool | None:
    """Whether the process ``pid`` still runs: True / False, None when unknown (no pid, or no way to ask)."""
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    if os.name == "nt":
        try:
            import ctypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.restype = ctypes.c_void_p
            k32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
            k32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
            k32.CloseHandle.argtypes = (ctypes.c_void_p,)
            synchronize, query = 0x00100000, 0x1000
            h = k32.OpenProcess(synchronize | query, 0, pid)
            if not h:
                # ERROR_INVALID_PARAMETER: no such process; ERROR_ACCESS_DENIED: it exists
                err = ctypes.get_last_error()
                return False if err == 87 else (True if err == 5 else None)
            try:
                return k32.WaitForSingleObject(h, 0) == 0x102          # WAIT_TIMEOUT: still running
            finally:
                k32.CloseHandle(h)
        except Exception:  # noqa: BLE001
            return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def instance_location() -> str:
    """Where this COZONE runs from: the exe of the packaged build, the source folder otherwise."""
    p = sys.executable if getattr(sys, "frozen", False) else str(Path(__file__).resolve().parents[2])
    return os.path.normpath(p)


def _same_place(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a or "")) == os.path.normcase(os.path.normpath(b or ""))


def takeover_wanted(peer: dict | None, version: str, location: str) -> bool:
    """Should a starting instance offer to replace the running ``peer`` (see :meth:`SingleInstance.probe`)?
    Yes for an instance that did not answer (v0.10 or older) and for another version or another place."""
    if peer is None:
        return False
    if not peer.get("answered"):
        return True
    return str(peer.get("version") or "") != str(version) or not _same_place(peer.get("location", ""), location)


def instance_name(*, legacy: bool = False) -> str:
    """Derive the profile's IPC name without creating its data directory."""
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001
        user = "user"
    user = re.sub(r"[^A-Za-z0-9_-]", "_", user)[:32] or "user"
    directory = legacy_profile_directory() if legacy else profile_directory()
    tag = hashlib.sha1(str(directory).lower().encode("utf-8", "replace")).hexdigest()[:8]
    brand = LEGACY_APP_NAME if legacy else "COZONE"
    return f"{brand}-{user}-{tag}"


class _InstanceLease:
    """Atomic ownership independent of Qt's named-pipe connection backlog."""

    def __init__(self, name: str):
        self.handle = None
        self.lock = None
        self.close_handle = None
        self.name = name

    def lock_path(self) -> Path:
        import tempfile

        tag = hashlib.sha256(self.name.encode("utf-8")).hexdigest()
        prefix = LEGACY_PACKAGE if self.name.startswith(LEGACY_APP_NAME + "-") else "cozone"
        return Path(tempfile.gettempdir()) / f"{prefix}-{tag}.lock"

    def mutex_exists(self) -> bool:
        if os.name != "nt":
            return False
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenMutexW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
        kernel.OpenMutexW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenMutexW(0x00100000, False, "Local\\" + self.name)
        if not handle:
            return ctypes.get_last_error() != 2
        kernel.CloseHandle(handle)
        return True

    def lock_process(self) -> int:
        if not self.lock_path().exists():
            return 0
        locked, pid, _, _ = QLockFile(str(self.lock_path())).getLockInfo()
        return pid if locked and pid_alive(pid) is not False else 0

    def acquire(self) -> bool:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
            k32.CreateMutexW.restype = wintypes.HANDLE
            k32.CloseHandle.argtypes = (wintypes.HANDLE,)
            k32.CloseHandle.restype = wintypes.BOOL
            handle = k32.CreateMutexW(None, False, "Local\\" + self.name)
            error = ctypes.get_last_error()
            if not handle:
                return False
            if error == 183:              # ERROR_ALREADY_EXISTS: another process keeps the lease
                k32.CloseHandle(handle)
                return False
            self.handle, self.close_handle = handle, k32.CloseHandle
            return True
        self.lock = QLockFile(str(self.lock_path()))
        return self.lock.tryLock(0)

    def close(self) -> None:
        if self.handle is not None:
            handle, self.handle = self.handle, None
            self.close_handle(handle)
        if self.lock is not None:
            self.lock.unlock()
            self.lock = None


class SingleInstance(QObject):
    """Only one COZONE per user: the first instance listens on a QLocalServer, a later one sends
    ``show`` and exits, and the first raises its window (``show_requested``) - also when it is hidden
    in the tray.  A stale server name (crash on Unix) is removed before listening."""

    show_requested = Signal()
    quit_requested = Signal()

    def __init__(self, name: str, parent: QObject | None = None, version: str | None = None,
                 location: str | None = None):
        super().__init__(parent)
        self.name = name
        self.server: QLocalServer | None = None
        # what this instance answers to og-hello (v0.11)
        self.version = __version__ if version is None else str(version)
        self.location = instance_location() if location is None else str(location)
        self.took_over: dict | None = None        # the peer this instance replaced (claim), for the log
        self.server_pid = 0                       # the process that owns the pipe, as Windows says (0 = unknown)
        self._lease = _InstanceLease(name)
        self.destroyed.connect(lambda _obj=None, lease=self._lease: lease.close())

    def probe(self, timeout_ms: int = 500, reply_ms: int = HELLO_WAIT_MS) -> dict | None:
        """Ask a running instance who it is.  None = nobody listens; ``{"answered": False}`` = an instance that
        does not know og-hello (v0.10 or older, or one too busy to answer); else ``{"answered": True,
        "version", "pid", "location"}``."""
        sock = QLocalSocket()
        sock.connectToServer(self.name)
        if not sock.waitForConnected(timeout_ms):
            taken = _name_taken(sock.error())
            sock.abort()
            # v0.16: the pipe exists but accepts nobody (every pipe instance of a stuck instance taken): an instance
            # that does not answer, never a free name
            return {"answered": False, "version": "", "pid": 0, "location": "", "busy": True} if taken else None
        self.server_pid = _pipe_server_pid(sock) or self.server_pid
        info: dict = {"answered": False, "version": "", "pid": 0, "location": ""}
        try:
            sock.write(HELLO_COMMAND)
            sock.flush()
            buf = b""
            deadline = time.monotonic() + reply_ms / 1000.0
            while time.monotonic() < deadline:
                if sock.bytesToWrite():
                    sock.waitForBytesWritten(10)
                QCoreApplication.processEvents()          # the server may live in this very process (tests)
                if sock.bytesAvailable() or sock.waitForReadyRead(10):
                    buf += bytes(sock.readAll())
                    if b"\n" in buf:
                        break
                if sock.state() == QLocalSocket.UnconnectedState:
                    break
            parts = buf.split(b"\n", 1)[0].decode("utf-8", "replace").split("\t")
            if len(parts) >= 4 and parts[0] == HELLO_REPLY:
                info.update(answered=True, version=parts[1], pid=int(parts[2]) if parts[2].isdigit() else 0,
                            location=parts[3])
        except Exception:  # noqa: BLE001 - an odd peer counts as "did not answer"
            pass
        finally:
            try:
                sock.disconnectFromServer()
                if sock.state() != QLocalSocket.UnconnectedState:
                    sock.waitForDisconnected(200)
                sock.close()
            except Exception:  # noqa: BLE001
                pass
        return info

    def pipe_state(self, timeout_ms: int = 100) -> str:
        """'up' (an instance accepted the connection), 'gone' (the pipe does not exist any more) or 'busy' (it exists
        but did not accept: an instance whose GUI thread is stuck, or all its pipe instances taken)."""
        sock = QLocalSocket()
        sock.connectToServer(self.name)
        up = sock.waitForConnected(timeout_ms)
        err = sock.error()
        if up:
            self.server_pid = _pipe_server_pid(sock) or self.server_pid
        try:
            sock.abort()
        except Exception:  # noqa: BLE001
            pass
        if up:
            return "up"
        return "busy" if _name_taken(err) else "gone"

    def _send_held(self, command: bytes, timeout_ms: int = 500) -> QLocalSocket | None:
        """Deliver ``command`` and keep the connection open (None: nobody accepted it).  An instance whose GUI thread
        is stuck reads it once it runs again; a connection closed before that may lose the bytes unread."""
        sock = QLocalSocket()
        sock.connectToServer(self.name)
        if not sock.waitForConnected(timeout_ms):
            sock.abort()
            return None
        try:
            sock.write(command)
            sock.flush()
            sock.waitForBytesWritten(timeout_ms)
        except Exception:  # noqa: BLE001
            pass
        return sock

    def wait_gone(self, wait_ms: int = TAKEOVER_WAIT_MS, peer: dict | None = None, resend: bool = False) -> bool:
        """Wait until the instance told to quit has really exited: nobody listens on the name any more (a busy or
        silent pipe does not count as gone) and, when its process id is known (``peer`` answered it, or Windows named
        the pipe's owner: ``server_pid``), that process has ended.  ``resend``: the quit could not be delivered yet - it
        is sent again while waiting.  False at the deadline."""
        deadline = time.monotonic() + wait_ms / 1000.0
        pid = int((peer or {}).get("pid") or 0)
        next_send = time.monotonic() + QUIT_RESEND_S
        held: list = []
        try:
            while True:
                state = self.pipe_state()
                pid = pid or self.server_pid
                if state == "gone" and pid_alive(pid) is not True:
                    return True
                if resend and state != "gone" and time.monotonic() >= next_send:
                    sock = self._send_held(QUIT_COMMAND)
                    if sock is not None:
                        held.append(sock)
                        resend = False
                    next_send = time.monotonic() + QUIT_RESEND_S
                if time.monotonic() >= deadline:
                    return False
                QCoreApplication.processEvents()
                time.sleep(0.1)
        finally:
            for sock in held:
                sock.abort()

    def claim(self, ask, on_stuck=None, wait_ms: int = TAKEOVER_WAIT_MS) -> bool:
        """Start-up (v0.11): True when this process is the instance now (and listens).  With another instance
        running: the same version from the same place is asked to show its window (False); otherwise
        ``ask(peer)`` decides whether it is told to quit (old ``quit``: tasks are re-queued and saved) and
        replaced - False when the user said no (it shows its window instead) or it did not exit within
        ``wait_ms`` (``on_stuck(peer)`` is called)."""
        peer = self.probe()
        if peer is None:
            return self.acquire()
        if not takeover_wanted(peer, self.version, self.location) or not ask(peer):
            self.send(SHOW_COMMAND)
            return False
        if not self.release_peer(peer, on_stuck=on_stuck, wait_ms=wait_ms):
            return False
        self.took_over = peer
        return self.acquire()

    def release_peer(self, peer: dict, on_stuck=None, wait_ms: int = TAKEOVER_WAIT_MS) -> bool:
        """Ask an approved peer to save and stop, without claiming its name."""
        quit_sock = self._send_held(QUIT_COMMAND)       # (kept open until it is gone: a stuck instance reads it later)
        try:
            gone = self.wait_gone(wait_ms, peer, resend=quit_sock is None)
        finally:
            if quit_sock is not None:
                quit_sock.abort()
        if not gone:
            if on_stuck is not None:
                on_stuck(peer)
            return False
        # v0.16: once more right before listening - another instance may have come up meanwhile
        if self.probe(timeout_ms=300, reply_ms=300) is not None:
            self.send(SHOW_COMMAND)
            return False
        return True

    def send(self, command: bytes, timeout_ms: int = 500) -> bool:
        """True only when the complete command was delivered to the pipe."""
        return self.send_status(command, timeout_ms) == "delivered"

    def send_status(self, command: bytes, timeout_ms: int = 500) -> str:
        """'delivered', 'busy' (exists but delivery failed), or 'none'."""
        sock = QLocalSocket()
        sock.connectToServer(self.name)
        if not sock.waitForConnected(timeout_ms):
            status = "busy" if _name_taken(sock.error()) else "none"
            sock.abort()
            return status
        self.server_pid = _pipe_server_pid(sock) or self.server_pid
        try:
            written = sock.write(command)
            sock.flush()
            deadline = time.monotonic() + timeout_ms / 1000.0
            while sock.bytesToWrite() and time.monotonic() < deadline:
                sock.waitForBytesWritten(20)
                QCoreApplication.processEvents()
            delivered = written == len(command) and sock.bytesToWrite() == 0
            sock.disconnectFromServer()
            if sock.state() != QLocalSocket.UnconnectedState:
                sock.waitForDisconnected(200)
            return "delivered" if delivered else "busy"
        except Exception:  # noqa: BLE001
            return "busy"
        finally:
            sock.abort()

    def acquire(self, timeout_ms: int = 500, command: bytes = SHOW_COMMAND, listen: bool = True) -> bool:
        """True when this process is the only instance (and now listens); False when another instance
        is running (it has been sent ``command``, by default: show its window)."""
        if self.server is not None and self.server.isListening():
            return True
        status = self.send_status(command, timeout_ms)
        if not listen:
            return status == "none"
        if status != "none":
            return False
        if not self._lease.acquire():
            return False
        # nobody answered: a leftover name from a crashed instance must not block us
        QLocalServer.removeServer(self.name)
        self.server = QLocalServer(self)
        self.server.newConnection.connect(self._on_connection)
        if not self.server.listen(self.name):
            self.server.deleteLater()
            self.server = None
            self._lease.close()
            return False                  # never start without owning the single-instance guard
        return True

    def _on_connection(self) -> None:
        while self.server is not None and self.server.hasPendingConnections():
            conn = self.server.nextPendingConnection()
            if conn is None:
                break
            conn.readyRead.connect(lambda c=conn: self._read(c))
            conn.disconnected.connect(conn.deleteLater)
            if conn.bytesAvailable():
                self._read(conn)

    def _read(self, conn: QLocalSocket) -> None:
        data = bytes(conn.readAll())
        if b"og-hello" in data:
            self._answer(conn)
        elif b"quit" in data:
            self.quit_requested.emit()
        elif b"show" in data:
            self.show_requested.emit()

    def _answer(self, conn: QLocalSocket) -> None:
        """og-hello: say which version runs from where (one line, tab separated)."""
        line = f"{HELLO_REPLY}\t{self.version}\t{os.getpid()}\t{self.location}\n"
        try:
            conn.write(line.encode("utf-8", "replace"))
            conn.flush()
        except RuntimeError:              # the connection is already gone
            pass

    def release(self) -> None:
        if self.server is not None:
            self.server.close()
            QLocalServer.removeServer(self.name)
            self.server = None
        self._lease.close()


ZWSP = "​"


def break_path(text) -> str:
    """v0.14 review known (c): ``text`` with a zero-width break after every path separator, so a word-wrapped label
    wraps a long folder path anywhere instead of widening (and scrolling) its page; it looks the same.  ``plain``
    takes them out again."""
    return str(text or "").replace("\\", "\\" + ZWSP).replace("/", "/" + ZWSP)


def plain(text) -> str:
    """``text`` without the breaks :func:`break_path` added."""
    return str(text or "").replace(ZWSP, "")


class _ErrorBridge(QObject):
    """Carries an uncaught exception from any thread to the window (GUI thread, queued)."""

    error = Signal(str, str)              # (「TypeError: …」, the traceback)


_hooks: dict = {}
_hook_clock = time.monotonic


def install_exception_hooks() -> _ErrorBridge:
    """v0.16: an exception nobody caught - in a slot, the GUI thread or a worker thread - goes to logs/app.log with its
    traceback and, once per kind and session, to the window (``bridge.error``: 「程序内部出错了」); a native crash
    leaves its traces in logs/crash.log (faulthandler).  Installed once (``run_gui``); returns the bridge."""
    if "bridge" in _hooks:
        return _hooks["bridge"]
    bridge = _hooks["bridge"] = _ErrorBridge()
    log = logging.getLogger("cozone")
    from ..core.logsetup import QT_REPEAT_S

    seen: dict = {}
    seen_lock = threading.Lock()

    def report(exc_type, exc, tb, where: str) -> None:
        try:
            last = traceback.extract_tb(tb)[-1] if tb is not None else None
            sig = (getattr(exc_type, "__name__", "?"), last.filename if last else "", last.lineno if last else 0)
            now = _hook_clock()
            with seen_lock:
                first = sig not in seen
                if first:
                    if len(seen) >= 512:
                        seen.pop(next(iter(seen)))
                    seen[sig] = [now, 0]
                    repeated = 0
                else:
                    entry = seen[sig]
                    entry[1] += 1
                    repeated = entry[1] if now - entry[0] >= QT_REPEAT_S else 0
                    if repeated:
                        entry[:] = [now, 0]
            if not first:
                if repeated:
                    log.critical("未处理的异常重复 %s 次（%s）：%s，%s:%s", repeated, where, *sig)
                return
            text = "".join(traceback.format_exception(exc_type, exc, tb))
            log.critical("未处理的异常（%s）：\n%s", where, text)
            bridge.error.emit(f"{getattr(exc_type, '__name__', '错误')}: {str(exc)[:200]}", text)
        except Exception:  # noqa: BLE001 - the hook itself must never raise
            pass

    def excepthook(exc_type, exc, tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        report(exc_type, exc, tb, "界面线程")

    def thread_hook(args) -> None:
        if args.exc_type is SystemExit:
            return
        name = getattr(args.thread, "name", "") if args.thread is not None else ""
        report(args.exc_type, args.exc_value, args.exc_traceback, f"线程 {name or '?'}")

    _hooks["sys"], _hooks["thread"] = sys.excepthook, threading.excepthook
    sys.excepthook, threading.excepthook = excepthook, thread_hook
    try:                                    # v0.17: an exception in __del__ & co goes into app.log too
        from ..core.logsetup import unraisable_hook

        _hooks["unraisable"] = sys.unraisablehook
        sys.unraisablehook = unraisable_hook(log, forward=_hooks["unraisable"])
    except Exception:  # noqa: BLE001 - no reason to fail the start
        pass
    try:
        import faulthandler

        from ..core.settings import logs_dir

        crash_path = logs_dir() / "crash.log"
        try:
            if crash_path.stat().st_size >= 256 * 1024:
                crash_path.replace(crash_path.with_name("crash.log.1"))
        except OSError:
            pass                          # a locked previous log must not prevent startup
        f = open(crash_path, "a", encoding="utf-8")       # (kept open for the process lifetime)
        f.write(f"\n==== {time.strftime('%Y-%m-%d %H:%M:%S')} COZONE {__version__} pid {os.getpid()}\n")
        f.flush()
        faulthandler.enable(file=f)
        _hooks["crash_file"] = f
    except Exception:  # noqa: BLE001 - no crash log is no reason to fail the start
        pass
    return bridge


def install_qt_message_log():
    """v0.17: Qt's warnings, criticals and fatals go into app.log (the same one at most once a minute), a fatal
    one first into crash.log (``logsetup.qt_message_handler``; the output Qt had before goes on).  Installed once
    (``run_gui``); returns the handler."""
    if "qt_handler" in _hooks:
        return _hooks["qt_handler"]
    from PySide6.QtCore import qInstallMessageHandler

    from ..core.logsetup import qt_message_handler

    holder: list = []

    def forward(mode, context, message):
        if holder and holder[0] is not None:
            holder[0](mode, context, message)
        elif sys.stderr is not None:
            sys.stderr.write(f"{message}\n")

    handler = _hooks["qt_handler"] = qt_message_handler(forward=forward)
    holder.append(qInstallMessageHandler(handler))
    _hooks["qt_messages"] = holder[0]
    return handler


def _plain_qt_output(mode, context, message) -> None:
    try:
        if sys.stderr is not None:
            sys.stderr.write(f"{message}\n")
    except Exception:  # noqa: BLE001
        pass


def remove_exception_hooks() -> None:
    """Undo :func:`install_exception_hooks` (tests)."""
    if "sys" in _hooks:
        sys.excepthook, threading.excepthook = _hooks.pop("sys"), _hooks.pop("thread")
    if "unraisable" in _hooks:
        sys.unraisablehook = _hooks.pop("unraisable")
    if "qt_messages" in _hooks:
        from PySide6.QtCore import qInstallMessageHandler

        before = _hooks.pop("qt_messages")
        # (PySide6 drops every message after qInstallMessageHandler(None): Qt's plain output instead)
        qInstallMessageHandler(before if before is not None else _plain_qt_output)
    f = _hooks.pop("crash_file", None)
    if f is not None:
        try:
            import faulthandler

            faulthandler.disable()
            f.close()
        except Exception:  # noqa: BLE001
            pass
    _hooks.pop("bridge", None)
    _hooks.pop("qt_handler", None)


def request_quit() -> int:
    """``COZONE.exe --quit``: ask the running instance (if any) to exit the way the tray 退出 does.
    Exit code 0 when delivered, 1 when none runs, 2 when a running instance could not accept it."""
    app = QCoreApplication.instance() or QCoreApplication(sys.argv)
    guard = SingleInstance(instance_name(), app)
    return {"delivered": 0, "none": 1, "busy": 2}[guard.send_status(QUIT_COMMAND)]


def takeover_text(peer: dict, version: str = __version__, location: str | None = None) -> str:
    """The question shown before replacing the running instance ``peer``."""
    location = instance_location() if location is None else location
    if peer.get("busy"):
        return (f"{TAKEOVER_BUSY}\n\n当前：v{version}（{location}）\n\n"
                "它恢复后会退出，正在下载的任务会重新排队，由当前版本继续；在它退出之前，当前版本不会启动。")
    if peer.get("answered"):
        running = f"正在运行：v{peer.get('version') or '?'}（{peer.get('location') or '位置未知'}）"
    else:
        # (v0.16: a stuck instance does not answer either - the likelier case since v0.11)
        running = "正在运行的程序没有回答版本查询：可能卡住了，也可能是不支持版本查询的旧版本"
    return (f"{TAKEOVER_QUESTION}\n\n{running}\n当前：v{version}（{location}）\n\n"
            "它正在下载的任务会重新排队，由当前版本继续。")


def _ask_takeover(peer: dict) -> bool:
    from PySide6.QtWidgets import QMessageBox

    r = QMessageBox.question(None, "COZONE", takeover_text(peer), QMessageBox.Yes | QMessageBox.No,
                             QMessageBox.Yes)
    if r == QMessageBox.Yes:
        QApplication.setOverrideCursor(Qt.WaitCursor)          # while the old one quits (restored in run_gui)
    return r == QMessageBox.Yes


def _takeover_stuck(peer: dict) -> None:
    from PySide6.QtWidgets import QMessageBox

    while QApplication.overrideCursor() is not None:
        QApplication.restoreOverrideCursor()
    text = TAKEOVER_STUCK.format(s=TAKEOVER_WAIT_MS // 1000)
    if peer.get("busy") or not peer.get("answered"):
        pid = peer.get("pid")
        process = f"（进程 {pid}）" if pid else ""
        text += (f"\n\n如果托盘也没有响应，可在任务管理器中找到对应的进程{process}并结束任务后重试。"
                 "强制结束可能丢失尚未保存的进度。")
    QMessageBox.warning(None, "COZONE", text)


def install_qt_translations(app):
    """Qt's own standard texts in Chinese (QMessageBox 「是 / 否」 the texts tell the user to click, 确定 / 取消, the
    file dialogs …): ``qtbase_zh_CN.qm`` ships with PySide6 (the frozen build keeps it, COZONE.spec KEEP_QM).
    Returns the installed ``QTranslator`` (None when no translation was found)."""
    from PySide6.QtCore import QLibraryInfo, QTranslator

    dirs = [QLibraryInfo.path(QLibraryInfo.TranslationsPath)]
    base = getattr(sys, "_MEIPASS", None)
    if base:
        dirs.append(str(Path(base) / "PySide6" / "translations"))
    t = QTranslator(app)
    for d in dirs:
        try:
            if d and t.load("qtbase_zh_CN", d):
                app.installTranslator(t)
                return t
        except Exception:  # noqa: BLE001 - English buttons are no reason to fail the start
            continue
    return None


def _use_studio_shell() -> bool:
    """v0.56: Studio is the sole desktop shell (legacy MainWindow retired)."""
    return True


def _is_macos_residency_active(window: object, *, start_in_tray: bool = False) -> bool:
    """True when tray or macOS Dock residency should keep the app running with 0 visible windows."""
    if window is None or getattr(window, "_force_quit", False) or getattr(window, "_shut", False):
        return False
    s = getattr(window, "s", None)
    if bool(getattr(s, "minimize_to_tray", False)):
        return True
    tray = getattr(window, "_tray", None)
    tray_visible = bool(tray is not None and callable(getattr(tray, "isVisible", None)) and tray.isVisible())
    return bool(start_in_tray and tray_visible)


class MacOSDockReopenFilter(QObject):
    """Handles macOS Dock icon click (QEvent.ApplicationActivate) and quitOnLastWindowClosed residency."""

    def __init__(self, app: QApplication, window: object, *, start_in_tray: bool = False):
        super().__init__(window if isinstance(window, QObject) else app)
        self._app = app
        self._window = window
        self._start_in_tray = bool(start_in_tray)
        self._installed = False
        self._overrode_quit_policy = False
        self._prev_quit_policy = bool(app.quitOnLastWindowClosed())

    def install(self) -> None:
        if sys.platform != "darwin" or self._app is None:
            return
        self.sync_quit_policy()
        if not self._installed:
            self._app.installEventFilter(self)
            self._installed = True

    def sync_quit_policy(self) -> bool:
        if sys.platform != "darwin" or self._app is None:
            return False
        active = _is_macos_residency_active(self._window, start_in_tray=self._start_in_tray)
        if active:
            if not self._overrode_quit_policy:
                self._prev_quit_policy = bool(self._app.quitOnLastWindowClosed())
                self._overrode_quit_policy = True
            self._app.setQuitOnLastWindowClosed(False)
        elif self._overrode_quit_policy:
            self._app.setQuitOnLastWindowClosed(self._prev_quit_policy)
            self._overrode_quit_policy = False
        return active

    def close(self) -> None:
        if self._installed and self._app is not None:
            try:
                self._app.removeEventFilter(self)
            except RuntimeError:
                pass
            self._installed = False
        if self._overrode_quit_policy and self._app is not None:
            try:
                self._app.setQuitOnLastWindowClosed(self._prev_quit_policy)
            except RuntimeError:
                pass
            self._overrode_quit_policy = False

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() == QEvent.ApplicationActivate and sys.platform == "darwin":
            win = self._window
            if win is None or getattr(win, "_shut", False) or getattr(win, "_force_quit", False):
                return False
            if watched is self._app or watched is win:
                is_vis = bool(win.isVisible()) if callable(getattr(win, "isVisible", None)) else True
                is_min = bool(win.isMinimized()) if callable(getattr(win, "isMinimized", None)) else False
                if not is_vis or is_min:
                    restore_fn = getattr(win, "_show_from_tray", None)
                    if callable(restore_fn):
                        restore_fn()
                    else:
                        if callable(getattr(win, "showNormal", None)) and is_min:
                            win.showNormal()
                        elif callable(getattr(win, "show", None)):
                            win.show()
                        if callable(getattr(win, "raise_", None)):
                            win.raise_()
                        if callable(getattr(win, "activateWindow", None)):
                            win.activateWindow()
        return False


def install_macos_dock_handler(
    app: QApplication,
    window: object,
    *,
    start_in_tray: bool = False,
) -> MacOSDockReopenFilter | None:
    """Configure macOS Dock reopen (ApplicationActivate) & conditional quitOnLastWindowClosed."""
    if sys.platform != "darwin" or app is None or window is None:
        return None
    existing = getattr(window, "_macos_dock_handler", None)
    if isinstance(existing, MacOSDockReopenFilter) and existing._app is app:
        existing._start_in_tray = bool(start_in_tray)
        existing.install()
        return existing
    handler = MacOSDockReopenFilter(app, window, start_in_tray=start_in_tray)
    handler.install()
    try:
        setattr(window, "_macos_dock_handler", handler)
    except Exception:
        pass
    if isinstance(window, QObject):
        window.destroyed.connect(lambda _obj=None, h=handler: h.close())
    return handler


def _prepare_profile(parent: QApplication, guard: SingleInstance) -> bool:
    """Exclude old instances before touching a migration destination."""
    from PySide6.QtWidgets import QMessageBox

    from ..core.data_migration import migrate_profile
    from ..core.external_test_profile import external_test_active

    if external_test_active():
        return True
    legacy = SingleInstance(instance_name(legacy=True), parent)
    peer = legacy.probe()
    lock_pid = legacy._lease.lock_process()
    mutex_exists = legacy._lease.mutex_exists()
    if peer is not None or lock_pid or mutex_exists:
        if peer is None:
            peer = {"answered": False, "pid": lock_pid, "location": "", "busy": True}
        if not _ask_takeover(peer):
            legacy.send(SHOW_COMMAND)
            return False
        if not legacy.release_peer(peer, on_stuck=_takeover_stuck):
            return False
        guard.took_over = peer
    if not legacy._lease.acquire():
        _takeover_stuck(peer or {})
        return False
    try:
        result = migrate_profile()
    finally:
        legacy._lease.close()
    if result.ready:
        return True
    detail = {"space": "磁盘空间不足，无法复制旧配置。",
              "occupied": f"新配置目录已有内容，未覆盖：\n{profile_directory()}\n把它改名后重新启动即可复制旧配置。"
              }.get(result.reason, "旧配置未能完成复制。")
    QMessageBox.warning(None, "COZONE", detail + "可继续使用旧版。")
    return False


def run_gui(start_in_tray: bool = False) -> int:
    """``start_in_tray``: ``--tray`` (Windows autostart) - begin hidden in the system tray when one exists."""
    # QtWebEngine (login helper) must be imported before QApplication is created.
    try:
        import PySide6.QtWebEngineWidgets  # noqa: F401
    except Exception:
        pass
    # Prevent Qt6 qwindows from promoting sibling widgets (e.g. body/page_cinema) into native Win32 child HWNDs
    # above in-window overlays such as DbPortalOverlay.
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings, True)
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings, True)
    if QCoreApplication.instance() is None:
        QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
        app = QApplication(sys.argv)
    else:
        existing = QApplication.instance()
        app = existing if isinstance(existing, QApplication) else QApplication(sys.argv)
    app.setApplicationName("COZONE")
    install_qt_translations(app)        # before the first box: the takeover question's buttons read 是 / 否
    # one instance per user: a second start (double-clicking the exe while the first one sits in the
    # tray) just brings the existing window to the front and exits - unless the running one is another
    # version / another unpacked copy (v0.11): then the user may let this one take over
    guard = SingleInstance(instance_name(), app)
    if not guard.claim(_ask_takeover, on_stuck=_takeover_stuck):
        return 0
    if not _prepare_profile(app, guard):
        guard.release()
        return 0
    while QApplication.overrideCursor() is not None:          # the wait cursor of a takeover
        QApplication.restoreOverrideCursor()
    from ..core.updater import bootstrap

    bootstrap()
    from PySide6.QtGui import QIcon

    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    icon = base / "assets" / "cozone.png"
    if not icon.exists():
        icon = base / "assets" / "cozone.png"
    if icon.exists():
        app.setWindowIcon(QIcon(str(icon)))
    try:
        from ..core.logsetup import setup_logging

        setup_logging()                 # before Settings.load(): its "设置已加载 / 已修正" lines belong in app.log
    except Exception:  # noqa: BLE001 - logging must never block startup
        pass
    errors = install_exception_hooks()  # v0.16: uncaught exceptions -> app.log / crash.log and one notice
    try:
        install_qt_message_log()        # v0.17: Qt's own warnings -> app.log
    except Exception:  # noqa: BLE001 - logging must never block startup
        pass
    if guard.took_over is not None:
        import logging

        p = guard.took_over
        who = (f"v{p.get('version')} {p.get('location')}" if p.get("answered") else
               "没有响应的实例" if p.get("busy") else "旧版本，未回答版本查询")
        logging.getLogger("cozone.gui").info("已让另一个 COZONE 退出并接管（%s）", who)
    settings = Settings.load()
    from ..core.external_test_profile import external_test_active

    if external_test_active():
        settings.autostart = False
        if settings.load_origin == "missing":
            settings.check_updates = settings.auto_update_kernel = False
            settings.health_probe = False
            settings.health_probe_scope = "off"
    try:
        from ..core import autostart

        autostart.refresh_command(bool(settings.autostart))   # packaged build only: Run value -> this exe
    except Exception:  # noqa: BLE001 - autostart is a convenience, never a start-up blocker
        pass
    from .studio.theme import studio_theme
    from .studio.window import StudioWindow

    studio_theme.bootstrap(app, settings.theme)
    # after a takeover the old instance's re-queued tasks continue at once (the question promised it)
    w = StudioWindow(settings, start_in_tray=start_in_tray, resume_restored=guard.took_over is not None)
    dock_handler = install_macos_dock_handler(app, w, start_in_tray=start_in_tray)
    if external_test_active():
        w.setWindowTitle(w.windowTitle() + " · 外部测试")
    guard.show_requested.connect(w._show_from_tray)      # second instance asked: show / raise (also from the tray)
    # ``--quit``: the tray 退出 path (requeue running tasks, save, stop services) without the confirmation
    # box - a script cannot answer it, and the sender has already got exit code 0
    guard.quit_requested.connect(lambda: w.quit_app(force=True))
    on_error = getattr(w, "_internal_error", None)
    if callable(on_error):
        errors.error.connect(on_error, Qt.QueuedConnection)
    # v0.16: Windows shutting down / restarting / logging off: save at once (the exit path may never run)
    session_end = getattr(w, "_session_end", None)
    if callable(session_end):
        app.commitDataRequest.connect(lambda _manager: session_end())
    w.show_initial()
    try:
        return app.exec()
    finally:
        if dock_handler is not None:
            dock_handler.close()
        guard.release()
        # a probe thread that did not stop within the shutdown wait must finish before the interpreter
        # tears Qt down (a running QThread being destroyed aborts the process)
        try:
            from .mw_dialogs import drain_pending_dialogs
        except ImportError:
            drain_pending_dialogs = None
        from .mw_health import drain_orphans

        if callable(drain_pending_dialogs):
            drain_pending_dialogs()
        drain_orphans()
