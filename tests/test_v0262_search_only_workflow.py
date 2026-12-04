"""Real search/link-sharing workflow; no scheduler, native BT or real account data.

Four normal offscreen child lifetimes preserve automatic GC and explicitly pump
GUI DeferredDelete. HTTP and parser helpers are real, bounded, owned production
processes. Only the fixture transport's loopback capability and file chooser are
injected. The import tripwire is installed before application or Qt imports.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from og_workflow_python import require_workflow_python, workflow_python  # noqa: E402  (portable interpreter choice)

ROOT = Path(__file__).resolve().parents[1]
PYTHON = workflow_python()
BASE = Path(tempfile.gettempdir()) / "og"
EXPECTED_CATALOG_COUNT = 35
MATRIX = (("light", "1"), ("dark", "1"), ("light", "1.5"), ("dark", "1.5"))


@pytest.mark.parametrize("appearance,scale", MATRIX)
def test_real_search_copy_export_favorites_without_bt(appearance, scale, request):
    global PYTHON
    PYTHON = require_workflow_python(("PySide6",), suite="v0.26.2 search-only workflow")
    BASE.mkdir(parents=True, exist_ok=True)
    evidence = Path(tempfile.mkdtemp(prefix="v0262-search-workflow-", dir=BASE))
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_SCALE_FACTOR=scale,
               QT_SCALE_FACTOR_ROUNDING_POLICY="PassThrough", PYTHONFAULTHANDLER="1",
               PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1", OG_VISITOR="0", OG_XHS_BROWSER="0",
               HTTP_PROXY="", HTTPS_PROXY="", ALL_PROXY="", NO_PROXY="127.0.0.1,localhost",
               OG_TEST_PYTHON=str(PYTHON))
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR"):
        folder = evidence / "isolated" / key
        folder.mkdir(parents=True)
        env[key] = str(folder)
    for key in ("QT_SCREEN_SCALE_FACTORS", "QT_DEVICE_PIXEL_RATIO", "QT_AUTO_SCREEN_SCALE_FACTOR", "QT_FONT_DPI"):
        env.pop(key, None)
    env["HOMEDRIVE"], env["HOMEPATH"] = os.path.splitdrive(env["HOME"])
    (evidence / "test-source.py").write_bytes(Path(__file__).read_bytes())
    command = [str(PYTHON), "-I", "-B", "-X", "utf8", "-X", "faulthandler", str(Path(__file__).resolve()),
               "--search-child", str(evidence), appearance, scale]
    try:
        with (evidence / "stdout.log").open("wb") as stdout, (evidence / "stderr.log").open("wb") as stderr:
            process = subprocess.run(command, cwd=evidence, env=env, stdout=stdout, stderr=stderr, timeout=60)
        (evidence / "child-exit.json").write_text(json.dumps({"returncode": process.returncode,
            "command": command, "original_child_budget_seconds": 60}), "utf-8")
        report = json.loads((evidence / "result.json").read_text("utf-8")) if (evidence / "result.json").is_file() else {}
        assert process.returncode == 0 and report.get("ok"), (
            f"Search-only child evidence: {evidence}\n" + (evidence / "stderr.log").read_text("utf-8", errors="replace")[-6000:]
            + "\n" + json.dumps(report, ensure_ascii=False))
        assert report["catalog_count"] == EXPECTED_CATALOG_COUNT
        assert report["appearance"] == appearance and report["scale"] == float(scale)
        assert report["copied_links"] == report["exported_links"] == report["favorites_reopened"] == 3
        assert report["no_scheduler"] and report["no_native_bt"] and report["no_task_worker"]
        assert report["automatic_gc_enabled"] and report["deferred_delete_pump"]
        assert report["forbidden_attempts"] == [] and report["event_loop_exit"] == 0
        assert report["foreign_details_refused"] and report["owned_helpers_reaped"]
        # Bind successful raw child evidence into this exact targeted run rather
        # than relying on globbing unrelated historical Temp directories.
        parent_evidence = request.config.getoption("og_evidence_dir", default=None)
        if parent_evidence is not None:
            import hashlib

            folder = Path(parent_evidence).parent / "search-workflow"
            folder.mkdir(exist_ok=True)
            metadata = {}
            for name in ("result.json", "child-exit.json", "child-info.json", "child-phases.jsonl",
                         "stdout.log", "stderr.log", "test-source.py", "selected-resources.json"):
                path = evidence / name
                metadata[name] = {"path": str(path), "bytes": path.stat().st_size,
                                  "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            link = {"schema": "omnigrab.search-only-case-link.v1", "nodeid": request.node.nodeid,
                    "parent_pytest_pid": os.getpid(), "appearance": appearance, "scale": scale,
                    "child_evidence": str(evidence), "metadata": metadata, "observed": report}
            target = folder / (appearance + "-" + scale + ".json")
            with target.open("x", encoding="utf-8", newline="\n") as stream:
                json.dump(link, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
    except BaseException as error:
        error.add_note("Search-only child metadata retained at " + str(evidence))
        raise


def _search_child(evidence, appearance, scale):
    evidence = Path(evidence).resolve()
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR"):
        assert Path(os.environ[key]).resolve().is_relative_to(evidence)
    # Earliest retained PID/phase precedes every Qt/application import.
    phases = evidence / "child-phases.jsonl"

    def phase(name):
        record = {"pid": os.getpid(), "phase": name, "appearance": appearance, "scale": scale}
        (evidence / "child-info.json").write_text(json.dumps(record) + "\n", "utf-8")
        with phases.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")
            stream.flush()

    phase("before-imports")
    sys.path.insert(0, str(ROOT))
    import ctypes
    from ctypes import wintypes
    import gc
    import hashlib
    import html
    import importlib.abc
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import time
    from urllib.parse import quote, urlsplit
    from tests.tools.v026_owned_parse_guard import owned_parse_command, owned_parse_spawn

    blocked_modules = ("libtorrent", "cozone.core.scheduler", "cozone.core.worker",
                       "cozone.engines.bt_engine", "cozone.engines.bt_session", "cozone.core.resource_bt")
    attempts, commands, fetches, requests, parse_procs, helper_procs = [], [], [], [], [], []
    result = {"ok": False, "scope": "source_resource_widget_real_controller_transport_search_only",
              "whole_application_full_regression": False, "frozen_application_workflow": False}

    class ImportTripwire(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if any(fullname == name or fullname.startswith(name + ".") for name in blocked_modules):
                attempts.append({"kind": "forbidden_import", "module": fullname})
                raise AssertionError("Search-only workflow attempted forbidden import: " + fullname)
            return None

    sys.meta_path.insert(0, ImportTripwire())
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes, kernel32.LocalFree.restype = [ctypes.c_void_p], ctypes.c_void_p

    def audit(event, args):
        if event == "socket.getaddrinfo" and str(args[0]) != "127.0.0.1":
            attempts.append({"kind": "nonloopback_dns", "host": str(args[0])})
            raise AssertionError("No public network in search workflow")
        if event == "socket.connect" and isinstance(args[1], tuple) and str(args[1][0]) != "127.0.0.1":
            attempts.append({"kind": "nonloopback_connect", "address": repr(args[1])})
            raise AssertionError("No public network in search workflow")
        if event == "subprocess.Popen":
            command = args[1]
            if isinstance(command, str):
                count = ctypes.c_int()
                parsed = shell32.CommandLineToArgvW(command, ctypes.byref(count))
                assert parsed
                try:
                    argv = [parsed[index] for index in range(count.value)]
                finally:
                    kernel32.LocalFree(parsed)
            else:
                argv = list(command)
            commands.append(argv)
            pure_parse = owned_parse_command(argv, executable=PYTHON, root=ROOT, cwd=args[2])
            pure_fetch = argv[1:] == ["-m", "cozone.core.resource_fetch_worker"]
            if Path(argv[0]).resolve() != PYTHON.resolve() or not (pure_parse or pure_fetch):
                attempts.append({"kind": "forbidden_process", "argv": argv})
                raise AssertionError("Only pure owned resource parse/fetch helpers are allowed")

    sys.addaudithook(audit)
    original_popen = subprocess.Popen

    def observed_popen(command, *args, **kwargs):
        assert isinstance(command, (list, tuple)), "Workflow helpers require explicit argv"
        assert not args, "Workflow helpers require keyword process options"
        pure_parse = "cozone.core.resource_parse_worker" in command
        if pure_parse:
            assert owned_parse_spawn(command, executable=PYTHON, root=ROOT,
                                     options=kwargs, owned_temp_root=evidence)
        process = original_popen(command, *args, **kwargs)
        if pure_parse:
            parse_procs.append(process)
        return process

    def observed_helpers(command, *args, **kwargs):
        process = observed_popen(command, *args, **kwargs)
        helper_procs.append(process)
        return process

    subprocess.Popen = observed_helpers
    app = widget = store = server = server_thread = None
    widgets = []
    main_thread = threading.get_ident()
    try:
        assert gc.isenabled(), "Keep ordinary automatic GC enabled in the standalone child"
        from PySide6.QtCore import QCoreApplication, QEvent, QItemSelectionModel, QTimer, Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication, QFileDialog, QPushButton
        from cozone import __version__
        from cozone.core.resource_models import ResourceSource
        from cozone.core.resource_rules import load_builtin_catalog
        from cozone.core.resource_store import ResourceStore
        from cozone.core.resource_transport import fetch
        from cozone.core.torrent_meta import parse_magnet
        from cozone.gui import theme
        from cozone.gui.resource_search_controller import ResourceSearchController
        from cozone.gui.resource_search_dialog import ResourceSearchWidget
        # This child verifies the retirement-era search-only contract; the product
        # default (gate open) is exercised by the v0.44 workflow tests instead.
        from cozone.core import bt_policy
        bt_policy.override_bt_enabled(False)

        app = QApplication([])
        app.setQuitOnLastWindowClosed(False)
        app.setStyle("Fusion")
        theme.bootstrap(app, appearance)
        phase("qt-ready")

        def pump(predicate=lambda: True, seconds=5):
            until = time.monotonic() + seconds
            while True:
                app.processEvents()
                QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
                if predicate():
                    return
                if time.monotonic() >= until:
                    raise AssertionError("Search-only GUI predicate deadline")
                QTest.qWait(3)

        hashes = {name: hashlib.sha1(("owned-search-only-" + name).encode()).hexdigest()
                  for name in ("alpha", "beta", "gamma")}
        magnets = {name: "magnet:?xt=urn:btih:" + value for name, value in hashes.items()}

        class HttpServer(ThreadingHTTPServer):
            daemon_threads = True

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                path = urlsplit(self.path).path
                requests.append({"path": path, "client": self.client_address[0]})
                assert self.client_address[0] == "127.0.0.1"
                if path == "/search":
                    body = ('<article class="result"><h2>owned alpha</h2><a href="/detail/alpha">owned alpha</a>'
                            '<a href="' + html.escape(magnets["alpha"], quote=True) + '">磁链</a></article>'
                            '<article class="result"><a href="/detail/beta">owned beta</a></article>'
                            '<article class="result"><a href="http://blocked.example.invalid/detail">owned foreign</a></article>')
                elif path == "/detail/alpha":
                    body = '<h1>owned alpha</h1><a href="' + html.escape(magnets["alpha"] + "&tr=" + quote("http://127.0.0.1:9/announce", safe=""), quote=True) + '">磁链</a>'
                elif path == "/detail/beta":
                    body = '<h1>owned beta</h1>' + ''.join('<a href="' + html.escape(magnets[name], quote=True)
                        + '">owned ' + name + '</a>' for name in ("beta", "gamma"))
                else:
                    self.send_error(404)
                    return
                raw = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = HttpServer(("127.0.0.1", 0), Handler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True, name="owned-search-http")
        server_thread.start()
        origin = "http://127.0.0.1:" + str(server.server_address[1])
        source = ResourceSource("owned-search", "Owned synthetic search", origin + "/search?q={keyword}&page={page}",
                                division='<article class="result">', next_page="只有一页")

        def fixture_fetch(url, **kwargs):
            assert threading.get_ident() != main_thread
            assert urlsplit(url).hostname == "127.0.0.1" and kwargs.get("proxy_url") is None
            fetches.append(url)
            return fetch(url, allow_loopback=True, **kwargs)

        database = evidence / "owned-resources.sqlite3"
        store = ResourceStore(database)
        controller = ResourceSearchController((source,), fetcher=fixture_fetch)
        widget = ResourceSearchWidget(store=store, controller=controller)
        widgets.append(widget)
        widget.resize(900, 560)
        widget.show()
        pump()
        # v0.44: download_requested is the explicit revival signal (inert while the
        # gate is closed); the retirement-era download APIs below stay removed.
        retired = ("request_download", "download_button", "show_admissions",
                   "convert_torrent", "torrent_action", "metadata_pending", "cancel_metadata", "sched")
        assert all(not hasattr(widget, name) for name in retired)
        assert hasattr(widget, "download_requested")
        assert widget.model.columnCount() == 5
        assert all(not any(word in button.text() for word in ("下载", "限速", "种子")) for button in widget.findChildren(QPushButton))
        widget.keyword.setText("owned")
        QTest.mouseClick(widget.start_button, Qt.LeftButton)
        pump(lambda: controller.state == "finished" and widget.model.rowCount() == 3, 15)
        pump(lambda: widget._pending_hits is None and widget.model.loaded_hits == controller.hits)
        phase("search-results")
        assert not widget.selected_hits(), "Search results must not imply automatic link choice"

        def select(predicate):
            widget.table.selectionModel().clearSelection()
            for row, hit in enumerate(widget.model.hits):
                if predicate(hit):
                    index = widget.model.index(row, 0)
                    widget.table.selectionModel().select(index, QItemSelectionModel.Select | QItemSelectionModel.Rows)
                    widget.table.selectionModel().setCurrentIndex(index, QItemSelectionModel.NoUpdate)
            pump()

        select(lambda hit: hit.title in ("owned alpha", "owned beta"))
        menu = widget.build_context_menu()
        assert not any(any(word in action.text() for word in ("下载", "限速", "种子")) for action in menu.actions())
        menu.deleteLater()
        QTest.mouseClick(widget.enrich_button, Qt.LeftButton)
        pump(lambda: widget._pending_details is None and controller.state == "finished", 15)
        pump(lambda: widget._pending_hits is None and widget.model.loaded_hits == controller.hits)
        valid = [hit for hit in widget.model.hits if hit.downloadable]
        assert {parse_magnet(hit.magnet).btih for hit in valid} == set(hashes.values())
        assert len(valid) == 3 and len(widget.model.hits) == 4
        alpha = next(hit for hit in valid if parse_magnet(hit.magnet).btih == hashes["alpha"])
        assert parse_magnet(alpha.magnet).trackers == ["http://127.0.0.1:9/announce"]
        phase("same-origin-details-resolved")
        before_foreign = tuple(fetches)
        select(lambda hit: "blocked.example.invalid" in hit.detail_url)
        QTest.mouseClick(widget.enrich_button, Qt.LeftButton)
        pump(lambda: widget._pending_details is None and controller.state == "finished", 10)
        assert tuple(fetches) == before_foreign and controller.detail_errors
        select(lambda hit: hit.downloadable)
        expected_copies = {hit.magnet for hit in widget.selected_hits()}
        QTest.mouseClick(widget.copy_button, Qt.LeftButton)
        assert set(app.clipboard().text().splitlines()) == expected_copies
        export = evidence / "selected-resources.json"
        original_chooser = QFileDialog.getSaveFileName
        QFileDialog.getSaveFileName = lambda *args, **kwargs: (str(export), "JSON (*.json)")
        try:
            QTest.mouseClick(widget.export_button, Qt.LeftButton)
        finally:
            QFileDialog.getSaveFileName = original_chooser
        exported = json.loads(export.read_text("utf-8"))
        assert exported["links_redacted"] is True and len(exported["hits"]) == 3
        assert {parse_magnet(hit["magnet"]).btih for hit in exported["hits"]} == set(hashes.values())
        assert all(not parse_magnet(hit["magnet"]).trackers for hit in exported["hits"])
        QTest.mouseClick(widget.favorite_button, Qt.LeftButton)
        assert len(store.favorites()) == 3
        phase("copied-exported-favorited")
        widget.shutdown()
        assert widget.wait_for_shutdown(3000)
        widget.close()
        widget.deleteLater()
        pump()
        store.close()
        store = ResourceStore(database)
        reopened = ResourceSearchWidget(store=store, controller=ResourceSearchController((source,), fetcher=fixture_fetch))
        widgets.append(reopened)
        reopened.show()
        reopened.favorites_only.setChecked(True)
        pump(lambda: reopened.model.rowCount() == 3)
        assert {parse_magnet(hit.magnet).btih for hit in reopened.model.hits} == set(hashes.values())
        reopened.shutdown()
        assert reopened.wait_for_shutdown(3000)
        reopened.close()
        reopened.deleteLater()
        pump()
        assert all(process.poll() is not None for process in helper_procs)
        assert len(parse_procs) >= 3 and all(process.returncode == 0 and process._handle.closed for process in parse_procs)
        assert all(not any(name == key or name.startswith(key + ".") for key in blocked_modules) for name in sys.modules)
        assert gc.isenabled()
        QTimer.singleShot(0, app.quit)
        event_exit = app.exec()
        result.update(ok=True, appearance=appearance, scale=float(scale),
            schema="omnigrab.search-only-workflow-case.v1", version=__version__,
            search=True, clipboard=True, export=True,
            catalog_count=len(load_builtin_catalog().sources), copied_links=len(expected_copies),
            exported_links=len(exported["hits"]), favorites_reopened=3, foreign_details_refused=True,
            no_scheduler=True, no_native_bt=True, no_task_worker=True, automatic_gc_enabled=gc.isenabled(),
            deferred_delete_pump=True, event_loop_exit=event_exit, owned_helpers_reaped=True,
            helpers=[{"pid": process.pid, "exit": process.returncode} for process in helper_procs])
        phase("completed")
    except BaseException as error:
        result.update(error=repr(error), traceback=traceback.format_exc())
        if widget is not None:
            try:
                result["last_visible_hits"] = [hit.to_dict() for hit in widget.model.hits]
                result["last_controller_state"] = controller.state
            except RuntimeError:
                result["last_widget_already_deleted"] = True
        traceback.print_exc()
    finally:
        for item in widgets:
            try:
                item.shutdown()
                item.wait_for_shutdown(3000)
            except RuntimeError:
                pass  # already deleted by observed GUI DeferredDelete delivery
        if store is not None:
            store.close()
        if server is not None:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2)
            result["http_thread_stopped"] = not server_thread.is_alive()
            if server_thread.is_alive():
                result["ok"] = False
        result.update(forbidden_attempts=attempts, commands=commands, fetches=fetches, http_requests=requests,
                      native_import_tripwire_scope="standalone GUI parent; subprocess commands constrained to pure parse/fetch")
        (evidence / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", "utf-8")
    return 0 if result["ok"] else 1


if __name__ == "__main__" and "--search-child" in sys.argv:
    raise SystemExit(_search_child(sys.argv[-3], sys.argv[-2], sys.argv[-1]))
