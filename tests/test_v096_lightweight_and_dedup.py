"""COZONE v0.96.0 lightweight shell, idle hygiene, zero drop-shadow & duplicate-button gate tests.

Strictly 100% offline: all filesystem/env state is isolated under ``tmp_path``,
and zero public network requests are ever issued.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QStringListModel, Signal
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsDropShadowEffect,
    QListView,
    QMenu,
    QPushButton,
    QWidget,
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate APPDATA/LOCALAPPDATA/USERPROFILE/TEMP and app_dir() under tmp_path."""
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

    from cozone.core import settings

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    for mod_name in (
        "cozone.gui.studio.window",
        "cozone.gui.studio.cinema_player",
        "cozone.gui.studio.page_cinema",
        "cozone.gui.studio.page_control_center",
        "cozone.gui.studio.page_library",
        "cozone.gui.studio.vhub_browser",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)
    return app_root


def _make_studio_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from cozone.core.settings import Settings
    from cozone.gui.studio import window as window_mod

    monkeypatch.setattr(window_mod, "app_dir", lambda: tmp_path / "app")
    opts = Settings(out_dir=str(tmp_path / "downloads"))
    opts.check_updates = False
    opts.health_probe = False
    win = window_mod.StudioWindow(opts)
    if getattr(win, "page_cinema", None) is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    return win


def _assert_zero_drop_shadows(root: QWidget) -> None:
    assert not isinstance(root.graphicsEffect(), QGraphicsDropShadowEffect), (
        f"Drop shadow mounted on root {root.__class__.__name__}"
    )
    assert root.findChildren(QGraphicsDropShadowEffect) == [], (
        f"Found QGraphicsDropShadowEffect under {root.__class__.__name__}"
    )
    for child in root.findChildren(QWidget):
        assert not isinstance(child.graphicsEffect(), QGraphicsDropShadowEffect), (
            f"Drop shadow mounted on child {child.__class__.__name__} ({child.objectName()})"
        )


# ------------------------------------------------------------------ 1. Cold-boot lazy hydration


def test_cold_boot_lazy_hydration_and_shutdown_hygiene(qapp: QApplication, tmp_path: Path, monkeypatch):
    from cozone.gui.studio.page_capture import CapturePage
    from cozone.gui.studio.page_transfers import TransfersPage
    from cozone.gui.studio.pip_window import MiniPiPWindow

    # A. Construction leaves all lazy pages/overlays unhydrated, and shutdown() keeps them unhydrated.
    win_clean = _make_studio_window(tmp_path, monkeypatch)
    try:
        assert win_clean._page_capture is None
        assert win_clean._page_transfers is None
        assert win_clean._pip_window is None
        assert win_clean._cmd_palette is None
        assert win_clean._quick_help is None
        assert win_clean._workspace_popover is None

        win_clean.shutdown()
        assert win_clean._page_capture is None
        assert win_clean._page_transfers is None
        assert win_clean._pip_window is None
        assert win_clean._cmd_palette is None
        assert win_clean._quick_help is None
        assert win_clean._workspace_popover is None
    finally:
        win_clean.shutdown()
        win_clean.close()
        win_clean.deleteLater()
        _flush_qt(qapp)

    # B. Accessing .page_capture, .page_transfers, and .pip_window hydrates them cleanly.
    win = _make_studio_window(tmp_path, monkeypatch)
    try:
        assert win._page_capture is None
        assert win._page_transfers is None
        assert win._pip_window is None

        cap = win.page_capture
        tr = win.page_transfers
        pip = win.pip_window

        assert isinstance(cap, CapturePage)
        assert isinstance(tr, TransfersPage)
        assert isinstance(pip, MiniPiPWindow)
        assert win._page_capture is cap
        assert win._page_transfers is tr
        assert win._pip_window is pip
        assert win._pages.get("capture") is cap
        assert win._pages.get("transfers") is tr
        # Unvisited overlays remain lazy.
        assert win._cmd_palette is None
        assert win._quick_help is None
        assert win._workspace_popover is None
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 2. Idle 1s badge tick & StudioHost settling


