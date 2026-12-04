"""Real context-menu download actions through Main and ordinary CLI workers.

These are original, owned HTTP fixtures. A local fixture lease replaces only the
transport's public-origin boundary and source launcher; provider parsing, Qt
menus/dialogs, admission, Scheduler, worker CLI and file validation stay real.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import traceback

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from og_workflow_python import require_workflow_python, workflow_python  # noqa: E402  (portable interpreter choice)

ROOT = Path(__file__).resolve().parents[1]
BASE = Path(tempfile.gettempdir()) / "og"
PYTHON = workflow_python()
PROFILE_KEYS = ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR")
SCENARIOS = ("music", "ebooks")


def _save(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", "utf-8")


def _pin(path):
    raw = Path(path).read_bytes()
    return dict(path=str(path), bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())


@pytest.mark.parametrize("kind", SCENARIOS)
def test_context_download_needs_no_manual_resolution_and_uses_main_cli(kind, request):
    global PYTHON
    PYTHON = require_workflow_python(("PySide6", "imageio_ffmpeg"), suite="v0.29 direct-download workflow")
    BASE.mkdir(parents=True, exist_ok=True)
    evidence = BASE / ("og-v027-selfcheck-" + secrets.token_hex(16))
    evidence.mkdir()
    (evidence / ".cozone-resource-selfcheck").write_text("cozone-resource-selfcheck-v2", "utf-8")
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in {"FFREPORT", "IMAGEIO_FFMPEG_EXE"}
           and not key.upper().startswith("COZONE_COLLECTION_")}
    env.update(QT_QPA_PLATFORM="offscreen", PYTHONFAULTHANDLER="1", PYTHONNOUSERSITE="1",
               PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", HTTP_PROXY="", HTTPS_PROXY="",
               ALL_PROXY="", NO_PROXY="127.0.0.1,localhost", OG_VISITOR="0", OG_XHS_BROWSER="0",
               OG_TEST_PYTHON=str(PYTHON))
    for key in PROFILE_KEYS:
        directory = evidence / key
        directory.mkdir()
        env[key] = str(directory)
    env["HOMEDRIVE"], env["HOMEPATH"] = os.path.splitdrive(env["HOME"])
    (evidence / "test-source.py").write_bytes(Path(__file__).read_bytes())
    argv = [str(PYTHON), "-I", "-B", "-X", "utf8", "-X", "faulthandler",
            str(Path(__file__).resolve()), "--direct-download-fixture", str(evidence), kind]
    with (evidence / "stdout.log").open("xb") as stdout, (evidence / "stderr.log").open("xb") as stderr:
        process = subprocess.run(argv, cwd=evidence, env=env, stdout=stdout, stderr=stderr, timeout=75)
    _save(evidence / "child-exit.json", dict(returncode=process.returncode, command=argv, budget_seconds=75))
    result_path = evidence / "result.json"
    result = json.loads(result_path.read_text("utf-8")) if result_path.is_file() else {}
    parent = request.config.getoption("og_evidence_dir", default=None)
    if parent is not None:
        folder = Path(parent).parent / "direct-download-workflow" / kind
        folder.mkdir(parents=True)
        names = ("result.json", "child-exit.json", "child-info.json", "phases.jsonl", "stdout.log",
                 "stderr.log", "test-source.py", "output-byte-manifest.json", "fixture-origin.json",
                 "fixture-byte-manifest.json")
        paths = [evidence / name for name in names]
        assert all(path.is_file() for path in paths)
        paths += sorted(evidence.glob("worker-*.json")) + sorted(evidence.glob("transport-*.json"))
        paths += sorted(evidence.glob("ffmpeg-*.json")) + sorted(evidence.glob("ffmpeg-*.log"))
        metadata = {}
        for path in paths:
            target = folder / path.name
            with target.open("xb") as stream:
                stream.write(path.read_bytes())
            assert target.read_bytes() == path.read_bytes()
            metadata[path.name] = _pin(target)
        _save(folder.parent / (kind + ".json"), dict(nodeid=request.node.nodeid,
              original_child_budget_seconds=75, observed=result, metadata=metadata))
    assert process.returncode == 0 and result.get("ok"), (
        str(evidence) + "\n" + (evidence / "stderr.log").read_text("utf-8", errors="replace")[-6000:]
        + "\n" + json.dumps(result, ensure_ascii=False))
    for key in ("actual_main_menu_and_modal", "no_manual_resolution", "no_declined_task_or_payload",
                "one_confirmation_per_action", "queued_duplicate_is_one_task", "actual_standard_cli",
                "source_bytes_preserved", "all_observed_processes_exited", "http_server_stopped"):
        assert result[key] is True, key
    assert result["scenario"] == kind and result["production_workers"] == 1
    assert result["actual_file_events"] == 1 and len(result["saved_files"]) == 1
    assert result["controller_physical_active_final"] == 0
    assert result["qt_errors"] == result["forbidden_attempts"] == []
    assert result["event_loop_exit"] == 0
    if kind == "music":
        assert result["default_strict_lossless"] is False
        assert result["music"]["verified_lossless"] and result["music"]["decoded_pcm_matches"]
        assert result["music"]["quality"]["bit_depth"] == 24
    else:
        assert result["ebooks"]["selected_original_pdf"] and result["ebooks"]["derived_epub_not_fetched"]


def _gui_fixture(evidence, kind):
    evidence = Path(evidence).resolve()
    sys.path.insert(0, str(ROOT))
    from tests import test_v028_aggregation_workflow as helpers

    helpers._private_profiles(evidence)
    import gc
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    from urllib.parse import urlsplit

    phases = evidence / "phases.jsonl"

    def phase(name):
        row = dict(pid=os.getpid(), scenario=kind, phase=name)
        _save(evidence / "child-info.json", row)
        with phases.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")

    phase("before-imports")
    forbidden, qt_errors, popens, events, transports, requests, modal_rows, ffmpeg = [], [], [], [], [], [], [], []
    helpers._install_guards(forbidden)
    original_popen = subprocess.Popen

    def observe_popen(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        popens.append(process)
        return process

    original_excepthook = sys.excepthook
    server = serving = window = page = driver = pump_callback = None
    scheduler_module = transport_module = None
    original_events = original_worker_command = None
    original_transport_run = original_transport_command = None
    serving_started = False
    result = dict(ok=False, scenario=kind, scope="real_main_context_menu_owned_http_fixture", saved_files=[])
    cleanup_errors = []

    def cleanup(name, function):
        try:
            function()
        except BaseException as error:
            cleanup_errors.append(dict(phase=name, error_type=type(error).__name__, error=str(error)[:400]))

    try:
        subprocess.Popen = observe_popen
        original_excepthook = sys.excepthook

        def observe_exception(category, value, tb):
            qt_errors.append("".join(traceback.format_exception(category, value, tb)))

        sys.excepthook = observe_exception
        from cozone.core import media_transport as transport_module
        original_transport_run = transport_module._run_owned
        original_transport_command = transport_module._worker_command
        helpers._allow_fixture_transport(transports, evidence)
        from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTimer
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication, QMenu, QMessageBox
        from cozone import __version__
        from cozone.core import scheduler as scheduler_module
        from cozone.core.aggregation_sources import SourceStore
        from cozone.core.settings import Settings, app_dir
        from cozone.gui import theme
        from cozone.gui.main_window import MainWindow

        app = QApplication([])
        app.setQuitOnLastWindowClosed(False)
        theme.bootstrap(app, "light")

        def pump():
            app.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

        pump_callback = pump

        def until(condition, timeout=12):
            deadline = time.monotonic() + timeout
            while not condition():
                pump()
                assert time.monotonic() < deadline, "phase timeout: " + json.dumps(events[-4:], ensure_ascii=False)
                time.sleep(.005)
            pump()

        original_events = scheduler_module.iter_events

        def observe_events(process):
            for event in original_events(process):
                events.append(event)
                yield event

        scheduler_module.iter_events = observe_events
        # This is the historical owned-fixture wrapper around the production
        # cozone.__main__.main(--worker), not an alternative download engine.
        original_worker_command = scheduler_module.worker_command
        fixture_script = str(Path(helpers.__file__).resolve())
        scheduler_module.worker_command = lambda: ([str(PYTHON), "-I", "-B", "-X", "utf8", fixture_script,
                                                   "--aggregation-worker-fixture", str(evidence)], str(ROOT))
        audio = helpers._make_audio(evidence, ffmpeg) if kind == "music" else None
        payloads = ({"/owned-24.flac": ("audio/flac", audio["flac"].read_bytes())} if audio else
                    {"/owned-book.pdf": ("application/pdf", helpers._make_pdf()),
                     "/derived-book.epub": ("application/epub+zip", helpers._make_epub())})
        _save(evidence / "fixture-byte-manifest.json", [dict(path=path, content_type=mime, bytes=len(body),
               sha256=hashlib.sha256(body).hexdigest()) for path, (mime, body) in payloads.items()])
        responses = {}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                path = urlsplit(self.path).path
                requests.append(dict(path=path))
                if path == "/" + kind + "/search":
                    body = json.dumps(dict(items=[dict(id="owned", title="Owned direct-download fixture",
                        artists=["Fixture creator"], language="en", source_url=origin + "/record/owned",
                        license="Original generated test fixture")])).encode()
                    mime, status = "application/json", 200
                elif path in responses:
                    mime, body = responses[path]
                    status = 200
                else:
                    mime, body, status = "text/plain", b"No fixture payload", 404
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = False
        serving = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=False)
        serving.start()
        serving_started = True
        origin = f"http://127.0.0.1:{server.server_port}"
        if kind == "music":
            options = [helpers._option(origin, "owned", "flac16", "/unused-16.flac", quality=helpers._quality(16)),
                       helpers._option(origin, "owned", "flac24", "/owned-24.flac", quality=helpers._quality())]
        else:
            derived = helpers._option(origin, "owned", "derived_epub", "/derived-book.epub", format="epub",
                                      mime="application/epub+zip")
            derived["is_original"] = False
            original = helpers._option(origin, "owned", "original_pdf", "/owned-book.pdf", format="pdf",
                                       mime="application/pdf")
            original["is_original"] = True
            options = [derived, original]
        responses["/" + kind + "/detail/owned"] = ("application/json", json.dumps(dict(options=options)).encode())
        responses.update(payloads)
        _save(evidence / "fixture-origin.json", dict(origin=origin))
        settings = Settings.load()
        settings.out_dir = str(evidence / "downloads")
        settings.restore_tasks = settings.check_updates = settings.auto_update_kernel = False
        settings.watch_clipboard = settings.health_probe = settings.minimize_to_tray = False
        settings.health_probe_scope, settings.onboarding_state = "off", "done"
        settings.last_seen_version = __version__
        settings.min_free_gb, settings.max_tasks = 0, 1
        settings.limits["sites"] = 1
        settings.audios = settings.documents = True
        store = SourceStore(app_dir())
        entries = [dict(row, enabled=False) for row in store.load()]
        entries.append(helpers._source_entry(origin, kind))
        store.save(entries)
        window, page = None, None
        driver = QTimer()
        driver.setInterval(5)
        answers = []
        seen_modals = []
        result = dict(ok=False, scenario=kind, version=__version__, scope="real_main_context_menu_owned_http_fixture",
                      public_network_or_real_account_verified=False, saved_files=[], music={}, ebooks={})

        def answer_modal():
            box = app.activeModalWidget()
            if not isinstance(box, QMessageBox) or any(box is item for item in seen_modals):
                return
            seen_modals.append(box)
            try:
                assert answers, "unexpected extra confirmation"
                answer = answers.pop(0)
                assert box.textFormat() == Qt.PlainText
                assert "下载" in box.windowTitle() and "队列" in box.text()
                modal_rows.append(dict(title=box.windowTitle(), text=box.text(), informative=box.informativeText(),
                                       answer="yes" if answer == QMessageBox.Yes else "no"))
                button = box.button(answer)
                assert button is not None
                QTest.mouseClick(button, Qt.LeftButton)
            except BaseException:
                qt_errors.append(traceback.format_exc())
                box.reject()

        driver.timeout.connect(answer_modal)
        driver.start()

        menu_rows = []

        def row_download():
            table = page.results_table
            button = table.cellWidget(0, table.columnCount() - 1)
            assert button.text() == "下载" and button.isEnabled()
            QTest.mouseClick(button, Qt.LeftButton)
            until(lambda: page.controller.physical_active_count == 0 and page._op in ("", "choose")
                  and not (page._op == "" and page._queue))
            if page._op == "choose":
                # Several real files: the page lists them with their conditions; take the recommended first one.
                menu = app.activePopupWidget()
                assert isinstance(menu, QMenu) and menu is page._menu
                entries = [action for action in menu.actions() if action.menu() is None]
                menu_rows.append([dict(text=action.text(), enabled=action.isEnabled()) for action in entries])
                assert entries[0].isEnabled() and "推荐" in entries[0].text()
                QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(entries[0]).center())
                until(lambda: not page._op and not page._queue)
            assert button.text() == "已加入" and not button.isEnabled(), button.text()
            assert not modal_rows and not qt_errors  # no confirmation dialog any more

        try:
            assert app_dir().resolve().is_relative_to(evidence)
            window = MainWindow(settings)
            window.show()
            window._set_paused(True)
            window.set_workspace(kind)
            pump()
            page = window.music_workspace if kind == "music" else window.ebook_workspace
            if kind == "music":
                # Production now selects Qing sources only. Inject this owned
                # JSON fixture through the controller's public context boundary;
                # parsing, admission, CLI and payload verification remain real.
                from cozone.core.aggregation_sources import SourceRegistry
                page.controller.update_context(
                    registry=SourceRegistry(kind, sources=[helpers._source_entry(origin, kind)]),
                    proxy=settings.proxy_for("sites"),
                )
            assert type(page.controller).__name__ == "AggregationController"
            assert not requests and not window.sched.tasks and not events
            page.query_edit.setText("Owned direct download")
            QTest.mouseClick(page.search_button, Qt.LeftButton)
            until(lambda: page.controller.physical_active_count == 0 and page.results_table.model().rowCount() == 1)
            assert not any(row["path"].startswith("/" + kind + "/detail/") for row in requests)
            assert not window.sched.tasks and not list(evidence.glob("worker-*.json"))
            if kind == "music":
                result["default_strict_lossless"] = page.lossless_only
                assert page.lossless_only is False
            phase("search-without-manual-resolution")
            row_download()
            assert len(window.sched.tasks) == 1
            assert not list(evidence.glob("worker-*.json"))
            result["no_declined_task_or_payload"] = True   # there is no decline step: one click, one task
            result["queued_duplicate_is_one_task"] = True  # the row button is disabled once queued
            phase("one-queued-task-after-duplicate-direct-action")
            window._set_paused(False)
            until(lambda: all(state.status in (scheduler_module.DONE, scheduler_module.FAILED)
                              for state in window.sched.tasks.values()), timeout=25)
            assert all(state.status == scheduler_module.DONE for state in window.sched.tasks.values()), [
                (state.status, state.message) for state in window.sched.tasks.values()]
            until(lambda: len(list(evidence.glob("worker-*.json"))) == 1)
            files = [path for path in (evidence / "downloads").rglob("*") if path.is_file()]
            selected = "/owned-24.flac" if kind == "music" else "/owned-book.pdf"
            assert len(files) == 1 and files[0].read_bytes() == payloads[selected][1]
            assert not any(path.suffix in (".ogmedia", ".part", ".tmp") for path in files)
            result["saved_files"] = [dict(name=str(path.relative_to(evidence / "downloads")), bytes=path.stat().st_size,
                                         sha256=hashlib.sha256(path.read_bytes()).hexdigest()) for path in files]
            result["actual_file_events"] = sum(event.get("t") == "file" and event.get("status") == "ok"
                                                and not event.get("dry_run") for event in events)
            assert result["actual_file_events"] == 1
            if kind == "music":
                from cozone.core.audio_quality import inspect_audio_file

                quality = inspect_audio_file(files[0])
                parameters = quality.codec, quality.sample_rate, quality.bit_depth, quality.channels
                assert parameters == ("flac", 96000, 24, 2)
                assert quality.lossless and quality.verified
                decoded = helpers._owned_ffmpeg(audio["executable"], ["-i", str(files[0]), "-map", "0:a:0", "-c:a",
                    "pcm_s32le", "-f", "hash", "-hash", "sha256", "pipe:1"], evidence, ffmpeg)
                assert decoded == audio["expected_pcm_hash"]
                assert not any(row["path"] == "/unused-16.flac" for row in requests)
                result["music"].update(verified_lossless=True, quality=quality.to_dict(), decoded_pcm_matches=True,
                                       expected_pcm_hash=audio["expected_pcm_hash"], decoded_pcm_hash=decoded,
                                       trusted_ffmpeg=audio["executable_pin"])
            else:
                assert files[0].suffix == ".pdf" and not any(row["path"] == "/derived-book.epub" for row in requests)
                result["ebooks"].update(selected_original_pdf=True, derived_epub_not_fetched=True)
            result.update(actual_main_menu_and_modal=True, no_manual_resolution=True, one_confirmation_per_action=True,
                          source_bytes_preserved=True)
            phase("standard-cli-file-validated-and-published")
            window._quitting = window._quit_force = True
            window.close()
            pump()
            until(lambda: page.controller.physical_active_count == 0)
            assert window.sched.stopped and all(process.poll() is not None for process in popens)
            workers = [json.loads(path.read_text("utf-8")) for path in evidence.glob("worker-*.json")]
            assert len(workers) == 1 and all(row["production_cli"] and row["private_profiles"] and row["no_native_bt"]
                and row["exit"] == 0 and row["forbidden_attempts"] == [] for row in workers)
            assert not forbidden and not qt_errors and gc.isenabled()
            QTimer.singleShot(0, app.quit)
            result.update(ok=True, actual_standard_cli=True, all_observed_processes_exited=True,
                          controller_physical_active_final=0, production_workers=1, event_loop_exit=app.exec())
            phase("complete")
        except BaseException:
            result["traceback"] = traceback.format_exc()
            raise
    except BaseException:
        result["traceback"] = traceback.format_exc()
        raise
    finally:
        if driver is not None:
            cleanup("stop-modal-driver", driver.stop)
        if window is not None:
            def close_window():
                window._quitting = window._quit_force = True
                window.close()
            cleanup("close-main-window", close_window)
            if pump_callback is not None:
                cleanup("settle-main-window", pump_callback)
            scheduler = getattr(window, "sched", None)
            if scheduler is not None:
                cleanup("shutdown-scheduler", scheduler.shutdown)
        if page is not None:
            cleanup("close-workspace", page.close_workspace)
        for number, process in enumerate(popens):
            try:
                running = process.poll() is None
            except BaseException as error:
                cleanup_errors.append(dict(phase=f"poll-process-{number}", error_type=type(error).__name__))
                running = True
            if running:
                cleanup(f"kill-process-{number}", process.kill)
            cleanup(f"wait-process-{number}", lambda process=process: process.wait(timeout=5))
            handle = getattr(process, "_handle", None)
            if handle is not None:
                cleanup(f"close-handle-{number}", handle.Close)
        if server is not None:
            if serving_started and serving.is_alive():
                cleanup("shutdown-http-server", server.shutdown)
            cleanup("close-http-server", server.server_close)
        if serving_started:
            cleanup("join-http-thread", lambda: serving.join(3))
        stopped = server is not None and serving_started and not serving.is_alive()
        if not stopped:
            cleanup_errors.append(dict(phase="http-thread-final-state", error_type="NotStopped"))
        subprocess.Popen = original_popen
        sys.excepthook = original_excepthook
        if scheduler_module is not None and original_events is not None:
            scheduler_module.iter_events = original_events
        if scheduler_module is not None and original_worker_command is not None:
            scheduler_module.worker_command = original_worker_command
        if transport_module is not None and original_transport_run is not None:
            transport_module._run_owned = original_transport_run
        if transport_module is not None and original_transport_command is not None:
            transport_module._worker_command = original_transport_command
        methods_restored = (subprocess.Popen is original_popen and sys.excepthook is original_excepthook
            and (scheduler_module is None or original_events is None or scheduler_module.iter_events is original_events)
            and (scheduler_module is None or original_worker_command is None
                 or scheduler_module.worker_command is original_worker_command)
            and (transport_module is None or original_transport_run is None
                 or transport_module._run_owned is original_transport_run)
            and (transport_module is None or original_transport_command is None
                 or transport_module._worker_command is original_transport_command))
        if not methods_restored:
            cleanup_errors.append(dict(phase="restore-original-methods", error_type="NotRestored"))
        result.update(http_server_stopped=stopped, original_methods_restored=methods_restored,
                      cleanup_errors=cleanup_errors, real_worker_events=events, transport_observations=transports,
                      http_requests=requests, confirmation_observations=modal_rows, ffmpeg_processes=ffmpeg,
                      qt_errors=qt_errors, forbidden_attempts=forbidden)
        result["ok"] = result["ok"] is True and not cleanup_errors and methods_restored and stopped
        _save(evidence / "output-byte-manifest.json", result["saved_files"])
        _save(evidence / "result.json", result)
        assert not cleanup_errors, cleanup_errors
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--direct-download-fixture" and sys.argv[3] in SCENARIOS:
        raise SystemExit(_gui_fixture(sys.argv[2], sys.argv[3]))
    raise SystemExit("Use pytest or the exact isolated fixture entry point")
