"""StudioWindow integration for Live fullscreen and playback lifecycle."""
from __future__ import annotations

import pytest
from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import QWidget

from tests.qt_helpers import qapp as _shared_qapp


@pytest.fixture
def qapp(request):
    return _shared_qapp(request)


class FakeLivePage(QWidget):
    fullscreen_requested = Signal(bool)

    def __init__(self, _host, parent=None):
        super().__init__(parent)
        self.fullscreen_modes = []
        self.pause_calls = 0
        self.stop_calls = 0

    def set_fullscreen_mode(self, active):
        self.fullscreen_modes.append(bool(active))

    def exit_fullscreen(self):
        self.pause_if_playing()
        self.fullscreen_requested.emit(False)

    def stop_playback(self):
        self.stop_calls += 1
        self.pause_if_playing()

    def pause_if_playing(self):
        self.pause_calls += 1

    def shutdown(self):
        pass


class FakeCinemaPage(QWidget):
    fullscreen_requested = Signal(bool)
    download_links_requested = Signal(str)
    watchlist_badge_changed = Signal(int)
    section_changed = Signal(str)

    def __init__(self, _host, parent=None):
        super().__init__(parent)
        self.fullscreen_modes = []
        self.pause_calls = 0

    def set_fullscreen_mode(self, active):
        self.fullscreen_modes.append(bool(active))

    def set_section(self, _section):
        pass

    def pause_if_playing(self):
        self.pause_calls += 1

    def shutdown(self):
        pass


