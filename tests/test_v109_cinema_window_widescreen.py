"""Offline tests for v1.0.9 standalone CinemaPlayerWindow, widescreen drawer & floating scrub popup.

Strictly 100% offline: all filesystem/env state is isolated under ``tmp_path`` and zero network calls occur.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QPointF, QRect, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QKeyEvent, QMouseEvent
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication, QGraphicsDropShadowEffect

from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.cinema_store import WatchHistoryEntry
from cozone.core.settings import Settings

_FORBIDDEN_CYAN_RE = re.compile(r"#(?:22d3ee|38bdf8|06b6d4)", re.IGNORECASE)
_REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(app: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from cozone.core import settings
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
    for mod_name in (
        "cozone.gui.studio.cinema_player",
        "cozone.gui.studio.cinema_player_window",
        "cozone.gui.studio.page_cinema",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)

    reset_media_focus_for_tests()
    try:
        yield app_root
    finally:
        reset_media_focus_for_tests()


class _FakeMp(QObject):
    """Deterministic in-memory QMediaPlayer double recording exact stop/setSource order."""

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
        self._state = QMediaPlayer.PlaybackState.StoppedState

    def playbackState(self):  # noqa: N802
        return self._state

    def position(self) -> int:
        return self.pos

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self.pos = max(0, int(ms))
        self.call_log.append(f"mp.setPosition:{self.pos}")

    def duration(self) -> int:
        return self.dur

    def play(self) -> None:
        self._state = QMediaPlayer.PlaybackState.PlayingState
        self.call_log.append("mp.play")
        self.playbackStateChanged.emit(self._state)

    def pause(self) -> None:
        self._state = QMediaPlayer.PlaybackState.PausedState
        self.call_log.append("mp.pause")
        self.playbackStateChanged.emit(self._state)

    def stop(self) -> None:
        self.pos = 0
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self.call_log.append("mp.stop")
        self.playbackStateChanged.emit(self._state)

    def setSource(self, qurl) -> None:  # noqa: N802
        self.pos = 0
        self.call_log.append(f"mp.setSource:{qurl.toString()}")

    def setPlaybackRate(self, _rate: float) -> None:  # noqa: N802
        pass

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None


def _sample_item(key: str = "v109-film|2026", title: str = "星际航行") -> CinemaItem:
    eps1 = tuple(
        PlayEpisode(f"第{i:02d}集", f"https://cdn1.example.invalid/ep{i}.m3u8", i - 1)
        for i in range(1, 13)
    )
    eps2 = tuple(
        PlayEpisode(f"第{i:02d}集", f"https://cdn2.example.invalid/ep{i}.m3u8", i - 1)
        for i in range(1, 13)
    )
    rt1 = PlayRoute("主线 · m3u8", "vod_a", "主源", eps1, quality="1080P")
    rt2 = PlayRoute("备线 · m3u8", "vod_b", "备源", eps2, quality="4K")
    return CinemaItem(
        key=key,
        title=title,
        source_id="vod_a",
        source_name="主源",
        vod_id="109",
        year="2026",
        area="中国大陆",
        category="科幻",
        remarks="12集全 · 1080P",
        summary="一部用于验证独立宽屏播放窗口与浮层抽屉的离线测试影片。",
        routes=(rt1, rt2),
    )


def _send_slider_move(slider, x: float, y: float = 10.0) -> None:
    pt = QPointF(float(x), float(y))
    gpos = QPointF(slider.mapToGlobal(pt.toPoint()))
    ev = QMouseEvent(QEvent.MouseMove, pt, gpos, Qt.NoButton, Qt.NoButton, Qt.NoModifier)
    QApplication.sendEvent(slider, ev)


def test_floating_scrub_popup_desktop_and_offscreen_parity(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget, _FloatingScrubPopup
    from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme

    prev_theme = studio_theme.preference or studio_theme.name
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    player = CinemaPlayerWidget(host)
    player.set_prefs_dir(tmp_path)
    mp = _FakeMp(parent=player)
    player._mp = mp
    monkeypatch.setattr(player._proxy, "register_stream", lambda *_a, **_kw: "http://127.0.0.1:49991/stream/s1/index.m3u8")
    monkeypatch.setattr(player, "_refresh_media_info", lambda: None)

    try:
        player.resize(800, 500)
        player.show()
        qapp.processEvents()

        # Verify 4px+ top margin on _ctrl_bar above seek_slider so handle never clips _stage_stack.
        margins = player._ctrl_bar.layout().contentsMargins()
        assert margins.top() >= 4

        popup = player._scrub_bubble_popup
        assert isinstance(popup, _FloatingScrubPopup)
        flags = popup.windowFlags()
        assert bool(flags & Qt.Tool)
        assert bool(flags & Qt.FramelessWindowHint)
        assert bool(flags & Qt.WindowDoesNotAcceptFocus)
        assert bool(flags & Qt.WindowTransparentForInput)
        assert bool(flags & Qt.WindowStaysOnTopHint)
        assert popup.testAttribute(Qt.WA_TranslucentBackground) is True
        assert popup.testAttribute(Qt.WA_ShowWithoutActivating) is True
        assert popup.font().styleHint() == QFont.Monospace
        assert player.findChildren(QGraphicsDropShadowEffect) == []

        item = _sample_item()
        player.play_episode(item, item.routes[0], item.routes[0].episodes[0])
        player._on_dur(3_600_000)
        qapp.processEvents()

        mid_x = player.seek_slider.width() // 2

        # 1. Offscreen mode preserves child _scrub_bubble visibility & keeps popup hidden.
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
        _send_slider_move(player.seek_slider, mid_x)
        qapp.processEvents()
        assert player._scrub_bubble.isVisible() is True
        assert popup.isHidden() is True

        # 2. Desktop mode hides child _scrub_bubble and shows _scrub_bubble_popup at global pos.
        monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
        _send_slider_move(player.seek_slider, mid_x)
        qapp.processEvents()
        assert player._scrub_bubble.isHidden() is True
        assert popup.isVisible() is True
        assert popup.text() == player._scrub_bubble.text()
        assert popup.pos() == player.mapToGlobal(player._scrub_bubble.pos())

        # Deterministic hide on leaveEvent, hideEvent, stop_playback, and shutdown.
        QApplication.sendEvent(player, QEvent(QEvent.Leave))
        assert popup.isHidden() is True

        _send_slider_move(player.seek_slider, mid_x)
        assert popup.isVisible() is True
        player.hide()
        qapp.processEvents()
        assert popup.isHidden() is True
        player.show()
        qapp.processEvents()

        _send_slider_move(player.seek_slider, mid_x)
        assert popup.isVisible() is True
        player.stop_playback()
        assert popup.isHidden() is True
        assert [t for t in player.findChildren(QTimer) if t.isActive()] == []

        # All themes apply crisp elevated styling with zero forbidden cyan.
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            qss = popup.styleSheet()
            assert studio_theme.token("border_strong").lower() in qss.lower()
            assert not _FORBIDDEN_CYAN_RE.search(qss)

        player.play_episode(item, item.routes[0], item.routes[0].episodes[0])
        player._on_dur(3_600_000)
        _send_slider_move(player.seek_slider, mid_x)
        assert popup.isVisible() is True
        player.shutdown()
        assert popup.isHidden() is True
        assert [t for t in player.findChildren(QTimer) if t.isActive()] == []
    finally:
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
        player.shutdown()
        player.close()
        player.deleteLater()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)


def test_proxy_stream_cancelled_before_mp_stop_in_stop_play_and_error(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.core import live_ffmpeg_bridge
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    player = CinemaPlayerWidget(host, live_mode=True)
    call_log: list[str] = []
    mp = _FakeMp(call_log, parent=player)
    player._mp = mp
    seq = [0]

    def _reg(*_a, **_kw) -> str:
        seq[0] += 1
        u = f"http://127.0.0.1:49992/stream/t{seq[0]}/index.m3u8"
        call_log.append(f"register:{u}")
        return u

    monkeypatch.setattr(player._proxy, "register_stream", _reg)
    monkeypatch.setattr(
        player._proxy,
        "register_remux_stream",
        lambda *_a, **_kw: "http://127.0.0.1:49992/remux/rmx1/stream.ts",
    )
    monkeypatch.setattr(player._proxy, "cancel_stream", lambda u="": call_log.append(f"cancel:{u}"))
    monkeypatch.setattr(player, "_refresh_media_info", lambda: None)

    item = _sample_item()
    rt = item.routes[0]
    ep1, ep2 = rt.episodes[0], rt.episodes[1]

    try:
        # 1. play_episode cancels both prev_proxy_url & prev_base_url BEFORE mp.stop / mp.setSource.
        assert player.play_episode(item, rt, ep1) is True
        base_u1 = player._base_live_proxy_url
        ts_u1 = f"{base_u1}?timeshift=30"
        player._cur_proxy_url = ts_u1
        call_log.clear()

        assert player.play_episode(item, rt, ep2) is True
        stop_idx = call_log.index("mp.stop")
        assert call_log.index(f"cancel:{ts_u1}") < stop_idx
        assert call_log.index(f"cancel:{base_u1}") < stop_idx

        # 2. stop_playback cancels both prev_proxy_url & prev_base_url BEFORE mp.stop / mp.setSource.
        base_u2 = player._base_live_proxy_url
        ts_u2 = f"{base_u2}?timeshift=45"
        player._cur_proxy_url = ts_u2
        call_log.clear()

        player.stop_playback()
        stop_idx = call_log.index("mp.stop")
        set_empty_idx = call_log.index("mp.setSource:")
        assert call_log.index(f"cancel:{ts_u2}") < stop_idx < set_empty_idx
        assert call_log.index(f"cancel:{base_u2}") < stop_idx < set_empty_idx

        # 3. _on_error remux fallback cancels both prev_proxy_url & prev_base_url BEFORE mp.stop.
        monkeypatch.setattr(live_ffmpeg_bridge, "resolve_ffmpeg_exe", lambda: "ffmpeg")
        assert player.play_episode(item, rt, ep1) is True
        base_u3 = player._base_live_proxy_url
        ts_u3 = f"{base_u3}?timeshift=15"
        player._cur_proxy_url = ts_u3
        call_log.clear()

        player._on_error(object(), "decode fault")
        stop_idx = call_log.index("mp.stop")
        assert call_log.index(f"cancel:{ts_u3}") < stop_idx
        assert call_log.index(f"cancel:{base_u3}") < stop_idx

        # 4. _on_error terminal live failure cancels both prev_proxy_url & prev_base_url BEFORE mp.stop.
        monkeypatch.setattr(live_ffmpeg_bridge, "resolve_ffmpeg_exe", lambda: "")
        assert player.play_episode(item, rt, ep2) is True
        base_u4 = player._base_live_proxy_url
        ts_u4 = f"{base_u4}?timeshift=60"
        player._cur_proxy_url = ts_u4
        call_log.clear()

        player._on_error(object(), "stream dead")
        stop_idx = call_log.index("mp.stop")
        set_empty_idx = call_log.index("mp.setSource:")
        assert call_log.index(f"cancel:{ts_u4}") < stop_idx < set_empty_idx
        assert call_log.index(f"cancel:{base_u4}") < stop_idx < set_empty_idx
    finally:
        player.shutdown()
        player.close()
        player.deleteLater()
        _flush_qt(qapp)


def test_cinema_always_widescreen_hidden_action_and_drawer_toggle(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget
    from cozone.gui.studio.page_cinema import CinemaHubPage

    standalone = CinemaPlayerWidget(None)
    pg = CinemaHubPage(None)
    try:
        # Standalone CinemaPlayerWidget keeps widescreen_btn visible when hidden_actions is empty.
        assert standalone.widescreen_btn.isHidden() is False

        # Cinema hides widescreen_btn and defaults to always-widescreen with _watch_side hidden.
        assert "widescreen" in pg.player.hidden_actions
        assert pg.player.widescreen_btn.isHidden() is True
        assert pg._widescreen_mode is True
        assert pg._watch_side.isHidden() is True
        assert pg._fs_drawer is pg._watch_side

        # Header drawer toggle button opens & closes the side drawer in widescreen mode.
        assert pg.drawer_toggle_btn.text() == "选集 / 线路"
        assert pg.drawer_toggle_btn.toolTip() == "打开选集与线路面板"
        assert len(pg.drawer_toggle_btn.toolTip()) <= 20

        pg.open_item(_sample_item(), auto_play=False)
        qapp.processEvents()
        assert pg._watch_side.isHidden() is True

        pg.drawer_toggle_btn.click()
        qapp.processEvents()
        assert pg._watch_side.isHidden() is False
        assert pg.drawer_toggle_btn.isChecked() is True

        # Clicking close button inside drawer collapses it cleanly.
        pg._player_win.drawer_close_btn.click()
        qapp.processEvents()
        assert pg._watch_side.isHidden() is True
        assert pg.drawer_toggle_btn.isChecked() is False

        # Esc in windowed mode closes open drawer without closing the window.
        pg.drawer_toggle_btn.click()
        qapp.processEvents()
        assert pg._watch_side.isHidden() is False
        esc_ev = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        QApplication.sendEvent(pg._player_win, esc_ev)
        qapp.processEvents()
        assert pg._watch_side.isHidden() is True
        assert pg._player_win.isVisible() is True

        # Fullscreen toggle keeps fs_btn & fullscreen drawer working.
        pg.player.toggle_fullscreen()
        qapp.processEvents()
        assert pg.player.is_fullscreen is True
        assert pg.player.fs_btn.text() == "退出全屏"
        assert pg._watch_hdr.isHidden() is True
        assert pg._watch_side.isHidden() is True

        pg.player.fullscreen_drawer_requested.emit()
        qapp.processEvents()
        assert pg._watch_side.isHidden() is False

        pg.player.exit_fullscreen()
        qapp.processEvents()
        assert pg.player.is_fullscreen is False
        assert pg.player.fs_btn.text() == "全屏"
        assert pg._watch_hdr.isHidden() is False
        assert pg._watch_side.isHidden() is True
    finally:
        standalone.shutdown()
        standalone.deleteLater()
        pg.shutdown()
        pg.close()
        pg.deleteLater()
        _flush_qt(qapp)


def test_cinema_player_window_standalone_zero_reparent_lifecycle_and_geometry(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import (
        DEFAULT_SIZE,
        MIN_SIZE,
        CinemaPlayerWindow,
        clamp_geometry_to_screen,
    )
    from cozone.gui.studio.page_cinema import CinemaHubPage
    from cozone.gui.studio.widgets import ToastBanner
    from cozone.gui.viewer_media import UI_STATE_FILE

    app_root = tmp_path / "app"
    pg = CinemaHubPage(None)
    stopped: list[bool] = []
    refreshed: list[str] = []
    orig_stop = pg.stop_and_cancel_playback
    orig_continue = pg._refresh_continue_bar
    orig_wl = pg._refresh_watchlist_views
    monkeypatch.setattr(pg, "stop_and_cancel_playback", lambda: (stopped.append(True), orig_stop()))
    monkeypatch.setattr(pg, "_refresh_continue_bar", lambda: (refreshed.append("continue"), orig_continue()))
    monkeypatch.setattr(pg, "_refresh_watchlist_views", lambda: (refreshed.append("watchlist"), orig_wl()))

    try:
        pwin = pg._player_win
        assert isinstance(pwin, CinemaPlayerWindow)
        assert pwin.parentWidget() is None
        assert bool(pwin.windowFlags() & Qt.Window)
        assert pwin.objectName() == "cinemaPlayerWindow"
        assert pwin.minimumSize() == MIN_SIZE == QSize(760, 480)
        assert pwin.size() == DEFAULT_SIZE == QSize(1180, 720)
        assert pwin.testAttribute(Qt.WA_QuitOnClose) is False
        assert pwin.testAttribute(Qt.WA_DeleteOnClose) is False
        assert getattr(pwin, "_og_frame_clock", None) is not None
        assert isinstance(pwin.toast, ToastBanner)
        assert pwin.pin_btn.toolTip() == "窗口置顶"

        # Verify geometry clamping to screen.availableGeometry().
        fake_screen = SimpleNamespace(availableGeometry=lambda: QRect(100, 50, 1280, 720))
        clamped = clamp_geometry_to_screen(QRect(-999, 9999, 2400, 1400), fake_screen)
        assert clamped.left() >= 100 and clamped.top() >= 50
        assert clamped.right() <= 100 + 1280 - 1 and clamped.bottom() <= 50 + 720 - 1
        assert clamped.width() <= 1280 and clamped.height() <= 720

        # Pin button toggles Qt.WindowStaysOnTopHint.
        assert pwin.on_top is False
        pwin.pin_btn.click()
        assert pwin.on_top is True
        pwin.pin_btn.click()
        assert pwin.on_top is False

        # QVideoWidget is created inside CinemaPlayerWindow and NEVER reparented across operations.
        pg.player._ensure_player()
        orig_vw = pg.player._video_widget
        orig_parent = orig_vw.parentWidget() if orig_vw is not None else None
        assert pg.player.window() is pwin

        item = _sample_item()
        pg.open_item(item, auto_play=False)
        qapp.processEvents()
        assert pwin.isVisible() is True
        assert pwin.watch_title_lbl.text() == item.title
        assert pg.watch_title_lbl is pwin.watch_title_lbl
        assert pg.route_combo.count() == 2

        pg.drawer_toggle_btn.click()
        pg.player.toggle_fullscreen()
        pg.player.exit_fullscreen()
        qapp.processEvents()
        if orig_vw is not None:
            assert orig_vw.parentWidget() is orig_parent
            assert orig_vw.window() is pwin

        # Closing CinemaPlayerWindow stops playback, hides without destroying QVideoWidget,
        # persists geometry under cinema_player/geometry, and refreshes continue + watchlist views.
        stopped.clear()
        refreshed.clear()
        pwin.close()
        qapp.processEvents()
        assert pwin.isVisible() is False
        assert len(stopped) >= 1
        assert "continue" in refreshed and "watchlist" in refreshed
        if orig_vw is not None:
            assert pg.player._video_widget is orig_vw
            assert orig_vw.parentWidget() is orig_parent

        ini_path = app_root / UI_STATE_FILE
        assert ini_path.is_file()
        st = QSettings(str(ini_path), QSettings.IniFormat)
        assert st.value("cinema_player/geometry") is not None

        # Re-opening reuses the exact same QVideoWidget without reparenting.
        pg.open_item(item, auto_play=False)
        qapp.processEvents()
        assert pwin.isVisible() is True
        if orig_vw is not None:
            assert pg.player._video_widget is orig_vw
            assert orig_vw.parentWidget() is orig_parent
    finally:
        pg.shutdown()
        pg.close()
        pg.deleteLater()
        _flush_qt(qapp)


def test_cinema_live_desktop_vs_pytest_navigation_and_placeholder(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio import page_cinema as pc_mod
    from cozone.gui.studio.page_cinema import CinemaHubPage

    monkeypatch.setattr(pc_mod, "verify_stream_url", lambda *_a, **_kw: True)
    pg = CinemaHubPage(None)
    pg._init_load_timer.stop()
    played: list[str] = []
    fs_signals: list[bool] = []
    pg.fullscreen_requested.connect(fs_signals.append)
    monkeypatch.setattr(pg.player, "play_episode", lambda _it, _rt, ep, **_kw: played.append(ep.url) or True)
    monkeypatch.setattr(pg, "_hydrate_full_routes_async", lambda _it: None)
    monkeypatch.setattr(pg, "_cross_match_current", lambda **_kw: None)
    monkeypatch.setattr(pg, "_enrich_watch_meta_async", lambda _it: None)

    item = _sample_item()
    try:
        # 1. Under PYTEST_CURRENT_TEST: preserves _current_section == "cinema_watch" with placeholder in sub_stack.
        assert pg._page_watch is pg._page_watch_placeholder
        pg.open_item(item, auto_play=False)
        qapp.processEvents()
        assert pg._current_section == "cinema_watch"
        assert pg.sub_stack.currentWidget() is pg._page_watch_placeholder
        assert pg._watch_placeholder_title_lbl.text() == item.title
        assert pg.pop_player_btn.text() == "弹出播放窗口"
        assert pg.placeholder_back_btn.text() == "返回海报墙"
        assert pg._player_win.isVisible() is True

        # Clicking "返回海报墙" in placeholder navigates back to cinema_discover & stops playback.
        pg.placeholder_back_btn.click()
        qapp.processEvents()
        assert pg._current_section == "cinema_discover"
        assert pg._player_win.isVisible() is False

        # 2. Live desktop (not PYTEST_CURRENT_TEST): open_item & _resume_history_entry keep sub_stack on discover!
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        pg.set_section("cinema_discover")
        played.clear()
        pg.open_item(item, auto_play=True)
        qapp.processEvents()
        assert pg._current_section == "cinema_discover"
        assert pg.sub_stack.currentWidget() is pg._page_discover
        assert pg._player_win.isVisible() is True

        # Browsing to watchlist while standalone player window is open must NOT hide/stop _player_win.
        pg.set_section("cinema_watchlist")
        qapp.processEvents()
        assert pg._current_section == "cinema_watchlist"
        assert pg._player_win.isVisible() is True

        # Fullscreen on desktop fullscreens _player_win without emitting StudioWindow fullscreen_requested.
        fs_signals.clear()
        pg.player.toggle_fullscreen()
        qapp.processEvents()
        assert pg.player.is_fullscreen is True
        assert fs_signals == []
        pg.player.exit_fullscreen()
        qapp.processEvents()

        # _resume_history_entry also opens standalone window without interrupting watchlist section.
        entry = WatchHistoryEntry(
            item_key=item.key,
            title=item.title,
            poster_url="",
            source_id=item.source_id,
            vod_id=item.vod_id,
            detail_url="",
            route_name=item.routes[0].name,
            episode_index=1,
            episode_name="第02集",
            episode_url=item.routes[0].episodes[1].url,
            position_ms=300_000,
            duration_ms=2_700_000,
            updated_at=1_700_000_000.0,
        )
        played.clear()
        pg._resume_history_entry(entry)
        qapp.processEvents()
        assert pg._current_section == "cinema_watchlist"
        assert pg._player_win.isVisible() is True
        assert played == [item.routes[0].episodes[1].url]
    finally:
        pg.shutdown()
        pg.close()
        pg.deleteLater()
        _flush_qt(qapp)


def test_page_cinema_network_fnworkers_abandon_true_and_no_finished_ok() -> None:
    page_src = (_REPO_ROOT / "cozone" / "gui" / "studio" / "page_cinema.py").read_text(encoding="utf-8")
    tree = ast.parse(page_src)
    fn_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "FnWorker"
    ]
    assert len(fn_calls) >= 10
    missing_abandon = [
        call.lineno
        for call in fn_calls
        if not any(
            kw.arg == "abandon" and isinstance(kw.value, ast.Constant) and kw.value.value is True
            for kw in call.keywords
        )
    ]
    assert missing_abandon == [], f"FnWorker calls missing abandon=True at lines: {missing_abandon}"

    for rel in (
        "cozone/gui/studio/cinema_player.py",
        "cozone/gui/studio/cinema_player_window.py",
        "cozone/gui/studio/page_cinema.py",
    ):
        src = (_REPO_ROOT / rel).read_text(encoding="utf-8")
        assert ".finished_ok" not in src, f"Forbidden .finished_ok found in {rel}"
