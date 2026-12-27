"""COZONE Studio v1.4.0 D02: CinemaPlayerWidget Zero-Jump Fullscreen, Dual-Row Theater Seekbar,
Unified Muscle-Memory Shortcuts, 180ms Click Debounce, Loading Stage & Subtitle Hygiene.

Strictly 100% offline: all state lives under ``tmp_path`` and zero network requests occur.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QPointF, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QKeyEvent, QLinearGradient, QMouseEvent, QPainter, QPixmap, QWheelEvent
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QMenu, QPushButton, QSlider, QWidget

from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.cinema_subtitles import SubtitleCue, SubtitleTrack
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


def _wait_until(app: QApplication, predicate, timeout_s: float = 2.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert predicate()


def _wcag_contrast(fg: QColor | str, bg: QColor | str) -> float:
    def _lin(ch: int) -> float:
        c = ch / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    def _rel_lum(col: QColor) -> float:
        return 0.2126 * _lin(col.red()) + 0.7152 * _lin(col.green()) + 0.722 * 0.1 * _lin(col.blue())

    def _exact_lum(col: QColor) -> float:
        return 0.2126 * _lin(col.red()) + 0.7152 * _lin(col.green()) + 0.0722 * _lin(col.blue())

    del _rel_lum
    c1 = QColor(fg) if isinstance(fg, str) else QColor(fg)
    c2 = QColor(bg) if isinstance(bg, str) else QColor(bg)
    l1 = _exact_lum(c1)
    l2 = _exact_lum(c2)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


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
    for mod_name in ("cozone.gui.studio.cinema_player", "cozone.gui.studio.cinema_player_window"):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)

    reset_media_focus_for_tests()
    try:
        yield app_root
    finally:
        reset_media_focus_for_tests()


class _FakeMpD02(QObject):
    """Deterministic QMediaPlayer double recording plays, pauses, stops, seeks, rates & sources."""

    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    errorOccurred = Signal(object, str)
    bufferProgressChanged = Signal(float)
    metaDataChanged = Signal()
    tracksChanged = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pos = 0
        self.dur = 3_600_000
        self.rate = 1.0
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self.seeks: list[int] = []
        self.sources: list[str] = []
        self.play_calls = 0
        self.pause_calls = 0
        self.stop_calls = 0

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
        self.play_calls += 1
        self._state = QMediaPlayer.PlaybackState.PlayingState
        self.playbackStateChanged.emit(self._state)

    def pause(self) -> None:
        self.pause_calls += 1
        self._state = QMediaPlayer.PlaybackState.PausedState
        self.playbackStateChanged.emit(self._state)

    def stop(self) -> None:
        self.stop_calls += 1
        self.pos = 0
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self.playbackStateChanged.emit(self._state)

    def setSource(self, qurl) -> None:  # noqa: N802
        self.pos = 0
        self.sources.append(qurl.toString())

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None


def _make_item(
    key: str = "d02-film|2026",
    title: str = "星际漫游",
    *,
    ep_count: int = 3,
    with_backup: bool = True,
) -> CinemaItem:
    eps1 = tuple(
        PlayEpisode(f"第{i:02d}集", f"https://cdn1.example.invalid/{key}/ep{i}.m3u8", i - 1)
        for i in range(1, ep_count + 1)
    )
    routes = [PlayRoute("主线A", "src_a", "主源A", eps1, quality="1080P", latency_ms=140)]
    if with_backup:
        eps2 = tuple(
            PlayEpisode(f"第{i:02d}集", f"https://cdn2.example.invalid/{key}/ep{i}.m3u8", i - 1)
            for i in range(1, ep_count + 1)
        )
        routes.append(PlayRoute("备线B", "src_b", "备源B", eps2, quality="4K", latency_ms=95))
    return CinemaItem(
        key=key,
        title=title,
        source_id="src_a",
        source_name="主源A",
        vod_id="14002",
        year="2026",
        category="科幻",
        remarks=f"{ep_count}集全 · 1080P",
        routes=tuple(routes),
    )


def _wire_fake_player(player, monkeypatch: pytest.MonkeyPatch) -> _FakeMpD02:
    mp = _FakeMpD02(player)
    player._mp = mp
    seq = [0]

    def _reg(url: str, **_kw) -> str:
        seq[0] += 1
        return f"http://127.0.0.1:49994/stream/d02_{seq[0]}/index.m3u8?src={url}"

    monkeypatch.setattr(player._proxy, "register_stream", _reg)
    monkeypatch.setattr(player._proxy, "pin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "unpin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "cancel_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player, "_refresh_media_info", lambda: None)
    return mp


# ==============================================================================
# 1. show_loading_stage clears old media and displays crisp loading overlay
# ==============================================================================
def test_show_loading_stage_clears_old_media_and_displays_overlay(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    player = CinemaPlayerWidget(host)
    mp = _wire_fake_player(player, monkeypatch)
    cancelled: list[str] = []
    monkeypatch.setattr(player._proxy, "cancel_stream", lambda u="": cancelled.append(str(u)))

    try:
        player.resize(1080, 680)
        player.show()
        item_a = _make_item(key="old|2025", title="旧影片")
        assert player.play_episode(item_a, item_a.routes[0], item_a.routes[0].episodes[0]) is True
        old_proxy = player._cur_proxy_url
        player.set_subtitle_track(SubtitleTrack([SubtitleCue(0, 5000, "旧片台词")], source_name="old.srt"), "old.srt")
        assert player.is_playing() is True
        assert player._sub_track is not None

        # Opening a new unbound film calls show_loading_stage -> immediately clears old media & shows loading stage!
        player.show_loading_stage("沙丘：第二部", "正在匹配 4K 直连线路，请稍候…")
        qapp.processEvents()

        assert player.is_playing() is False
        assert mp.stop_calls >= 1
        assert mp.sources[-1] == ""  # QUrl() cleared old source
        assert old_proxy in cancelled
        assert player._cur_item is None
        assert player._cur_episode is None
        assert player._cur_route is None
        assert player._sub_track is None
        assert player._stage_stack.currentWidget() is player._loading_stage_card
        assert player._loading_title_lbl.text() == "沙丘：第二部"
        assert player._loading_sub_lbl.text() == "正在匹配 4K 直连线路，请稍候…"
        assert player.now_lbl.text() == "沙丘：第二部"
        assert player.state_badge.text() == "加载中…"

        # Empty-argument fallback stays readable
        player.show_loading_stage()
        assert player._stage_stack.currentWidget() is player._loading_stage_card
        assert "加载" in player._loading_title_lbl.text()
    finally:
        player.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 2. _execute_seamless_route_failover host takeover + _restore_software_decode_env
# ==============================================================================
def test_seamless_failover_respects_host_takeover_and_restores_sw_decode_env(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.core import live_ffmpeg_bridge
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    monkeypatch.setattr(live_ffmpeg_bridge, "resolve_ffmpeg_exe", lambda: "")
    monkeypatch.setenv("QT_FFMPEG_DECODING_HW_DEVICE_TYPES", "d3d11va")

    # Part A: Host connected to playback_failed -> no duplicate self-failover overwriting host error/switching state!
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    player = CinemaPlayerWidget(host)
    mp = _wire_fake_player(player, monkeypatch)
    host_events: list[str] = []

    def _host_takeover(reason: str) -> None:
        host_events.append(reason)
        player.show_friendly_error("宿主正在跨源重搜", "请稍候")

    player.playback_failed.connect(_host_takeover)
    item = _make_item()

    try:
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(1_800_000)
        mp.pos = 95_000
        player._on_pos(95_000)

        play_calls = [0]
        orig_play = player.play_episode

        def _spy_play(*a, **kw):
            play_calls[0] += 1
            return orig_play(*a, **kw)

        monkeypatch.setattr(player, "play_episode", _spy_play)
        player._on_error(object(), "upstream 502")

        assert host_events == ["upstream 502"]
        assert play_calls[0] == 0, "Duplicate self-failover ran despite host taking over playback_failed!"
        assert player._stage_stack.currentWidget() is player._error_card
        assert player._error_title_lbl.text() == "宿主正在跨源重搜"
    finally:
        player.shutdown()
        _flush_qt(qapp)

    # Part B: Software-decode env is restored before starting backup failover stream OR next episode!
    standalone = CinemaPlayerWidget(host)
    mp2 = _wire_fake_player(standalone, monkeypatch)
    observed_env_at_play: list[str | None] = []
    orig_reg = standalone._proxy.register_stream

    def _spy_reg(url: str, **kw) -> str:
        observed_env_at_play.append(os.environ.get("QT_FFMPEG_DECODING_HW_DEVICE_TYPES"))
        return orig_reg(url, **kw)

    monkeypatch.setattr(standalone._proxy, "register_stream", _spy_reg)

    try:
        assert standalone.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        standalone._on_dur(1_800_000)
        mp2.pos = 60_000
        standalone._on_pos(60_000)

        # First HW decode fault switches to software decode; v1.6.0 F05 restores env immediately in try/finally
        standalone._on_error(QMediaPlayer.Error.FormatError, "d3d11va hardware decoder failed for av1")
        assert standalone.is_software_decode_active() is True
        assert os.environ.get("QT_FFMPEG_DECODING_HW_DEVICE_TYPES") == "d3d11va"

        # Second fault fails over to backup route -> env stays cleanly restored BEFORE next stream!
        observed_env_at_play.clear()
        standalone._on_error(QMediaPlayer.Error.FormatError, "d3d11va hardware decoder failed for av1")
        assert standalone._cur_route == item.routes[1]
        assert os.environ.get("QT_FFMPEG_DECODING_HW_DEVICE_TYPES") == "d3d11va"
        assert observed_env_at_play == ["d3d11va"]

        # Trigger HW fallback again on Ep2, then switch to Ep3 -> env stays cleanly restored!
        assert standalone.play_episode(item, item.routes[0], item.routes[0].episodes[1]) is True
        standalone._on_error(QMediaPlayer.Error.FormatError, "dxva2 hwdevice init failed")
        assert os.environ.get("QT_FFMPEG_DECODING_HW_DEVICE_TYPES") == "d3d11va"

        observed_env_at_play.clear()
        assert standalone.play_episode(item, item.routes[0], item.routes[0].episodes[2]) is True
        assert os.environ.get("QT_FFMPEG_DECODING_HW_DEVICE_TYPES") == "d3d11va"
        assert observed_env_at_play == ["d3d11va"]
    finally:
        standalone.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 3. Zero-Jump Fullscreen Overlay, Resize Repositioning & Autohide Guards (2600ms)
# ==============================================================================
def test_zero_jump_fullscreen_overlay_and_autohide_blocking_2600ms(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "state")
    player = win.player
    mp = _wire_fake_player(player, monkeypatch)

    try:
        win.resize(1260, 830)
        win.show()
        item = _make_item()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(3_600_000)

        vw = QWidget(player._stage_stack)
        player._stage_stack.addWidget(vw)
        player._video_widget = vw
        player._stage_stack.setCurrentWidget(vw)
        qapp.processEvents()

        assert player._fs_hide_timer.interval() == 2600

        # Enter fullscreen: _top_bar & _ctrl_bar detach from _root_lay as translucent floating overlays!
        player.set_fullscreen_state(True)
        win.set_fullscreen(True)
        win.resize(1260, 830)
        qapp.processEvents()

        assert player._root_lay.indexOf(player._top_bar) == -1
        assert player._root_lay.indexOf(player._ctrl_bar) == -1
        assert "rgba(" in player._top_bar.styleSheet().lower()
        assert "rgba(" in player._ctrl_bar.styleSheet().lower()

        child_widgets = [w for w in player.children() if isinstance(w, QWidget)]
        stage_idx = child_widgets.index(player._stage_stack)
        assert child_widgets.index(player._top_bar) > stage_idx
        assert child_widgets.index(player._ctrl_bar) > stage_idx

        # Stage geometry and video widget geometry MUST NOT move by even 1px when controls hide/show!
        stage_shown = QRect(player._stage_stack.geometry())
        vw_shown = QRect(vw.geometry())
        assert player._top_bar.geometry().top() == stage_shown.top()
        assert player._ctrl_bar.geometry().bottom() == stage_shown.bottom()

        monkeypatch.setattr(player, "_cursor_over_chrome", lambda: False)
        player._hide_fullscreen_chrome()
        qapp.processEvents()
        assert player._top_bar.isHidden() is True
        assert player._ctrl_bar.isHidden() is True
        assert vw.cursor().shape() == Qt.BlankCursor
        assert player._stage_stack.geometry() == stage_shown
        assert vw.geometry() == vw_shown

        player._reveal_fullscreen_chrome()
        qapp.processEvents()
        assert player._top_bar.isHidden() is False
        assert player._ctrl_bar.isHidden() is False
        assert vw.cursor().shape() != Qt.BlankCursor
        assert player._stage_stack.geometry() == stage_shown
        assert vw.geometry() == vw_shown

        # Resizing in fullscreen repositions floating overlays cleanly to new bounds!
        win.resize(1440, 900)
        qapp.processEvents()
        stage_resized = QRect(player._stage_stack.geometry())
        assert player._top_bar.width() == stage_resized.width()
        assert player._ctrl_bar.width() == stage_resized.width()
        assert player._ctrl_bar.geometry().bottom() == stage_resized.bottom()

        # Block auto-hide when QApplication.activePopupWidget() is open!
        fake_popup = QMenu(player)
        try:
            monkeypatch.setattr(QApplication, "activePopupWidget", staticmethod(lambda: fake_popup))
            player._hide_fullscreen_chrome()
            assert player._top_bar.isHidden() is False
            assert player._ctrl_bar.isHidden() is False
            assert vw.cursor().shape() != Qt.BlankCursor
        finally:
            monkeypatch.setattr(QApplication, "activePopupWidget", staticmethod(lambda: None))
            fake_popup.deleteLater()

        # Block auto-hide when episode drawer is open!
        win.set_drawer_open(True)
        qapp.processEvents()
        player._hide_fullscreen_chrome()
        assert player._top_bar.isHidden() is False
        assert player._ctrl_bar.isHidden() is False
        assert vw.cursor().shape() != Qt.BlankCursor

        # Closing drawer restores auto-hide!
        win.set_drawer_open(False)
        qapp.processEvents()
        player._hide_fullscreen_chrome()
        assert player._top_bar.isHidden() is True
        assert player._ctrl_bar.isHidden() is True

        # Exiting fullscreen re-attaches _top_bar and _ctrl_bar cleanly to _root_lay!
        # In CinemaPlayerWindow windowed mode (D03 single-header), win._watch_hdr is the visible top header.
        player.set_fullscreen_state(False)
        win.set_fullscreen(False)
        qapp.processEvents()
        assert player._root_lay.indexOf(player._top_bar) == 0
        assert player._root_lay.indexOf(player._ctrl_bar) >= 0
        assert win._watch_hdr.isHidden() is False
        assert player._ctrl_bar.isHidden() is False
    finally:
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 4. Dual-Row Controls, 26px Seekbar, Alabaster Buffer Bar, No Double Commit,
#    90ms Live Drag Preview & Target-Aware Anti-Snapback (<=1.8s / <=12000ms)
# ==============================================================================
def test_dual_row_seekbar_no_double_commit_drag_preview_and_anti_snapback(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio import cinema_player as cp_mod
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    prev_theme = studio_theme.preference or studio_theme.name
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    player = CinemaPlayerWidget(host)
    mp = _wire_fake_player(player, monkeypatch)

    try:
        player.resize(1100, 680)
        player.show()
        item = _make_item()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(1_000_000)
        qapp.processEvents()

        # 1. Dual-row theater layout: top row = full-width 26px seekbar; bottom row = controls below seekbar!
        assert player.seek_slider.height() == 26
        assert player.seek_slider.width() >= player._ctrl_bar.width() - 24
        seek_bottom = player.seek_slider.geometry().bottom()
        for bottom_ctrl in (
            player.play_btn,
            player.time_lbl,
            player.route_pill_btn,
            player.mute_btn,
            player.vol_slider,
            player.rate_btn,
            player.subtitle_btn,
            player.pip_btn,
            player.fs_btn,
        ):
            assert not bottom_ctrl.isHidden()
            assert bottom_ctrl.geometry().top() >= seek_bottom - 2

        # 2. Alabaster light-theme buffer-bar color derived from studio_theme (clearly visible against light track!)
        studio_theme.apply("alabaster", app=qapp)
        qapp.processEvents()
        buf_light = player.seek_slider._buffer_bar_color()
        track_light = studio_theme.color("track")
        assert buf_light.alpha() >= 100
        # Clearly darker than alabaster light track (#d2cdc3) so buffered range stands out cleanly!
        assert (buf_light.red() + buf_light.green() + buf_light.blue()) < (
            track_light.red() + track_light.green() + track_light.blue()
        )
        player.seek_slider.set_buffer_progress(0.75)
        assert not player.seek_slider.grab().isNull()

        studio_theme.apply("obsidian", app=qapp)
        qapp.processEvents()
        buf_dark = player.seek_slider._buffer_bar_color()
        track_dark = studio_theme.color("track")
        assert (buf_dark.red() + buf_dark.green() + buf_dark.blue()) > (
            track_dark.red() + track_dark.green() + track_dark.blue()
        )

        # 3. Single click-and-release fires EXACTLY ONE setPosition() and ONE OSD (no duplicate sliderReleased commit!)
        mp.seeks.clear()
        osd_calls: list[str] = []
        orig_osd = player.show_osd
        monkeypatch.setattr(player, "show_osd", lambda txt, **kw: (osd_calls.append(str(txt)), orig_osd(txt, **kw)))

        mid_pt = QPointF(float(player.seek_slider.width() // 2), 13.0)
        ev_down = QMouseEvent(QEvent.MouseButtonPress, mid_pt, mid_pt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        ev_up = QMouseEvent(QEvent.MouseButtonRelease, mid_pt, mid_pt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
        player.seek_slider.mousePressEvent(ev_down)
        player.seek_slider.mouseReleaseEvent(ev_up)
        qapp.processEvents()
        assert len(mp.seeks) == 1
        assert len(osd_calls) == 1

        # Keyboard actionTriggered still commits seek cleanly (via real QSlider.triggerAction)
        mp.seeks.clear()
        player.seek_slider.setValue(615_000)
        player.seek_slider.triggerAction(QSlider.SliderAction.SliderSingleStepAdd)
        assert mp.seeks == [620_000]

        # 4. 90ms-throttled live drag preview over local files and buffered ranges
        clock = SimpleNamespace(t=5000.0)
        monkeypatch.setattr(cp_mod.time, "monotonic", lambda: clock.t)

        # 4a. Network HLS with 50% buffered: inside buffered range previews throttled at 90ms; beyond does NOT preview!
        mp.seeks.clear()
        player.seek_slider.set_buffer_progress(0.50)
        player._dragging = True
        player._drag_origin_val = -1
        player._last_drag_preview_ts = 0.0

        player._preview_seek(700_000)  # > 500,000 buffered -> NO preview seek
        assert mp.seeks == []

        player._preview_seek(200_000)  # <= 500,000 buffered -> immediate 1st preview
        assert mp.seeks == [200_000]

        clock.t += 0.030  # 30ms later (< 90ms) -> coalesced, not immediately dispatched
        player._preview_seek(250_000)
        clock.t += 0.030  # 60ms later (< 90ms) -> updated pending value
        player._preview_seek(310_000)
        assert mp.seeks == [200_000]

        clock.t += 0.040  # >= 90ms -> flush fires coalesced latest position 310,000
        player._flush_drag_preview()
        assert mp.seeks == [200_000, 310_000]

        # 4b. Local file:// stream previews across full duration at 90ms throttle!
        local_ep = PlayEpisode("本地", (tmp_path / "movie.mp4").as_uri(), 0)
        local_rt = PlayRoute("本地", "local", "本地", (local_ep,))
        local_item = CinemaItem("local|2026", "本地电影", "local", "本地", routes=(local_rt,))
        assert player.play_episode(local_item, local_rt, local_ep) is True
        player._on_dur(1_000_000)
        player.seek_slider.set_buffer_progress(0.0)
        mp.seeks.clear()
        player._dragging = True
        player._drag_origin_val = -1
        player._last_drag_preview_ts = 0.0
        player._preview_seek(820_000)
        assert mp.seeks == [820_000]
        player._dragging = False

        # 5. Target-aware anti-snapback: holds up to 1.8s against stale HLS pos, releases early when <= 12000ms!
        clock.t = 6000.0
        player._jump_to_ms(300_000)
        assert player.seek_slider.value() == 300_000

        # 0.8s later (> old 0.65s!): stale HLS frame 15,000ms must NOT snap slider back!
        clock.t = 6000.8
        player._on_pos(15_000)
        assert player.seek_slider.value() == 300_000
        assert player._last_valid_pos_ms == 300_000

        # 1.1s later: HLS lands on nearby keyframe 292,500ms (abs diff 7,500 <= 12,000) -> releases hold EARLY!
        clock.t = 6001.1
        player._on_pos(292_500)
        assert player.seek_slider.value() == 292_500
        assert player._seek_hold_target_ms == -1

        # Max hold cap at 1.8s: if backend never reaches target, releases cleanly after 1.8s
        clock.t = 6010.0
        player._jump_to_ms(700_000)
        clock.t = 6011.5
        player._on_pos(295_000)
        assert player.seek_slider.value() == 700_000
        clock.t = 6011.85
        player._on_pos(296_000)
        assert player.seek_slider.value() == 296_000
    finally:
        player.shutdown()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)


# ==============================================================================
# 5. Muscle-Memory Shortcuts (M/B/X/C/Z), Persistent Long-Right OSD (>=280ms),
#    180ms Click/Double-Click Debounce & Letterbox Stage Click/Wheel
# ==============================================================================
def test_muscle_memory_shortcuts_long_right_osd_and_180ms_click_debounce_letterbox(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio import cinema_player as cp_mod
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    player = CinemaPlayerWidget(host)
    mp = _wire_fake_player(player, monkeypatch)
    snaps: list[int] = []
    player.progress_snapshot.connect(lambda *a: snaps.append(int(a[5])))

    try:
        player.resize(1040, 640)
        player.show()
        assert player.focusPolicy() == Qt.StrongFocus

        item = _make_item()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(600_000)
        mp.pos = 120_000
        player._on_pos(120_000)
        vw = QWidget(player._stage_stack)
        vw.installEventFilter(player)
        player._stage_stack.addWidget(vw)
        player._video_widget = vw
        player._stage_stack.setCurrentWidget(vw)
        player.setFocus()
        qapp.processEvents()

        # 1. M = mute toggle (unified VOD & Live!), B = bookmark in VOD
        assert player.mute_btn.isChecked() is False
        QTest.keyClick(player, Qt.Key_M)
        assert player.mute_btn.isChecked() is True
        assert player.list_bookmarks() == []
        QTest.keyClick(player, Qt.Key_M)
        assert player.mute_btn.isChecked() is False

        QTest.keyClick(player, Qt.Key_B)
        assert player.list_bookmarks() == [120_000]

        # 2. X (slower), C (faster), Z (reset 1.0x) via _step_rate
        assert mp.rate == pytest.approx(1.0)
        QTest.keyClick(player, Qt.Key_C)
        assert mp.rate == pytest.approx(1.25)
        QTest.keyClick(player, Qt.Key_C)
        assert mp.rate == pytest.approx(1.5)
        QTest.keyClick(player, Qt.Key_X)
        assert mp.rate == pytest.approx(1.25)
        QTest.keyClick(player, Qt.Key_Z)
        assert mp.rate == pytest.approx(1.0)

        # 3. Long-press Right: < 280ms auto-repeat MUST NOT prematurely boost; >= 280ms shows persistent OSD!
        clock = SimpleNamespace(t=9000.0)
        monkeypatch.setattr(cp_mod.time, "monotonic", lambda: clock.t)
        mp.seeks.clear()

        # Premature repeat at 120ms (< 280ms)
        QApplication.sendEvent(player, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", False))
        clock.t += 0.12
        QApplication.sendEvent(player, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", True))
        assert player._temp_boost_active is False
        assert mp.rate == pytest.approx(1.0)
        # Releasing early performs normal +5s seek
        clock.t += 0.05
        QApplication.sendEvent(player, QKeyEvent(QEvent.KeyRelease, Qt.Key_Right, Qt.NoModifier, "", False))
        assert mp.seeks == [125_000]

        # Real hold >= 280ms activates 2.5x boost with persistent OSD "2.5x 倍速快进中" until release!
        clock.t = 9100.0
        QApplication.sendEvent(player, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", False))
        clock.t += 0.30
        QApplication.sendEvent(player, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", True))
        assert player._temp_boost_active is True
        assert mp.rate == pytest.approx(2.5)
        assert player._last_osd_text == "2.5x 倍速快进中"
        assert player._osd._hide_timer.isActive() is False  # Persistent until key release!

        QApplication.sendEvent(player, QKeyEvent(QEvent.KeyRelease, Qt.Key_Right, Qt.NoModifier, "", False))
        assert player._temp_boost_active is False
        assert mp.rate == pytest.approx(1.0)
        assert player._osd._hide_timer.isActive() is True

        # Restore real monotonic clock for Qt timer tests
        monkeypatch.setattr(cp_mod.time, "monotonic", time.monotonic)

        # 4. 180ms single-click debounce: double-clicking fullscreen NEVER causes pause / DB snapshot glitch!
        assert player._click_debounce_timer.interval() == 180
        mp.pause_calls = 0
        snaps.clear()
        pt = QPointF(40.0, 40.0)
        QApplication.sendEvent(vw, QMouseEvent(QEvent.MouseButtonPress, pt, pt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        QApplication.sendEvent(vw, QMouseEvent(QEvent.MouseButtonRelease, pt, pt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        assert player._click_debounce_timer.isActive() is True
        assert mp.pause_calls == 0  # Has NOT paused yet!

        # Double-click arrives inside 180ms window -> cancels debounce timer & enters fullscreen cleanly!
        QApplication.sendEvent(vw, QMouseEvent(QEvent.MouseButtonDblClick, pt, pt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        QApplication.sendEvent(vw, QMouseEvent(QEvent.MouseButtonRelease, pt, pt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        qapp.processEvents()
        assert player._click_debounce_timer.isActive() is False
        assert player.is_fullscreen is True
        assert player.is_playing() is True
        assert mp.pause_calls == 0
        assert snaps == []

        # Single click commits toggle_play after 180ms
        QApplication.sendEvent(vw, QMouseEvent(QEvent.MouseButtonPress, pt, pt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        QApplication.sendEvent(vw, QMouseEvent(QEvent.MouseButtonRelease, pt, pt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        assert player.is_playing() is True
        _wait_until(qapp, lambda: player.is_playing() is False, timeout_s=1.0)
        assert mp.pause_calls == 1

        # 5. Letterbox black bars on _stage_stack respond to wheel volume and click/double-click!
        player.set_fullscreen_state(False)
        player.vol_slider.setValue(50)
        w_up = QWheelEvent(
            QPointF(10.0, 10.0),
            QPointF(10.0, 10.0),
            QPoint(0, 0),
            QPoint(0, 120),
            Qt.NoButton,
            Qt.NoModifier,
            Qt.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(player._stage_stack, w_up)
        assert player.vol_slider.value() == 55

        # Double-click on letterbox black bars toggles fullscreen without toggling play state!
        playing_before = player.is_playing()
        QApplication.sendEvent(player._stage_stack, QMouseEvent(QEvent.MouseButtonPress, pt, pt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        QApplication.sendEvent(player._stage_stack, QMouseEvent(QEvent.MouseButtonRelease, pt, pt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        QApplication.sendEvent(player._stage_stack, QMouseEvent(QEvent.MouseButtonDblClick, pt, pt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        QApplication.sendEvent(player._stage_stack, QMouseEvent(QEvent.MouseButtonRelease, pt, pt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        qapp.processEvents()
        assert player.is_fullscreen is True
        assert player.is_playing() is playing_before
    finally:
        player.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 6. Subtitles No-Bleed, Tuple Matching Fix, Multi-Monitor/On-Top & deleteLater()
# ==============================================================================
def test_subtitles_no_bleed_tuple_match_multimonitor_ontop_and_delete_later(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio import cinema_player as cp_mod
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    player = CinemaPlayerWidget(host)
    _wire_fake_player(player, monkeypatch)

    try:
        player.resize(1000, 620)
        player.show()
        item1 = _make_item(key="sub-s1|2026", title="剧集一")
        item2 = _make_item(key="sub-s2|2026", title="剧集二")

        # 1. Tuple matching fix in set_subtitle_track (~L3796): "Chinese · Dune.srt" matches name="Dune.srt"
        assert player.play_episode(item1, item1.routes[0], item1.routes[0].episodes[0]) is True
        player.set_external_subtitles(
            [
                ("Chinese", "Chinese · Dune.Part.Two.srt", "https://sub.example.invalid/dune2_zh.srt"),
                ("English", "English · Dune.Part.Two.en.srt", "https://sub.example.invalid/dune2_en.srt"),
            ]
        )
        ep1_track = SubtitleTrack([SubtitleCue(0, 10_000, "第一集台词")], source_name="Dune.Part.Two.srt")
        player.set_subtitle_track(ep1_track, "Dune.Part.Two.srt")
        assert player.active_external_subtitle_index == 0
        assert player._ext_sub_cache.get(0) is ep1_track

        # Switching routes on the SAME episode preserves external subtitle track!
        assert player.play_episode(item1, item1.routes[1], item1.routes[1].episodes[0]) is True
        assert player._sub_track is ep1_track

        # 2. Switching to Episode 2 UNCONDITIONALLY clears old _sub_track (zero bleed!)
        assert player.play_episode(item1, item1.routes[1], item1.routes[1].episodes[1]) is True
        assert player._sub_track is None
        assert player._active_ext_sub_idx == -1
        assert player._ext_sub_path == ""
        assert player._subtitle_overlay.text() == ""

        # Also test local file subtitle without _ext_sub_tracks -> Ep1 to Film 2 MUST clear unconditionally!
        local_srt = tmp_path / "ep1_local.srt"
        local_srt.write_text("1\n00:00:00,000 --> 00:00:10,000\n本地字幕\n", encoding="utf-8")
        assert player.load_subtitle_file(str(local_srt)) is True
        assert player._sub_track is not None and player._ext_sub_tracks == []
        assert player.play_episode(item2, item2.routes[0], item2.routes[0].episodes[0]) is True
        assert player._sub_track is None
        assert player._ext_sub_path == ""
        assert player._subtitle_overlay.text() == ""

        # 3. External floating subtitles stay visible when window is unfocused (multi-monitor) OR pinned on_top!
        monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
        monkeypatch.setattr(player, "isActiveWindow", lambda: False)
        player._subtitle_overlay.set_cue(player._stage_stack, "多屏失焦仍可见字幕")
        assert player._subtitle_overlay.isVisible() is True
        assert player._subtitle_overlay.text() == "多屏失焦仍可见字幕"

        player.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        player.show()
        player._subtitle_overlay.set_cue(player._stage_stack, "置顶可见字幕")
        assert player._subtitle_overlay.isVisible() is True
        assert player._subtitle_overlay.text() == "置顶可见字幕"

        # Minimized window hides subtitle cleanly
        monkeypatch.setattr(player, "isMinimized", lambda: True)
        player._subtitle_overlay.set_cue(player._stage_stack, "最小化应隐藏")
        assert player._subtitle_overlay.isVisible() is False
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

        # 4. Every QMenu(self) & QDialog(self) in cinema_player.py calls deleteLater()
        deleted_menus: list[QMenu] = []
        deleted_dialogs: list[QDialog] = []

        class _TrackedMenu(QMenu):
            def exec(self, *_a, **_kw):
                return None

            def deleteLater(self):  # noqa: N802
                deleted_menus.append(self)
                super().deleteLater()

        class _TrackedDialog(QDialog):
            def exec(self, *_a, **_kw):
                return QDialog.DialogCode.Rejected

            def deleteLater(self):  # noqa: N802
                deleted_dialogs.append(self)
                super().deleteLater()

        monkeypatch.setattr(cp_mod, "QMenu", _TrackedMenu)
        monkeypatch.setattr(cp_mod, "QDialog", _TrackedDialog)

        player._open_player_settings_menu()
        player._open_video_context_menu(QPoint(10, 10))
        player._open_subtitle_quick_menu()
        player._on_route_pill_clicked()
        assert len(deleted_menus) == 4

        player._open_skip_timing_dialog()
        player._open_subtitle_dialog()
        player._cur_raw_url = "https://93.184.216.34/video.m3u8"
        player.open_dlna_cast_dialog()
        assert len(deleted_dialogs) == 3

        # Static AST verification: every method instantiating QMenu(self) or QDialog(self) invokes deleteLater()
        src = (_REPO_ROOT / "cozone" / "gui" / "studio" / "cinema_player.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
            creates_popup = any(
                isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id in {"QMenu", "QDialog"}
                for c in ast.walk(fn)
            )
            if creates_popup:
                has_delete_later = any(
                    isinstance(c, ast.Call)
                    and isinstance(c.func, ast.Attribute)
                    and c.func.attr == "deleteLater"
                    for c in ast.walk(fn)
                )
                assert has_delete_later, f"{fn.name} creates QMenu/QDialog without deleteLater()"
    finally:
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
        player.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 7. Zero Hex, WCAG >= 4.5:1, Tooltips <= 20 Chars, Zero Idle Timers & 1260x830 Screenshots
# ==============================================================================
def test_zero_hex_wcag_tooltips_zero_idle_timers_and_1260x830_screenshots(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    # 1. Source hygiene checks on cinema_player.py
    cp_src = (_REPO_ROOT / "cozone" / "gui" / "studio" / "cinema_player.py").read_text(encoding="utf-8")
    assert not _HEX_RE.search(cp_src), f"Hardcoded hex literal found: {_HEX_RE.findall(cp_src)}"
    tree = ast.parse(cp_src)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "setToolTip"
            and node.args
            and isinstance(node.args[-1], ast.Constant)
            and isinstance(node.args[-1].value, str)
        ):
            visible = re.sub(r"\s+", "", node.args[-1].value)
            assert len(visible) <= 20, f"cinema_player.py:{node.lineno} tooltip > 20 chars: {node.args[-1].value!r}"

    # 2. Prepare screenshot output directories
    shot_dirs: list[Path] = []
    if env_dir := os.environ.get("D02_SHOTS"):
        shot_dirs.append(Path(env_dir))
    if brain_dir := os.environ.get("D02_BRAIN_SHOTS"):
        shot_dirs.append(Path(brain_dir))
    if not shot_dirs:
        shot_dirs.append(tmp_path / "screens")
    for d in shot_dirs:
        d.mkdir(parents=True, exist_ok=True)

    prev_theme = studio_theme.preference or studio_theme.name
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "shot_state")
    player = win.player
    mp = _wire_fake_player(player, monkeypatch)

    try:
        item = _make_item(title="星际漫游")
        win.resize(1260, 830)
        win.show()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        win.set_title("星际漫游 · 第01集")
        player._on_dur(5_400_000)
        mp.pos = 1_960_000
        player._on_pos(1_960_000)
        player.seek_slider.set_buffer_progress(0.72)
        player.add_bookmark(900_000)
        player.add_bookmark(3_100_000)
        player.set_subtitle_track(
            SubtitleTrack([SubtitleCue(0, 5_400_000, "我们在星海之间穿行，光年之外依然清澈。")], source_name="星际漫游.srt"),
            "星际漫游.srt",
        )

        # Verify 0 active QTimers (including new 90ms drag preview & 180ms click debounce timers!) on hide
        player._drag_preview_timer.start(90)
        player._click_debounce_timer.start(180)
        win.hide()
        qapp.processEvents()
        assert [t for t in player.findChildren(QTimer) if t.isActive()] == []
        win.show()
        qapp.processEvents()

        for th_name in STUDIO_THEMES:
            studio_theme.apply(th_name, app=qapp)
            qapp.setPalette(build_studio_palette(th_name, accent_key=studio_theme.accent_key))
            win.apply_theme()
            player.apply_theme()
            win.resize(1260, 830)
            qapp.processEvents()

            # WCAG >= 4.5:1 checks including fullscreen translucent overlay blended over pure black video
            t = studio_theme.token
            assert _wcag_contrast(t("text"), t("bg")) >= 4.5, th_name
            assert _wcag_contrast(t("muted"), t("bg")) >= 4.5, th_name
            assert _wcag_contrast(t("text"), t("card2")) >= 4.5, th_name
            assert _wcag_contrast(t("muted"), t("card2")) >= 4.5, th_name
            assert _wcag_contrast(t("accent"), t("accent_bg")) >= 4.5, th_name

            bg_col = studio_theme.color("bg")
            alpha = (220 if studio_theme.is_dark else 236) / 255.0
            blended = QColor(
                int(round(bg_col.red() * alpha)),
                int(round(bg_col.green() * alpha)),
                int(round(bg_col.blue() * alpha)),
            )
            assert _wcag_contrast(t("text"), blended) >= 4.5, th_name
            assert _wcag_contrast(t("muted"), blended) >= 4.5, th_name

            # A. Windowed 1260x830 shot showcasing Dual-Row Theater Controls + 26px Seekbar + Buffer Bar + Subtitle
            st_sz = player._stage_stack.size()
            canvas = QImage(max(320, st_sz.width()), max(180, st_sz.height()), QImage.Format_ARGB32)
            p = QPainter(canvas)
            p.setRenderHint(QPainter.Antialiasing, True)
            grad = QLinearGradient(0, 0, canvas.width(), canvas.height())
            grad.setColorAt(0.0, QColor(t("bg")))
            grad.setColorAt(0.5, QColor(t("card2")))
            grad.setColorAt(1.0, QColor(t("surface")))
            p.fillRect(canvas.rect(), grad)
            p.setPen(QColor(t("text")))
            p.setFont(mono_font(18.0, bold=True))
            p.drawText(canvas.rect().adjusted(0, -34, 0, -34), Qt.AlignCenter, "星际漫游 · 第01集  [1080P · 主线A]")
            p.setPen(QColor(t("muted")))
            p.setFont(mono_font(11.0, bold=False))
            p.drawText(
                canvas.rect().adjusted(0, 14, 0, 14),
                Qt.AlignCenter,
                "双排剧场控制栏 · 26px 进度条 · M 静音 / B 书签 / X C Z 倍速",
            )
            p.end()
            player._placeholder.setPixmap(QPixmap.fromImage(canvas))
            player._stage_stack.setCurrentWidget(player._placeholder)
            qapp.processEvents()

            pix = win.grab()
            assert pix.width() == 1260 and pix.height() == 830
            for d in shot_dirs:
                out_fp = d / f"D02_theater_{th_name}.png"
                assert pix.save(str(out_fp), "PNG")
                assert out_fp.is_file() and out_fp.stat().st_size > 12_288

            # B. Fullscreen 1260x830 translucent zero-jump overlay shot (avoid offscreen showFullScreen 800x800 clamp)
            win._watch_hdr.setVisible(False)
            win._watch_lay.setContentsMargins(0, 0, 0, 0)
            win._watch_lay.setSpacing(0)
            player.set_fullscreen_state(True)
            win.resize(1260, 830)
            qapp.processEvents()
            fs_sz = player._stage_stack.size()
            fs_canvas = QImage(max(320, fs_sz.width()), max(180, fs_sz.height()), QImage.Format_ARGB32)
            fp = QPainter(fs_canvas)
            fp.setRenderHint(QPainter.Antialiasing, True)
            fgrad = QLinearGradient(0, 0, fs_canvas.width(), fs_canvas.height())
            fgrad.setColorAt(0.0, QColor(t("bg")))
            fgrad.setColorAt(0.5, QColor(t("card2")))
            fgrad.setColorAt(1.0, QColor(t("surface")))
            fp.fillRect(fs_canvas.rect(), fgrad)
            fp.setPen(QColor(t("text")))
            fp.setFont(mono_font(20.0, bold=True))
            fp.drawText(fs_canvas.rect().adjusted(0, -34, 0, -34), Qt.AlignCenter, "星际漫游 · 全屏零跳动半透明浮层")
            fp.setPen(QColor(t("muted")))
            fp.setFont(mono_font(11.5, bold=False))
            fp.drawText(
                fs_canvas.rect().adjusted(0, 16, 0, 16),
                Qt.AlignCenter,
                "浮层叠加于画面上方 · 显隐零跳动 · 2600ms 闲置自动隐藏",
            )
            fp.end()
            player._placeholder.setPixmap(QPixmap.fromImage(fs_canvas))
            player._stage_stack.setCurrentWidget(player._placeholder)
            player._position_fullscreen_overlays()
            qapp.processEvents()
            fs_pix = win.grab()
            assert fs_pix.width() == 1260 and fs_pix.height() == 830
            for d in shot_dirs:
                fs_fp = d / f"D02_fullscreen_{th_name}.png"
                assert fs_pix.save(str(fs_fp), "PNG")
                assert fs_fp.is_file() and fs_fp.stat().st_size > 12_288

            player.set_fullscreen_state(False)
            win._watch_hdr.setVisible(True)
            win._watch_lay.setContentsMargins(10, 8, 10, 8)
            win._watch_lay.setSpacing(10)
            win.resize(1260, 830)
            qapp.processEvents()

        # C. Loading stage screenshot in obsidian & alabaster
        for th_name in STUDIO_THEMES:
            studio_theme.apply(th_name, app=qapp)
            qapp.setPalette(build_studio_palette(th_name, accent_key=studio_theme.accent_key))
            win.apply_theme()
            player.apply_theme()
            player.show_loading_stage("沙丘：第二部", "正在匹配高速播放线路，请稍候…")
            win.set_title("沙丘：第二部")
            win.resize(1260, 830)
            qapp.processEvents()
            ld_pix = win.grab()
            assert ld_pix.width() == 1260 and ld_pix.height() == 830
            for d in shot_dirs:
                ld_fp = d / f"D02_loading_{th_name}.png"
                assert ld_pix.save(str(ld_fp), "PNG")
                assert ld_fp.is_file() and ld_fp.stat().st_size > 8_192
    finally:
        win.shutdown()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)
