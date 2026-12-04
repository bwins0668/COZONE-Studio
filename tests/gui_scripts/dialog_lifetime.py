"""Crash-class regression for audit2 A1 / A2 / A3: a dialog that owns QThreads is closed (Esc / reject,
× / close, accept) or deleted while a thread still runs, then the process exits *normally*.

Qt aborts the process (exit 0xC0000409, "QThread: Destroyed while thread '' is still running") when a
QThread is destroyed while running - so this has to be a child process whose exit code is checked, and it
must end with a real ``sys.exit`` (not ``os._exit``) so interpreter teardown runs too.  Run by
tests/test_dialog_lifetime.py; ``python -X utf8 tests/gui_scripts/dialog_lifetime.py [scenario]`` standalone
(no argument = every scenario in sequence; the last "..": line tells where it died).

Scenarios (each simulates a slow worker with a gate instead of a real slow disk / ffmpeg):
  lib_esc_idle_worker    grid shown, thumbnail worker alive and idle, Esc, deleteLater            (A1)
  lib_esc_query_running  query thread stuck (locked DB), Esc, deleteLater                           (A1)
  lib_esc_scan_running   重建索引 running, Esc, deleteLater                                           (A1)
  lib_close_busy_worker  thumbnail being generated for > 2 s, close(), deleteLater                  (A2)
  lib_close_busy_ffmpeg  frame extraction in a (fake) ffmpeg process, close(): killed at once      (A2)
  maint_esc_busy_worker  维护 opened (statistics walk running), Esc, deleteLater                     (A3)
  maint_close_busy_worker same with close()                                                          (A3)
  cookie_esc_busy        Cookie 状态 Esc while the files are being read                              (B3)
  viewer_esc_busy_decode 大图浏览 (v0.9) Esc while a picture is being decoded, then the library deleted
  viewer_close_busy_ffmpeg 大图浏览 extracting a video frame in a (fake) ffmpeg, the library closed: killed at once
  exit_with_orphans      the interpreter exits while released threads still run (atexit drains them)
"""
from __future__ import annotations

import sys
import time

import _env

OUT = _env.setup("og_dlg_life_")

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from cozone.core.library import Library  # noqa: E402
from cozone.core.settings import Settings  # noqa: E402
from cozone.gui import cookie_dialog as CD  # noqa: E402
from cozone.gui import library_dialog as LD  # noqa: E402
from cozone.gui import maintenance_dialog as MD  # noqa: E402
from cozone.gui import qthreads as QT  # noqa: E402
from cozone.gui import thumbs as T  # noqa: E402

step = _env.step
app = QApplication(sys.argv)
GATE = {"open": False}


def pump(seconds: float, cond=None) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < seconds:
        QApplication.processEvents()
        if cond is not None and cond():
            return True
        time.sleep(0.01)
    QApplication.processEvents()
    return cond() if cond is not None else True


def run_deferred_deletes(ms: int = 300) -> None:
    """Spin a real event loop so deleteLater() is honoured (like the application's own loop)."""
    QTimer.singleShot(ms, app.quit)
    app.exec()


def wait_gate(stop=None, limit: float = 20.0) -> None:
    t0 = time.monotonic()
    while not GATE["open"] and not (stop and stop()) and time.monotonic() - t0 < limit:
        time.sleep(0.02)


def small_library(name: str) -> tuple[Library, str]:
    import os
    from pathlib import Path

    dl = Path(OUT) / name / "instagram" / "nasa"
    dl.mkdir(parents=True, exist_ok=True)
    for i in range(3):
        img = QImage(64, 48, QImage.Format_RGB32)
        img.fill(0xFF336699)
        img.save(str(dl / f"2024010{i}_ID{i}_1.jpg"), "JPEG")
    (dl / "20240109_VID_1.mp4").write_bytes(b"m" * 4000)
    lib = Library(Path(OUT) / f"{name}.db")
    lib.scan(Path(OUT) / name)
    return lib, os.path.join(OUT, name)


def open_grid(lib, dl) -> LD.LibraryDialog:
    dlg = LD.LibraryDialog(lib, dl)
    dlg.show()
    assert dlg.wait_idle(10)
    dlg.set_view(LD.VIEW_GRID)
    pump(0.3, lambda: dlg.grid_model.requested > 0)
    if dlg.grid_model.requested == 0:                     # offscreen did not paint: ask the way the view would
        for row in dlg.rows:
            dlg.grid_model.pixmap_for(row)
    assert pump(5, lambda: dlg.loader.running)
    return dlg


