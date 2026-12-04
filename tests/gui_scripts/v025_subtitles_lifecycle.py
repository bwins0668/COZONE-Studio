"""Actual small-window entry and FnWorker lifecycle, isolated Qt with normal exit."""

from pathlib import Path
import argparse
import json
import socket
import subprocess
import sys
import threading
import time
import traceback

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--scale", type=float, required=True)
    args = parser.parse_args()
    forbidden = []

    def refuse(*values, **kwargs):
        forbidden.append(repr(values)[:300])
        raise AssertionError("network/process/shell request forbidden in lifecycle fixture")

    socket.create_connection = socket.getaddrinfo = refuse
    socket.socket.connect = socket.socket.connect_ex = refuse
    subprocess.Popen = refuse
    from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect, QStandardPaths, Qt, QTimer
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QDialogButtonBox
    from shiboken6 import isValid
    from cozone.core.settings import Settings, app_dir
    from cozone.core.youtube_subtitles import SubtitleTrack
    from cozone.gui import qthreads, theme
    from cozone.gui.main_window import MainWindow
    from cozone.gui import youtube_subtitles_dialog as module

    QDesktopServices.openUrl = refuse
    app = QApplication([str(Path(__file__))])
    app.setQuitOnLastWindowClosed(False)
    theme.bootstrap(app, "light")
    report = dict(ok=False, cleanup=False, forbidden=forbidden, states=[])
    window = None
    dialogs = []
    gates = []
    readers_ended = []
    VID = "subtitle001"
    URL = "https://www.youtube.com/watch?v=" + VID

    def pump(predicate, seconds=6):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            app.processEvents()
            if predicate():
                return True
            time.sleep(0.002)
        return bool(predicate())

    def dispose(dialog):
        if isValid(dialog):
            dialog.shutdown()
            dialog.close()
            dialog.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def blocked_reader():
        gate, entered, ended = threading.Event(), threading.Event(), threading.Event()
        gates.append(gate)
        readers_ended.append(ended)

        def reader(url, **kwargs):
            entered.set()
            try:
                assert gate.wait(5), "owned reader barrier was not released"
                return VID, (SubtitleTrack("en", "English", "manual", True),), ()
            finally:
                ended.set()

        return reader, gate, entered, ended

    def run():
        nonlocal window
        try:
            home = args.home.resolve()
            paths = [Path.home(), app_dir()]
            paths.extend(
                Path(QStandardPaths.writableLocation(getattr(QStandardPaths.StandardLocation, name)))
                for name in ("AppDataLocation", "AppLocalDataLocation", "CacheLocation")
            )
            assert all(path.resolve().is_relative_to(home) for path in paths), paths
            report["home_guard"] = [str(path) for path in paths]
            settings = Settings.load()
            settings.out_dir = str(home / "downloads")
            Path(settings.out_dir).mkdir()
            settings.check_updates = settings.auto_update_kernel = settings.health_probe = settings.restore_tasks = (
                False
            )
            settings.watch_clipboard = settings.minimize_to_tray = False
            settings.health_probe_scope = "off"
            settings.onboarding_state = "done"
            settings.save()
            window = MainWindow(settings)
            window.sched.set_paused(True)
            window.resize(720, 480)
            window.show()
            window.raise_()
            window.activateWindow()
            assert pump(lambda: QApplication.activeWindow() is window)
            window.input.setPlainText(URL)
            QTest.mouseClick(window.options_btn, Qt.LeftButton)
            assert pump(window.options_flyout.isVisible)
            button = window.youtube_subtitles_button
            host = window.centralWidget()
            mapped = QRect(button.mapTo(host, QPoint()), button.size())
            visible = button.visibleRegion().boundingRect().contains(button.rect()) and host.rect().contains(mapped)
            hit = window.childAt(button.mapTo(window, button.rect().center()))
            report["entry"] = dict(
                window=[window.width(), window.height()],
                host=[host.width(), host.height()],
                flyout=[window.options_flyout.width(), window.options_flyout.height()],
                button=[mapped.x(), mapped.y(), mapped.width(), mapped.height()],
                visible=visible,
                clickable=hit is button,
                dpr=window.devicePixelRatioF(),
            )
            assert window.grab().save(str(args.out / "entry-720x480.png"))
            assert window.width() == 720 and window.height() == 480
            assert abs(window.devicePixelRatioF() - args.scale) < 0.01
            assert visible and hit is button, report["entry"]

            calls = []
            rows = (
                SubtitleTrack("en", "<English> & raw", "manual", True),
                *(SubtitleTrack(f"x-{n}", f"Language {n}", "automatic", True) for n in range(150)),
            )

            def reader(url, **kwargs):
                calls.append(url)
                return VID, rows, ()

            original = module.YouTubeSubtitlesDialog

            class FixtureDialog(original):
                def __init__(self, *values, **kwargs):
                    super().__init__(*values, **dict(kwargs, reader=reader))

            module.YouTubeSubtitlesDialog = FixtureDialog
            failures = []

            def choose():
                dialog = window._youtube_subtitle_dialog
                try:
                    assert calls == [] and dialog.table.rowCount() == 0
                    dialog.read_button.click()
                    assert pump(lambda: dialog.table.rowCount() == len(rows))
                    assert dialog.table.item(0, 1).text() == "<English> & raw"
                    dialog.table.item(0, 0).setCheckState(Qt.Checked)
                    assert dialog.grab().save(str(args.out / "all-languages.png"))
                    QTest.mouseClick(dialog.buttons.button(QDialogButtonBox.Ok), Qt.LeftButton)
                except BaseException:
                    failures.append(traceback.format_exc())
                    dialog.reject()

            QTimer.singleShot(0, choose)
            QTest.mouseClick(button, Qt.LeftButton)
            assert not failures, failures
            assert window._youtube_subtitle_choice == {
                "video_id": VID,
                "tracks": [{"language": "en", "source": "manual"}],
            }
            assert calls == [URL]
            window.input.setPlainText("https://www.youtube.com/watch?v=other000001")
            assert window._youtube_subtitle_choice is None
            report["states"].append("actual-entry-explicit-read-all-languages-apply-and-owner-reset")

            for action in ("cancel", "owner-change", "close-delete"):
                read, gate, entered, ended = blocked_reader()
                owner = [VID]
                dialog = original(URL, reader=read, current_video=lambda owner=owner: owner[0])
                dialogs.append(dialog)
                dialog.show()
                dialog.start_read()
                assert pump(entered.is_set)
                if action == "cancel":
                    dialog.cancel_read.click()
                elif action == "owner-change":
                    owner[0] = "other000001"
                else:
                    dialog.close()
                    dispose(dialog)
                gate.set()
                assert pump(ended.is_set)
                if action == "owner-change":
                    assert pump(lambda: "已变化" in dialog.status.text())
                    assert dialog.table.rowCount() == 0 and dialog.choice is None
                elif action == "cancel":
                    assert "已取消" in dialog.status.text()
                    assert dialog.table.rowCount() == 0 and dialog.choice is None
                else:
                    assert not isValid(dialog)
                dispose(dialog)
                assert pump(lambda: qthreads.orphans() == 0)
                report["states"].append(action + "-real-FnWorker-late-result-rejected")
            report["ok"] = True
        except BaseException:
            report["error"] = traceback.format_exc()
            print(report["error"], file=sys.stderr, flush=True)
        finally:
            try:
                for gate in gates:
                    gate.set()
                for dialog in dialogs:
                    dispose(dialog)
                if window is not None:
                    window._quitting = True
                    window.close()
                    if window.library is not None:
                        window.library.close()
                    window.deleteLater()
                assert qthreads.wait_orphans(5000)
                assert pump(lambda: qthreads.orphans() == 0)
                assert all(event.wait(1) for event in readers_ended)
                QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
                app.processEvents()
                report["cleanup"] = True
                report["orphans"] = qthreads.orphans()
            except BaseException:
                report["cleanup_error"] = traceback.format_exc()
            QTimer.singleShot(0, app.quit)

    QTimer.singleShot(0, run)
    report["app_exec_return"] = app.exec()
    report["ok"] = bool(report["ok"] and report["cleanup"] and not forbidden and report["app_exec_return"] == 0)
    (args.out / "child-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
