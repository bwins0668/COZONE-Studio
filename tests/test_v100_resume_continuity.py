"""COZONE v1.0.0 offline unit tests for Cinema & Music hardware media keys and session resume continuity.

Covers:
1. Cinema media_focus transport action registration & dispatch (toggle_play, play, pause, next, previous, toggle_mute, stop).
2. Cinema cross-route & cross-source auto-failover preserving last watched position (resume_ms) even when QMediaPlayer resets position() to 0 on mid-stream error.
3. Music media_focus transport actions & Qt hardware media keys (Key_MediaPlay, Key_MediaPause, Key_MediaTogglePlayPause, Key_MediaNext, Key_MediaPrevious, Key_VolumeMute, Key_MediaStop).
4. MusicHubPage redacted last-session queue persistence (app_dir() / "music_last_session.json") and cold-boot restoration without auto-play, ready for instant resume.

Strictly 100% offline: zero public network requests, all state isolated under tmp_path.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QRect, Qt, Signal
from PySide6.QtGui import QImage, QPainter
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem

from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.free_music_hub import FreeMusicTrack, ResolvedStream
from cozone.core.settings import Settings
from cozone.gui.studio import media_focus
from cozone.gui.studio.media_focus import (
    active_media_owner,
    dispatch_media_action,
    reset_media_focus_for_tests,
)
from cozone.gui.studio.page_cinema import CinemaHubPage
from cozone.gui.studio.page_music import MusicHubPage


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(app: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def _wait_until(app: QApplication, predicate, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _flush_qt(app, rounds=2)
        if predicate():
            return True
        time.sleep(0.01)
    _flush_qt(app, rounds=2)
    return bool(predicate())


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from cozone.core import settings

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
        "cozone.gui.studio.page_cinema",
        "cozone.gui.studio.page_music",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)

    reset_media_focus_for_tests()
    try:
        yield app_root
    finally:
        reset_media_focus_for_tests()


class _FakeCinemaMp(QObject):
    """Offline QMediaPlayer stub for CinemaPlayerWidget."""

    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    hasVideoChanged = Signal(bool)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pos = 0
        self.dur = 2_400_000
        self.play_calls = 0
        self.pause_calls = 0
        self.stop_calls = 0
        self._state = QMediaPlayer.PlaybackState.StoppedState

    def playbackState(self):  # noqa: N802
        return self._state

    def position(self) -> int:
        return self.pos

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self.pos = max(0, int(ms))
        self.positionChanged.emit(self.pos)

    def duration(self) -> int:
        return self.dur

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

    def setSource(self, _url) -> None:  # noqa: N802
        pass

    def setPlaybackRate(self, _rate: float) -> None:  # noqa: N802
        pass

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None


class _FakeMusicAudioOutput(QObject):
    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._volume = 0.8
        self._muted = False

    def volume(self) -> float:
        return self._volume

    def setVolume(self, vol: float) -> None:  # noqa: N802
        self._volume = float(vol)

    def isMuted(self) -> bool:  # noqa: N802
        return self._muted

    def setMuted(self, muted: bool) -> None:  # noqa: N802
        self._muted = bool(muted)


class _FakeMusicPlayer(QObject):
    """Offline QMediaPlayer stub for MusicHubPage."""

    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    errorOccurred = Signal(object, str)

    PlayingState = QMediaPlayer.PlaybackState.PlayingState
    PausedState = QMediaPlayer.PlaybackState.PausedState
    StoppedState = QMediaPlayer.PlaybackState.StoppedState
    MediaStatus = QMediaPlayer.MediaStatus

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._audio_out: _FakeMusicAudioOutput | None = None
        self._source = ""
        self._pos = 0
        self._dur = 240_000
        self._state = self.StoppedState

    def setAudioOutput(self, out: _FakeMusicAudioOutput) -> None:  # noqa: N802
        self._audio_out = out

    def setSource(self, qurl) -> None:  # noqa: N802
        self._source = qurl.toString() if hasattr(qurl, "toString") else str(qurl or "")

    def playbackState(self):  # noqa: N802
        return self._state

    def position(self) -> int:
        return self._pos

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self._pos = max(0, int(ms))
        self.positionChanged.emit(self._pos)

    def duration(self) -> int:
        return self._dur

    def play(self) -> None:
        self._state = self.PlayingState
        self.playbackStateChanged.emit(self._state)

    def pause(self) -> None:
        self._state = self.PausedState
        self.playbackStateChanged.emit(self._state)

    def stop(self) -> None:
        self._pos = 0
        self._state = self.StoppedState
        self.playbackStateChanged.emit(self._state)


def _install_fake_cinema_playback(
    cinema: CinemaHubPage, monkeypatch: pytest.MonkeyPatch
) -> tuple[_FakeCinemaMp, list[dict[str, Any]]]:
    fake_mp = _FakeCinemaMp(cinema.player)
    cinema.player._mp = fake_mp
    calls: list[dict[str, Any]] = []

    def _fake_play_episode(item, route, ep, *, resume_ms: int = 0, headers=None, **_kw) -> bool:
        cinema.player._cur_item = item
        cinema.player._cur_route = route
        cinema.player._cur_episode = ep
        cinema.player._user_paused_or_stopped = False
        cinema.player._dur_ms = fake_mp.dur
        cinema.player._pending_seek_ms = max(0, int(resume_ms or 0))
        fake_mp.pos = max(0, int(resume_ms or 0))
        fake_mp.play()
        calls.append(
            {
                "route_name": route.name,
                "ep_name": ep.name,
                "ep_index": ep.index,
                "url": ep.url,
                "resume_ms": int(resume_ms or 0),
                "headers": headers,
            }
        )
        return True

    monkeypatch.setattr(cinema.player, "play_episode", _fake_play_episode)
    return fake_mp, calls


def _sample_music_tracks() -> list[FreeMusicTrack]:
    return [
        FreeMusicTrack(
            track_id="qq:song_alpha",
            source="qq",
            rid="song_alpha",
            title="晨雾海岸",
            artist="林间乐团",
            album="北纬四十度",
            duration_s=215,
            cover_url="https://img.example.invalid/cover_a.jpg?size=300&token=COVER_SECRET_1",
            source_label="QQ音乐",
            quality_hint="FLAC",
        ),
        FreeMusicTrack(
            track_id="wy:song_beta",
            source="wy",
            rid="song_beta",
            title="夜航星轨",
            artist="白噪音计划",
            album="深空回响",
            duration_s=268,
            cover_url="https://img.example.invalid/cover_b.jpg?vkey=SECRET_VKEY_2&w=500",
            source_label="网易云",
            quality_hint="FLAC",
        ),
        FreeMusicTrack(
            track_id="kw:song_gamma",
            source="kw",
            rid="song_gamma",
            title="雨后站台",
            artist="城市速写",
            album="慢行线",
            duration_s=194,
            cover_url="https://user:pass@img.example.invalid/private.jpg",
            source_label="酷我",
            quality_hint="FLAC",
        ),
    ]


# ==============================================================================
# 1. Cinema Media Focus Transport Actions & Hardware Keys
# ==============================================================================


def test_cinema_media_focus_transport_actions_and_keys(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cozone.gui.studio.page_cinema as page_cinema_mod

    monkeypatch.setattr(page_cinema_mod, "verify_stream_url", lambda *_a, **_kw: True)
    monkeypatch.setattr(page_cinema_mod, "match_playable_routes", lambda *_a, **_kw: ())

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    cinema = CinemaHubPage(host)
    fake_mp, calls = _install_fake_cinema_playback(cinema, monkeypatch)

    eps = (
        PlayEpisode("第01集", "https://vod1.example.invalid/ep1.m3u8", 0),
        PlayEpisode("第02集", "https://vod1.example.invalid/ep2.m3u8", 1),
        PlayEpisode("第03集", "https://vod1.example.invalid/ep3.m3u8", 2),
    )
    rt = PlayRoute("主线路", "vod_a", "主源", eps, quality="1080P")
    item = CinemaItem(
        key="cinema_media_act|2026",
        title="测试剧场",
        source_id="vod_a",
        source_name="主源",
        year="2026",
        routes=(rt,),
    )

    try:
        cinema.resize(1100, 720)
        cinema.show()
        cinema.open_item(item, auto_play=True)
        _flush_qt(qapp)

        assert cinema._current_section == "cinema_watch"
        assert active_media_owner() == "cinema"
        assert len(calls) == 1
        assert calls[-1]["ep_name"] == "第01集"
        assert cinema.player.is_playing() is True

        # toggle_play -> pause, then resume; pause & play are idempotent
        assert dispatch_media_action("toggle_play") is True
        assert cinema.player.is_playing() is False
        assert dispatch_media_action("pause") is True
        assert cinema.player.is_playing() is False
        assert dispatch_media_action("play") is True
        assert cinema.player.is_playing() is True
        assert dispatch_media_action("play") is True
        assert cinema.player.is_playing() is True

        # next -> Episode 2, previous -> Episode 1
        assert dispatch_media_action("next") is True
        _flush_qt(qapp)
        assert cinema._cur_ep_idx == 1
        assert calls[-1]["ep_name"] == "第02集"
        assert calls[-1]["resume_ms"] == 0

        assert dispatch_media_action("previous") is True
        _flush_qt(qapp)
        assert cinema._cur_ep_idx == 0
        assert calls[-1]["ep_name"] == "第01集"

        # toggle_mute flips player mute button state cleanly
        assert cinema.player.mute_btn.isChecked() is False
        assert dispatch_media_action("toggle_mute") is True
        assert cinema.player.mute_btn.isChecked() is True
        assert dispatch_media_action("toggle_mute") is True
        assert cinema.player.mute_btn.isChecked() is False

        # Direct Qt hardware media keys on CinemaHubPage also work
        QTest.keyClick(cinema, Qt.Key_MediaNext)
        _flush_qt(qapp)
        assert cinema._cur_ep_idx == 1

        # stop -> stops playback, navigates back to cinema_discover, releases focus
        prev_stops = fake_mp.stop_calls
        assert dispatch_media_action("stop") is True
        _flush_qt(qapp)
        assert cinema._current_section == "cinema_discover"
        assert fake_mp.stop_calls > prev_stops
        assert active_media_owner() is None
    finally:
        cinema.shutdown()
        cinema.close()
        cinema.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 2. Cinema Cross-Route & Cross-Source Failover Preserving resume_ms
# ==============================================================================


def test_cinema_cross_route_failover_preserves_resume_ms_on_midstream_reset(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cozone.gui.studio.page_cinema as page_cinema_mod

    monkeypatch.setattr(page_cinema_mod, "verify_stream_url", lambda *_a, **_kw: True)

    # Route 0 has a leading trailer at index 0 and Episode 1 at index 1;
    # Route 1 starts directly at EP1 (index 0) to verify semantic alignment + resume_ms together.
    rt0 = PlayRoute(
        "线路A",
        "vod_a",
        "源A",
        (
            PlayEpisode("先导预告", "https://vod-a.example.invalid/pv.m3u8", 0),
            PlayEpisode("第01集", "https://vod-a.example.invalid/ep1.m3u8", 1),
        ),
        quality="1080P",
    )
    rt1 = PlayRoute(
        "线路B",
        "vod_b",
        "源B",
        (PlayEpisode("EP1", "https://vod-b.example.invalid/ep1.m3u8", 0),),
        quality="1080P",
    )
    item = CinemaItem(
        key="failover_pos|2026",
        title="断点切线测试剧",
        source_id="vod_a",
        source_name="源A",
        year="2026",
        routes=(rt0, rt1),
    )

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    cinema = CinemaHubPage(host)
    fake_mp, calls = _install_fake_cinema_playback(cinema, monkeypatch)

    try:
        cinema.open_item(item, auto_play=False)
        cinema._start_episode(0, 1, resume_ms=0, preflight=False)
        _flush_qt(qapp)
        assert len(calls) == 1
        assert calls[-1]["route_name"] == "线路A"
        assert calls[-1]["ep_name"] == "第01集"
        assert calls[-1]["resume_ms"] == 0

        # User watches Episode 1 up to 14m05s (845_000 ms), then QMediaPlayer resets pos to 0 on mid-stream error!
        fake_mp.setPosition(845_000)
        fake_mp.pos = 0
        assert cinema.player.current_position_ms() == 0

        cinema._on_player_failover("mid-stream segment HTTP 502")
        _flush_qt(qapp)

        assert len(calls) == 2
        assert cinema._cur_route_idx == 1
        assert cinema._cur_ep_idx == 0  # Semantically aligned to EP1 on Route B
        assert calls[-1]["route_name"] == "线路B"
        assert calls[-1]["ep_name"] == "EP1"
        assert calls[-1]["resume_ms"] == 845_000
    finally:
        cinema.shutdown()
        cinema.close()
        cinema.deleteLater()
        _flush_qt(qapp)


def test_cinema_single_route_cross_match_failover_preserves_initial_resume_ms(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cozone.gui.studio.page_cinema as page_cinema_mod

    rt_dead = PlayRoute(
        "主线路",
        "vod_dead",
        "坏源",
        (PlayEpisode("第01集", "https://dead.example.invalid/ep1.m3u8", 0),),
    )
    rt_backup = PlayRoute(
        "跨源备线",
        "vod_backup",
        "备源",
        (PlayEpisode("第01集", "https://backup.example.invalid/ep1.m3u8", 0),),
    )
    monkeypatch.setattr(page_cinema_mod, "match_playable_routes", lambda *_a, **_kw: (rt_backup,))

    item = CinemaItem(
        key="cross_resume|2026",
        title="跨源续播片",
        source_id="vod_dead",
        source_name="坏源",
        year="2026",
        routes=(rt_dead,),
    )

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    cinema = CinemaHubPage(host)
    fake_mp, calls = _install_fake_cinema_playback(cinema, monkeypatch)

    try:
        cinema._store.record_progress(
            item,
            route_name="主线路",
            episode_index=0,
            episode_name="第01集",
            episode_url=rt_dead.episodes[0].url,
            position_ms=420_000,
            duration_ms=2_400_000,
        )
        # Prevent silent background cross-match on open so failover itself triggers cross-match
        monkeypatch.setattr(cinema, "_cross_match_current", cinema._cross_match_current)
        cinema.open_item(item, auto_play=False)
        cinema._start_episode(0, 0, resume_ms=420_000, preflight=False)
        _flush_qt(qapp)
        assert calls[-1]["resume_ms"] == 420_000

        # Simulate stream failure before playback position ever advances (pos drops to 0)
        fake_mp.pos = 0
        cinema.player._pending_seek_ms = 0
        cinema._on_player_failover("load watchdog timeout")

        assert _wait_until(qapp, lambda: len(calls) >= 2)
        assert len(calls) == 2
        assert 0 in cinema._failed_route_indices  # Dead route 0 remains marked failed!
        assert calls[-1]["route_name"] == "跨源备线"
        assert calls[-1]["resume_ms"] == 420_000

        # If the cross-matched backup route ALSO fails, dead route 0 MUST NOT be retried again!
        cinema._on_player_failover("backup route segment HTTP 503")
        _flush_qt(qapp)
        assert len(calls) == 2
        assert cinema._failed_route_indices == {0, 1}
        assert cinema.player._stage_stack.currentWidget() is cinema.player._error_card
    finally:
        cinema.shutdown()
        cinema.close()
        cinema.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 3. Music Media Focus Transport Actions & Hardware Media Keys
# ==============================================================================


def test_music_media_focus_actions_and_hardware_media_keys(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cozone.gui.studio.page_music as page_music_mod

    monkeypatch.setattr(
        page_music_mod,
        "multimedia",
        lambda: (_FakeMusicPlayer, _FakeMusicAudioOutput),
    )

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    music = MusicHubPage(host)
    monkeypatch.setattr(
        music._hub,
        "resolve_stream",
        lambda tr, quality, **_kw: ResolvedStream(
            url=f"https://stream.example.invalid/{tr.rid}.flac?vkey=EPHEMERAL_SIG",
            actual_quality=quality,
            codec="FLAC",
            source=tr.source,
            source_label=tr.source_label,
            badge_text="无损 FLAC",
        ),
    )
    monkeypatch.setattr(page_music_mod, "fetch_lyrics_for_track", lambda *_a, **_kw: [])

    try:
        music.resize(1080, 700)
        music.show()
        tracks = _sample_music_tracks()
        music._play_free_track_list(tracks, start_index=0)
        assert _wait_until(qapp, music.is_playing)

        assert music.is_playing() is True
        assert active_media_owner() == "music"
        assert music._queue_index == 0

        # Verify exact callback wiring via media_focus.dispatch_media_action
        with media_focus._lock:
            reg = dict(media_focus._owner_actions.get("music") or {})
        assert reg["toggle_play"].__name__ == "_toggle_play"
        assert reg["next"].__name__ == "_play_next"
        assert reg["previous"].__name__ == "_play_prev"
        assert reg["stop"].__name__ == "pause_if_playing"
        assert "toggle_mute" in reg

        assert dispatch_media_action("toggle_play") is True
        assert music.is_playing() is False
        assert dispatch_media_action("toggle_play") is True
        assert music.is_playing() is True

        assert dispatch_media_action("next") is True
        assert _wait_until(qapp, lambda: bool(music._queue[1].url))
        assert music._queue_index == 1
        assert music.is_playing() is True

        assert dispatch_media_action("previous") is True
        assert _wait_until(qapp, lambda: music._queue_index == 0 and music.is_playing())
        assert music._queue_index == 0

        # Mute toggle via media action
        assert music.is_muted() is False
        assert dispatch_media_action("toggle_mute") is True
        assert music.is_muted() is True
        assert music._audio_output.isMuted() is True
        assert dispatch_media_action("toggle_mute") is True
        assert music.is_muted() is False
        assert music._audio_output.isMuted() is False

        # Stop action pauses playback cleanly
        assert dispatch_media_action("stop") is True
        assert music.is_playing() is False

        # Direct Qt hardware media keys (Play, Pause, TogglePlayPause, Next, Previous)
        QTest.keyClick(music, Qt.Key_MediaPlay)
        _flush_qt(qapp)
        assert music.is_playing() is True

        # Pressing MediaPlay again while already playing does NOT pause
        QTest.keyClick(music, Qt.Key_MediaPlay)
        _flush_qt(qapp)
        assert music.is_playing() is True

        QTest.keyClick(music, Qt.Key_MediaPause)
        _flush_qt(qapp)
        assert music.is_playing() is False

        # Pressing MediaPause again while already paused does NOT start playing
        QTest.keyClick(music, Qt.Key_MediaPause)
        _flush_qt(qapp)
        assert music.is_playing() is False

        QTest.keyClick(music, Qt.Key_MediaTogglePlayPause)
        _flush_qt(qapp)
        assert music.is_playing() is True

        # MediaNext / MediaPrevious work even when focus is inside search_input
        music.search_input.setFocus()
        QTest.keyClick(music.search_input, Qt.Key_MediaNext)
        assert _wait_until(qapp, lambda: music._queue_index == 1)
        assert music._queue_index == 1

        QTest.keyClick(music.search_input, Qt.Key_MediaPrevious)
        assert _wait_until(qapp, lambda: music._queue_index == 0)
        assert music._queue_index == 0
    finally:
        music.shutdown()
        music.close()
        music.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 4. Music Redacted Session Persistence & Cold-Boot Restore Without Auto-Play
# ==============================================================================


def test_music_session_persistence_redaction_and_cold_boot_resume(
    qapp: QApplication, _isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cozone.gui.studio.page_music as page_music_mod

    monkeypatch.setattr(
        page_music_mod,
        "multimedia",
        lambda: (_FakeMusicPlayer, _FakeMusicAudioOutput),
    )
    monkeypatch.setattr(page_music_mod, "fetch_lyrics_for_track", lambda *_a, **_kw: [])

    session_file = _isolated_env / "music_last_session.json"
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))

    # A. Empty queue MUST NOT write music_last_session.json on cold boot or shutdown
    empty_music = MusicHubPage(host)
    empty_music.shutdown()
    empty_music.close()
    empty_music.deleteLater()
    _flush_qt(qapp)
    assert not session_file.exists()

    # B. Explicit play persists redacted queue & active_index, stripping signed URLs/tokens/cookies
    resolve_calls: list[str] = []

    def _resolve_stream(tr: FreeMusicTrack, quality: str, **_kw) -> ResolvedStream:
        resolve_calls.append(f"{tr.source}:{tr.rid}")
        return ResolvedStream(
            url=f"https://signed-cdn.example.invalid/{tr.rid}.flac?vkey=SIGNED_CDN_SECRET&cookie=SESSION_COOKIE",
            actual_quality=quality,
            codec="FLAC",
            source=tr.source,
            source_label=tr.source_label,
            badge_text="无损 FLAC",
        )

    music1 = MusicHubPage(host)
    monkeypatch.setattr(music1._hub, "resolve_stream", _resolve_stream)
    try:
        tracks = _sample_music_tracks()
        music1._play_free_track_list(tracks, start_index=1)
        assert _wait_until(qapp, lambda: music1.is_playing() and bool(music1._queue[1].url))
        assert music1.is_playing() is True
        assert "SIGNED_CDN_SECRET" in music1._queue[1].url
    finally:
        music1.shutdown()
        music1.close()
        music1.deleteLater()
        _flush_qt(qapp)

    assert session_file.is_file()
    raw_json = session_file.read_text(encoding="utf-8")
    # Zero ephemeral CDN URLs, cookies, tokens, vkeys, or userinfo credentials on disk!
    for forbidden in (
        "signed-cdn.example.invalid",
        "SIGNED_CDN_SECRET",
        "SESSION_COOKIE",
        "COVER_SECRET_1",
        "SECRET_VKEY_2",
        "user:pass",
    ):
        assert forbidden not in raw_json

    saved = json.loads(raw_json)
    assert saved["active_index"] == 1
    assert len(saved["queue"]) == 3
    expected_keys = {"title", "artist", "album", "source", "song_id", "duration_sec", "cover_url"}
    for entry in saved["queue"]:
        assert set(entry.keys()) == expected_keys
    assert saved["queue"][0]["song_id"] == "song_alpha"
    assert saved["queue"][0]["cover_url"] == "https://img.example.invalid/cover_a.jpg?size=300"
    assert saved["queue"][1]["title"] == "夜航星轨"
    assert saved["queue"][1]["song_id"] == "song_beta"
    assert saved["queue"][1]["duration_sec"] == 268
    assert saved["queue"][1]["cover_url"] == "https://img.example.invalid/cover_b.jpg?w=500"
    assert saved["queue"][2]["cover_url"] == ""  # user:pass URL rejected

    # C. Reopening MusicHubPage restores queue & bottom_bar title WITHOUT auto-playing on cold boot!
    reset_media_focus_for_tests()
    resolve_calls.clear()

    def _fail_if_called_on_boot(*_a, **_kw):
        raise AssertionError("Cold boot MUST NOT auto-resolve or auto-play stream")

    monkeypatch.setattr(
        "cozone.core.free_music_hub.FreeMusicHub.resolve_stream",
        _fail_if_called_on_boot,
    )

    music2 = MusicHubPage(host)
    try:
        music2.resize(1080, 700)
        music2.show()
        _flush_qt(qapp)

        assert len(music2._queue) == 3
        assert music2._queue_index == 1
        assert music2.queue_list.count() == 3
        assert music2.bar_title_lbl.isHidden() is False
        assert "夜航星轨" in music2.bar_title_lbl.text()
        assert "白噪音计划" in music2.bar_sub_lbl.text()
        assert music2.is_playing() is False
        assert music2._player is None
        assert active_media_owner() is None
        assert resolve_calls == []

        # Verify UI paint performs zero disk reads/writes on music_last_session.json
        orig_read_text = Path.read_text
        orig_write_text = Path.write_text

        def _guard_read(self_path: Path, *args, **kwargs):
            if self_path.name == "music_last_session.json":
                raise AssertionError("UI paint read music_last_session.json!")
            return orig_read_text(self_path, *args, **kwargs)

        def _guard_write(self_path: Path, *args, **kwargs):
            if "music_last_session.json" in self_path.name:
                raise AssertionError("UI paint wrote music_last_session.json!")
            return orig_write_text(self_path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _guard_read)
        monkeypatch.setattr(Path, "write_text", _guard_write)
        canvas = QImage(300, 300, QImage.Format_ARGB32)
        painter = QPainter(canvas)
        try:
            opt = QStyleOptionViewItem()
            opt.rect = QRect(0, 0, 196, 266)
            if music2.album_model.rowCount() > 0:
                music2.album_delegate.paint(painter, opt, music2.album_model.index(0, 0))
        finally:
            painter.end()
        _ = music2.grab()
        monkeypatch.setattr(Path, "read_text", orig_read_text)
        monkeypatch.setattr(Path, "write_text", orig_write_text)

        # D. Instant resume when clicking play_btn on restored session!
        monkeypatch.setattr(music2._hub, "resolve_stream", _resolve_stream)
        music2.play_btn.click()
        assert _wait_until(qapp, music2.is_playing)

        assert resolve_calls == ["wy:song_beta"]
        assert music2.is_playing() is True
        assert active_media_owner() == "music"

        # E. Clearing queue removes persisted session file
        music2._clear_queue()
        assert not session_file.exists()
    finally:
        music2.shutdown()
        music2.close()
        music2.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 5. Wave-2 Red-Team Regressions: Real play_episode Retry Authority & Child Key Routing
# ==============================================================================


def test_cinema_real_play_episode_retry_and_failover_keep_authoritative_stop_action(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un-monkeypatched CinemaPlayerWidget.play_episode (_is_retry=True & failover) never overwrites cinema's stop."""
    import cozone.gui.studio.page_cinema as page_cinema_mod

    monkeypatch.setattr(page_cinema_mod, "verify_stream_url", lambda *_a, **_kw: True)
    monkeypatch.setattr(page_cinema_mod, "match_playable_routes", lambda *_a, **_kw: ())

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    cinema = CinemaHubPage(host)
    fake_mp = _FakeCinemaMp(cinema.player)
    cinema.player._mp = fake_mp
    monkeypatch.setattr(cinema.player, "_ensure_player", lambda: fake_mp)
    monkeypatch.setattr(
        cinema.player._proxy,
        "register_stream",
        lambda url, **_kw: f"http://127.0.0.1:59999/mock.m3u8?src={url}",
    )
    monkeypatch.setattr(cinema.player._proxy, "cancel_stream", lambda *_a, **_kw: None)

    rt0 = PlayRoute(
        "线路1",
        "vod_1",
        "源1",
        (
            PlayEpisode("第01集", "https://vod1.example.invalid/1.m3u8", 0),
            PlayEpisode("第02集", "https://vod1.example.invalid/2.m3u8", 1),
        ),
    )
    rt1 = PlayRoute(
        "线路2",
        "vod_2",
        "源2",
        (
            PlayEpisode("第01集", "https://vod2.example.invalid/1.m3u8", 0),
            PlayEpisode("第02集", "https://vod2.example.invalid/2.m3u8", 1),
        ),
    )
    item = CinemaItem(
        key="real_play_ep_auth|2026",
        title="权威动作保持测试",
        source_id="vod_1",
        source_name="源1",
        year="2026",
        routes=(rt0, rt1),
    )

    try:
        cinema.open_item(item, auto_play=True)
        _flush_qt(qapp)
        assert cinema._current_section == "cinema_watch"
        assert active_media_owner() == "cinema"

        # Trigger internal same-line reconnect (play_episode(..., _is_retry=True)) WITHOUT monkeypatching play_episode!
        assert (
            cinema.player.play_episode(
                item,
                rt0,
                rt0.episodes[0],
                resume_ms=120_000,
                _is_retry=True,
            )
            is True
        )
        # Immediately verify (even before processEvents!) that cinema's authoritative actions remain intact:
        with media_focus._lock:
            reg_after_retry = dict(media_focus._owner_actions.get("cinema") or {})
        assert reg_after_retry["stop"].__name__ == "_media_stop_and_back"
        assert reg_after_retry["next"].__name__ == "_play_next_episode"
        assert reg_after_retry["previous"].__name__ == "_play_prev_episode"

        # Trigger cross-route failover through real play_episode as well
        cinema._on_player_failover("upstream stall")
        with media_focus._lock:
            reg_after_failover = dict(media_focus._owner_actions.get("cinema") or {})
        assert reg_after_failover["stop"].__name__ == "_media_stop_and_back"

        # Dispatching "stop" MUST navigate back to cinema_discover and release "cinema" media_focus!
        assert dispatch_media_action("stop") is True
        assert cinema._current_section == "cinema_discover"
        assert active_media_owner() is None
    finally:
        cinema.shutdown()
        cinema.close()
        cinema.deleteLater()
        _flush_qt(qapp)


