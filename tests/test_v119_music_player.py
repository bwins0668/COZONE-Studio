"""Music transport regressions. Both audio backends are silent test doubles."""
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from PySide6.QtCore import QPoint, Qt, QUrl
from PySide6.QtTest import QTest

from cozone.gui.studio import page_music as music
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def page(app, tmp_path, monkeypatch):
    monkeypatch.setattr(music, "app_dir", lambda: tmp_path)
    monkeypatch.setattr(music._settings, "app_dir", lambda: tmp_path)
    for method in ("_bootstrap_taste_and_recommendations", "_load_discover_cards",
                   "_fetch_online_lyrics_if_needed", "_start_stream_header_probe", "_prefetch_track_covers"):
        monkeypatch.setattr(music.MusicHubPage, method, lambda *_a, **_kw: None)
    host = SimpleNamespace(s=SimpleNamespace(out_dir=str(tmp_path), proxy_for=lambda *_a: ""))
    hub = music.MusicHubPage(host)
    qt = Mock()
    qt.position.return_value = 19_000
    qt.duration.return_value = 32_000
    hub._player = qt
    hub._hifi_controller = Mock(position_ms=12_000, duration_ms=60_000, active=True)
    hub._hifi_controller.is_playing.return_value = True
    hub._queue = [music._MusicQueueTrack("local:1", "第一首", local_path=str(tmp_path / "album.flac"),
                                         source="local", duration_s=60)]
    hub._queue_index = 0
    hub._hifi_active = True
    hub._set_playing_ui(True)
    try:
        yield hub
    finally:
        hub.shutdown()
        hub.close()
        hub.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_clear_queue_stops_both_backends_and_resets_displays(page):
    page._pending_seek_ms = 5_000
    page._on_hifi_position_changed(12_000)
    page._clear_queue()
    page._hifi_controller.stop.assert_called_once()
    page._player.stop.assert_called_once()
    assert not page._hifi_active and not page._playing_flag
    assert page._pending_seek_ms == 0
    page._on_hifi_position_changed(123_000)
    page._on_position_changed(123_000)
    page._on_duration_changed(240_000)
    assert page.pos_lbl.text() == page.stage_pos_lbl.text() == "0:00"
    assert page.dur_lbl.text() == page.stage_dur_lbl.text() == "0:00"
    assert page.pos_slider.value() == page.stage_pos_slider.value() == 0


def test_removing_current_broken_track_loads_replacement_on_next_play(page):
    page._queue[0].playback_invalid = True
    page._queue.append(music._MusicQueueTrack("podcast:2", "第二首", url="https://example.invalid/2.mp3"))
    assert page.remove_invalid_queue_items() == 1
    page._hifi_controller.stop.assert_called_once()
    page._play_queue_index = Mock()
    page.toggle_play()
    page._play_queue_index.assert_called_once_with(0)
    page._player.play.assert_not_called()


def test_hifi_cue_uses_track_relative_clock_for_display_lyrics_and_seek(page):
    tr = page._queue[0]
    tr.cue_path = "album.cue"
    tr.cue_start_ms, tr.cue_end_ms = 90_000, 150_000
    page._set_lyrics_lines([music.LrcLine(0, "前奏"), music.LrcLine(10_000, "第一行")])
    page._on_hifi_position_changed(12_000)
    assert page.pos_lbl.text() == page.stage_pos_lbl.text() == "0:12"
    assert page.pos_slider.value() == page.stage_pos_slider.value() == 200
    page._shift_lyrics_offset(500)
    assert page._active_lrc_idx == 1
    page._seek_to_slider_value(500)
    page._hifi_controller.seek_ms.assert_called_once_with(30_000)
    assert page.seek_to_lyric_row(1) == 100_500
    page._hifi_controller.seek_ms.assert_called_with(10_500)
    page._player.setPosition.assert_not_called()


def test_qt_cue_uses_absolute_file_positions(page):
    tr = page._queue[0]
    tr.cue_start_ms, tr.cue_end_ms = 90_000, 150_000
    page._hifi_active = False
    page._set_lyrics_lines([music.LrcLine(10_000, "第一行")])
    page._on_position_changed(102_000)
    assert page.pos_lbl.text() == "0:12"
    page._seek_to_slider_value(500)
    page._player.setPosition.assert_called_once_with(120_000)
    assert page.seek_to_lyric_row(0) == 100_000
    page._player.setPosition.assert_called_with(100_000)
    page._hifi_controller.seek_ms.assert_not_called()


