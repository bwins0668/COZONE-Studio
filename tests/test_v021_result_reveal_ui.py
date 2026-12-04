"""Never dispatch a stale directory path to a default file handler; Shell actions are observers only."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtGui import QDesktopServices

from cozone.core import scheduler as S
from cozone.core.task_results import ResultHistory
from cozone.gui import result_reveal_controller as RRC
from tests import qt_helpers
from tests.test_v020_queue_ui import pump, seed, window as _window

window = _window


class FakeRevealController(QObject):
    """GUI-only observer, deliberately incapable of opening applications or spawning helpers."""
    result_ready = Signal(object)

    def __init__(self, parent=None, **_kwargs):
        super().__init__(parent)
        self.requests = []
        self._generation = 0
        self._active = None
        self._closed = False
        self.defer = False

    def _dispatch(self, path, kind):
        return 'requested'

    def request(self, path, kind='file', *, reveal=False):
        self._generation += 1
        generation = self._generation
        self._active = generation
        self.requests.append((str(path), kind, reveal))
        state = self._dispatch(str(path), kind) if reveal else 'unchecked'
        response = SimpleNamespace(request_id=f'observed-{generation}', generation=generation, path=str(path),
                                   kind=kind, state=state, reason='test_observer')
        def emit():
            if not self._closed and self._active == generation:
                self.result_ready.emit(response)
        if not self.defer:
            QTimer.singleShot(0, emit)
        return generation

    def cancel(self):
        self._active = None

    def close(self):
        self._closed = True
        self.cancel()

    def statistics(self):
        return dict(started=0, active=0, max_active=0, thread_alive=False)


@pytest.fixture(autouse=True)
def no_real_reveal(monkeypatch):
    monkeypatch.setattr(RRC, 'ResultRevealController', FakeRevealController)


@pytest.fixture(scope='module', autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.mark.parametrize('kind', ['file', 'folder'])
def test_stale_directory_replaced_by_exe_is_never_dispatched_to_a_default_file_handler(window, og_tmp, monkeypatch, kind):
    state = seed(window, 'stale-folder-exe', S.DONE)
    folder = og_tmp / 'folder.exe'
    folder.mkdir()
    path = folder / 'saved.bin' if kind == 'file' else folder
    if kind == 'file':
        path.write_bytes(b'known-original-file')
    state.result_history = ResultHistory().append_event(kind=kind, status='ok' if kind == 'file' else 'reported',
        path=str(path), message='', attempt='directory-replacement', at=1000.)
    generic = []
    monkeypatch.setattr(QDesktopServices, 'openUrl', lambda url: generic.append(Path(url.toLocalFile())) or True)
    expected = 'missing' if kind == 'file' else 'kind_changed'
    monkeypatch.setattr(FakeRevealController, '_dispatch', lambda self, target, target_kind: expected)
    dialog = window._open_task_results(state)
    dialog.check_button.click()
    assert pump(lambda: dialog._response is not None and dialog._response.state == 'present')
    assert dialog.open_button.isEnabled()
    if kind == 'file':
        path.unlink()
    folder.rmdir()  # Empty directory created by this fixture, never a user's directory.
    folder.write_bytes(b'MZ deliberately invalid, never execute this fixture')
    dialog.open_button.click()
    assert generic == [], 'stale directory confirmation reached the generic file/default-application handler'
    controller = window._result_reveal_controller
    assert controller.requests[-1] == (str(path), kind, True)
    assert pump(lambda: not dialog._revealing and dialog._response is None and not dialog.open_button.isEnabled())


def test_switching_same_path_records_and_reopening_keep_one_revealer_and_ignore_old_acknowledgements(window, og_tmp):
    state = seed(window, 'reveal-scope', S.DONE)
    path = og_tmp / 'same-record-path.bin'
    path.write_bytes(b'owned metadata only')
    for attempt in ('first-result', 'second-result'):
        state.result_history = state.result_history.append_event(kind='file', status='ok', path=str(path),
            message='', attempt=attempt, at=1000.)
    dialog = window._open_task_results(state)
    controller = window._result_reveal_controller
    assert controller.requests == []
    controller.defer = True
    dialog.check_button.click()
    assert pump(lambda: dialog._response is not None and dialog._response.state == 'present')
    dialog.open_button.click()
    old = SimpleNamespace(generation=dialog._reveal_generation, path=str(path), kind='file', state='requested')
    dialog.table.setCurrentCell(1, 0)
    controller.result_ready.emit(old)
    assert dialog.reveal_status.isHidden() and not dialog.open_button.isEnabled()
    dialog.check_button.click()
    assert pump(lambda: dialog._response is not None and dialog._response.state == 'present')
    dialog.open_button.click()
    old.generation = dialog._reveal_generation
    dialog.close()
    assert getattr(window, '_task_result_dialog', None) is None and not controller._closed
    controller.result_ready.emit(old)
    reopened = window._open_task_results(state)
    assert window._result_reveal_controller is controller
    assert reopened.reveal_status.isHidden() and not reopened.open_button.isEnabled()
    assert len(controller.requests) == 2
