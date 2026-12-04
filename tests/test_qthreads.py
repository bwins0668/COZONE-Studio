"""gui/qthreads.py: the shared thread-lifetime recipe of the dialogs (audit2 A1-A4).

``release()`` never blocks and never lets a running QThread be destroyed: a finished thread is
``deleteLater``'d at once, a running one is unparented, kept in the orphan set and dropped from its
``finished`` signal; ``FnWorker`` runs ``fn(stop)`` and reports ``done(result, error)``; ``HealthWorker.detach()``
(health_dialog.py) is the hand-off the main window uses when its 3 s wait at exit runs out.

In-process, offscreen (tests/qt_helpers.py).  The crash itself is only observable in a child process - see
tests/test_dialog_lifetime.py - this file covers the bookkeeping."""
from __future__ import annotations

import time

import pytest
from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication

from cozone.gui import qthreads as QT
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _pump(cond, timeout=10.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    QApplication.processEvents()
    return cond()


def _alive(t) -> bool:
    """Still running after a short grace: ``finished`` can be delivered while ``isRunning()`` is still
    True for a moment (the thread is leaving run()), which made this flaky under parallel load."""
    try:
        if t.isRunning():
            t.wait(2000)
        return t.isRunning()
    except RuntimeError:
        return False


class _Sleeper(QThread):
    def __init__(self, seconds: float, parent=None):
        super().__init__(parent)
        self.seconds = seconds

    def run(self):
        time.sleep(self.seconds)


def test_release_running_thread_becomes_orphan_until_finished():
    from PySide6.QtCore import QObject

    owner = QObject()
    t = _Sleeper(0.4, owner)
    t.start()
    assert t.parent() is owner and t.isRunning()
    before = QT.orphans()
    t0 = time.monotonic()
    assert QT.release(t) is False and time.monotonic() - t0 < 0.1, "release never waits"
    assert t.parent() is None and QT.orphans() == before + 1
    del owner                                           # the owner may go away now: the thread is not its child
    assert _pump(lambda: QT.orphans() == before, 10), "dropped from finished"
    assert not _alive(t)


def test_release_finished_or_none_is_immediate():
    assert QT.release(None) is True
    t = _Sleeper(0.0)
    t.start()
    assert t.wait(5000)
    before = QT.orphans()
    assert QT.release(t) is True and QT.orphans() == before
    QApplication.processEvents()


def test_wait_orphans_blocks_until_done_and_honours_the_budget():
    t = _Sleeper(0.5)
    t.start()
    QT.release(t)
    t0 = time.monotonic()
    assert QT.wait_orphans(50) is False and time.monotonic() - t0 < 0.4, "budget spent, still running"
    assert QT.wait_orphans(5000) is True
    QApplication.processEvents()
    assert _pump(lambda: QT.orphans() == 0, 5)
    assert QT.wait_orphans(10) is True, "nothing to wait for"


def test_fnworker_result_error_and_cancel():
    got: list = []
    w = QT.FnWorker(lambda stop: ("ok", stop()))
    w.done.connect(lambda r, e: got.append((r, e)))
    w.start()
    assert _pump(lambda: bool(got), 10) and got == [(("ok", False), None)]
    assert w.wait(5000)
    got.clear()
    bad = QT.FnWorker(lambda stop: 1 / 0)
    bad.done.connect(lambda r, e: got.append((r, e)))
    bad.start()
    assert _pump(lambda: bool(got), 10)
    assert got[0][0] is None and got[0][1].startswith("ZeroDivisionError")
    assert bad.wait(5000)
    # cancel(): the function sees stop() flip and may return early
    seen: list = []

    def poll(stop):
        t0 = time.monotonic()
        while not stop() and time.monotonic() - t0 < 10:
            time.sleep(0.01)
        seen.append(stop())
        return "stopped"

    c = QT.FnWorker(poll)
    c.start()
    time.sleep(0.1)
    assert not c.cancelled
    c.cancel()
    assert c.cancelled and c.wait(5000) and seen == [True]
    for t in (w, bad, c):
        t.deleteLater()
    QApplication.processEvents()


def test_health_worker_detach_hands_the_thread_over(monkeypatch):
    """A4 hand-off for the main window: after cancel() the probe may still take a few seconds (taskkill,
    busy_wait, rmtree); detach() disconnects the result signals, unparents the thread and lets it end on
    its own instead of the window waiting - or being destroyed over it."""
    from PySide6.QtCore import QObject

    from cozone.gui.health_dialog import HealthWorker

    class SlowProbe:
        def __init__(self):
            self.cancelled = False

        def cancel(self):
            self.cancelled = True

        def run(self, platforms=None, progress=None):
            t0 = time.monotonic()
            while not self.cancelled and time.monotonic() - t0 < 10:
                time.sleep(0.01)
            time.sleep(0.3)                                 # the slow tail after cancel()
            return {}

    window = QObject()
    results: list = []
    t = HealthWorker(SlowProbe(), ["x"], window)
    t.results_ready.connect(lambda r: results.append(r))
    t.start()
    time.sleep(0.1)
    t.cancel()
    assert not t.wait(50), "the tail outlives a short wait (what _shutdown sees)"
    before = QT.orphans()
    assert t.detach() is False
    assert t.parent() is None and QT.orphans() == before + 1
    del window
    assert _pump(lambda: QT.orphans() == before, 10)
    assert results == [], "results of a detached run never reach the (gone) window"
    assert not _alive(t)
