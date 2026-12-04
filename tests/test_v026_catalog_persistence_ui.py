"""T: confirmed public catalogs survive real UI confirmation and reopen.

Real MainWindow, ResourceStore, FnWorker signals and QDialog previews are used.
The only catalog transport is an in-memory candidate; conftest/runner isolate all
profile paths, and no public source, account or browser profile is contacted.
"""
from __future__ import annotations

import copy
from dataclasses import replace
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from cozone.core.resource_models import ApiMapping, Catalog, ResourceHit, ResourceSource


@pytest.fixture(scope="module")
def app(request):
    from tests import qt_helpers
    return qt_helpers.qapp(request)


def _pump(app, predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(.003)
    return bool(predicate())


@pytest.fixture
def windows(app, fresh_appdata, monkeypatch, tmp_path):
    from PySide6.QtCore import QCoreApplication, QEvent, QTimer
    from cozone import __version__
    from cozone.core import resource_store
    from cozone.core.settings import Settings
    from cozone.gui.bt_notice import NOTICE_VERSION
    from cozone.gui.main_window import MainWindow

    store_class = resource_store.ResourceStore
    path = tmp_path / "confirmed-catalog.sqlite3"
    observer = store_class(path)
    monkeypatch.setattr(resource_store, "ResourceStore", lambda: store_class(path))
    owned = []
    sequence = []

    def close(window):
        if window not in owned:
            return
        owned.remove(window)
        # Exercise the production cleanup, including its resource/store closure.
        # Avoid app.quit() so another owned MainWindow can reopen the same DB.
        window._shutdown()
        window.hide()
        for timer in window.findChildren(QTimer):
            timer.stop()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()

    def open_window():
        sequence.append(len(sequence))
        settings = Settings(out_dir=str(tmp_path / f"downloads-{len(sequence)}"), max_tasks=0,
            check_updates=False, auto_update_kernel=False, health_probe=False, health_probe_scope="off",
            watch_clipboard=False, restore_tasks=False, sub_auto_hours=0, use_system_proxy=False,
            auto_retry=0, min_free_gb=0, tray_notify=False, minimize_to_tray=False,
            bt_dht=False, bt_lsd=False, bt_upnp=False, bt_pex=False, bt_keep_awake=False,
            bt_pick_files=False, bt_notice_ack=NOTICE_VERSION,
            last_seen_version=__version__, onboarding_state="done")
        window = MainWindow(settings)
        owned.append(window)
        window._set_paused(True)
        assert window.set_workspace("resources")
        app.processEvents()
        return window

    yield SimpleNamespace(open=open_window, close=close, store=observer,
                          path=path, store_class=store_class)
    for window in list(owned):
        close(window)
    observer.close()


def _candidate_fixture(builtin):
    from cozone.core.resource_rules import additional_source_ids

    additional_ids = set(additional_source_ids())
    legacy = tuple(source for source in builtin.sources if source.id not in additional_ids)
    additional = tuple(source for source in builtin.sources if source.id in additional_ids)
    assert len(legacy) >= 2
    shared, removed = legacy[:2]
    changed = replace(shared, search_url="https://confirmed.invalid/search?q={keyword}&p={page}",
        division="<section class=confirmed>", next_page="confirmed-next", is_api=True,
        api=ApiMapping(list_path="payload.entries", title_field="confirmed_title",
                       hash_field="confirmed_hash", id_field="confirmed_id", page_size=37),
        web2="FALSE", note="explicitly confirmed fixture rules")
    public = tuple(changed if source.id == shared.id else source
                   for source in legacy if source.id != removed.id)
    custom = ResourceSource("owned-custom", "retained custom",
        "https://custom.invalid/search?q={keyword}", enabled=False, division="custom-division")
    metadata = dict(version="v-next-fixture", respool_sha256="1" * 64,
                    api_mapping_sha256="2" * 64, online_source_availability="unknown")
    return SimpleNamespace(shared=shared, removed=removed, changed=changed,
                           legacy=legacy, additional=additional,
                           additional_ids=tuple(source.id for source in additional),
                           public=public, custom=custom, candidate=Catalog(public, metadata))


def _stage_candidate(app, window, monkeypatch, candidate, path):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QDialog
    from cozone.core import resource_catalog_update
    from cozone.gui.qthreads import FnWorker
    from cozone.gui.resource_sources_dialog import ResourceSourcesDialog

    calls = []
    def refresh(*, stop, deadline, fetcher):
        calls.append(dict(thread=threading.current_thread(), deadline=deadline, fetcher=fetcher))
        assert threading.current_thread() is not threading.main_thread()
        assert not stop() and 0 < deadline - time.monotonic() <= 15
        return candidate
    monkeypatch.setattr(resource_catalog_update, "refresh_catalog", refresh)
    widget = window._resource_search_widget
    before = path.read_bytes()
    widget.sync_public_catalog()
    assert isinstance(widget._catalog_worker, FnWorker)
    assert _pump(app, lambda: widget._catalog_preview is not None and widget._catalog_worker is None), widget.status.text()
    preview = widget._catalog_preview
    assert isinstance(preview, ResourceSourcesDialog) and isinstance(preview, QDialog)
    assert preview.windowModality() == Qt.NonModal and preview.isVisible()
    assert len(calls) == 1 and calls[0]["fetcher"] is None
    assert path.read_bytes() == before, "preview must not persist rules before explicit confirmation"
    return preview


def test_confirmed_catalog_rules_switches_deletions_custom_and_new_builtin_survive_reopen(windows, app, monkeypatch):
    from PySide6.QtCore import QTimer, Qt
    from cozone.core import resource_rules
    from cozone.gui import resource_search_dialog

    builtin = resource_rules.load_builtin_catalog()
    fixture = _candidate_fixture(builtin)
    old = tuple(replace(source, enabled=False) if source.id == fixture.shared.id else source
                for source in builtin.sources) + (fixture.custom,)
    windows.store.save_sources(old)
    window = windows.open()
    widget = window._resource_search_widget
    window.input.setPlainText("capture text survives catalog confirmation")
    window._youtube_subtitle_choice = {"languages": ["en", "ja"], "download": True}
    capture_options = copy.deepcopy(window._youtube_subtitle_choice)
    preview = _stage_candidate(app, window, monkeypatch, fixture.candidate, windows.path)
    staged = {source.id: source for source in preview.sources}
    assert staged[fixture.custom.id] == fixture.custom
    assert fixture.removed.id not in staged
    assert staged[fixture.shared.id] == replace(fixture.changed, enabled=False)
    assert windows.store.catalog_state() == (old, None)
    preview.accept()
    saved, marker = windows.store.catalog_state()
    by_id = {source.id: source for source in saved}
    assert by_id[fixture.shared.id] == replace(fixture.changed, enabled=False)
    assert by_id[fixture.custom.id] == fixture.custom and fixture.removed.id not in by_id
    assert marker["version"] == fixture.candidate.metadata["version"]
    assert set(marker["source_ids"]) == {source.id for source in fixture.public}
    assert fixture.custom.id not in marker["source_ids"]
    assert set(marker["baseline_builtin_ids"]) == {source.id for source in fixture.legacy}
    assert len(fixture.legacy) == 28 and len(fixture.additional) == 7
    assert all(by_id[source.id] == source for source in fixture.additional)
    assert tuple(widget.controller.sources) == tuple(widget.source_model.sources) == saved
    assert window.input.toPlainText() == "capture text survives catalog confirmation"
    assert window._youtube_subtitle_choice == capture_options and not window.sched.tasks

    # Exercise ordinary source management with a real modal QDialog. A callback
    # failure is captured and the dialog always accepts, so it cannot hang Qt.
    original_dialog = resource_search_dialog.ResourceSourcesDialog
    callback_errors, observed = [], []
    def source_dialog(*args, **kwargs):
        dialog = original_dialog(*args, **kwargs)
        def toggle_and_accept():
            try:
                observed.append(dialog.isVisible())
                row = next(i for i, source in enumerate(dialog.sources) if source.id == fixture.shared.id)
                assert dialog.model.setData(dialog.model.index(row, 0), Qt.Checked, Qt.CheckStateRole)
            except BaseException as error:
                callback_errors.append(error)
            finally:
                dialog.accept()
        QTimer.singleShot(0, toggle_and_accept)
        return dialog
    monkeypatch.setattr(resource_search_dialog, "ResourceSourcesDialog", source_dialog)
    widget.manage_sources()
    assert observed == [True] and not callback_errors
    enabled_saved, unchanged_marker = windows.store.catalog_state()
    assert unchanged_marker == marker
    assert next(source for source in enabled_saved if source.id == fixture.shared.id).enabled
    windows.close(window)

    new_builtin = ResourceSource("owned-new-builtin", "new software builtin",
        "https://new-builtin.invalid/search?q={keyword}", division="new-builtin-division")
    upgraded = Catalog(builtin.sources + (new_builtin,), dict(builtin.metadata), builtin.warnings)
    monkeypatch.setattr(resource_rules, "load_builtin_catalog", lambda: upgraded)
    reopened = windows.open()
    reopened_widget = reopened._resource_search_widget
    current = {source.id: source for source in reopened_widget.controller.sources}
    assert current[fixture.shared.id] == replace(fixture.changed, enabled=True)
    assert current[fixture.shared.id].api == fixture.changed.api
    assert current[fixture.shared.id].division == fixture.changed.division
    assert fixture.removed.id not in current
    assert current[new_builtin.id] == new_builtin and current[fixture.custom.id] == fixture.custom
    assert all(current[source.id] == source for source in fixture.additional)
    assert reopened_widget._catalog.metadata["version"] == fixture.candidate.metadata["version"]
    assert reopened_widget._source_provenance == marker
    assert windows.store.catalog_state() == (enabled_saved, marker)
    assert tuple(reopened_widget.controller.sources) == tuple(reopened_widget.source_model.sources)


@pytest.mark.parametrize("failure", ["marker_write", "controller_apply"])
def test_confirmed_catalog_ui_failure_restores_actual_sources_and_marker(windows, app, monkeypatch, failure):
    from cozone.core.resource_rules import load_builtin_catalog
    from cozone.core.resource_store import make_catalog_provenance

    builtin = load_builtin_catalog()
    fixture = _candidate_fixture(builtin)
    marker = make_catalog_provenance(builtin.sources, builtin.sources, {"version": "before-fixture"},
                                     additional_ids=fixture.additional_ids)
    old_saved = builtin.sources + (fixture.custom,)
    windows.store.save_catalog(old_saved, marker)
    window = windows.open()
    widget = window._resource_search_widget
    old_ui = tuple(widget.controller.sources)
    original_state = windows.store.catalog_state()
    applied = []
    if failure == "marker_write":
        # The source replacement happens first inside the same SQLite transaction;
        # rejecting its marker proves the actual DB restores both pieces.
        with sqlite3.connect(windows.path) as db:
            db.execute("""CREATE TRIGGER refuse_ui_catalog_marker BEFORE INSERT ON resource_metadata
                WHEN instr(NEW.data, '"version":"v-next-fixture"') > 0
                BEGIN SELECT RAISE(ABORT, 'owned marker write failure'); END""")
    else:
        original_set = widget.controller.set_sources
        def set_sources(sources):
            sources = tuple(sources)
            applied.append(sources)
            if sources != old_ui:
                raise RuntimeError("owned controller apply failure")
            return original_set(sources)
        monkeypatch.setattr(widget.controller, "set_sources", set_sources)
    preview = _stage_candidate(app, window, monkeypatch, fixture.candidate, windows.path)
    preview.accept()
    assert "应用失败" in widget.status.text() and "已保留原有源" in widget.status.text()
    assert windows.store.catalog_state() == original_state == (old_saved, marker)
    assert tuple(widget.controller.sources) == tuple(widget.source_model.sources) == old_ui
    assert widget._source_provenance == marker
    if failure == "controller_apply":
        assert len(applied) == 2 and applied[-1] == old_ui
    windows.close(window)
    reopened = windows.open()
    assert tuple(reopened._resource_search_widget.controller.sources) == old_ui
    assert reopened._resource_search_widget._source_provenance == marker
    assert windows.store.catalog_state() == original_state


def test_damaged_catalog_provenance_is_visible_and_ui_never_overwrites_it(windows, app, monkeypatch):
    from cozone.core import resource_catalog_update
    from cozone.core.resource_rules import load_builtin_catalog
    from cozone.core.resource_store import make_catalog_provenance
    from cozone.gui import resource_search_dialog

    builtin = load_builtin_catalog()
    fixture = _candidate_fixture(builtin)
    marker = make_catalog_provenance(fixture.public, builtin.sources, fixture.candidate.metadata,
                                     additional_ids=fixture.additional_ids)
    windows.store.save_catalog(fixture.public + (fixture.custom,), marker)
    with sqlite3.connect(windows.path) as db:
        db.execute("UPDATE resource_metadata SET data=?", ("{owned malformed provenance",))
    before = windows.path.read_bytes()
    window = windows.open()
    widget = window._resource_search_widget
    assert widget.property("resourceStoreError")
    assert "原文件未改写" in widget.status.text()
    assert tuple(widget.controller.sources) == builtin.sources
    monkeypatch.setattr(resource_catalog_update, "refresh_catalog",
        lambda **_kwargs: pytest.fail("damaged provenance started catalog work"))
    monkeypatch.setattr(resource_search_dialog, "ResourceSourcesDialog",
        lambda *_args, **_kwargs: pytest.fail("damaged provenance opened a write dialog"))
    widget.sync_public_catalog()
    assert widget._catalog_worker is None and "修复后可同步" in widget.status.text()
    widget.manage_sources()
    assert "修复后可保存" in widget.status.text()
    assert windows.path.read_bytes() == before
    with pytest.raises(ValueError):
        windows.store.catalog_state()
    assert windows.path.read_bytes() == before


def test_fault_snapshot_keeps_rows_and_blocks_new_search_and_source_reads(windows, app, monkeypatch):
    import json

    from PySide6.QtCore import QItemSelectionModel
    from PySide6.QtWidgets import QFileDialog
    from cozone.core.bt_policy import override_bt_enabled
    from cozone.core.resource_rules import load_builtin_catalog

    builtin = load_builtin_catalog()
    override_bt_enabled(True)
    windows.store.save_sources(builtin.sources)
    window = windows.open()
    widget = window._resource_search_widget
    before = windows.path.read_bytes()
    hit = ResourceHit(builtin.sources[0].id, "owned retained result",
        "magnet:?xt=urn:btih:" + "9" * 40, detail_url="https://owned.invalid/detail",
        sources=(builtin.sources[0].id,))
    statuses = {source.id: dict(state="finished", page=1, count=int(source.id == hit.source_id),
                               error="", has_more=False) for source in builtin.sources}
    snapshot = dict(state="finished", generation=0, keyword="owned", hits=(hit,), total_loaded=1,
                    truncated=False, filter_error="", filtering=False, sources=statuses)
    expected_keys = {"state", "generation", "keyword", "hits", "total_loaded", "truncated",
                     "filter_error", "filtering", "sources"}
    assert set(snapshot) == expected_keys and "error" not in snapshot
    widget.controller.changed.emit(snapshot)
    assert _pump(app, lambda: widget.model.rowCount() == 1)
    selection = widget.table.selectionModel()
    selection.select(widget.model.index(0, 0), QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
    selection.setCurrentIndex(widget.model.index(0, 0), QItemSelectionModel.NoUpdate)
    widget.keyword.setText("owned")
    assert widget.enrich_button.isEnabled() and widget.enrich_action.isEnabled()
    assert hasattr(widget, "download_requested") and widget.download_queue_button is not None
    monkeypatch.setattr(window.sched, "admit", lambda *_a, **_kw: pytest.fail("fault admitted a task"))
    monkeypatch.setattr(widget.controller, "start", lambda *_a, **_kw: pytest.fail("fault restarted search"))
    monkeypatch.setattr(widget.controller, "resolve_source_links",
                        lambda *_a, **_kw: pytest.fail("fault submitted source reading"))
    cause = "owned resource child cleanup did not confirm process exit"
    fault = dict(snapshot, state="fault", filter_error=cause)
    original_fault = copy.deepcopy(fault)
    widget.controller.changed.emit(fault)
    assert _pump(app, lambda: widget._controller_fault and not widget.start_button.isEnabled())
    assert fault == original_fault and set(fault) == expected_keys
    assert all(set(status) == {"state", "page", "count", "error", "has_more"}
               for status in fault["sources"].values())
    assert widget.model.hits == (hit,) and widget.model.rowCount() == 1
    assert "清理未确认，已停止" in widget.status.text() and cause in widget.status.text()
    assert not widget.enrich_button.isEnabled() and not widget.enrich_action.isEnabled()
    assert not widget.download_queue_button.isEnabled(), "a retained result must not admit from a faulted search"
    assert not widget.catalog_sync_action.isEnabled()
    assert widget.copy_button.isEnabled() and widget.export_button.isEnabled()
    widget.read_source_links()
    assert "未开始" in widget.status.text()
    widget.sync_public_catalog(fetcher=lambda *_a, **_kw: pytest.fail("fault started catalog fetch"))
    assert widget._catalog_worker is None and "未开始" in widget.status.text()
    app.clipboard().setText("owned before copy")
    widget.copy_selected()
    assert app.clipboard().text() == hit.magnet
    destination = windows.path.with_name("retained-resources.json")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_kw: (str(destination), "JSON (*.json)"))
    widget.export_selected()
    exported = json.loads(destination.read_text("utf-8"))
    assert exported["links_redacted"] and len(exported["hits"]) == 1
    assert exported["hits"][0]["magnet"] == hit.magnet
    widget.start_search()
    app.processEvents()
    assert not window.sched.tasks
    assert widget.model.hits == (hit,) and widget.model.rowCount() == 1
    assert "清理未确认，已停止" in widget.status.text() and cause in widget.status.text()
    assert windows.path.read_bytes() == before and windows.store.sources() == builtin.sources
