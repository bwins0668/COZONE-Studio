"""Latest-only explicit reveal requests; native Shell work belongs to a separate helper.

An unchecked request starts no process and performs no filesystem inspection. A
``requested`` response only reports that the helper requested the native action;
it never proves that Explorer opened or that the recorded content is complete.
"""
from __future__ import annotations

from pathlib import Path
import sys
import uuid

from PySide6.QtCore import QObject, Qt, QTimer, Signal

from ..core.result_reveal import RevealRequest, RevealResponse
from ..core.task_results import absolute_result_path
from .path_preview_controller import DEFAULT_DEADLINE_S, _ProcessService


def helper_command():
    if getattr(sys, 'frozen', False):
        return [sys.executable, '--result-reveal-helper']
    return [sys.executable, '-I', '-B', '-X', 'utf8',
            str(Path(__file__).parents[1] / 'core/result_reveal_worker.py')]


class ResultRevealController(QObject):
    result_ready = Signal(object)
    _delivered = Signal(object)

    def __init__(self, parent=None, *, deadline=DEFAULT_DEADLINE_S, command_factory=None,
                 job=None, assign_job=None):
        super().__init__(parent)
        if job is not None and assign_job is not None:
            raise ValueError('pass job or assign_job, not both')
        self._generation = 0
        self._closed = False
        self._request = None
        self._request_ended = False
        self._delivered.connect(self._receive, Qt.QueuedConnection)
        self._service = _ProcessService(
            self._delivered.emit, deadline, command_factory or helper_command,
            failure_factory=RevealResponse.failure, decode_response=RevealResponse.from_bytes,
            matches_response=lambda request, response: response.matches(request),
            on_spawn=assign_job if assign_job is not None else job.assign if job is not None else None)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._timeout)
        self.destroyed.connect(self._service.close)

    @property
    def generation(self):
        return self._generation

    def request(self, path, kind='file', *, reveal=False):
        if self._closed:
            raise RuntimeError('result reveal controller closed')
        request = RevealRequest(uuid.uuid4().hex, self._generation + 1, path, kind, reveal)
        request.to_bytes()  # Validate before replacing a valid outstanding request.
        self._generation = request.generation
        self._request = request
        self._request_ended = False
        self._timer.stop()
        self._service.cancel()
        self._delivered.emit(RevealResponse.failure(request, 'unchecked', 'not_requested'))
        if reveal:
            if absolute_result_path(path):
                self._service.submit(request)
                self._timer.start(max(1, int(self._service._deadline * 1000)))
            else:
                self._delivered.emit(RevealResponse.failure(request, 'unsupported', 'unsupported_path'))
        return self._generation

    def _receive(self, response):
        if (not self._closed and not self._request_ended and self._request is not None
                and response.matches(self._request)):
            if response.state != 'unchecked':
                self._request_ended = True
                self._timer.stop()
            self.result_ready.emit(response)

    def _timeout(self):
        request = self._request
        if not self._closed and not self._request_ended and request is not None and request.reveal:
            # Include launch time even while Popen has not returned its original handle. The service retains
            # ownership and reaps that child later; a timeout proves neither native success nor completed cleanup.
            self._service.cancel()
            self._receive(RevealResponse.failure(request, 'timeout', 'deadline'))

    def cancel(self):
        self._generation += 1
        self._request = None
        self._request_ended = True
        self._timer.stop()
        self._service.cancel()

    def close(self):
        self._closed = True
        self._generation += 1
        self._request = None
        self._request_ended = True
        self._timer.stop()
        self._service.close()

    def statistics(self):
        return self._service.statistics()
