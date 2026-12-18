"""Offline unit & offscreen integration tests for v1.0.0 GlobalCommandPalette upgrades."""
from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QGraphicsDropShadowEffect, QWidget

from cozone.core.settings import Settings, tasks_file
from cozone.gui.studio import accounts_overlay, page_control_center, window as studio_win_mod
from cozone.gui.studio.theme import studio_theme
from cozone.gui.studio.widgets_palette import (
    GlobalCommandPalette,
    build_default_window_commands,
    format_shortcut_hint,
    score_command_match,
)
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(page_control_center, accounts_overlay, studio_win_mod)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


def _sample_commands(log: list[str] | None = None):
    sink = log if log is not None else []
    return [
        ("影院", "Ctrl+Shift+1", lambda: sink.append("ws:cinema")),
        ("直播", "Ctrl+Shift+2", lambda: sink.append("ws:live")),
        ("音乐", "Ctrl+Shift+3", lambda: sink.append("ws:music")),
        ("采集", "Ctrl+Shift+4", lambda: sink.append("ws:grab")),
        ("直播 · 源管理", "直播频道与源列表", lambda: sink.append("page:live_sources")),
        ("全网搜源", "Ctrl+2", lambda: sink.append("page:discover")),
        ("订阅追更", "Ctrl+5", lambda: sink.append("page:subscriptions")),
        ("控制中心", "Ctrl+7", lambda: sink.append("page:control")),
        ("主题 · 深色", "Obsidian", lambda: sink.append("theme:obsidian")),
        ("主题 · 午夜冷灰", "Midnight", lambda: sink.append("theme:midnight")),
        ("主题 · 浅色", "Alabaster", lambda: sink.append("theme:alabaster")),
        ("主题 · 暖纸", "Warm Paper", lambda: sink.append("theme:paper")),
        ("账号与会员", "Alt+A", lambda: sink.append("accounts")),
        ("健康检测 · 探测平台连通", "控制中心 · 诊断与可用性", lambda: sink.append("health")),
        ("诊断 · 生成脱敏诊断包", "控制中心 · 清理与健康", lambda: sink.append("diag")),
        ("配置备份 · 导出备份包", "脱敏配置迁移与备份", lambda: sink.append("backup:export")),
        ("配置备份 · 恢复备份包", "从备份包导入恢复设置", lambda: sink.append("backup:import")),
    ]


def test_empty_placeholder_and_accessible_name_lock(qapp: QApplication) -> None:
    host = QWidget()
    host.resize(640, 440)
    pal = GlobalCommandPalette(host, _sample_commands())
    try:
        assert pal._input.placeholderText() == ""
        assert bool(pal._input.accessibleName().strip())
        assert pal.graphicsEffect() is None
        assert not pal.findChildren(QGraphicsDropShadowEffect)
    finally:
        pal.close()
        pal.deleteLater()
        host.close()
        host.deleteLater()
        _flush(qapp)


def test_multi_token_and_subsequence_matching(qapp: QApplication) -> None:
    host = QWidget()
    host.resize(640, 440)
    pal = GlobalCommandPalette(host, _sample_commands())
    try:
        pal._rebuild("浅色 主题")
        labels = [lbl for lbl, _h, _fn in pal._entries]
        assert labels == ["主题 · 浅色"]

        pal._rebuild("直播 源")
        labels = [lbl for lbl, _h, _fn in pal._entries]
        assert labels == ["直播 · 源管理"]

        # Mixed alias + Chinese/English multi-token queries
        pal._rebuild("qs zt")
        assert [lbl for lbl, _h, _fn in pal._entries] == ["主题 · 浅色"]

        pal._rebuild("theme 暖纸")
        assert [lbl for lbl, _h, _fn in pal._entries] == ["主题 · 暖纸"]

        pal._rebuild("bf 恢复")
        assert [lbl for lbl, _h, _fn in pal._entries] == ["配置备份 · 恢复备份包"]

        # Case-insensitive subsequence matching across English & Chinese labels/hints
        pal._rebuild("albs")
        assert pal._entries and pal._entries[0][0] == "主题 · 浅色"

        pal._rebuild("mdnt")
        assert pal._entries and pal._entries[0][0] == "主题 · 午夜冷灰"

        pal._rebuild("csh2")
        assert pal._entries and pal._entries[0][0] == "直播"

        pal._rebuild("全源")
        assert any(lbl == "全网搜源" for lbl, _h, _fn in pal._entries)

        pal._rebuild("订更")
        assert any(lbl == "订阅追更" for lbl, _h, _fn in pal._entries)
    finally:
        pal.close()
        pal.deleteLater()
        host.close()
        host.deleteLater()
        _flush(qapp)