def test_idle_badge_tick_hygiene_and_host_status_settle(qapp: QApplication, tmp_path: Path, monkeypatch):
    from cozone.core.keyword_watch import KeywordWatchStore
    from cozone.gui.studio import window as window_mod

    win = _make_studio_window(tmp_path, monkeypatch)
    try:
        win._set_rail_collapsed(True)
        assert win._rail_collapsed is True

        kw_calls = 0
        disk_calls = 0
        icon_calls = 0

        def _spy_kw_load(self):
            nonlocal kw_calls
            kw_calls += 1
            return []

        orig_disk_usage = shutil.disk_usage

        def _spy_disk_usage(path):
            nonlocal disk_calls
            disk_calls += 1
            return orig_disk_usage(path)

        def _spy_refresh_nav_icons(*_args, **_kwargs):
            nonlocal icon_calls
            icon_calls += 1

        monkeypatch.setattr(KeywordWatchStore, "load", _spy_kw_load)
        monkeypatch.setattr(shutil, "disk_usage", _spy_disk_usage)
        monkeypatch.setattr(window_mod.shutil, "disk_usage", _spy_disk_usage)
        monkeypatch.setattr(win, "_refresh_nav_icons", _spy_refresh_nav_icons)

        for _ in range(3):
            win._refresh_shell_badges()
        qapp.processEvents()

        assert kw_calls == 0
        assert disk_calls == 0
        assert icon_calls == 0

        # StudioHost._on_status_tick() settles when 0 running tasks & 0 speed.
        host = win.host
        status_emits: list[int] = []
        host.status_changed.connect(lambda: status_emits.append(1))
        host._idle_status_settled = False
        host._on_status_tick()
        host._on_status_tick()
        host._on_status_tick()
        host._on_status_tick()

        assert host._idle_status_settled is True
        assert len(status_emits) == 1
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 3. Zero QGraphicsDropShadowEffect


def test_zero_drop_shadow_effects_across_shell_and_players(qapp: QApplication, tmp_path: Path, monkeypatch):
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget
    from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow
    from cozone.gui.studio.widgets_palette import GlobalCommandPalette

    win = _make_studio_window(tmp_path, monkeypatch)
    palette = GlobalCommandPalette(win._central, lambda: [])
    cinema = CinemaPlayerWidget(win.host)
    db_player = JavdbPlayerWindow(lambda: None, parent_window=win)
    try:
        # Also trigger lazy popover/palette hydration on StudioWindow before walking.
        _ = win.workspace_popover
        _ = win.cmd_palette
        _assert_zero_drop_shadows(win)
        _assert_zero_drop_shadows(win.omnibar)
        _assert_zero_drop_shadows(palette)
        _assert_zero_drop_shadows(cinema)
        _assert_zero_drop_shadows(cinema._subtitle_overlay)
        _assert_zero_drop_shadows(db_player)
    finally:
        db_player.shutdown()
        cinema.shutdown()
        cinema.close()
        cinema.deleteLater()
        palette.close()
        palette.deleteLater()
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 4. FadeSlideStack & idle FrameClock