def finish_dialog(dlg, how: str) -> None:
    dlg.finished.connect(dlg.deleteLater)                  # exactly what MainWindow._lib_closed does
    t0 = time.monotonic()
    getattr(dlg, how)()
    took = time.monotonic() - t0
    assert took < 1.0, f"{how}() blocked for {took:.2f}s"
    run_deferred_deletes()                                 # the dialog is destroyed here


# ---------------------------------------------------------------- scenarios
def lib_esc_idle_worker():
    lib, dl = small_library("idle")
    dlg = open_grid(lib, dl)
    dlg.loader.wait_idle(20)
    assert dlg.loader.running, "worker alive and idle"
    finish_dialog(dlg, "reject")
    assert pump(10, lambda: QT.orphans() == 0)
    lib.close()


def lib_esc_query_running():
    lib, dl = small_library("query")
    dlg = LD.LibraryDialog(lib, dl)
    dlg.show()
    assert dlg.wait_idle(10)
    real = lib.search
    lib.search = lambda *a, **k: (wait_gate(), real(*a, **k))[1]
    GATE["open"] = False
    dlg.refresh()
    pump(0.2)
    assert len(dlg._queries) == 1 and dlg._queries[0].isRunning()
    finish_dialog(dlg, "reject")
    assert QT.orphans() == 1
    GATE["open"] = True
    assert pump(10, lambda: QT.orphans() == 0)
    lib.search = real
    lib.close()


def lib_esc_scan_running():
    lib, dl = small_library("scan")
    real = lib.scan

    def slow_scan(root, progress_cb=None, stop=None):
        wait_gate(stop)
        return real(root, progress_cb=progress_cb, stop=stop)

    lib.scan = slow_scan
    dlg = LD.LibraryDialog(lib, dl)
    dlg.show()
    assert dlg.wait_idle(10)
    GATE["open"] = False
    dlg.rebuild()
    pump(0.2)
    assert dlg._scan is not None and dlg._scan.isRunning()
    finish_dialog(dlg, "reject")
    assert pump(10, lambda: QT.orphans() == 0), "cancel() ends the scan"
    lib.scan = real
    lib.close()


def lib_close_busy_worker():
    real = T.get_thumbnail

    def slow(src, ffmpeg=None):
        wait_gate()
        return real(src, ffmpeg=ffmpeg)

    T.get_thumbnail = slow
    GATE["open"] = False
    lib, dl = small_library("busy")
    dlg = open_grid(lib, dl)
    pump(0.3)
    assert dlg.loader._worker._current is not None, "a thumbnail is being generated"
    finish_dialog(dlg, "close")
    assert QT.orphans() == 1
    GATE["open"] = True
    assert pump(10, lambda: QT.orphans() == 0)
    T.get_thumbnail = real
    lib.close()


def lib_close_busy_ffmpeg():
    T.find_ffmpeg = lambda: sys.executable
    T._ffmpeg_cmd = lambda exe, ss, path, vf, out: [exe, "-c", "import time; time.sleep(60)"]
    lib, dl = small_library("ffmpeg")
    dlg = LD.LibraryDialog(lib, dl)
    dlg.show()
    assert dlg.wait_idle(10)
    dlg.set_view(LD.VIEW_GRID)
    vid = next(r for r in dlg.rows if LD.has_video(r))
    dlg.grid_model.pixmap_for(vid)
    assert pump(10, lambda: bool(T._PROCS)), "the (fake) ffmpeg process is running"
    finish_dialog(dlg, "close")
    t0 = time.monotonic()
    assert pump(10, lambda: QT.orphans() == 0), "killing ffmpeg ends the worker"
    assert time.monotonic() - t0 < 5
    lib.close()


def _slow_usage(lib, root, group_by, platform=None, stop=None):
    wait_gate(stop)
    return []


def maint_esc_busy_worker():
    MD.query_usage = _slow_usage
    GATE["open"] = False
    dlg = MD.MaintenanceDialog(Settings(out_dir=OUT), lib=None, sched=None)
    dlg.show()
    pump(0.3)
    assert dlg.busy()
    finish_dialog(dlg, "reject")
    assert pump(10, lambda: QT.orphans() == 0), "stop() ends the walk"


def maint_close_busy_worker():
    MD.query_usage = _slow_usage
    GATE["open"] = False
    dlg = MD.MaintenanceDialog(Settings(out_dir=OUT), lib=None, sched=None)
    dlg.show()
    pump(0.3)
    assert dlg.busy()
    finish_dialog(dlg, "close")
    assert pump(10, lambda: QT.orphans() == 0)


