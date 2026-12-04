"""v0.16 harness (tests/qt_helpers.py, ``keep_style_sheet_caches``): Qt's style sheet caches outlive the pristine reset.

``qt_helpers.qapp`` removes the application style sheet at every GUI module start (the pristine reset) and the
conftest's ``theme.bootstrap`` sets it again.  Without a widget that has a style sheet of its own, the removal ends
Qt's style sheet caches.  A widget that was styled but never polished (a control of a dialog that was never shown)
keeps Qt::WA_StyleSheet through that, so the new caches never hear of its deletion, and the next application style
sheet change walks the deleted widget: the xdist worker died in ``theme.apply`` in a later, unrelated test.  The
sequence runs in a child process; without the fix the child dies and the test fails.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MARKER = "OG-SHEET-CACHES-OK"

CHILD = r'''
import ctypes
import os

import shiboken6
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QStyle, QVBoxLayout

from tests import qt_helpers


class _Plugins:
    def has_plugin(self, name):
        return True


class _Config:
    pluginmanager = _Plugins()


class _Request:                                  # what qapp() reads of a pytest request
    config = _Config()


CSS = "QComboBox { padding: 2px; }"
crt = ctypes.CDLL("ucrtbase")
crt.malloc.restype = ctypes.c_void_p
crt.malloc.argtypes = [ctypes.c_size_t]
crt._msize.restype = ctypes.c_size_t
crt._msize.argtypes = [ctypes.c_void_p]
app = qt_helpers.qapp(_Request())                # the first GUI module
app.setStyleSheet(CSS)                           # (the conftest's theme.bootstrap)
taken = []
for r in range(3):
    d = QDialog()
    cb = QComboBox(d)
    QVBoxLayout(d).addWidget(cb)
    cb.style().pixelMetric(QStyle.PM_DefaultFrameWidth, None, cb)    # styled, never polished
    qt_helpers.qapp(_Request())                  # the next module: the pristine reset removes the sheet ...
    app.setStyleSheet(CSS)                       # ... and the bootstrap sets it again
    cb.style().pixelMetric(QStyle.PM_DefaultFrameWidth, None, cb)
    addr = int(shiboken6.getCppPointer(cb)[0])
    size = crt._msize(ctypes.c_void_p(addr))
    del cb
    shiboken6.delete(d)
    del d
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(20000):                       # the deleted combo box's heap block back, zeroed: a use of the
        b = crt.malloc(size)                     # dead pointer then reads garbage and never passes by luck
        taken.append(b)
        if b == addr:
            ctypes.memset(b, 0, size)
            break
    app.setStyleSheet(CSS + " QLabel { margin: %dpx; }" % r)          # theme.apply: Qt walks its styled widgets
print("OG-SHEET-CACHES-OK", flush=True)
os._exit(0)
'''


def test_a_widget_deleted_after_the_pristine_reset_is_never_walked(child_env, og_tmp):
    env = child_env(og_tmp / "appdata")
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", CHILD], cwd=str(ROOT), env=env, capture_output=True,
                       timeout=120)
    out = p.stdout.decode("utf-8", "replace")
    err = p.stderr.decode("utf-8", "replace")
    assert p.returncode == 0 and MARKER in out, f"exit code {p.returncode:#x}\n{out}\n{err[-3000:]}"


# ---------------------------------------------------------------- the hard exit (tests/qt_helpers.py, end_process)
EXIT_MODULE = r'''
import os
import sys

import pytest
from PySide6.QtWidgets import QDialog, QLabel, QVBoxLayout

from tests import qt_helpers

_real_exit = os._exit


def _told_exit(code):
    sys.stdout.write("OG-OS-EXIT\n")
    sys.stdout.flush()
    _real_exit(code)


os._exit = _told_exit
KEEP = []


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def test_leaves_widgets_alive(app):
    for _ in range(20):
        d = QDialog()
        QVBoxLayout(d).addWidget(QLabel("x"))
        d.destroyed.connect(lambda *_: None)          # (a Python slot on destroyed)
        KEEP.append(d)
    assert OUTCOME
'''


@pytest.mark.parametrize("outcome, code", [("True", 0), ("False", 1)])
def test_the_hard_exit_keeps_the_exit_code_and_runs_no_detach_code(child_env, og_tmp, outcome, code):
    """The session ends through TerminateProcess on Windows (no DLL detach code, where shiboken deleted the widgets
    still alive and a ``destroyed`` signal crashed the process after every test passed), with pytest's exit code."""
    mod = og_tmp / f"test_og_hard_exit_{code}.py"
    mod.write_text(EXIT_MODULE.replace("OUTCOME", outcome), "utf-8")
    env = child_env(og_tmp / "appdata")
    p = subprocess.run([sys.executable, "-X", "utf8", "-m", "pytest", str(mod), "-q", "-p", "no:cacheprovider",
                        "--rootdir", str(og_tmp)], cwd=str(og_tmp), env=env, capture_output=True, timeout=180)
    out = p.stdout.decode("utf-8", "replace")
    assert p.returncode == code, f"exit code {p.returncode:#x}\n{out}\n{p.stderr.decode('utf-8', 'replace')[-2000:]}"
    assert ("1 passed" if code == 0 else "1 failed") in out, out
    assert ("OG-OS-EXIT" in out) is (sys.platform != "win32"), "Windows: TerminateProcess, never os._exit"
