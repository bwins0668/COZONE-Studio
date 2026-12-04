"""Real Base Main, same path + different query, two distinct original PDFs.

No -> fresh login Yes A -> fresh login Yes B uses independent private profiles.
The catalog, anchor title, suggested filename and download path are identical;
only file_id=A/B in the selected GET query identifies the different file.

Only the fixed preset data and the real manager/browser constructor inputs are
injected. No platform account, user profile, public download, business method,
worker command, response or payload is replaced.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

if __name__ == "__main__" and "--connection-query-child" in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.mark.skip(reason="v0.30 简化页面已移除页面上的账号来源入口；此流程测试针对旧界面")
def test_real_main_same_path_distinct_query_downloads_two_pdfs(og_tmp, request):
    parent_evidence = request.config.getoption("og_evidence_dir", default=None)
    evidence = (Path(parent_evidence).parent / "connection-query-workflow"
                if parent_evidence is not None else og_tmp / "connection-query-workflow")
    evidence.mkdir(parents=True)
    environment = dict(os.environ)
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        folder = evidence / "isolated" / key
        folder.mkdir(parents=True)
        environment[key] = str(folder)
    environment["HOMEDRIVE"], environment["HOMEPATH"] = os.path.splitdrive(environment["HOME"])
    for key in tuple(environment):
        if key.casefold() in {"ffreport", "imageio_ffmpeg_exe", "cozone_collection_pipe", "cozone_collection_nonce"}:
            environment.pop(key)
    environment.update(QT_QPA_PLATFORM="offscreen", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
        QTWEBENGINE_REMOTE_DEBUGGING="0", HTTP_PROXY="", HTTPS_PROXY="", ALL_PROXY="",
        NO_PROXY="127.0.0.1,localhost", QTWEBENGINE_CHROMIUM_FLAGS="--disable-background-networking "
        "--disable-component-update --disable-sync --disable-extensions --disable-gpu --disable-quic "
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    command = [sys.executable, "-I", "-B", "-X", "utf8", "-X", "faulthandler", str(Path(__file__).resolve()),
               "--connection-query-child", str(evidence)]
    timed_out = False
    with (evidence / "stdout.log").open("wb") as out, (evidence / "stderr.log").open("wb") as err:
        try:
            process = subprocess.run(command, cwd=evidence, env=environment, stdout=out, stderr=err, timeout=120)
            returncode = process.returncode
        except subprocess.TimeoutExpired:
            timed_out, returncode = True, -1
    (evidence / "test-source.py").write_bytes(Path(__file__).read_bytes())
    (evidence / "child-exit.json").write_text(json.dumps(dict(command=command, returncode=returncode,
        budget_seconds=120, timed_out=timed_out), ensure_ascii=False, indent=2), encoding="utf-8")
    if not (evidence / "result.json").is_file():
        (evidence / "result.json").write_text(json.dumps(dict(ok=False,
            error="child did not produce its report; inspect original stdout/stderr", timed_out=timed_out,
            returncode=returncode)), encoding="utf-8")
    if not (evidence / "byte-manifest.json").is_file():
        (evidence / "byte-manifest.json").write_text("{}\n", encoding="utf-8")
    result = json.loads((evidence / "result.json").read_text(encoding="utf-8"))
    pins = {}
    for name in ("result.json", "stdout.log", "stderr.log", "test-source.py", "child-exit.json", "byte-manifest.json"):
        raw = (evidence / name).read_bytes()
        pins[name] = dict(path=str(evidence / name), bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    (evidence / "witness.json").write_text(json.dumps(dict(nodeid=request.node.nodeid, observed=result,
        metadata=pins, actual_payload_retained_outside_metadata_archive=True), ensure_ascii=False, indent=2), encoding="utf-8")
    assert returncode == 0 and not timed_out and result.get("ok") is True, str(evidence) + "\n" + json.dumps(result, ensure_ascii=False)
    assert result["real_main_confirmation_responses"] == ["No", "YesA", "YesB"]
    assert result["no_offer_zero_tasks_and_no_native_accept_or_app_output"]
    assert result["actual_main_two_distinct_admissions"] and result["real_cli_workers"]
    assert result["two_distinct_query_files_verified"] and result["first_file_unchanged_after_second"]
    assert len({value["saved_file"]["path"] for value in result["books"]}) == 2
    assert all(value["task_result"] == dict(status="done", ok=1, total=1, skip=0, fail=0) for value in result["books"])
    assert not result["before_close_release_snapshot"]["retained_stages"]
    assert result["all_sessions_off_the_record"] and result["all_browsers_closed"]
    assert result["server_stopped"] and result["manager_physical_active_final"] == 0
    assert result["scheduler_job_active_before_shutdown"] == result["scheduler_job_active_final"] == 0
    assert result["all_task_threads_exited"] and result["no_fixture_owner_threads"]
    assert not result["qt_errors"] and not result["forbidden_profile_attempts"]


def _child(evidence):
    import ctypes
    from ctypes import wintypes
    import gc
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import secrets
    import threading
    import time
    import traceback
    from urllib.parse import parse_qs, urlsplit

    from PySide6.QtCore import QCoreApplication, QEvent, QTimer, Qt
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    from PySide6 import QtWebEngineWidgets  # noqa: F401
    from PySide6.QtWebEngineCore import QWebEngineDownloadRequest
    from PySide6.QtWidgets import QApplication, QMessageBox
    from PySide6.QtTest import QTest
    import shiboken6

    from cozone import __version__
    from cozone.core.legacy_names import LEGACY_APP_NAME, PRODUCT_NAME
    from cozone.core.collection_connection import ConnectionPreset, connection_output_path
    from cozone.core.ebook_validation import validate_ebook_file
    from cozone.core.settings import Settings, app_dir
    from cozone.core import scheduler as S
    from cozone.core.task_state import DONE, FAILED, CANCELED
    from cozone.gui.collection_connection_browser import BrowserConnectionWidget
    from cozone.gui import collection_connection_dialog as connection_module
    from cozone.gui.main_window import MainWindow
    from tests.test_v028_ebook_validation import pdf_bytes

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    output_root = evidence / "payload-output"
    source_threads = set(threading.enumerate())
    payloads = {"A": pdf_bytes(), "B": pdf_bytes().replace(b"300 300", b"301 301")}
    assert payloads["A"] != payloads["B"] and len(payloads["A"]) == len(payloads["B"])
    cookie, file_token = "controlled_" + secrets.token_hex(12), secrets.token_hex(12)
    private_values = [cookie, file_token]
    observed, spawned, events, confirms, lifecycle, sessions, qt_errors, forbidden = [], [], [], [], [], [], [], []
    original_spawn, original_events = S.spawn_worker, S.iter_events
    original_manager = connection_module.CollectionConnectionManager
    original_presets = MainWindow._collection_connection_presets
    original_startup = MainWindow._startup_hooks
    original_excepthook = sys.excepthook
    original_profile = sys.getprofile()
    native_api_calls, phase = [], ["setup"]
    selection_observations, book_results = [], []
    server = server_thread = window = manager = scheduler = page = None
    report = dict(ok=False, scenario="base_Main_No_fresh_login_YesA_fresh_login_YesB_same_path_query",
        source_head=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parents[1],
                                            encoding="utf-8").strip(), version=__version__,
        real_main=True, real_manager=True, real_browser=True, real_scheduler=True,
        direct_engine_invocation=False, child_pid=os.getpid(), parent_pid=os.getppid(),
        fixture_inputs="Fixed preset lookup, real manager constructor _preset_provider/browser_factory, and owned native downloadPath",
        startup_hooks_suppressed=True, public_platform_accounts_used=False,
        main_confirmations=confirms, session_observations=sessions, lifecycle=lifecycle,
        actual_spawns=spawned, events=events, books=book_results, selection_observations=selection_observations,
        native_api_calls=native_api_calls,
        private_profile_paths={key: os.environ[key] for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP")},
        test_source_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    manifest = {}
    for name, data in payloads.items():
        (evidence / ("source-" + name + ".pdf")).write_bytes(data)
    report["original_source_payloads"] = {name: dict(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        for name, data in payloads.items()}
    report["fixture_query_contract"] = dict(catalog_path="/catalog.html", selected_download_path="/download.pdf",
        file_ids=["A", "B"], same_suggested_filename="owned.pdf", same_anchor_text="Owned PDF",
        query_token_is_RAM_only=True, independent_private_login_per_request=True)

    forbidden_profiles = {name.casefold() for name in (LEGACY_APP_NAME, PRODUCT_NAME)}
    allowed_profile = Path(os.environ["APPDATA"]).resolve()

    def audit(event, values):
        if event in ("open", "os.listdir", "os.scandir") and values and isinstance(values[0], (str, bytes)):
            try:
                actual = Path(os.fsdecode(values[0])).resolve()
                parts = tuple(part.casefold() for part in actual.parts)
                real_profile = any(
                    parts[index : index + 2] == ("appdata", "roaming") and name in forbidden_profiles
                    for index, name in enumerate(parts[2:])
                )
                if real_profile and not actual.is_relative_to(allowed_profile):
                    forbidden.append(dict(event=event, path=str(actual)))
                    raise AssertionError("Daily application profile access forbidden")
            except (OSError, ValueError):
                pass

    sys.addaudithook(audit)
    sys.excepthook = lambda kind, value, tb: qt_errors.append("".join(traceback.format_exception(kind, value, tb)))

    def native_profile(_frame, event, function):
        if event == "c_call" and getattr(function, "__name__", "") in ("accept", "cancel"):
            download = getattr(function, "__self__", None)
            if isinstance(download, QWebEngineDownloadRequest) and shiboken6.isValid(download):
                native_api_calls.append(dict(phase=phase[0], method=function.__name__, id=download.id(),
                    page_id=id(download.page()), current_state=download.state().name,
                    received=download.receivedBytes(), at=time.monotonic()))

    def pump():
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def until(condition, seconds=15, label="bounded real Main workflow"):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            pump()
            if condition():
                return
            time.sleep(.005)
        raise AssertionError(label + " timed out")

    def until_dom(browser_page, expression):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            values = []
            browser_page.runJavaScript(expression, values.append)
            until(lambda: bool(values), seconds=2, label="owned DOM callback")
            if values[0] is True:
                return
            time.sleep(.01)
        raise AssertionError("owned login DOM not ready")

    def file_pin(path):
        raw = path.read_bytes()
        return dict(path=str(path), bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())

    def active_job_count():
        class Accounting(ctypes.Structure):
            _fields_ = [(key, ctypes.c_int64) for key in ("user", "kernel", "period_user", "period_kernel")] + [
                (key, wintypes.DWORD) for key in ("faults", "total", "active", "terminated")]
        handle = scheduler._job.handle
        assert handle, "real Scheduler Windows Job handle required"
        function = ctypes.WinDLL("kernel32", use_last_error=True).QueryInformationJobObject
        function.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        function.restype = wintypes.BOOL
        value = Accounting()
        assert function(handle, 1, ctypes.byref(value), ctypes.sizeof(value), None)
        return int(value.active)

    def workers_finished():
        with scheduler._lock:
            threads = [thread for values in scheduler._task_threads.values() for thread in values]
            threads += list(scheduler._worker_threads.values())
        return not any(getattr(thread, "is_alive", lambda: False)() for thread in threads)

    def observed_spawn(*args, **kwargs):
        process = original_spawn(*args, **kwargs)
        private = kwargs.get("worker_env") or {}
        private_values.extend(str(private[key]) for key in ("COZONE_COLLECTION_PIPE", "COZONE_COLLECTION_NONCE") if private.get(key))
        spawned.append(dict(pid=process.pid, argv=list(process.args), worker_environment_keys=sorted(private),
                            real_original_spawn=True))
        return process

    def observed_events(process):
        for event in original_events(process):
            events.append(event)
            yield event

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, mime, body, *, status=200, headers=()):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            for key, value in headers:
                self.send_header(key, value)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            self.rfile.read(min(int(self.headers.get("Content-Length", "0")), 1024))
            observed.append(dict(method="POST", path=urlsplit(self.path).path, cookie_present=False, file_authorized=False))
            if self.path == "/login":
                self.send("text/html", b"", status=303,
                    headers=(("Set-Cookie", "og_auth=" + cookie + "; Path=/; HttpOnly; SameSite=Lax"),
                             ("Location", "/catalog.html")))
            else:
                self.send("text/plain", b"missing", status=404)

        def do_GET(self):
            parsed = urlsplit(self.path)
            path, query = parsed.path, parse_qs(parsed.query)
            book = (query.get("file_id") or [""])[0]
            authenticated = "og_auth=" + cookie in self.headers.get("Cookie", "")
            authorized = authenticated and query.get("download_token") == [file_token] and book in payloads
            observed.append(dict(method="GET", path=path, cookie_present=authenticated,
                                 file_authorized=authorized, file_id=book if book in payloads else None))
            if path == "/login.html":
                self.send("text/html", b'<!doctype html><title>Owned synthetic login</title>'
                    b'<form method="post" action="/login"><input name="synthetic"><button>Login</button></form>')
            elif path == "/catalog.html":
                body = ('<!doctype html><title>Owned original books</title>' + ''.join(
                    '<a id="download-' + name + '" href="/download.pdf?file_id=' + name + '&amp;download_token=' + file_token +
                    '" download="owned.pdf">Owned PDF</a>' for name in ("A", "B"))).encode()
                self.send("text/html", body if authenticated else b"<html>Login required</html>", status=200 if authenticated else 401)
            elif path == "/download.pdf":
                self.send("application/pdf" if authorized else "text/html", payloads[book] if authorized else b"<html>Login required</html>",
                    status=200 if authorized else 401, headers=(("Content-Disposition", 'attachment; filename="owned.pdf"'),) if authorized else ())
            else:
                self.send("text/plain", b"missing", status=404)

    try:
        for key, raw_path in report["private_profile_paths"].items():
            assert Path(raw_path).resolve() == (evidence / "isolated" / key).resolve()
        assert app_dir().resolve().is_relative_to(evidence)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=False)
        server_thread.start()
        origin = "http://127.0.0.1:" + str(server.server_port)
        preset = ConnectionPreset("controlled-books", "Owned synthetic account source", "ebooks",
            "Original local PDF only; no external platform identity", "controlled_books",
            origin + "/login.html", origin + "/login.html", True, False)
        def presets(kind):
            return (preset,) if kind == "ebooks" else ()

        def real_manager_constructor(parent=None):
            value = original_manager(parent=parent, _preset_provider=presets,
                browser_factory=lambda item, parent=None: BrowserConnectionWidget(item, parent, test_origin=origin))
            assert isinstance(value, original_manager)
            report["actual_manager_original_class"] = type(value).__module__ + "." + type(value).__name__
            value.selection_ready.connect(lambda selection: selection_observations.append(dict(
                request_id=selection.request_id, item_id=selection.item_id, option_id=selection.option_id,
                source_page=selection.source_url, title=selection.title, format=selection.format)))
            return value

        connection_module.CollectionConnectionManager = real_manager_constructor
        MainWindow._collection_connection_presets = staticmethod(presets)
        MainWindow._startup_hooks = lambda self: None
        settings = Settings(out_dir=str(output_root), check_updates=False, restore_tasks=False,
            minimize_to_tray=False, watch_clipboard=False, auto_update_kernel=False, use_system_proxy=False,
            health_probe=False, onboarding_state="done", last_seen_version=__version__, auto_retry=0,
            min_free_gb=0, max_file_mb=2, max_tasks=1, speed_limit_kb=0, global_download_kb=0)
        settings.health_probe_scope = "off"
        settings.proxy_policy["sites"], settings.proxy, settings.limits["sites"] = "global", "", 1
        report["actual_settings"] = dict(out_dir=settings.out_dir, proxy=settings.proxy_for("sites"),
            site_proxy_policy=settings.proxy_policy["sites"], use_system_proxy=False, speed_limit_kb=0,
            global_download_kb=0, reserve_gb=settings.reserve_gb(), max_file_mb=2)
        window = MainWindow(settings)
        window.show()
        window._set_paused(False)
        scheduler = window.sched
        page = window.set_workspace("ebooks")
        pump()
        assert not scheduler.tasks and not hasattr(window, "_collection_connection_manager")
        S.spawn_worker, S.iter_events = observed_spawn, observed_events
        sys.setprofile(native_profile)

        def open_fresh_offer(response_name, book):
            nonlocal manager
            phase[0] = response_name
            assert page.connection_button.isVisible() and page.connection_button.isEnabled()
            actions = [action for action in page.connection_menu.actions() if not action.isSeparator()]
            assert len(actions) == 2
            actions[0].trigger()  # Actual page menu -> production Main lazy factory/open_source.
            manager = window._collection_connection_manager
            assert isinstance(manager, original_manager)
            assert manager.owner_guard_factory.__self__ is scheduler
            assert manager.owner_guard_factory.__func__ is S.Scheduler.capture_connection_owner_guard
            request_id = window._collection_connection_request.request_id
            dialog = manager._dialogs[request_id]
            assert dialog.source_combo.currentData() == preset.id
            assert not dialog.session_id
            QTest.mouseClick(dialog.login_button, Qt.MouseButton.LeftButton)
            until(lambda: bool(dialog.session_id), label="real source login button")
            session = manager._sessions[dialog.session_id]
            browser = session.browser
            until(lambda: browser._page is not None, label="real off-record browser")
            profile, browser_page = browser._profile, browser._page
            native_directory = evidence / "native-downloads" / str(request_id)
            native_directory.mkdir(parents=True)
            profile.setDownloadPath(str(native_directory))
            assert Path(profile.downloadPath()).resolve() == native_directory.resolve()
            row = dict(request_id=request_id, response=response_name, file_id=book, native_requests=[],
                       owned_native_download_directory=str(native_directory),
                       off_the_record=profile.isOffTheRecord() and profile.storageName() == "")
            sessions.append(row)
            assert row["off_the_record"]
            profile.destroyed.connect(lambda: lifecycle.append((request_id, "profile")))
            browser_page.destroyed.connect(lambda: lifecycle.append((request_id, "page")))

            def native_observed(download):
                native = dict(states=[download.state().name], received_at_observation=download.receivedBytes(),
                    id=download.id(), page_id=id(download.page()), is_save_page=download.isSavePageDownload(),
                    download_directory=download.downloadDirectory(), download_file_name=download.downloadFileName(),
                    state_changes=[])
                row["native_requests"].append(native)

                def changed(state):
                    native["states"].append(state.name)
                    valid = shiboken6.isValid(download)
                    native["state_changes"].append(dict(announced=state.name,
                        current=download.state().name if valid else "destroyed",
                        received=download.receivedBytes() if valid else None, at=time.monotonic()))

                download.stateChanged.connect(changed, Qt.ConnectionType.DirectConnection)

            profile.downloadRequested.connect(native_observed, Qt.ConnectionType.DirectConnection)
            browser.transfer_finished.connect(lambda job_id, result: row.setdefault("browser_terminal", []).append(
                dict(job_id=job_id, report={key: value for key, value in dict(result).items() if key != "url"})))
            loaded = []
            browser_page.loadFinished.connect(lambda ok: loaded.append((browser_page.url().path(), bool(ok))))
            until(lambda: browser_page.url().path() == "/login.html", label="owned login navigation")
            until_dom(browser_page, "document.readyState === 'complete' && Boolean(document.querySelector('form input'))")
            # Explicit anonymous denial is generated by the original local service.
            before_denials = sum(value["path"] == "/download.pdf" and not value["cookie_present"] for value in observed)
            browser_page.runJavaScript("fetch('/download.pdf?file_id=" + book + "').catch(()=>{})")
            until(lambda: sum(value["path"] == "/download.pdf" and not value["cookie_present"] for value in observed) > before_denials)
            before_logins = sum(value["method"] == "POST" and value["path"] == "/login" for value in observed)
            browser_page.runJavaScript("document.querySelector('input').value='owned';document.forms[0].requestSubmit()")
            until(lambda: ("/catalog.html", True) in loaded and sum(value["method"] == "POST" and value["path"] == "/login"
                for value in observed) > before_logins, label="fresh HttpOnly login")
            browser_page.runJavaScript("document.getElementById('download-" + book + "').click()")
            until(lambda: dialog.offer_button.isEnabled() and bool(dialog._links), label="real intercepted native offer")
            assert not browser.active_job_ids
            assert dialog.format_combo.currentData() == "pdf"
            return request_id, browser, dialog

        def offer_and_answer(dialog, response_name):
            before = len(confirms)
            timer = QTimer(window, interval=5)

            def answer():
                boxes = [box for box in QApplication.topLevelWidgets()
                         if isinstance(box, QMessageBox) and box.parent() is window and box.isVisible()]
                if not boxes:
                    return
                box = boxes[0]
                timer.stop()
                try:
                    assert box.textFormat() == Qt.TextFormat.PlainText
                    assert box.windowTitle() == "确认电子书授权文件下载"
                    assert str(output_root) in box.text() and ".pdf" in box.text()
                    assert "系统网络" in box.informativeText() and "精确限速" in box.informativeText()
                    assert box.defaultButton() is box.button(QMessageBox.StandardButton.No)
                    confirms.append(dict(title=box.windowTitle(), text=box.text(), informative=box.informativeText(),
                        detailed=box.detailedText(), plain_text=True, default_no=True, response=response_name))
                    button = QMessageBox.StandardButton.No if response_name == "No" else QMessageBox.StandardButton.Yes
                    QTest.mouseClick(box.button(button), Qt.MouseButton.LeftButton)
                except BaseException:
                    qt_errors.append(traceback.format_exc())
                    QTest.mouseClick(box.button(QMessageBox.StandardButton.No), Qt.MouseButton.LeftButton)

            timer.timeout.connect(answer)
            timer.start()
            QTest.mouseClick(dialog.offer_button, Qt.MouseButton.LeftButton)
            until(lambda: len(confirms) == before + 1, label="production Main QMessageBox response")
            timer.stop()
            timer.deleteLater()
            assert not qt_errors

        no_id, no_browser, no_dialog = open_fresh_offer("No", "A")
        offer_and_answer(no_dialog, "No")
        assert not scheduler.tasks and not spawned and not manager._channels
        assert not no_browser.active_job_ids
        assert not output_root.exists() or not any(path.is_file() for path in output_root.rglob("*"))
        assert sessions[0]["native_requests"]
        report["no_phase_accept_calls"] = [value for value in native_api_calls if value["phase"] == "No" and value["method"] == "accept"]
        report["no_phase_cancel_calls"] = [value for value in native_api_calls if value["phase"] == "No" and value["method"] == "cancel"]
        assert not report["no_phase_accept_calls"] and report["no_phase_cancel_calls"]
        assert all(value["states"][-1] == "DownloadCancelled" for value in sessions[0]["native_requests"])
        assert not manager._jobs and not manager._retained_stages
        native_no_files = []
        for value in sessions[0]["native_requests"]:
            native_path = Path(value["download_directory"]).resolve()
            assert native_path.is_relative_to(evidence.resolve()), "Never inspect real user Downloads"
            native_no_files.extend(file_pin(path) for path in native_path.rglob("*") if path.is_file())
        assert not native_no_files
        report["no_native_directory_files"] = native_no_files
        report["no_state_signal_order_is_not_used_as_accept_or_zero_network_oracle"] = True
        until(lambda: (no_id, "profile") in lifecycle, label="declined off-record profile destruction")
        assert lifecycle.index((no_id, "page")) < lifecycle.index((no_id, "profile"))
        assert not manager._channels
        report["no_offer_zero_tasks_and_no_native_accept_or_app_output"] = True
        report["no_response_may_still_have_requested_http_headers_or_chromium_cache"] = True

        completed_ids, targets, before_first_stat = [], [], None
        for ordinal, book in enumerate(("A", "B"), 1):
            response_name = "Yes" + book
            request_id, browser, dialog = open_fresh_offer(response_name, book)
            assert request_id != no_id and request_id not in completed_ids
            completed_ids.append(request_id)
            offer_and_answer(dialog, response_name)
            admission = dict(window._connection_last_admission)
            row = dict(file_id=book, admission=admission, session_request_id=request_id,
                       selection=dict(selection_observations[-1]), expected_payload_sha256=hashlib.sha256(payloads[book]).hexdigest())
            book_results.append(row)
            row["scheduler_task_count_at_admission"] = len(scheduler.tasks)
            row["actual_worker_count_at_admission"] = len(spawned)
            row["output_files_at_admission"] = [file_pin(path) for path in output_root.rglob("*") if path.is_file()]
            reused = scheduler.tasks.get(admission["task_id"])
            if reused is not None:
                row["admission_target_path"] = str(connection_output_path(reused.spec))
                row["admission_spec_id"] = reused.spec.id
                row["reused_existing_task"] = admission["status"] != "added"
            if targets:
                first_stat = targets[0].stat()
                report["first_file_at_second_admission"] = dict(
                    before=list(before_first_stat),
                    observed=[first_stat.st_dev, first_stat.st_ino, first_stat.st_mtime_ns, first_stat.st_size],
                    actual=file_pin(targets[0]))
            report["query_identity_observed_before_assertion"] = dict(
                selection_options=[value["option_id"] for value in selection_observations],
                selected_pages=[value["source_page"] for value in selection_observations],
                admission_statuses=[value["admission"]["status"] for value in book_results])
            assert admission["status"] == "added", "Distinct file query must create its own task: " + repr(admission)
            assert len(scheduler.tasks) == ordinal
            state = scheduler.tasks[admission["task_id"]]
            spec = state.spec
            serialized = json.dumps(spec.to_dict(), ensure_ascii=False, sort_keys=True)
            assert not any(value and value in serialized for value in private_values)
            assert "COZONE_COLLECTION_NONCE" not in serialized and "COZONE_COLLECTION_PIPE" not in serialized
            (evidence / ("task-spec-" + book + ".json")).write_text(json.dumps(spec.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            until(lambda: state.status in (DONE, FAILED, CANCELED), seconds=45, label="production CLI PDF " + book + " completion")
            until(workers_finished, label="natural CLI/task thread exit " + book)
            run = state._control_run_record
            row["task_result"] = dict(status=state.status, ok=state.ok, total=state.total, skip=state.skip, fail=state.fail)
            row["worker_run"] = dict(completed=run["completed"], exited=run["exited"], finished=run["finished"], code=run["code"])
            target = connection_output_path(spec)
            row["target_path"] = str(target)
            row["actual_payload_matches"] = target.is_file() and target.read_bytes() == payloads[book]
            if target.is_file():
                row["saved_file"] = file_pin(target)
            if targets:
                first_stat = targets[0].stat()
                report["first_file_after_second_attempt"] = dict(
                    before=list(before_first_stat),
                    observed=[first_stat.st_dev, first_stat.st_ino, first_stat.st_mtime_ns, first_stat.st_size],
                    actual=file_pin(targets[0]))
            assert state.status == DONE, state.message + "\n" + repr(state.logs[-8:])
            assert run["completed"] and run["exited"] and run["finished"] and run["code"] == 0
            assert run["proc"] is None and state.proc is None
            assert state.ok == 1 and state.total == 1 and state.skip == 0 and state.fail == 0, repr(row)
            until(lambda: active_job_count() == 0, label="natural worker Job empty " + book)
            assert row["actual_payload_matches"] and validate_ebook_file(target, "pdf") == ".pdf"
            assert str(target) in confirms[ordinal]["text"]
            assert not targets or target != targets[0], "Different file query must have a distinct final path"
            targets.append(target)
            assert set(path for path in output_root.rglob("*") if path.is_file()) == set(targets)
            assert len(spawned) == ordinal and spawned[-1]["pid"] != os.getpid() and "--worker" in spawned[-1]["argv"]
            assert {"COZONE_COLLECTION_PIPE", "COZONE_COLLECTION_NONCE"} <= set(spawned[-1]["worker_environment_keys"])
            assert any("DownloadInProgress" in value["states"] or "DownloadCompleted" in value["states"]
                       for value in sessions[ordinal]["native_requests"])
            accepts = [value for value in native_api_calls if value["phase"] == response_name and value["method"] == "accept"]
            row["actual_native_accept_calls"] = accepts
            assert len(accepts) == 1
            assert any(value["path"] == "/download.pdf" and value["file_id"] == book and value["file_authorized"] for value in observed)
            task_text = json.dumps(state.to_dict(), ensure_ascii=False) + repr(state.logs) + json.dumps(events, ensure_ascii=False)
            assert not any(value and value in task_text for value in private_values)
            manifest["saved_" + book] = row["saved_file"]
            if book == "A":
                first_stat = target.stat()
                before_first_stat = (first_stat.st_dev, first_stat.st_ino, first_stat.st_mtime_ns, first_stat.st_size)
                row["file_stat_after_first_success"] = list(before_first_stat)
            else:
                first_stat = targets[0].stat()
                after_first_stat = (first_stat.st_dev, first_stat.st_ino, first_stat.st_mtime_ns, first_stat.st_size)
                assert after_first_stat == before_first_stat and targets[0].read_bytes() == payloads["A"]
                report["first_file_unchanged_after_second"] = dict(before=list(before_first_stat), after=list(after_first_stat))
        assert len({value["option_id"] for value in selection_observations[-2:]}) == 2
        assert len({value["item_id"] for value in selection_observations}) == 1
        assert len({value["source_page"] for value in selection_observations}) == 1
        assert len({value["saved_file"]["sha256"] for value in book_results}) == 2
        assert len(set(completed_ids + [no_id])) == 3
        stages = []
        for session in sessions[1:]:
            terminal = session.get("browser_terminal", [])
            assert terminal, "Real browser must report each downloaded stage"
            for value in terminal:
                stage = Path(value["report"]["path"]).resolve()
                assert stage.is_relative_to(output_root.resolve()) and stage.parent.name.startswith(".og-connection-")
                stages.append(dict(path=str(stage), directory=str(stage.parent), path_exists=stage.exists(), directory_exists=stage.parent.exists()))
        report["before_close_release_snapshot"] = dict(retained_stages=list(manager.retained_stages), owned_stage_paths=stages,
            main_notice_history=[list(value) for value in window.notices.history], lifecycle=[list(value) for value in lifecycle],
            manager_close_outcome=manager.close_outcome, manager_physical_active=manager.physical_active_count,
            scheduler_job_active=active_job_count(), scheduler_tasks=len(scheduler.tasks))
        assert not manager.retained_stages and not any(value["path_exists"] or value["directory_exists"] for value in stages)
        assert not list(output_root.rglob(".og-connection-*"))
        report.update(actual_main_two_distinct_admissions=[dict(value["admission"]) for value in book_results], real_cli_workers=True,
            two_distinct_query_files_verified=True, raw_files_verified=True,
            task_and_logs_have_no_cookie_payload_url_or_pipe_key=True,
            scheduler_job_active_before_shutdown=active_job_count())
        window._quitting = window._quit_force = True
        window.close()
        until(lambda: manager.physical_active_count == 0, label="Main close manager physical zero")
        until(workers_finished, label="Main close Scheduler threads zero")
        until(lambda: active_job_count() == 0, label="Main close Scheduler Job zero")
        for request_id in completed_ids:
            until(lambda: (request_id, "profile") in lifecycle, label="approved off-record profile destruction")
            assert lifecycle.index((request_id, "page")) < lifecycle.index((request_id, "profile"))
        report.update(manager_physical_active_final=manager.physical_active_count,
            scheduler_job_active_final=active_job_count(), all_task_threads_exited=workers_finished(),
            all_browsers_closed=True, all_sessions_off_the_record=all(value["off_the_record"] for value in sessions),
            page_before_own_profile=True, actual_spawns=spawned, main_confirmations=confirms,
            real_main_confirmation_responses=[value["response"] for value in confirms],
            session_observations=sessions, lifecycle=lifecycle, events=events)
        manager.deleteLater()
        until(lambda: not shiboken6.isValid(manager), label="manager QObject disposal after physical close")
        window.deleteLater()
        until(lambda: not shiboken6.isValid(window), label="Main QObject disposal")
        gc.collect()
        pump()
        assert not qt_errors and not forbidden
        assert not any(value and value in json.dumps(report, ensure_ascii=False) for value in private_values)
        report["ok"] = True
    except BaseException:
        error = traceback.format_exc()
        for value in private_values:
            if value:
                error = error.replace(value, "[synthetic-private]")
        report["error"] = error
        report["output_files_at_failure"] = [file_pin(path) for path in output_root.rglob("*") if path.is_file()]
    finally:
        sys.setprofile(original_profile)
        S.spawn_worker, S.iter_events = original_spawn, original_events
        connection_module.CollectionConnectionManager = original_manager
        MainWindow._collection_connection_presets = staticmethod(original_presets)
        MainWindow._startup_hooks = original_startup
        if window is not None and shiboken6.isValid(window):
            window._quitting = window._quit_force = True
            window.close()
        if manager is not None and shiboken6.isValid(manager):
            manager.close()
            for _ in range(200):
                pump()
                time.sleep(.005)
                if manager.physical_active_count == 0:
                    break
        if scheduler is not None:
            scheduler.shutdown()
            for _ in range(200):
                pump()
                time.sleep(.005)
                if workers_finished():
                    break
        if server is not None:
            server.shutdown()
            server.server_close()
            server_thread.join(3)
        report["server_stopped"] = server_thread is None or not server_thread.is_alive()
        report["method_observations"] = observed
        report["qt_errors"], report["forbidden_profile_attempts"] = qt_errors, forbidden
        report["no_fixture_owner_threads"] = not any(thread not in source_threads and thread.is_alive() and not thread.daemon
            for thread in threading.enumerate() if thread is not threading.current_thread())
        report["ok"] = bool(report["ok"] and report["server_stopped"] and report["no_fixture_owner_threads"])
        (evidence / "byte-manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        (evidence / "result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        sys.excepthook = original_excepthook
    return 0 if report["ok"] else 1


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--connection-query-child":
    raise SystemExit(_child(Path(sys.argv[2])))
