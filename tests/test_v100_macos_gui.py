"""Offline unit & integration tests for COZONE v1.0.0 macOS GUI chrome, typography,
shortcut display formatting, global hardware media key filter, and Dock reopen.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import sys

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from cozone.core import settings as settings_mod
from cozone.core.settings import Settings
from cozone.gui import app as gui_app
from cozone.gui.studio import media_focus as media_focus_mod
from cozone.gui.studio import omnibar as omnibar_mod
from cozone.gui.studio import theme as theme_mod
from cozone.gui.studio import window as window_mod
from cozone.gui.studio.omnibar import OmniBar, WorkspaceSwitcherPopover
from cozone.gui.studio.theme import (
    FONT_FAMILIES,
    MONO_FONT_FAMILIES,
    apply_windows_titlebar,
    font_families_for_platform,
    format_shortcut_display,
    mono_font,
    mono_font_families_for_platform,
    studio_font,
    studio_theme,
)
from cozone.gui.studio.window import StudioWindow


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    app_root = tmp_path / "app"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for folder in (app_root, appdata, localappdata, home, temp):
        folder.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")

    monkeypatch.setattr(settings_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr(window_mod, "app_dir", lambda: app_root)
    return app_root


def _make_window(tmp_path: Path, **overrides) -> StudioWindow:
    opts = Settings(out_dir=str(tmp_path / "downloads"))
    opts.check_updates = False
    opts.health_probe = False
    opts.watch_clipboard = False
    opts.restore_tasks = False
    for k, v in overrides.items():
        setattr(opts, k, v)
    win = StudioWindow(opts)
    if win.page_cinema is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    win.host.set_paused(True)
    return win


def _teardown_window(qapp: QApplication, win: StudioWindow) -> None:
    win.shutdown()
    win.close()
    win.deleteLater()
    _flush_qt(qapp)


# ------------------------------------------------------------------ 1. Shortcut formatting & typography


@pytest.mark.parametrize(
    ("raw", "expected_darwin"),
    [
        ("Ctrl+K", "⌘K"),
        ("Alt+Enter", "⌥Enter"),
        ("Shift+Tab", "⇧Tab"),
        ("Ctrl+Shift+1", "⌘⇧1"),
        ("Ctrl+Shift+5", "⌘⇧5"),
        ("Ctrl+Alt+Shift+P", "⌘⌥⇧P"),
        ("命令面板（Ctrl+K）", "命令面板（⌘K）"),
        ("切换到 影院（Ctrl+Shift+1）", "切换到 影院（⌘⇧1）"),
        ("切换到 电子书（Ctrl+Shift+5）", "切换到 电子书（⌘⇧5）"),
        ("F1", "F1"),
        ("", ""),
    ],
)
def test_format_shortcut_display_win32_vs_darwin(
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
    expected_darwin: str,
) -> None:
    assert format_shortcut_display(raw, platform="win32") == raw
    assert format_shortcut_display(raw, platform="linux") == raw
    assert format_shortcut_display(raw, platform="darwin") == expected_darwin

    monkeypatch.setattr(theme_mod.sys, "platform", "win32")
    assert format_shortcut_display(raw) == raw

    monkeypatch.setattr(theme_mod.sys, "platform", "darwin")
    assert format_shortcut_display(raw) == expected_darwin


def test_macos_typography_stacks_and_titlebar_noop(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win_ui = font_families_for_platform("win32")
    mac_ui = font_families_for_platform("darwin")
    assert win_ui[0] == "Segoe UI Variable Text"
    assert mac_ui[:3] == (".AppleSystemUIFont", "SF Pro Text", "PingFang SC")
    assert "Segoe UI Variable Text" in mac_ui

    win_mono = mono_font_families_for_platform("win32")
    mac_mono = mono_font_families_for_platform("darwin")
    assert win_mono[0] == "Cascadia Mono"
    assert mac_mono[:2] == ("SF Mono", "Menlo")
    assert "JetBrains Mono" in mac_mono

    if sys.platform == "win32":
        assert FONT_FAMILIES[0] == "Segoe UI Variable Text"
        assert MONO_FONT_FAMILIES[0] == "Cascadia Mono"

    monkeypatch.setattr(theme_mod.sys, "platform", "darwin")
    sf = studio_font(100)
    mf = mono_font(10.0)
    assert list(sf.families())[:3] == [".AppleSystemUIFont", "SF Pro Text", "PingFang SC"]
    assert list(mf.families())[:2] == ["SF Mono", "Menlo"]

    probe = QWidget()
    try:
        assert apply_windows_titlebar(probe, "obsidian") is False
    finally:
        probe.close()
        probe.deleteLater()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 2. Native macOS frame & OmniBar controls


def test_omnibar_and_window_native_chrome_on_simulated_darwin(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prev_pref = studio_theme.preference
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(omnibar_mod.sys, "platform", "darwin")
    monkeypatch.setattr(window_mod.sys, "platform", "darwin")
    monkeypatch.setattr(theme_mod.sys, "platform", "darwin")

    win = _make_window(tmp_path)
    try:
        # Native macOS frame: FramelessWindowHint must NOT be applied on darwin
        assert win._frameless is False
        assert not bool(win.windowFlags() & Qt.FramelessWindowHint)

        # Cold-boot lazy pages & overlays stay None
        assert win._page_capture is None
        assert win._page_transfers is None
        assert win._page_ebook is None
        assert win._pip_window is None
        assert win._cmd_palette is None
        assert win._quick_help is None
        assert win._workspace_popover is None

        # Win32 custom caption buttons stay hidden on darwin even if set_frameless_controls(True) is called
        bar: OmniBar = win.omnibar
        for ctrl in (bar._win_ctrl_box, bar._win_sep, bar.win_min_btn, bar.win_max_btn, bar.win_close_btn):
            assert ctrl.isHidden() is True

        bar.set_frameless_controls(True)
        assert bar._frameless is False
        for ctrl in (bar._win_ctrl_box, bar._win_sep, bar.win_min_btn, bar.win_max_btn, bar.win_close_btn):
            assert ctrl.isHidden() is True

        # Shortcut pills & tooltips use macOS ⌘/⇧ symbols and stay <= 20 non-whitespace chars
        assert bar.cmd_btn.text() == "⌘K"
        assert bar.cmd_btn.toolTip() == "命令面板（⌘K）"
        assert win._ws_rail_buttons["cinema"].toolTip() == "切换到 影院（⌘⇧1）"
        assert win._ws_rail_buttons["ebook"].toolTip() == "切换到 电子书（⌘⇧5）"
        assert win._nav_buttons["control"].toolTip() == "控制中心（⌘7）"

        for w in win.findChildren(QWidget):
            tip = w.toolTip()
            if tip:
                assert len(re.sub(r"\s+", "", tip)) <= 20, f"Tooltip exceeds 20 chars: {tip!r}"

        # WorkspaceSwitcherPopover renders ⌘⇧1..⌘⇧5 on darwin
        pop = WorkspaceSwitcherPopover(win._central, bar.workspace_btn)
        lbl_texts = [lbl.text() for lbl in pop.findChildren(QLabel) if lbl.text()]
        for expected in ("⌘⇧1", "⌘⇧2", "⌘⇧3", "⌘⇧4", "⌘⇧5"):
            assert expected in lbl_texts
        pop.dismiss()
        pop.deleteLater()

        # Palette commands also expose formatted macOS shortcuts
        pal_hints = {title: hint for title, hint, _cb in win._palette_commands()}
        assert pal_hints["影院"] == "⌘⇧1"
        assert pal_hints["电子书"] == "⌘⇧5"
        assert pal_hints["控制中心"] == "⌘7"
    finally:
        _teardown_window(qapp, win)
        studio_theme.apply(prev_pref, app=qapp)
        _flush_qt(qapp)


def test_omnibar_win32_frameless_controls_unchanged(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(omnibar_mod.sys, "platform", "win32")
    monkeypatch.setattr(window_mod.sys, "platform", "win32")
    monkeypatch.setattr(theme_mod.sys, "platform", "win32")

    win = _make_window(tmp_path)
    try:
        bar = win.omnibar
        assert bar.cmd_btn.text() == "Ctrl K"
        assert bar.cmd_btn.toolTip() == "命令面板（Ctrl+K）"
        assert win._ws_rail_buttons["cinema"].toolTip() == "切换到 影院"
        assert win._ws_rail_buttons["ebook"].toolTip() == "切换到 电子书"
        assert win._nav_buttons["control"].toolTip() == "控制中心"

        bar.set_frameless_controls(True)
        assert bar._frameless is True
        for ctrl in (bar._win_ctrl_box, bar._win_sep, bar.win_min_btn, bar.win_max_btn, bar.win_close_btn):
            assert ctrl.isHidden() is False
    finally:
        _teardown_window(qapp, win)


# ------------------------------------------------------------------ 3. Global hardware media key event filter


@pytest.mark.parametrize(
    ("qt_key", "expected_action"),
    [
        (Qt.Key_MediaTogglePlayPause, "toggle_play"),
        (Qt.Key_MediaPlay, "play"),
        (Qt.Key_MediaPause, "pause"),
        (Qt.Key_MediaNext, "next"),
        (Qt.Key_MediaPrevious, "previous"),
        (Qt.Key_MediaStop, "stop"),
        (Qt.Key_VolumeMute, "toggle_mute"),
    ],
)
def test_global_media_key_filter_dispatches_all_hardware_keys_and_removes_on_shutdown(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt_key: Qt.Key,
    expected_action: str,
) -> None:
    dispatched: list[str] = []
    monkeypatch.setattr(
        media_focus_mod,
        "dispatch_media_action",
        lambda action: (dispatched.append(action), True)[1],
        raising=False,
    )

    win = _make_window(tmp_path)
    try:
        win.show()
        _flush_qt(qapp)

        # 1. Direct QKeyEvent on StudioWindow
        ev = QKeyEvent(QEvent.KeyPress, qt_key, Qt.NoModifier)
        QApplication.sendEvent(win, ev)
        assert dispatched == [expected_action]
        assert ev.isAccepted() is True

        # 2. Unhandled QKeyEvent on a focused child widget bubbles up to StudioWindow once
        dispatched.clear()
        QTest.keyClick(win.omnibar.rail_btn, qt_key)
        assert dispatched == [expected_action]

        # 3. Auto-repeat media key press is ignored to prevent rapid oscillation
        dispatched.clear()
        rep_ev = QKeyEvent(QEvent.KeyPress, qt_key, Qt.NoModifier, "", True, 1)
        QApplication.sendEvent(win, rep_ev)
        assert dispatched == []

        # 4. shutdown() removes the event filter cleanly
        win.shutdown()
        post_ev = QKeyEvent(QEvent.KeyPress, qt_key, Qt.NoModifier)
        QApplication.sendEvent(win, post_ev)
        QApplication.sendEvent(qapp, post_ev)
        assert dispatched == []
    finally:
        _teardown_window(qapp, win)


def test_global_media_key_filter_play_fallback_and_missing_dispatcher_guard(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_window(tmp_path)
    try:
        # A. Safe no-op when dispatch_media_action is absent on media_focus
        monkeypatch.delattr(media_focus_mod, "dispatch_media_action", raising=False)
        ev_missing = QKeyEvent(QEvent.KeyPress, Qt.Key_MediaTogglePlayPause, Qt.NoModifier)
        assert QApplication.sendEvent(win, ev_missing) is False or not ev_missing.isAccepted()

        # B. Idle owner: "play" checked once, no extra fallback call
        calls: list[str] = []
        monkeypatch.setattr(media_focus_mod, "active_media_owner", lambda: None)
        monkeypatch.setattr(
            media_focus_mod,
            "dispatch_media_action",
            lambda action: (calls.append(action), False)[1],
            raising=False,
        )
        ev_idle = QKeyEvent(QEvent.KeyPress, Qt.Key_MediaPlay, Qt.NoModifier)
        QApplication.sendEvent(win, ev_idle)
        assert calls == ["play"]

        # C. Active owner without explicit "play" falls back to "toggle_play"
        calls.clear()
        monkeypatch.setattr(media_focus_mod, "active_media_owner", lambda: "music")
        monkeypatch.setattr(
            media_focus_mod,
            "dispatch_media_action",
            lambda action: (calls.append(action), action == "toggle_play")[1],
            raising=False,
        )
        ev_active = QKeyEvent(QEvent.KeyPress, Qt.Key_MediaPlay, Qt.NoModifier)
        QApplication.sendEvent(win, ev_active)
        assert calls == ["play", "toggle_play"]
        assert ev_active.isAccepted() is True
    finally:
        _teardown_window(qapp, win)


def test_global_media_key_filter_child_line_edit_and_db_player_window_first_delivery_dedup(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import weakref

    from PySide6.QtCore import QObject
    from PySide6.QtWidgets import QLineEdit, QVBoxLayout

    win = _make_window(tmp_path)
    db_win = QWidget(None, Qt.Window)
    db_win.setObjectName("dbPlayerWindow")
    db_win._parent_ref = weakref.ref(win)
    db_lay = QVBoxLayout(db_win)
    db_child = QLineEdit(db_win)
    db_lay.addWidget(db_child)

    local_hijack_hits: list[str] = []

    class _HijackSpy(QObject):
        def eventFilter(self, obj, ev):  # noqa: N802
            if ev.type() == QEvent.KeyPress and ev.key() in (
                int(Qt.Key_MediaNext),
                int(Qt.Key_MediaTogglePlayPause),
            ):
                local_hijack_hits.append(type(obj).__name__)
            return False

    win.show()
    db_win.show()
    _flush_qt(qapp)

    search_edit = win.page_cinema.search_edit
    spy = _HijackSpy(win)
    search_edit.installEventFilter(spy)
    db_win.installEventFilter(spy)
    db_child.installEventFilter(spy)

    try:
        dispatched: list[str] = []

        # 1. Active owner ("music") while child QLineEdit (cinema.search_edit) holds focus:
        #    intercepts on FIRST delivery, dispatches once, and stops propagation before local filters/handlers!
        monkeypatch.setattr(media_focus_mod, "active_media_owner", lambda: "music")
        monkeypatch.setattr(
            media_focus_mod,
            "dispatch_media_action",
            lambda action: (dispatched.append(action), True)[1],
            raising=False,
        )
        search_edit.setFocus()
        _flush_qt(qapp)
        QTest.keyClick(search_edit, Qt.Key_MediaNext)
        QTest.keyClick(search_edit, Qt.Key_MediaTogglePlayPause)
        assert dispatched == ["next", "toggle_play"]
        assert local_hijack_hits == []

        # Normal typing in search_edit still works unimpeded
        QTest.keyClicks(search_edit, "abc")
        assert search_edit.text() == "abc"

        # 2. Active owner ("music") while standalone top-level dbPlayerWindow (or its child) holds focus:
        #    intercepts on first delivery and routes to "music" without reaching dbPlayerWindow local handlers!
        dispatched.clear()
        QTest.keyClick(db_win, Qt.Key_MediaNext)
        QTest.keyClick(db_child, Qt.Key_MediaTogglePlayPause)
        assert dispatched == ["next", "toggle_play"]
        assert local_hijack_hits == []

        # 3. Active owner ("live") with unhandled action (dispatch returns False):
        #    still stops propagation (return True) after 1 call so paused local players never steal focus!
        dispatched.clear()
        monkeypatch.setattr(media_focus_mod, "active_media_owner", lambda: "live")
        monkeypatch.setattr(
            media_focus_mod,
            "dispatch_media_action",
            lambda action: (dispatched.append(action), False)[1],
            raising=False,
        )
        QTest.keyClick(search_edit, Qt.Key_MediaNext)
        QTest.keyClick(db_win, Qt.Key_MediaNext)
        assert dispatched == ["next", "next"]
        assert local_hijack_hits == []

        # 4. Idle owner (active_media_owner() is None) and dispatch returns False:
        #    deduplicates across the entire QLineEdit -> parent -> StudioWindow propagation chain (1 call per press)!
        dispatched.clear()
        monkeypatch.setattr(media_focus_mod, "active_media_owner", lambda: None)
        QTest.keyClick(search_edit, Qt.Key_MediaNext)
        QTest.keyClick(search_edit, Qt.Key_MediaTogglePlayPause)
        assert dispatched == ["next", "toggle_play"]
        assert len(local_hijack_hits) == 2
    finally:
        db_win.close()
        db_win.deleteLater()
        _teardown_window(qapp, win)


# ------------------------------------------------------------------ 4. macOS Dock ApplicationActivate & quit policy


def test_macos_dock_reopen_and_conditional_quit_on_last_window_closed(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prev_quit_policy = qapp.quitOnLastWindowClosed()
    qapp.setQuitOnLastWindowClosed(True)

    # 1. On win32, install_macos_dock_handler is a no-op and keeps quitOnLastWindowClosed == True
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(gui_app.sys, "platform", "win32")
    monkeypatch.setattr(window_mod.sys, "platform", "win32")
    win_nt = _make_window(tmp_path, minimize_to_tray=True)
    try:
        assert gui_app.install_macos_dock_handler(qapp, win_nt) is None
        assert qapp.quitOnLastWindowClosed() is True
    finally:
        _teardown_window(qapp, win_nt)

    # 2. On darwin with residency INACTIVE (minimize_to_tray=False, start_in_tray=False):
    #    quitOnLastWindowClosed MUST stay True!
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(gui_app.sys, "platform", "darwin")
    monkeypatch.setattr(window_mod.sys, "platform", "darwin")
    monkeypatch.setattr(omnibar_mod.sys, "platform", "darwin")
    monkeypatch.setattr(theme_mod.sys, "platform", "darwin")

    win_no_res = _make_window(tmp_path, minimize_to_tray=False)
    try:
        handler = gui_app.install_macos_dock_handler(qapp, win_no_res, start_in_tray=False)
        assert handler is not None
        assert qapp.quitOnLastWindowClosed() is True
    finally:
        _teardown_window(qapp, win_no_res)

    # 3. On darwin with residency ACTIVE (minimize_to_tray=True):
    #    quitOnLastWindowClosed becomes False, closing hides to Dock, ApplicationActivate restores & raises!
    win_dock = _make_window(tmp_path, minimize_to_tray=True)
    try:
        handler = gui_app.install_macos_dock_handler(qapp, win_dock, start_in_tray=False)
        assert handler is not None
        assert qapp.quitOnLastWindowClosed() is False

        win_dock.show()
        _flush_qt(qapp)
        assert win_dock.isVisible() is True

        # Closing hides into Dock residency instead of shutting down
        win_dock.close()
        _flush_qt(qapp)
        assert win_dock.isVisible() is False
        assert win_dock._shut is False

        # Clicking macOS Dock icon fires QEvent.ApplicationActivate on QApplication -> restores StudioWindow!
        QApplication.sendEvent(qapp, QEvent(QEvent.ApplicationActivate))
        _flush_qt(qapp)
        assert win_dock.isVisible() is True
        assert win_dock.isMinimized() is False

        # Dynamic setting toggle back to minimize_to_tray=False restores quitOnLastWindowClosed(True)
        win_dock.s.minimize_to_tray = False
        win_dock._on_settings_saved()
        assert qapp.quitOnLastWindowClosed() is True

        win_dock.s.minimize_to_tray = True
        win_dock._on_settings_saved()
        assert qapp.quitOnLastWindowClosed() is False

        # Shutdown removes Dock filter and restores quitOnLastWindowClosed(True)
        win_dock.shutdown()
        win_dock.hide()
        assert qapp.quitOnLastWindowClosed() is True
        QApplication.sendEvent(qapp, QEvent(QEvent.ApplicationActivate))
        _flush_qt(qapp)
        assert win_dock.isVisible() is False
    finally:
        _teardown_window(qapp, win_dock)
        qapp.setQuitOnLastWindowClosed(prev_quit_policy)


def test_db_portal_active_clears_immediately_before_deferred_delete(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio import db_portal as db_portal_mod
    from cozone.gui.studio.db_portal import close_portal, open_portal
    from cozone.gui.studio.db_section import DbSectionPage, reset_db_sections

    class _StubSection(DbSectionPage):
        def __init__(self, parent: QWidget | None = None):
            super().__init__(parent)
            self.setObjectName("dbJavdbSection")
            self.section_key = "javdb"

    monkeypatch.setattr(
        "cozone.gui.studio.javdb_workspace._mount_javdb_section",
        lambda _portal: _StubSection(),
    )
    reset_db_sections()
    db_portal_mod.register_default_db_sections()

    win = _make_window(tmp_path)
    try:
        # Unshown StudioWindow: open_portal still marks _db_portal_active True
        p1 = open_portal(win)
        assert win._db_portal_active is True

        # Close portal WITHOUT flushing QEvent.DeferredDelete yet:
        # p1 is still a child in findChildren, but _closing=True & isHidden()=True
        close_portal(win)
        assert p1 in win.findChildren(QWidget, "dbPortal")
        assert win._db_portal_active is False

        # Ctrl+K / F1 slots must not be transiently gagged before DeferredDelete runs
        win.show()
        qapp.processEvents()
        win._popup_cmd_palette()
        assert win.cmd_palette.isVisible() is True
        win.cmd_palette.dismiss()

        # Re-opening while old closing widget awaits DeferredDelete still reports active True
        p2 = open_portal(win)
        assert p2 is not p1
        assert win._db_portal_active is True
        close_portal(win)
        assert win._db_portal_active is False
    finally:
        try:
            close_portal(win)
        except Exception:
            pass
        _teardown_window(qapp, win)
        reset_db_sections()
        db_portal_mod.register_default_db_sections()

