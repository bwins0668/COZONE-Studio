"""DRAFT: explicit-only, latest-context local kernel checks on owned child handles."""
from __future__ import annotations

from pathlib import Path
from dataclasses import replace
import math
import sys
import uuid

from PySide6.QtCore import QObject, Qt, QTimer, Signal

from ..core.local_kernel_check import KernelCheckContext, KernelSourcePin, LocalKernelCheckRequest, LocalKernelCheckResponse
from .path_preview_controller import _ProcessService


def helper_command():
    if getattr(sys, "frozen", False):
        return [sys.executable, "--local-kernel-check-helper"]
    return [sys.executable, "-I", "-B", "-X", "utf8",
            str(Path(__file__).parents[1] / "core/local_kernel_check_worker.py")]


class _KernelService(_ProcessService):
    def __init__(self, callback, deadline, command_factory, job):
        super().__init__(callback, 2.0, command_factory,
            failure_factory=LocalKernelCheckResponse.failure, decode_response=LocalKernelCheckResponse.from_bytes,
            matches_response=lambda request, response: response.matches(request),
            on_spawn=job.assign if job is not None else None)
        # Explicit, heavier local imports have their own bound. No changes to
        # path/metadata helper defaults, commands, payloads or permissions.
        value = float(deadline)
        if not math.isfinite(value):
            raise ValueError("deadline")
        self._deadline = max(.1, min(15.0, value))


class LocalKernelController(QObject):
    result_ready = Signal(object)
    _delivered = Signal(object)

    def __init__(self, parent=None, *, deadline=10.0, command_factory=None, job=None):
        super().__init__(parent)
        self._generation = 0
        self._context = None
        self._request = None
        self._owner_context = None
        self._ended = True
        self._closed = False
        self._delivered.connect(self._receive, Qt.QueuedConnection)
        self._service = _KernelService(self._delivered.emit, deadline, command_factory or helper_command, job)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._timeout)
        self.destroyed.connect(self._service.close)

    @property
    def generation(self):
        return self._generation

    @property
    def context(self):
        return self._context

    @property
    def busy(self):
        return self._request is not None and self._request.check and not self._ended

    def set_context(self, context):
        """Pure cached snapshot binding; call on platform/window/source/evidence change."""
        if self._closed:
            raise RuntimeError("kernel controller closed")
        if not isinstance(context, KernelCheckContext):
            raise ValueError("context")
        context.validate()  # no filesystem/kernel import on GUI
        if context != self._context:
            self.cancel()
            self._context = context

    def request(self, context, *, check=False):
        if type(check) is not bool:
            raise ValueError("check")
        if check and self._service.statistics()["closed"]:
            raise RuntimeError("local kernel service unavailable; reopen settings")
        self.set_context(context)
        request = LocalKernelCheckRequest(uuid.uuid4().hex, self._generation + 1, context, check, "snapshot")
        request.to_bytes()  # validate before replacing an outstanding valid request
        self._generation = request.generation
        self._request, self._ended = request, False
        self._owner_context = context
        self._timer.stop()
        self._service.cancel()
        self._delivered.emit(LocalKernelCheckResponse.failure(request, "unchecked", "not_requested"))
        if check:
            self._service.submit(request)
            self._timer.start(max(1, round(self._service._deadline * 1000)))
        return self._generation

    def _receive(self, response):
        if self._closed or self._ended or self._request is None:
            return
        if self._context != self._owner_context or not response.matches(self._request):
            return
        if self._request.phase == "snapshot" and response.state == "passed":
            response = LocalKernelCheckResponse.failure(self._request, "error", "wrong_phase")
        if response.state == "snapshot":
            if self._request.phase != "snapshot":
                self._receive(LocalKernelCheckResponse.failure(self._request, "error", "wrong_phase"))
                return
            pins = tuple(KernelSourcePin(o.name, o.origin, o.fingerprint, o.source) for o in response.observations)
            context = replace(self._owner_context, pins=pins, record_sha256=response.record_sha256)
            request = LocalKernelCheckRequest(uuid.uuid4().hex, self._generation, context, True, "check")
            request.to_bytes()
            self._request = request
            self._service.submit(request)  # same total GUI deadline, no concurrent original handles
            return
        if response.state != "unchecked":
            self._ended = True
            self._timer.stop()
        self.result_ready.emit(response)

    def _timeout(self):
        if not self._closed and not self._ended and self._request is not None and self._request.check:
            self._service.cancel()  # original late Popen handle is still reaped by its service
            self._receive(LocalKernelCheckResponse.failure(self._request, "timeout", "deadline"))

    def cancel(self):
        self._generation += 1
        self._request, self._ended = None, True
        self._context = None
        self._owner_context = None
        self._timer.stop()
        self._service.cancel()

    def cancel_if_generation(self, generation):
        if generation == self._generation:
            self.cancel()

    def close(self):
        if not self._closed:
            self.cancel()
            self._closed = True
            self._service.close()

    def statistics(self):
        return self._service.statistics()

    def owns_response(self, response):
        return (not self._closed and self._request is not None and self._context == self._owner_context
                and response.matches(self._request))
