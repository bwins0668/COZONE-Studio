"""v0.49 P5/P6 GUI 接线：探测后台排序回发布、录制按钮状态机（真实 Qt 调度，禁网）。"""
from __future__ import annotations

import threading
import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Signal
from PySide6.QtWidgets import QApplication, QWidget
import shiboken6

from cozone.core.media_discovery import make_candidate
from cozone.gui import media_capture_controller as C
from cozone.gui import media_capture_dialog as D
from cozone.gui import qthreads

PAGE = 'https://page.example.test/article'


@pytest.fixture(scope='module', autouse=True)
def app(request):
    from tests import qt_helpers
    return qt_helpers.qapp(request)


def pump(condition, timeout=4):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        if condition():
            return True
        time.sleep(.003)
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    return condition()


@pytest.fixture(autouse=True)
def reset_faults(monkeypatch):
    monkeypatch.setattr(C, '_CONTAINMENT_FAILURES', [])


@pytest.fixture
def controllers():
    owned = []

    def make(**kwargs):
        controller = C.MediaCaptureController(**kwargs)
        owned.append(controller)
        return controller

    yield make
    for controller in owned:
        controller.shutdown(2000)
        if shiboken6.isValid(controller):
            controller.deleteLater()
    assert pump(lambda: qthreads.orphans() == 0), 'all real test QThreads must exit'


def _candidates():
    return (make_candidate('https://cdn.example.test/a.mp4'),
            make_candidate('https://cdn.example.test/b.mp4'))


def test_start_probe_ranks_off_gui_and_republishes(controllers, monkeypatch):
    from cozone.core import media_sniff_probe as P
    controller = controllers()
    controller.reset(PAGE)
    assert controller.add_candidates(_candidates())
    gui_thread = threading.get_ident()
    seen = {}

    def fake_probe(candidates, *, proxy=None, check=None, timeout=12.0):
        seen['thread'] = threading.get_ident()
        check()
        return tuple(reversed(candidates))

    monkeypatch.setattr(P, 'probe_candidates', fake_probe)
    published = []
    controller.candidates_changed.connect(published.append)
    generation = controller.start_probe()
    assert generation is not None
    assert pump(lambda: not controller.busy)
    assert seen['thread'] != gui_thread
    assert controller.candidates == tuple(reversed(_candidates()))
    assert published and published[-1] == controller.candidates
    assert controller.state == 'finished'


def test_start_probe_guards_empty_and_busy(controllers):
    controller = controllers()
    errors = []
    controller.error.connect(errors.append)
    assert controller.start_probe() is None
    assert errors
    controller.reset(PAGE)
    controller.add_candidates(_candidates())
    controller._busy = True
    assert controller.start_probe() is None


def test_start_probe_cancel_is_not_a_fault(controllers, monkeypatch):
    from cozone.core import media_sniff_probe as P
    controller = controllers()
    controller.reset(PAGE)
    controller.add_candidates(_candidates())
    release = threading.Event()

    def slow_probe(candidates, *, proxy=None, check=None, timeout=12.0):
        while not release.is_set():
            check()
            time.sleep(.005)
        return tuple(candidates)

    monkeypatch.setattr(P, 'probe_candidates', slow_probe)
    controller.start_probe()
    pump(lambda: controller.busy)
    controller.cancel()
    release.set()
    assert pump(lambda: not controller.busy)
    assert controller.state == 'cancelled'
    assert not controller._containment_fault


class _FakeBrowser(QWidget):
    candidates_found = Signal(object)
    warning = Signal(str)
    page_changed = Signal(str)
    recording_progress = Signal(object)
    recording_saved = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.available = True
        self._recording = False
        self.started = 0
        self.stopped = 0

    @property
    def recording(self):
        return self._recording

    def start_recording(self):
        self._recording = True
        self.started += 1
        return True

    def stop_recording(self):
        self._recording = False
        self.stopped += 1
        self.recording_saved.emit([])
        return []

    def navigate(self, url):
        return True

    def refresh_capture(self):
        pass

    def stop(self):
        self._recording = False

    def close_capture(self):
        self._recording = False


@pytest.fixture
def dialogs(controllers):
    owned = []

    def make(**kwargs):
        kwargs.setdefault('controller', controllers())
        dialog = D.MediaCaptureDialog(**kwargs)
        owned.append(dialog)
        return dialog

    yield make
    for dialog in owned:
        dialog.close_capture()
        if shiboken6.isValid(dialog):
            dialog.deleteLater()
    QApplication.processEvents()


def test_probe_button_enabled_and_triggers_start_probe(dialogs, monkeypatch):
    dialog = dialogs(browser_supported=False)
    controller = dialog.controller
    controller.reset(PAGE)
    controller.add_candidates(_candidates())
    pump(lambda: dialog.probe_button.isEnabled())
    assert dialog.probe_button.isEnabled()
    calls = []
    monkeypatch.setattr(controller, 'start_probe', lambda: calls.append(1))
    dialog.probe_button.click()
    assert calls == [1]


def test_record_button_toggles_fake_browser(dialogs):
    dialog = dialogs(browser_supported=True, browser_factory=lambda parent=None: _FakeBrowser(parent))
    dialog.url_edit.setText(PAGE)
    dialog.open_in_browser()
    browser = dialog._browser
    assert isinstance(browser, _FakeBrowser)
    assert dialog.record_button.isEnabled()
    assert dialog.record_button.text() == '录制播放'
    dialog.record_button.click()
    assert browser.started == 1 and browser.recording
    assert dialog.record_button.text() == '停止录制'
    dialog.record_button.click()
    assert browser.stopped == 1 and not browser.recording
    assert dialog.record_button.text() == '录制播放'


def test_record_button_disabled_without_browser_session(dialogs):
    dialog = dialogs(browser_supported=True, browser_factory=lambda parent=None: _FakeBrowser(parent))
    assert not dialog.record_button.isEnabled()