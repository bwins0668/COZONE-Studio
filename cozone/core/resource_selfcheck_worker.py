"""Finite, explicitly isolated diagnostics for bundled resource-search acceptance.

The internal command accepts two JSON fields, never executable test code. Every
fixture is defined here. Profile validation precedes all Qt/settings imports.
This reports only the named offline scenario, never public-site availability.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sys
import time

SCHEMA = "cozone.v0281.resource-selfcheck.v1"
# The finite private transport scope keeps its established v2 ownership ABI.
# Product/report versions change independently of that cold-validated marker.
MARKER = "cozone-resource-selfcheck-v2"
MAX_REQUEST = 8192
CASES = (
    "catalog_and_licenses", "owned_native_core", "parse_worker_cli",
    "parse_parent_supervision", "resource_ui", "subtitle_none_all_languages",
    "favorites", "bt_removed", "browser_capability",
    "media_discovery", "media_browser", "motion", "media_transfer",
    "music_collection", "ebook_collection", "connection_session_download", "collection_direct_download",
)
RESOURCE_FILES = (
    "cozone/resources/resource-catalog.json", "cozone/resources/resource-catalog-extra.json",
    "assets/native/mihomo/distribution.json", "assets/native/mihomo/THIRD-PARTY-NOTICES.txt",
    "licenses/LICENSE", "licenses/NOTICE", "cozone/_vendor/SOURCES.json",
    "cozone/_vendor/Nayuki-LICENSE", "cozone/_vendor/PyYAML-LICENSE",
    "cozone/resources/media_observer.js", "cozone/resources/platform-capabilities.json",
)
PROFILE_KEYS = ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "TEMP", "TMP", "HOME")
NATIVE_SHA256 = "8a8f434f4f37d75d871645f51e62eca042e4fd76da470cc81f4c4705eac44905"
BUILTIN_SOURCE_COUNT = 35
_MAGNET = "magnet:?xt=urn:btih:" + "a" * 40
_TITLE = "Owned resource fixture <literal>"
_HTML = ('<html><body><li class="owned"><h2><a href="/owned/1">Owned resource fixture &lt;literal&gt;</a></h2><a href="'
         + _MAGNET + '">磁力链接</a><span>1 GiB</span></li></body></html>')


def _json_loads(raw):
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise ValueError("duplicate request key")
            result[key] = value
        return result

    def constant(_value):
        raise ValueError("non-finite request number")

    return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)


def _request(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_REQUEST:
        raise ValueError("selfcheck request exceeds its finite limit")
    value = _json_loads(raw)
    if not isinstance(value, dict) or set(value) != {"case", "sandbox"}:
        raise ValueError("selfcheck requires exactly case and sandbox")
    case, text = value["case"], value["sandbox"]
    if not isinstance(case, str) or case not in CASES:
        raise ValueError("unknown selfcheck case")
    if not isinstance(text, str) or len(text) > 2048 or "\x00" in text:
        raise ValueError("invalid selfcheck sandbox")
    supplied = Path(text)
    root = supplied.resolve(strict=True)
    if (not supplied.is_absolute() or not root.is_dir() or root != supplied.absolute()
            or re.fullmatch(r"og-v027-selfcheck-[0-9a-f]{32}", root.name) is None):
        raise ValueError("selfcheck needs an explicit owned sandbox directory")
    marker = root / ".cozone-resource-selfcheck"
    if marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 80:
        raise ValueError("selfcheck sandbox marker is missing")
    if marker.read_text(encoding="utf-8") != MARKER:
        raise ValueError("selfcheck sandbox marker differs")
    resolved = set()
    for key in PROFILE_KEYS:
        target = root / key
        actual = os.environ.get(key, "")
        if not actual or Path(actual).resolve(strict=True) != target or not target.is_dir():
            raise ValueError("selfcheck profile environment is not isolated: " + key)
        if target.resolve(strict=True) != target:
            raise ValueError("selfcheck profile path escapes its sandbox")
        if next(target.iterdir(), None) is not None:
            raise ValueError("selfcheck needs a fresh empty profile directory: " + key)
        resolved.add(target)
    if len(resolved) != len(PROFILE_KEYS):
        raise ValueError("selfcheck profile paths must be distinct")
    if {p.name for p in root.iterdir()} != {*PROFILE_KEYS, ".cozone-resource-selfcheck"}:
        raise ValueError("selfcheck sandbox must contain only its fresh profile directories and marker")
    return case, root


def _variant():
    if not getattr(sys, "frozen", False):
        return "source"
    text = Path(sys._MEIPASS, "cozone_variant.txt").read_text(encoding="utf-8").strip()
    if text not in {"full", "lite"}:
        raise ValueError("bundle variant marker is missing or invalid")
    return text


def _root():
    return Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[2]


def _sha(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _bundle_file(relative):
    if not getattr(sys, "frozen", False) and relative in {"licenses/LICENSE", "licenses/NOTICE"}:
        return _root() / Path(relative).name
    return _root() / relative


def _owned_database(root, filename):
    path = root / filename
    # SQLite follows file links. Refuse any pre-existing path before it can
    # adopt another database, even one with a matching application ID.
    with path.open("xb"):
        pass
    return path


def _native():
    path = _root() / "assets/native/mihomo/mihomo-windows-amd64-compatible.exe"
    if not path.is_file() or path.stat().st_size != 61025792 or _sha(path) != NATIVE_SHA256:
        raise ValueError("bundled native core differs from the frozen self-built identity")
    return path


def _source():
    from .resource_models import ResourceSource
    return ResourceSource("owned-selfcheck", "Owned selfcheck", "https://example.invalid/?q={keyword}&page={page}",
                          division='<li class="owned">', next_page="只有一页")


def _result(expected, actual, **observations):
    if actual != expected:
        raise AssertionError("selfcheck expected/actual mismatch: " + json.dumps(
            {"expected": expected, "actual": actual}, ensure_ascii=True))
    return expected, actual, observations


def _catalog(_sandbox):
    from .resource_rules import load_builtin_catalog
    catalog = load_builtin_catalog()
    files = RESOURCE_FILES
    inventory = []
    for relative in files:
        path = _bundle_file(relative)
        if not path.is_file() or not path.stat().st_size:
            raise ValueError("missing bundle resource/license: " + relative)
        inventory.append({"path": relative, "bytes": path.stat().st_size, "sha256": _sha(path)})
    _native()
    expected = {"sources": BUILTIN_SOURCE_COUNT, "unique_sources": BUILTIN_SOURCE_COUNT, "native_sha256": NATIVE_SHA256,
                "resource_and_notice_files": len(files)}
    actual = {"sources": len(catalog.sources), "unique_sources": len({s.id for s in catalog.sources}),
              "native_sha256": _sha(_native()), "resource_and_notice_files": len(inventory)}
    added_ids = json.loads(catalog.metadata["additional_source_ids_json"])
    return _result(expected, actual, files=inventory, sources=[s.name for s in catalog.sources],
                   source_ids=[s.id for s in catalog.sources],
                   original_builtin_sources=len(catalog.sources) - len(added_ids), added_builtin_sources=len(added_ids),
                   online_sources_tested=False)


def _native_core(sandbox):
    from .proxy_core import _OwnedProcess, _listener_owned
    directory = sandbox / "native-work"
    directory.mkdir()
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    config = directory / "config.json"
    config.write_text(json.dumps({"mixed-port": port, "bind-address": "127.0.0.1", "allow-lan": False,
        "mode": "direct", "log-level": "silent", "ipv6": False, "external-controller": "",
        "external-ui": "", "tun": {"enable": False}, "dns": {"enable": False},
        "geo-auto-update": False, "profile": {"store-selected": False, "store-fake-ip": False}}), encoding="utf-8")
    executable = _native()
    check_command = [str(executable), "-t", "-d", str(directory), "-f", str(config)]
    runtime_command = [str(executable), "-d", str(directory), "-f", str(config)]
    checked = _OwnedProcess.launch(executable, directory, config, check=True)
    try:
        checked_handle = int(checked.process._handle)
        check_exit = checked.process.wait(timeout=10)
    finally:
        checked.close()
    running = _OwnedProcess.launch(executable, directory, config)
    ready = False
    try:
        runtime_handle = int(running.process._handle)
        pid = running.process.pid
        end = time.monotonic() + 8
        while time.monotonic() < end:
            if running.poll() is not None:
                raise ValueError("native runtime exited before its owned listener was ready")
            if _listener_owned(port, pid):
                ready = True
                break
            time.sleep(.02)
        if not ready:
            raise ValueError("native listener was not owned by the spawned core")
    finally:
        running.close()
    expected = {"config_check_exit": 0, "listener_owned": True, "check_owner_closed": True,
                "runtime_owner_closed": True, "runtime_reaped": True}
    actual = {"config_check_exit": check_exit, "listener_owned": ready, "check_owner_closed": checked.closed,
              "runtime_owner_closed": running.closed, "runtime_reaped": running.process.returncode is not None}
    def receipt(owner, original_handle, command):
        return {"pid": owner.process.pid, "command": command, "original_handle": original_handle,
                "exit": owner.process.returncode, "reaped": owner.process.returncode is not None,
                "handle_closed": bool(owner.process._handle.closed), "job_handle_closed": owner.job.handle is None}

    return _result(expected, actual, native_sha256=NATIVE_SHA256, config_pid=checked.process.pid,
        runtime_pid=pid, managed_runtime_exit=running.process.returncode,
        check_process=receipt(checked, checked_handle, check_command),
        runtime_process=receipt(running, runtime_handle, runtime_command),
        managed_exit_note="Owned shutdown terminates this exact core; managed exit is not asserted as zero.",
        fixture_scope="Native configuration check and owned listener only; no client request is sent.",
        system_proxy_modified=False)


@contextmanager
def _observe_parser():
    # Observe the original objects without replacing their ownership/cleanup logic.
    from . import resource_parse as module
    popen = module.subprocess.Popen
    original_job = module._OwnedJob
    processes, jobs, commands = [], [], []

    def created(command, *args, **kwargs):
        process = popen(command, *args, **kwargs)
        process._selfcheck_original_handle = int(process._handle)
        processes.append(process)
        commands.append(tuple(command))
        return process

    class ObservedJob(original_job):
        def __init__(self):
            super().__init__()
            jobs.append(self)

    module.subprocess.Popen, module._OwnedJob = created, ObservedJob
    try:
        yield module, processes, jobs, commands
    finally:
        module.subprocess.Popen, module._OwnedJob = popen, original_job


def _parse_receipts(processes, jobs, commands):
    records = []
    for process, command in zip(processes, commands, strict=False):
        handle = getattr(process, "_handle", None)
        closed = handle is None or bool(getattr(handle, "closed", False))
        records.append({"pid": process.pid, "command": list(command),
                        "original_handle": process._selfcheck_original_handle,
                        "exit": process.returncode,
                        "reaped": process.returncode is not None, "handle_closed": closed})
    return {"processes": records, "jobs": [{"drained": j.drained, "handle_closed": j.handle is None} for j in jobs]}


def _parse_cli(_sandbox):
    with _observe_parser() as (module, processes, jobs, commands):
        source = _source()
        raw = module._run_owned({"operation": "page", "source": module._source_dict(source), "text": _HTML,
                                "page": 1, "url": "https://example.invalid/", "deadline": time.monotonic() + 15},
                               None, time.monotonic() + 15)
        reply = module._json_loads(raw)
    receipts = _parse_receipts(processes, jobs, commands)
    values = reply.get("value", {}).get("hits", []) if reply.get("ok") is True else []
    expected = {"parsed_hits": 1, "literal_title": _TITLE, "owned_processes": 1,
                "all_reaped_and_closed": True, "all_jobs_drained_and_closed": True}
    actual = {"parsed_hits": len(values), "literal_title": values[0]["title"] if values else "",
        "owned_processes": len(processes),
        "all_reaped_and_closed": bool(processes) and all(
            r["reaped"] and r["handle_closed"] for r in receipts["processes"]),
        "all_jobs_drained_and_closed": bool(jobs) and all(
            r["drained"] and r["handle_closed"] for r in receipts["jobs"])}
    if getattr(sys, "frozen", False) and any(tuple(cmd) != (sys.executable, "--resource-parse") for cmd in commands):
        raise AssertionError("frozen parser did not execute the bundled CLI")
    return _result(expected, actual, raw_reply_sha256=hashlib.sha256(raw).hexdigest(), raw_reply=reply,
                   actual_cli="--resource-parse" if getattr(sys, "frozen", False) else "source-module", **receipts)


def _parse_supervision(_sandbox):
    from .resource_transport import ResourceCancelled, ResourceFetchError
    with _observe_parser() as (module, processes, jobs, commands):
        page = module.parse_page(_source(), _HTML)
        too_large, cancelled, expired, cancellation_after_spawn = False, False, False, False
        count = len(processes)
        try:
            module.parse_page(_source(), "x" * (module.MAX_TEXT_BYTES + 1))
        except ResourceFetchError:
            too_large = len(processes) == count
        count = len(processes)
        try:
            module.parse_page(_source(), _HTML, stop=lambda: len(processes) > count)
        except ResourceCancelled:
            cancelled = True
            cancellation_after_spawn = len(processes) > count
        count = len(processes)
        try:
            module.parse_page(_source(), _HTML, deadline=time.monotonic() - 1)
        except ResourceFetchError:
            expired = len(processes) == count
    receipts = _parse_receipts(processes, jobs, commands)
    expected = {"normal_hits": 1, "oversize_rejected_before_spawn": True, "cancelled": True,
                "cancellation_after_spawn": True, "expired_rejected_before_spawn": True,
                "all_reaped_and_closed": True, "all_jobs_drained_and_closed": True}
    actual = {"normal_hits": len(page.hits), "oversize_rejected_before_spawn": too_large,
        "cancelled": cancelled, "cancellation_after_spawn": cancellation_after_spawn,
        "expired_rejected_before_spawn": expired,
        "all_reaped_and_closed": bool(processes) and all(
            r["reaped"] and r["handle_closed"] for r in receipts["processes"]),
        "all_jobs_drained_and_closed": bool(jobs) and all(
            r["drained"] and r["handle_closed"] for r in receipts["jobs"])}
    return _result(expected, actual, **receipts)


def _app():
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    return app


def _pump(predicate, seconds=10):
    from PySide6.QtWidgets import QApplication
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return
        time.sleep(.002)
    raise TimeoutError("finite Qt selfcheck condition did not complete")


def _dispose(widget):
    from PySide6.QtCore import QCoreApplication, QEvent
    shutdown = getattr(widget, "shutdown", None)
    if callable(shutdown):
        shutdown()
    wait = getattr(widget, "wait_for_shutdown", None)
    if callable(wait) and not wait(5000):
        raise RuntimeError("resource widget workers did not confirm shutdown")
    widget.close()
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def _resource_ui(sandbox):
    from .bt_policy import override_bt_enabled

    override_bt_enabled(False)
    try:
        return _search_only_resource_ui(sandbox)
    finally:
        override_bt_enabled(None)


def _search_only_resource_ui(sandbox):
    from PySide6.QtCore import QItemSelectionModel
    from .resource_models import FetchResponse
    from .resource_store import ResourceStore
    from ..gui.resource_search_controller import ResourceSearchController
    from ..gui.resource_search_dialog import ResourceSearchWidget
    app = _app()
    store = ResourceStore(_owned_database(sandbox, "resource-ui.sqlite3"))
    builtin = ResourceSearchWidget(store=store)
    try:
        builtin_rows = builtin.source_model.rowCount()
    finally:
        _dispose(builtin)
    calls = []

    def fetcher(url, **kwargs):
        calls.append(url)
        return FetchResponse(url, 200, _HTML.encode("utf-8"), {"content-type": "text/html; charset=utf-8"})

    controller = ResourceSearchController((_source(),), fetcher=fetcher)
    widget = ResourceSearchWidget(store=store, controller=controller)
    try:
        widget.keyword.setText("Owned")
        widget.start_button.click()
        _pump(lambda: widget.model.rowCount() == 1 and controller.state == "finished")
        selection = widget.table.selectionModel()
        selection.select(widget.model.index(0, 0), QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
        app.processEvents()
        if app.platformName() != "offscreen":
            raise ValueError("resource copy selfcheck requires the in-process offscreen clipboard")
        widget.copy_selected()
        selected = widget.selected_hits()
        expected = {"builtin_rows": BUILTIN_SOURCE_COUNT, "search_rows": 1, "transport_calls": 1,
                    "copied_magnet": _MAGNET, "download_entry_absent": True, "literal_title": _TITLE}
        actual = {"builtin_rows": builtin_rows, "search_rows": widget.model.rowCount(), "transport_calls": len(calls),
                  "copied_magnet": app.clipboard().text(),
                  "download_entry_absent": widget.download_queue_button is None,
                  "literal_title": selected[0].title if selected else ""}
        result = _result(expected, actual, fixture_transport=True,
                         transport_scope="In-memory response adapter; no public HTTP helper is requested.",
                         actual_widget_class=type(widget).__name__, actual_controller_class=type(controller).__name__)
    finally:
        _dispose(widget)
        store.close()
    return result


def _subtitles(_sandbox):
    from PySide6.QtCore import Qt
    from .youtube_subtitles import SubtitleTrack
    from ..gui.youtube_subtitles_dialog import YouTubeSubtitlesDialog
    app = _app()
    video, url = "subtitle001", "https://www.youtube.com/watch?v=subtitle001"
    rows = (SubtitleTrack("en", "<English> & literal", "manual", True),
            SubtitleTrack("en", "English auto", "automatic", True),
            SubtitleTrack("zh-Hans", "简体中文", "translated", True),
            SubtitleTrack("ja", "日本語", "manual", False),
            *(SubtitleTrack("x-" + str(i), "Fixture language " + str(i), "automatic", True) for i in range(150)))
    calls = []

    def reader(value, **kwargs):
        calls.append(value)
        return video, rows, ()

    untouched = YouTubeSubtitlesDialog(url, reader=reader)
    try:
        untouched.accept()
        no_download = untouched.choice is None and not calls
    finally:
        _dispose(untouched)
    dialog = YouTubeSubtitlesDialog(url, reader=reader)
    try:
        dialog.read_button.click()
        _pump(lambda: dialog.table.rowCount() == len(rows) and dialog._worker is None)
        count = dialog.table.rowCount()
        disabled = not bool(dialog.table.item(3, 0).flags() & Qt.ItemIsEnabled)
        literal = dialog.table.item(0, 1).text()
        dialog.table.item(0, 0).setCheckState(Qt.Checked)
        dialog.table.item(2, 0).setCheckState(Qt.Checked)
        dialog.accept()
        choice = dialog.choice
    finally:
        _dispose(dialog)
    clearing = YouTubeSubtitlesDialog(url, reader=reader)
    try:
        clearing.start_read()
        _pump(lambda: clearing.table.rowCount() == len(rows) and clearing._worker is None)
        clearing.select_all()
        clearing.none_button.click()
        clearing.accept()
        cleared = clearing.choice is None
    finally:
        _dispose(clearing)
    expected = {"default_no_download_without_lookup": True, "all_metadata_rows": 154,
                "unsupported_vtt_disabled": True, "literal_language_name": "<English> & literal",
                "selected_tracks": [{"language": "en", "source": "manual"},
                                    {"language": "zh-Hans", "source": "translated"}],
                "clear_means_no_download": True, "metadata_fixture_calls": 2}
    actual = {"default_no_download_without_lookup": no_download, "all_metadata_rows": count,
              "unsupported_vtt_disabled": disabled, "literal_language_name": literal,
              "selected_tracks": choice["tracks"] if choice else [], "clear_means_no_download": cleared,
              "metadata_fixture_calls": len(calls)}
    app.processEvents()
    return _result(expected, actual,
                   metadata_scope="In-memory reader fixture; no YouTube metadata extractor is requested.",
                   choice_fields=sorted(choice) if choice else [],
                   actual_dialog_class="YouTubeSubtitlesDialog", finite_metadata_fixture=True)


def _favorites(sandbox):
    from .resource_models import ResourceHit
    from .resource_store import ResourceStore
    path = _owned_database(sandbox, "favorites.sqlite3")
    hit = ResourceHit("owned", "Owned favorite", _MAGNET, size_bytes=1024)
    first = ResourceStore(path)
    try:
        count = first.save_favorites((hit,))
    finally:
        first.close()
    reopened = ResourceStore(path)
    try:
        found = reopened.favorites("favorite")
        match = len(found) == 1 and found[0].key == hit.key and found[0].title == hit.title
        removed = reopened.remove_favorites((hit.key,))
        empty = reopened.favorites() == ()
    finally:
        reopened.close()
    return _result({"saved": 1, "reopened_matches": True, "removed": 1, "empty_after_remove": True},
                   {"saved": count, "reopened_matches": match, "removed": removed, "empty_after_remove": empty},
                   database_relative_path=path.name, isolated_sqlite=True, account_data_written=False)


def _bt_removed(sandbox):
    """v0.44 bidirectional gate contract (the case name stays ``bt_removed`` for the wire ABI).

    Gate closed (override): the historical absence facts - engine lookup refused with the retirement message, no
    resource-UI download entry, no native BT module loaded.  Gate open (override): the engine is constructible when
    libtorrent is present (full / a source venv that has it), else the install hint is reported (lite by design),
    and magnet admission is no longer refused.  The override is always restored."""
    from .bt_policy import BT_REMOVED_MESSAGE, bt_disabled_reason, override_bt_enabled, require_download_supported
    from .errors import UnsupportedError
    from .models import TaskOptions, TaskSpec
    from .resource_store import ResourceStore
    from ..engines import REGISTRY, get_engine
    from ..gui.mw_resource_search import ResourceSearchMixin
    from ..gui.resource_search_controller import ResourceSearchController
    from ..gui.resource_search_dialog import ResourceSearchWidget
    app = _app()
    store = ResourceStore(_owned_database(sandbox, "search-only.sqlite3"))
    controller = ResourceSearchController((_source(),))
    override_bt_enabled(False)
    widget = ResourceSearchWidget(store=store, controller=controller)
    try:
        override_bt_enabled(False)
        try:
            refused = False
            try:
                get_engine("bt")
            except UnsupportedError as exc:
                refused = str(exc) == BT_REMOVED_MESSAGE
            from types import SimpleNamespace
            bridge_notices = []
            bridge = SimpleNamespace(notify=lambda text, **_kw: bridge_notices.append(text))
            ResourceSearchMixin._resource_search_download(bridge, (object(),))
            closed = {"built_in_bt_download": not refused,
                "download_entry_absent": widget.download_queue_button is None,
                "metadata_probe_entry_absent": not any(hasattr(widget, name) for name in
                    ("convert_torrent", "metadata_pending")),
                "queue_bridge_absent": not hasattr(ResourceSearchMixin, "_resource_search_download"),
                "queue_bridge_closed": bridge_notices == [BT_REMOVED_MESSAGE],
                "bt_engine_refused": refused,
                "native_bt_modules_absent": not any(name in sys.modules for name in
                    ("libtorrent", "cozone.engines.bt_engine", "cozone.engines.bt_session"))}
        finally:
            override_bt_enabled(None)
        override_bt_enabled(True)
        try:
            engine_ok = component_hint = False
            try:
                engine_ok = type(get_engine("bt")).__name__ == "BtEngine"
            except UnsupportedError as exc:
                component_hint = "libtorrent" in str(exc)
            spec = TaskSpec(_MAGNET, "bt", "single", str(sandbox), options=TaskOptions())
            admission_ok = False
            try:
                require_download_supported(spec)
                admission_ok = not bt_disabled_reason(spec)
            except UnsupportedError:
                admission_ok = False
            opened = {"gate_open_engine_constructible": engine_ok,
                      "gate_open_component_hint": component_hint,
                      "gate_open_admission_not_refused": admission_ok,
                      "gate_open_registry_has_bt": "bt" in REGISTRY}
        finally:
            override_bt_enabled(None)
        if _variant() == "lite":
            component_expected = False
        else:
            import importlib.util
            component_expected = importlib.util.find_spec("libtorrent") is not None
        expected = {"built_in_bt_download": False, "download_entry_absent": True,
                    "metadata_probe_entry_absent": True, "queue_bridge_absent": False, "queue_bridge_closed": True,
                    "bt_engine_refused": True, "native_bt_modules_absent": True,
                    "gate_open_engine_constructible": component_expected,
                    "gate_open_component_hint": not component_expected,
                    "gate_open_admission_not_refused": True,
                    "gate_open_registry_has_bt": True}
        actual = {**closed, **opened}
        result = _result(expected, actual, actual_widget_class=type(widget).__name__,
            actual_mixin_class="ResourceSearchMixin", bt_payload_started=False,
            queue_scope="Gate closed: the resource UI has no queue button, its bridge refuses and engine lookup is refused; "
                        "gate open: the engine constructs (or reports the libtorrent hint) and admission passes.")
        app.processEvents()
    finally:
        _dispose(widget)
        store.close()
    return result


def _browser(_sandbox):
    from .resource_browser import fetch_browser
    from .resource_models import ResourceSource
    from .resource_transport import ResourceFetchError
    from ..gui.resource_sources_dialog import dynamic_source_capability
    available, reason = dynamic_source_capability()
    variant = _variant()
    source = ResourceSource("owned-browser", "Owned browser", "http://127.0.0.1/?q={keyword}", web2="TRUE")
    if variant == "lite":
        refused = False
        try:
            fetch_browser(source, "http://127.0.0.1/", allow_loopback=True)
        except ResourceFetchError as exc:
            refused = "full" in str(exc) and "lite" in str(exc)
        return _result({"dynamic_available": False, "actual_browser_call_refused": True},
                       {"dynamic_available": available, "actual_browser_call_refused": refused},
                       capability_reason=reason, browser_processes_started=0)
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            content = b'<html><body><div id="owned">Owned browser fixture</div></body></html>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, name="owned-selfcheck-http", daemon=True)
    thread.start()
    url = "http://127.0.0.1:" + str(server.server_port) + "/fixture"
    try:
        response = fetch_browser(source, url, allowed_origins=(url.rsplit("/", 1)[0],),
                                 allow_loopback=True, deadline=time.monotonic() + 20)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    expected = {"dynamic_available": True, "http_status": 200, "owned_dom_observed": True,
                "ephemeral_profile": True, "job_active_processes": "0", "server_thread_stopped": True}
    actual = {"dynamic_available": available, "http_status": response.status,
        "owned_dom_observed": "Owned browser fixture" in response.text,
        "ephemeral_profile": response.headers.get("x-cozone-browser") == "ephemeral-off-record",
        "job_active_processes": response.headers.get("x-cozone-job-active-processes", "unknown"),
        "server_thread_stopped": not thread.is_alive()}
    return _result(expected, actual, capability_reason=reason, loopback_only=True,
                   rendered_body_sha256=hashlib.sha256(response.body).hexdigest())


def _media_discovery(_sandbox):
    from dataclasses import replace
    attempts = {"network_attempts": [], "subprocess_attempts": []}

    def audit(event, args):
        if event in ("socket.connect", "socket.getaddrinfo"):
            attempts["network_attempts"].append(event)
            raise RuntimeError("pure media discovery attempted networking")
        if event == "subprocess.Popen":
            attempts["subprocess_attempts"].append(event)
            raise RuntimeError("pure media discovery attempted a child process")

    sys.addaudithook(audit)
    from .media_discovery import make_candidate
    from .media_document import discover_document
    from .media_manifest import discover_manifest
    base = "https://media.example.invalid/owned/"
    signed = base + "sound.mp3?signature=owned-fixture"
    definitions = {
        "html": (base + "page.html", '<img src="photo.jpg"><video src="clip.mp4"></video>'
            '<audio src="' + signed + '"></audio><track src="captions.vtt" kind="subtitles">'
            '<a href="manual.pdf">Owned manual</a>', "text/html"),
        "rss": (base + "feed.xml", '<rss version="2.0"><channel><item><title>Owned audio</title>'
            '<enclosure url="' + signed + '" type="audio/mpeg" length="4"/></item></channel></rss>',
            "application/rss+xml"),
        "json": (base + "metadata.json", '{"@type":"VideoObject","contentUrl":"'
            + base + 'clip.mp4"}', "application/ld+json"),
        "hls": (base + "master.m3u8", "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=64000\nvideo/index.m3u8\n",
            "application/vnd.apple.mpegurl"),
        "dash": (base + "master.mpd", '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">'
            '<Period><AdaptationSet mimeType="audio/mp4"><Representation id="owned-audio">'
            '<BaseURL>sound.m4a</BaseURL></Representation></AdaptationSet></Period></MPD>', "application/dash+xml"),
    }
    parsed = {}
    fixtures = {}
    for name, (url, body, content_type) in definitions.items():
        parser = discover_manifest if name in {"hls", "dash"} else discover_document
        parsed[name] = parser(body, url, content_type, limit=32)
        fixtures[name] = {"url": url, "body": body, "content_type": content_type,
                          "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest()}
    candidate = make_candidate(signed, kind="audio", source_url=base + "page.html", evidence=("owned-selfcheck",))
    if candidate is None:
        raise AssertionError("signed fixture was not recognized")
    protected = replace(candidate, drm=True)
    unsafe = make_candidate("file:///owned/not-a-download.mp3", kind="audio")
    limited = discover_document(definitions["html"][1], definitions["html"][0], "text/html", limit=1)
    expected = {"html_kinds": ["audio", "document", "image", "subtitle", "video"],
        "rss_audio_observed": True, "json_video_observed": True, "hls_variant_observed": True,
        "dash_representation_observed": True, "signed_query_preserved": True, "unsafe_uri_refused": True,
        "drm_not_downloadable": True, "limit_truncated": True}
    actual = {"html_kinds": sorted({row.kind for row in parsed["html"].candidates}),
        "rss_audio_observed": any(row.kind == "audio" and row.url == signed for row in parsed["rss"].candidates),
        "json_video_observed": any(row.kind == "video" for row in parsed["json"].candidates),
        "hls_variant_observed": any(row.url == base + "video/index.m3u8" for row in parsed["hls"].candidates),
        "dash_representation_observed": any(row.url == base + "sound.m4a" for row in parsed["dash"].candidates),
        "signed_query_preserved": candidate.url == signed,
        "unsafe_uri_refused": unsafe is None or not unsafe.downloadable,
        "drm_not_downloadable": not protected.downloadable,
        "limit_truncated": len(limited.candidates) <= 1 and limited.truncated is True}
    return _result(expected, actual, fixtures=fixtures,
        candidates={name: [row.to_dict() for row in result.candidates] for name, result in parsed.items()},
        signed_candidate=candidate.to_dict(), protected_candidate=protected.to_dict(),
        unsafe_candidate=unsafe.to_dict() if unsafe is not None else None,
        limited_result={"count": len(limited.candidates), "truncated": limited.truncated}, audit=attempts,
        functions=["discover_document", "discover_manifest"],
        fixture_scope="Pure API calls and declared fake metadata; no HTTP/DNS/child process is allowed.")


def _media_browser(_sandbox):
    from .media_document import discover_document
    from ..gui.media_capture_browser import MediaCaptureBrowser, browser_available
    static = discover_document('<audio src="owned.mp3"></audio>', "https://media.example.invalid/page.html")
    static_audio = any(row.kind == "audio" for row in static.candidates)
    if _variant() == "lite":
        app = _app()
        widget = MediaCaptureBrowser(allow_test_loopback=True)
        try:
            navigation = widget.navigate("http://127.0.0.1/owned")
            modules = sorted(name for name in sys.modules if name in
                             {"PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets"})
            return _result({"dynamic_available": False, "navigation_refused": True, "static_audio_observed": True,
                "browser_modules_absent": True, "profile_never_created": True},
                {"dynamic_available": browser_available() and widget.available, "navigation_refused": not navigation,
                 "static_audio_observed": static_audio, "browser_modules_absent": not modules,
                 "profile_never_created": widget._profile is None},
                actual_widget_class=type(widget).__name__,
                static_candidates=[row.to_dict() for row in static.candidates],
                browser_modules=modules, browser_process_initialized=False,
                fixture_scope="Lite refuses dynamic navigation; static audio parsing remains functional.")
        finally:
            _dispose(widget)
            app.processEvents()
    # Match application initialization order: WebEngine imports precede QApplication.
    from PySide6.QtCore import QCoreApplication, QEvent, Qt
    QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    os.environ["QTWEBENGINE_REMOTE_DEBUGGING"] = "0"
    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = (
        "--disable-background-networking --disable-component-update --disable-sync --disable-extensions "
        "--disable-gpu --disable-quic --no-proxy-server "
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    from PySide6 import QtWebEngineWidgets  # noqa: F401
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    app = _app()
    paths, order = [], []
    html = ('<!doctype html><title>Owned media gate</title><audio src="/owned.mp3" preload="none"></audio>'
            '<a href="/manual.pdf">Owned manual</a>'
            '<script>setTimeout(()=>fetch("/network.mp3?owned=1"),50);</script>').encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            paths.append(self.path)
            body = html if self.path == "/owned.html" else b"owned fixture metadata"
            mime = "text/html; charset=utf-8" if self.path == "/owned.html" else "audio/mpeg"
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def pump():
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def wait(predicate, seconds=15):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            pump()
            if predicate():
                return
            time.sleep(.005)
        raise TimeoutError("owned media browser condition did not complete")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, name="owned-media-browser-http", daemon=True)
    thread.start()
    origin = "http://127.0.0.1:" + str(server.server_port)
    url = origin + "/owned.html"
    widget = MediaCaptureBrowser(allow_test_loopback=True)
    try:
        widget.show()
        navigation = widget.navigate(url)
        if not navigation:
            raise AssertionError("full media browser could not navigate the owned fixture")
        profile, page = widget._profile, widget._page
        off_record, storage_name = profile.isOffTheRecord(), profile.storageName()
        page.destroyed.connect(lambda *_: order.append("page"))
        profile.destroyed.connect(lambda *_: order.append("profile"))
        wait(lambda: any(row.url == origin + "/owned.mp3" and "DOM" in row.evidence for row in widget.candidates)
             and any(row.url == origin + "/network.mp3?owned=1" and
                     any(item.startswith("browser-request:") for item in row.evidence) for row in widget.candidates))
        candidates = widget.candidates
        generation = widget.generation
        before = len(candidates)
        widget.stop()
        widget._on_request((generation, origin + "/late.mp3", url, "ResourceTypeMedia"))
        pump()
        after_stop = len(widget.candidates)
        next_generation = widget.generation
        widget.close_capture()
        wait(lambda: order == ["page", "profile"])
        after_close = len(widget.candidates)
        observed = [row.to_dict() for row in candidates]
        expected = {"dynamic_available": True, "navigation_accepted": True, "dom_media_observed": True,
            "request_media_observed": True, "static_audio_observed": True, "profile_off_record": True,
            "profile_storage_empty": True, "late_generation_ignored": True, "page_before_profile": True,
            "server_thread_stopped": True}
        actual = {"dynamic_available": widget.available, "navigation_accepted": navigation,
            "dom_media_observed": any("DOM" in row.evidence for row in candidates),
            "request_media_observed": any(any(item.startswith("browser-request:") for item in row.evidence)
                                          for row in candidates),
            "static_audio_observed": static_audio, "profile_off_record": off_record,
            "profile_storage_empty": storage_name == "", "late_generation_ignored":
                generation < next_generation and before == after_stop == after_close and
                all(row.url != origin + "/late.mp3" for row in widget.candidates),
            "page_before_profile": order == ["page", "profile"], "server_thread_stopped": False}
    finally:
        widget.close_capture()
        _dispose(widget)
        server.shutdown()
        server.server_close()
        thread.join(5)
        for _ in range(4):
            pump()
    actual["server_thread_stopped"] = not thread.is_alive()
    return _result(expected, actual, fixture_url=url, observer_js_sha256=_sha(_bundle_file(
        "cozone/resources/media_observer.js")), candidates=observed,
        static_candidates=[row.to_dict() for row in static.candidates], request_paths=paths,
        generation_before_stop=generation, generation_after_stop=next_generation,
        count_before_stop=before, count_after_stop=after_stop, count_after_close=after_close,
        destruction_order=order, profile={"off_record": off_record, "storage_name": storage_name},
        actual_widget_class="MediaCaptureBrowser", fixture_scope="Actual private Chromium and loopback fixture only;")


def _motion(_sandbox):
    from PySide6.QtCore import QCoreApplication, QEvent, QObject
    from PySide6.QtWidgets import QWidget
    from ..gui.frame_clock import FrameClock, effective_fps
    from ..gui.motion_policy import MotionPolicy
    app = _app()
    # v0.91 (rename): isolate the motion switch under both its names
    from .legacy_names import LEGACY_REDUCE_MOTION_ENV, REDUCE_MOTION_ENV

    previous = tuple((name, os.environ.pop(name, None))
                     for name in (REDUCE_MOTION_ENV, LEGACY_REDUCE_MOTION_ENV))
    force = app.property("cozone.reduceMotion")
    app.setProperty("cozone.reduceMotion", False)
    holder, window = QObject(), QWidget()
    policy = MotionPolicy({"motion_mode": "full", "animation_fps": 0}, app=app, preference_source=None)
    clock = FrameClock(window, policy, parent=holder, allow_offscreen=True)
    callbacks, snapshots, token = [], {}, [None]

    def pump():
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def settle(seconds=.05):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            pump()
            time.sleep(.002)

    def tick(at):
        callbacks.append(at)
        snapshots.setdefault("active", clock.diagnostics())
        if len(callbacks) >= 3:
            clock.update_active(token[0], False)

    try:
        token[0] = clock.subscribe(tick)
        window.show()
        _pump(lambda: len(callbacks) >= 3, 5)
        snapshots["inactive"] = clock.diagnostics()
        before_inactive = len(callbacks)
        settle()
        inactive = len(callbacks) == before_inactive and not clock.diagnostics()["running"]
        window.hide()
        clock.update_active(token[0], True)
        settle()
        snapshots["hidden"] = clock.diagnostics()
        hidden = len(callbacks) == before_inactive and not snapshots["hidden"]["timer_active"]
        policy.set_preferences("reduced", 0)
        window.show()
        settle()
        snapshots["reduced"] = clock.diagnostics()
        reduced = len(callbacks) == before_inactive and not snapshots["reduced"]["running"]
        policy.set_preferences("full", 0)
        _pump(lambda: len(callbacks) > before_inactive, 5)
        clock.update_active(token[0], True)
        snapshots["before_destroy"] = clock.diagnostics()
        window.deleteLater()
        pump()
        snapshots["closed"] = clock.diagnostics()
        closed_count = len(callbacks)
        settle()
        closed = snapshots["closed"]
        expected = {"actual_frame_callbacks": True, "automatic_refresh_mapping": True, "explicit_60_cap": True,
            "hidden_idle": True, "reduced_idle": True, "inactive_idle": True, "destroyed_owner_closed": True,
            "presentation_fps_measured": False}
        actual = {"actual_frame_callbacks": len(callbacks) >= 3,
            "automatic_refresh_mapping": effective_fps(240, 0) == 240,
            "explicit_60_cap": effective_fps(240, 60) == 60, "hidden_idle": hidden,
            "reduced_idle": reduced, "inactive_idle": inactive,
            "destroyed_owner_closed": closed["reason"] == "closed" and not closed["running"] and
                not closed["timer_active"] and not closed["pending_native"] and closed["subscriber_count"] == 0
                and len(callbacks) == closed_count,
            "presentation_fps_measured": any(row["presentation_fps_measured"] for row in snapshots.values())}
        result = _result(expected, actual, snapshots=snapshots, callback_times=callbacks,
            callback_intervals=[b - a for a, b in zip(callbacks, callbacks[1:], strict=False)],
            effective_rates={"automatic_240": effective_fps(240, 0), "limited_60": effective_fps(240, 60)},
            count_before_idle=before_inactive, count_after_close=closed_count, force_inputs_controlled=True,
            fixture_scope="Owned offscreen Qt scheduling/lifetime only, not physical presentation FPS.")
    finally:
        clock.close()
        policy.close()
        for name, value in previous:
            if value is not None:
                os.environ[name] = value
        app.setProperty("cozone.reduceMotion", force)
        import shiboken6
        if shiboken6.isValid(window):
            _dispose(window)
        holder.deleteLater()
        pump()
    return result


def _media_transfer(sandbox):
    from .resource_media_transfer_selfcheck import run_transfer_case
    return run_transfer_case(sandbox)


def _music_collection(sandbox):
    from .resource_aggregation_selfcheck import run_music_case
    return run_music_case(sandbox)


def _ebook_collection(sandbox):
    from .resource_aggregation_selfcheck import run_ebook_case
    return run_ebook_case(sandbox)


def _connection_session_download(sandbox):
    from .resource_connection_selfcheck import run_connection_case
    return run_connection_case(sandbox)


def _collection_direct_download(sandbox):
    from .resource_direct_selfcheck import run_collection_direct_download_case
    return run_collection_direct_download_case(sandbox)


_IMPLEMENTATIONS = dict(zip(CASES, (_catalog, _native_core, _parse_cli, _parse_supervision,
    _resource_ui, _subtitles, _favorites, _bt_removed, _browser,
    _media_discovery, _media_browser, _motion, _media_transfer, _music_collection, _ebook_collection,
    _connection_session_download, _collection_direct_download),
    strict=True))


def worker_main():
    case = ""
    try:
        raw = getattr(sys.stdin, "buffer", sys.stdin).read(MAX_REQUEST + 1)
        case, sandbox = _request(raw)
        variant = _variant()
        from .. import __version__
        expected, actual, observations = _IMPLEMENTATIONS[case](sandbox)
        report = {"schema": SCHEMA, "version": __version__, "variant": variant, "case": case,
                  "status": "passed", "expected": expected, "actual": actual, "observations": observations}
        code = 0
    except Exception as exc:
        report = {"schema": SCHEMA, "case": case, "status": "failed",
                  "error": (type(exc).__name__ + ": " + str(exc))[:400]}
        code = 2
    print(json.dumps(report, ensure_ascii=True, allow_nan=False), flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(worker_main())
