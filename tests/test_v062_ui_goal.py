"""End-to-end regression suite for OmniGrab v0.62.0 Studio UI 2.0 (P0-P3)."""
from __future__ import annotations

from dataclasses import fields

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QListView

from cozone import __version__
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 5) -> None:
    for _ in range(ticks):
        app_inst.processEvents()


def test_v062_themes_accents_density_scale_and_settings_contract(app, tmp_path, monkeypatch):
    """P0-1 + P3-1: 2 themes, 6 accents, 3 densities, 4 UI scales, mono_font & v027 tail preservation."""
    from cozone.core import settings as S
    from cozone.gui.studio.theme import (
        ACCENT_PRESETS,
        DENSITY_METRICS,
        STUDIO_THEMES,
        UI_SCALES,
        build_studio_qss,
        mono_font,
        studio_theme,
    )

    assert tuple(int(x) for x in __version__.split(".")[:2]) >= (0, 62)
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    field_names = [f.name for f in fields(S.Settings)]
    assert field_names[-5:] == ["audios", "documents", "motion_mode", "animation_fps", "notified_v027"]

    assert STUDIO_THEMES == ("obsidian", "alabaster")
    assert len(ACCENT_PRESETS) == 6
    assert set(DENSITY_METRICS.keys()) == {"compact", "comfortable", "relaxed"}
    assert UI_SCALES == (90, 100, 110, 120)

    for th in STUDIO_THEMES:
        for acc in ("cobalt", "emerald", "violet"):
            qss = build_studio_qss(th, accent_key=acc, density="compact", scale_pct=110)
            assert "studioEmptyState" in qss and "netdiskFlatTable" in qss

    mf = mono_font(9.0, bold=True)
    assert mf.pointSizeF() == 9.0

    s = S.Settings(out_dir=str(tmp_path / "dl"))
    s.theme = "midnight"
    s.ui_accent = "emerald"
    s.ui_density = "compact"
    s.ui_scale = 110
    s.motion_mode = "reduced"
    s.save()

    loaded = S.Settings.load()
    assert loaded.theme == "midnight"
    assert loaded.ui_accent == "emerald"
    assert loaded.ui_density == "compact"
    assert loaded.ui_scale == 110
    assert loaded.motion_mode == "reduced"

    studio_theme.apply("alabaster", accent="coral", density="relaxed", scale=120, reduced_motion=True)
    assert studio_theme.name == "alabaster"
    assert not studio_theme.is_dark
    assert studio_theme.accent_key == "coral"
    assert studio_theme.density == "relaxed"
    assert studio_theme.scale_pct == 120
    assert studio_theme.reduced_motion is True
    # Legacy theme aliases normalize gracefully to the 2-theme contract
    studio_theme.apply("paper")
    assert studio_theme.name == "alabaster" and not studio_theme.is_dark
    studio_theme.apply("midnight")
    assert studio_theme.name == "obsidian" and studio_theme.is_dark
    studio_theme.apply("obsidian", accent="cobalt", density="comfortable", scale=100, reduced_motion=False)


def test_v062_netdisk_ui_redesign_empty_counts_copy_and_mirror_drawer(app, tmp_path):
    """P0-2 + P0-3: flat table, empty state, live platform counts, click-to-copy code, grouped mirror drawer."""
    from cozone.core.netdisk_search_models import NetdiskHit
    from cozone.core.netdisk_search_store import NetdiskSourceStore
    from cozone.gui.studio.netdisk_search_widget import NetdiskSearchWidget

    store = NetdiskSourceStore(tmp_path)
    w = NetdiskSearchWidget(store=store, embedded_in_discover=True)
    try:
        # Embedded mode hides duplicate source manager button & uses borderless flat table
        assert w.sources_btn.isHidden()
        assert w.table.objectName() == "netdiskFlatTable"
        assert w.results_stack.currentWidget() is w.empty_state

        hits = [
            NetdiskHit(
                platform="lanzou",
                title="PotPlayer 绿色版",
                url="https://wwa.lanzoum.com/iDemo1",
                password="ab12",
                source_id="mpyit",
                source_name="殁漂遥",
            ),
            NetdiskHit(
                platform="baidu",
                title="PotPlayer 绿色版",
                url="https://pan.baidu.com/s/1Demo2",
                password="xy89",
                source_id="pansou",
                source_name="PanSou",
            ),
        ]
        w._all_hits = hits
        w._render_table()
        assert w.results_stack.currentWidget() is w.table
        assert "(2)" in w._plat_buttons["all"].text()
        assert "(1)" in w._plat_buttons["lanzou"].text()
        assert "(1)" in w._plat_buttons["baidu"].text()

        # Single-click col 2 copies access code immediately
        msgs: list[str] = []
        w.status_message.connect(msgs.append)
        w._on_cell_clicked(0, 2)
        assert QApplication.clipboard().text() == "ab12"
        assert any("ab12" in m for m in msgs)

        # Grouped view exposes mirror comparison drawer signal on clicking col 3
        inspected: list = []
        w.inspect_group_requested.connect(inspected.append)
        w.grouped_view_btn.setChecked(True)
        assert w.table.rowCount() == 1
        w._on_cell_clicked(0, 3)
        assert len(inspected) == 1 and len(inspected[0].hits) == 2
    finally:
        w.shutdown()
        w.deleteLater()
        _flush(app)


