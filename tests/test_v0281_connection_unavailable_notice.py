"""Unavailable private browser errors must remain visible in the real Main UI.

No WebEngine is loaded and no profile or HTTP request is created in these
fixtures. The genuine BrowserWidget takes its actual unavailable branch.
"""
from __future__ import annotations

import sys

from PySide6.QtCore import Qt

from cozone.core.collection_connection import connection_presets
from cozone.gui import collection_connection_browser as browser_module
from cozone.gui.collection_connection_dialog import CollectionConnectionManager
from tests.test_v0281_collection_connection_manager import spin
from tests.test_v028_main_collections import app, pump, window, workspace


MESSAGE = "浏览器连接组件不可用，请使用完整版；公开来源的普通下载不受影响。"


def test_real_unavailable_browser_emits_a_fixed_notice_after_synchronous_close(app, monkeypatch, og_tmp):
    monkeypatch.setattr(browser_module, "browser_available", lambda: False)
    created = []
    imports_before = {name for name in sys.modules if name.startswith("PySide6.QtWebEngine")}

    def factory(preset, parent=None):
        value = browser_module.BrowserConnectionWidget(preset, parent)
        created.append(value)
        return value

    manager = CollectionConnectionManager(browser_factory=factory)
    notices = []
    manager.notice.connect(notices.append)
    try:
        request = manager.open_source(kind="ebooks", provider_id=connection_presets("ebooks")[0].id)
        spin(lambda: bool(created))
        assert notices == [MESSAGE]
        assert created[0]._closed and created[0]._profile is None and created[0]._page is None
        assert not manager._dialogs[request].isVisible()
        assert not manager._sessions and not manager._jobs and not manager._channels
        assert not list(og_tmp.iterdir())
        assert {name for name in sys.modules if name.startswith("PySide6.QtWebEngine")} == imports_before
    finally:
        manager.close()
        spin(lambda: manager.physical_active_count == 0)
        manager.deleteLater()
        pump()


def test_real_main_shows_the_unavailable_notice_when_the_source_dialog_hides(window, monkeypatch):
    monkeypatch.setattr(browser_module, "browser_available", lambda: False)
    workspace(window, "ebooks")
    preset = connection_presets("ebooks")[0]
    history_before = len(window.notices.history)
    assert window._open_collection_connection("ebooks", preset.id)
    manager = window._collection_connection_manager
    spin(lambda: any(dialog.status.text() == MESSAGE for dialog in manager._dialogs.values()))
    pump()
    assert window.notices.label.text() == MESSAGE
    assert window.notices.label.textFormat() == Qt.TextFormat.PlainText
    assert window.notices.isVisibleTo(window)
    assert [row[2] for row in window.notices.history[history_before:]].count(MESSAGE) == 1
    assert not window.sched.tasks and not manager._jobs and not manager._channels
    assert not any(dialog.isVisible() for dialog in manager._dialogs.values())
    assert manager.physical_active_count == 0


def test_factory_failure_never_exposes_its_exception_or_silences_the_notice(app):
    canary = "do-not-render-private-error-detail"

    def unavailable(*args, **kwargs):
        raise ImportError(canary)

    manager = CollectionConnectionManager(browser_factory=unavailable)
    notices = []
    manager.notice.connect(notices.append)
    try:
        request = manager.open_source(kind="ebooks", provider_id=connection_presets("ebooks")[0].id)
        spin(lambda: manager._dialogs[request].status.text() == MESSAGE)
        assert notices == [MESSAGE]
        assert canary not in str(notices)
        assert manager._dialogs[request].isVisible()
        assert not manager._sessions and not manager._jobs and not manager._channels
    finally:
        manager.close()
        spin(lambda: manager.physical_active_count == 0)
        manager.deleteLater()
        pump()
