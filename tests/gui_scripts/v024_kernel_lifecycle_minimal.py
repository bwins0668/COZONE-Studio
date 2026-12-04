"""Minimal normally exiting child: hidden support alone vs idle QObject binding.

Active modes allow only the owned fake transport helper; no real kernel calls, Shell, network or hard exit.
Do not run outside the parent test's explicitly owned profile.
"""
from __future__ import annotations

import argparse
import faulthandler
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import traceback
import weakref

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("support-only", "binding-idle", "active-binding", "active-without-binding"), required=True)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    home, destination = args.home.resolve(), args.out.resolve()
    assert home.is_dir() and destination.is_dir()
    assert os.environ.get("QT_QPA_PLATFORM") == "offscreen"
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "DENO_DIR"):
        assert Path(os.environ[key]).resolve().is_relative_to(home), key
    faulthandler.enable(all_threads=True)
    forbidden_attempts = []
    original_popen = subprocess.Popen
    original_helpers = []
    allowed_command = None
    gui_thread = threading.get_ident()

    def forbidden(*_args, **_kwargs):
        forbidden_attempts.append("process/network/Shell/hard-exit forbidden")
        raise AssertionError(forbidden_attempts[-1])

    def allowed_popen(command, *positional, **kwargs):
        if allowed_command is None or list(command) != allowed_command or positional or threading.get_ident() == gui_thread:
            return forbidden()
        process = original_popen(command, **kwargs)
        handle = getattr(process, "_handle", None)
        original_helpers.append(dict(process=process, original_handle=int(handle) if handle is not None else process.pid,
                                     pid=process.pid, spawn_thread=threading.get_ident()))
        return process

    subprocess.Popen = allowed_popen
    os.system = forbidden
    os.startfile = forbidden
    os._exit = forbidden
    socket.getaddrinfo = forbidden
    socket.create_connection = forbidden
    socket.socket.connect = forbidden
    socket.socket.connect_ex = forbidden

    from PySide6.QtCore import QCoreApplication, QEvent, QStandardPaths, QTimer, qInstallMessageHandler
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtWidgets import QApplication
    from shiboken6 import getCppPointer, isValid

    from cozone.core.local_kernel_check import KernelCheckContext, KernelExpectation
    from cozone.core.settings import app_dir
    from cozone.gui import theme
    from cozone.gui.local_kernel_controller import LocalKernelController
    from cozone.gui.platform_kernel_check import PlatformKernelBinding
    from cozone.gui.platform_support import PlatformSupportDialog
    from tests import qt_helpers

    QDesktopServices.openUrl = forbidden
    events = destination / "lifecycle.jsonl"

    def mark(stage, **values):
        value = dict(stage=stage, mode=args.mode, time=time.perf_counter(), thread=threading.get_ident(), **values)
        with events.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(value, ensure_ascii=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        print("V024_MINIMAL " + json.dumps(value, ensure_ascii=True), flush=True)

    previous = None

    def qt_message(mode, context, message):
        mark("qt-message", message=str(message), severity=getattr(mode, "value", str(mode)),
             file=getattr(context, "file", None), line=getattr(context, "line", None))
        if previous is not None:
            previous(mode, context, message)
        else:
            print(str(message), file=sys.stderr, flush=True)

    previous = qInstallMessageHandler(qt_message)
    app = QApplication([str(Path(__file__))])
    app.setApplicationName("COZONEKernelLifecycle")
    app.setQuitOnLastWindowClosed(False)
    qt_helpers.keep_style_sheet_caches()
    theme.bootstrap(app, "light")
    app_token = hex(getCppPointer(app)[0])
    app.destroyed.connect(lambda *_: mark("application-destroyed", original_handle=app_token))
    report = dict(mode=args.mode, ok=False, forbidden_attempts=forbidden_attempts, app_original_handle=app_token)
    dialog = binding = controller = None

    def home_guard():
        values = {"Path.home": str(Path.home()), "app_dir": str(app_dir())}
        for key in ("AppDataLocation", "AppLocalDataLocation", "CacheLocation", "GenericCacheLocation", "GenericDataLocation"):
            values[key] = QStandardPaths.writableLocation(getattr(QStandardPaths.StandardLocation, key))
        for key, value in values.items():
            assert value and Path(value).resolve().is_relative_to(home), (key, value)
        return values

    def active_call_then_return():
        # Only this inner scope owns dialog/binding Python references. Match
        # the original call returning before the controllers fixture pump.
        local_dialog = PlatformSupportDialog()
        local_controller = LocalKernelController(command_factory=lambda: list(allowed_command), deadline=2)
        got = []
        local_controller.result_ready.connect(got.append)
        local_context = KernelCheckContext("youtube", "a" * 64, "b" * 64, "", "c" * 64,
            str(home / "AppData/Roaming/COZONE"), (KernelExpectation("yt_dlp"),))
        local_view = dict(key="youtube", label="真实传输最小生命周期", summary="仅fake transport，不是内核证据",
            capabilities=(), accepted_links=(), refused_links=(), evidence=(), kernel_version="?",
            kernel_state="unknown", kernel_reason="未验证离线能力", advice=(), can_check=True)
        local_binding = None
        if args.mode == "active-binding":
            local_binding = PlatformKernelBinding(local_dialog, local_controller,
                context_factory=lambda key: local_context, view_factory=lambda key: local_view)
            local_binding.refresh_context("youtube")
            local_dialog.check_button.click()
        else:
            local_dialog.set_view(local_view)
            local_controller.request(local_context, check=True)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if not local_controller.busy and any(r.state == "unknown" for r in got):
                break
            time.sleep(.002)
        assert not local_controller.busy and any(r.state == "unknown" for r in got)
        assert local_controller.statistics()["started"] == 2 and local_controller.statistics()["max_active"] == 1
        assert not any(r.state == "passed" for r in got), "transport is not actual compatibility evidence"
        report["dialog_original_handle"] = hex(getCppPointer(local_dialog)[0])
        report["active_terminal"] = [r.state for r in got if r.state != "unchecked"]
        references = dict(dialog=weakref.ref(local_dialog),
                          binding=weakref.ref(local_binding) if local_binding is not None else None)
        mark("active-call-close-before", shown=local_dialog.isVisible(), controller=local_controller.statistics())
        local_dialog.close()
        mark("active-call-close-after", binding_closed=local_binding._closed if local_binding is not None else None)
        return local_controller, references

    try:
        report["home_before"] = home_guard()
        if args.mode.startswith("active-"):
            script = home / "only-fake-transport.py"
            script.write_text("""import sys
from dataclasses import replace
sys.path.insert(0,sys.argv[1])
from cozone.core.local_kernel_check import *
r=LocalKernelCheckRequest.from_bytes(sys.stdin.buffer.read(MAX_WIRE_BYTES+1))
out=LocalKernelCheckResponse.failure(r,'unknown','fixture_transport_only')
if r.phase=='snapshot':
 observations=tuple(KernelObservation(k.name,'','builtin','fake-origin','a'*64,(LocalCallCheck('fake_source_snapshot','passed'),)) for k in r.context.kernels)
 out=replace(out,state='snapshot',observations=observations,record_sha256='f'*64)
sys.stdout.buffer.write(out.to_bytes());sys.stdout.buffer.flush()
""", "utf-8")
            allowed_command = [sys.executable, "-I", "-B", "-X", "utf8", str(script), str(ROOT)]
            controller, references = active_call_then_return()
            mark("active-call-scope-returned", weak_dialog_alive=references["dialog"]() is not None,
                 weak_binding_alive=references["binding"]() is not None if references["binding"] is not None else None)
        else:
            dialog = PlatformSupportDialog()
            report["dialog_original_handle"] = hex(getCppPointer(dialog)[0])
            view = dict(key="youtube", label="最小本地生命周期", summary="未执行任何内核调用", capabilities=(),
                        accepted_links=(), refused_links=(), evidence=(), kernel_version="?", kernel_state="unknown",
                        kernel_reason="尚未检查", advice=(), can_check=False)
            if args.mode == "binding-idle":
                controller = LocalKernelController(command_factory=forbidden)
                context = KernelCheckContext("youtube", "a" * 64, "b" * 64, "", "c" * 64,
                    str(home / "AppData/Roaming/COZONE"), (KernelExpectation("yt_dlp"),))
                binding = PlatformKernelBinding(dialog, controller, context_factory=lambda key: context,
                                                view_factory=lambda key: view)
                binding.refresh_context("youtube")
                assert controller.statistics()["started"] == 0 and not controller.statistics()["thread_alive"]
            else:
                dialog.set_view(view)
            assert not dialog.isVisible()
            mark("dialog-close-before", shown=dialog.isVisible(), app_valid=isValid(app))
            dialog.close()
            mark("dialog-close-after", binding_closed=binding._closed if binding is not None else None,
                 app_valid=isValid(app))
        if controller is not None:
            controller.close()
        # Match the existing fixture's first pump even when no service ran.
        mark("original-first-event-pump-before", app_valid=isValid(app))
        QApplication.processEvents()
        mark("original-first-event-pump-after", app_valid=isValid(app))
        if controller is not None:
            deadline = time.monotonic() + 5
            while controller.statistics()["thread_alive"] and time.monotonic() < deadline:
                QApplication.processEvents()
                time.sleep(.002)
            assert controller.statistics()["closed"] and not controller.statistics()["thread_alive"]
            report["controller_statistics"] = controller.statistics()
            controller.deleteLater()
        mark("original-deferred-delete-before")
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        mark("original-deferred-delete-after", app_valid=isValid(app), dialog_valid=isValid(dialog) if dialog is not None else None)
        assert QApplication.instance() is app and isValid(app)
        report["close_pump_completed"] = True
        report["ok"] = True
    except BaseException:
        report["error"] = traceback.format_exc()
        print(report["error"], file=sys.stderr, flush=True)
    finally:
        try:
            if controller is not None:
                controller.close()
                assert not controller.statistics()["thread_alive"] and controller.statistics()["active"] == 0
            report["helpers"] = []
            for item in original_helpers:
                process = item["process"]
                assert process.poll() is not None
                handle = getattr(process, "_handle", None)
                record = {k: v for k, v in item.items() if k != "process"}
                record.update(exit_code=process.returncode, reaped=True, handle_closed=None)
                if handle is not None:
                    handle.Close()
                    record["handle_closed"] = bool(handle.closed)
                report["helpers"].append(record)
            report["helper_count"] = len(original_helpers)
            if dialog is not None and isValid(dialog):
                dialog.close()
            for widget in app.topLevelWidgets():
                widget.close()
                widget.deleteLater()
            mark("normal-cleanup-deferred-before")
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            mark("normal-cleanup-deferred-after")
            qt_helpers._SHEET_ANCHOR = None
            report["home_after"] = home_guard()
            report["cleanup_complete"] = not any(w.isVisible() for w in app.topLevelWidgets())
        except BaseException:
            report["ok"] = False
            report["cleanup_error"] = traceback.format_exc()
            print(report["cleanup_error"], file=sys.stderr, flush=True)
        QTimer.singleShot(0, app.quit)
    mark("normal-app-exec-before")
    report["app_exec_return"] = app.exec()
    mark("normal-app-exec-after", return_code=report["app_exec_return"])
    report["ok"] = bool(report["ok"] and report["cleanup_complete"] and report["app_exec_return"] == 0
                        and not forbidden_attempts and report["home_before"] == report["home_after"])
    (destination / "child-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", "utf-8")
    qInstallMessageHandler(previous)
    if report["ok"]:
        print("V024 MINIMAL LIFECYCLE NORMAL EXIT", flush=True)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
