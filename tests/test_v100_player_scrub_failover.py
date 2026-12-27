"""Offline tests for v1.0.0 player timeline scrub bubble, VOD failover & media actions.

Strictly 100% offline: all filesystem/env state is isolated under ``tmp_path`` and zero network calls occur.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPointF, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QKeyEvent, QMouseEvent
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QLineEdit,
    QPushButton,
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
        "cozone.gui.studio.page_cinema",
        "cozone.gui.studio.javdb_player_host",
        "cozone.gui.studio.javdb_player_window",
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
    """Deterministic in-memory QMediaPlayer double."""

    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    hasVideoChanged = Signal(bool)

    def __init__(self, call_log: list[str] | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.call_log = call_log if call_log is not None else []
        self.pos = 0
        self.dur = 7_200_000
        self.seeks: list[int] = []
        self._has_video = True
        self._state = QMediaPlayer.PlaybackState.StoppedState

    def playbackState(self):  # noqa: N802
        return self._state

    def position(self) -> int:
        return self.pos

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self.pos = max(0, int(ms))
        self.seeks.append(self.pos)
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

    def hasVideo(self) -> bool:  # noqa: N802
        return self._has_video

    def videoSink(self):  # noqa: N802
        return None


def _make_player(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, live: bool = False):
    from cozone.core.settings import Settings
    from cozone.gui.studio import cinema_player as cp_mod
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    player = CinemaPlayerWidget(host, live_mode=live)
    player.set_prefs_dir(tmp_path)
    call_log: list[str] = []
    mp = _FakeMp(call_log, parent=player)
    player._mp = mp
    seq = [0]

    def _register_stream(*_a, **_kw) -> str:
        seq[0] += 1
        url = f"http://127.0.0.1:49998/stream/s{seq[0]}/index.m3u8"
        call_log.append(f"register:{url}")
        return url

    monkeypatch.setattr(player._proxy, "register_stream", _register_stream)
    monkeypatch.setattr(player._proxy, "cancel_stream", lambda u="": call_log.append(f"cancel:{u}"))
    monkeypatch.setattr(player, "_refresh_media_info", lambda: None)

    clock = SimpleNamespace(t=1000.0)
    monkeypatch.setattr(cp_mod.time, "monotonic", lambda: clock.t)

    def advance_pos(pos_ms: int, dt: float = 0.2) -> None:
        clock.t += dt
        mp.pos = int(pos_ms)
        player._on_pos(int(pos_ms))

    return player, mp, call_log, clock, advance_pos


def _send_slider_move(slider, x: float, y: float = 10.0) -> None:
    pt = QPointF(float(x), float(y))
    gpos = QPointF(slider.mapToGlobal(pt.toPoint()))
    ev = QMouseEvent(QEvent.MouseMove, pt, gpos, Qt.NoButton, Qt.NoButton, Qt.NoModifier)
    QApplication.sendEvent(slider, ev)


def test_scrub_hover_timecode_bubble_geometry_clamping_hints_and_themes(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
    from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme

    prev_theme = studio_theme.preference or studio_theme.name
    player, _mp, _log, _clock, _adv = _make_player(qapp, tmp_path, monkeypatch)
    try:
        player.resize(760, 480)
        player.show()
        qapp.processEvents()

        # Slider mouse tracking & _pos_slider alias.
        assert player._pos_slider is player.seek_slider
        assert player.seek_slider.hasMouseTracking() is True

        # Floating scrub pill craft locks: parented to self, click-through, tabular mono, zero shadows.
        bubble = player._scrub_bubble
        assert bubble.parentWidget() is player
        assert bubble.testAttribute(Qt.WA_TransparentForMouseEvents) is True
        assert bubble.testAttribute(Qt.WA_StyledBackground) is True
        assert bubble.font().styleHint() == QFont.Monospace
        assert player.findChildren(QGraphicsDropShadowEffect) == []

        # When duration == 0, preview text is empty and bubble stays hidden on hover.
        assert player.scrub_preview_text_at(120) == ""
        _send_slider_move(player.seek_slider, 120)
        qapp.processEvents()
        assert bubble.isVisible() is False

        # Start a 2-hour VOD stream (7,200,000 ms).
        ep = PlayEpisode(name="第01集", url="https://cdn.example.invalid/ep1.m3u8", index=0)
        route = PlayRoute(name="主线", source_id="s1", source_name="S1", episodes=(ep,))
        item = CinemaItem(key="k1", title="测试片", source_id="s1", source_name="S1", vod_id="1", routes=(route,))
        assert player.play_episode(item, route, ep) is True
        player._on_dur(7_200_000)
        qapp.processEvents()

        sw = player.seek_slider.width()
        assert sw >= 200
        assert player._hover_ms_at_x(0) == 0
        assert player._hover_ms_at_x(sw) == 7_200_000
        mid_ms = player._hover_ms_at_x(sw // 2)
        assert 3_400_000 <= mid_ms <= 3_800_000

        # Find exact X corresponding to ~01:24:08 (5,048,000 ms) and verify tabular HH:MM:SS timecode.
        best_x = min(range(sw + 1), key=lambda x: abs(player._hover_ms_at_x(x) - 5_048_000))
        preview_tc = player.scrub_preview_text_at(best_x)
        assert re.fullmatch(r"01:24:\d{2}", preview_tc), f"Unexpected timecode format: {preview_tc!r}"

        # Hovering at left edge (0), center, and right edge (sw) keeps _scrub_bubble strictly inside player.rect()
        # and directly above the seek slider groove.
        slider_top_in_player = player.seek_slider.mapTo(player, QPointF(0, 0).toPoint()).y()
        for hx in (0, best_x, sw):
            _send_slider_move(player.seek_slider, hx)
            qapp.processEvents()
            assert bubble.isVisible() is True
            assert bubble.text() == player.scrub_preview_text_at(hx)
            assert player.rect().contains(bubble.geometry()), (
                f"Bubble overflowed player bounds at x={hx}: {bubble.geometry()} vs {player.rect()}"
            )
            assert bubble.geometry().bottom() <= slider_top_in_player

        # Skip-intro & skip-outro window hints in scrub_preview_text_at.
        player._skip_intro_sec = 90
        player._skip_outro_sec = 120
        assert player.scrub_preview_text_at(0) == "00:00:00 · 片头"
        assert player.scrub_preview_text_at(sw).endswith(" · 片尾")
        assert "片头" not in player.scrub_preview_text_at(best_x)
        assert "片尾" not in player.scrub_preview_text_at(best_x)

        # Optional chapter hint overrides when chapters are configured.
        player.set_chapters([(0, "序章"), (3_600_000, "第二幕")])
        assert player.scrub_preview_text_at(0) == "00:00:00 · 序章"
        assert player.scrub_preview_text_at(best_x).endswith(" · 第二幕")
        player.set_chapters(None)

        # Verify all 4 themes apply clean elevated surface + hairline border with zero forbidden cyan.
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            qss = bubble.styleSheet()
            assert studio_theme.token("surface3").lower() in qss.lower()
            assert studio_theme.token("border_strong").lower() in qss.lower()
            assert not _FORBIDDEN_CYAN_RE.search(qss)
            assert player.findChildren(QGraphicsDropShadowEffect) == []
    finally:
        player.shutdown()
        player.close()
        player.deleteLater()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)


def test_scrub_bubble_hides_immediately_with_zero_active_timers(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute

    player, _mp, _log, _clock, _adv = _make_player(qapp, tmp_path, monkeypatch)
    try:
        player.resize(720, 460)
        player.show()
        ep = PlayEpisode(name="第01集", url="https://cdn.example.invalid/ep1.m3u8", index=0)
        route = PlayRoute(name="主线", source_id="s1", source_name="S1", episodes=(ep,))
        item = CinemaItem(key="k1", title="测试片", source_id="s1", source_name="S1", vod_id="1", routes=(route,))
        player.play_episode(item, route, ep)
        player._on_dur(1_800_000)
        qapp.processEvents()

        bubble = player._scrub_bubble
        mid_x = player.seek_slider.width() // 2

        # 1. Hover -> visible; slider leaveEvent -> immediately hidden.
        _send_slider_move(player.seek_slider, mid_x)
        assert bubble.isVisible() is True
        QApplication.sendEvent(player.seek_slider, QEvent(QEvent.Leave))
        assert bubble.isVisible() is False

        # 2. Hover -> visible; player leaveEvent -> immediately hidden.
        _send_slider_move(player.seek_slider, mid_x)
        assert bubble.isVisible() is True
        QApplication.sendEvent(player, QEvent(QEvent.Leave))
        assert bubble.isVisible() is False

        # 3. Hover -> visible; hideEvent -> immediately hidden.
        _send_slider_move(player.seek_slider, mid_x)
        assert bubble.isVisible() is True
        player.hide()
        qapp.processEvents()
        assert bubble.isHidden() is True
        player.show()
        qapp.processEvents()

        # 4. Live mode hides scrub bubble and suppresses preview text.
        _send_slider_move(player.seek_slider, mid_x)
        assert bubble.isVisible() is True
        player.set_live_mode(True)
        assert bubble.isHidden() is True
        assert player.scrub_preview_text_at(mid_x) == ""
        player.set_live_mode(False)
        player.play_episode(item, route, ep)
        player._on_dur(1_800_000)

        # 5. stop_playback() hides bubble immediately and leaves 0 active QTimers (even after OSD & vol change).
        _send_slider_move(player.seek_slider, mid_x)
        player.show_osd("测试提示")
        player.vol_slider.setValue(70)
        assert bubble.isVisible() is True
        player.stop_playback()
        assert bubble.isHidden() is True
        assert [t for t in player.findChildren(QTimer) if t.isActive()] == []

        # 6. shutdown() hides bubble immediately and leaves 0 active QTimers.
        player.play_episode(item, route, ep)
        player._on_dur(1_800_000)
        _send_slider_move(player.seek_slider, mid_x)
        assert bubble.isVisible() is True
        player.shutdown()
        assert bubble.isHidden() is True
        assert [t for t in player.findChildren(QTimer) if t.isActive()] == []
    finally:
        player.shutdown()
        player.close()
        player.deleteLater()
        _flush_qt(qapp)


def test_vod_last_valid_pos_ignores_zero_resets_and_reconnects_or_remuxes_seamlessly(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.core import live_ffmpeg_bridge
    from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute

    player, mp, call_log, _clock, advance_pos = _make_player(qapp, tmp_path, monkeypatch)
    remux_urls: list[str] = []
    monkeypatch.setattr(live_ffmpeg_bridge, "resolve_ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(
        player._proxy,
        "register_remux_stream",
        lambda url, **_kw: (
            remux_urls.append(url),
            "http://127.0.0.1:49998/remux/tok_remux/stream.ts",
        )[1],
    )

    try:
        ep = PlayEpisode(name="第01集", url="https://cdn.example.invalid/vod1.m3u8", index=0)
        route = PlayRoute(name="线路A", source_id="s1", source_name="S1", episodes=(ep,))
        item = CinemaItem(key="vod-1", title="测试电影", source_id="s1", source_name="S1", vod_id="v1", routes=(route,))

        assert player.play_episode(item, route, ep) is True
        player._on_dur(7_200_000)
        advance_pos(120_000)
        advance_pos(5_048_000)  # 01:24:08
        assert player.last_valid_position_ms() == 5_048_000

        # Simulate QMediaPlayer zero-position resets on error / source clear -> _last_valid_pos_ms MUST stay intact!
        mp.pos = 0
        player._on_pos(0)
        player._on_pos(0)
        assert player._last_valid_pos_ms == 5_048_000
        assert player.last_valid_position_ms() == 5_048_000

        # Tier 1: Mid-playback QMediaPlayer.Error triggers internal same-line retry preserving 5,048,000 ms!
        mp.seeks.clear()
        player._on_error(object(), "network connection reset")
        assert player._mid_retries == 1
        assert player._pending_seek_ms == 5_048_000
        assert player._last_valid_pos_ms == 5_048_000

        # Even if FFmpeg emits an initial 40ms frame before seek lands, _last_valid_pos_ms stays 5,048,000 ms
        # and auto-seek jumps straight back to 5,048,000 ms!
        player._on_dur(7_200_000)
        advance_pos(40, dt=0.1)
        assert mp.seeks == [5_048_000]
        assert player._last_valid_pos_ms == 5_048_000

        # Now simulate a second error before/after landing -> Tier 2 FFmpeg remux fallback preserves 5,048,000 ms!
        mp.pos = 0
        player._on_pos(0)
        prev_stream = player._cur_proxy_url
        call_log.clear()
        mp.seeks.clear()

        player._on_error(object(), "codec packet fault")
        assert player._remux_retried is True
        assert remux_urls == [ep.url]
        assert player._pending_seek_ms == 5_048_000
        assert call_log.index(f"cancel:{prev_stream}") < call_log.index("mp.stop")

        player._on_dur(7_200_000)
        advance_pos(50, dt=0.1)
        assert mp.seeks == [5_048_000]
    finally:
        player.shutdown()
        player.close()
        player.deleteLater()
        _flush_qt(qapp)


def test_vod_stall_load_timeout_and_backup_route_failover_preserve_timestamp(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.core import live_ffmpeg_bridge
    from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute

    monkeypatch.setattr(live_ffmpeg_bridge, "resolve_ffmpeg_exe", lambda: "")
    player, mp, _log, clock, advance_pos = _make_player(qapp, tmp_path, monkeypatch)
    failover_events: list[tuple[str, int]] = []
    failed_msgs: list[str] = []
    player.route_failover_requested.connect(lambda msg, ms: failover_events.append((msg, ms)))
    player.playback_failed.connect(failed_msgs.append)

    try:
        ep_r1 = PlayEpisode(name="第01集", url="https://cdn1.example.invalid/ep1.m3u8", index=0)
        ep2_r1 = PlayEpisode(name="第02集", url="https://cdn1.example.invalid/ep2.m3u8", index=1)
        ep_r2 = PlayEpisode(name="第01集", url="https://cdn2.example.invalid/ep1.m3u8", index=0)
        ep2_r2 = PlayEpisode(name="第02集", url="https://cdn2.example.invalid/ep2.m3u8", index=1)
        route1 = PlayRoute(name="主线", source_id="s1", source_name="S1", episodes=(ep_r1, ep2_r1))
        route2 = PlayRoute(name="备线", source_id="s2", source_name="S2", episodes=(ep_r2, ep2_r2))
        item = CinemaItem(
            key="series-1",
            title="测试剧集",
            source_id="s1",
            source_name="S1",
            vod_id="sv1",
            routes=(route1, route2),
        )

        # Play Route 1 up to 84,500 ms, then stall with mp.pos reset to 0.
        assert player.play_episode(item, route1, ep_r1) is True
        player._on_dur(2_700_000)
        advance_pos(84_500, dt=1.0)
        assert player._last_valid_pos_ms == 84_500

        mp.pos = 0
        player._on_pos(0)
        player._stall_since = clock.t - 20.0
        player._check_mid_playback_stall()
        assert player._mid_retries == 1
        assert player._pending_seek_ms == 84_500

        # Retry on Route 1 hits load-watchdog timeout (mp._has_video = False, pos = 0) -> emits route_failover_requested!
        mp._has_video = False
        mp.pos = 0
        player._on_load_timeout()
        assert len(failover_events) == 1
        assert failover_events[0][1] == 84_500
        assert len(failed_msgs) == 1
        # current_position_ms() during failover also reports 84,500 so callers reading current_position_ms() keep progress!
        assert player.current_position_ms() == 84_500

        # Switching to Backup Route 2 (even if caller passes default resume_ms=0!) preserves 84,500 ms!
        mp._has_video = True
        mp.seeks.clear()
        assert player.play_episode(item, route2, ep_r2) is True
        assert player._pending_seek_ms == 84_500
        player._on_dur(2_700_000)
        advance_pos(40, dt=0.1)
        assert mp.seeks == [84_500]
        advance_pos(85_000, dt=0.6)
        assert player._pending_seek_ms == 0

        # Switching to a DIFFERENT episode (Episode 2) starts cleanly at 00:00 without Episode 1's timestamp.
        mp.seeks.clear()
        assert player.play_episode(item, route2, ep2_r2, resume_ms=0) is True
        assert player._pending_seek_ms == 0
        assert player._last_valid_pos_ms == 0
        player._on_dur(2_700_000)
        advance_pos(40, dt=0.1)
        assert mp.seeks == []

        # Live mode NEVER tracks VOD resume position or auto-seeks on reconnect.
        live_player, live_mp, _llog, lclock, _ladv = _make_player(qapp, tmp_path, monkeypatch, live=True)
        try:
            live_ep = PlayEpisode(name="直播", url="https://93.184.216.34/live.m3u8", index=0)
            live_route = PlayRoute(name="直播源", source_id="live", source_name="Live", episodes=(live_ep,))
            live_item = CinemaItem(key="live-1", title="新闻台", source_id="live", source_name="Live", routes=(live_route,))
            assert live_player.play_episode(live_item, live_route, live_ep) is True
            live_player._playback_started = True
            live_player._playback_started_at = lclock.t - 10.0
            live_mp.pos = 45_000
            live_player._on_pos(45_000)
            assert live_player.last_valid_position_ms() == 0
            live_player._stall_since = lclock.t - 25.0
            live_player._check_mid_playback_stall()
            assert live_player._pending_seek_ms == 0
            assert live_mp.seeks == []
        finally:
            live_player.shutdown()
            live_player.close()
            live_player.deleteLater()
    finally:
        player.shutdown()
        player.close()
        player.deleteLater()
        _flush_qt(qapp)


def test_media_actions_hook_across_standalone_live_portal_and_missing_attr_fallback(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
    from cozone.gui.studio import media_focus as mf

    ep = PlayEpisode(name="第01集", url="https://cdn.example.invalid/ep1.m3u8", index=0)
    route = PlayRoute(name="主线", source_id="s1", source_name="S1", episodes=(ep,))
    item = CinemaItem(key="m1", title="媒体键测试", source_id="s1", source_name="S1", vod_id="1", routes=(route,))

    # 1. Standalone VOD ("cinema") context: registers toggle_play, next, previous, toggle_mute, stop.
    vod_player, vod_mp, _vlog, _vclock, _vadv = _make_player(qapp, tmp_path, monkeypatch, live=False)
    vod_events: list[str] = []
    vod_player.next_episode_requested.connect(lambda: vod_events.append("next_ep"))
    vod_player.prev_episode_requested.connect(lambda: vod_events.append("prev_ep"))

    # 2. Live ("live") context: registers live channel actions and survives subsequent claim_media_focus("live", ...).
    live_player, live_mp, _llog, _lclock, _ladv = _make_player(qapp, tmp_path, monkeypatch, live=True)
    live_events: list[str] = []
    live_player.next_channel_requested.connect(lambda: live_events.append("next_ch"))
    live_player.previous_channel_requested.connect(lambda: live_events.append("prev_ch"))

    # 3. Standalone portal ("portal") context (_standalone = True).
    portal_player, portal_mp, _plog, _pclock, _padv = _make_player(qapp, tmp_path, monkeypatch, live=False)
    portal_player._standalone = True
    portal_events: list[str] = []
    portal_player.next_episode_requested.connect(lambda: portal_events.append("portal_next"))
    portal_player.prev_episode_requested.connect(lambda: portal_events.append("portal_prev"))

    try:
        assert vod_player.play_episode(item, route, ep) is True
        assert mf.active_media_owner() == "cinema"
        assert vod_mp.playbackState() == QMediaPlayer.PlaybackState.PlayingState

        assert mf.dispatch_media_action("toggle_play") is True
        assert vod_mp.playbackState() == QMediaPlayer.PlaybackState.PausedState
        assert mf.dispatch_media_action("toggle_play") is True
        assert vod_mp.playbackState() == QMediaPlayer.PlaybackState.PlayingState

        assert mf.dispatch_media_action("next") is True
        assert mf.dispatch_media_action("previous") is True
        assert vod_events == ["next_ep", "prev_ep"]

        assert vod_player.mute_btn.isChecked() is False
        assert mf.dispatch_media_action("toggle_mute") is True
        assert vod_player.mute_btn.isChecked() is True
        assert mf.dispatch_media_action("toggle_mute") is True
        assert vod_player.mute_btn.isChecked() is False

        assert mf.dispatch_media_action("stop") is True
        assert vod_mp.playbackState() == QMediaPlayer.PlaybackState.StoppedState
        assert mf.active_media_owner() is None

        # Live context + subsequent host claim_media_focus("live", pause_cb) preserves registered live actions.
        assert live_player.play_episode(item, route, ep) is True
        mf.claim_media_focus("live", live_player.pause_if_playing)
        assert mf.active_media_owner() == "live"
        assert mf.dispatch_media_action("next") is True
        assert mf.dispatch_media_action("previous") is True
        assert live_events == ["next_ch", "prev_ch"]
        assert mf.dispatch_media_action("toggle_mute") is True
        assert live_player.mute_btn.isChecked() is True
        assert mf.dispatch_media_action("toggle_play") is True
        assert live_mp.playbackState() == QMediaPlayer.PlaybackState.PausedState
        assert mf.dispatch_media_action("stop") is True
        assert live_mp.playbackState() == QMediaPlayer.PlaybackState.StoppedState

        # Portal standalone context claims "portal" and routes all 5 actions.
        assert portal_player.play_episode(item, route, ep) is True
        assert mf.active_media_owner() == "portal"
        assert mf.dispatch_media_action("next") is True
        assert mf.dispatch_media_action("previous") is True
        assert portal_events == ["portal_next", "portal_prev"]
        assert mf.dispatch_media_action("toggle_mute") is True
        assert portal_player.mute_btn.isChecked() is True
        assert mf.dispatch_media_action("stop") is True
        assert portal_mp.playbackState() == QMediaPlayer.PlaybackState.StoppedState

        # Direct hardware media QKeyEvent handling on CinemaPlayerWidget.
        assert vod_player.play_episode(item, route, ep) is True
        vod_events.clear()
        QApplication.sendEvent(
            vod_player, QKeyEvent(QEvent.KeyPress, Qt.Key_MediaNext, Qt.NoModifier)
        )
        QApplication.sendEvent(
            vod_player, QKeyEvent(QEvent.KeyPress, Qt.Key_MediaPrevious, Qt.NoModifier)
        )
        QApplication.sendEvent(
            vod_player, QKeyEvent(QEvent.KeyPress, Qt.Key_MediaTogglePlayPause, Qt.NoModifier)
        )
        assert vod_events == ["next_ep", "prev_ep"]
        assert vod_mp.playbackState() == QMediaPlayer.PlaybackState.PausedState

        # Safe getattr guard when register_media_actions is absent on media_focus module.
        monkeypatch.delattr(mf, "register_media_actions", raising=False)
        assert vod_player.play_episode(item, route, ep) is True
        assert vod_player.claim_player_media_focus("cinema") == "cinema"
    finally:
        for p in (vod_player, live_player, portal_player):
            p.shutdown()
            p.close()
            p.deleteLater()
        _flush_qt(qapp)


def test_existing_player_locks_and_light_theme_contrast_preserved(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.theme import studio_theme
    from cozone.gui.studio.widgets import StudioDialogHeader

    prev_theme = studio_theme.preference or studio_theme.name
    outer = QFrame()
    outer.setStyleSheet("QFrame { background: #000000; border: none; }")
    outer_lay = QVBoxLayout(outer)
    outer_lay.setContentsMargins(0, 0, 0, 0)
    player, _mp, call_log, _clock, _adv = _make_player(qapp, tmp_path, monkeypatch)
    outer_lay.addWidget(player)
    try:
        assert player.top_back_btn.objectName() == "cinemaTopBackBtn"
        assert player.rate_btn.toolTip() == "倍速（C 切换，长按三倍速）"
        for btn in player.findChildren(QPushButton):
            tip = re.sub(r"\s+", "", btn.toolTip() or "")
            assert len(tip) <= 20, f"Tooltip > 20 chars on {btn.objectName() or btn.text()}: {tip!r}"

        # Light-mode #cinemaCtrlBar contrast lock in fullscreen (v1.4.0 translucent Soft Sand overlay).
        for light_theme, expected_bg in (("alabaster", "#e4e1db"), ("paper", "#e4e1db")):
            studio_theme.apply(light_theme, app=qapp)
            player.set_fullscreen_state(True)
            outer.resize(880, 520)
            outer.show()
            qapp.processEvents()
            img = player._ctrl_bar.grab().toImage()
            c = img.pixelColor(1, 1)
            luma = 0.2126 * c.red() + 0.7152 * c.green() + 0.0722 * c.blue()
            assert luma >= 200.0 and abs(c.red() - 0xE4) <= 16 and abs(c.green() - 0xE1) <= 16, (
                f"{light_theme} fullscreen _ctrl_bar bg={c.name()} != ~{expected_bg}"
            )

        player.set_fullscreen_state(False)

        # _open_subtitle_dialog contract lock.
        dlg_errors: list[str] = []

        def _check_sub_dlg() -> None:
            dlg = QApplication.activeModalWidget()
            if not isinstance(dlg, QDialog):
                QTimer.singleShot(15, _check_sub_dlg)
                return
            try:
                assert dlg.property("studioModal") is True
                assert dlg.findChild(StudioDialogHeader) is not None
                q_edit = dlg.findChild(QLineEdit)
                assert q_edit is not None and q_edit.placeholderText() == ""
            except Exception as exc:  # noqa: BLE001
                dlg_errors.append(str(exc))
            finally:
                dlg.reject()

        QTimer.singleShot(20, _check_sub_dlg)
        player._open_subtitle_dialog()
        assert dlg_errors == []
        assert call_log == []
    finally:
        player.shutdown()
        outer.close()
        outer.deleteLater()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)


def test_host_focus_manager_preserved_across_retries_and_other_owner_media_keys(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
    from cozone.gui.studio import media_focus as mf

    ep = PlayEpisode(name="第01集", url="https://cdn.example.invalid/ep1.m3u8", index=0)
    route = PlayRoute(name="主线", source_id="s1", source_name="S1", episodes=(ep,))
    item = CinemaItem(key="hm1", title="宿主焦点测试", source_id="s1", source_name="S1", vod_id="1", routes=(route,))

    class _FakeCinemaHost(QFrame):
        def _claim_cinema_focus(self) -> None:
            pass

    class _FakePortalHost(QFrame):
        def __init__(self) -> None:
            super().__init__()
            self.setObjectName("dbPlayerWindow")

        def _claim_portal_media_focus(self) -> None:
            pass

    cinema_wrap = _FakeCinemaHost()
    cinema_lay = QVBoxLayout(cinema_wrap)
    c_player, c_mp, _clog, _cclock, c_adv = _make_player(qapp, tmp_path, monkeypatch, live=False)
    cinema_lay.addWidget(c_player)

    portal_wrap = _FakePortalHost()
    portal_lay = QVBoxLayout(portal_wrap)
    p_player, p_mp, _plog, _pclock, _padv = _make_player(qapp, tmp_path, monkeypatch, live=False)
    p_player._standalone = True
    portal_lay.addWidget(p_player)

    try:
        # 1. Outer "cinema" host focus manager callbacks are NEVER overwritten by play_episode or _is_retry=True.
        assert c_player._has_host_focus_manager() is True
        host_calls: list[str] = []
        mf.claim_media_focus(
            "cinema",
            c_player.pause_if_playing,
            actions={
                "toggle_play": lambda: host_calls.append("host_toggle"),
                "next": lambda: host_calls.append("host_next"),
                "previous": lambda: host_calls.append("host_prev"),
                "stop": lambda: (host_calls.append("host_stop_and_back"), mf.release_media_focus("cinema")),
            },
        )
        assert c_player.play_episode(item, route, ep) is True
        c_player._on_dur(3_600_000)
        c_adv(90_000, dt=1.0)
        # Trigger internal same-line retry (_is_retry=True) on mid-playback error -> outer host actions stay intact!
        c_player._on_error(object(), "transient network error")
        assert c_player._mid_retries == 1
        assert mf.dispatch_media_action("next") is True
        assert mf.dispatch_media_action("stop") is True
        assert host_calls == ["host_next", "host_stop_and_back"]
        assert mf.active_media_owner() is None

        # 2. Outer "portal" host focus manager callbacks stay intact across play_episode & line switches.
        assert p_player._has_host_focus_manager() is True
        portal_host_calls: list[str] = []
        mf.claim_media_focus(
            "portal",
            p_player.pause_if_playing,
            actions={
                "next": lambda: portal_host_calls.append("portal_queue_next"),
                "stop": lambda: (
                    portal_host_calls.append("portal_stop_and_close"),
                    p_player.stop_playback(),
                    mf.release_media_focus("portal"),
                ),
            },
        )
        assert p_player.play_episode(item, route, ep) is True
        assert p_player.play_episode(item, route, ep, _is_retry=True) is True
        assert mf.dispatch_media_action("next") is True
        assert mf.dispatch_media_action("stop") is True
        assert portal_host_calls == ["portal_queue_next", "portal_stop_and_close"]
        assert mf.active_media_owner() is None

        # 3. When ANOTHER owner ("music") holds media_focus, Key_Media* on a paused CinemaPlayerWidget
        #    delegates to "music" without resuming local CinemaPlayerWidget or stealing focus!
        c_player.pause_if_playing()
        p_player.pause_if_playing()
        assert c_mp.playbackState() != QMediaPlayer.PlaybackState.PlayingState
        assert p_mp.playbackState() != QMediaPlayer.PlaybackState.PlayingState
        music_calls: list[str] = []
        mf.claim_media_focus(
            "music",
            lambda: music_calls.append("music_pause"),
            actions={
                "toggle_play": lambda: music_calls.append("music_toggle"),
                "next": lambda: music_calls.append("music_next"),
                "previous": lambda: music_calls.append("music_prev"),
                "toggle_mute": lambda: music_calls.append("music_mute"),
                "stop": lambda: music_calls.append("music_stop"),
            },
        )
        for key in (
            Qt.Key_MediaTogglePlayPause,
            Qt.Key_MediaNext,
            Qt.Key_MediaPrevious,
            Qt.Key_VolumeMute,
            Qt.Key_MediaStop,
        ):
            QApplication.sendEvent(c_player, QKeyEvent(QEvent.KeyPress, key, Qt.NoModifier))
        QApplication.sendEvent(p_player, QKeyEvent(QEvent.KeyPress, Qt.Key_MediaTogglePlayPause, Qt.NoModifier))
        assert music_calls == [
            "music_toggle",
            "music_next",
            "music_prev",
            "music_mute",
            "music_stop",
            "music_toggle",
        ]
        assert mf.active_media_owner() == "music"
        assert c_mp.playbackState() != QMediaPlayer.PlaybackState.PlayingState
        assert p_mp.playbackState() != QMediaPlayer.PlaybackState.PlayingState
    finally:
        c_player.shutdown()
        p_player.shutdown()
        cinema_wrap.close()
        cinema_wrap.deleteLater()
        portal_wrap.close()
        portal_wrap.deleteLater()
        _flush_qt(qapp)


def test_play_btn_icon_contrast_across_all_four_themes_including_midnight(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.theme import DARK_THEMES, STUDIO_THEMES, resolve_studio_theme, studio_theme, wcag_contrast_ratio

    prev_theme = studio_theme.preference or studio_theme.name
    player, _mp, _log, _clock, _adv = _make_player(qapp, tmp_path, monkeypatch)
    try:
        player.resize(720, 440)
        player.show()
        for theme_name in (*STUDIO_THEMES, "midnight", "paper"):
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            resolved = resolve_studio_theme(theme_name)
            assert studio_theme.name == resolved
            icon_img = player.play_btn.icon().pixmap(14, 14).toImage()
            ink_colors = [
                c
                for y in range(icon_img.height())
                for x in range(icon_img.width())
                for c in (icon_img.pixelColor(x, y),)
                if c.alpha() >= 160
            ]
            ink_lumas = [
                0.2126 * c.red() + 0.7152 * c.green() + 0.0722 * c.blue()
                for c in ink_colors
            ]
            assert ink_lumas, f"No visible play_btn icon ink pixels in theme={theme_name}"
            if resolved in DARK_THEMES:
                assert min(ink_lumas) < 35.0, (
                    f"Dark theme {theme_name} play_btn icon must be dark (#09090b) on white button, got {min(ink_lumas)}"
                )
                assert max(wcag_contrast_ratio(c, "#ffffff") for c in ink_colors) >= 4.5
            else:
                # Soft Sand alabaster paints light surface (#ebe8e2, luma ~232) ink on accent (#4e5258) button
                pri_bg_hex = studio_theme.token("accent")
                assert max(ink_lumas) > 220.0, (
                    f"Light theme {theme_name} play_btn icon must be bright (#ebe8e2/#f3f1ed) on primary button, got {max(ink_lumas)}"
                )
                assert max(wcag_contrast_ratio(c, pri_bg_hex) for c in ink_colors) >= 4.5

            btn_img = player.play_btn.grab().toImage()
            btn_pixels = [
                btn_img.pixelColor(x, y)
                for y in range(btn_img.height())
                for x in range(btn_img.width())
            ]
            all_lumas = [
                0.2126 * c.red() + 0.7152 * c.green() + 0.0722 * c.blue()
                for c in btn_pixels
            ]
            assert max(all_lumas) - min(all_lumas) >= 140.0, (
                f"Low contrast on rendered play_btn in {theme_name}: luma span={max(all_lumas) - min(all_lumas)}"
            )
            lightest_px = btn_pixels[all_lumas.index(max(all_lumas))]
            darkest_px = btn_pixels[all_lumas.index(min(all_lumas))]
            assert wcag_contrast_ratio(lightest_px, darkest_px) >= 4.5, (
                f"Rendered play_btn WCAG contrast < 4.5 in {theme_name}: "
                f"{lightest_px.name()} vs {darkest_px.name()}"
            )
    finally:
        player.shutdown()
        player.close()
        player.deleteLater()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)