@pytest.mark.parametrize(
    ("alias_query", "expected_keyword", "forbidden_exact"),
    [
        ("yy", "影院", "音乐"),
        ("yingyuan", "影院", "音乐"),
        ("zb", "直播", ""),
        ("zhibo", "直播", ""),
        ("yyg", "音乐", "影院"),
        ("yinyue", "音乐", "影院"),
        ("cj", "采集", ""),
        ("caiji", "采集", ""),
        ("sz", "控制中心", ""),
        ("shezhi", "控制中心", ""),
        ("zt", "主题", ""),
        ("theme", "主题", ""),
        ("bf", "配置备份", ""),
        ("backup", "配置备份", ""),
        ("zd", "诊断", ""),
        ("diag", "诊断", ""),
    ],
)
def test_builtin_cjk_pinyin_and_keyword_aliases(
    qapp: QApplication,
    alias_query: str,
    expected_keyword: str,
    forbidden_exact: str,
) -> None:
    host = QWidget()
    host.resize(640, 440)
    pal = GlobalCommandPalette(host, _sample_commands())
    try:
        pal._rebuild(alias_query)
        matched_labels = [lbl for lbl, _h, _fn in pal._entries]
        assert matched_labels, f"Expected matches for {alias_query!r}"
        assert expected_keyword in matched_labels[0] or any(
            expected_keyword in lbl for lbl in matched_labels
        )
        if forbidden_exact:
            assert forbidden_exact not in matched_labels
    finally:
        pal.close()
        pal.deleteLater()
        host.close()
        host.deleteLater()
        _flush(qapp)


def test_partial_pinyin_prefix_and_custom_cjk_initials(qapp: QApplication) -> None:
    assert score_command_match("yingyu", "影院", "Ctrl+Shift+1") > 0
    assert score_command_match("zhib", "直播", "Ctrl+Shift+2") > 0
    assert score_command_match("shez", "控制中心", "Ctrl+7") > 0
    assert score_command_match("backu", "配置备份 · 导出备份包", "") > 0

    host = QWidget()
    pal = GlobalCommandPalette(host, [("打开下载目录", "Ctrl+O", lambda: None)])
    try:
        pal._rebuild("dkxz")
        assert [lbl for lbl, _h, _fn in pal._entries] == ["打开下载目录"]
    finally:
        pal.close()
        pal.deleteLater()
        host.close()
        host.deleteLater()
        _flush(qapp)