def test_fade_slide_stack_guards_and_zero_idle_frame_clock(qapp: QApplication):
    from cozone.gui.studio.motion import (
        FadeSlideStack,
        ShimmerSkeleton,
        attach_window_frame_clock,
        set_force_motion_for_tests,
    )
    from cozone.gui.studio.widgets import MiniNowPlayingCard, PillSegment

    set_force_motion_for_tests(True)
    host = QWidget()
    host.resize(600, 400)
    clk = attach_window_frame_clock(host, allow_offscreen=True)
    try:
        # A. Never grabs incoming page on fast transition.
        stack = FadeSlideStack(host)
        stack.resize(320, 200)
        incoming_grabs: list[int] = []

        class _IncomingGuard(QWidget):
            def grab(self, *args, **kwargs):
                incoming_grabs.append(1)
                return super().grab(*args, **kwargs)

        w1 = QWidget(stack)
        w2 = _IncomingGuard(stack)
        stack.addWidget(w1)
        stack.addWidget(w2)
        host.show()
        stack.show()
        qapp.processEvents()

        stack.setCurrentIndex(1)
        assert getattr(stack, "_last_had_new_pix", True) is False
        assert incoming_grabs == []

        # B. Skips outgoing grab on heavy item views (> 24 rows).
        outgoing_grabs: list[int] = []

        class _HeavyPage(QWidget):
            def __init__(self, parent=None):
                super().__init__(parent)
                self.view = QListView(self)
                self.model = QStringListModel([f"row-{i}" for i in range(30)], self)
                self.view.setModel(self.model)

            def grab(self, *args, **kwargs):
                outgoing_grabs.append(1)
                return super().grab(*args, **kwargs)

        heavy_stack = FadeSlideStack(host)
        heavy_stack.resize(320, 200)
        heavy_out = _HeavyPage(heavy_stack)
        light_in = QWidget(heavy_stack)
        heavy_stack.addWidget(heavy_out)
        heavy_stack.addWidget(light_in)
        heavy_stack.show()
        qapp.processEvents()

        heavy_stack.setCurrentIndex(1)
        assert outgoing_grabs == []
        assert getattr(heavy_stack, "_last_had_new_pix", True) is False
        assert getattr(heavy_stack, "_last_used_surface_veil", False) is True

        # C. Idle FrameClock subscribers drop to 0 after settle / hide.
        skel = ShimmerSkeleton(host, rows=2)
        skel.resize(240, 120)
        skel.show()
        card = MiniNowPlayingCard(host)
        card.resize(180, 46)
        card.show()
        card.set_track_state("Track", "Artist", True, True, progress_pct=30.0)
        seg = PillSegment([("a", "A"), ("b", "B")], host)
        seg.resize(160, 32)
        seg.show()
        seg.set_current("b", emit=False)
        qapp.processEvents()
        assert clk._active_count() > 0

        # Hide all animated widgets and cancel transition veils -> 0 active subscribers.
        stack._veil.cancel()
        heavy_stack._veil.cancel()
        card.set_track_state("Track", "Artist", False, True, progress_pct=30.0)
        skel.hide()
        card.hide()
        seg.hide()
        stack.hide()
        heavy_stack.hide()
        host.hide()
        qapp.processEvents()
        assert clk._active_count() == 0
    finally:
        set_force_motion_for_tests(False)
        clk.close()
        host.close()
        host.deleteLater()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 5. Duplicate-button elimination


def test_omnibar_chevron_hidden_when_nav_rail_visible(qapp: QApplication, tmp_path: Path, monkeypatch):
    win = _make_studio_window(tmp_path, monkeypatch)
    try:
        win.show()
        qapp.processEvents()

        assert win.nav_rail.isVisible()
        assert win.omnibar._brand_chev.isHidden() is True
        assert win.omnibar.workspace_btn.isEnabled()

        toggled: list[bool] = []
        win.omnibar.workspace_toggle_clicked.connect(lambda: toggled.append(True))
        win.omnibar.workspace_btn.click()
        qapp.processEvents()
        assert toggled == [True]

        # When nav rail is hidden (e.g., compact/fullscreen fallback), chevron returns.
        win.omnibar.set_nav_rail_visible(False)
        assert win.omnibar._brand_chev.isHidden() is False
        win.omnibar.set_nav_rail_visible(True)
        assert win.omnibar._brand_chev.isHidden() is True
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp)


def test_cinema_player_settings_menu_dedup_and_rate_tooltip(qapp: QApplication, tmp_path: Path, monkeypatch):
    from cozone.core.settings import Settings
    from cozone.gui.studio import cinema_player as cp_mod
    from cozone.gui.studio.engine_host import StudioHost

    host = StudioHost(Settings(out_dir=str(tmp_path / "downloads")))
    player = cp_mod.CinemaPlayerWidget(host)
    try:
        assert player.rate_btn.toolTip() == "倍速（C 切换，长按三倍速）"
        assert len(player.rate_btn.toolTip()) <= 20

        captured: list[QMenu] = []

        class _CaptureMenu(QMenu):
            def exec(self, *_args, **_kwargs):  # noqa: A003
                captured.append(self)
                return None

        monkeypatch.setattr(cp_mod, "QMenu", _CaptureMenu)
        player._open_player_settings_menu()
        assert len(captured) == 1
        menu = captured[0]

        root_leaf_texts = [act.text() for act in menu.actions() if act.menu() is None and not act.isSeparator()]
        for forbidden in ("加载/搜索字幕", "字幕提前", "字幕延后"):
            assert not any(forbidden in text for text in root_leaf_texts), (
                f"Duplicate root-level subtitle action found: {root_leaf_texts}"
            )

        tracks_menu = next((act.menu() for act in menu.actions() if act.menu() is not None and act.text() == "字幕与音轨"), None)
        assert tracks_menu is not None
        sub_texts = [act.text() for act in tracks_menu.actions() if not act.isSeparator()]
        assert any("加载/搜索字幕" in t for t in sub_texts)
        assert any("字幕提前" in t for t in sub_texts)
        assert any("字幕延后" in t for t in sub_texts)
    finally:
        player.shutdown()
        player.close()
        player.deleteLater()
        host.shutdown()
        _flush_qt(qapp)


