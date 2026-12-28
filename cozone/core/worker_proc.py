"""Plumbing around one ``--worker`` child process.

Split out of ``core/scheduler.py`` (which re-exports every name here): handing the TaskSpec to a started
worker (``feed_spec``), reading its event stream (``iter_events``), killing the whole process tree
(``kill_tree``) and the Windows Job Object that takes every worker down with the GUI process
(``_JobObject``).  ``spawn_worker`` / ``worker_command`` stay in ``scheduler.py``: they decide how *this*
application launches itself and tests patch them there.

v0.14 (contract C3): the control channel of a long task (``models.LONG_PLATFORMS``).  ``feed_spec`` hands such a
worker its spec as one line and leaves its stdin open; ``send_control`` writes one control line there (core/events.py
lists them); in the worker, ``read_spec`` and the daemon thread of ``start_control`` read fd 0 with ``os.read`` only -
never ``sys.stdin`` or a BufferedReader on it: a daemon thread blocked in one crashes the interpreter at exit
(0xC0000005, 「Fatal Python error: _enter_buffered_busy」), and in the frozen windowed exe ``sys.stdin`` *is* such a
reader on fd 0 (``__main__._ensure_stdio``).  A long worker leaves through ``__main__._hard_exit(0)`` after ``done``.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading

from .events import STOP_OP, Emitter, parse_line
from .models import LONG_PLATFORMS, TaskSpec

CONTROL_CHUNK = 1 << 12                 # bytes per os.read of the control reader


def feed_spec(proc: subprocess.Popen, spec: TaskSpec) -> None:
    """Hand the TaskSpec to a worker started by ``scheduler.spawn_worker`` (one JSON document, then EOF).  v0.14: a
    long task's (``LONG_PLATFORMS``) as one line, and its stdin stays open for control lines (``send_control``)."""
    keep_open = spec.platform in LONG_PLATFORMS
    try:
        if keep_open:
            proc.stdin.write(spec.to_json().encode("utf-8") + b"\n")
            proc.stdin.flush()
        else:
            proc.stdin.write(spec.to_json().encode("utf-8"))
    finally:
        if not keep_open:
            close_control(proc)


def send_control(proc, msg: dict) -> bool:
    """v0.14: one control line (``msg`` as JSON, core/events.py) to the worker of a long task; False when its stdin is
    gone (closed, the worker exited) - nothing raises."""
    try:
        stdin = proc.stdin
        if stdin is None or stdin.closed:
            return False
        stdin.write(json.dumps(msg, ensure_ascii=False).encode("utf-8") + b"\n")
        stdin.flush()
        return True
    except (OSError, ValueError, AttributeError):
        return False


def close_control(proc) -> None:
    """v0.14: the scheduler's end of a long task's control channel, once its worker is gone."""
    try:
        stdin = getattr(proc, "stdin", None)
        if stdin is not None and not getattr(stdin, "closed", False):
            stdin.close()
    except (OSError, ValueError, AttributeError):
        pass


# v0.14: the bytes that followed the spec's line on stdin (a long task's first control lines; the control reader
# starts with them).  One task per worker process, so one buffer per process.
stdin_rest = b""


def read_spec(fd: int = 0, chunk: int = 1 << 16) -> str:
    """The TaskSpec JSON of a ``--worker`` (the worker's side of ``feed_spec``), read from ``fd`` with ``os.read`` -
    never ``sys.stdin`` or a BufferedReader: a daemon thread blocked in one crashes the interpreter at exit.  Read up
    to EOF, or up to the first newline at which the bytes so far are one whole JSON object (a long task's stdin
    stays open for control lines; what came after it is kept in ``stdin_rest``).  A UTF-8 BOM is dropped."""
    global stdin_rest
    buf = b""
    while True:
        try:
            part = os.read(fd, chunk)
        except OSError:
            part = b""                          # (no stdin at all: as EOF)
        if not part:
            break
        start = len(buf)
        buf += part
        nl = buf.find(b"\n", start)
        while nl >= 0:
            try:
                head = buf[:nl].decode("utf-8-sig")
                whole = isinstance(json.loads(head), dict)
            except ValueError:
                whole = False
            if whole:
                stdin_rest = buf[nl + 1:]
                return head
            nl = buf.find(b"\n", nl + 1)
    return buf.decode("utf-8-sig")