def test_macos_vs_windows_shortcut_badges_and_footer(qapp: QApplication, monkeypatch) -> None:
    assert format_shortcut_hint("Ctrl+Shift+1", platform="win32") == "Ctrl+Shift+1"
    assert format_shortcut_hint("Alt+Enter", platform="win32") == "Alt+Enter"
    assert format_shortcut_hint("Ctrl+Shift+1", platform="darwin") == "⌘⇧1"
    assert format_shortcut_hint("Ctrl+Alt+Shift+K", platform="darwin") == "⌘⌥⇧K"
    assert format_shortcut_hint("Alt+Enter", platform="darwin") == "⌥Enter"
    assert format_shortcut_hint("Ctrl+K", platform="darwin") == "⌘K"
    # Descriptive English theme names must never be mangled on darwin
    assert format_shortcut_hint("Alabaster", platform="darwin") == "Alabaster"
    assert (
        format_shortcut_hint("Obsidian / Midnight / Alabaster / Warm Paper", platform="darwin")
        == "Obsidian / Midnight / Alabaster / Warm Paper"
    )

    host = QWidget()
    host.resize(640, 440)
    cmds = [
        ("影院", "Ctrl+Shift+1", lambda: None),
        ("账号与会员", "Alt+A", lambda: None),
        ("主题 · 浅色", "Alabaster", lambda: None),
    ]
    pal = GlobalCommandPalette(host, cmds)
    try:
        monkeypatch.setattr(sys, "platform", "win32")
        pal.popup()
        _flush(qapp)
        win_hints = [lbl.text() for lbl in pal._hint_labels]
        assert win_hints == ["Ctrl+Shift+1", "Alt+A", "Alabaster"]
        assert "Ctrl+K" in pal._footer_lbl.text()
        assert "⌘" not in pal._footer_lbl.text()
        assert pal._hint_labels[0].objectName() == "studioShortcutPill"
        assert pal._hint_labels[2].objectName() != "studioShortcutPill"
        pal.dismiss()

        monkeypatch.setattr(sys, "platform", "darwin")
        pal.popup()
        _flush(qapp)
        mac_hints = [lbl.text() for lbl in pal._hint_labels]
        assert mac_hints == ["⌘⇧1", "⌥A", "Alabaster"]
        assert "⌘K" in pal._footer_lbl.text()
        assert "Ctrl" not in pal._footer_lbl.text()
        assert all("Ctrl" not in h and "Alt+" not in h and "Shift" not in h for h in mac_hints)
        pal.dismiss()
    finally:
        pal.close()
        pal.deleteLater()
        host.close()
        host.deleteLater()
        _flush(qapp)


