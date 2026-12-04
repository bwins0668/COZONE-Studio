"""Offscreen exit-path regression (audit2 A1 main-window side / A4): the process must end with exit code 0.

Mirrors ``gui/app.run_gui`` (QApplication and MainWindow are locals of a function, ``quit_app`` fires from
inside the event loop, ``app.exec()`` returns, the function returns, ``sys.exit``) with a thread still busy
at that moment.  Unlike the other GUI scripts this one deliberately does *not* end with ``os._exit``: the
point is to let the destructors run, because that is where a QThread that is still running aborts the
process (``QThread: Destroyed while thread is still running``, exit code 0xC0000409).

    python -X utf8 tests/gui_scripts/exit_paths.py health       slow probe thread outlives _shutdown's wait
    python -X utf8 tests/gui_scripts/exit_paths.py dialog_esc   a dialog with a running worker is closed via Esc
"""
from __future__ import annotations

import sys
import time

import _env

OUT = _env.setup("og_exit_")
SCENARIO = sys.argv[1] if len(sys.argv) > 1 else "health"

from PySide6.QtCore import QThread, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

from cozone.core.settings import Settings  # noqa: E402
from cozone.gui import main_window as mw  # noqa: E402
from cozone.gui import mw_dialogs, mw_health  # noqa: E402
from cozone.gui.main_window import MainWindow  # noqa: E402

step = _env.step
mw.QMessageBox.question = lambda *a, **k: mw.QMessageBox.Yes


class SlowProbe:
    """A probe that ignores cancel() for a while (slow taskkill / cleanup on a loaded machine)."""

    def cancel(self):
        pass

    def run(self, platforms=None, progress=None):
        time.sleep(2.5)
        return {}


class _Loop(QThread):
    """A resident worker like thumbs._Worker: runs until told to finish (no stop() / cancel() of its own, so
    release_dialog cannot short-cut it: it has to wait, like for a thumbnail that is inside ffmpeg)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._done = False

    def run(self):
        while not self._done:
            time.sleep(0.02)

    def _finish(self):
        self._done = True


class BusyDialog(QDialog):
    """Stand-in for 已下载内容 / 维护: owns a running QThread and has no closeEvent cleanup for Esc."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.worker = _Loop(self)
        self.worker.start()
        self.shutdown_calls = 0

    def shutdown(self):
        self.shutdown_calls += 1
        QTimer.singleShot(600, self.worker._finish)    # winds down a little later, like a thumbnail in ffmpeg


def run_gui() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("COZONE")
    s = Settings.load()
    s.out_dir = OUT
    s.restore_tasks = False
    s.check_updates = False
    s.max_tasks = 0
    s.health_probe = SCENARIO == "health"
    s.minimize_to_tray = False
    w = MainWindow(s)
    w._set_paused(True)
    w._health_timer.stop()
    w._auto_timer.stop()
    step(f"window created; scenario {SCENARIO}")

    rec: dict = {}
    if SCENARIO == "health":
        mw_health.SHUTDOWN_PROBE_WAIT_MS = 300           # do not spend the real 8 s in the test
        w._make_health_probe = lambda busy_wait=0: SlowProbe()
        assert w._start_health_probe()
        t = w._health_thread
        assert w._health_running() and t.parent() is None
        orig_shutdown = w._shutdown

        def shutdown_and_record():
            rec["running_before"] = t.isRunning()
            t0 = time.monotonic()
            orig_shutdown()
            rec.update(dt=time.monotonic() - t0, running=t.isRunning(), orphans=len(mw_health._ORPHANS),
                       parent=t.parent() is None, ref=w._health_thread is None)

        w._shutdown = shutdown_and_record
        step("health probe running (no parent)")
    elif SCENARIO == "dialog_esc":
        dlg = BusyDialog(w)
        w._lib_dlg = dlg
        dlg.finished.connect(w._lib_closed)
        dlg.show()
        dlg.reject()                                      # Esc: finished fires, closeEvent does not
        app.processEvents()
        assert dlg.shutdown_calls == 1, "release_dialog must ask the dialog to shut down"
        assert dlg.worker.isRunning() and mw_dialogs.pending_dialogs() == 1, "not deleted while its thread runs"
        step("dialog rejected; worker still running, deletion deferred")
    else:
        raise SystemExit(f"unknown scenario {SCENARIO}")

    w.show()
    QTimer.singleShot(300, w.quit_app)
    t0 = time.monotonic()
    code = app.exec()
    step(f"app.exec() returned {code} after {time.monotonic() - t0:.2f}s")
    if SCENARIO == "health":
        step(f"after _shutdown: {rec}")
        assert rec["dt"] < 2.0, "_shutdown must not block on the probe beyond SHUTDOWN_PROBE_WAIT_MS"
        assert rec["running"] and rec["orphans"] == 1 and rec["parent"] and rec["ref"], \
            "the still-running probe thread must have been orphaned (kept alive, unparented), not destroyed"
    # what run_gui's finally does
    assert mw_dialogs.drain_pending_dialogs(15_000), "busy dialogs were not released"
    assert mw_health.drain_orphans(15_000), "orphaned threads did not finish"
    step("drained")
    return code


code = run_gui()
print("EXIT PATH OK", flush=True)
sys.stdout.flush()
sys.stderr.flush()
sys.exit(code)