def _control_line(em: Emitter, line: bytes) -> None:
    try:
        msg = json.loads(line.decode("utf-8", "replace"))
    except ValueError:
        msg = None
    if isinstance(msg, dict):
        em.control.put(msg)
    elif line.strip():
        em.log(f"忽略无法识别的控制指令：{line[:80]!r}", "debug")


def start_control(em: Emitter, fd: int = 0) -> threading.Thread:
    """v0.14 (contract C3 ③): the control reader of a long task's ``--worker``: a daemon thread that reads the lines the
    scheduler writes (``send_control``) from ``fd`` with ``os.read`` - starting with what ``read_spec`` read past the
    spec (``stdin_rest``) - and puts each JSON object into ``em.control``.  EOF (the scheduler is gone) is a stop:
    ``{"op": "stop", "why": "exit", "eof": true}``.  A line that is no JSON object is ignored."""
    global stdin_rest
    rest, stdin_rest = stdin_rest, b""

    def run(buf: bytes) -> None:
        while True:
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                _control_line(em, line)
            try:
                part = os.read(fd, CONTROL_CHUNK)
            except OSError:
                part = b""
            if not part:
                if buf.strip():
                    _control_line(em, buf)
                em.control.put({"op": STOP_OP, "why": "exit", "eof": True})
                return
            buf += part

    t = threading.Thread(target=run, args=(rest,), daemon=True, name="og-control")
    t.start()
    return t


def iter_events(proc: subprocess.Popen):
    """Yield the worker's events (``core.events.parse_line``) until its stdout closes."""
    for raw in proc.stdout:
        yield parse_line(raw.decode("utf-8", "replace"))


def kill_tree(proc: subprocess.Popen) -> None:
    """Kill a worker and everything it spawned (public name of ``_kill_tree``)."""
    _kill_tree(proc)


class _JobObject:
    """Windows Job Object with KILL_ON_JOB_CLOSE: every worker assigned to it dies together with
    this process (GUI crash, task manager kill …), so no "ghost download" keeps writing to disk.
    Everything is best effort: on any failure ``assign`` just returns False."""

    _KILL_ON_JOB_CLOSE = 0x2000
    _BREAKAWAY_OK = 0x0800               # children that ask for CREATE_BREAKAWAY_FROM_JOB may leave
    _EXTENDED_LIMIT_INFORMATION = 9

    def __init__(self):
        self._lock = threading.Lock()
        self.handle = None
        self._k32 = None
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes as wt

            class _IoCounters(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

            class _BasicLimit(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD),
                            ("SchedulingClass", wt.DWORD)]

            class _ExtendedLimit(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", _BasicLimit), ("IoInfo", _IoCounters),
                            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.restype = wt.HANDLE
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
            k32.SetInformationJobObject.restype = wt.BOOL
            k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
            k32.AssignProcessToJobObject.restype = wt.BOOL
            k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
            k32.CloseHandle.restype = wt.BOOL
            k32.CloseHandle.argtypes = [wt.HANDLE]
            h = k32.CreateJobObjectW(None, None)
            if not h:
                return
            info = _ExtendedLimit()
            info.BasicLimitInformation.LimitFlags = self._KILL_ON_JOB_CLOSE | self._BREAKAWAY_OK
            if not k32.SetInformationJobObject(h, self._EXTENDED_LIMIT_INFORMATION, ctypes.byref(info),
                                               ctypes.sizeof(info)):
                k32.CloseHandle(h)
                return
            self.handle, self._k32 = h, k32
        except Exception:  # noqa: BLE001 - optional safety net
            self.handle = None

    def assign(self, proc: subprocess.Popen) -> bool:
        h = self.handle
        k32 = self._k32
        if not h or k32 is None:
            return False
        try:
            return bool(k32.AssignProcessToJobObject(h, int(proc._handle)))
        except Exception:  # noqa: BLE001
            return False

    def close(self) -> None:
        lock = getattr(self, "_lock", None)
        if lock is not None:
            with lock:
                h, self.handle = self.handle, None
                k32 = self._k32
        else:
            h, self.handle = getattr(self, "handle", None), None
            k32 = getattr(self, "_k32", None)
        if h and k32 is not None:
            try:
                k32.CloseHandle(h)
            except Exception:  # noqa: BLE001
                pass

    def __del__(self):
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass


KILL_TREE_TIMEOUT = 10.0     # v0.17: taskkill gets this long, then the process itself is killed (an exit never hangs)


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            try:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=KILL_TREE_TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()
        else:
            proc.kill()
    except Exception:
        pass