@pytest.fixture
def studio(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_NO_UPDATE_CHECK", "1")

    import cozone.gui.studio.window as window_module
    from cozone.core.settings import Settings

    monkeypatch.setattr(window_module, "LiveHubPage", FakeLivePage)
    monkeypatch.setattr(window_module, "CinemaHubPage", FakeCinemaPage)
    monkeypatch.setattr(window_module.StudioWindow, "_setup_tray", lambda _self: None)
    monkeypatch.setattr(window_module.StudioWindow, "_setup_net_recovery", lambda _self: None)

    settings = Settings()
    settings.out_dir = str(tmp_path)
    window = window_module.StudioWindow(settings, start_in_tray=False, resume_restored=False)
    modes = []
    state = {"maximized": False}

    def record_mode(mode):
        modes.append(mode)
        state["maximized"] = mode == "maximized"
        return None

    monkeypatch.setattr(window, "showFullScreen", lambda: record_mode("fullscreen"))
    monkeypatch.setattr(window, "showMaximized", lambda: record_mode("maximized"))
    monkeypatch.setattr(window, "showNormal", lambda: record_mode("normal"))
    monkeypatch.setattr(window, "isMaximized", lambda: state["maximized"])
    window._test_modes = modes
    window.show()
    window.switch_workspace("live")
    qapp.processEvents()
    try:
        yield window
    finally:
        window.quit_app(force=True)


def test_live_fullscreen_signal_is_connected(studio):
    studio.page_live.fullscreen_requested.emit(True)

    assert studio._live_fullscreen is True
    assert studio.page_live.fullscreen_modes == [True]
    assert studio._test_modes == ["fullscreen"]


@pytest.mark.parametrize("maximized", [False, True])
def test_live_fullscreen_enters_exits_and_restores_window(studio, maximized):
    if maximized:
        studio.showMaximized()
    studio._test_modes.clear()
    studio.workspace_popover.show()

    studio._set_live_fullscreen(True)

    assert studio._pre_fs_maximized is maximized
    assert studio.omnibar.isHidden()
    assert studio.nav_rail.isHidden()
    assert not studio.workspace_popover.isVisible()
    assert studio.page_live.fullscreen_modes == [True]
    assert studio._test_modes == ["fullscreen"]

    studio._set_live_fullscreen(False)

    assert studio.page_live.fullscreen_modes == [True, False]
    assert not studio.omnibar.isHidden()
    assert not studio.nav_rail.isHidden()
    assert studio._test_modes == ["fullscreen", "maximized" if maximized else "normal"]


def test_hidden_fullscreen_clears_qt_state_and_defers_restore(studio, monkeypatch):
    state = {"value": Qt.WindowFullScreen}
    monkeypatch.setattr(studio, "windowState", lambda: state["value"])
    monkeypatch.setattr(studio, "setWindowState", lambda value: state.__setitem__("value", value))
    monkeypatch.setattr(studio, "isVisible", lambda: False)

    studio._set_live_fullscreen(True)
    studio._test_modes.clear()
    studio._set_live_fullscreen(False)

    assert not state["value"] & Qt.WindowFullScreen
    assert studio._live_restore_pending is True
    assert studio._test_modes == []

    monkeypatch.setattr(studio, "isVisible", lambda: True)
    monkeypatch.setattr(studio, "isMinimized", lambda: False)
    studio.showEvent(QShowEvent())

    assert studio._live_restore_pending is False
    assert studio._test_modes == ["normal"]


@pytest.mark.parametrize("workspace", ["cinema", "grab"])
def test_switching_workspace_exits_live_fullscreen_and_pauses(studio, workspace):
    studio.page_live.fullscreen_requested.emit(True)

    studio.switch_workspace(workspace)

    assert studio._live_fullscreen is False
    assert not studio.isFullScreen()
    assert studio.page_live.fullscreen_modes == [True, False]
    assert studio.page_live.stop_calls > 0
    assert studio.stack.currentWidget() is not studio.page_live


def test_live_and_cinema_fullscreen_are_mutually_exclusive(studio):
    studio._ensure_cinema_page()
    studio._set_cinema_fullscreen(True)
    studio._test_modes.clear()

    studio.page_live.fullscreen_requested.emit(True)

    assert studio._cinema_fullscreen is False
    assert studio._live_fullscreen is True
    assert studio.page_cinema.fullscreen_modes == [True, False]
    assert studio.page_live.fullscreen_modes == [True]

    studio._set_live_fullscreen(False)
    studio._set_cinema_fullscreen(True)

    assert studio._live_fullscreen is False
    assert studio._cinema_fullscreen is True
    assert studio.page_live.fullscreen_modes == [True, False]
    assert studio.page_cinema.fullscreen_modes == [True, False, True]


def test_minimizing_normal_live_window_stops_playback(studio, monkeypatch):
    before = studio.page_live.stop_calls
    monkeypatch.setattr(studio, "isMinimized", lambda: True)

    studio.changeEvent(QEvent(QEvent.Type.WindowStateChange))

    assert studio.page_live.stop_calls == before + 1


def test_hidden_live_page_exits_fullscreen_and_pauses(studio, qapp):
    studio._set_live_fullscreen(True)

    studio.page_live.hide()
    qapp.processEvents()

    assert studio._live_fullscreen is False
    assert studio.page_live.fullscreen_modes == [True, False]
    assert studio.page_live.stop_calls > 0


def test_hiding_or_closing_window_stops_live_fullscreen(studio, qapp):
    studio._set_live_fullscreen(True)

    studio.hide()
    qapp.processEvents()

    assert studio._live_fullscreen is False
    assert studio.page_live.fullscreen_modes == [True, False]
    assert studio.page_live.stop_calls > 0

    studio.show()
    studio._set_live_fullscreen(True)
    studio.close()

    assert studio._live_fullscreen is False
    assert studio.page_live.stop_calls > 0


def test_escape_exits_live_fullscreen(studio):
    studio._set_live_fullscreen(True)

    studio._handle_escape()

    assert studio._live_fullscreen is False
    assert studio.page_live.fullscreen_modes == [True, False]


def test_live_page_hide_event_is_filtered(studio):
    event = QEvent(QEvent.Type.Hide)

    assert studio.eventFilter(studio.page_live, event) is False
    assert studio.page_live.stop_calls == 1
