"""Normal-exit isolated Settings user flow; no network, helper, account or native shell."""

from pathlib import Path
import argparse
import json
import socket
import subprocess
import sys
import threading
import traceback

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    home, out = args.home.resolve(), args.out.resolve()
    assert home.is_dir() and out.is_dir()
    forbidden = []

    def refuse(*values, **kwargs):
        forbidden.append(repr(values)[:500])
        raise AssertionError("unexpected network, helper or file open")

    socket.create_connection = socket.getaddrinfo = refuse
    socket.socket.connect = socket.socket.connect_ex = refuse
    subprocess.Popen = refuse
    from PySide6.QtCore import QCoreApplication, QEvent, QStandardPaths, Qt, QTimer
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QDialogButtonBox, QMessageBox
    from cozone.core import durable
    from cozone.core.settings import Settings, app_dir
    from cozone.gui import qthreads
    from cozone.gui.main_window import MainWindow
    from cozone.gui.settings_dialog import SettingsDialog

    QDesktopServices.openUrl = refuse
    app = QApplication([str(Path(__file__))])
    app.setApplicationName("COZONEBudgetSettingsEvidence")
    app.setQuitOnLastWindowClosed(False)
    report = dict(ok=False, cleanup=False, forbidden=forbidden, warnings=[])
    window = None
    original_write = durable.atomic_write_text
    gui_thread = threading.get_ident()

    def operate(callback):
        failures = []

        def act():
            dialogs = [
                widget
                for widget in QApplication.topLevelWidgets()
                if isinstance(widget, SettingsDialog) and widget.isVisible()
            ]
            try:
                assert len(dialogs) == 1
                callback(dialogs[0])
            except BaseException:
                failures.append(traceback.format_exc())
                for dialog in dialogs:
                    dialog.reject()

        QTimer.singleShot(0, act)
        result = window._open_settings_tab("concurrency")
        assert not failures, failures
        return result

    def save_button(dialog):
        return dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Ok)

    def run():
        nonlocal window
        try:
            guards = dict(home=str(Path.home()), app_dir=str(app_dir()))
            for name in ("AppDataLocation", "AppLocalDataLocation", "CacheLocation", "GenericCacheLocation"):
                guards[name] = QStandardPaths.writableLocation(getattr(QStandardPaths.StandardLocation, name))
            assert all(Path(value).resolve().is_relative_to(home) for value in guards.values()), guards
            report["home_guard"] = guards
            settings = Settings.load()
            settings.out_dir = str(home / "downloads")
            Path(settings.out_dir).mkdir()
            settings.minimize_to_tray = False
            settings.check_updates = settings.auto_update_kernel = settings.restore_tasks = False
            settings.health_probe = False
            settings.health_probe_scope = "off"
            settings.onboarding_state = "done"
            settings.save()
            window = MainWindow(settings)
            window.show()
            app.processEvents()

            def save(dialog):
                assert dialog.global_download.value() == 0
                assert not dialog.fair_platform.isChecked() and not dialog.yield_long_waits.isChecked()
                dialog.global_download.setValue(9)
                dialog.fair_platform.setChecked(True)
                dialog.yield_long_waits.setChecked(True)
                assert dialog.grab().save(str(out / "settings-budget.png"), "PNG")
                QTest.mouseClick(save_button(dialog), Qt.LeftButton)

            assert operate(save)
            reloaded = Settings.load()
            assert (reloaded.global_download_kb, reloaded.fair_platform_start, reloaded.yield_long_waits) == (
                9,
                True,
                True,
            )
            report["saved_and_reloaded"] = True
            settings_file = app_dir() / "settings.json"
            saved = settings_file.read_bytes()

            def cancel(dialog):
                assert dialog.global_download.value() == 9
                dialog.global_download.setValue(0)
                QTest.mouseClick(dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Cancel), Qt.LeftButton)

            assert not operate(cancel)
            assert settings_file.read_bytes() == saved and settings.global_download_kb == 9
            report["cancel_kept_saved_bytes"] = True

            # A real directory at the atomic replace target causes the real write to fail.
            # Observe the exact production getter while shared widgets already hold the unsaved values.
            backup = settings_file.with_name("settings-before-failed-save.json")
            assert backup.resolve().is_relative_to(home)
            settings_file.rename(backup)
            settings_file.mkdir()
            observed = []
            observed_on_worker = threading.Event()
            in_save = threading.Event()
            production_getter = window.sched.get_download_policy

            def observing_getter():
                value = production_getter()
                if in_save.is_set() and threading.get_ident() != gui_thread:
                    observed.append(dict(value))
                    observed_on_worker.set()
                return value

            window.sched.get_download_policy = observing_getter

            def observing_write(path, *values, **kwargs):
                if Path(path) == settings_file:
                    in_save.set()
                    window.sched.set_paused(False)
                    window.sched.poke()
                    assert observed_on_worker.wait(5), "original scheduler did not observe the in-flight write"
                return original_write(path, *values, **kwargs)

            durable.atomic_write_text = observing_write
            QMessageBox.warning = lambda *values, **kwargs: report["warnings"].append(str(values[2]))
            try:

                def fail(dialog):
                    dialog.global_download.setValue(99)
                    dialog.fair_platform.setChecked(False)
                    dialog.yield_long_waits.setChecked(False)
                    dialog.max_tasks.setValue(1)
                    # The standalone BT limit widget was retired. Its existing
                    # scheduler slots must remain at 2 alongside the edited UI
                    # values throughout this failed write (asserted below).
                    QTest.mouseClick(save_button(dialog), Qt.LeftButton)
                    assert dialog.isVisible() and report["warnings"]
                    assert settings.global_download_kb == 9
                    assert settings.fair_platform_start and settings.yield_long_waits
                    report["write_failed_and_rolled_back"] = True
                    report["during_failed_save"] = observed
                    assert observed and all(value["global_download_kb"] == 9 for value in observed), observed
                    assert all(
                        value["max_tasks"] == 6
                        and value["bt_slots"] == 2
                        and value["fair_platform_start"]
                        and value["yield_long_waits"]
                        for value in observed
                    ), observed
                    dialog.reject()

                assert not operate(fail)
            finally:
                in_save.clear()
                durable.atomic_write_text = original_write
                settings_file.rmdir()
                backup.rename(settings_file)
            assert settings_file.read_bytes() == saved
            report["ok"] = True
        except BaseException:
            report["error"] = traceback.format_exc()
            print(report["error"], file=sys.stderr, flush=True)
        finally:
            durable.atomic_write_text = original_write
            try:
                if window is not None:
                    window._quitting = True
                    window.close()
                    if window.library is not None:
                        window.library.close()
                    window.deleteLater()
                assert qthreads.wait_orphans(5000)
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
    (out / "child-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
