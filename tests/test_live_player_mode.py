"""Offscreen contracts for CinemaPlayerWidget live mode."""
from __future__ import annotations

from enum import IntEnum
import time

import pytest

from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.gui.studio.cinema_player import CinemaPlayerWidget
from tests.qt_helpers import qapp as _shared_qapp


@pytest.fixture
def qapp(request):
    return _shared_qapp(request)


class _MediaStatus(IntEnum):
    BufferingMedia = 1
    LoadedMedia = 2
    BufferedMedia = 3
    EndOfMedia = 4


class _PlaybackState(IntEnum):
    StoppedState = 0
    PlayingState = 1
    PausedState = 2


class _FakeQMediaPlayer:
    MediaStatus = _MediaStatus
    PlaybackState = _PlaybackState


class _FakeMetaData:
    class Key:
        Resolution = 1

    def value(self, _key):
        return None


class _FakePlayer:
    def __init__(self, *, has_video: bool = True):
        self._has_video = has_video
        self._position = 0
        self._playback_state = _PlaybackState.StoppedState

    def stop(self):
        self._playback_state = _PlaybackState.StoppedState

    def setSource(self, _url):
        pass

    def setPlaybackRate(self, _rate):
        pass

    def play(self):
        self._playback_state = _PlaybackState.PlayingState

    def pause(self):
        self._playback_state = _PlaybackState.PausedState

    def playbackState(self):
        return self._playback_state

    def hasVideo(self):
        return self._has_video

    def position(self):
        return self._position

    def metaData(self):
        return _FakeMetaData()


@pytest.fixture
def player(qapp):
    widget = CinemaPlayerWidget(None)
    yield widget
    widget.shutdown()
    widget.deleteLater()
    qapp.processEvents()


def _live_stream():
    episode = PlayEpisode("直播", "https://example.test/live.m3u8", 0)
    route = PlayRoute("直播线路", "live", "直播", (episode,), quality="1080P")
    item = CinemaItem("live", "测试频道", "live", "直播", routes=(route,))
    return item, route, episode


def _prepare_fake_playback(player, monkeypatch, *, has_video=True):
    from cozone.gui import music_player

    media_player = _FakePlayer(has_video=has_video)
    player._mp = media_player
    monkeypatch.setattr(player, "_ensure_player", lambda: media_player)
    monkeypatch.setattr(player._proxy, "register_stream", lambda *_args, **_kwargs: "http://127.0.0.1/live.m3u8")
    monkeypatch.setattr(music_player, "multimedia", lambda: (_FakeQMediaPlayer, object))
    return media_player


def test_constructor_remains_backward_compatible(qapp):
    legacy = CinemaPlayerWidget(None)
    live = CinemaPlayerWidget(None, live_mode=True)
    try:
        assert not legacy.is_live_mode()
        assert live.is_live_mode()
        assert live.state_badge.text() == "LIVE"
    finally:
        legacy.shutdown()
        live.shutdown()
        legacy.deleteLater()
        live.deleteLater()
        qapp.processEvents()


def test_live_mode_control_visibility(player):
    assert not player.seek_slider.isHidden()
    assert not player.time_lbl.isHidden()
    assert not player.rate_btn.isHidden()
    assert not player.next_ep_btn.isHidden()
    assert not player.widescreen_btn.isHidden()
    assert player.prev_channel_btn.isHidden()
    assert player.channel_list_btn.isHidden()
    assert player.next_channel_btn.isHidden()

    player.set_live_mode(True)

    assert player.seek_slider.isHidden()
    assert player.time_lbl.isHidden()
    assert player.rate_btn.isHidden()
    assert player.next_ep_btn.isHidden()
    assert player.widescreen_btn.isHidden()
    assert not player.prev_channel_btn.isHidden()
    assert not player.channel_list_btn.isHidden()
    assert not player.next_channel_btn.isHidden()
    assert player._next_banner.isHidden()

    player.set_fullscreen_state(True)
    assert player.widescreen_btn.isHidden()
    player.set_fullscreen_state(False)
    assert player.widescreen_btn.isHidden()

    player.set_live_mode(False)
    assert not player.seek_slider.isHidden()
    assert not player.widescreen_btn.isHidden()
    assert player.prev_channel_btn.isHidden()


