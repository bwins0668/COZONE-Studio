"""Cinema chapter navigation, route recovery and history with an in-memory media backend."""
from __future__ import annotations

import time
from dataclasses import replace

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.cinema_store import WatchHistoryEntry
from cozone.gui.studio import cinema_player, cinema_player_window, page_cinema
from cozone.gui.studio.media_focus import reset_media_focus_for_tests


class _Media(QObject):
    positionChanged = Signal(int)
    playbackStateChanged = Signal(object)

    def __init__(self, parent):
        super().__init__(parent)
        self.sources = []
        self.pos = 0
        self.playing = False

    def position(self):
        return self.pos

    def setPosition(self, value):
        self.pos = value
        self.positionChanged.emit(value)

    def setSource(self, url):
        self.pos = 0
        if not url.isEmpty():
            self.sources.append(url.toString())

    def play(self):
        self.playing = True

    def pause(self):
        self.playing = False

    def stop(self):
        self.playing = False
        self.pos = 0


def _route(source, numbers, latency=0):
    eps = tuple(
        PlayEpisode(f"第{number}集", f"https://{source}.example.invalid/{number}.m3u8", i)
        for i, number in enumerate(numbers)
    )
    return PlayRoute(source, source, source, eps, latency_ms=latency)


def _item(*routes):
    return CinemaItem("剧集|2026", "剧集", "main", "main", year="2026", routes=routes)


def _history(route, index=1, position=420_000):
    ep = route.episodes[index]
    return WatchHistoryEntry(
        item_key="剧集|2026", title="剧集", poster_url="", source_id=route.source_id, vod_id="", detail_url="",
        route_name=route.name, episode_index=ep.index, episode_name=ep.name, episode_url=ep.url,
        position_ms=position, duration_ms=1_000_000, updated_at=1,
    )


@pytest.fixture()
def page(monkeypatch, tmp_path):
    app = QApplication.instance() or QApplication([])
    reset_media_focus_for_tests()
    for mod in (cinema_player, page_cinema):
        monkeypatch.setattr(mod, "app_dir", lambda: tmp_path)
    # cinema_player_window resolves its data dir via ``_settings.app_dir()``.
    monkeypatch.setattr(cinema_player_window._settings, "app_dir", lambda: tmp_path)
    hub = page_cinema.CinemaHubPage(None)
    hub._init_load_timer.stop()
    hub._sources = []
    monkeypatch.setattr(hub, "_cross_match_current", lambda **kw: None)
    monkeypatch.setattr(hub, "_has_local_cache", lambda *_: None)
    monkeypatch.setattr(hub, "auto_mount_subtitles_for_current", lambda **kw: None)
    player = hub.player
    player._mp = media = _Media(player)
    media.positionChanged.connect(player._on_pos)
    monkeypatch.setattr(player, "is_playing", lambda: media.playing)
    monkeypatch.setattr(player, "_refresh_media_info", lambda: None)
    monkeypatch.setattr(player._proxy, "register_stream", lambda url, **kw: url)
    monkeypatch.setattr(player._proxy, "prewarm_next_stream", lambda url, **kw: url)
    for method in ("pin_stream", "unpin_stream", "cancel_stream"):
        monkeypatch.setattr(player._proxy, method, lambda *a, **kw: None)
    try:
        yield hub
    finally:
        hub.shutdown()
        hub.deleteLater()
        app.processEvents()
        reset_media_focus_for_tests()


def test_history_restores_episode_list_without_restarting_media(page, monkeypatch):
    primary = _route("main", [1, 2, 3])
    alternate = _route("other", [1, 2, 3])
    observed_years = []

    def resolve(*args, **kwargs):
        observed_years.append(kwargs["year"])
        return alternate, primary

    monkeypatch.setattr(page_cinema, "match_playable_routes", resolve)
    page._resume_history_entry(_history(primary))
    deadline = time.monotonic() + 3
    while page._playback_workers and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)
    assert not page._playback_workers
    assert page._cur_item.routes == (primary, alternate)
    assert page._cur_ep_idx == 1
    assert page._active_ep_btn.text() == "第2集"
    assert page.player._mp.sources == [primary.episodes[1].url]
    assert page.player._pending_seek_ms == 420_000
    assert observed_years == ["2026"]
    assert page.player._find_next_episode_on_current_route() == primary.episodes[2]
    page.player.episode_finished.emit()
    assert page._cur_ep_idx == 2
    assert page.player._mp.sources[-1] == primary.episodes[2].url
    assert page.player._pending_seek_ms == 0


