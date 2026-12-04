"""Nonblocking path-preview ownership: one helper process + one latest request.

The GUI only enqueues/cancels and receives queued signals. Blocking pipe/handle work
belongs to the service thread; a short deadline terminates the original owned handle.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

from PySide6.QtCore import QObject, Qt, Signal

from ..core.path_preview import MAX_WIRE_BYTES, ProbeRequest, ProbeResult

DEFAULT_DEADLINE_S = 1.0


def helper_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--path-preview-helper"]
    # Do not depend on cwd, PYTHONPATH or the parent's pytest import path.
    script = Path(__file__).parents[1] / "core" / "path_preview_worker.py"
    return [sys.executable, "-I", "-B", "-X", "utf8", str(script)]


class _ProcessService:
    def __init__(self, callback, deadline=DEFAULT_DEADLINE_S, command_factory=None, *,
                 failure_factory=None, decode_response=None, matches_response=None, on_spawn=None):
        self._callback = callback
        self._deadline = max(.05, min(2.0, float(deadline)))
        self._command_factory = command_factory or helper_command
        self._failure_factory = failure_factory
        self._decode_response = decode_response
        self._matches_response = matches_response
        self._on_spawn = on_spawn
        self._condition = threading.Condition()
        self._pending = None
        self._version = 0
        self._closed = False
        self._thread = None
        self._process = None
        self._counts = {"started": 0, "terminated": 0, "active": 0, "max_active": 0}

    def submit(self, request):
        with self._condition:
            if self._closed:
                return
            self._pending = request                 # overwrite, never grow a queue
            self._version += 1
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name="path-preview-service", daemon=True)
                self._thread.start()
            self._condition.notify_all()

    def cancel(self):
        with self._condition:
            self._pending = None
            self._version += 1
            self._condition.notify_all()

    def close(self):
        with self._condition:
            self._closed = True
            self._pending = None
            self._version += 1
            self._condition.notify_all()

    def statistics(self):
        with self._condition:
            return {**self._counts, "pending": int(self._pending is not None),
                    "pid": self._process.pid if self._process else None,
                    "closed": self._closed,
                    "thread_alive": bool(self._thread and self._thread.is_alive())}

    def _loop(self):
        while True:
            with self._condition:
                while self._pending is None and not self._closed:
                    self._condition.wait()
                if self._closed:
                    return
                request, version = self._pending, self._version
                self._pending = None
            response = self._run(request, version)
            with self._condition:
                publish = not self._closed and self._version == version
            if publish:
                try:
                    self._callback(response)
                except RuntimeError:                 # QObject already deleted
                    pass

    def _run(self, request, version):
        def failed(state, reason):
            if self._failure_factory is not None:
                return self._failure_factory(request, state, reason)
            return ProbeResult(request.request_id, request.generation, request.description(), state=state, reason=reason)
        process = None
        pump = None
        done = threading.Event()
        output = {}
        state, reason = "error", "helper_failed"
        try:
            payload = request.to_bytes()
            with self._condition:
                if self._closed or version != self._version:
                    return failed("cancelled", "superseded")
            process = subprocess.Popen(self._command_factory(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            with self._condition:
                self._process = process
                self._counts["started"] += 1
                self._counts["active"] += 1
                self._counts["max_active"] = max(self._counts["max_active"], self._counts["active"])
            if self._on_spawn is not None:
                self._on_spawn(process)

            def exchange():
                try:
                    process.stdin.write(payload)
                    process.stdin.close()
                    output["data"] = process.stdout.read(MAX_WIRE_BYTES + 1)
                except (OSError, ValueError):
                    output["error"] = True
                finally:
                    done.set()
            pump = threading.Thread(target=exchange, name="path-preview-pipe", daemon=True)
            pump.start()
            until = time.monotonic() + self._deadline
            while True:
                with self._condition:
                    cancelled = self._closed or version != self._version
                if cancelled:
                    state, reason = "cancelled", "superseded"
                    break
                if time.monotonic() >= until:
                    state, reason = "timeout", "deadline"
                    break
                if done.is_set() and len(output.get("data", b"")) > MAX_WIRE_BYTES:
                    state, reason = "error", "response_too_large"
                    break
                if done.is_set() and process.poll() is not None:
                    if process.returncode == 0 and not output.get("error"):
                        raw = output.get("data", b"")
                        result = self._decode_response(raw) if self._decode_response is not None else ProbeResult.from_bytes(raw)
                        matches = (self._matches_response(request, result) if self._matches_response is not None else
                                   (result.request_id, result.generation, result.description) == (
                                       request.request_id, request.generation, request.description()))
                        if not matches:
                            return failed("error", "stale_or_invalid_response")
                        return result
                    break
                with self._condition:
                    self._condition.wait(.01)
        except Exception:
            # A launcher/protocol failure must not silently kill the sole service thread.
            state, reason = "error", "helper_failed"
        finally:
            if process is not None:
                if process.poll() is None:
                    try:
                        process.kill()              # original Popen HANDLE, never process-name/PID lookup
                        with self._condition:
                            self._counts["terminated"] += 1
                    except OSError:
                        pass
                try:
                    process.wait(timeout=.5)       # service thread only
                except subprocess.TimeoutExpired:
                    # Do not launch another helper while the owned process has unknown liveness.
                    with self._condition:
                        self._closed = True
                        self._pending = None
                if pump is not None:
                    pump.join(timeout=.2)          # never joins from a GUI method
                if done.is_set():
                    for pipe in (process.stdin, process.stdout):
                        try:
                            pipe.close()
                        except (OSError, ValueError):
                            pass
                with self._condition:
                    if process.poll() is not None:
                        self._process = None
                        self._counts["active"] -= 1
        return failed(state, reason)


class PathPreviewController(QObject):
    result_ready = Signal(object)
    _delivered = Signal(object)

    def __init__(self, parent=None, *, deadline=DEFAULT_DEADLINE_S, command_factory=None):
        super().__init__(parent)
        self._generation = 0
        self._closed = False
        self._delivered.connect(self._receive, Qt.QueuedConnection)
        self._service = _ProcessService(self._delivered.emit, deadline, command_factory)
        self.destroyed.connect(self._service.close)

    @property
    def generation(self):
        return self._generation

    def request(self, raw, platform_rule="", *, known_folder="", inspect_root=False):
        if self._closed:
            raise RuntimeError("path controller closed")
        self._generation += 1
        self._service.cancel()
        request = ProbeRequest(uuid.uuid4().hex, self._generation, raw, bool(inspect_root), platform_rule, known_folder)
        self._delivered.emit(ProbeResult(request.request_id, request.generation, request.description()))
        if inspect_root and request.description().kind in {"drive_root", "drive_path"}:
            self._service.submit(request)
        return self._generation

    def _receive(self, result):
        if not self._closed and result.generation == self._generation:
            self.result_ready.emit(result)

    def cancel(self):
        self._generation += 1
        self._service.cancel()

    def close(self):
        self._closed = True
        self._generation += 1
        self._service.close()

    def statistics(self):
        return self._service.statistics()
