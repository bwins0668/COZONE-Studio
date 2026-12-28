"""Real browser session -> real Scheduler/CLI -> verified, exclusive file save.

The account cases use a generated, owned HTTP service. The optional public case
downloads an explicitly licensed Commons original; neither uses user accounts.
This exercises the manager's explicit-confirmation API, not Main's message box.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

if __name__ == "__main__" and "--connection-workflow-child" in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.mark.parametrize("scenario", ["authorized_pdf", "declined_offer", "public_commons"])
def test_real_browser_manager_scheduler_worker_file_workflow(og_tmp, scenario, request):
    parent_evidence = request.config.getoption("og_evidence_dir", default=None)
    # Retain actual output and metadata until the independent evidence reader
    # has checked them. The archive whitelist excludes the generated payload.
    evidence = (Path(parent_evidence).parent / "connection-workflow" / scenario
                if parent_evidence is not None else og_tmp / scenario)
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
               "--connection-workflow-child", str(evidence), scenario]
    timed_out = False
    with (evidence / "stdout.log").open("wb") as out, (evidence / "stderr.log").open("wb") as err:
        try:
            process = subprocess.run(command, cwd=evidence, env=environment, stdout=out, stderr=err, timeout=90)
            returncode = process.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            returncode = -1
    (evidence / "test-source.py").write_bytes(Path(__file__).read_bytes())
    (evidence / "child-exit.json").write_text(json.dumps(dict(command=command, returncode=returncode,
        budget_seconds=90, timed_out=timed_out), ensure_ascii=False, indent=2), encoding="utf-8")
    if not (evidence / "result.json").is_file():
        (evidence / "result.json").write_text(json.dumps(dict(ok=False, scenario=scenario,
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
        metadata=pins, actual_payloads_retained_outside_metadata_archive=True), ensure_ascii=False, indent=2), encoding="utf-8")
    assert returncode == 0 and not timed_out and result.get("ok") is True, str(evidence) + "\n" + json.dumps(result, ensure_ascii=False)
    assert result["off_the_record"] and result["all_browsers_closed"] and result["server_stopped"]
    assert result["manager_physical_active_final"] == 0 and result["scheduler_job_active_final"] == 0
    assert result["all_task_threads_exited"] and result["no_external_profile"]


def _child(evidence, scenario):
    import ctypes
    from ctypes import wintypes
    import gc
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from importlib.metadata import distribution
    import secrets
    import threading
    import time
    import traceback
    from urllib.parse import parse_qs, urlsplit
    import weakref

    from PySide6.QtCore import QCoreApplication, QEvent, Qt
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    from PySide6 import QtWebEngineWidgets  # noqa: F401
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    import shiboken6

    from cozone.core.collection_connection import ConnectionPreset, connection_output_path, connection_presets
    from cozone.core.ebook_validation import validate_ebook_file
    from cozone.core.models import TaskOptions
    from cozone.core import scheduler as S
    from cozone.core.task_state import DONE, FAILED, CANCELED
    from cozone.gui.collection_connection_browser import BrowserConnectionWidget
    from cozone.gui.collection_connection_dialog import CollectionConnectionManager
    from tests.test_v028_ebook_validation import pdf_bytes

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    payload = pdf_bytes()
    cookie = "controlled_" + secrets.token_hex(12)
    file_token = secrets.token_hex(12)
    observed = []
    browser_reports = []
    source_threads = set(threading.enumerate())
    stop = threading.Event()
    server = server_thread = manager = scheduler = browser = None
    profile = page = None
    order = []
    spawned = []
    process_refs = []
    changed = []
    source_private_values = [cookie, file_token]
    original_spawn = S.spawn_worker
    report = dict(ok=False, scenario=scenario, no_external_profile=True,
        confirmation_scope="Manager explicit selected API; Main message-box binding has separate tests",
        real_browser=True, real_scheduler=True, direct_engine_invocation=False,
        child_pid=os.getpid(), parent_pid=os.getppid(),
        test_source_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    byte_manifest = {}

    def pump():
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def until(condition, seconds=15):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            pump()
            if condition():
                return
            time.sleep(.005)
        raise AssertionError("bounded real workflow condition timed out")

    def until_dom(expression, seconds=15):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            result = []
            page.runJavaScript(expression, result.append)
            until(lambda: bool(result), seconds=min(2, max(.05, deadline - time.monotonic())))
            if result[0] is True:
                return
            pump(); time.sleep(.01)
        raise AssertionError("controlled page DOM was not ready")

    def record_file(path):
        raw = path.read_bytes()
        return dict(path=str(path), bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())

    def active_job_count():
        class Accounting(ctypes.Structure):
            _fields_ = [(key, ctypes.c_int64) for key in ("user", "kernel", "period_user", "period_kernel")] + [
                (key, wintypes.DWORD) for key in ("faults", "total", "active", "terminated")]
        handle = scheduler._job.handle
        if handle is None and bool(getattr(scheduler, "_stop", False)):
            return 0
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
        source_private_values.extend(str(private[key]) for key in ("COZONE_COLLECTION_PIPE", "COZONE_COLLECTION_NONCE") if private.get(key))
        spawned.append(dict(pid=process.pid, argv=list(process.args),
            worker_environment_keys=sorted(private), real_original_spawn=True))
        process_refs.append(weakref.ref(process))
        return process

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
            path = urlsplit(self.path).path
            authenticated = "og_auth=" + cookie in self.headers.get("Cookie", "")
            authorized = authenticated and parse_qs(urlsplit(self.path).query).get("download_token") == [file_token]
            observed.append(dict(method="GET", path=path, cookie_present=authenticated, file_authorized=authorized))
            if path == "/login.html":
                self.send("text/html", b'<!doctype html><title>Controlled login</title>'
                    b'<form method="post" action="/login"><input name="synthetic"><button>Login</button></form>')
            elif path == "/catalog.html":
                body = ('<!doctype html><title>Controlled public-domain book</title><a id="download" href="/private.pdf?download_token=' + file_token +
                        '" download="owned.pdf">Controlled PDF</a>').encode()
                self.send("text/html", body if authenticated else b"<html>Login required</html>", status=200 if authenticated else 401)
            elif path == "/private.pdf":
                self.send("application/pdf" if authorized else "text/html", payload if authorized else b"<html>Login required</html>",
                    status=200 if authorized else 401, headers=(("Content-Disposition", 'attachment; filename="owned.pdf"'),) if authorized else ())
            else:
                self.send("text/plain", b"missing", status=404)

    try:
        public = scenario == "public_commons"
        if not public:
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            server_thread = threading.Thread(target=server.serve_forever, daemon=False)
            server_thread.start()
            origin = "http://127.0.0.1:" + str(server.server_port)
            preset = ConnectionPreset("controlled-books", "Controlled account source", "ebooks",
                "Owned HTTP account workflow only", "controlled_books", origin + "/login.html", origin + "/login.html", True, False)
            manager = CollectionConnectionManager(_preset_provider=lambda kind: (preset,) if kind == "ebooks" else (),
                browser_factory=lambda value, parent=None: BrowserConnectionWidget(value, parent, test_origin=origin))
            request_id = manager.open_source(kind="ebooks", provider_id=preset.id)
        else:
            preset = next(value for value in connection_presets("music") if value.id == "commons-music-account")
            manager = CollectionConnectionManager()
            request_id = manager.open_source(kind="music", provider_id=preset.id, lossless_only=True)
        selections = []
        manager.selection_ready.connect(selections.append)
        until(lambda: bool(manager._sessions))
        session = next(iter(manager._sessions.values()))
        browser = session.browser
        until(lambda: browser._page is not None)
        profile, page = browser._profile, browser._page
        profile.destroyed.connect(lambda: order.append("profile"))
        page.destroyed.connect(lambda: order.append("page"))
        browser.transfer_finished.connect(lambda _job, value: browser_reports.append(dict(value)))
        report["off_the_record"] = profile.isOffTheRecord() and profile.storageName() == ""
        assert report["off_the_record"]
        loaded = []
        page.loadFinished.connect(lambda ok: loaded.append((page.url().path(), bool(ok))))
        if public:
            source_page = "https://commons.wikimedia.org/wiki/File:Bach_Astier_15.flac"
            browser.navigate(source_page)
            until(lambda: ("/wiki/File:Bach_Astier_15.flac", True) in loaded, 35)
            browser.collect_links()
            dialog = manager._dialogs[request_id]
            until(lambda: bool(dialog._links))
            index = next(index for index, link in enumerate(dialog._links)
                if urlsplit(link["url"]).hostname == "upload.wikimedia.org"
                and urlsplit(link["url"]).path.endswith("/Bach_Astier_15.flac"))
            dialog.links.setCurrentRow(index)
            dialog.format_combo.setCurrentIndex(dialog.format_combo.findData("flac"))
            expected = None
        else:
            # A failed request before login proves the fixture's payload is not
            # anonymously available. It creates no app file and no queue task.
            until(lambda: page.url().path() == "/login.html")
            until_dom("document.readyState === 'complete' && Boolean(document.querySelector('form input'))")
            page.runJavaScript("fetch('/private.pdf').catch(()=>{})")
            until(lambda: any(row["path"] == "/private.pdf" and not row["cookie_present"] for row in observed))
            page.runJavaScript("document.querySelector('input').value='owned';document.forms[0].requestSubmit()")
            until(lambda: ("/catalog.html", True) in loaded and any(row["path"] == "/catalog.html" and row["cookie_present"] for row in observed))
            page.runJavaScript("document.getElementById('download').click()")
            dialog = manager._dialogs[request_id]
            until(lambda: dialog.offer_button.isEnabled() and bool(dialog._links))
            assert not browser.active_job_ids
            expected = payload
        QTest.mouseClick(dialog.offer_button, Qt.MouseButton.LeftButton)
        until(lambda: len(selections) == 1)
        selection = selections[0]
        options = TaskOptions(images=False, videos=False, audios=public, documents=not public,
                              speed_limit_kb=0, min_free_mb=0, max_file_mb=2)
        ffmpeg = None
        if public:
            dist = distribution("imageio-ffmpeg")
            binaries = [Path(dist.locate_file(value)).resolve() for value in dist.files or ()
                if str(value).replace("\\", "/").startswith("imageio_ffmpeg/binaries/") and str(value).endswith(".exe")]
            assert len(binaries) == 1
            ffmpeg = str(binaries[0])
            assert hashlib.sha256(binaries[0].read_bytes()).hexdigest() == "2ce797a0f88d7f067180338fb227f7b1928ea727bd9a4d7a1d022f7c52af71a3"
        output_root = evidence / "payload-output"
        preview = manager.preview_spec(selection, str(output_root), options=options, ffmpeg=ffmpeg)
        serialized = json.dumps(preview.to_dict(), ensure_ascii=False, sort_keys=True)
        assert not any(value and value in serialized for value in source_private_values)
        assert "COZONE_COLLECTION_NONCE" not in serialized and "COZONE_COLLECTION_PIPE" not in serialized
        scheduler = S.Scheduler(lambda: (2, {"sites": 2}),
            lambda state: changed.append(dict(status=state.status, ok=state.ok, total=state.total)), auto_retry=lambda: 0)
        scheduler.connection_worker_environment = manager.worker_environment
        manager.owner_guard_factory = scheduler.capture_connection_owner_guard
        S.spawn_worker = observed_spawn
        if scenario == "declined_offer":
            manager.discard_selection(selection)
            assert not manager.is_selection_current(selection)
            assert not scheduler.tasks and not spawned and not browser.active_job_ids
            assert not manager._channels and not output_root.exists()
            report.update(explicit_fixture_confirmation=False, declined_offer_no_task=True,
                declined_offer_no_accepted_download=True, declined_offer_no_app_output=True,
                network_metadata_may_have_been_requested=True)
        else:
            spec = manager.create_spec(selection, str(output_root), selected=True, options=options, ffmpeg=ffmpeg)
            assert spec.to_dict() == preview.to_dict()
            (evidence / "task-spec.json").write_text(json.dumps(spec.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            admission = scheduler.admit(spec)
            assert admission.created and admission.task_id == spec.id
            manager.admission_result(spec, admission.created)
            until(lambda: scheduler.tasks[spec.id].status in (DONE, FAILED, CANCELED), 45)
            state = scheduler.tasks[spec.id]
            assert state.status == DONE, state.message + "\n" + repr(state.logs[-8:])
            until(workers_finished)
            run = state._control_run_record
            assert run["completed"] and run["exited"] and run["finished"] and run["code"] == 0
            assert run["proc"] is None and state.proc is None
            assert state.ok == 1 and state.total == 1
            target = connection_output_path(spec)
            actual = target.read_bytes()
            if public:
                assert len(actual) == 587565
                assert hashlib.sha256(actual).hexdigest() == "609e94d7b4475b0a213b12458732e56a3db4c306b9e6a9a94712be9ebb549542"
                from cozone.core.audio_quality import inspect_audio_file
                quality = inspect_audio_file(target)
                assert quality.verified and quality.lossless and quality.sample_rate == 44100 and quality.bit_depth == 16
                report["public_source_original_flac_and_strict_decode"] = True
            else:
                assert actual == expected and validate_ebook_file(target, "pdf") == ".pdf"
                assert any(row["path"] == "/private.pdf" and row["file_authorized"] for row in observed)
                report["cookie_authenticated_native_file_download"] = True
            byte_manifest["saved_file"] = record_file(target)
            assert len(spawned) == 1 and spawned[0]["pid"] != os.getpid()
            assert "--worker" in spawned[0]["argv"]
            assert {"COZONE_COLLECTION_PIPE", "COZONE_COLLECTION_NONCE"} <= set(spawned[0]["worker_environment_keys"])
            log_text = json.dumps(state.to_dict(), ensure_ascii=False) + repr(state.logs)
            assert not any(value and value in log_text for value in source_private_values)
            assert not list(output_root.rglob(".og-connection-*"))
            report.update(explicit_fixture_confirmation=True, real_cli_worker=True,
                worker_run=dict(completed=run["completed"], exited=run["exited"], finished=run["finished"], code=run["code"]),
                task_result=dict(status=state.status, ok=state.ok, total=state.total),
                raw_file_verified=True, task_and_logs_have_no_cookie_payload_url_or_pipe_key=True,
                saved_file=byte_manifest["saved_file"], no_staging_left=True)
        manager.close()
        until(lambda: manager.physical_active_count == 0)
        until(workers_finished)
        until(lambda: active_job_count() == 0)
        scheduler.shutdown()
        until(workers_finished)
        until(lambda: active_job_count() == 0)
        until(lambda: "profile" in order)
        assert order.index("page") < order.index("profile")
        manager.deleteLater()
        until(lambda: not shiboken6.isValid(manager))
        gc.collect(); pump()
        report.update(ok=True, page_before_profile=True, all_browsers_closed=True,
            manager_physical_active_final=0, scheduler_job_active_final=0,
            all_task_threads_exited=workers_finished(), actual_spawns=spawned,
            browser_terminal_reports=[{key: value for key, value in row.items()
                if key not in ("url",)} for row in browser_reports],
            method_observations=observed, state_changes=changed)
        assert not any(value and value in json.dumps(report, ensure_ascii=False) for value in source_private_values)
    except BaseException:
        report["error"] = traceback.format_exc()
    finally:
        S.spawn_worker = original_spawn
        if manager is not None and shiboken6.isValid(manager):
            manager.close()
            for _ in range(100):
                pump(); time.sleep(.005)
                if manager.physical_active_count == 0:
                    break
        if scheduler is not None:
            scheduler.shutdown()
            for _ in range(100):
                pump(); time.sleep(.005)
                if workers_finished():
                    break
        if server is not None:
            stop.set()
            server.shutdown(); server.server_close(); server_thread.join(3)
        report["server_stopped"] = server_thread is None or not server_thread.is_alive()
        report["method_observations"] = observed
        report["no_fixture_owner_threads"] = not any(thread not in source_threads and thread.is_alive() and not thread.daemon
            for thread in threading.enumerate() if thread is not threading.current_thread())
        (evidence / "byte-manifest.json").write_text(json.dumps(byte_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        (evidence / "result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["ok"] else 1


if __name__ == "__main__" and len(sys.argv) == 4 and sys.argv[1] == "--connection-workflow-child":
    raise SystemExit(_child(Path(sys.argv[2]), sys.argv[3]))
