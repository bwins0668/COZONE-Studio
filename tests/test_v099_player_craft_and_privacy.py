"""COZONE v0.99.0 player privacy, unclipped 48-item queue, single-row transport & PiP craft gate tests.

Strictly 100% offline: all filesystem/env state is isolated under ``tmp_path`` and zero network calls occur.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
)

_FORBIDDEN_CYAN_RE = re.compile(r"#(?:22d3ee|38bdf8|06b6d4)", re.IGNORECASE)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


def _wait_until(qapp: QApplication, predicate, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(predicate())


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

    from cozone.core import db_credentials, settings

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(db_credentials, "default_credentials_path", lambda: app_root / "db-module" / "c.bin")
    for mod_name in (
        "cozone.gui.studio.cinema_player",
        "cozone.gui.studio.javdb_player_host",
        "cozone.gui.studio.javdb_player_window",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)
    return app_root


class _FakeMp(QObject):
    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    hasVideoChanged = Signal(bool)

    def __init__(self, call_log: list[str] | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.call_log = call_log if call_log is not None else []
        self.pos = 0
        self.dur = 3_600_000
        self.paused = False

    def position(self) -> int:
        return self.pos

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self.pos = int(ms)

    def duration(self) -> int:
        return self.dur

    def pause(self) -> None:
        self.paused = True
        self.call_log.append("mp.pause")

    def play(self) -> None:
        self.paused = False
        self.call_log.append("mp.play")

    def stop(self) -> None:
        self.pos = 0
        self.call_log.append("mp.stop")

    def setSource(self, qurl) -> None:  # noqa: N802
        self.call_log.append(f"mp.setSource:{qurl.toString()}")

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None


def _make_window(qapp: QApplication):
    from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow

    win = JavdbPlayerWindow(lambda: None)

    def _play_episode(item, route, ep, *, resume_ms=0, headers=None, **_kw):
        if win.player._mp is None:
            win.player._mp = _FakeMp(parent=win)
        win.player._cur_item = item
        win.player._cur_route = route
        win.player._cur_episode = ep
        win.player._playback_generation += 1
        win.player._dur_ms = win.player._mp.dur
        win.player._mp.pos = int(resume_ms or 0)
        win.player.playback_generation_changed.emit(win.player._playback_generation)
        return True

    win.player.play_episode = _play_episode
    return win


def _cand(idx: int, quality: str = "1080p"):
    from cozone.core.javdb_models import JavdbStreamCandidate

    return JavdbStreamCandidate(
        url=f"https://cdn.example.invalid/v099/{idx}/index.m3u8",
        label=f"线路 {idx}",
        kind="full",
        quality=quality,
    )


def test_os_titlebar_privacy_and_key_fallback(qapp: QApplication) -> None:
    from cozone.core.cinema_models import CinemaItem
    from cozone.gui.studio import javdb_player_window as mod

    win = _make_window(qapp)
    try:
        # Non-code explicit title MUST NEVER leak onto the Windows titlebar/taskbar.
        unsafe_item = CinemaItem(
            key="missav:vid-9901",
            title="Fail: explicit adult title should never reach OS titlebar",
            source_id="missav",
            source_name="missav",
            vod_id="Fail: explicit adult title should never reach OS titlebar",
            remarks="",
        )
        assert win.play(unsafe_item, [_cand(1)], headers_for=lambda _u: {}) is True
        qapp.processEvents()
        assert win.windowTitle() == "播放窗口"

        # _key() falls back to safe item.key so bookmarks & resume work for non-code vhub items.
        assert mod._key(unsafe_item) == "missav:vid-9901"
        win.player._mp.pos = 95_000
        assert win.add_bookmark() is True
        assert win.bookmarks.list("missav:vid-9901") == [95_000]

        # Valid AV codes keep displaying cleanly on the titlebar.
        for code in ("ABC-001", "HMN-916", "Aq5QRO", "FC2-5007383"):
            coded_item = CinemaItem(
                key=f"k:{code}",
                title=f"{code} 隐私标题不可见",
                source_id="javdb",
                source_name="JavDB",
                vod_id=code,
                remarks=f"{code} · 120 分钟",
            )
            assert win.play(coded_item, [_cand(1)], headers_for=lambda _u: {}) is True
            qapp.processEvents()
            assert win.windowTitle() == code
            assert mod._key(coded_item) == code
    finally:
        win.shutdown()
        _flush_qt(qapp)


def test_48_item_queue_unclipped_and_panel_controls(qapp: QApplication) -> None:
    from cozone.core.cinema_models import CinemaItem

    win = _make_window(qapp)
    try:
        items = [
            CinemaItem(
                key=f"missav:vid-{i:03d}",
                title=(
                    f"超长无番号中文标题测试条目_{i:02d}_用于验证四十八项队列在窄侧栏中绝不裁切移除图标"
                    if i % 2 == 0
                    else f"Long-Title-Item-{i:02d}-Verification-For-Unclipped-Queue-Viewport-Layout"
                ),
                source_id="missav",
                source_name="missav",
                vod_id=(
                    f"超长无番号中文标题测试条目_{i:02d}_用于验证四十八项队列绝不裁切"
                    if i % 2 == 0
                    else f"Long-Title-Item-{i:02d}-Verification-For-Unclipped-Queue"
                ),
                remarks="",
            )
            for i in range(48)
        ]

        assert win.play(items[0], [_cand(1)], headers_for=lambda _u: {}) is True
        for extra in items[1:]:
            assert win.enqueue(extra) is True

        win.resize(1120, 680)
        win.show()
        assert _wait_until(
            qapp,
            lambda: len(win.panel.findChildren(QPushButton, "dbPlayerQueueItem")) == 48,
            timeout_s=4.0,
        )
        qapp.processEvents()
        assert win.panel_shown is True

        vp = win.panel.viewport()
        vp_w = vp.width()
        assert vp_w >= 200

        queue_btns = win.panel.findChildren(QPushButton, "dbPlayerQueueItem")
        remove_btns = win.panel.findChildren(QPushButton, "dbPlayerQueueRemove")
        assert len(queue_btns) == 48
        assert len(remove_btns) == 47

        # Active row (index 0) is disabled; all other 47 rows stay enabled.
        assert queue_btns[0].isEnabled() is False
        assert all(b.isEnabled() for b in queue_btns[1:])

        # Active row 0 uses DemiBold QSS + 12px play icon: must elide with '…' and fit without mid-char clip.
        active_btn = queue_btns[0]
        assert active_btn.text().endswith("…"), f"Expected active row to elide cleanly, got {active_btn.text()!r}"
        bold_font = QFont(active_btn.font())
        bold_font.setWeight(QFont.Weight.DemiBold)
        assert QFontMetrics(bold_font).horizontalAdvance(active_btn.text()) <= active_btn.width() - 36

        for btn in queue_btns:
            assert btn.height() == 30
            assert btn.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored
            top_left = btn.mapTo(vp, QPoint(0, 0))
            assert 0 <= top_left.x()
            assert top_left.x() + btn.width() <= vp_w, f"Queue item overflowed viewport: {top_left.x() + btn.width()} > {vp_w}"

        for rem in remove_btns:
            assert rem.size().width() == 26 and rem.size().height() == 26
            assert rem.text() == ""
            assert not rem.icon().isNull()
            assert rem.toolTip() == "移除"
            assert rem.accessibleName() == "移除"
            top_left = rem.mapTo(vp, QPoint(0, 0))
            assert 0 <= top_left.x()
            assert top_left.x() + rem.width() <= vp_w, f"Queue remove btn clipped: {top_left.x() + rem.width()} > {vp_w}"
            sibling_item = rem.parentWidget().findChild(QPushButton, "dbPlayerQueueItem")
            assert sibling_item is not None
            assert sibling_item.geometry().right() < rem.geometry().left()

        # Verify bookmark & magnet secondary controls are flattened and clean.
        assert win.add_bookmark_btn.property("pill") is not True
        win.player._mp.pos = 12_000
        assert win.add_bookmark() is True
        qapp.processEvents()
        bm_removes = win.panel.findChildren(QPushButton, "dbPlayerBookmarkRemove")
        assert bm_removes and bm_removes[-1].size().width() == 26 and bm_removes[-1].size().height() == 26
        assert bm_removes[-1].text() == "" and not bm_removes[-1].icon().isNull()

        win.set_context(
            items[0],
            magnets=[SimpleNamespace(name="sample", magnet_uri="magnet:?xt=urn:btih:" + "b" * 40)],
        )
        qapp.processEvents()
        for name in ("dbPlayerMagnetCopy", "dbPlayerMagnetSend"):
            btn = win.panel.findChild(QPushButton, name)
            assert btn is not None and btn.height() == 26 and btn.property("tier") == "subtle"
    finally:
        win.shutdown()
        _flush_qt(qapp)


def test_single_row_tool_bar_at_720x480_and_window_chrome_stability(qapp: QApplication) -> None:
    from cozone.core.cinema_models import CinemaItem

    win = _make_window(qapp)
    try:
        it = CinemaItem(
            key="k1",
            title="ABC-001 标题",
            source_id="javdb",
            source_name="JavDB",
            vod_id="ABC-001",
            remarks="ABC-001 · 120 分钟",
        )
        assert win.play(it, [_cand(1, "1080p"), _cand(2, "720p")], headers_for=lambda _u: {}) is True
        win.resize(720, 480)
        win.show()
        qapp.processEvents()

        expected_names = {
            "dbPlayerAb",
            "dbPlayerStep",
            "dbPlayerStepBack",
            "dbPlayerRotate",
            "dbPlayerMirror",
            "dbPlayerSleep",
            "dbPlayerRemember",
            "dbPlayerOnTop",
            "dbPlayerHelp",
            "dbPlayerPanel",
            "dbPlayerLogin",
        }
        all_btns = win.tool_row.findChildren(QPushButton)
        assert {b.objectName() for b in all_btns} == expected_names

        visible_btns = [b for b in all_btns if not b.isHidden()]
        assert len(visible_btns) == 10
        ys = [b.geometry().y() for b in visible_btns]
        assert max(ys) - min(ys) <= 4, f"tool_row wrapped onto multiple rows at 720x480: ys={ys}"
        for b in visible_btns:
            assert win.tool_row.rect().contains(b.geometry()), f"{b.objectName()} outside tool_row"
            assert b.property("pill") is not True
            assert b.property("chrome") == "tool"
            assert len(re.sub(r"\s+", "", b.toolTip())) <= 20

        # Top strip buttons no longer use pill=True.
        assert win.back_btn.property("pill") is not True
        assert win.dock_btn.property("pill") is not True
        assert win.back_btn.text() == "← 返回"

        # 7 pure icon-only buttons are compact 28x28 with accessible names and tooltips.
        for icon_btn in (
            win.step_back_btn,
            win.step_btn,
            win.mirror_btn,
            win.remember_btn,
            win.ontop_btn,
            win.help_btn,
            win.panel_btn,
        ):
            assert icon_btn.text() == ""
            assert (icon_btn.width(), icon_btn.height()) == (28, 28)
            assert not icon_btn.icon().isNull()
            assert icon_btn.accessibleName().strip() != ""

        # Compact resting labels and dynamic expansion contracts.
        assert win.ab_btn.text() == "AB"
        assert win.rotate_btn.text() == "" and not win.rotate_btn.icon().isNull()
        assert win.sleep_btn.text() == "定时关闭" and not win.sleep_btn.icon().isNull()

        # Non-fullscreen windowed mode NEVER auto-hides _top_strip or tool_row.
        win._on_controls_idle_timeout()
        qapp.processEvents()
        assert win._top_strip.isVisible() is True
        assert win.tool_row.isVisible() is True
        assert win._controls_auto_hidden is False

        assert not _FORBIDDEN_CYAN_RE.search(win.styleSheet())
        assert win.findChildren(QGraphicsDropShadowEffect) == []
    finally:
        win.shutdown()
        _flush_qt(qapp)


def test_cinema_player_craft_cancel_order_and_subtitle_dialog(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
    from cozone.core.settings import Settings
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget
    from cozone.gui.studio.widgets import StudioDialogHeader

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    player = CinemaPlayerWidget(host)
    call_log: list[str] = []
    fake_mp = _FakeMp(call_log, parent=player)
    player._mp = fake_mp
    monkeypatch.setattr(player._proxy, "cancel_stream", lambda url="": call_log.append(f"cancel:{url}"))
    reg_counter = [0]

    def _fake_register(*_a, **_kw) -> str:
        reg_counter[0] += 1
        return f"http://127.0.0.1:49999/stream/tok{reg_counter[0]}/index.m3u8"

    monkeypatch.setattr(player._proxy, "register_stream", _fake_register)
    try:
        # Transport bar craft & zero raw emoji / capsule borders.
        assert player.next_ep_btn.text() == ""
        assert (player.next_ep_btn.width(), player.next_ep_btn.height()) == (30, 30)
        assert not player.next_ep_btn.icon().isNull()
        assert player.next_ep_btn.property("tier") == "ghost"
        assert player.next_ep_btn.property("pill") is not True

        for ctrl_btn in (player.mute_btn, player.settings_btn, player.pip_btn, player.fs_btn, player.rate_btn):
            assert ctrl_btn.property("pill") is not True
            assert len(re.sub(r"\s+", "", ctrl_btn.toolTip())) <= 20

        assert player.rate_btn.toolTip() == "倍速（C 切换，长按三倍速）"
        assert not player.settings_btn.icon().isNull()
        assert not player.pip_btn.icon().isNull()
        assert not player.fs_btn.icon().isNull()
        assert player.fs_btn.text() == "全屏"

        # Next banner uses solid #studioNextBanner instead of dashed #studioEmptyState.
        assert player._next_banner.objectName() == "studioNextBanner"
        assert "dashed" not in player._next_banner.styleSheet().lower()

        # v1.5.0 E10: spacing(4) windowed, spacing(0) in fullscreen to eliminate edge gaps, restored to 4 on exit.
        assert player._root_lay.spacing() == 4
        player.toggle_fullscreen()
        assert player._root_lay.spacing() == 0
        assert player.fs_btn.text() == "退出全屏"
        player.exit_fullscreen()
        assert player._root_lay.spacing() == 4
        assert player.fs_btn.text() == "全屏"

        # play_episode() and stop_playback() cancel active proxy stream strictly BEFORE mp.stop() & mp.setSource().
        ep1 = PlayEpisode(name="第01集", url="https://cdn.example.invalid/1.m3u8", index=0)
        ep2 = PlayEpisode(name="第02集", url="https://cdn.example.invalid/2.m3u8", index=1)
        route = PlayRoute(name="主线", source_id="s1", source_name="S1", episodes=(ep1, ep2))
        item = CinemaItem(key="c1", title="测试片", source_id="s1", source_name="S1", vod_id="v1", routes=(route,))

        assert player.play_episode(item, route, ep1) is True
        first_proxy = player._cur_proxy_url
        call_log.clear()

        assert player.play_episode(item, route, ep2) is True
        second_proxy = player._cur_proxy_url
        assert call_log.index(f"cancel:{first_proxy}") < call_log.index("mp.stop")
        assert call_log.index("mp.stop") < call_log.index("mp.setSource:")

        call_log.clear()
        player.stop_playback()
        assert call_log.index(f"cancel:{second_proxy}") < call_log.index("mp.stop")
        assert call_log.index("mp.stop") < call_log.index("mp.setSource:")

        # Subtitle dialog uses polish_studio_dialog + style_dialog_buttons while preserving contracts.
        dialog_checks: list[str] = []

        def _inspect_dialog() -> None:
            dlg = QApplication.activeModalWidget()
            if not isinstance(dlg, QDialog):
                QTimer.singleShot(15, _inspect_dialog)
                return
            try:
                assert dlg.property("studioModal") is True
                assert dlg.findChild(StudioDialogHeader) is not None
                q_edit = dlg.findChild(QLineEdit)
                assert q_edit is not None
                assert q_edit.placeholderText() == ""
                assert q_edit.accessibleName().strip() != ""
                btn_map = {b.text(): b for b in dlg.findChildren(QPushButton)}
                assert "搜索在线字幕" in btn_map
                assert "挂载选中字幕" in btn_map
                assert btn_map["挂载选中字幕"].property("tier") == "primary"
                assert btn_map["关闭"].property("tier") == "ghost"
            except Exception as exc:  # noqa: BLE001
                dialog_checks.append(f"{type(exc).__name__}: {exc}")
            finally:
                dlg.reject()

        QTimer.singleShot(20, _inspect_dialog)
        player._open_subtitle_dialog()
        assert dialog_checks == []
        assert not _FORBIDDEN_CYAN_RE.search(player._ctrl_bar.styleSheet())
        assert player.findChildren(QGraphicsDropShadowEffect) == []
    finally:
        player.shutdown()
        player.close()
        player.deleteLater()
        _flush_qt(qapp)


def test_pip_window_borderless_28px_hud_craft(qapp: QApplication) -> None:
    from cozone.gui.studio.pip_window import MiniPiPWindow

    pip = MiniPiPWindow(None)
    try:
        assert not hasattr(pip, "_dot_lbl")
        buttons = (
            pip.pin_btn,
            pip.restore_btn,
            pip.close_btn,
            pip.prev_btn,
            pip.play_btn,
            pip.next_btn,
            pip.mute_btn,
        )
        for btn in buttons:
            assert (btn.width(), btn.height()) == (28, 28)
            assert btn.text() == ""
            assert not btn.icon().isNull()
            assert "border: none" in btn.styleSheet()
            assert "1px solid" not in btn.styleSheet()
            assert len(re.sub(r"\s+", "", btn.toolTip())) <= 20
            assert not _FORBIDDEN_CYAN_RE.search(btn.styleSheet())
        assert pip.findChildren(QGraphicsDropShadowEffect) == []
    finally:
        pip.detach()
        pip.close()
        pip.deleteLater()
        _flush_qt(qapp)


def test_redteam_light_fullscreen_ctrl_bar_theme_disconnect_and_zero_toast_timer_leak(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    from cozone.core.cinema_models import CinemaItem
    from cozone.core.settings import Settings
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget
    from cozone.gui.studio.theme import studio_theme

    prev_theme = studio_theme.preference or studio_theme.name
    # 1. Light-theme fullscreen _ctrl_bar inside #000000 host paints opaque themed background (high contrast).
    outer = QFrame()
    outer.setStyleSheet("QFrame { background: #000000; border: none; }")
    outer_lay = QVBoxLayout(outer)
    outer_lay.setContentsMargins(0, 0, 0, 0)
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    player = CinemaPlayerWidget(host, outer)
    outer_lay.addWidget(player)
    try:
        assert player._ctrl_bar.testAttribute(Qt.WA_StyledBackground) is True
        assert player._top_bar.testAttribute(Qt.WA_StyledBackground) is True
        for light_theme, expected_bg in (("alabaster", "#e4e1db"), ("paper", "#e4e1db")):
            studio_theme.apply(light_theme, app=qapp)
            player.set_fullscreen_state(True)
            outer.resize(900, 560)
            outer.show()
            qapp.processEvents()
            img = player._ctrl_bar.grab().toImage()
            # Edge pixel of _ctrl_bar must paint themed Soft Sand light scrim (v1.4.0 translucent overlay),
            # never transparent black #000000.
            corner_col = img.pixelColor(1, 1)
            bg_luma = 0.2126 * corner_col.red() + 0.7152 * corner_col.green() + 0.0722 * corner_col.blue()
            assert bg_luma >= 200.0 and abs(corner_col.red() - 0xE4) <= 16 and abs(corner_col.green() - 0xE1) <= 16, (
                f"{light_theme} fullscreen _ctrl_bar bg={corner_col.name()} (luma={bg_luma:.1f}) != light Soft Sand (~{expected_bg})"
            )
            # Icon button in _ctrl_bar must render dark ink pixels over the light background.
            btn_img = player.settings_btn.grab().toImage()
            min_luma = min(
                (0.2126 * c.red() + 0.7152 * c.green() + 0.0722 * c.blue())
                for y in range(btn_img.height())
                for x in range(btn_img.width())
                for c in (btn_img.pixelColor(x, y),)
            )
            assert min_luma < 140.0, f"Low contrast icon in {light_theme}: min_luma={min_luma}"

        # 2. CinemaPlayerWidget.shutdown() disconnects studio_theme.theme_changed & guards _refresh_icons().
        icon_calls: list[str] = []
        orig_icon = studio_theme.icon
        player.shutdown()
        assert player._theme_bound is False
        assert player._shut is True
        studio_theme.icon = lambda name, *a, **kw: (icon_calls.append(name), orig_icon(name, *a, **kw))[1]
        try:
            player._refresh_icons()  # guarded when _shut is True
            studio_theme.theme_changed.emit("obsidian")
        finally:
            studio_theme.icon = orig_icon
        assert icon_calls == []
    finally:
        player.shutdown()
        outer.close()
        outer.deleteLater()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)

    # 3. JavdbPlayerWindow stops & clears all toast timers on stop_and_close() and shutdown().
    win = _make_window(qapp)
    try:
        items = [
            CinemaItem(
                key=f"k{i}",
                title=f"ABC-{i:03d} 测试",
                source_id="javdb",
                source_name="JavDB",
                vod_id=f"ABC-{i:03d}",
                remarks=f"ABC-{i:03d}",
            )
            for i in range(5)
        ]
        assert win.play(items[0], [_cand(1)], headers_for=lambda _u: {}) is True
        for extra in items[1:]:
            assert win.enqueue(extra) is True
        qapp.processEvents()

        win.stop_and_close()
        qapp.processEvents()
        active_after_close = [t for t in win.findChildren(QTimer) if t.isActive()]
        assert active_after_close == [], f"Active timers leaked after stop_and_close: {active_after_close}"

        win.shutdown()
        qapp.processEvents()
        active_after_shut = [t for t in win.findChildren(QTimer) if t.isActive()]
        assert active_after_shut == [], f"Active timers leaked after shutdown: {active_after_shut}"
    finally:
        win.shutdown()
        _flush_qt(qapp)
