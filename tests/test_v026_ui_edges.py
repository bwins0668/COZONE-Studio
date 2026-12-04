"""Search-only resource catalog and saved-store edge regressions.

The former resource-to-BT download/admission cases were retired in v0.26.2;
Git retains them. These three mixed-module catalog/store cases remain active.
Only isolated test profiles and synthetic resources are used.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from cozone.core.resource_models import MAX_SOURCES, ResourceSource



@pytest.fixture(scope="module")
def app(request):
    from tests import qt_helpers
    return qt_helpers.qapp(request)


@pytest.fixture
def window(app, monkeypatch, tmp_path):
    from PySide6.QtCore import QCoreApplication, QEvent, QTimer
    from cozone.core.settings import Settings
    from cozone.gui.main_window import MainWindow

    settings = Settings.load()
    settings.out_dir = str(tmp_path / "downloads")
    settings.restore_tasks = settings.check_updates = settings.watch_clipboard = False
    settings.auto_update_kernel = False
    settings.onboarding_state = "done"
    settings.max_tasks = 0
    result = MainWindow(settings)
    result._set_paused(True)
    yield result
    result._quitting = result._quit_force = True
    result.close()
    for timer in result.findChildren(QTimer):
        timer.stop()
    result.deleteLater()
    app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_real_main_window_reconciles_builtin_switches_and_custom_without_rewriting_store(window, monkeypatch, tmp_path):
    from cozone.core import resource_store
    from cozone.core.resource_rules import load_builtin_catalog

    catalog = load_builtin_catalog()
    current = catalog.sources[0]
    old = replace(current, enabled=False, search_url="https://old.invalid/q/{keyword}")
    custom = ResourceSource("custom-fixture", "custom retained", "https://custom.invalid/q/{keyword}", enabled=False)
    path = tmp_path / "resources.sqlite3"
    saved = resource_store.ResourceStore(path)
    saved.save_sources((old, custom))
    before = path.read_bytes()
    cls = resource_store.ResourceStore
    monkeypatch.setattr(resource_store, "ResourceStore", lambda: cls(path))
    monkeypatch.setattr(cls, "save_sources", lambda *_: pytest.fail("opening resource workspace rewrote saved rules"))
    assert window.set_workspace("resources")
    widget = window._resource_search_widget
    sources = {source.id: source for source in widget.controller.sources}
    assert set(source.id for source in catalog.sources) <= set(sources)
    assert sources[current.id] == replace(current, enabled=False)
    assert sources[custom.id] == custom
    assert tuple(widget.controller.sources) == tuple(widget.source_model.sources)
    assert path.read_bytes() == before


def test_source_merge_limit_is_visible_and_saved_custom_rules_are_not_erased(window, monkeypatch, tmp_path):
    from cozone.core import resource_store
    from cozone.core.resource_rules import load_builtin_catalog
    catalog = load_builtin_catalog()
    custom = tuple(ResourceSource(f"custom-{i}", f"custom {i}", "https://custom.invalid/{keyword}")
                   for i in range(MAX_SOURCES))
    path = tmp_path / "resources.sqlite3"
    store = resource_store.ResourceStore(path)
    store.save_sources(custom)
    before = path.read_bytes()
    cls = resource_store.ResourceStore
    monkeypatch.setattr(resource_store, "ResourceStore", lambda: cls(path))
    assert window.set_workspace("resources")
    widget = window._resource_search_widget
    assert len(widget.controller.sources) == MAX_SOURCES
    assert widget.property("resourceSourcesOmitted") == len(catalog.sources)
    assert "暂未显示" in widget.status.text()
    assert path.read_bytes() == before and store.sources() == custom
    widget.manage_sources()
    assert "整理后可保存" in widget.status.text()
    widget.sync_public_catalog(fetcher=lambda *_a, **_kw: pytest.fail("overflow started a catalog fetch"))
    assert "无法替换规则" in widget.status.text()
    assert path.read_bytes() == before and store.sources() == custom


def test_damaged_resource_store_remains_unchanged_and_error_visible(window, monkeypatch, tmp_path):
    from cozone.core import resource_store
    from cozone.core.resource_rules import load_builtin_catalog
    path = tmp_path / "resources.sqlite3"
    damaged = b"existing foreign or damaged database; do not replace\x00"
    path.write_bytes(damaged)
    cls = resource_store.ResourceStore
    monkeypatch.setattr(resource_store, "ResourceStore", lambda: cls(path))
    assert window.set_workspace("resources")
    widget = window._resource_search_widget
    assert tuple(widget.controller.sources) == load_builtin_catalog().sources
    assert widget.property("resourceStoreError") and "原文件未改写" in widget.status.text()
    assert path.read_bytes() == damaged
