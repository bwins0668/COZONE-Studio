"""v0.16 harness (tests/conftest.py, pytest_runtest_setup / pytest_runtest_teardown): once a QApplication exists, the
garbage collector never starts on its own while a test runs, on any thread.  A widget left in a reference cycle is
deleted after its test, on the main thread - never by a collection on a worker thread (PySide then queues the C++
deletes for the main thread, and a widget Qt reparented behind PySide's back is deleted twice) and never by one that
started inside Qt's walk over the widgets (the theme re-apply).
"""
from __future__ import annotations

import gc
import threading
import weakref

import pytest
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QVBoxLayout

from tests import qt_helpers

_GONE: list[str] = []
_MADE: list[str] = []


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _gone(*_args) -> None:
    _GONE.append("dialog")


def _dialog_in_a_cycle() -> QDialog:
    d = QDialog()
    d.me = d                                       # only the cyclic garbage collector can free it
    QVBoxLayout(d).addWidget(QLabel("x"))
    return d


def test_no_automatic_collection_while_a_gui_test_runs(app):
    assert QApplication.instance() is app
    assert not gc.isenabled()


def test_a_dialog_left_in_a_cycle_lives_until_its_test_ends(app):
    _GONE.clear()
    d = _dialog_in_a_cycle()
    d.destroyed.connect(_gone)
    del d
    junk = [[] for _ in range(50_000)]             # far past every automatic threshold
    del junk
    assert _GONE == [], "an automatic collection deleted the dialog in the middle of the test"
    _MADE.append("dialog")


def test_the_cycle_was_collected_after_the_previous_test(app):
    if not _MADE:
        pytest.skip("checks what the previous test of this module left behind")
    assert _GONE == ["dialog"]
    assert not gc.isenabled()


def test_a_worker_thread_never_collects_a_dialog(app):
    ref = weakref.ref(_dialog_in_a_cycle())        # (the dialog is garbage at once)
    t = threading.Thread(target=lambda: [[] for _ in range(50_000)])   # a worker thread that allocates a lot
    t.start()
    t.join()
    assert ref() is not None, "a collection on the worker thread freed the dialog's wrapper"
