"""Real organization/inspection visuals, with normal Qt/SQLite/thread teardown.

Run only through the dedicated parent test or with an explicitly isolated home.
This deliberately does not use gui_scripts._env.finish or qt_helpers hard exit.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import traceback
from pathlib import Path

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

    def forbidden(*_args, **_kwargs):
        forbidden_attempts.append("external process, network, Shell or hard-exit attempt")
        raise AssertionError(forbidden_attempts[-1])

    subprocess.Popen = forbidden
    os.system = forbidden
    os.startfile = forbidden
    os._exit = forbidden
    socket.create_connection = forbidden
    socket.getaddrinfo = forbidden
    socket.socket.connect = forbidden
    socket.socket.connect_ex = forbidden

    from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect, QStandardPaths, Qt, QTimer
    from PySide6.QtGui import QColor, QDesktopServices, QImage
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from shiboken6 import getCppPointer, isValid

    from cozone.core.library import Library
    from cozone.core.settings import app_dir
    from cozone.gui import qthreads, theme
    from cozone.gui.library_organize import LibraryOrganizeDialog

    QDesktopServices.openUrl = forbidden
    app = QApplication([str(Path(__file__))])
    app.setApplicationName("COZONELibraryVisual")
    app.setQuitOnLastWindowClosed(False)
    theme.bootstrap(app, args.theme)
    report = dict(ok=False, theme=args.theme, scale=float(args.scale), screens={}, workers=[],
                  forbidden_attempts=forbidden_attempts, cleanup_complete=False, dialog_shutdown=False,
                  keyboard_debug=[])
    state = {"dialog": None, "lib": None, "workers": []}

    def pump(predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if predicate():
                return True
            time.sleep(.002)
        return bool(predicate())

    def home_guard():
        locations = {"Path.home": str(Path.home()), "settings.app_dir": str(app_dir())}
        for name in ("AppDataLocation", "AppLocalDataLocation", "CacheLocation", "GenericCacheLocation",
                     "GenericDataLocation"):
            locations[name] = QStandardPaths.writableLocation(getattr(QStandardPaths.StandardLocation, name))
        for name, value in locations.items():
            assert value and Path(value).resolve().is_relative_to(home), (name, value, str(home))
        return locations

    def metadata(lib):
        return {table: [tuple(row) for row in lib._conn().execute(f"SELECT * FROM {table} ORDER BY 1,2")]
                for table in ("items", "files", "tags")}

    def keyboard_snapshot(dialog, width, stage):
        cursor = dialog.details.textCursor()
        focus, active = QApplication.focusWidget(), QApplication.activeWindow()

        def widget_info(widget):
            if widget is None:
                return None
            return dict(type=type(widget).__name__, name=widget.objectName(),
                        handle=hex(getCppPointer(widget)[0]))

        def rect_info(rect):
            return [rect.x(), rect.y(), rect.width(), rect.height()]

        entry = dict(width=width, stage=stage, position=cursor.position(), anchor=cursor.anchor(),
                     at_end=cursor.atEnd(), character_count=dialog.details.document().characterCount(),
                     text_length=len(dialog.details.toPlainText()), read_only=dialog.details.isReadOnly(),
                     interaction_flags=dialog.details.textInteractionFlags().value,
                     tab_changes_focus=dialog.details.tabChangesFocus(),
                     focus_policy=dialog.details.focusPolicy().value, has_focus=dialog.details.hasFocus(),
                     enabled=dialog.details.isEnabled(), visible=dialog.details.isVisible(),
                     focus=widget_info(focus), active=widget_info(active),
                     active_is_dialog=active is dialog, dialog_is_active=dialog.isActiveWindow(),
                     focus_is_details=focus is dialog.details,
                     keyboard_modifiers=QApplication.keyboardModifiers().value,
                     cursor_rect=rect_info(dialog.details.cursorRect()),
                     viewport_rect=rect_info(dialog.details.viewport().rect()),
                     vertical=[dialog.details.verticalScrollBar().value(), dialog.details.verticalScrollBar().maximum()],
                     horizontal=[dialog.details.horizontalScrollBar().value(), dialog.details.horizontalScrollBar().maximum()])
        report["keyboard_debug"].append(entry)
        # Preserve the actual pre-failure states even if later Qt cleanup fails.
        (destination / "keyboard-debug.json").write_text(
            json.dumps(report["keyboard_debug"], ensure_ascii=False, indent=2) + "\n", "utf-8")

    def cleanup():
        dialog = state["dialog"]
        if dialog is not None:
            if isValid(dialog):
                dialog.shutdown()
                dialog.close()
            report["dialog_shutdown"] = bool(dialog._closed)
        assert qthreads.wait_orphans(5000), "owned operation workers did not finish"
        assert pump(lambda: qthreads.orphans() == 0), "finished workers were not released"
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()
        lib = state["lib"]
        if lib is not None:
            lib.close()
            report["sqlite_closed"] = getattr(lib._local, "conn", None) is None
        report["orphans"] = qthreads.orphans()
        assert all(entry["finished"] for entry in report["workers"])
        report["worker_count"] = len(report["workers"])
        assert not any(widget.isVisible() for widget in app.topLevelWidgets())
        report["home_after"] = home_guard()
        report["cleanup_complete"] = True

    def run():
        try:
            report["home_before"] = home_guard()
            lib = state["lib"] = Library(home / "library.db", fts=False)
            root = home / "dl"
            folder = root / "x" / "visual"
            folder.mkdir(parents=True)
            paths = []
            for index in range(36):
                path = folder / f"20261113_W{index:04}_1&copy;.png"
                image = QImage(12, 12, QImage.Format_RGB32)
                image.fill(QColor("#2464bc"))
                assert image.save(str(path), "PNG")
                added = lib.add_file(path, root=root, meta=dict(platform="x", author="visual",
                    work_id=f"W{index:04}", date="20261113", caption="保留 <b>原文</b> & 元数据",
                    url=f"https://x.com/visual/status/{index + 1}"))
                assert added is not None
                paths.append(path)
            rows = lib.search(limit=-1)
            assert len(rows) == len(paths)
            ids = [row["id"] for row in rows]
            lib.add_tags(ids, ["视觉保留"])
            lib.set_favorite(ids[0])
            lib.mark_new(ids, src="owned-visual-subscription")
            before = metadata(lib)
            for path in paths:
                path.unlink()
            label = "选中的作品 <b>按原文显示</b> &copy;"
            dialog = state["dialog"] = LibraryOrganizeDialog(lib, rows=rows, label=label)
            original_start = dialog._start

            def observed_start(kind, operation):
                result = original_start(kind, operation)
                worker = dialog._worker
                if worker is not None and worker not in state["workers"]:
                    state["workers"].append(worker)
                    item = dict(kind=kind, original_handle=hex(getCppPointer(worker)[0]),
                                finished=bool(worker.isFinished()), finished_source="isFinished" if worker.isFinished() else "")
                    report["workers"].append(item)

                    def finished(item=item):
                        item.update(finished=True, finished_source="original.finished")

                    worker.finished.connect(finished)
                return result

            dialog._start = observed_start
            dialog.show()
            dialog.raise_()
            dialog.activateWindow()
            assert pump(lambda: dialog.scope is not None and not dialog.busy), "real scope capture did not finish"
            assert dialog.scope.count == len(paths)
            assert dialog.inspect_files()
            assert pump(lambda: dialog.inspection is not None and not dialog.busy), "real missing-file check did not finish"
            assert dialog.inspection.checked == dialog.inspection.total == len(paths)
            assert dialog.inspection.issues_total == len(paths)
            assert {issue.state for issue in dialog.inspection.issues} == {"missing"}
            assert metadata(lib) == before, "inspection changed indexed metadata"
            assert all(not path.exists() for path in paths)
            assert dialog.scope_label.textFormat() == dialog.status.textFormat() == Qt.PlainText
            assert label in dialog.scope_label.text()
            details = dialog.details.toPlainText()
            assert "&copy;" in details and all(str(path) in details for path in paths)
            assert all(issue.reason in details for issue in dialog.inspection.issues)
            handle = dialog.windowHandle()
            assert handle is not None and isValid(handle)
            report["original_window_handle"] = hex(getCppPointer(handle)[0])
            buttons = dict(apply=dialog.apply_button, check=dialog.check_button, retry=dialog.retry_button,
                           cancel=dialog.cancel_button, close=dialog.close_button)
            named = {id(widget): name for name, widget in buttons.items()}
            named.update({id(dialog.add_edit): "add", id(dialog.remove_edit): "remove",
                          id(dialog.favorite): "favorite", id(dialog.seen): "seen", id(dialog.details): "details"})
            for width in (720, 420):
                dialog.resize(width, 480)
                dialog.raise_()
                dialog.activateWindow()
                assert pump(lambda: QApplication.activeWindow() is dialog)
                assert (dialog.width(), dialog.height()) == (width, 480)
                assert dialog.windowHandle() is handle and isValid(handle)
                assert abs(dialog.devicePixelRatioF() - float(args.scale)) < 1e-6
                dialog.details.setFocus(Qt.TabFocusReason)
                assert pump(lambda: QApplication.focusWidget() is dialog.details)
                keyboard_snapshot(dialog, width, "before-first-ctrl-end")
                try:
                    QTest.keyClick(dialog.details, Qt.Key_End, Qt.ControlModifier)
                    keyboard_snapshot(dialog, width, "after-first-key-click")
                    try:
                        assert pump(lambda: dialog.details.textCursor().atEnd())
                    finally:
                        keyboard_snapshot(dialog, width, "after-first-at-end-pump")
                    assert dialog.details.verticalScrollBar().value() > 0
                    assert dialog.details.viewport().rect().contains(dialog.details.cursorRect().center())
                finally:
                    if isValid(handle):
                        QTest.keyRelease(handle, Qt.Key_Control, Qt.NoModifier)
                    keyboard_snapshot(dialog, width, "after-first-control-release")
                button_report = {}
                for name, button in buttons.items():
                    position = button.mapTo(dialog, QPoint(0, 0))
                    fits = (button.isVisible() and button.visibleRegion().boundingRect() == button.rect()
                            and dialog.rect().contains(QRect(position, button.size())))
                    text_fits = button.width() >= button.minimumSizeHint().width()
                    button_report[name] = dict(fits=fits, text_fits=text_fits, text=button.text(),
                                               geometry=[position.x(), position.y(), button.width(), button.height()])
                    assert fits and text_fits, (width, name, button_report[name])
                dialog.add_edit.setFocus(Qt.TabFocusReason)
                assert pump(lambda: QApplication.focusWidget() is dialog.add_edit)
                reached = []
                for _ in range(40):
                    current = QApplication.focusWidget()
                    assert current is not None
                    reached.append(named.get(id(current), type(current).__name__))
                    if {"apply", "check", "retry", "close"} <= set(reached):
                        break
                    QTest.keyClick(current, Qt.Key_Tab)
                    app.processEvents()
                assert {"apply", "check", "retry", "close"} <= set(reached), reached
                # Short windows must retain the whole four-field form after keyboard traversal.
                form = dialog.add_edit.parentWidget().layout()
                form_report = {}
                for name, field in (("add", dialog.add_edit), ("remove", dialog.remove_edit),
                                    ("favorite", dialog.favorite), ("seen", dialog.seen)):
                    label_widget = form.labelForField(field)
                    whole_field = field.visibleRegion().boundingRect() == field.rect()
                    whole_label = label_widget.visibleRegion().boundingRect() == label_widget.rect()
                    form_report[name] = dict(field_visible=whole_field, label_visible=whole_label)
                    assert whole_field and whole_label, (width, name, form_report[name])
                # Keep the actual long inspection tail visible in the screenshot.
                dialog.details.setFocus(Qt.TabFocusReason)
                keyboard_snapshot(dialog, width, "before-screenshot-ctrl-end")
                try:
                    QTest.keyClick(dialog.details, Qt.Key_End, Qt.ControlModifier)
                    keyboard_snapshot(dialog, width, "after-screenshot-key-click")
                    try:
                        assert pump(lambda: dialog.details.textCursor().atEnd())
                    finally:
                        keyboard_snapshot(dialog, width, "after-screenshot-at-end-pump")
                    assert dialog.details.viewport().rect().contains(dialog.details.cursorRect().center())
                finally:
                    if isValid(handle):
                        QTest.keyRelease(handle, Qt.Key_Control, Qt.NoModifier)
                    keyboard_snapshot(dialog, width, "after-screenshot-control-release")
                pixmap = dialog.grab()
                name = f"{width}x480"
                assert pixmap.save(str(destination / (name + ".png")))
                report["screens"][name] = dict(logical=[width, 480], physical=[pixmap.width(), pixmap.height()],
                    dpr=dialog.devicePixelRatioF(), buttons=button_report, ctrl_end=dialog.details.textCursor().atEnd(),
                    cursor_visible=dialog.details.viewport().rect().contains(dialog.details.cursorRect().center()),
                    literal=dialog.details.toPlainText() == details, tab_reached=reached, form=form_report,
                    original_window_handle=hex(getCppPointer(handle)[0]))
            assert metadata(lib) == before
            closed = []
            dialog.finished.connect(lambda _code: closed.append(True))
            QTest.keyClick(dialog, Qt.Key_Escape)
            assert pump(lambda: bool(closed)) and dialog._closed, "Esc did not shut down the actual dialog"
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
                        and not forbidden_attempts)
    (destination / "child-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", "utf-8")
    if report["ok"]:
        print("V023 LIBRARY VISUAL NORMAL EXIT", flush=True)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
