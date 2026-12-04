"""Actual Settings entry, packaged support and local calls; isolated normal-exit Qt child.

Only the production local helper command may spawn. A Popen-return barrier observes
real children for switch/close ownership; it never substitutes helper responses.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import traceback

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--theme", choices=("light", "dark"), required=True)
    parser.add_argument("--scale", choices=("1", "1.5"), required=True)
    args = parser.parse_args()
    home, destination = args.home.resolve(), args.out.resolve()
    assert home.is_dir() and destination.is_dir()
    assert os.environ.get("QT_QPA_PLATFORM") == "offscreen"
    assert os.environ.get("QT_SCALE_FACTOR") == args.scale
    for name in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "DENO_DIR"):
        assert Path(os.environ[name]).resolve().is_relative_to(home), (name, os.environ[name])
    forbidden_attempts = []
    original_popen = subprocess.Popen
    gui_thread = threading.get_ident()
    helper_command = [sys.executable, "-I", "-B", "-X", "utf8",
                      str(ROOT / "cozone/core/local_kernel_check_worker.py")]
    observed = []
    observer_errors = []
    barrier = {"next": False, "entered": threading.Event(), "release": threading.Event()}

    def forbidden(*_args, **_kwargs):
        forbidden_attempts.append("network, unexpected process, Shell or hard-exit attempt")
        raise AssertionError(forbidden_attempts[-1])

    def observe_write(directory, name, data):
        try:
            (directory / name).write_bytes(data)
        except Exception as error:
            observer_errors.append(dict(file=str(directory / name), error=type(error).__name__))

    def io_event(directory, event, **fields):
        try:
            value = dict(event=event, at=time.perf_counter(), thread=threading.get_ident(), **fields)
            with (directory / "io.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(value, ensure_ascii=True) + "\n")
        except Exception as error:
            observer_errors.append(dict(event=event, error=type(error).__name__))

    class PipeObserver:
        """Strict delegation; tee exactly what the original pipe wrote/read."""
        def __init__(self, pipe, directory, direction):
            self.pipe, self.directory, self.direction = pipe, directory, direction

        def __getattr__(self, name):
            return getattr(self.pipe, name)

        def write(self, data):
            io_event(self.directory, "stdin-write-before", bytes=len(data))
            result = self.pipe.write(data)
            observe_write(self.directory, "stdin.bin", data[:result] if isinstance(result, int) else data)
            io_event(self.directory, "stdin-write-after", returned=result)
            return result

        def read(self, *args, **kwargs):
            io_event(self.directory, "stdout-read-before", args=list(args))
            data = self.pipe.read(*args, **kwargs)
            observe_write(self.directory, "stdout.bin", data)
            io_event(self.directory, "stdout-read-after", bytes=len(data))
            return data

        def close(self):
            io_event(self.directory, self.direction + "-close-before")
            result = self.pipe.close()
            io_event(self.directory, self.direction + "-close-after")
            return result

    def managed_popen(command, *positional, **kwargs):
        if list(command) != helper_command or positional or threading.get_ident() == gui_thread:
            return forbidden()
        assert kwargs.get("stdin") == kwargs.get("stdout") == subprocess.PIPE
        assert kwargs.get("stderr") == subprocess.DEVNULL
        directory = destination / f"helper-{len(observed) + 1:02}"
        directory.mkdir(exist_ok=False)
        before = time.perf_counter()
        io_event(directory, "popen-before", command=list(command))
        # The service never consumes stderr; use a child-owned file instead of
        # adding a competing pipe reader or dropping the real diagnostic bytes.
        with (directory / "stderr.log").open("wb") as diagnostic_stderr:
            kwargs["stderr"] = diagnostic_stderr
            process = original_popen(command, **kwargs)
        returned = time.perf_counter()
        process.stdin = PipeObserver(process.stdin, directory, "stdin")
        process.stdout = PipeObserver(process.stdout, directory, "stdout")
        handle = getattr(process, "_handle", None)
        observed.append(dict(process=process, pid=process.pid, command=list(command),
            original_handle=int(handle) if handle is not None else process.pid, spawn_thread=threading.get_ident(),
            evidence_dir=str(directory), popen_before=before, popen_returned=returned,
            stderr_original="DEVNULL", stderr_observation="owned file; no protocol change"))
        io_event(directory, "popen-after", pid=process.pid, seconds=returned - before)
        if barrier["next"]:
            barrier["next"] = False
            barrier["entered"].set()
            # A finite test barrier, not an alteration to the product deadline.
            assert barrier["release"].wait(5), "GUI failed to release original Popen handle"
        io_event(directory, "managed-popen-return")
        return process

    subprocess.Popen = managed_popen
    os.system = forbidden
    os.startfile = forbidden
    os._exit = forbidden
    socket.create_connection = forbidden
    socket.getaddrinfo = forbidden
    socket.socket.connect = forbidden
    socket.socket.connect_ex = forbidden

    from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect, QStandardPaths, Qt, QTimer
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from shiboken6 import getCppPointer, isValid

    from cozone.core.settings import Settings, app_dir
    from cozone.gui import qthreads, theme
    from cozone.gui.settings_dialog import SettingsDialog, TABS

    QDesktopServices.openUrl = forbidden
    app = QApplication([str(Path(__file__))])
    app.setApplicationName("COZONESupportVisual")
    app.setQuitOnLastWindowClosed(False)
    theme.bootstrap(app, args.theme)
    report = dict(ok=False, theme=args.theme, scale=float(args.scale), screens={}, helpers=[],
                  forbidden_attempts=forbidden_attempts, observer_errors=observer_errors,
                  cleanup_complete=False, viewed_sections=[])
    state = dict(settings=None, controller=None, support=None, responses=[])

    def pump(predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if predicate():
                return True
            time.sleep(.002)
        return bool(predicate())

    def home_guard():
        values = {"Path.home": str(Path.home()), "settings.app_dir": str(app_dir())}
        for name in ("AppDataLocation", "AppLocalDataLocation", "CacheLocation", "GenericCacheLocation", "GenericDataLocation"):
            values[name] = QStandardPaths.writableLocation(getattr(QStandardPaths.StandardLocation, name))
        for key, value in values.items():
            assert value and Path(value).resolve().is_relative_to(home), (key, value, str(home))
        return values

    def release_barrier():
        barrier["release"].set()

    def prepare_barrier():
        barrier["entered"].clear()
        barrier["release"].clear()
        barrier["next"] = True

    def actual_terminal():
        return [r for r in state["responses"] if r.state not in ("unchecked", "snapshot")]

    def cleanup():
        release_barrier()
        window = state["settings"]
        if window is not None and isValid(window):
            window.close()
        controller = state["controller"]
        if controller is not None:
            controller.close()
            assert pump(lambda: not controller.statistics()["thread_alive"], 8)
            report["controller_statistics"] = controller.statistics()
            assert controller.statistics()["active"] == 0
        assert qthreads.wait_orphans(5000)
        assert pump(lambda: qthreads.orphans() == 0)
        report["orphans"] = qthreads.orphans()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()
        for item in observed:
            process = item["process"]
            assert process.poll() is not None, "original helper is still alive after controller close"
            handle = getattr(process, "_handle", None)
            record = {key: value for key, value in item.items() if key != "process"}
            record.update(exit_code=process.returncode, reaped=True, handle_closed=None)
            if handle is not None:
                handle.Close()
                record["handle_closed"] = bool(handle.closed)
            record["observed_finished_at"] = time.perf_counter()
            directory = Path(item["evidence_dir"])
            for filename in ("stdin.bin", "stdout.bin", "stderr.log", "io.jsonl"):
                path = directory / filename
                if path.exists():
                    raw = path.read_bytes()
                    record[filename] = dict(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
                    if filename in ("stdin.bin", "stdout.bin"):
                        try:
                            parsed = json.loads(raw)
                        except (ValueError, UnicodeError):
                            pass
                        else:
                            (directory / ("request.json" if filename == "stdin.bin" else "response.json")).write_text(
                                json.dumps(parsed, ensure_ascii=False, indent=2) + "\n", "utf-8")
            (directory / "process.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", "utf-8")
            report["helpers"].append(record)
        report["helper_count"] = len(observed)
        report["settings_closed"] = window is None or not isValid(window) or not window.isVisible()
        support = state["support"]
        report["support_closed"] = support is None or not isValid(support) or not support.isVisible()
        assert not any(widget.isVisible() for widget in app.topLevelWidgets())
        report["home_after"] = home_guard()
        report["cleanup_complete"] = True

    def run():
        try:
            report["home_before"] = home_guard()
            settings = Settings(out_dir=str(home / "downloads"), check_updates=False, restore_tasks=False)
            window = state["settings"] = SettingsDialog(settings, tab="platforms")
            window.show()
            window.raise_()
            window.activateWindow()
            assert pump(lambda: QApplication.activeWindow() is window)
            assert window.tabs.currentIndex() == TABS["platforms"]
            matrix = window.platform_matrix
            matrix.select_platform("youtube")
            matrix.table.setFocus(Qt.TabFocusReason)
            assert pump(lambda: QApplication.focusWidget() is matrix.table)
            QTest.keyClick(matrix.table, Qt.Key_Tab)
            assert pump(lambda: QApplication.focusWidget() is matrix.support)
            report["matrix_keyboard_reached"] = True
            QTest.keyClick(matrix.support, Qt.Key_Space)
            assert pump(lambda: window._support_dialog is not None)
            report["matrix_entry_clicked"] = True
            dialog = state["support"] = window._support_dialog
            assert dialog.platform_key == "youtube"
            dialog.raise_()
            dialog.activateWindow()
            assert pump(lambda: QApplication.activeWindow() is dialog)
            controller = state["controller"] = window._support_controller
            controller.result_ready.connect(state["responses"].append)
            assert controller.statistics()["started"] == 0
            assert dialog.check_button.isEnabled()
            for section in ("能力", "接受链接", "拒绝链接"):
                row = next(index for index, entry in enumerate(dialog._entries) if entry[0] == section)
                dialog.table.setCurrentCell(row, 1)
                dialog.table.selectRow(row)
                assert pump(lambda: dialog._entries[row][2] in dialog.details.toPlainText())
                entry = dialog._entries[row]
                assert entry[1] in dialog.details.toPlainText() and entry[3] in dialog.details.toPlainText()
                report["viewed_sections"].append(section)
            report["check_clicked_at"] = time.perf_counter()
            dialog.check_button.click()
            assert pump(lambda: not controller.busy and bool(actual_terminal()), 15), "actual local call did not complete"
            response = actual_terminal()[-1]
            report["check_terminal_at"] = time.perf_counter()
            report["actual_response"] = asdict(response)
            assert response.state == "passed", asdict(response)
            assert controller.statistics()["started"] == 2
            row = next(index for index, entry in enumerate(dialog._entries) if entry[1] == "主动本地接口检查")
            dialog.table.setCurrentCell(row, 1)
            dialog.table.selectRow(row)
            actual_text = dialog.details.toPlainText()
            assert "实际本地调用通过" in actual_text and "ytdlp_local_extract_process_prepare_no_download" in actual_text
            assert "不代表站点在线" in actual_text
            report["viewed_sections"].append("实际调用")
            assert dialog.title.textFormat() == dialog.boundary.textFormat() == dialog.kernel_status.textFormat() == Qt.PlainText
            handle = dialog.windowHandle()
            assert handle is not None and isValid(handle)
            report["original_support_handle"] = hex(getCppPointer(handle)[0])
            buttons = dict(check=dialog.check_button, settings=dialog.settings_button,
                           copy=dialog.copy_button, close=dialog.close_button)
            named = {id(widget): name for name, widget in buttons.items()}
            named[id(dialog.details)] = "details"
            named[id(dialog.table)] = "table"
            for width in (720, 420):
                dialog.resize(width, 480)
                dialog.raise_()
                dialog.activateWindow()
                assert pump(lambda: QApplication.activeWindow() is dialog)
                assert (dialog.width(), dialog.height()) == (width, 480)
                assert dialog.windowHandle() is handle and isValid(handle)
                assert abs(dialog.devicePixelRatioF() - float(args.scale)) < 1e-6
                geometry = {}
                for name, button in buttons.items():
                    position = button.mapTo(dialog, QPoint(0, 0))
                    fits = (button.isVisible() and button.visibleRegion().boundingRect() == button.rect()
                            and dialog.rect().contains(QRect(position, button.size())))
                    text_fits = button.width() >= button.minimumSizeHint().width()
                    geometry[name] = dict(fits=fits, text_fits=text_fits, text=button.text(),
                                          geometry=[position.x(), position.y(), button.width(), button.height()])
                    assert fits and text_fits, (width, name, geometry[name])
                dialog.details.setFocus(Qt.TabFocusReason)
                assert pump(lambda: QApplication.focusWidget() is dialog.details)
                reached = []
                for _ in range(32):
                    current = QApplication.focusWidget()
                    assert current is not None
                    reached.append(named.get(id(current), type(current).__name__))
                    if {"check", "settings", "copy", "close"} <= set(reached):
                        break
                    QTest.keyClick(current, Qt.Key_Tab)
                    app.processEvents()
                assert {"check", "settings", "copy", "close"} <= set(reached), reached
                dialog.copy_button.click()
                assert QApplication.clipboard().text() == dialog.complete_text()
                dialog.details.setFocus(Qt.TabFocusReason)
                assert pump(lambda: QApplication.focusWidget() is dialog.details)
                try:
                    QTest.keyClick(dialog.details, Qt.Key_End, Qt.ControlModifier)
                    assert pump(lambda: dialog.details.textCursor().atEnd())
                    assert dialog.details.verticalScrollBar().value() > 0
                    assert dialog.details.viewport().rect().contains(dialog.details.cursorRect().center())
                    assert dialog.details.toPlainText() == actual_text
                finally:
                    if isValid(handle):
                        QTest.keyRelease(handle, Qt.Key_Control, Qt.NoModifier)
                image = dialog.grab()
                assert image.save(str(destination / f"{width}x480.png"), "PNG")
                report["screens"][f"{width}x480"] = dict(logical=[dialog.width(), dialog.height()],
                    physical=[image.width(), image.height()], dpr=image.devicePixelRatio(), buttons=geometry,
                    tab_reached=reached, ctrl_end=dialog.details.textCursor().atEnd(),
                    cursor_visible=dialog.details.viewport().rect().contains(dialog.details.cursorRect().center()),
                    literal=dialog.details.toPlainText() == actual_text,
                    original_support_handle=hex(getCppPointer(handle)[0]))
            terminal_before = len(actual_terminal())
            prepare_barrier()
            dialog.check_button.click()
            assert pump(barrier["entered"].is_set), "real helper did not reach Popen-return barrier"
            matrix.select_platform("threads")
            matrix.support.click()
            assert window._support_dialog is dialog and dialog.platform_key == "threads"
            assert not dialog.check_button.isEnabled()
            release_barrier()
            assert pump(lambda: controller.statistics()["active"] == 0 and all(
                item["process"].poll() is not None for item in observed))
            assert dialog.platform_key == "threads" and len(actual_terminal()) == terminal_before
            assert not any(entry[1] == "主动本地接口检查" for entry in dialog._entries)
            report["switch_rejected_late"] = True
            matrix.select_platform("youtube")
            matrix.support.click()
            assert window._support_dialog is dialog and dialog.check_button.isEnabled()
            prepare_barrier()
            dialog.check_button.click()
            assert pump(barrier["entered"].is_set)
            dialog.raise_()
            dialog.activateWindow()
            assert pump(lambda: QApplication.activeWindow() is dialog)
            QTest.keyClick(dialog, Qt.Key_Escape)
            assert pump(lambda: window._support_dialog is None)
            release_barrier()
            assert pump(lambda: controller.statistics()["active"] == 0 and all(
                item["process"].poll() is not None for item in observed))
            assert window._support_dialog is None and len(actual_terminal()) == terminal_before
            report["close_rejected_late"] = True
            report["ok"] = True
        except BaseException:
            report["error"] = traceback.format_exc()
            print(report["error"], file=sys.stderr, flush=True)
        finally:
            try:
                cleanup()
            except BaseException:
                report["ok"] = False
                report["cleanup_error"] = traceback.format_exc()
                print(report["cleanup_error"], file=sys.stderr, flush=True)
            QTimer.singleShot(0, app.quit)

    QTimer.singleShot(0, run)
    report["app_exec_return"] = app.exec()
    report["ok"] = bool(report["ok"] and report["cleanup_complete"] and report["app_exec_return"] == 0
                        and not forbidden_attempts and not observer_errors)
    (destination / "child-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", "utf-8")
    if report["ok"]:
        print("V024 SUPPORT VISUAL NORMAL EXIT", flush=True)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
