"""COZONE Studio v1.4.0 D10 offline UX & parity tests for the standalone portal video window.

100% offline: uses in-memory media stubs, isolated tmp_path AppData, offscreen Qt rendering, zero network calls.
Covers:
1. Fullscreen tool_row unlock on mouse move / hover alongside transport controls + unified 3000ms auto-hide
   (strictly blocked while any popup/menu is active).
2. Cross-source stream switching (auto-failover, route/quality combo click, alternate source switch, unmonkeypatched
   play_episode load seek) preserving current_position_ms() instead of resetting to 0:00.
3. Unified keyboard controls & OSD copy with CinemaPlayerWidget: 5s arrow seek step, M = mute toggle,
   X/C/Z playback rate step/reset, long-press Right persistent "2.5x 倍速快进中" OSD until key release,
   and QMenu deleteLater() cleanup.
4. Strict privacy gate (zero disclosure tokens, zero #hex literals, tooltips <= 20 chars, WCAG >= 4.5:1 in
   obsidian & alabaster).
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QPointF, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QHoverEvent, QKeyEvent, QMouseEvent
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QLabel,
    QMenu,
    QPushButton,
    QWidget,
)

from cozone.core import db_credentials, settings
from cozone.core.cinema_models import CinemaItem
from cozone.core.javdb_models import JavdbStreamCandidate
from cozone.gui.studio import cinema_player as cp_mod
from cozone.gui.studio import javdb_player_window as player_mod
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tools.release_gate import FORBIDDEN_DISCLOSURE_RE

REPO_ROOT = Path(__file__).resolve().parents[1]
HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    inst = QApplication.instance() or QApplication([])
    studio_theme.apply("obsidian", app=inst)
    return inst


@pytest.fixture(autouse=True)
def _isolated_offline_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import urllib.request
    import requests

    def _forbid(*_args, **_kwargs):
        raise RuntimeError("offline test: external network call forbidden")

    monkeypatch.setattr(requests.Session, "request", _forbid)
    monkeypatch.setattr(urllib.request, "urlopen", _forbid)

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
    monkeypatch.setenv("COZONE_NO_DESKTOP_SHORTCUT", "1")
    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(db_credentials, "default_credentials_path", lambda: app_root / "db-module" / "c.bin")
    return app_root


def _flush_qt(qapp: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


def _rel_luminance(color: QColor) -> float:
    def _ch(v: int) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _ch(color.red()) + 0.7152 * _ch(color.green()) + 0.0722 * _ch(color.blue())


def _contrast_ratio(a: QColor, b: QColor) -> float:
    l1, l2 = _rel_luminance(a), _rel_luminance(b)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _sample_widget_contrast(root: QWidget, widget: QWidget) -> tuple[QColor, QColor, float]:
    img = root.grab().toImage()
    pos = widget.mapTo(root, QPoint(0, 0))
    rect = QRect(pos.x(), pos.y(), widget.width(), widget.height()).intersected(img.rect())
    assert rect.width() > 2 and rect.height() > 2, f"widget {widget.objectName()!r} has empty rect {rect}"
    counts: dict[int, int] = {}
    for yy in range(rect.top(), rect.bottom() + 1):
        for xx in range(rect.left(), rect.right() + 1):
            rgb = img.pixel(xx, yy) & 0x00FFFFFF
            counts[rgb] = counts.get(rgb, 0) + 1
    assert counts
    dom_rgb = max(counts.items(), key=lambda kv: kv[1])[0]
    bg = QColor((dom_rgb >> 16) & 0xFF, (dom_rgb >> 8) & 0xFF, dom_rgb & 0xFF)
    best_fg = bg
    best_ratio = 1.0
    for rgb in counts:
        cand = QColor((rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, rgb & 0xFF)
        ratio = _contrast_ratio(cand, bg)
        if ratio > best_ratio:
            best_ratio = ratio
            best_fg = cand
    return bg, best_fg, best_ratio


class _FakeMp(QObject):
    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    hasVideoChanged = Signal(bool)

    def __init__(self, parent: QObject | None = None, *, reset_pos_on_source: bool = False) -> None:
        super().__init__(parent)
        self.pos = 0
        self.dur = 3_600_000
        self.rate = 1.0
        self._state = QMediaPlayer.PlaybackState.PlayingState
        self._reset_pos_on_source = bool(reset_pos_on_source)
        self.seek_history: list[int] = []

    def playbackState(self):  # noqa: N802
        return self._state

    def position(self) -> int:
        return self.pos

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self.pos = max(0, min(self.dur, int(ms)))
        self.seek_history.append(self.pos)
        self.positionChanged.emit(self.pos)

    def duration(self) -> int:
        return self.dur

    def play(self) -> None:
        self._state = QMediaPlayer.PlaybackState.PlayingState
        self.playbackStateChanged.emit(self._state)

    def pause(self) -> None:
        self._state = QMediaPlayer.PlaybackState.PausedState
        self.playbackStateChanged.emit(self._state)

    def stop(self) -> None:
        self.pos = 0
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self.playbackStateChanged.emit(self._state)

    def setSource(self, _url) -> None:  # noqa: N802
        if self._reset_pos_on_source:
            self.pos = 0

    def setPlaybackRate(self, rate: float) -> None:  # noqa: N802
        self.rate = float(rate)

    def playbackRate(self) -> float:  # noqa: N802
        return self.rate

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None


def _demo_item(
    code: str = "DEMO-101",
    *,
    source_id: str = "site_a",
    source_name: str = "线路站A",
    vod_id: str = "a-101",
    title_suffix: str = "星海航线样本",
) -> CinemaItem:
    full_title = f"{code} {title_suffix}".strip() if code else title_suffix
    return CinemaItem(
        key=f"{source_id}:{vod_id}",
        title=full_title,
        source_id=source_id,
        source_name=source_name,
        vod_id=vod_id,
        remarks=f"{code} · 118 分钟" if code else "118 分钟",
    )


def _demo_cand(idx: int, quality: str = "1080p") -> JavdbStreamCandidate:
    return JavdbStreamCandidate(
        url=f"https://cdn.example.invalid/d10/{idx}/index.m3u8",
        label=f"线路 {idx}",
        kind="full",
        quality=quality,
    )


def _make_stub_window(qapp: QApplication):
    win = player_mod.JavdbPlayerWindow(lambda: None)
    calls: list[SimpleNamespace] = []

    def _play_episode(item, route, ep, *, resume_ms=0, headers=None, **_kw):
        if win.player._mp is None:
            win.player._mp = _FakeMp(win)
        win.player._cur_item = item
        win.player._cur_route = route
        win.player._cur_episode = ep
        win.player._playback_generation += 1
        win.player._dur_ms = win.player._mp.dur
        win.player._mp.pos = int(resume_ms or 0)
        win.player._mp.play()
        calls.append(
            SimpleNamespace(
                item=item,
                url=ep.url,
                resume_ms=int(resume_ms or 0),
                headers=dict(headers or {}),
            )
        )
        win.player.playback_generation_changed.emit(win.player._playback_generation)
        return True

    win.player.play_episode = _play_episode
    win.calls = calls  # type: ignore[attr-defined]
    return win


def _make_real_play_episode_window(qapp: QApplication, monkeypatch: pytest.MonkeyPatch):
    win = player_mod.JavdbPlayerWindow(lambda: None)
    fake_mp = _FakeMp(win.player, reset_pos_on_source=True)
    win.player._mp = fake_mp
    registered: list[str] = []

    def _fake_register(url: str, **_kw) -> str:
        registered.append(str(url))
        return f"http://127.0.0.1:49991/stream/d10_{len(registered)}/index.m3u8"

    monkeypatch.setattr(win.player._proxy, "register_stream", _fake_register)
    monkeypatch.setattr(win.player._proxy, "cancel_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(win.player._proxy, "stop", lambda *_a, **_kw: None)
    win.registered_urls = registered  # type: ignore[attr-defined]
    return win


# ==============================================================================
# 1. Fullscreen tool_row unlock & unified 3000ms popup-safe idle auto-hide
# ==============================================================================


def test_fullscreen_tool_row_wakes_on_mouse_hover_and_unifies_3000ms_autohide(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_stub_window(qapp)
    # Keep QCursor.pos() away from tool_row / _ctrl_bar so offscreen (0, 0) never skews pointer checks.
    monkeypatch.setattr(QCursor, "pos", lambda: QPoint(-9999, -9999))
    try:
        cands = [_demo_cand(1, "1080p"), _demo_cand(2, "720p")]
        assert win.play(_demo_item(), cands, headers_for=lambda _u: {}) is True
        win.resize(1260, 830)
        win.show()
        qapp.processEvents()

        # Unified 3000ms interval across window and embedded player timers.
        assert player_mod._CONTROLS_IDLE_MS == 3000
        assert win._controls_idle_timer.interval() == 3000
        assert win.player._fs_hide_timer.interval() == 3000

        # Enter fullscreen: clean initial entry hides tool_row until pointer wakes chrome.
        win.player.toggle_fullscreen()
        qapp.processEvents()
        assert win._fullscreen is True
        assert win.tool_row.isHidden() is True

        # Mouse move over stage wakes BOTH tool_row AND transport controls with 3000ms timer.
        move_ev = QMouseEvent(
            QEvent.MouseMove,
            QPointF(240.0, 240.0),
            QPointF(240.0, 240.0),
            Qt.NoButton,
            Qt.NoButton,
            Qt.NoModifier,
        )
        QApplication.sendEvent(win.player._stage_stack, move_ev)
        qapp.processEvents()

        assert win.tool_row.isVisible() is True
        assert win.player._ctrl_bar.isVisible() is True
        assert win.player._top_bar.isVisible() is True
        for ctrl in (win.line_combo, win.quality_combo, win.ab_btn, win.rotate_btn, win.mirror_btn):
            assert ctrl.isVisible() is True, f"{ctrl.objectName()} should be visible in fullscreen tool_row"
        assert win._controls_idle_timer.isActive() is True
        assert win._controls_idle_timer.interval() == 3000

        # Controls in fullscreen tool_row actually work (AB-loop, rotate, mirror).
        win.player._mp.setPosition(40_000)
        QTest.mouseClick(win.ab_btn, Qt.LeftButton)
        QTest.mouseClick(win.rotate_btn, Qt.LeftButton)
        QTest.mouseClick(win.mirror_btn, Qt.LeftButton)
        qapp.processEvents()
        assert win.ab.state == "a"
        assert win.transform.rotation == 90
        assert win.transform.mirrored is True

        # Popup/menu guard 1: sleep_menu open blocks idle auto-hide.
        win.sleep_menu.show()
        qapp.processEvents()
        win._on_controls_idle_timeout()
        qapp.processEvents()
        assert win.tool_row.isVisible() is True
        assert win.player._ctrl_bar.isVisible() is True
        assert win._controls_idle_timer.isActive() is True
        win.sleep_menu.hide()
        qapp.processEvents()

        # Popup/menu guard 2: help_card visible blocks idle auto-hide.
        win.help_card.toggle()
        qapp.processEvents()
        win._on_controls_idle_timeout()
        qapp.processEvents()
        assert win.tool_row.isVisible() is True
        assert win.player._ctrl_bar.isVisible() is True
        win.help_card.dismiss()
        qapp.processEvents()

        # Popup/menu guard 3: active QApplication popup widget blocks idle auto-hide.
        transient_menu = QMenu(win)
        try:
            transient_menu.addAction("测试菜单项")
            transient_menu.show()
            qapp.processEvents()
            win._on_controls_idle_timeout()
            qapp.processEvents()
            assert win.tool_row.isVisible() is True
            assert win.player._ctrl_bar.isVisible() is True
        finally:
            transient_menu.hide()
            transient_menu.deleteLater()
            qapp.processEvents()

        # Idle timeout with no popup/menu hides BOTH tool_row and transport controls cleanly.
        win._on_controls_idle_timeout()
        qapp.processEvents()
        assert win._controls_auto_hidden is True
        assert win.tool_row.isHidden() is True
        assert win.player._ctrl_bar.isHidden() is True
        assert win.player._top_bar.isHidden() is True

        # Hover event wakes tool_row & transport controls right back up.
        hover_ev = QHoverEvent(
            QEvent.HoverMove,
            QPointF(200.0, 200.0),
            QPointF(200.0, 200.0),
            QPointF(190.0, 190.0),
        )
        QApplication.sendEvent(win, hover_ev)
        qapp.processEvents()
        assert win._controls_auto_hidden is False
        assert win.tool_row.isVisible() is True
        assert win.player._ctrl_bar.isVisible() is True

        # Paused playback never auto-hides fullscreen controls.
        win.player._mp.pause()
        qapp.processEvents()
        win._on_controls_idle_timeout()
        qapp.processEvents()
        assert win.tool_row.isVisible() is True
        assert win.player._ctrl_bar.isVisible() is True

        # Exiting fullscreen keeps tool_row visible with idle timer stopped.
        win.player.exit_fullscreen()
        qapp.processEvents()
        assert win._fullscreen is False
        assert win.tool_row.isVisible() is True
        assert win._controls_idle_timer.isActive() is False
    finally:
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 2. Cross-source switching & failover timestamp preservation
# ==============================================================================


def test_cross_source_switch_and_failover_preserve_timestamp_without_reset(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_stub_window(qapp)
    try:
        site_a_item = _demo_item("DEMO-101", source_id="site_a", source_name="来源A", vod_id="a-101")
        site_b_item = _demo_item("DEMO-101", source_id="site_b", source_name="来源B", vod_id="b-999")
        other_item = _demo_item("DEMO-202", source_id="site_b", source_name="来源B", vod_id="b-202")
        c1 = _demo_cand(1, "1080p")
        c2 = _demo_cand(2, "720p")
        c_alt = _demo_cand(3, "1080p")

        # 1) Start playback on site A and advance to 142_500ms.
        assert win.play(site_a_item, [c1, c2], headers_for=lambda u: {"Referer": u}) is True
        win.player._mp.setPosition(142_500)
        qapp.processEvents()
        assert win.current_position_ms() == 142_500

        # 2) User switches alternate route via combo -> preserves 142_500ms.
        win.line_combo.activated.emit(1)
        qapp.processEvents()
        assert win.calls[-1].url == c2.url
        assert win.calls[-1].resume_ms == 142_500

        # 3) Automatic failover after mp resets to 0 on error -> preserves 188_000ms.
        win.player._mp.setPosition(188_000)
        win.player._mp.pos = 0
        win.player._mp.positionChanged.emit(0)
        win.host.playback_error_classified.emit("network_error", "upstream reset")
        qapp.processEvents()
        assert win.calls[-1].url == c1.url
        assert win.calls[-1].resume_ms == 188_000

        # 4) User clicks cross-source alternate (different source_id/key, same code, resume_ms=0)
        #    -> automatically inherits current_position_ms() instead of resetting to 0:00!
        win.player._mp.setPosition(235_000)
        qapp.processEvents()
        assert win.play(site_b_item, [c_alt], headers_for=lambda _u: {}) is True
        qapp.processEvents()
        assert win.calls[-1].url == c_alt.url
        assert win.calls[-1].resume_ms == 235_000

        # 5) Explicit switch_source() helper also carries current_position_ms() cleanly.
        win.player._mp.setPosition(271_500)
        qapp.processEvents()
        assert win.switch_source(site_a_item, [c1, c2], headers_for=lambda _u: {}) is True
        qapp.processEvents()
        assert win.calls[-1].resume_ms == 271_500

        # 6) Cross-source same normalized title (without movie code) also carries timestamp.
        cjk_a = _demo_item("", source_id="src_alpha", source_name="来源甲", vod_id="alpha-9", title_suffix="星尘巡航记")
        cjk_b = _demo_item("", source_id="src_beta", source_name="来源乙", vod_id="beta-9", title_suffix="星尘巡航记")
        assert win.play(cjk_a, [c1], headers_for=lambda _u: {}) is True
        win.player._mp.setPosition(98_000)
        qapp.processEvents()
        assert win.play(cjk_b, [c2], headers_for=lambda _u: {}) is True
        qapp.processEvents()
        assert win.calls[-1].resume_ms == 98_000

        # 7) Different title resets to 0 (never leaks prior film's timestamp).
        assert win.play(other_item, [c_alt], headers_for=lambda _u: {}) is True
        qapp.processEvents()
        assert win.calls[-1].resume_ms == 0

        # 8) Preview playback never inherits resume timestamp.
        win.player._mp.setPosition(90_000)
        assert win.play(other_item, [c_alt], is_preview=True, headers_for=lambda _u: {}) is True
        qapp.processEvents()
        assert win.calls[-1].resume_ms == 0
    finally:
        win.shutdown()
        _flush_qt(qapp)


def test_real_play_episode_switch_seeks_cleanly_on_loaded_media_without_zero_reset(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_real_play_episode_window(qapp, monkeypatch)
    try:
        site_a = _demo_item("DEMO-301", source_id="src_a", vod_id="va-301")
        site_b = _demo_item("DEMO-301", source_id="src_b", vod_id="vb-301")
        c1 = _demo_cand(1, "1080p")
        c2 = _demo_cand(2, "720p")

        assert win.play(site_a, [c1, c2], headers_for=lambda _u: {}) is True
        mp = win.player._mp
        assert mp is not None
        mp.durationChanged.emit(3_600_000)
        mp.setPosition(164_000)
        qapp.processEvents()
        assert win.current_position_ms() == 164_000

        # Switch cross-source to site_b: FakeMp resets pos=0 on setSource, then emits LoadedMedia.
        assert win.switch_source(site_b, [c2], headers_for=lambda _u: {}) is True
        qapp.processEvents()
        assert win.current_position_ms() == 164_000  # preserved even while loading!

        mp.durationChanged.emit(3_600_000)
        mp.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.LoadedMedia)
        qapp.processEvents()
        assert mp.position() == 164_000
        assert win._pending_switch_seek_ms == 0

        # Sub-2s switch timestamp (e.g. 1500ms) also seeks cleanly instead of resetting to 0:00.
        mp.setPosition(1_500)
        qapp.processEvents()
        assert win.switch_source(site_a, [c1], headers_for=lambda _u: {}) is True
        qapp.processEvents()
        mp.durationChanged.emit(3_600_000)
        mp.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.BufferedMedia)
        qapp.processEvents()
        assert mp.position() == 1_500
    finally:
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 3. Unified CinemaPlayerWidget keys, OSD copy & QMenu deleteLater hygiene
# ==============================================================================


def test_unified_keyboard_controls_rate_mute_seek_and_persistent_25x_boost_osd(
    qapp: QApplication,
) -> None:
    win = _make_stub_window(qapp)
    try:
        assert win.play(_demo_item(), [_demo_cand(1)], headers_for=lambda _u: {}) is True
        win.resize(1260, 830)
        win.show()
        qapp.processEvents()

        mp = win.player._mp
        assert mp is not None
        assert player_mod._SEEK_STEP_MS == cp_mod._SEEK_STEP_MS == 5_000

        for target in (win, win.player, win.panel, win.player.play_btn):
            mp.play()
            mp.setPosition(120_000)
            qapp.processEvents()

            # Arrow seek step parity with CinemaPlayerWidget: +/- 5s (Shift +/- 3s).
            QTest.keyClick(target, Qt.Key_Left)
            qapp.processEvents()
            assert mp.position() == 115_000

            QTest.keyClick(target, Qt.Key_Right)
            qapp.processEvents()
            assert mp.position() == 120_000

            QTest.keyClick(target, Qt.Key_Left, Qt.ShiftModifier)
            qapp.processEvents()
            assert mp.position() == 117_000

            QTest.keyClick(target, Qt.Key_Right, Qt.ShiftModifier)
            qapp.processEvents()
            assert mp.position() == 120_000

            # M = mute toggle (unified, never accidentally adds bookmark).
            bm_before = list(win.bookmarks.list(player_mod._key(win._item)))
            muted_before = win.player.mute_btn.isChecked()
            QTest.keyClick(target, Qt.Key_M)
            qapp.processEvents()
            assert win.player.mute_btn.isChecked() is (not muted_before)
            assert win.bookmarks.list(player_mod._key(win._item)) == bm_before
            QTest.keyClick(target, Qt.Key_M)
            qapp.processEvents()
            assert win.player.mute_btn.isChecked() is muted_before

            # X (slower), C (faster), Z (reset 1.0x).
            win._reset_playback_rate()
            assert mp.rate == pytest.approx(1.0)
            QTest.keyClick(target, Qt.Key_X)
            qapp.processEvents()
            assert mp.rate == pytest.approx(0.75)
            assert win.player.rate_btn.text() == "0.75x"
            assert win.player._last_osd_text == "倍速：0.75x"

            QTest.keyClick(target, Qt.Key_C)
            qapp.processEvents()
            assert mp.rate == pytest.approx(1.0)
            QTest.keyClick(target, Qt.Key_C)
            qapp.processEvents()
            assert mp.rate == pytest.approx(1.25)
            assert win.player.rate_btn.text() == "1.25x"
            assert win.player._last_osd_text == "倍速：1.25x"

            QTest.keyClick(target, Qt.Key_Z)
            qapp.processEvents()
            assert mp.rate == pytest.approx(1.0)
            assert win.player.rate_btn.text() == "1x"
            assert win.player._last_osd_text == "倍速：1x"

        # Early auto-repeat (< 280ms) must NOT prematurely trigger boost; release seeks +5s.
        mp.setPosition(120_000)
        QApplication.sendEvent(win, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", False))
        QApplication.sendEvent(win, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", True))
        assert win._temp_boost_active is False
        assert mp.rate == pytest.approx(1.0)
        QApplication.sendEvent(win, QKeyEvent(QEvent.KeyRelease, Qt.Key_Right, Qt.NoModifier, "", False))
        qapp.processEvents()
        assert mp.position() == 125_000

        # Long-press Right (>= 280ms hold) -> 2.5x boost with persistent "2.5x 倍速快进中" OSD until release.
        QApplication.sendEvent(win, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", False))
        win._right_press_ts = time.monotonic() - 0.35
        QApplication.sendEvent(win, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", True))
        qapp.processEvents()
        assert win._temp_boost_active is True
        assert win.player._temp_boost_active is True
        assert mp.rate == pytest.approx(2.5)
        assert win.player._last_osd_text == "2.5x 倍速快进中"
        assert win.player._osd.text() == "2.5x 倍速快进中"
        assert win.player._osd._hide_timer.isActive() is False  # stays persistently visible until release!

        # Release Right -> restores 1x rate and displays restore OSD.
        QApplication.sendEvent(win, QKeyEvent(QEvent.KeyRelease, Qt.Key_Right, Qt.NoModifier, "", False))
        qapp.processEvents()
        assert win._temp_boost_active is False
        assert win.player._temp_boost_active is False
        assert mp.rate == pytest.approx(1.0)
        assert win.player._last_osd_text == "恢复 1x"

        # Hold timer firing directly also enters persistent 2.5x boost, and WindowDeactivate cleanly restores.
        QApplication.sendEvent(win, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", False))
        win._begin_temp_boost()
        qapp.processEvents()
        assert win._temp_boost_active is True
        assert mp.rate == pytest.approx(2.5)
        assert win.player._last_osd_text == "2.5x 倍速快进中"
        QApplication.sendEvent(win, QEvent(QEvent.WindowDeactivate))
        qapp.processEvents()
        assert win._temp_boost_active is False
        assert mp.rate == pytest.approx(1.0)

        # B hotkey adds bookmark at current position.
        mp.setPosition(85_000)
        QTest.keyClick(win, Qt.Key_B)
        qapp.processEvents()
        assert 85_000 in win.bookmarks.list(player_mod._key(win._item))

        # Shortcut help card copy reflects unified keys.
        shortcut_map = dict(player_mod.SHORTCUTS)
        assert "5 秒" in shortcut_map["← / →"] and "2.5x" in shortcut_map["← / →"]
        assert "X / C / Z" in shortcut_map
        assert shortcut_map["M"] == "静音"

        # QMenu sleep_menu deleteLater() lifecycle check on shutdown().
        deleted_flag: list[bool] = []
        win.sleep_menu.destroyed.connect(lambda: deleted_flag.append(True))
        win.shutdown()
        _flush_qt(qapp)
        assert win.sleep_menu is None
        assert deleted_flag == [True]
    finally:
        if not win._shut:
            win.shutdown()
            _flush_qt(qapp)


# ==============================================================================
# 4. Privacy, zero #hex, tooltip length & dual-theme WCAG >= 4.5:1 gate
# ==============================================================================


def test_privacy_zero_hex_tooltips_and_dual_theme_wcag_contrast(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = (REPO_ROOT / "cozone" / "gui" / "studio" / "javdb_player_window.py").read_text(encoding="utf-8")
    assert HEX_COLOR_RE.findall(src) == []

    # Every shortcut entry is disclosure-clean.
    for k_txt, v_txt in player_mod.SHORTCUTS:
        assert not FORBIDDEN_DISCLOSURE_RE.search(k_txt), k_txt
        assert not FORBIDDEN_DISCLOSURE_RE.search(v_txt), v_txt

    orig_theme = studio_theme._pref
    win = _make_stub_window(qapp)
    monkeypatch.setattr(QCursor, "pos", lambda: QPoint(-9999, -9999))
    try:
        cands = [_demo_cand(1, "1080p"), _demo_cand(2, "720p")]
        assert win.play(_demo_item("DEMO-101"), cands, headers_for=lambda _u: {}) is True
        win.enqueue(_demo_item("DEMO-102", vod_id="a-102", title_suffix="轨道观测样本"))
        win.resize(1260, 830)
        win.show()
        qapp.processEvents()

        # Zero disclosure tokens & <= 20 non-whitespace tooltip chars across all widgets.
        assert not FORBIDDEN_DISCLOSURE_RE.search(win.windowTitle())
        for w in win.findChildren(QWidget):
            if isinstance(w, (QLabel, QPushButton, QComboBox)):
                for attr in ("text", "toolTip", "accessibleName"):
                    fn = getattr(w, attr, None)
                    if callable(fn):
                        val = str(fn() or "")
                        assert not FORBIDDEN_DISCLOSURE_RE.search(val), f"disclosure leak in {w.objectName()}: {val!r}"
            tip = (w.toolTip() or "").strip()
            if tip:
                assert len(re.sub(r"\s+", "", tip)) <= 20, f"tooltip > 20 chars on {w.objectName()}: {tip!r}"

        # Dual-theme WCAG >= 4.5:1 contrast check in both windowed and fullscreen woken tool_row states.
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            assert studio_theme.token("bg") in win.styleSheet()

            for widget in (
                win.back_btn,
                win.cache_btn,
                win.line_combo,
                win.quality_combo,
                win.ab_btn,
                win.sleep_btn,
                win.queue_sec.header,
            ):
                assert widget.isVisible(), f"[{theme_name}] {widget.objectName()} hidden"
                bg, fg, ratio = _sample_widget_contrast(win, widget)
                assert ratio >= 4.5, (
                    f"[{theme_name}] {widget.objectName()} contrast {ratio:.2f} < 4.5 "
                    f"(bg={bg.name()}, fg={fg.name()})"
                )

            # Fullscreen woken tool_row contrast verification.
            win.player.toggle_fullscreen()
            qapp.processEvents()
            win.wake_fullscreen_controls()
            qapp.processEvents()
            assert win.tool_row.isVisible() is True
            for widget in (win.line_combo, win.quality_combo, win.ab_btn, win.sleep_btn):
                assert widget.isVisible(), f"[{theme_name}] fullscreen {widget.objectName()} hidden"
                bg, fg, ratio = _sample_widget_contrast(win, widget)
                assert ratio >= 4.5, (
                    f"[{theme_name}] fullscreen {widget.objectName()} contrast {ratio:.2f} < 4.5 "
                    f"(bg={bg.name()}, fg={fg.name()})"
                )
            win.player.exit_fullscreen()
            qapp.processEvents()
    finally:
        win.shutdown()
        studio_theme.apply(orig_theme, app=qapp)
        _flush_qt(qapp)