def test_control_center_save_btn_and_legacy_combos_dedup(qapp: QApplication, tmp_path: Path):
    from cozone.core.settings import Settings
    from cozone.gui.studio.engine_host import StudioHost
    from cozone.gui.studio.page_control_center import ControlCenterPage
    from cozone.gui.studio.theme import studio_theme

    prev_theme = (
        studio_theme.preference or studio_theme.name,
        studio_theme.accent_key,
        studio_theme.density,
        studio_theme.scale_pct,
        studio_theme.reduced_motion,
        studio_theme.motion_feel,
    )
    host = StudioHost(Settings(out_dir=str(tmp_path / "downloads")))
    page = ControlCenterPage(host)
    try:
        assert page.save_btn.isHidden() is True
        assert page.save_btn.property("tier") == "ghost"
        assert page.theme_combo.isHidden() is True
        assert page.accent_combo.isHidden() is True
        assert page.motion_combo.isHidden() is True

        # Visual controls stay bidirectionally synced with hidden combos and mark dirty.
        page._pick_theme_swatch("light")
        assert page.theme_combo.currentData() == "light"
        assert page.save_btn.isHidden() is True
        assert page.save_btn.property("tier") == "primary"

        page._pick_accent_dot("emerald")
        assert page.accent_combo.currentData() == "emerald"

        page.motion_feel_seg.set_current("reduced", emit=True)
        assert page.motion_combo.currentData() == "reduced"

        page._clear_dirty()
        assert page.save_btn.isHidden() is True
        assert page.save_btn.property("tier") == "ghost"
    finally:
        page.close()
        page.deleteLater()
        host.shutdown()
        studio_theme.apply(
            prev_theme[0],
            accent=prev_theme[1],
            density=prev_theme[2],
            scale=prev_theme[3],
            reduced_motion=prev_theme[4],
            motion_feel=prev_theme[5],
        )
        _flush_qt(qapp)


def test_library_toolbox_card_hidden_and_live_region_bar_lightweight(qapp: QApplication, tmp_path: Path):
    from types import SimpleNamespace

    from cozone.core.settings import Settings
    from cozone.gui.studio.engine_host import StudioHost
    from cozone.gui.studio.page_library import LibraryPage
    from cozone.gui.studio.page_live import LiveHubPage

    host = StudioHost(Settings(out_dir=str(tmp_path / "downloads")))
    lib = LibraryPage(host)
    live_host = SimpleNamespace(
        s=SimpleNamespace(proxy_for=lambda _name: ""),
        analyse_text=lambda text: {"count": 0, "text": text},
    )
    live = LiveHubPage(live_host, auto_probe=False)
    try:
        assert lib.toolbox_card.isHidden() is True
        assert lib.toolbox_card.findChildren(QPushButton) == []
        assert lib.tools_menu_btn.menu() is not None

        assert live._region_bar.isHidden() is True
        assert live._region_bar.findChildren(QPushButton) == []
    finally:
        live.shutdown()
        live.close()
        live.deleteLater()
        lib.close()
        lib.deleteLater()
        host.shutdown()
        _flush_qt(qapp)


def test_javdb_auth_panel_home_hidden_but_signal_alive(qapp: QApplication):
    from cozone.gui.studio.javdb_auth_panel import JavdbAuthPanel

    panel = JavdbAuthPanel()
    try:
        panel.resize(900, 64)
        panel.show()
        qapp.processEvents()

        home_btn = panel.findChild(QPushButton, "javdbHome")
        assert home_btn is not None
        assert home_btn.isHidden() is True

        # Even across compact resize transitions, javdbHome stays hidden.
        panel.resize(460, 64)
        qapp.processEvents()
        assert home_btn.isHidden() is True

        hits: list[bool] = []
        panel.home_requested.connect(lambda: hits.append(True))
        home_btn.click()
        assert hits == [True]
    finally:
        panel.close()
        panel.deleteLater()
        _flush_qt(qapp)