def test_manual_rewind_then_failover_honors_latest_position(page):
    primary = _route("main", [1, 2, 3])
    backup = _route("backup", [3, 2, 1])
    page.open_item(_item(primary, backup), auto_play=False, resume_entry=_history(primary))
    page._start_episode(0, 1, resume_ms=420_000)
    page.player._on_dur(1_000_000)
    page.player._jump_to_ms(75_125)
    page.player._mp.pos = 0  # backend lost the position
    page.player.playback_failed.emit("stall")
    assert page._cur_route_idx == 1
    assert page.player._pending_seek_ms == 75_125


def test_fastest_backup_must_contain_the_same_episode_even_with_same_route_label(page):
    primary = _route("main", [1, 2, 3])
    partial = _route("partial", [1, 3], 10)
    slow = _route("slow", [2, 1], 680)
    fast = replace(_route("fast", [3, 2, 1], 100), name=primary.name)
    page.open_item(_item(primary, partial, slow, fast), auto_play=False)
    page._start_episode(0, 1, resume_ms=30_000)
    assert page.player._find_next_untried_backup_route() == (3, fast, fast.episodes[1])
    page.player._on_error(None, "stall")
    assert page._cur_route_idx == 3
    assert page._current_episode_obj() == fast.episodes[1]
    assert page.player._pending_seek_ms == 30_000
    page.player._on_error(None, "stall")
    assert page._cur_route_idx == 2
    assert page._current_episode_obj() == slow.episodes[0]


def test_chronological_navigation_no_wrap_or_wrong_batch(page):
    route = _route("main", [3, 1, 5, 2])
    page.open_item(_item(route), auto_play=False)
    page._start_episode(0, 3)
    links = []
    page.download_links_requested.connect(links.append)
    page._batch_download_episodes()
    assert links == ["\n".join(route.episodes[i].url for i in (3, 0, 2))]
    page._play_next_episode()
    page._play_next_episode()
    assert page._cur_ep_idx == 2
    assert page.player._find_next_episode_on_current_route() is None
    page._play_next_episode()
    assert page._cur_ep_idx == 2
    page._play_prev_episode()
    assert page._cur_ep_idx == 0


def test_reversed_chunks_follow_active_episode_and_hidden_search_does_not_empty_short_routes(page):
    long_route = _route("main", range(1, 66))
    short_route = _route("other", range(1, 6))
    page.open_item(_item(long_route, short_route), auto_play=False)
    page._toggle_ep_order()
    assert page._active_ep_btn.text() == "第1集"
    assert page._ep_chunk_flow.itemAt(0).widget().text() == "65-36"
    page._start_episode(0, 36)
    assert page._active_ep_btn.text() == "第37集"
    page.ep_filter_edit.setText("第64集")
    page._start_episode(1, 1)
    assert page.ep_filter_edit.isHidden()
    assert page._ep_flow.count() == 5
    assert page._active_ep_btn.text() == "第2集"


def test_local_cache_progress_remembers_original_source_when_cache_is_removed(page, monkeypatch, tmp_path):
    route = _route("main", [1, 2, 3])
    remote = route.episodes[1].url
    path = tmp_path / "cached.mp4"
    monkeypatch.setattr(page, "_has_local_cache", lambda *_: path)
    page.open_item(_item(route), auto_play=False)
    page._start_episode(0, 1)
    assert page.player._mp.sources[-1] == path.as_uri()
    page.player._mp.setPosition(47_000)
    page._player_win.flush_playback_progress()
    saved = page._store.get_progress(page._cur_item.key)
    assert saved.episode_url == remote
    monkeypatch.setattr(page, "_has_local_cache", lambda *_: None)
    monkeypatch.setattr(page, "_hydrate_full_routes_async", lambda _: None)
    page._resume_history_entry(saved)
    assert page.player._mp.sources[-1] == remote
