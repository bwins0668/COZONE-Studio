"""Real search UI confirmation/reopen keeps saved and supplementary source rules."""
from __future__ import annotations

from dataclasses import replace
import threading
import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core.resource_models import Catalog, ResourceSource
from cozone.core.resource_rules import additional_source_ids, load_builtin_catalog
from cozone.core.resource_store import ResourceStore
from cozone.gui.resource_search_dialog import ResourceSearchWidget
from tests.test_v026_resource_ui import _process_gui_events


def pump(condition, timeout=5):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        _process_gui_events(QApplication.instance())
        if condition():
            return True
        time.sleep(.005)
    return condition()


@pytest.fixture(scope='module', autouse=True)
def app():
    value = QApplication.instance() or QApplication([])
    yield value
    _process_gui_events(value)


@pytest.fixture
def widgets():
    owned = []
    def make(store):
        value = ResourceSearchWidget(store=store)
        owned.append(value)
        return value
    yield make
    for value in owned:
        value.shutdown()
        assert value.wait_for_shutdown(2000)
        assert value.controller.shutdown(2000)
        value.deleteLater()
    _process_gui_events(QApplication.instance())


def legacy_sources():
    additions = set(additional_source_ids())
    return tuple(source for source in load_builtin_catalog().sources if source.id not in additions)


def test_open_search_workspace_preserves_old_sources_without_implicit_persistence(og_tmp, widgets):
    legacy = legacy_sources()
    custom = ResourceSource('owned-custom', 'Saved custom', 'https://owned.example/search?q={keyword}', enabled=False)
    saved = (replace(legacy[0], enabled=False), *legacy[1:], custom)
    store = ResourceStore(og_tmp / 'sources.sqlite3')
    store.save_sources(saved)
    widget = widgets(store)
    displayed = {source.id: source for source in widget.source_model.sources}
    assert set(source.id for source in saved) <= displayed.keys()
    assert set(additional_source_ids()) <= displayed.keys()
    assert displayed[custom.id] == custom and displayed[legacy[0].id].enabled is False
    assert store.sources() == saved and widget.controller.state == 'idle'


def test_explicit_public_confirmation_and_reopen_keep_additional_and_custom_sources(og_tmp, widgets, monkeypatch):
    from cozone.core import resource_catalog_update

    legacy = legacy_sources()
    custom = ResourceSource('owned-custom', 'Saved custom', 'https://owned.example/search?q={keyword}', enabled=False)
    store = ResourceStore(og_tmp / 'sources.sqlite3')
    store.save_sources((replace(legacy[0], enabled=False), *legacy[1:], custom))
    widget = widgets(store)
    before = store.sources()
    additions = {source.id: source for source in widget.source_model.sources if source.id in additional_source_ids()}
    extra_public = ResourceSource('owned-public', 'Owned public', 'https://public.example/search?q={keyword}')
    candidate = Catalog((legacy[0], *legacy[2:], extra_public), {'version': 'owned-public-v1'})
    calls = []
    def refresh(**kwargs):
        assert threading.current_thread() is not threading.main_thread()
        calls.append(True)
        return candidate
    monkeypatch.setattr(resource_catalog_update, 'refresh_catalog', refresh)
    widget.sync_public_catalog()
    assert pump(lambda: widget._catalog_preview is not None and widget._catalog_worker is None)
    assert calls == [True] and store.sources() == before
    widget._catalog_preview.accept()
    _process_gui_events(QApplication.instance())
    saved, provenance = store.catalog_state()
    saved_by_id = {source.id: source for source in saved}
    assert all(saved_by_id[key] == value for key, value in additions.items())
    assert saved_by_id[custom.id] == custom and saved_by_id[legacy[0].id].enabled is False
    assert legacy[1].id not in saved_by_id
    assert set(provenance['baseline_builtin_ids']) == {source.id for source in legacy}
    assert not set(additional_source_ids()) & set(provenance['source_ids'])
    widget.shutdown()
    assert widget.controller.shutdown(2000)
    store.close()
    reopened_store = ResourceStore(og_tmp / 'sources.sqlite3')
    reopened = widgets(reopened_store)
    reopened_by_id = {source.id: source for source in reopened.source_model.sources}
    assert reopened_by_id[custom.id] == custom and legacy[1].id not in reopened_by_id
    assert all(reopened_by_id[key] == value for key, value in additions.items())
    assert reopened_by_id[legacy[0].id].enabled is False


def test_full_saved_custom_catalog_blocks_replacement_without_dropping_sources(og_tmp, widgets, monkeypatch):
    from cozone.core import resource_catalog_update

    saved = tuple(ResourceSource(f'custom-{i}', f'Saved {i}',
        f'https://owned.example/search/{i}?q={{keyword}}', enabled=bool(i % 2)) for i in range(64))
    store = ResourceStore(og_tmp / 'sources.sqlite3')
    store.save_sources(saved)
    widget = widgets(store)
    assert widget.source_model.sources == saved
    assert widget.property('resourceSourcesOmitted')
    monkeypatch.setattr(resource_catalog_update, 'refresh_catalog', lambda **kwargs: pytest.fail('no replacement request'))
    widget.sync_public_catalog()
    assert store.sources() == saved and widget._catalog_worker is None
    assert '上限' in widget.status.text()