def test_cross_surface_media_keys_delegate_to_active_owner_without_focus_hijack(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Media keys on Cinema/Music child inputs route to active_media_owner() without hijacking focus."""
    import cozone.gui.studio.page_cinema as page_cinema_mod
    import cozone.gui.studio.page_music as page_music_mod
    from cozone.gui.studio.media_focus import claim_media_focus, register_media_actions

    monkeypatch.setattr(page_cinema_mod, "verify_stream_url", lambda *_a, **_kw: True)
    monkeypatch.setattr(page_cinema_mod, "match_playable_routes", lambda *_a, **_kw: ())
    monkeypatch.setattr(
        page_music_mod,
        "multimedia",
        lambda: (_FakeMusicPlayer, _FakeMusicAudioOutput),
    )
    monkeypatch.setattr(page_music_mod, "fetch_lyrics_for_track", lambda *_a, **_kw: [])

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    cinema = CinemaHubPage(host)
    _install_fake_cinema_playback(cinema, monkeypatch)
    music = MusicHubPage(host)
    monkeypatch.setattr(
        music._hub,
        "resolve_stream",
        lambda tr, quality, **_kw: ResolvedStream(
            url=f"https://stream.example.invalid/{tr.rid}.flac",
            actual_quality=quality,
            codec="FLAC",
            source=tr.source,
            source_label=tr.source_label,
            badge_text="无损 FLAC",
        ),
    )

    rt = PlayRoute(
        "主线",
        "vod_a",
        "源A",
        (PlayEpisode("第01集", "https://vod.example.invalid/1.m3u8", 0),),
    )
    c_item = CinemaItem("hijack_guard|2026", "防抢焦点片", "vod_a", "源A", routes=(rt,))

    try:
        cinema.resize(1000, 680)
        cinema.show()
        music.resize(1000, 680)
        music.show()

        # 1. Start Cinema first, then start Music -> Music claims focus and pauses Cinema.
        cinema.open_item(c_item, auto_play=True)
        _flush_qt(qapp)
        assert active_media_owner() == "cinema"

        tracks = _sample_music_tracks()
        music._play_free_track_list(tracks, start_index=0)
        assert _wait_until(qapp, music.is_playing)
        assert active_media_owner() == "music"
        assert cinema.player.is_playing() is False
        assert music._queue_index == 0

        # Focus cinema.search_edit and press Key_MediaNext -> MUST advance Music (not swallowed by Cinema)!
        cinema.set_section("cinema_discover")
        cinema.search_edit.setFocus()
        QTest.keyClick(cinema.search_edit, Qt.Key_MediaNext)
        assert _wait_until(qapp, lambda: music._queue_index == 1 and music.is_playing())
        assert music._queue_index == 1
        assert active_media_owner() == "music"
        assert cinema.player.is_playing() is False

        # Press Key_MediaTogglePlayPause on cinema.search_edit -> pauses Music, NEVER starts Cinema!
        QTest.keyClick(cinema.search_edit, Qt.Key_MediaTogglePlayPause)
        _flush_qt(qapp)
        assert music.is_playing() is False
        assert cinema.player.is_playing() is False
        assert active_media_owner() == "music"

        # 2. Portal claims media_focus while music.search_input holds keyboard focus ->
        #    Key_MediaTogglePlayPause & Key_MediaNext MUST route to Portal, NEVER starting Music!
        portal_events: list[str] = []
        claim_media_focus("portal", lambda: portal_events.append("pause_cb"))
        register_media_actions(
            "portal",
            {
                "toggle_play": lambda: portal_events.append("toggle_play"),
                "next": lambda: portal_events.append("next"),
            },
        )
        assert active_media_owner() == "portal"
        assert music.is_playing() is False
        prev_music_idx = music._queue_index

        music.search_input.setFocus()
        QTest.keyClick(music.search_input, Qt.Key_MediaTogglePlayPause)
        QTest.keyClick(music.search_input, Qt.Key_MediaNext)
        _flush_qt(qapp)

        assert portal_events == ["toggle_play", "next"]
        assert music.is_playing() is False
        assert music._queue_index == prev_music_idx
        assert active_media_owner() == "portal"
    finally:
        music.shutdown()
        music.close()
        music.deleteLater()
        cinema.shutdown()
        cinema.close()
        cinema.deleteLater()
        _flush_qt(qapp)