def test_idle_qt_signals_cannot_hijack_hifi_or_advance_queue(page):
    player_type, _ = music.multimedia()
    page._on_hifi_position_changed(12_000)
    page._on_duration_changed(32_000)
    page._on_position_changed(20_000)
    page._on_playback_state_changed(player_type.StoppedState)
    page._on_media_status_changed(player_type.MediaStatus.EndOfMedia)
    page._on_player_error(1, "stale error")
    assert page._hifi_active and page._playing_flag
    assert not page._queue[0].playback_invalid
    assert page.dur_lbl.text() == "1:00"
    assert page.pos_lbl.text() == "0:12"
    assert page.pos_slider.value() == 200


def test_hifi_cue_switch_does_not_reuse_stale_qt_source(page):
    tr = page._queue[0]
    tr.cue_path = "album.cue"
    tr.cue_start_ms, tr.cue_end_ms = 90_000, 150_000
    page._active_media_source_key = f"file:{tr.local_path}"
    page._start_media_source = Mock()
    page._play_queue_index(0)
    page._hifi_controller.stop.assert_called_once()
    page._start_media_source.assert_called_once()
    page._player.play.assert_not_called()


@pytest.mark.parametrize("paused", [False, True])
def test_hifi_error_falls_back_once_at_current_position_and_respects_pause(page, paused):
    tr = page._queue[0]
    tr.cue_start_ms, tr.cue_end_ms = 90_000, 150_000
    page._player.duration.return_value = 240_000
    page._track_max_played_ms = 50_000  # a backward seek has since moved playback to 12s
    page._user_paused_or_stopped = paused
    page._should_use_hifi_engine = Mock(return_value=True)
    page._on_hifi_error_occurred("device disconnected")
    page._on_hifi_error_occurred("stale error")
    page._hifi_controller.play_source.assert_not_called()
    page._player.setSource.assert_called_once_with(QUrl.fromLocalFile(tr.local_path))
    page._player.setPosition.assert_called_once_with(102_000)
    assert page._player.play.call_count == int(not paused)
    assert page._playing_flag is not paused


def test_ended_hifi_track_can_be_started_again(page):
    page._hifi_controller.active = False
    page._hifi_controller.is_playing.return_value = False
    page._on_hifi_track_finished()
    page._play_queue_index = Mock()
    page.toggle_play()
    page._play_queue_index.assert_called_once_with(0)
    page._hifi_controller.resume.assert_not_called()


@pytest.mark.parametrize("rate, bits", [(0, 0), (32_000, 16)])
def test_hifi_preserves_unknown_or_low_source_rate(page, rate, bits):
    tr = page._queue[0]
    tr.sample_rate, tr.bit_depth = rate, bits
    assert page._try_play_via_hifi_engine(tr, QUrl.fromLocalFile(tr.local_path))
    source = page._hifi_controller.play_source.call_args.args[0]
    assert (source.sample_rate, source.bit_depth) == (rate, bits)


@pytest.mark.parametrize("stage", [False, True])
def test_seek_by_click_and_keyboard_commits_once_per_action(page, app, stage):
    page.resize(1100, 780)
    if stage:
        page.set_section("music_player")
    page.show()
    app.processEvents()
    slider = page.stage_pos_slider if stage else page.pos_slider
    QTest.mouseClick(slider, Qt.LeftButton, Qt.NoModifier, QPoint(slider.width() // 2, slider.height() // 2))
    page._hifi_controller.seek_ms.assert_called_once()
    assert abs(page._hifi_controller.seek_ms.call_args.args[0] - 30_000) < 1_000
    QTest.keyClick(slider, Qt.Key_Right)
    assert page._hifi_controller.seek_ms.call_count == 2
    page._on_hifi_position_changed(23_000)
    assert page._hifi_controller.seek_ms.call_count == 2


def test_volume_change_while_muted_unmutes_at_new_gain_not_old(page):
    # The page has one volume slider (bottom bar) plus toggle_mute (media key / shortcut);
    # there is no separate stage volume or mute button to keep in sync.
    output = Mock(spec=["setVolume", "setMuted"])
    page._audio_output = output
    page.vol_slider.setValue(90)
    assert page.toggle_mute() is True
    assert page.is_muted()
    page._hifi_controller.set_volume.assert_called_with(0.0)
    output.reset_mock()
    page.vol_slider.setValue(12)
    assert not page.is_muted()
    assert output.mock_calls == [call.setVolume(0.12), call.setMuted(False)]
    page._hifi_controller.set_volume.assert_called_with(0.12)
    assert page.toggle_mute() is True
    page.vol_slider.setValue(0)
    assert page.is_muted()
    page._hifi_controller.set_volume.assert_called_with(0.0)
    page.vol_slider.setValue(30)
    assert page.toggle_mute() is True and page.toggle_mute() is False
    page._hifi_controller.set_volume.assert_called_with(0.3)