def test_set_live_channel_updates_title_and_badge(player):
    player.set_live_mode(True)
    player.set_live_channel("CCTV-1 综合", "LIVE")
    assert player.now_lbl.text() == "CCTV-1 综合"
    assert player.state_badge.text() == "LIVE"

    player.set_live_channel("CCTV-2 财经", "缓冲中")
    assert player.now_lbl.text() == "CCTV-2 财经"
    assert player.state_badge.text() == "缓冲中"


def test_channel_buttons_emit_contract_signals(player):
    player.set_live_mode(True)
    seen = []
    player.previous_channel_requested.connect(lambda: seen.append("previous"))
    player.next_channel_requested.connect(lambda: seen.append("next"))
    player.channel_list_requested.connect(lambda: seen.append("list"))

    player.prev_channel_btn.click()
    player.next_channel_btn.click()
    player.channel_list_btn.click()

    assert seen == ["previous", "next", "list"]


def test_playback_started_emits_once_per_play_episode(player, monkeypatch):
    player.set_live_mode(True)
    _prepare_fake_playback(player, monkeypatch)
    started = []
    player.playback_started.connect(lambda: started.append(True))
    item, route, episode = _live_stream()

    assert player.play_episode(item, route, episode)
    player._on_media_status(_MediaStatus.LoadedMedia)
    player._on_media_status(_MediaStatus.BufferedMedia)
    assert started == [True]

    assert player.play_episode(item, route, episode)
    player._on_media_status(_MediaStatus.LoadedMedia)
    player._on_media_status(_MediaStatus.BufferedMedia)
    assert started == [True, True]


def test_live_callback_generation_changes_and_stop_suppresses_late_callbacks(player, monkeypatch):
    player.set_live_mode(True)
    _prepare_fake_playback(player, monkeypatch)
    generations = []
    started = []
    failed = []
    player.playback_generation_changed.connect(generations.append)
    player.live_playback_started.connect(started.append)
    player.live_playback_failed.connect(failed.append)
    item, route, episode = _live_stream()

    assert player.play_episode(item, route, episode)
    first_generation = player._playback_generation
    player._on_media_status(_MediaStatus.LoadedMedia)
    assert started == [first_generation]

    assert player.play_episode(item, route, episode)
    second_generation = player._playback_generation
    assert second_generation != first_generation
    player.stop_playback()
    stopped_generation = player._playback_generation
    player.state_badge.setText("已停止")
    player._on_media_status(_MediaStatus.BufferedMedia)
    player._on_dur(90_000)
    player._on_state(_PlaybackState.PlayingState)
    player._on_error(None, "late failure")

    assert started == [first_generation]
    assert failed == []
    assert generations == [first_generation, second_generation, stopped_generation]
    assert player._dur_ms == 0
    assert player.state_badge.text() == "已停止"


def test_playback_started_from_continuous_live_position(player, monkeypatch):
    player.set_live_mode(True)
    _prepare_fake_playback(player, monkeypatch, has_video=False)
    started = []
    player.playback_started.connect(lambda: started.append(True))
    item, route, episode = _live_stream()

    assert player.play_episode(item, route, episode)
    player._on_pos(1_000)
    player._on_pos(2_000)
    assert started == []
    player._on_pos(3_000)
    player._on_pos(4_000)
    assert started == [True]


def test_live_stall_reconnects_without_duration(player, monkeypatch):
    player.set_live_mode(True)
    media_player = _prepare_fake_playback(player, monkeypatch)
    item, route, episode = _live_stream()
    assert player.play_episode(item, route, episode)

    now = time.monotonic()
    media_player._position = 5_000
    player._playback_started = True
    player._playback_started_at = now - 10.0
    player._last_stall_pos = 5_000
    player._stall_since = now - 16.0
    monkeypatch.setattr(player, "is_playing", lambda: True)
    retries = []
    monkeypatch.setattr(player, "play_episode", lambda *_args, **kwargs: retries.append(kwargs) or True)

    player._check_mid_playback_stall()

    assert len(retries) == 1
    assert retries[0]["resume_ms"] == 0
    assert retries[0]["_is_retry"] is True


def test_media_info_changed_emits_text(player, monkeypatch):
    player._mp = _FakePlayer()
    player._video_res_hint = "1080P"
    monkeypatch.setattr(
        player._proxy,
        "stats",
        lambda: {"seg_hits": 0, "seg_misses": 0, "speed_bps": 2 * 1024 * 1024},
    )
    seen = []
    player.media_info_changed.connect(seen.append)

    player._refresh_media_info()

    assert seen == ["1080P · 2.0 MB/s"]
    assert player.media_info_lbl.text() == seen[0]
