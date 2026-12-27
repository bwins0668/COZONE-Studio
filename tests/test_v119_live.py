"""Offline live workspace regression tests for channel browsing, matching and playback."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Signal
from PySide6.QtWidgets import QWidget

from cozone.core.live_catalog import LiveChannel
from cozone.core.live_epg import LiveEpgService
from cozone.core.live_health import LiveHealth, LiveHealthStatus, LiveHealthStore
from cozone.gui.studio.page_live import LiveHubPage
from tests.qt_helpers import qapp as shared_qapp


def _channel(key: str, name: str) -> LiveChannel:
    return LiveChannel(
        key, name, "Public broadcaster", "中国大陆", "中文", "综合频道",
        f"https://example.org/{key}.m3u8", "hls",
    )


class _Player(QWidget):
    playback_generation_changed = Signal(int)
    live_playback_started = Signal(int)
    live_playback_failed = Signal(int, str)

    def __init__(self):
        super().__init__()
        self.urls = []
        self.generation = 0

    def play_episode(self, item, route, episode, *, headers=None):
        self.urls.append(episode.url)
        self.generation += 1
        self.playback_generation_changed.emit(self.generation)
        return True

    def stop_playback(self, *, keep_fullscreen=False):
        self.generation += 1
        self.playback_generation_changed.emit(self.generation)


@pytest.fixture
def page(request, tmp_path):
    shared_qapp(request)
    host = SimpleNamespace(s=SimpleNamespace(proxy_for=lambda _: ""))
    page = LiveHubPage(
        host,
        auto_probe=False,
        health_store=LiveHealthStore(tmp_path / "health.json"),
        prefs_path=tmp_path / "prefs.json",
        epg_service=LiveEpgService(cache_path=tmp_path / "epg.json", logo_dir=tmp_path / "logos"),
    )
    page._player = _Player()
    page.stage.addWidget(page._player)
    page._connect_player()
    try:
        yield page
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()


@pytest.mark.parametrize("query", ["ZebraBroadcaster", "UniquePlaylistNote"])
def test_live_search_uses_same_fields_before_and_after_global_search(page, query):
    ch = replace(_channel("one", "第一台"), provider="ZebraBroadcaster", notes="UniquePlaylistNote")
    page.set_channels([ch, _channel("two", "第二台")])
    page.search_edit.setText(query)
    page._apply_filters()
    assert page._visible_channels == [ch]
    page.search_all_catalogs()
    assert page._visible_channels == [ch]
    assert "命中 1 个频道" in page.status_lbl.text()
    page._apply_filters(preserve_order=True, preserve_scroll=True)
    assert page._visible_channels == [ch]


def test_live_fullscreen_filter_follows_main_search_and_clear(page):
    ch = _channel("one", "CCTV-1 综合")
    page.set_channels([ch, _channel("two", "CCTV-2 财经")])
    page.search_edit.setText("cctv1")
    page._apply_filters()
    assert page._fs_search_edit.text() == "cctv1"
    assert page._visible_channels == [ch]
    page._fs_search_edit.setText("财经")
    page._apply_filters()
    assert page.search_edit.text() == "财经"
    assert page.channel_list.count() == 1
    page.show_all_channels()
    assert not page._fs_search_edit.text()
    assert page.channel_list.count() == 2


def test_live_search_and_numbered_navigation_only_use_visible_channels(page):
    first = _channel("one", "综合")
    second = _channel("two", "体育")
    now = time.time()
    for ch in (first, second):
        page.health_store.update(LiveHealth(ch.key, LiveHealthStatus.VERIFIED, now, now + 300))
    page.set_channels([first, second])
    page.search_edit.setText("体育")
    page._apply_filters()
    page.play_first_available()
    assert page._player.urls == [second.url]
    page.play_next_channel()
    page.play_previous_channel()
    assert page._player.urls == [second.url]
    page.search_edit.setText("没有这一个台")
    page._apply_filters()
    assert not page.jump_to_channel_number(1)
    page.play_next_channel()
    page.play_previous_channel()
    assert page._player.urls == [second.url]


def test_live_browsing_another_source_preserves_playback_and_clears_stopped_highlight(page):
    channel = _channel("one", "正在收看")
    page.set_channels([channel])
    page.play_channel(channel)
    player = page._player
    player.live_playback_started.emit(player.generation)
    assert page._channel_model.row_at(0).is_active
    page.set_channels([_channel("two", "其他地区")])
    assert page._current_channel is channel
    assert page._is_current_playback(player.generation)
    assert not page._channel_model.row_at(0).is_active
    assert "正在收看" in page.stage_title.text()
    page.set_channels([channel])
    assert page._channel_model.row_at(0).is_active
    page.stop_playback()
    assert not page._channel_model.row_at(0).is_active


def test_live_failed_source_is_not_retried_via_duplicate_url(page):
    first = _channel("primary", "频道A")
    duplicate = replace(first, key="duplicate", name="频道A 重复")
    next_ch = _channel("other", "频道B")
    now = time.time()
    for ch in (duplicate, next_ch):
        page.health_store.update(LiveHealth(ch.key, LiveHealthStatus.VERIFIED, now, now + 300))
    page.set_channels([first, duplicate, next_ch])
    page.auto_failover_check.setChecked(True)
    page.play_channel(first)
    player = page._player
    player.live_playback_failed.emit(player.generation, "连接失败")
    assert player.urls == [first.url, next_ch.url]


@pytest.fixture
def epg(tmp_path):
    service = LiveEpgService(cache_path=tmp_path / "guide.json", logo_dir=tmp_path / "logos")
    try:
        assert service.wait_for_cache()
        yield service
    finally:
        service.shutdown()


def _feed(name: str, cid: str = "guide") -> bytes:
    return (
        f'<tv><channel id="{cid}"><display-name>{name}</display-name></channel>'
        f'<programme channel="{cid}" start="20260101000000 +0000" stop="20260101020000 +0000">'
        f'<title>{name} 节目</title></programme></tv>'
    ).encode()


_NOW = datetime(2026, 1, 1, 1, tzinfo=timezone.utc).timestamp()


@pytest.mark.parametrize(("wanted", "other"), [
    ("CCTV-1", "CCTV-10 科教"),
    ("CCTV-13", "CCTV-1"),
    ("CCTV-5", "CCTV-5+ 体育赛事"),
    ("CCTV-5+", "CCTV-5"),
])
def test_live_epg_never_substitutes_a_different_numbered_channel(epg, wanted, other):
    assert epg.ingest_xmltv_bytes(_feed(other), now_ts=_NOW) == 1
    assert not epg.get_snapshot(_channel("target", wanted), now_ts=_NOW).matched_id


def test_live_epg_substring_miss_is_cached_then_invalidated_when_guide_arrives(epg):
    class CountingIndex(dict):
        scans = 0

        def items(self):
            self.scans += 1
            return super().items()

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

    assert epg.ingest_xmltv_bytes(_feed("Other Channel"), now_ts=_NOW) == 1
    epg._norm_index = CountingIndex(epg._norm_index)
    ch = _channel("target", "Local Sports")
    for _ in range(15):
        assert not epg.get_snapshot(ch, now_ts=_NOW).has_schedule
    assert epg._norm_index.scans <= 1
    assert epg.ingest_xmltv_bytes(_feed("Local Sports North", "sports"), now_ts=_NOW) == 1
    assert epg.get_snapshot(ch, now_ts=_NOW).matched_id == "sports"
    assert not epg.get_snapshot(ch, now_ts=_NOW + 7200).has_schedule
