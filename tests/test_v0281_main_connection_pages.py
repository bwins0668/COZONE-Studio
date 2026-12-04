"""Actual lazily constructed collection pages route fixed presets to Main.

Only the login manager is a RAM double. No source search, browser, account,
provider metadata fetch or download is requested by these entry-point cases.
"""
from __future__ import annotations

import importlib
import sys

import pytest
from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest

from tests.test_v0281_main_connections import (  # noqa: F401
    RamConnectionManager, app, connected_window, pump, window,
)


def _import_actual_modules(monkeypatch, names):
    # Importing a replacement also overwrites its parent's child attribute.
    # Save every binding before any import can change another listed module.
    # For a missing binding, setattr records its absence and undo removes the
    # temporary placeholder instead of leaving either None or a stale module.
    for name in names:
        parent_name, child = name.rsplit(".", 1)
        parent = importlib.import_module(parent_name)
        monkeypatch.setattr(parent, child, vars(parent).get(child), raising=False)
    for name in names:
        monkeypatch.delitem(sys.modules, name, raising=False)
        importlib.import_module(name)


def test_actual_source_dialog_routes_to_main_only_after_rejection_without_saving(connected_window, monkeypatch):  # noqa: F811
    value = connected_window
    _import_actual_modules(monkeypatch, ("cozone.core.aggregation_sources", "cozone.gui.aggregation_controller",
                                         "cozone.gui.music_workspace", "cozone.gui.aggregation_sources_dialog"))
    page = value.set_workspace("music")
    store = value._collection_store_obj()
    monkeypatch.setattr(store, "save", lambda *_args, **_kwargs: pytest.fail("Connection entry must not save sources"))
    actual_class = importlib.import_module("cozone.gui.aggregation_sources_dialog").AggregationSourcesDialog
    routed_after_close = []
    original_open = RamConnectionManager.open_source

    def checked_open(manager, *args, **kwargs):
        routed_after_close.append(value._collection_source_dialog is None)
        return original_open(manager, *args, **kwargs)

    monkeypatch.setattr(RamConnectionManager, "open_source", checked_open)

    def click_entry():
        dialog = value._collection_source_dialog
        assert isinstance(dialog, actual_class)
        assert dialog.connect_button.isVisible() and dialog.connect_button.isEnabled()
        QTest.mouseClick(dialog.connect_button, Qt.LeftButton)

    QTimer.singleShot(0, click_entry)
    assert value._open_collection_sources("music") is False  # Rejected to enter the separate picker.
    pump()
    assert routed_after_close == [True]
    manager = RamConnectionManager.instances[0]
    assert manager.requests == [("music", "", 1)]
    assert value._collection_connection_request.entry.widget is page
    assert not manager.previews and not manager.creates and not value.sched.tasks
