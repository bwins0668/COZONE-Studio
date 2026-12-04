"""Shared bits for the GUI test modules that run Qt *inside* the pytest process
(test_gui_tray_filter / test_settings_unattended / test_library_dialog).

Why in-process at all: these modules drive many small interactions on one ``MainWindow`` and
assert on live widget state, which a child-process script (tests/gui_scripts) cannot expose.
Why the hard exit: Qt's teardown hangs without an event loop once QtWebEngine has been imported,
so after the *whole session* finished (and pytest has printed its summary) the process ends with
pytest's exit code (:func:`end_process`: TerminateProcess on Windows, else ``os._exit``), after the pending
``deleteLater`` deletions were carried out (:func:`flush_deferred_deletes`).  Coverage keeps its data because
``coverage run`` is started with ``--rcfile`` ``patch = _exit`` (see tests/README.md) or because the data is saved
before unconfigure by the ``pytest_sessionfinish`` hook below.

Import this module only from test modules that need a QApplication; conftest.py itself never
imports PySide6, so the non-GUI part of the suite stays Qt-free.
"""
from __future__ import annotations

import os
import sys

import pytest

PLUGIN_NAME = "og_hard_exit"


class HardExit:
    """Skip Qt teardown but keep pytest's exit code; flush coverage first when it is active."""

    code = 0

    def pytest_sessionfinish(self, session, exitstatus):
        self.code = int(exitstatus)
        cov = sys.modules.get("coverage")
        if cov is not None:
            try:
                cur = cov.Coverage.current()
                if cur is not None:
                    cur.stop()
                    cur.save()
            except Exception:  # noqa: BLE001
                pass

    @pytest.hookimpl(trylast=True)
    def pytest_unconfigure(self, config):
        flush_deferred_deletes()
        sys.stdout.flush()
        sys.stderr.flush()
        end_process(self.code)


def end_process(code: int) -> None:
    """End this process now with ``code``.  On Windows through TerminateProcess: ``os._exit`` (ExitProcess) still runs
    the DLLs' detach code, where shiboken's binding manager deletes the widgets that are still alive - a ``destroyed``
    signal of one of them then crashed the process (0xC0000005) after every test had passed.  Under coverage (its
    ``patch = _exit`` saves the data in ``os._exit``) and elsewhere: ``os._exit``."""
    if sys.platform == "win32" and "coverage" not in sys.modules:
        try:
            import ctypes

            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            k32.TerminateProcess.argtypes = (ctypes.c_void_p, ctypes.c_uint)
            k32.TerminateProcess(k32.GetCurrentProcess(), int(code) & 0xFFFFFFFF)
        except Exception:  # noqa: BLE001 - leaving is what matters now
            pass
    os._exit(code)


def flush_deferred_deletes() -> None:
    """Delete the QObjects whose ``deleteLater()`` never met an event loop (dialogs and menus the tests closed).  Left
    pending, Qt's / PySide's teardown inside ``os._exit`` trips over them: the process then ends with 0xC0000409 or
    0xC0000005 after every test passed, at random."""
    qc = sys.modules.get("PySide6.QtCore")
    if qc is None:
        return
    try:
        if qc.QCoreApplication.instance() is not None:
            qc.QCoreApplication.sendPostedEvents(None, qc.QEvent.DeferredDelete)
    except Exception:  # noqa: BLE001 - leaving is what matters now
        pass


_PRISTINE = None   # (style name, palette, style sheet, font) of the shared QApplication before any test themed it
_SHEET_ANCHOR = None   # the hidden widget of keep_style_sheet_caches()


def keep_style_sheet_caches() -> None:
    """Keep Qt's style sheet caches for the whole session: one hidden widget with a style sheet of its own.

    Qt drops its style sheet caches together with the last QStyleSheetStyle, i.e. when the application style sheet
    is removed (the reset in :func:`qapp`) while no widget has a style sheet of its own.  A widget that was styled
    but never polished (a control of a dialog that was never shown) keeps Qt::WA_StyleSheet through that, so the new
    caches are never told when it is deleted.  The next application style sheet change (``theme.apply``) then walks
    the deleted widget: an access violation or "Fatal Python error: Aborted" in a later, unrelated test."""
    global _SHEET_ANCHOR
    if _SHEET_ANCHOR is None:
        from PySide6.QtWidgets import QWidget

        w = QWidget()
        w.setObjectName("og_style_sheet_anchor")
        w.setStyleSheet("#og_style_sheet_anchor { }")
        _SHEET_ANCHOR = w


def qapp(request, reset: bool = True):
    """Register the hard-exit plugin once and return the (shared) QApplication.

    The QApplication is shared by every in-process GUI module of the session (of one xdist worker), so what
    one module sets globally -- ``gui.app.apply_theme`` switches to Fusion + a palette + QSS -- would leak into
    the next and make layout assertions depend on module order (``test_gui_tray_filter``'s toolbar width passed
    after some modules and failed after test_theme, i.e. differently per xdist worker).  Every call puts style,
    palette, style sheet and font back to the state the QApplication had when it was created (with Qt's style
    sheet caches kept, :func:`keep_style_sheet_caches`); ``reset=False`` leaves them as they are (the conftest's
    bootstrap wrapper, when the application still looks as its last bootstrap left it)."""
    from PySide6.QtGui import QFont, QPalette
    from PySide6.QtWidgets import QApplication

    global _PRISTINE
    pm = request.config.pluginmanager
    if not pm.has_plugin(PLUGIN_NAME):
        pm.register(HardExit(), PLUGIN_NAME)
    app = QApplication.instance() or QApplication(sys.argv)
    keep_style_sheet_caches()
    if _PRISTINE is None:
        _PRISTINE = (app.style().name(), QPalette(app.palette()), app.styleSheet(), QFont(app.font()))
    elif reset:
        style, palette, sheet, font = _PRISTINE
        if app.styleSheet() != sheet:
            app.setStyleSheet(sheet)
        if app.style().name() != style:
            app.setStyle(style)
        if app.palette() != palette:
            app.setPalette(palette)
        if app.font() != font:
            app.setFont(font)
    return app


def silence_message_boxes(*modules) -> None:
    """Replace QMessageBox & Studio modal helpers in the given GUI modules: never block on a modal."""
    for m in modules:
        box = getattr(m, "QMessageBox", None)
        if box is not None:
            box.information = lambda *a, **k: None
            box.warning = lambda *a, **k: None
            box.question = lambda *a, _yes=box.Yes, **k: _yes
        if hasattr(m, "studio_alert"):
            m.studio_alert = lambda *a, **k: None
        if hasattr(m, "studio_confirm"):
            m.studio_confirm = lambda *a, **k: True
        if hasattr(m, "studio_prompt"):
            m.studio_prompt = lambda *a, **k: ("", False)