def cookie_esc_busy():
    real = CD.all_cookie_status
    CD.all_cookie_status = lambda s: (wait_gate(), real(s))[1]
    GATE["open"] = False
    dlg = CD.CookieStatusDialog(None, Settings(out_dir=OUT))
    dlg.show()
    pump(0.2)
    assert dlg.busy
    finish_dialog(dlg, "reject")
    assert QT.orphans() == 1
    GATE["open"] = True
    assert pump(10, lambda: QT.orphans() == 0)
    CD.all_cookie_status = real


def viewer_esc_busy_decode():
    """v0.9 大图浏览: Esc while its decode worker is stuck (a huge picture on a slow disk), the viewer deleted at
    once, then its library window deleted too - the worker ends on its own later."""
    from cozone.gui import viewer_media as VM

    # v0.43 refactor: the decode worker late-binds viewer_media.read_image_fit;
    # patching the viewer re-export no longer slows the worker.
    real = VM.read_image_fit

    def slow(path, target):
        wait_gate()
        return real(path, target)

    VM.read_image_fit = slow
    GATE["open"] = False
    lib, dl = small_library("viewer")
    dlg = LD.LibraryDialog(lib, dl)
    dlg.set_view(LD.VIEW_LIST, persist=False)             # (an earlier scenario left 'grid' in ui_state.ini)
    dlg.show()
    assert dlg.wait_idle(10)
    v = dlg.open_viewer(next(i for i, r in enumerate(dlg.rows) if not LD.has_video(r)))
    assert pump(5, lambda: v.decoder._worker is not None and v.decoder._worker.isRunning())
    worker = v.decoder._worker
    finish_dialog(v, "reject")      # (its app.quit() closes the library window as well: Qt 6 closes all windows)
    assert worker in QT._ORPHANS and dlg.viewer is None
    finish_dialog(dlg, "close")
    GATE["open"] = True
    assert pump(10, lambda: QT.orphans() == 0)
    VM.read_image_fit = real
    lib.close()


def viewer_close_busy_ffmpeg():
    """大图浏览 on a video: its frame is being extracted by a (fake, sleeping) ffmpeg when the library window is
    closed - the viewer goes with it and the ffmpeg is killed, so the worker ends at once."""
    T.find_ffmpeg = lambda: sys.executable
    T._ffmpeg_cmd = lambda exe, ss, path, vf, out: [exe, "-c", "import time; time.sleep(60)"]
    lib, dl = small_library("viewer_ffmpeg")
    dlg = LD.LibraryDialog(lib, dl)
    dlg.show()
    assert dlg.wait_idle(10)
    dlg.open_viewer(next(i for i, r in enumerate(dlg.rows) if LD.has_video(r)))
    assert pump(10, lambda: bool(T._PROCS)), "the (fake) ffmpeg extracting the video frame is running"
    finish_dialog(dlg, "close")
    t0 = time.monotonic()
    assert pump(10, lambda: QT.orphans() == 0), "killing ffmpeg ends the viewer's worker"
    assert time.monotonic() - t0 < 5
    lib.close()


def exit_with_orphans():
    """Leave two released threads running (≈1.5 s) when the script ends: qthreads' atexit hook waits for
    them, so interpreter teardown never destroys a running QThread."""
    from cozone.gui.qthreads import FnWorker, release

    for _ in range(2):
        w = FnWorker(lambda stop: time.sleep(1.5))
        w.start()
        release(w)
    assert QT.orphans() == 2


SCENARIOS = {
    "lib_esc_idle_worker": lib_esc_idle_worker,
    "lib_esc_query_running": lib_esc_query_running,
    "lib_esc_scan_running": lib_esc_scan_running,
    "lib_close_busy_worker": lib_close_busy_worker,
    "lib_close_busy_ffmpeg": lib_close_busy_ffmpeg,
    "maint_esc_busy_worker": maint_esc_busy_worker,
    "maint_close_busy_worker": maint_close_busy_worker,
    "cookie_esc_busy": cookie_esc_busy,
    "viewer_esc_busy_decode": viewer_esc_busy_decode,
    "viewer_close_busy_ffmpeg": viewer_close_busy_ffmpeg,
    "exit_with_orphans": exit_with_orphans,
}

names = sys.argv[1:] or list(SCENARIOS)
for name in names:
    step(f"scenario {name}")
    SCENARIOS[name]()
    step(f"scenario {name} survived; orphans={QT.orphans()}")

print("DIALOG LIFETIME OK", flush=True)
sys.stdout.flush()
sys.stderr.flush()
sys.exit(0)            # a *normal* exit on purpose: teardown must not destroy a running QThread either