def test_keyboard_navigation_and_recent_command_mru_boost(qapp: QApplication) -> None:
    executed: list[str] = []
    host = QWidget()
    host.resize(640, 440)
    host.show()
    pal = GlobalCommandPalette(host, _sample_commands(executed))
    try:
        pal.popup()
        _flush(qapp)
        assert pal.isVisible()
        assert pal._selected_idx == 0
        assert pal._entries[0][0] == "影院"

        # Up from index 0 wraps cleanly to the last entry
        ev_up = QKeyEvent(QEvent.KeyPress, Qt.Key_Up, Qt.NoModifier)
        assert pal.eventFilter(pal._input, ev_up) is True
        assert pal._selected_idx == len(pal._entries) - 1

        # Down wraps back to 0, then moves to 1 ("直播")
        ev_down = QKeyEvent(QEvent.KeyPress, Qt.Key_Down, Qt.NoModifier)
        pal.eventFilter(pal._input, ev_down)
        assert pal._selected_idx == 0
        pal.eventFilter(pal._input, ev_down)
        assert pal._selected_idx == 1

        # Enter executes "直播", records MRU, and dismisses
        ev_enter = QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier)
        assert pal.eventFilter(pal._input, ev_enter) is True
        _flush(qapp)
        assert executed == ["ws:live"]
        assert not pal.isVisible()
        assert pal.recent_commands == ("直播",)

        # Next popup promotes "直播" to top (#0) on empty query
        pal.popup()
        _flush(qapp)
        assert pal._entries[0][0] == "直播"
        assert pal._entries[1][0] == "影院"

        # Filter for themes ("zt"), select "主题 · 暖纸", and execute via Enter
        pal._input.setText("zt")
        _flush(qapp)
        paper_idx = next(i for i, (lbl, _h, _fn) in enumerate(pal._entries) if lbl == "主题 · 暖纸")
        for _ in range(paper_idx):
            pal.eventFilter(pal._input, QKeyEvent(QEvent.KeyPress, Qt.Key_Down, Qt.NoModifier))
        assert pal._entries[pal._selected_idx][0] == "主题 · 暖纸"
        pal.eventFilter(pal._input, QKeyEvent(QEvent.KeyPress, Qt.Key_Enter, Qt.NoModifier))
        _flush(qapp)
        assert executed[-1] == "theme:paper"
        assert pal.recent_commands[:2] == ("主题 · 暖纸", "直播")

        # Ambiguous query "zt" now boosts recently used "主题 · 暖纸" to #0!
        pal.popup()
        pal._input.setText("zt")
        _flush(qapp)
        assert pal._entries[0][0] == "主题 · 暖纸"

        # Escape dismisses without executing any extra action
        before_cnt = len(executed)
        QApplication.sendEvent(pal, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
        _flush(qapp)
        assert not pal.isVisible()
        assert len(executed) == before_cnt

        pal.clear_recent()
        assert pal.recent_commands == ()
    finally:
        pal.close()
        pal.deleteLater()
        host.close()
        host.deleteLater()
        _flush(qapp)


def test_set_commands_and_register_compatibility(qapp: QApplication) -> None:
    calls: list[str] = []
    host = QWidget()
    host.resize(640, 440)
    pal = GlobalCommandPalette(host, [])
    try:
        pal.set_commands([("初始命令", "Ctrl+1", lambda: calls.append("init"))])
        pal.register("扩展三参", "Ctrl+2", lambda: calls.append("three"))
        pal.register("扩展双参", lambda: calls.append("two"), shortcut="Alt+2")
        pal._rebuild("")
        assert [lbl for lbl, _h, _fn in pal._entries] == ["初始命令", "扩展三参", "扩展双参"]
        assert pal._entries[2][1] == format_shortcut_hint("Alt+2")

        # Re-registering same label updates callback in place without duplicating row
        pal.register("扩展三参", "Ctrl+2", lambda: calls.append("three_v2"))
        pal._rebuild("扩展三参")
        assert len(pal._entries) == 1
        assert pal.activate_selected() is True
        assert calls == ["three_v2"]
    finally:
        pal.close()
        pal.deleteLater()
        host.close()
        host.deleteLater()
        _flush(qapp)


def test_build_default_window_commands_uses_safe_non_hydrating_checks(qapp: QApplication) -> None:
    events: list[str] = []
    hydrated = {"page_control": 0}

    class _FakeControlCenter:
        def select_tab(self, key: str) -> None:
            events.append(f"tab:{key}")

        def _run_health_probe(self) -> None:
            events.append("probe:run")

        def _build_diagnostics(self) -> None:
            events.append("diag:build")

        def export_config_capsule(self) -> None:
            events.append("capsule:export")

        def import_config_capsule(self) -> None:
            events.append("capsule:import")

    class _MockWin(QWidget):
        def switch_workspace(self, ws_id: str, *, target_page: str | None = None) -> None:
            events.append(f"ws:{ws_id}:{target_page or ''}")

        def switch_page(self, key: str) -> None:
            events.append(f"page:{key}")

        def _apply_theme_pref(self, pref: str) -> None:
            events.append(f"theme:{pref}")

        def open_accounts(self) -> None:
            events.append("accounts:open")

        @property
        def page_control(self):
            hydrated["page_control"] += 1
            return _FakeControlCenter()

    mock_win = _MockWin()
    try:
        discovered = build_default_window_commands(mock_win)
        # Building the command list MUST NOT hydrate lazy @property page_control!
        assert hydrated["page_control"] == 0

        by_label = {lbl: fn for lbl, _h, fn in discovered}
        for required_label in (
            "影院",
            "直播",
            "音乐",
            "采集",
            "主题 · 深色",
            "主题 · 午夜冷灰",
            "主题 · 浅色",
            "主题 · 暖纸",
            "账号与会员",
            "健康检测 · 探测平台连通",
            "诊断 · 生成脱敏诊断包",
            "配置备份 · 导出备份包",
            "配置备份 · 恢复备份包",
        ):
            assert required_label in by_label, f"Missing {required_label!r} in discovered commands"

        by_label["影院"]()
        by_label["直播"]()
        by_label["音乐"]()
        by_label["采集"]()
        by_label["主题 · 深色"]()
        by_label["主题 · 午夜冷灰"]()
        by_label["主题 · 浅色"]()
        by_label["主题 · 暖纸"]()
        by_label["账号与会员"]()
        assert hydrated["page_control"] == 0

        by_label["健康检测 · 探测平台连通"]()
        by_label["诊断 · 生成脱敏诊断包"]()
        by_label["配置备份 · 导出备份包"]()
        by_label["配置备份 · 恢复备份包"]()

        assert "ws:cinema:" in events
        assert "ws:live:" in events
        assert "ws:music:music_discover" in events
        assert "ws:grab:" in events
        assert "theme:obsidian" in events
        assert "theme:midnight" in events
        assert "theme:alabaster" in events
        assert "theme:paper" in events
        assert "accounts:open" in events
        assert "probe:run" in events
        assert "diag:build" in events
        assert "capsule:export" in events
        assert "capsule:import" in events
    finally:
        mock_win.close()
        mock_win.deleteLater()
        _flush(qapp)


def test_studio_window_cmd_palette_enrichment_preserves_lazy_pages_and_jumps(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio import page_live

    monkeypatch.setattr(page_live.LiveHubPage, "load_source", lambda *_a, **_k: None)
    monkeypatch.setattr(page_live.LiveHubPage, "_start_source_load", lambda *_a, **_k: None)
    monkeypatch.setattr(page_live.LiveHubPage, "_start_probe", lambda *_a, **_k: None)

    out = tmp_path / "dl"
    out.mkdir(parents=True, exist_ok=True)
    tf = tasks_file()
    if tf.exists():
        tf.unlink(missing_ok=True)
    s = Settings.load()
    s.out_dir = str(out)
    s.theme = "obsidian"
    s.check_updates = False
    s.auto_update_kernel = False
    s.watch_clipboard = False
    s.minimize_to_tray = False
    s.restore_tasks = False

    win = StudioWindow(s)
    if win.page_cinema is not None:
        win.page_cinema._init_load_timer.stop()
    win.host.set_paused(True)
    win.show()
    _flush(qapp)
    try:
        pal = win.cmd_palette
        pal.popup()
        _flush(qapp)
        # Lazy ControlCenterPage remains unhydrated until explicitly invoked
        assert win._page_control is None
        # First 2 rows remain 影院 and 直播 for full backward compatibility
        assert pal._entries[0][0] == "影院"
        assert pal._entries[1][0] == "直播"

        # Multi-token search switches StudioWindow directly to Alabaster light theme
        pal._input.setText("浅色 主题")
        _flush(qapp)
        assert pal._entries and pal._entries[0][0] == "主题 · 浅色"
        assert pal.activate_selected() is True
        _flush(qapp)
        assert studio_theme.name == "alabaster"

        # Switch back to obsidian, then alias search "nz" ("主题 · 暖纸") normalizes to alabaster
        win._apply_theme_pref("obsidian")
        _flush(qapp)
        assert studio_theme.name == "obsidian"

        pal.popup()
        pal._input.setText("nz")
        _flush(qapp)
        assert pal._entries and pal._entries[0][0] == "主题 · 暖纸"
        assert pal.activate_selected() is True
        _flush(qapp)
        assert studio_theme.name == "alabaster"

        # Alias search "zb" jumps to Live workspace
        pal.popup()
        pal._input.setText("zb")
        _flush(qapp)
        assert pal._entries and pal._entries[0][0] == "直播"
        assert pal.activate_selected() is True
        _flush(qapp)
        assert win._current_workspace == "live"
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(qapp, 6)
        qt_helpers.flush_deferred_deletes()
