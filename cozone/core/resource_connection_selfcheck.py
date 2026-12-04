"""Owned browser-session acceptance through the real Scheduler and worker.

Only synthetic loopback credentials are used. Secrets remain in RAM. A frozen
run must start this executable's ordinary --worker, never a source interpreter.
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import hashlib
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import json
from pathlib import Path
import secrets
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

SCHEMA = "cozone.connection-selfcheck.v0281"
LIMIT = 2 * 1024 * 1024


def _pin(path):
    raw = Path(path).read_bytes()
    return {"path": str(path), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def _pdf():
    content = b"BT /F1 12 Tf 20 250 Td (COZONE synthetic connection fixture) Tj ET\n"
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Count 1/Kids[3 0 R]>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 300]/Resources<</Font<</F1 4 0 R>>>>/Contents 5 0 R>>",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
        b"<</Length " + str(len(content)).encode() + b">>\nstream\n" + content + b"endstream",
    ]
    body, offsets = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"), [0]
    for index, value in enumerate(objects, 1):
        offsets.append(len(body))
        body.extend(str(index).encode() + b" 0 obj\n" + value + b"\nendobj\n")
    xref = len(body)
    body.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        body.extend(f"{offset:010} 00000 n \n".encode())
    body.extend(b"trailer\n<</Size 6/Root 1 0 R>>\nstartxref\n" + str(xref).encode() + b"\n%%EOF\n")
    return bytes(body)


def _secret_in(value, secret_values):
    if isinstance(value, str):
        return any(
            secret and (secret in value or json.dumps(secret, ensure_ascii=True)[1:-1] in value)
            for secret in secret_values
        )
    if isinstance(value, dict):
        return any(_secret_in(key, secret_values) or _secret_in(item, secret_values) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(_secret_in(item, secret_values) for item in value)
    return False


def _write_json(path, value, secret_values):
    if _secret_in(value, secret_values):
        raise AssertionError("private fixture capability appeared in diagnostic metadata")
    text = json.dumps(value, ensure_ascii=True, indent=2)
    path.write_text(text + "\n", "utf-8")
    return _pin(path)


class _PipeTap:
    """Forward the original binary stream unchanged and retain bounded bytes."""

    def __init__(self, stream):
        self.stream, self.raw = stream, bytearray()

    def _record(self, value):
        if len(self.raw) + len(value) > LIMIT:
            raise AssertionError("worker stdio exceeded the resource acceptance budget")
        self.raw.extend(value)

    def write(self, value):
        result = self.stream.write(value)
        self._record(value[:result])
        return result

    def __iter__(self):
        return self

    def __next__(self):
        value = next(self.stream)
        self._record(value)
        return value

    def __getattr__(self, name):
        return getattr(self.stream, name)


def _peer_pid(connection):
    function = ctypes.WinDLL("kernel32", use_last_error=True).GetNamedPipeClientProcessId
    function.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
    function.restype = wintypes.BOOL
    value = wintypes.ULONG()
    if not function(connection.fileno(), ctypes.byref(value)):
        raise OSError("could not observe the owned pipe peer process")
    return int(value.value)


def _job_membership(process, job):
    handle = getattr(job, "handle", None)
    if not handle:
        return {"scheduler_job_handle": 0, "scheduler_job_member": False, "job_membership_query_ok": False}
    function = ctypes.WinDLL("kernel32", use_last_error=True).IsProcessInJob
    function.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    function.restype = wintypes.BOOL
    member = wintypes.BOOL()
    success = bool(function(int(process._handle), handle, ctypes.byref(member)))
    return {
        "scheduler_job_handle": int(handle),
        "scheduler_job_member": bool(member.value),
        "job_membership_query_ok": success,
    }


@contextmanager
def _observations(scheduler_module, ipc, secret_values, context):
    original_spawn, original_auth = scheduler_module.spawn_worker, ipc.authenticate_server
    processes, frames, authentications = [], [], []
    lock = threading.Lock()

    def authenticate(connection, key, **kwargs):
        result = original_auth(connection, key, **kwargs)
        # Authentication raises on failure and returns None on success. Capture
        # only subsequent closed JSON, never the HMAC challenges or responses.
        manager = context["manager"]
        with manager._lock:
            channels = [channel for channel in manager._channels.values() if channel.connection is connection]
        if len(channels) != 1:
            raise AssertionError("the authenticated connection lost its exact attempt channel")
        channel = channels[0]
        with lock:
            connection_id = len(authentications) + 1
            authentications.append(
                {
                    "connection": connection_id,
                    "authenticated": True,
                    "key_bytes": len(key),
                    "peer_pid": _peer_pid(connection),
                    "channel_id": channel.id,
                    "expected_task_id": channel.offer.selection.spec_id,
                    "expected_grant_id": channel.offer.selection.grant_id,
                    "key_matches_attempt": secrets.compare_digest(key, bytes.fromhex(channel.nonce)),
                    "spec_fingerprint_sha256": hashlib.sha256(channel.spec_fingerprint.encode("utf-8")).hexdigest(),
                }
            )
        original_send, original_receive = connection.send_bytes, connection.recv_bytes

        def record(direction, raw):
            value = bytes(raw)
            if not 0 < len(value) <= ipc.MAX_MESSAGE_BYTES:
                raise AssertionError("observed JSON frame exceeded the production bound")
            text = value.decode("utf-8")
            if _secret_in(json.loads(text), secret_values):
                raise AssertionError("a private capability entered a JSON protocol frame")
            with lock:
                if len(frames) >= 128:
                    raise AssertionError("too many connection protocol frames")
                frames.append(
                    {
                        "ordinal": len(frames),
                        "connection": connection_id,
                        "direction": direction,
                        "at_monotonic": time.monotonic(),
                        "raw_utf8": text,
                    }
                )

        def send(raw, *args, **kwargs):
            result = original_send(raw, *args, **kwargs)
            record("manager_to_worker", raw)
            return result

        def receive(*args, **kwargs):
            raw = original_receive(*args, **kwargs)
            record("worker_to_manager", raw)
            return raw

        connection.send_bytes, connection.recv_bytes = send, receive
        return result

    def spawned(*args, **kwargs):
        process = original_spawn(*args, **kwargs)
        environment = kwargs.get("worker_env") or {}
        secret_values.extend(str(environment[key]) for key in (ipc.PIPE_ENV, ipc.NONCE_ENV) if environment.get(key))
        input_tap, output_tap = _PipeTap(process.stdin), _PipeTap(process.stdout)
        process.stdin, process.stdout = input_tap, output_tap
        processes.append(
            {
                "process": process,
                "input": input_tap,
                "output": output_tap,
                "pid": process.pid,
                "command": list(process.args),
                "original_handle": int(process._handle),
                "environment_keys": sorted(environment),
                "stderr_merged": process.stderr is None,
                **_job_membership(process, args[0] if args else kwargs.get("job")),
            }
        )
        return process

    scheduler_module.spawn_worker, ipc.authenticate_server = spawned, authenticate
    try:
        yield processes, frames, authentications
    finally:
        scheduler_module.spawn_worker, ipc.authenticate_server = original_spawn, original_auth


def _job_active(scheduler):
    class Accounting(ctypes.Structure):
        _fields_ = [(key, ctypes.c_int64) for key in ("user", "kernel", "period_user", "period_kernel")] + [
            (key, wintypes.DWORD) for key in ("faults", "total", "active", "terminated")
        ]

    function = ctypes.WinDLL("kernel32", use_last_error=True).QueryInformationJobObject
    function.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    function.restype = wintypes.BOOL
    value = Accounting()
    if not scheduler._job.handle or not function(
        scheduler._job.handle, 1, ctypes.byref(value), ctypes.sizeof(value), None
    ):
        raise AssertionError("the real Scheduler Job could not be queried")
    return int(value.active)


def _workers_finished(scheduler):
    with scheduler._lock:
        threads = [thread for values in scheduler._task_threads.values() for thread in values]
        threads += list(scheduler._worker_threads.values())
    return not any(getattr(thread, "is_alive", lambda: False)() for thread in threads)


def _runtime(variant):
    from cozone import __version__

    return {
        "variant": variant,
        "frozen": bool(getattr(sys, "frozen", False)),
        "executable": sys.executable,
        "product_version": __version__,
        "stdin_type": type(sys.stdin).__name__,
        "stdout_type": type(sys.stdout).__name__,
    }


def _lite(sandbox, work, app, pump, until, runtime):
    from ..gui.collection_connection_browser import BrowserConnectionWidget
    from ..gui.collection_connection_dialog import CollectionConnectionManager
    from .collection_connection import connection_presets
    import shiboken6

    imports = []
    for name in ("PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets"):
        try:
            importlib.import_module(name)
        except (ImportError, ModuleNotFoundError) as error:
            imports.append({"module": name, "imported": False, "error_type": type(error).__name__})
        else:
            raise AssertionError("lite unexpectedly contains the browser module")
    manager = CollectionConnectionManager()
    selections = []
    manager.selection_ready.connect(selections.append)
    request = manager.open_source(kind="ebooks")
    dialog = manager._dialogs[request]
    manager._open_preset(dialog, connection_presets("ebooks")[0].id)
    snapshots = [
        {
            "available": widget.available,
            "page_none": widget._page is None,
            "profile_none": widget._profile is None,
            "view_none": widget._view is None,
            "closed": widget._closed,
            "active_jobs": list(widget.active_job_ids),
        }
        for widget in dialog.findChildren(BrowserConnectionWidget)
    ]
    status = dialog.status.text()
    manager.close()
    until(lambda: manager.physical_active_count == 0)
    close_outcome = manager.close_outcome
    retained = list(manager.retained_stages)
    manager.deleteLater()
    until(lambda: not shiboken6.isValid(manager))
    expected = {
        "mode": "lite_unsupported",
        "webengine_missing": True,
        "real_manager_fallback": True,
        "profile_not_created": True,
        "selection_events": 0,
        "stage_files": 0,
        "closed": True,
    }
    actual = {
        "mode": "lite_unsupported",
        "webengine_missing": len(imports) == 2,
        "real_manager_fallback": bool(snapshots) and "请使用完整版" in status,
        "profile_not_created": bool(snapshots)
        and all(
            not row["available"]
            and row["page_none"]
            and row["profile_none"]
            and row["view_none"]
            and row["closed"]
            and not row["active_jobs"]
            for row in snapshots
        ),
        "selection_events": len(selections),
        "stage_files": len(list(sandbox.rglob(".og-connection-*"))),
        "closed": close_outcome == "closed" and not retained,
    }
    if actual != expected:
        raise AssertionError("lite connection fallback did not match its real capabilities")
    return (
        expected,
        actual,
        {
            "schema": SCHEMA,
            "runtime": runtime,
            "work_directory": str(work),
            "webengine_imports": imports,
            "widget_snapshots": snapshots,
            "fallback_status": status,
            "manager_close_outcome": close_outcome,
            "retained_stages": retained,
            "scope": "Real manager and QWidget fallback; no WebEngine profile, HTTP server or worker was created.",
        },
    )


def run_connection_case(sandbox):
    """One private synthetic account flow; lite executes the real refusal path."""
    from . import media_transport
    from .resource_selfcheck_worker import _variant

    sandbox = Path(sandbox)
    with media_transport._fixture_loopback_scope(sandbox):
        pass  # Ownership/marker/six-profile validation precedes settings and Qt.
    work = sandbox / "connection-session-fixture"
    work.mkdir()
    variant = _variant()
    runtime = _runtime(variant)
    from PySide6.QtCore import QCoreApplication, QEvent, Qt

    if QCoreApplication.instance() is not None:
        raise AssertionError("connection selfcheck requires its own fresh Qt process")
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    if variant != "lite":
        from PySide6 import QtWebEngineWidgets  # noqa: F401
    from PySide6.QtWidgets import QApplication

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)

    def pump():
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def until(condition, seconds=15):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            pump()
            if condition():
                return
            time.sleep(0.005)
        raise AssertionError("owned connection workflow condition timed out")

    if variant == "lite":
        return _lite(sandbox, work, app, pump, until, runtime)
    from . import collection_connection_ipc as ipc, scheduler as scheduler_module
    from .collection_connection import ConnectionPreset, connection_output_path
    from .ebook_validation import validate_ebook_file
    from .models import TaskOptions
    from .task_state import DONE, FAILED, CANCELED
    from ..gui.collection_connection_browser import BrowserConnectionWidget
    from ..gui.collection_connection_dialog import CollectionConnectionManager
    import shiboken6

    payload = _pdf()
    fixture = work / "owned-auth-fixture.pdf"
    fixture.write_bytes(payload)
    cookie, token = secrets.token_hex(24), secrets.token_hex(24)
    secret_values = [cookie, token]
    requests, destruction, browser_reports, bindings, native_requests = [], [], [], [], []
    server = server_thread = manager = scheduler = None
    process_rows, frames, authentications = [], [], []
    selections, task_changes, declined, saved = [], [], {}, {}
    initial_threads = set(threading.enumerate())
    stopped = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def authenticated(self):
            values = SimpleCookie()
            try:
                values.load(self.headers.get("Cookie", ""))
            except Exception:
                return False
            return "og_fixture_session" in values and secrets.compare_digest(values["og_fixture_session"].value, cookie)

        def send(self, body, mime, status=200, headers=()):
            if len(requests) >= 64:
                raise AssertionError("owned HTTP fixture exceeded its request budget")
            requests.append(
                {
                    "ordinal": len(requests),
                    "method": self.command,
                    "path": urlsplit(self.path).path,
                    "status": status,
                    "cookie_present": self.authenticated(),
                    "bytes": len(body),
                }
            )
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
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 <= size <= 1024:
                self.send(b"too large", "text/plain", 413)
                return
            form = parse_qs(self.rfile.read(size).decode("ascii"))
            if urlsplit(self.path).path == "/login" and form.get("synthetic") == ["owned"]:
                self.send(
                    b"",
                    "text/html",
                    303,
                    (
                        ("Set-Cookie", "og_fixture_session=" + cookie + "; Path=/; HttpOnly; SameSite=Lax"),
                        ("Location", "/catalog.html"),
                    ),
                )
            else:
                self.send(b"invalid", "text/plain", 400)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/login.html":
                self.send(
                    b'<!doctype html><title>Owned login</title><form method="post" action="/login">'
                    b'<input name="synthetic"><button>Connect</button></form>',
                    "text/html",
                )
            elif path == "/catalog.html":
                body = (
                    '<!doctype html><title>Owned fixture book</title><a id="download" href="/private.pdf?proof='
                    + token
                    + '" download="owned.pdf">Owned PDF</a>'
                ).encode()
                self.send(
                    body if self.authenticated() else b"<html>login required</html>",
                    "text/html",
                    200 if self.authenticated() else 401,
                )
            elif path == "/private.pdf":
                allowed = self.authenticated() and parse_qs(urlsplit(self.path).query).get("proof") == [token]
                self.send(
                    payload if allowed else b"<html>login required</html>",
                    "application/pdf" if allowed else "text/html",
                    200 if allowed else 401,
                    (("Content-Disposition", 'attachment; filename="owned.pdf"'),) if allowed else (),
                )
            else:
                self.send(b"not found", "text/plain", 404)

    try:
        observer_context = {}
        with _observations(scheduler_module, ipc, secret_values, observer_context) as observed:
            process_rows, frames, authentications = observed
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            server_thread = threading.Thread(target=server.serve_forever, name="owned-connection-http", daemon=False)
            server_thread.start()
            origin = "http://127.0.0.1:" + str(server.server_port)
            preset = ConnectionPreset(
                "owned-books",
                "Owned synthetic account",
                "ebooks",
                "Owned local HTTP fixture",
                "owned_books",
                origin + "/login.html",
                origin + "/login.html",
                True,
                False,
            )
            manager = CollectionConnectionManager(
                _preset_provider=lambda kind: (preset,) if kind == "ebooks" else (),
                browser_factory=lambda value, parent=None: BrowserConnectionWidget(value, parent, test_origin=origin),
            )
            observer_context["manager"] = manager
            manager.selection_ready.connect(selections.append)
            request_id = manager.open_source(kind="ebooks", provider_id=preset.id)
            until(lambda: bool(manager._sessions))
            session = next(iter(manager._sessions.values()))
            browser = session.browser
            until(lambda: browser._page is not None)
            profile, page = browser._profile, browser._page
            profile.destroyed.connect(lambda: destruction.append("profile"))
            page.destroyed.connect(lambda: destruction.append("page"))
            browser.transfer_finished.connect(
                lambda job_id, value: browser_reports.append(dict(value, observed_job_id=job_id))
            )
            private_profile = {
                "off_the_record": profile.isOffTheRecord(),
                "storage_name": profile.storageName(),
                "browser_profile_is_original": browser._profile is profile,
            }
            profile.downloadRequested.connect(
                lambda request: native_requests.append(
                    {
                        "source_page": request.page() is page,
                        "profile_is_original": request.page().profile() is profile,
                        "state": request.state().name,
                    }
                )
            )

            def dom(expression):
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    answer = []
                    page.runJavaScript(expression, answer.append)
                    until(lambda answer=answer: bool(answer), 2)
                    if answer[0] is True:
                        return
                    pump()
                    time.sleep(0.01)
                raise AssertionError("owned browser document was not ready")

            until(lambda: page.url().path() == "/login.html")
            dom("document.readyState==='complete' && Boolean(document.querySelector('form input'))")
            page.runJavaScript("fetch('/private.pdf').catch(()=>{})")
            until(lambda: any(row["path"] == "/private.pdf" and row["status"] == 401 for row in requests))
            page.runJavaScript("document.querySelector('input').value='owned';document.forms[0].requestSubmit()")
            until(lambda: page.url().path() == "/catalog.html")
            dom("document.readyState==='complete' && Boolean(document.getElementById('download'))")
            dialog = manager._dialogs[request_id]
            options = TaskOptions(
                images=False, videos=False, audios=False, documents=True, min_free_mb=0, speed_limit_kb=0, max_file_mb=2
            )
            output = work / "output"
            scheduler = scheduler_module.Scheduler(
                lambda: (1, {"sites": 1}),
                lambda state: task_changes.append({"status": state.status, "ok": state.ok, "total": state.total}),
                auto_retry=lambda: 0,
            )
            scheduler.connection_worker_environment = manager.worker_environment
            manager.owner_guard_factory = scheduler.capture_connection_owner_guard

            def offer_next():
                wanted = len(selections) + 1
                page.runJavaScript("document.getElementById('download').click()")
                until(lambda: dialog.offer_button.isEnabled() and bool(dialog._links))
                dialog.offer_button.click()
                until(lambda: len(selections) == wanted)
                return selections[-1]

            first = offer_next()
            manager.discard_selection(first)
            declined = {
                "selection_current": manager.is_selection_current(first),
                "tasks": len(scheduler.tasks),
                "spawns": len(process_rows),
                "active_native_jobs": len(browser.active_job_ids),
                "channels": len(manager._channels),
                "output_exists": output.exists(),
            }
            selection = offer_next()
            preview = manager.preview_spec(selection, str(output), options=options)
            try:
                manager.create_spec(selection, str(output), selected=False, options=options)
            except Exception as error:
                from .errors import UnsupportedError

                if not isinstance(error, UnsupportedError):
                    raise
                selection_required = True
            else:
                selection_required = False
            spec = manager.create_spec(selection, str(output), selected=True, options=options)
            if spec.to_dict() != preview.to_dict():
                raise AssertionError("confirmed spec differs from its preview")
            admission = scheduler.admit(spec)
            manager.admission_result(spec, admission.created)
            if not admission.created or admission.task_id != spec.id:
                raise AssertionError("the real Scheduler did not admit the confirmed selection")
            until(lambda: scheduler.tasks[spec.id].status in (DONE, FAILED, CANCELED), 45)
            state = scheduler.tasks[spec.id]
            if state.status != DONE:
                raise AssertionError("the real browser-session worker did not save its PDF")
            until(lambda: _workers_finished(scheduler))
            until(lambda: bool(browser_reports))
            target = connection_output_path(spec)
            structure = validate_ebook_file(target, "pdf")
            saved = {
                "fixture": _pin(fixture),
                "output": _pin(target),
                "structure": structure,
                "task_spec": spec.to_dict(),
                "task_result": {"status": state.status, "ok": state.ok, "total": state.total},
                "worker_run": {
                    key: state._control_run_record[key] for key in ("completed", "exited", "finished", "code")
                },
            }
            private_profile["retained_through_native_download"] = browser._profile is profile
            for row in frames:
                message = json.loads(row["raw_utf8"])
                if message["t"] == "hello":
                    bindings.append(
                        {
                            "task_id": spec.id,
                            "grant_id": selection.grant_id,
                            "hello_task_matches": message["task_id"] == spec.id,
                            "hello_grant_matches": message["grant_id"] == selection.grant_id,
                            "stage": message["stage"],
                            "connection": row["connection"],
                            "channel_id": next(
                                auth["channel_id"]
                                for auth in authentications
                                if auth["connection"] == row["connection"]
                            ),
                        }
                    )
            saved["spec_metadata"] = _write_json(work / "task-spec.json", spec.to_dict(), secret_values)
            saved["state_metadata"] = _write_json(work / "task-state.json", state.to_dict(), secret_values)
            until(lambda: not manager._jobs and not manager._channels)
            channel_ids = {row["observed_job_id"] for row in browser_reports}
            for binding in bindings:
                binding["native_browser_ids"] = sorted(channel_ids)
                binding["native_browser_id_matches_channel"] = channel_ids == {binding["channel_id"]}
            manager.close()
            until(lambda: manager.physical_active_count == 0 and manager.close_outcome == "closed")
            scheduler.shutdown()
            until(lambda: _workers_finished(scheduler) and _job_active(scheduler) == 0)
            until(lambda: "profile" in destruction)
            close_outcome = manager.close_outcome
            retained = list(manager.retained_stages)
            manager.deleteLater()
            until(lambda: not shiboken6.isValid(manager))
    finally:
        cleanup_errors = []
        try:
            if manager is not None and shiboken6.isValid(manager):
                manager.close()
                until(lambda: manager.physical_active_count == 0, 8)
        except Exception as error:
            cleanup_errors.append("manager:" + type(error).__name__)
        try:
            if scheduler is not None:
                scheduler.shutdown()
                until(lambda: _workers_finished(scheduler) and _job_active(scheduler) == 0, 8)
        except Exception as error:
            cleanup_errors.append("scheduler:" + type(error).__name__)
        for row in process_rows:
            process = row["process"]
            try:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
            except Exception as error:
                cleanup_errors.append("worker:" + type(error).__name__)
            finally:
                for name in ("stdin", "stdout", "stderr"):
                    try:
                        stream = getattr(process, name)
                        if stream is not None:
                            stream.close()
                    except Exception as error:
                        cleanup_errors.append("pipe:" + type(error).__name__)
                try:
                    process._handle.Close()
                except Exception as error:
                    cleanup_errors.append("handle:" + type(error).__name__)
        try:
            if server is not None:
                stopped.set()
                if server_thread is not None and server_thread.is_alive():
                    server.shutdown()
        except Exception as error:
            cleanup_errors.append("server:" + type(error).__name__)
        finally:
            if server is not None:
                server.server_close()
            if server_thread is not None:
                server_thread.join(5)
            pump()
        _write_json(work / "http-requests.json", requests, secret_values)
        _write_json(work / "protocol-frames.json", frames, secret_values)
        if cleanup_errors:
            raise AssertionError("owned cleanup incomplete: " + ",".join(cleanup_errors))
    processes = []
    for number, row in enumerate(process_rows):
        process = row["process"]
        pins = {}
        for name, raw in (("stdin", row["input"].raw), ("stdout", row["output"].raw), ("stderr", b"")):
            text = bytes(raw).decode("utf-8", "strict")
            if _secret_in(text, secret_values):
                raise AssertionError("a fixture secret entered original worker stdio")
            path = work / ("worker-" + str(number) + "-" + name + ".raw")
            path.write_bytes(raw)
            pins[name] = _pin(path)
        processes.append(
            {
                "pid": row["pid"],
                "command": row["command"],
                "original_handle": row["original_handle"],
                "returncode": process.returncode,
                "reaped": process.returncode is not None,
                "handle_closed": process._handle.closed,
                "environment_keys": row["environment_keys"],
                "pipes": {
                    name: {
                        "present": getattr(process, name) is not None,
                        "closed": getattr(process, name) is None or getattr(process, name).closed,
                    }
                    for name in ("stdin", "stdout", "stderr")
                },
                "stderr_merged": row["stderr_merged"],
                "scheduler_job_handle": row["scheduler_job_handle"],
                "scheduler_job_member": row["scheduler_job_member"],
                "job_membership_query_ok": row["job_membership_query_ok"],
                "stdio": pins,
                "cleanup_owner": "Case retained the original Popen; cleanup followed Scheduler thread exit.",
            }
        )
    messages = [json.loads(row["raw_utf8"]) for row in frames]
    types = [message["t"] for message in messages]
    frozen = runtime["frozen"]
    expected_command = [sys.executable, "--worker"] if frozen else [sys.executable, "-m", "cozone", "--worker"]
    expected = {
        "mode": "full_native_download",
        "anonymous_status": 401,
        "login_post_status": 303,
        "private_profile": True,
        "decline_has_no_task_or_payload": True,
        "explicit_selection_required": True,
        "worker_count": 1,
        "worker_in_scheduler_job": True,
        "worker_command_matches_runtime": True,
        "authenticated_pipe": True,
        "ownership_handshake": True,
        "raw_pdf_matches": True,
        "structure": ".pdf",
        "saved_files": 1,
        "worker_reaped_closed": True,
        "scheduler_job_active": 0,
        "manager_closed": True,
        "page_before_profile": True,
        "server_stopped": True,
        "stages_remaining": 0,
        "owned_non_daemon_threads_remaining": 0,
        "secrets_absent": True,
    }
    actual = {
        "mode": "full_native_download",
        "anonymous_status": next(
            row["status"] for row in requests if row["path"] == "/private.pdf" and not row["cookie_present"]
        ),
        "login_post_status": next(row["status"] for row in requests if row["method"] == "POST"),
        "private_profile": private_profile["off_the_record"]
        and private_profile["storage_name"] == ""
        and private_profile["browser_profile_is_original"]
        and private_profile["retained_through_native_download"]
        and bool(native_requests)
        and all(row["profile_is_original"] for row in native_requests)
        and any(not row["source_page"] for row in native_requests),
        "decline_has_no_task_or_payload": declined
        == {
            "selection_current": False,
            "tasks": 0,
            "spawns": 0,
            "active_native_jobs": 0,
            "channels": 0,
            "output_exists": False,
        },
        "explicit_selection_required": selection_required,
        "worker_count": len(processes),
        "worker_in_scheduler_job": bool(processes)
        and all(
            row["scheduler_job_handle"] > 0 and row["job_membership_query_ok"] and row["scheduler_job_member"]
            for row in processes
        ),
        "worker_command_matches_runtime": bool(processes)
        and all(row["command"] == expected_command for row in processes),
        "authenticated_pipe": len(authentications) == 1
        and authentications[0]["authenticated"]
        and authentications[0]["key_bytes"] == 32
        and authentications[0]["peer_pid"] > 0
        and authentications[0]["key_matches_attempt"]
        and (not frozen or authentications[0]["peer_pid"] == processes[0]["pid"]),
        "ownership_handshake": all(
            name in types for name in ("hello", "ready", "completed", "claim", "claimed", "release")
        )
        and types.index("completed") < types.index("claim") < types.index("claimed") < types.index("release")
        and next(message["published"] for message in messages if message["t"] == "release") is True
        and bool(bindings)
        and all(
            row["hello_task_matches"] and row["hello_grant_matches"] and row["native_browser_id_matches_channel"]
            for row in bindings
        ),
        "raw_pdf_matches": saved["fixture"]["sha256"] == saved["output"]["sha256"]
        and saved["fixture"]["bytes"] == saved["output"]["bytes"],
        "structure": saved["structure"],
        "saved_files": len(list(output.rglob("*.pdf"))),
        "worker_reaped_closed": bool(processes)
        and all(
            row["reaped"]
            and row["returncode"] == 0
            and row["handle_closed"]
            and all(pipe["closed"] for pipe in row["pipes"].values())
            for row in processes
        ),
        "scheduler_job_active": _job_active(scheduler),
        "manager_closed": close_outcome == "closed" and not retained,
        "page_before_profile": "page" in destruction and destruction.index("page") < destruction.index("profile"),
        "server_stopped": not server_thread.is_alive(),
        "stages_remaining": len(list(output.rglob(".og-connection-*"))),
        "owned_non_daemon_threads_remaining": sum(
            thread not in initial_threads
            and thread.is_alive()
            and not thread.daemon
            and thread is not threading.current_thread()
            for thread in threading.enumerate()
        ),
    }
    observations = {
        "schema": SCHEMA,
        "runtime": runtime,
        "work_directory": str(work),
        "origin": origin,
        "requests": requests,
        "profile": private_profile,
        "declined": declined,
        "saved": saved,
        "processes": processes,
        "frames": frames,
        "authentications": authentications,
        "bindings": bindings,
        "native_terminal": [{key: value for key, value in row.items() if key != "url"} for row in browser_reports],
        "native_requests": native_requests,
        "destruction_order": destruction,
        "manager_close_outcome": close_outcome,
        "retained_stages": retained,
        "task_changes": task_changes,
        "scheduler_job_active_final": _job_active(scheduler),
        "scheduler_workers_finished": _workers_finished(scheduler),
        "server_thread_stopped": not server_thread.is_alive(),
        "new_non_daemon_threads": [
            thread.name
            for thread in threading.enumerate()
            if thread not in initial_threads
            and thread.is_alive()
            and not thread.daemon
            and thread is not threading.current_thread()
        ],
        "cookie_attributes": ["HttpOnly", "SameSite=Lax", "Path=/"],
        "cookie_evidence_scope": "Server set these attributes; same private profile authenticated. HTTP fixture only.",
        "authentication_scope": "Production mutual HMAC completed. Peer PID is observed, not authentication.",
        "scope": "Synthetic login, real manager confirmation and native download/worker/pipe/publisher.",
    }
    actual["secrets_absent"] = not _secret_in(observations, secret_values)
    _write_json(work / "case-result.json", {"expected": expected, "actual": actual}, secret_values)
    _write_json(work / "connection-observations.json", observations, secret_values)
    if actual != expected:
        raise AssertionError("actual connection workflow did not match its acceptance contract: " + json.dumps(actual))
    return expected, actual, observations


__all__ = ["run_connection_case"]
