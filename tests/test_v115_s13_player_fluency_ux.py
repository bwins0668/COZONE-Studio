"""COZONE Studio v1.1.5 S13: Standalone CinemaPlayerWindow ergonomics, scrub preview & 0% idle timer discipline.

Strictly 100% offline: all filesystem/env state lives under ``tmp_path``.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPointF, QRect, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QKeyEvent, QLinearGradient, QMouseEvent, QPainter, QPixmap
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QPushButton, QWidget

from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.settings import Settings
from cozone.gui.studio.theme import STUDIO_THEMES, build_studio_palette, mono_font, studio_theme

_REPO_ROOT = Path(__file__).resolve().parents[1]
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(app: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from cozone.core import db_credentials, settings
    from cozone.gui.studio.media_focus import reset_media_focus_for_tests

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

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(db_credentials, "default_credentials_path", lambda: app_root / "db-module" / "c.bin")
    for mod_name in (
        "cozone.gui.studio.cinema_player",
        "cozone.gui.studio.cinema_player_window",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)

    reset_media_focus_for_tests()
    try:
        yield app_root
    finally:
        reset_media_focus_for_tests()


class _FakeScreen:
    def __init__(self, rect: QRect, dpr: float = 1.0) -> None:
        self._rect = QRect(rect)
        self._dpr = float(dpr)

    def availableGeometry(self) -> QRect:  # noqa: N802
        return QRect(self._rect)

    def geometry(self) -> QRect:
        return QRect(self._rect)

    def devicePixelRatio(self) -> float:  # noqa: N802
        return self._dpr


class _FakeMp(QObject):
    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    errorOccurred = Signal(object, str)
    bufferProgressChanged = Signal(float)
    metaDataChanged = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pos = 60_000
        self.dur = 3_600_000
        self.rate = 1.0
        self._state = QMediaPlayer.PlaybackState.PlayingState
        self.seeks: list[int] = []
        self.sources: list[str] = []

    def playbackState(self):  # noqa: N802
        return self._state

    def position(self) -> int:
        return self.pos

    def duration(self) -> int:
        return self.dur

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self.pos = max(0, int(ms))
        self.seeks.append(self.pos)

    def setPlaybackRate(self, rate: float) -> None:  # noqa: N802
        self.rate = float(rate)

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

    def setSource(self, qurl) -> None:  # noqa: N802
        url_s = qurl.toString()
        if url_s:
            self.sources.append(url_s)

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None


def _sample_item(key: str = "s13-film|2026", title: str = "星海航道") -> CinemaItem:
    eps = tuple(
        PlayEpisode(f"第{i:02d}集", f"https://cdn.example.invalid/s13/ep{i}.m3u8", i - 1)
        for i in range(1, 5)
    )
    rt = PlayRoute("主线 · 1080P", "src_s13", "主源", eps, quality="1080P")
    return CinemaItem(
        key=key,
        title=title,
        source_id="src_s13",
        source_name="主源",
        vod_id="11513",
        year="2026",
        category="科幻",
        remarks="4集全 · 1080P",
        routes=(rt,),
    )


def _install_fake_player(player, monkeypatch: pytest.MonkeyPatch) -> _FakeMp:
    mp = _FakeMp(player)
    player._mp = mp
    seq = [0]

    def _fake_register(url: str, **_kw) -> str:
        seq[0] += 1
        return f"http://127.0.0.1:49993/stream/s13_{seq[0]}/index.m3u8?src={url}"

    monkeypatch.setattr(player._proxy, "register_stream", _fake_register)
    monkeypatch.setattr(player._proxy, "pin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "unpin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "cancel_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player, "_refresh_media_info", lambda: None)
    return mp


def _send_slider_hover(slider, x: float, y: float = 11.0) -> None:
    pt = QPointF(float(x), float(y))
    gpos = QPointF(slider.mapToGlobal(pt.toPoint()))
    ev = QMouseEvent(QEvent.MouseMove, pt, gpos, Qt.NoButton, Qt.NoButton, Qt.NoModifier)
    QApplication.sendEvent(slider, ev)


# ==============================================================================
# 1. Standalone CinemaPlayerWindow geometry persistence, restore & screen clamping
# ==============================================================================
def test_cinema_player_window_geometry_persist_restore_and_clamp_to_available_screen(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    from cozone.gui.studio.cinema_player_window import (
        WINDOW_STATE_FILE,
        CinemaPlayerWindow,
        clamp_geometry_to_screen,
        clamp_to_available_screen,
    )
    from cozone.gui.viewer_media import UI_STATE_FILE

    state_dir = tmp_path / "win_prefs"
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))

    # 1. User resizes and moves standalone window within available offscreen bounds (800x800) -> close persists JSON + INI
    win1 = CinemaPlayerWindow(host, base_dir=state_dir)
    try:
        win1.show()
        win1.setGeometry(12, 36, 784, 540)
        win1.set_on_top(True)
        qapp.processEvents()
        expected_geo = QRect(win1.geometry())
        win1.close()
        qapp.processEvents()
    finally:
        win1.shutdown()
        _flush_qt(qapp)

    json_fp = state_dir / WINDOW_STATE_FILE
    assert json_fp.is_file()
    saved = json.loads(json_fp.read_text(encoding="utf-8"))
    assert saved["width"] == expected_geo.width() == 784
    assert saved["height"] == expected_geo.height() == 540
    assert saved["x"] == expected_geo.x()
    assert saved["y"] == expected_geo.y()
    assert saved["on_top"] is True
    assert not list(state_dir.glob("*.tmp"))
    assert (state_dir / UI_STATE_FILE).is_file()
    st = QSettings(str(state_dir / UI_STATE_FILE), QSettings.IniFormat)
    assert st.value("cinema_player/geometry") is not None

    # 2. Second CinemaPlayerWindow restores exact user-resized geometry & on_top state
    win2 = CinemaPlayerWindow(host, base_dir=state_dir)
    try:
        assert win2.geometry() == expected_geo
        assert win2.on_top is True

        # Entering fullscreen and closing MUST NOT overwrite saved normal geometry
        win2.show()
        win2.set_fullscreen(True)
        qapp.processEvents()
        win2.close()
        qapp.processEvents()
    finally:
        win2.shutdown()
        _flush_qt(qapp)

    saved_after_fs = json.loads(json_fp.read_text(encoding="utf-8"))
    assert (saved_after_fs["width"], saved_after_fs["height"]) == (784, 540)

    # 3. Corrupted / unplugged secondary monitor coordinates in JSON -> clamped strictly inside available screen!
    json_fp.write_text(
        json.dumps({"x": 4200, "y": 2300, "width": 2600, "height": 1500, "on_top": False}),
        encoding="utf-8",
    )
    win3 = CinemaPlayerWindow(host, base_dir=state_dir)
    try:
        avail = qapp.primaryScreen().availableGeometry()
        assert avail.contains(win3.geometry()), f"{win3.geometry()} escaped {avail}"

        # Multi-monitor unplug + High-DPI 100% / 150% / 200% / compact clamp_to_available_screen checks
        primary_100 = _FakeScreen(QRect(0, 0, 1920, 1080), dpr=1.0)
        left_mon = _FakeScreen(QRect(-1920, 0, 1920, 1080), dpr=1.0)

        # Kept on left monitor while attached
        kept = clamp_to_available_screen(
            QRect(-1400, 120, 1180, 720),
            screens=[left_mon, primary_100],
            primary_screen=primary_100,
        )
        assert left_mon.availableGeometry().contains(kept)

        # Unplugged -> snapped safely onto primary
        snapped = clamp_to_available_screen(
            QRect(-1400, 120, 1180, 720),
            screens=[primary_100],
            primary_screen=primary_100,
        )
        assert primary_100.availableGeometry().contains(snapped)

        # Instance method adapts to 150% & 200% & compact screen without overflowing
        for rect, dpr in (
            (QRect(0, 0, 1280, 720), 1.5),
            (QRect(0, 0, 960, 540), 2.0),
            (QRect(0, 0, 640, 420), 2.0),
            (QRect(0, 0, 1920, 1080), 1.0),
        ):
            scr = _FakeScreen(rect, dpr=dpr)
            out = win3.clamp_to_available_screen(screens=[scr], primary_screen=scr, rect=QRect(2400, 900, 1400, 900))
            assert rect.contains(out), f"clamped {out} escaped {rect} at DPR {dpr}"
            assert rect.contains(win3.geometry()), f"widget {win3.geometry()} escaped {rect} at DPR {dpr}"

        # Legacy clamp_geometry_to_screen alias still works identically
        alias_out = clamp_geometry_to_screen(QRect(-999, 9999, 2400, 1400), primary_100)
        assert primary_100.availableGeometry().contains(alias_out)
    finally:
        win3.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 2. Focus-proof keyboard shortcuts across ALL child buttons (and text-entry safety)
# ==============================================================================
def test_cinema_player_window_shortcuts_work_regardless_of_child_button_focus(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "state")
    player = win.player
    mp = _install_fake_player(player, monkeypatch)

    # Add a dynamic episode button & filter input inside the drawer (just like CinemaHubPage does)
    ep_btn = QPushButton("第02集", win._watch_side)
    ep_clicks: list[bool] = []
    ep_btn.clicked.connect(lambda: ep_clicks.append(True))
    win._watch_side.body_layout().addWidget(ep_btn)

    filter_edit = QLineEdit(win._watch_side)
    win._watch_side.body_layout().addWidget(filter_edit)

    try:
        win.show()
        item = _sample_item()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(3_600_000)
        mp.pos = 120_000
        player._on_pos(120_000)
        player.vol_slider.setValue(50)
        qapp.processEvents()

        # Verify every shortcut across buttons in player ctrl bar, window header, AND dynamic drawer!
        focus_targets = [
            player.play_btn,
            player.rate_btn,
            player.mute_btn,
            player.fs_btn,
            player.settings_btn,
            win.drawer_toggle_btn,
            ep_btn,
        ]

        for btn in focus_targets:
            if btn is ep_btn:
                win.set_drawer_open(True)
                qapp.processEvents()
            btn.setFocus()
            qapp.processEvents()

            # Space -> play/pause WITHOUT activating focused button (e.g. mute/rate/ep_btn)
            was_playing = player.is_playing()
            was_muted = player.mute_btn.isChecked()
            ep_before = len(ep_clicks)
            QTest.keyClick(btn, Qt.Key_Space)
            qapp.processEvents()
            assert player.is_playing() is (not was_playing), f"Space failed when focus on {btn.objectName() or btn.text()}"
            assert player.mute_btn.isChecked() is was_muted
            assert len(ep_clicks) == ep_before
            # Toggle back to playing via direct sendEvent too
            QApplication.sendEvent(btn, QKeyEvent(QEvent.KeyPress, Qt.Key_Space, Qt.NoModifier))
            QApplication.sendEvent(btn, QKeyEvent(QEvent.KeyRelease, Qt.Key_Space, Qt.NoModifier))
            qapp.processEvents()
            assert player.is_playing() is was_playing

            # Left / Right -> -5s / +5s seek
            mp.pos = 120_000
            QTest.keyClick(btn, Qt.Key_Left)
            qapp.processEvents()
            assert mp.pos == 115_000, f"Left -5s failed on {btn}"

            QTest.keyClick(btn, Qt.Key_Right)
            qapp.processEvents()
            assert mp.pos == 120_000, f"Right +5s failed on {btn}"

            # Up / Down -> volume +5 / -5
            vol0 = player.vol_slider.value()
            QTest.keyClick(btn, Qt.Key_Up)
            qapp.processEvents()
            assert player.vol_slider.value() == min(100, vol0 + 5), f"Up volume failed on {btn}"

            QTest.keyClick(btn, Qt.Key_Down)
            qapp.processEvents()
            assert player.vol_slider.value() == vol0, f"Down volume failed on {btn}"

            # C -> v1.4.0 unified speed step up (clamped at max rate; Z resets to 1.0x)
            QTest.keyClick(btn, Qt.Key_Z)
            qapp.processEvents()
            rate_idx_before = player._rate_idx
            QTest.keyClick(btn, Qt.Key_C)
            qapp.processEvents()
            assert player._rate_idx == min(len(player._RATES) - 1, rate_idx_before + 1), f"C speed failed on {btn}"

            # F -> fullscreen, Esc -> exit fullscreen
            assert win._fullscreen is False and player.is_fullscreen is False
            QTest.keyClick(btn, Qt.Key_F)
            qapp.processEvents()
            assert player.is_fullscreen is True and win._fullscreen is True, f"F fullscreen failed on {btn}"

            QTest.keyClick(btn, Qt.Key_Escape)
            qapp.processEvents()
            assert player.is_fullscreen is False and win._fullscreen is False, f"Esc exit fullscreen failed on {btn}"

            # Esc when windowed & drawer open -> closes drawer without hiding window
            win.set_drawer_open(True)
            qapp.processEvents()
            assert win.drawer_open is True
            QTest.keyClick(btn, Qt.Key_Escape)
            qapp.processEvents()
            assert win.drawer_open is False
            assert win.isVisible() is True

        # Hold-Right auto-repeat boost (>=280ms v1.4.0 threshold) still works when a child button has focus!
        import time

        player._rate_idx = 2  # 1.0x
        mp.rate = 1.0
        player.mute_btn.setFocus()
        qapp.processEvents()
        QApplication.sendEvent(player.mute_btn, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", False))
        time.sleep(0.30)
        qapp.processEvents()
        QApplication.sendEvent(player.mute_btn, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", True))
        assert player._temp_boost_active is True and mp.rate >= 2.5
        QApplication.sendEvent(player.mute_btn, QKeyEvent(QEvent.KeyRelease, Qt.Key_Right, Qt.NoModifier, "", False))
        assert player._temp_boost_active is False and mp.rate == pytest.approx(1.0)

        # Text-entry safety: QLineEdit and QSpinBox are NOT hijacked by Space / C / F / Up / Down
        win.set_drawer_open(True)
        qapp.processEvents()
        filter_edit.setFocus()
        qapp.processEvents()
        playing_before = player.is_playing()
        rate_before = player._rate_idx
        QTest.keyClick(filter_edit, Qt.Key_C)
        QTest.keyClick(filter_edit, Qt.Key_Space)
        QTest.keyClick(filter_edit, Qt.Key_F)
        qapp.processEvents()
        assert filter_edit.text().lower() == "c f"
        assert player.is_playing() is playing_before
        assert player._rate_idx == rate_before
        assert player.is_fullscreen is False

        win.skip_intro_spin.setValue(10)
        win.skip_intro_spin.setFocus()
        qapp.processEvents()
        vol_before = player.vol_slider.value()
        QTest.keyClick(win.skip_intro_spin, Qt.Key_Up)
        qapp.processEvents()
        assert win.skip_intro_spin.value() == 15
        assert player.vol_slider.value() == vol_before
    finally:
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 3. Hover seek-preview time bubble z-order (raise_()) & clamped Y above slider
# ==============================================================================
def test_hover_scrub_bubble_never_obscured_by_video_canvas_and_clamped_above_slider(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "state")
    player = win.player
    mp = _install_fake_player(player, monkeypatch)

    try:
        win.resize(1180, 720)
        win.show()
        item = _sample_item()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(5_400_000)
        mp.pos = 1_800_000
        player._on_pos(1_800_000)

        # Mount a video canvas widget inside _stage_stack and switch to it
        canvas = QWidget(player._stage_stack)
        player._stage_stack.addWidget(canvas)
        player._video_widget = canvas
        player._stage_stack.setCurrentWidget(canvas)
        player._on_dur(5_400_000)
        qapp.processEvents()

        bubble = player._scrub_bubble
        sw = player.seek_slider.width()
        for hx in (0, sw // 4, sw // 2, sw):
            _send_slider_hover(player.seek_slider, hx)
            qapp.processEvents()

            assert bubble.isVisible() is True
            # Z-order guarantee: _scrub_bubble sits strictly AFTER _stage_stack & _ctrl_bar in parent stacking order
            child_widgets = [w for w in player.children() if isinstance(w, QWidget)]
            assert child_widgets.index(bubble) > child_widgets.index(player._stage_stack)
            assert child_widgets.index(bubble) > child_widgets.index(player._ctrl_bar)

            # Clamped Y strictly above slider, handle & ctrl_bar, and strictly inside player & below top_bar
            b_geo = bubble.geometry()
            h_rect = player.seek_handle_rect()
            ctrl_geo = player._ctrl_bar.geometry()
            top_geo = player._top_bar.geometry()
            assert player.rect().contains(b_geo)
            assert b_geo.bottom() < h_rect.top()
            assert not b_geo.intersects(h_rect)
            assert not b_geo.intersects(ctrl_geo)
            assert b_geo.top() >= top_geo.bottom()

        # Resizing window taller keeps bubble anchored cleanly above slider (never stranded mid-canvas!)
        win.resize(760, 480)
        qapp.processEvents()
        _send_slider_hover(player.seek_slider, player.seek_slider.width() // 2)
        qapp.processEvents()
        win.resize(1280, 820)
        qapp.processEvents()
        b_geo_tall = bubble.geometry()
        slider_top_tall = player.seek_slider.mapTo(player, QPointF(0, 0).toPoint()).y()
        assert b_geo_tall.bottom() < slider_top_tall
        assert (slider_top_tall - b_geo_tall.bottom()) <= 24, f"Bubble drifted away from slider: gap={slider_top_tall - b_geo_tall.bottom()}"

        # Desktop popup clamps inside screen bounds when near screen edge
        monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
        _send_slider_hover(player.seek_slider, player.seek_slider.width() // 2)
        qapp.processEvents()
        popup = player._scrub_bubble_popup
        assert popup.isVisible() is True
        avail = qapp.primaryScreen().availableGeometry()
        assert avail.contains(popup.geometry())
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    finally:
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 4. 0% idle CPU timer discipline across all 9 + 2 QTimers on hide/close/shutdown
# ==============================================================================
def test_zero_idle_cpu_all_11_timers_stopped_on_hide_close_and_shutdown(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow
    from cozone.gui.studio.pip_window import MiniPiPWindow

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "state")
    player = win.player
    _install_fake_player(player, monkeypatch)

    try:
        win.show()
        item = _sample_item()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(3_600_000)
        qapp.processEvents()

        # Verify FrameTransform._on_generation does NOT arm _gen_timer when inactive (0% idle CPU)
        assert player._frame_transform.active is False
        player._frame_transform._on_generation(99)
        assert player._frame_transform._gen_timer.isActive() is False

        # Arm EVERY SINGLE ONE of the 9 QTimers in cinema_player.py + 2 QTimers in player_tools.py!
        all_11_timers = [
            ("osd._hide_timer", player._osd._hide_timer),
            ("_record_timer", player._record_timer),
            ("_vol_save_timer", player._vol_save_timer),
            ("_save_timer", player._save_timer),
            ("_load_watchdog", player._load_watchdog),
            ("_buffer_stall_timer", player._buffer_stall_timer),
            ("_stall_timer", player._stall_timer),
            ("_fs_hide_timer", player._fs_hide_timer),
            ("_boost_hold_timer", player._boost_hold_timer),
            ("frame_transform._gen_timer", player._frame_transform._gen_timer),
            ("sleep_timer._timer", player._sleep_timer._timer),
        ]
        assert len(all_11_timers) == 11

        for _name, tmr in all_11_timers[:-1]:
            tmr.start(5000)
        player.set_sleep_timer(15)
        for name, tmr in all_11_timers:
            assert tmr.isActive(), f"Expected timer {name} to be armed before hide()"

        # 1. Hiding CinemaPlayerWindow -> ALL 11 QTimers MUST be stopped immediately (0% idle CPU!)
        win.hide()
        qapp.processEvents()
        still_active_on_hide = [name for name, tmr in all_11_timers if tmr.isActive()]
        assert still_active_on_hide == [], f"Timers leaked after hide(): {still_active_on_hide}"
        assert [t for t in player.findChildren(QTimer) if t.isActive()] == []
        assert [t for t in win.findChildren(QTimer) if t.isActive()] == []

        # 2. Showing again resumes active playback & sleep timers smoothly
        win.show()
        qapp.processEvents()
        assert player._save_timer.isActive() is True
        assert player._stall_timer.isActive() is True
        assert player._sleep_timer._timer.isActive() is True

        # 3. Closing CinemaPlayerWindow -> ALL 11 QTimers stopped
        for _name, tmr in all_11_timers[:-1]:
            tmr.start(5000)
        win.close()
        qapp.processEvents()
        assert [name for name, tmr in all_11_timers if tmr.isActive()] == []
        assert [t for t in win.findChildren(QTimer) if t.isActive()] == []

        # 4. Shutdown -> ALL 11 QTimers stopped & idempotent
        win.shutdown()
        win.shutdown()
        assert [name for name, tmr in all_11_timers if tmr.isActive()] == []
        assert [t for t in win.findChildren(QTimer) if t.isActive()] == []
    finally:
        win.shutdown()
        _flush_qt(qapp)

    # Also verify standalone CinemaPlayerWidget hide/close/shutdown and MiniPiPWindow hide/shutdown
    standalone = CinemaPlayerWidget(host)
    pip = MiniPiPWindow(None)
    try:
        standalone.show()
        standalone._save_timer.start(5000)
        standalone._stall_timer.start(5000)
        standalone._osd._hide_timer.start(5000)
        standalone.set_sleep_timer(10)
        standalone.hide()
        qapp.processEvents()
        assert [t for t in standalone.findChildren(QTimer) if t.isActive()] == []

        pip.show()
        pip._resync_timer.start(5000)
        pip._title_sync_timer.start(5000)
        pip.hide()
        qapp.processEvents()
        assert [t for t in pip.findChildren(QTimer) if t.isActive()] == []
    finally:
        pip.shutdown()
        pip.deleteLater()
        standalone.shutdown()
        standalone.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 5. Boilerplate dedup aliases, rate_btn tooltip, zero #hex QSS & tooltip <= 20 chars
# ==============================================================================
def test_boilerplate_aliases_rate_tooltip_zero_hex_and_tooltip_length(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    from cozone.gui.studio import cinema_player as cp_mod
    from cozone.gui.studio import cinema_player_window as cpw_mod
    from cozone.gui.studio import motion as motion_mod
    from cozone.gui.studio import pip_window as pip_mod
    from cozone.gui.studio import player_tools as pt_mod

    # Preserved _qt_valid alias across all 4 owned modules pointing to motion._qt_valid
    for mod in (cpw_mod, cp_mod, pip_mod, pt_mod):
        assert hasattr(mod, "_qt_valid")
        assert mod._qt_valid is motion_mod._qt_valid
        assert mod._qt_valid(None) is False
        assert mod._qt_valid(object()) is True

    # Preserved _file_identity & _unlink_if_owned aliases in player_tools.py
    probe_fp = tmp_path / "owned_empty.tmp"
    probe_fp.write_bytes(b"")
    ident = pt_mod._file_identity(probe_fp, follow_symlinks=False)
    assert ident is not None
    pt_mod._unlink_if_owned(probe_fp, ident, require_empty=True)
    assert not probe_fp.exists()

    nonempty_fp = tmp_path / "owned_nonempty.tmp"
    nonempty_fp.write_bytes(b"keep")
    ne_ident = pt_mod._file_identity(nonempty_fp, follow_symlinks=False)
    pt_mod._unlink_if_owned(nonempty_fp, ne_ident, require_empty=True)
    assert nonempty_fp.exists()  # require_empty=True protects non-empty file!

    # Zero #hex literals & every setToolTip <= 20 non-whitespace chars across all 4 owned source files
    studio_dir = _REPO_ROOT / "cozone" / "gui" / "studio"
    for fname in ("cinema_player_window.py", "cinema_player.py", "pip_window.py", "player_tools.py"):
        src = (studio_dir / fname).read_text(encoding="utf-8")
        assert not _HEX_RE.search(src), f"Hardcoded hex found in {fname}: {_HEX_RE.findall(src)}"
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
                if node.args and isinstance(node.args[-1], ast.Constant) and isinstance(node.args[-1].value, str):
                    compact = re.sub(r"\s+", "", node.args[-1].value)
                    assert len(compact) <= 20, f"{fname}:{node.lineno} tooltip too long ({len(compact)}): {node.args[-1].value!r}"

    # Exact rate_btn tooltip preserved
    player = cp_mod.CinemaPlayerWidget(None)
    try:
        assert player.rate_btn.toolTip() == "倍速（C 切换，长按三倍速）"
    finally:
        player.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 6. Offscreen CinemaPlayerWindow verification screenshots (obsidian & alabaster)
# ==============================================================================
def test_render_s13_standalone_cinema_player_screenshots(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    shot_dirs: list[Path] = []
    if env_dir := os.environ.get("S13_SHOTS"):
        shot_dirs.append(Path(env_dir))
    if brain_dir := os.environ.get("S13_BRAIN_SHOTS"):
        shot_dirs.append(Path(brain_dir))
    if not shot_dirs:
        shot_dirs.append(tmp_path / "screens")
    for d in shot_dirs:
        d.mkdir(parents=True, exist_ok=True)

    prev_theme = studio_theme.preference or studio_theme.name
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "shot_state")
    player = win.player
    mp = _install_fake_player(player, monkeypatch)

    try:
        win.resize(1180, 720)
        win.show()
        item = _sample_item(title="星海航道")
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player.set_series_skip_prefs(90, 120, announce=False)
        player._on_dur(5_400_000)
        mp.pos = 2_148_000
        player._on_pos(2_148_000)
        player.seek_slider.set_buffer_progress(0.64)
        win.set_title("星海航道 · 第01集")
        win.set_drawer_open(True)

        # Populate realistic episode buttons in drawer for visual polish verification
        ep_lbl = QLabel("剧集列表（共 4 集 · 主线 1080P）", win._watch_side)
        ep_lbl.setProperty("role", "muted")
        win._watch_side.body_layout().addWidget(ep_lbl)
        for i in range(1, 5):
            b = QPushButton(f"第{i:02d}集 · 1080P", win._watch_side)
            b.setProperty("tier", "primary" if i == 1 else "ghost")
            b.setFixedHeight(32)
            win._watch_side.body_layout().addWidget(b)
        win._watch_side.body_layout().addStretch(1)

        for th_name in ("obsidian", "alabaster"):
            studio_theme.apply(th_name, app=qapp)
            qapp.setPalette(build_studio_palette(th_name, accent_key=studio_theme.accent_key))
            win.apply_theme()
            player.apply_theme()
            win.resize(1180, 720)
            qapp.processEvents()

            st_sz = player._stage_stack.size()
            canvas = QImage(max(320, st_sz.width()), max(180, st_sz.height()), QImage.Format_ARGB32)
            p = QPainter(canvas)
            p.setRenderHint(QPainter.Antialiasing, True)
            grad = QLinearGradient(0, 0, canvas.width(), canvas.height())
            grad.setColorAt(0.0, QColor(studio_theme.token("bg")))
            grad.setColorAt(0.55, QColor(studio_theme.token("surface2")))
            grad.setColorAt(1.0, QColor(studio_theme.token("surface")))
            p.fillRect(canvas.rect(), grad)
            p.setPen(QColor(studio_theme.token("text")))
            p.setFont(mono_font(16.0, bold=True))
            p.drawText(canvas.rect().adjusted(0, -24, 0, -24), Qt.AlignCenter, "星海航道 · 第01集  [1080P · 主线]")
            p.setPen(QColor(studio_theme.token("muted")))
            p.setFont(mono_font(10.5, bold=False))
            p.drawText(
                canvas.rect().adjusted(0, 20, 0, 20),
                Qt.AlignCenter,
                "Space 播放 · ←/→ ±5s · ↑/↓ 音量 · C 倍速 · F 全屏 · Esc 退出",
            )
            p.end()
            player._placeholder.setPixmap(QPixmap.fromImage(canvas))
            player._stage_stack.setCurrentWidget(player._placeholder)

            hover_x = int(player.seek_slider.width() * 0.45)
            _send_slider_hover(player.seek_slider, hover_x)
            qapp.processEvents()

            assert player._scrub_bubble.isVisible() is True
            assert player.rect().contains(player._scrub_bubble.geometry())
            assert not player._scrub_bubble.geometry().intersects(player.seek_handle_rect())
            assert not player._scrub_bubble.geometry().intersects(player._ctrl_bar.geometry())

            pix = win.grab()
            for out_dir in shot_dirs:
                out_fp = out_dir / f"S13_cinema_player_{th_name}.png"
                assert pix.save(str(out_fp), "PNG")
                assert out_fp.is_file() and out_fp.stat().st_size > 8192
    finally:
        win.shutdown()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)