def test_v062_shell_badges_responsive_palette_toast_and_overlays(app, tmp_path, monkeypatch):
    """P1-1 + P1-2 + P1-3 + P3-2 + P3-3: Nav badges, narrow auto-collapse, keyboard Ctrl+K, Toast stack, MiniPill, F1."""
    from cozone.core import settings as S
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    s = S.Settings(out_dir=str(tmp_path / "dl"))
    s.theme = "obsidian"
    s.motion_mode = "reduced"
    s.check_updates = False
    s.health_probe = False
    win = StudioWindow(s)
    try:
        win.show()
        _flush(app)

        # Multi-toast stack up to 3 semantic items
        win.toast.flash("已添加 1 个任务", duration_ms=10_000)
        win.toast.flash("警告：源处于冷却中", duration_ms=10_000)
        win.toast.flash("下载失败：网络断开", duration_ms=10_000)
        win.toast.flash("已保存配置", duration_ms=10_000)
        assert win.toast.active_count == 3

        # Responsive narrow width auto-collapses NavRail & compacts OmniBar
        win.resize(980, 700)
        _flush(app)
        assert win._rail_collapsed is True
        assert win.omnibar._compact is True
        win.resize(1240, 820)
        _flush(app)
        assert win._rail_collapsed is True
        assert win.omnibar._compact is False

        # NavRailButton badge counter
        win._nav_buttons["transfers"].set_badge(5, "accent")
        assert win._nav_buttons["transfers"].badge_count == 5

        # Keyboard-first Ctrl+K palette navigation (Down + Enter)
        win.cmd_palette.popup()
        assert win.cmd_palette.isVisible()
        ev_down = QKeyEvent(QEvent.KeyPress, Qt.Key_Down, Qt.NoModifier)
        win.cmd_palette.eventFilter(win.cmd_palette._input, ev_down)
        assert win.cmd_palette._selected_idx == 1
        assert win.cmd_palette.activate_selected() is True
        assert win._current_page in ("capture", "discover", "live_home")
        assert not win.cmd_palette.isVisible()

        # QuickHelpOverlay (F1) toggle & Esc dismiss
        win.quick_help.toggle()
        assert win.quick_help.isVisible()
        win._handle_escape()
        assert not win.quick_help.isVisible()

        # Floating Mini Download Pill toggle & metrics
        win.toggle_mini_pill()
        assert win.mini_pill.isVisible()
        win.mini_pill.update_metrics(speed_bps=2_097_152, running=1, queued=2, avg_pct=45.0, paused=False)
        assert "MB/s" in win.mini_pill.speed_lbl.text()
        win.toggle_mini_pill()
        assert not win.mini_pill.isVisible()

        # Transfers empty state + sparkline
        win.switch_page("transfers")
        assert win.page_transfers.queue_stack.currentWidget() is win.page_transfers.queue_empty_state
        win.page_transfers.sparkline.push_speed(1_500_000)
        assert "峰值" in win.page_transfers.sparkline.toolTip()
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(app)


def test_v062_control_center_and_library_upgrades(app, tmp_path, monkeypatch):
    """P2-1 + P2-2: ControlCenter top PillSegment + card search + dirty bar; Library grid/list + slider + empty."""
    from cozone.core import settings as S
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    s = S.Settings(out_dir=str(tmp_path / "dl"))
    s.theme = "obsidian"
    s.motion_mode = "reduced"
    s.check_updates = False
    s.health_probe = False
    win = StudioWindow(s)
    try:
        win.show()
        _flush(app)

        # Control Center: top PillSegment (no left sub-rail), live card filtering & dirty bar
        win.switch_page("control")
        cc = win.page_control
        assert not hasattr(cc, "_sub_rail")
        assert cc.dirty_bar.isHidden()

        # Card-level search switches to matching tab & filters non-matching cards
        cc.search_box.setText("二维码")
        assert cc.sub_seg.current == "general"
        cc.search_box.clear()

        # Changing appearance shows dirty bar, saving persists & clears dirty bar
        idx_light = cc.theme_combo.findData("light")
        assert idx_light >= 0
        cc.theme_combo.setCurrentIndex(idx_light)
        idx_teal = cc.accent_combo.findData("teal")
        cc.accent_combo.setCurrentIndex(idx_teal)
        assert not cc.dirty_bar.isHidden()
        cc.save_settings()
        assert cc.dirty_bar.isHidden()
        reloaded = S.Settings.load()
        assert reloaded.theme == "light"
        assert reloaded.ui_accent == "teal"

        # Library view mode toggle (grid <-> list), thumbnail slider & empty state
        win.switch_page("library")
        lib_p = win.page_library
        lib_p.refresh()
        assert lib_p.gallery_stack.currentWidget() is lib_p.empty_state
        lib_p.tile_slider.setValue(240)
        assert lib_p.delegate._tile_w == 240
        lib_p.view_mode_seg.set_current("list", emit=True)
        assert lib_p.view.viewMode() == QListView.ListMode
        assert lib_p.tile_slider.isHidden()
        lib_p.view_mode_seg.set_current("grid", emit=True)
        assert lib_p.view.viewMode() == QListView.IconMode
        assert not lib_p.tile_slider.isHidden()
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(app)