def test_vhub_section_empty_error_and_challenge_never_duplicate_cta(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from cozone.gui.studio import vhub_browser as vb
    from cozone.gui.studio import vhub_section as vs

    monkeypatch.setattr(vs, "webengine_available", lambda: False)
    monkeypatch.setattr(vb, "webengine_available", lambda: False)
    monkeypatch.setattr(vs, "make_vhub_profile", lambda parent=None: None)

    class _StubLoader(QObject):
        loaded = Signal(str, object)
        challenge_required = Signal(str, str, str)
        failed = Signal(str, str)

        def fetch_async(self, *_args, **_kwargs) -> str:
            return "req-stub"

        def cancel(self, *_args, **_kwargs) -> None:
            pass

        def shutdown(self) -> None:
            pass

    class _StubResolver(QObject):
        resolved = Signal(str, object)
        challenge_required = Signal(str, str, str)
        failed = Signal(str, str)

        def resolve_async(self, *_args, **_kwargs) -> str:
            return "sreq-stub"

        def cancel(self, *_args, **_kwargs) -> None:
            pass

        def shutdown(self) -> None:
            pass

    section = vs.VhubSection(catalog_loader=_StubLoader(), stream_resolver=_StubResolver())
    monkeypatch.setattr(section, "_open_gate_dialog", lambda *_args, **_kwargs: None)
    try:
        section.resize(960, 640)
        section.show()
        qapp.processEvents()
        assert section.card_model.rowCount() == 0

        # Empty catalog failure: CTA shown only in EmptyState, never duplicated in StateLine.
        section._catalog_req_id = "req-fail"
        section._on_catalog_failed("req-fail", "连接超时")
        qapp.processEvents()

        assert section.body_stack.currentWidget() is section.empty_state
        empty_btns = [b for b in section.empty_state.findChildren(QPushButton) if not b.isHidden()]
        state_btns = [b for b in section.state.findChildren(QPushButton) if not b.isHidden() and section.state.isVisible()]
        assert any("重试" in b.text() for b in empty_btns)
        assert section.state.isHidden() is True
        assert state_btns == []

        # Empty catalog challenge: CTA shown only in EmptyState, never duplicated in StateLine / verify_btn.
        section._catalog_req_id = "req-chal"
        section._on_catalog_challenge("req-chal", "https://example.invalid/gate", "cloudflare")
        qapp.processEvents()

        assert section.body_stack.currentWidget() is section.empty_state
        empty_btns = [b for b in section.empty_state.findChildren(QPushButton) if not b.isHidden()]
        assert any("站点验证" in b.text() for b in empty_btns)
        assert section.verify_btn.isHidden() is True
        assert section.state.isHidden() is True
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)


def test_capture_page_skips_hidden_dock_rebuild_and_flushes_on_show(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from cozone.core.settings import Settings
    from cozone.gui.studio.engine_host import StudioHost
    from cozone.gui.studio.page_capture import CapturePage

    host = StudioHost(Settings(out_dir=str(tmp_path / "downloads")))
    page = CapturePage(host)
    try:
        assert page.isVisible() is False

        live_calls = 0
        recent_calls = 0
        orig_live = page._refresh_live_queue_card
        orig_recent = page._refresh_recent_done_card

        def _spy_live():
            nonlocal live_calls
            live_calls += 1
            return orig_live()

        def _spy_recent():
            nonlocal recent_calls
            recent_calls += 1
            return orig_recent()

        monkeypatch.setattr(page, "_refresh_live_queue_card", _spy_live)
        monkeypatch.setattr(page, "_refresh_recent_done_card", _spy_recent)

        page._dock_dirty = False
        page._schedule_right_dock_refresh()
        page._refresh_right_dock()
        page._refresh_right_dock()
        qapp.processEvents()

        assert live_calls == 0
        assert recent_calls == 0
        assert page._dock_dirty is True
        assert not page._queue_refresh_timer.isActive()

        # Showing the page flushes the deferred dock rebuild exactly once.
        page.resize(960, 640)
        page.show()
        qapp.processEvents()
        deadline = time.monotonic() + 1.0
        while page._dock_dirty and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)

        assert page._dock_dirty is False
        assert live_calls == 1
        assert recent_calls == 1
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        _flush_qt(qapp)
