"""Latest-only explicit path checks; all blocking process/pipe/OS work stays off the GUI thread."""
from __future__ import annotations

from pathlib import Path
import sys
import uuid

from PySide6.QtCore import QObject, Qt, QTimer, Signal

from ..core.result_probe import ResultProbeRequest, ResultProbeResponse
from ..core.task_results import absolute_result_path
from .path_preview_controller import DEFAULT_DEADLINE_S, _ProcessService


def helper_command():
    if getattr(sys, 'frozen', False):
        return [sys.executable, '--result-path-helper']
    return [sys.executable, '-I', '-B', '-X', 'utf8', str(Path(__file__).parents[1] / 'core/result_probe_worker.py')]


class ResultProbeController(QObject):
    result_ready = Signal(object)
    _delivered = Signal(object)

    def __init__(self, parent=None, *, deadline=DEFAULT_DEADLINE_S, command_factory=None, job=None):
        super().__init__(parent)
        self._generation = 0
        self._closed = False
        self._request = None
        self._request_ended = False
        self._delivered.connect(self._receive, Qt.QueuedConnection)
        self._service = _ProcessService(self._delivered.emit, deadline, command_factory or helper_command,
            failure_factory=ResultProbeResponse.failure, decode_response=ResultProbeResponse.from_bytes,
            matches_response=lambda request, response: response.matches(request),
            on_spawn=job.assign if job is not None else None)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._timeout)
        self.destroyed.connect(self._service.close)

    @property
    def generation(self):
        return self._generation

    def request(self, path, kind='file', *, inspect_path=False):
        if self._closed:
            raise RuntimeError('result controller closed')
        request = ResultProbeRequest(uuid.uuid4().hex, self._generation + 1, path, kind, inspect_path)
        request.to_bytes()  # pure validation, before replacing a valid outstanding request
        self._generation = request.generation
        self._request = request
        self._request_ended = False
        self._timer.stop()
        self._service.cancel()
        self._delivered.emit(ResultProbeResponse.failure(request, 'unchecked', 'not_requested'))
        if inspect_path:
            if absolute_result_path(path):
                self._service.submit(request)
                self._timer.start(max(1, int(self._service._deadline * 1000)))
            else:
                self._delivered.emit(ResultProbeResponse.failure(request, 'unsupported', 'unsupported_path'))
        return self._generation

    def _receive(self, response):
        if not self._closed and not self._request_ended and self._request is not None and response.matches(self._request):
            if response.state != 'unchecked':
                self._request_ended = True
                self._timer.stop()
            self.result_ready.emit(response)

    def _timeout(self):
        request = self._request
        if not self._closed and not self._request_ended and request is not None and request.inspect_path:
            # Popen itself can be delayed. End the UI request now; the sole service still owns and reaps
            # the original child when its handle returns. Timeout never claims that process cleanup is done.
            self._service.cancel()
            self._receive(ResultProbeResponse.failure(request, 'timeout', 'deadline'))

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
