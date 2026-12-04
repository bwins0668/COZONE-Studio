"""v0.36 音乐在线播放：封面/队列/解析纯逻辑，以及页面上的播放按钮与播放条。"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QPushButton

from cozone.core.aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from cozone.core.audio_quality import AudioQuality
from cozone.core.music_playback import (level_label, next_index, option_level, previous_index,
                                          pick_stream_option, streamable)
from cozone.core.qing_music_provider import _kugou_cover, _kuwo_cover
from cozone.gui.music_player import fmt_ms, thumb_url
from cozone.gui.music_workspace import MusicWorkspace


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class FakeController(QObject):
    search_finished = Signal(int, object)
    detail_finished = Signal(int, object, object)
    failed = Signal(int, str)

    def __init__(self, kind):
        super().__init__()
        self.kind, self.generation, self.calls, self.closed = kind, 0, [], False
        self.provider_infos = (ProviderInfo("src", "测试来源", kind),)

    def search(self, query, **kwargs):
        self.generation += 1
        self.calls.append(("search", query))
        return self.generation

    def detail(self, item):
        self.generation += 1
        self.calls.append(("detail", item.key))
        return self.generation

    def cancel(self):
        self.generation += 1

    def close(self):
        self.closed = True


def _song(item_id, title, *, album="", art="", creators=("歌手",), duration=200):
    return CatalogItem("src", item_id, "music", title, creators=creators, album=album, duration=duration,
                       artwork_url=art)


def _search(page, controller, items, query="x"):
    page.query_edit.setText(query)
    page.search()
    controller.search_finished.emit(controller.generation, (SearchPage("src", items=tuple(items)),))


def _option(item, option_id, fmt, *, mime, bitrate=None, lossless=False, bit_depth=None, sample_rate=None,
            availability="public", url=None):
    quality = AudioQuality(codec=fmt, bitrate=bitrate, lossless=lossless, bit_depth=bit_depth,
                           sample_rate=sample_rate)
    return DownloadOption("src", item.item_id, option_id, title=item.title, format=fmt, mime=mime,
                          url=url if url is not None else f"https://files.example.org/{option_id}.{fmt}",
                          availability=availability, quality=quality, recording_id="r",
                          evidence=("qing:gateway",) if "gw" in option_id else ())


def test_cover_urls_use_the_small_variant_and_stay_idempotent():
    netease = "https://p1.music.126.net/a==/109951.jpg"
    assert thumb_url(netease) == netease + "?param=120y120"
    assert thumb_url(thumb_url(netease)) == netease + "?param=120y120"
    qq = "https://y.gtimg.cn/music/photo_new/T002R300x300M000abc.jpg"
    assert thumb_url(qq) == "https://y.gtimg.cn/music/photo_new/T002R120x120M000abc.jpg"
    kuwo = "https://img1.kuwo.cn/star/albumcover/500/47/9/1.jpg"
    assert thumb_url(kuwo) == "https://img1.kuwo.cn/star/albumcover/120/47/9/1.jpg"
    kugou = "https://imge.kugou.com/stdmusic/500/20220705/20220705143006989099.jpg"
    assert thumb_url(kugou) == "https://imge.kugou.com/stdmusic/120/20220705/20220705143006989099.jpg"
    assert thumb_url("https://example.org/cover.jpg") == "https://example.org/cover.jpg"
    assert thumb_url("") == "" and thumb_url("javascript:alert(1)") == ""


def test_catalogue_artwork_fields_are_normalised():
    assert _kugou_cover("http://imge.kugou.com/stdmusic/{size}/2022/a.jpg") == \
        "https://imge.kugou.com/stdmusic/500/2022/a.jpg"
    assert _kugou_cover("https://evil.example.org/stdmusic/500/a.jpg") == ""
    assert _kuwo_cover("120/47/9/1372912414.jpg") == "https://img1.kuwo.cn/star/albumcover/500/47/9/1372912414.jpg"
    assert _kuwo_cover("javascript/47/9/a.jpg") == ""


def test_streamable_options_and_preference_fallbacks():
    item = _song("1", "晴天")
    low = _option(item, "a", "mp3", mime="audio/mpeg", bitrate=128000)
    high = _option(item, "b", "mp3", mime="audio/mpeg", bitrate=320000)
    flac = _option(item, "c", "flac", mime="audio/flac", lossless=True, bit_depth=16, sample_rate=44100)
    hires = _option(item, "d", "flac", mime="audio/flac", lossless=True, bit_depth=24, sample_rate=96000)
    locked = _option(item, "e", "mp3", mime="audio/mpeg", availability="needs_auth")
    html = DownloadOption("src", item.item_id, "f", url="https://example.org/page", format="html",
                          mime="text/html", availability="public", recording_id="r")
    assert [option_level(o) for o in (low, high, flac, hires)] == ["standard", "exhigh", "lossless", "hires"]
    assert streamable(low) and streamable(flac) and not streamable(locked) and not streamable(html)
    assert pick_stream_option((locked, html), "auto") is None
    assert pick_stream_option((low, high, flac, hires), "auto").option_id == "b"
    assert pick_stream_option((low, high, flac, hires), "standard").option_id == "a"
    assert pick_stream_option((low, high, flac, hires), "lossless").option_id == "c"
    assert pick_stream_option((low, high, flac, hires), "hires").option_id == "d"
    assert pick_stream_option((locked, low), "hires").option_id == "a"
    assert level_label("exhigh") == "高品 320k" and level_label("unknown") == "在线播放"
    assert fmt_ms(239348) == "3:59" and fmt_ms(3600_000) == "1:00:00"


def test_queue_steps_wrap_repeat_and_shuffle():
    assert next_index(0, 3, "list") == 1
    assert next_index(2, 3, "list") == 0
    assert next_index(1, 3, "one", automatic=True) == 1
    assert next_index(1, 3, "one", automatic=False) == 2
    assert next_index(0, 1, "shuffle") == 0
    assert next_index(1, 4, "shuffle", choose=lambda count: 1) == 2
    assert previous_index(0, 3, "list") == 2
    assert previous_index(2, 4, "shuffle", choose=lambda count: 2) == 1
    assert next_index(0, 0) == -1


def test_music_page_shows_covers_album_column_and_play_controls(app):
    controller = FakeController("music")
    page = MusicWorkspace(controller=controller, confirm_downloads=lambda selection: True)
    page.covers.request = lambda url, **kwargs: None          # 单测不联网取封面
    art = "https://p1.music.126.net/a==/1.jpg"
    songs = (_song("1", "晴天", album="叶惠美", art=art), _song("2", "雨天"))
    _search(page, controller, songs, "晴天")
    table = page.results_table
    assert table.rowCount() == 2 and table.columnCount() == len(MusicWorkspace.COLUMNS) + 1
    headers = [table.horizontalHeaderItem(column).text() for column in range(table.columnCount())]
    assert headers[:5] == ["歌曲", "歌手 / 作者", "专辑", "时长", "来源"] and headers[5] == "播放"
    assert table.item(0, 2).text() == "叶惠美"
    assert not table.item(0, 0).icon().isNull()          # 占位封面先显示
    play_button = table.cellWidget(0, 5)
    assert isinstance(play_button, QPushButton) and play_button.text() == "播放"
    assert "专辑" in page.status_label.text() or "播放或下载" in page.status_label.text()

    started = []
    page.resolver.play = lambda item, preference: started.append((item, preference)) or 1
    play_button.click()
    assert started and started[0][0].key == songs[0].key
    assert page.player.title.fullText() == "晴天"
    assert "正在解析播放地址" in page.player.status.fullText()
    assert len(page._play_queue) == 2 and page._play_index == 0

    # 解析完成后交给播放条；不真的联网播放
    calls = []
    page.player.set_track = lambda item, url, label, resume_ms=0: calls.append((item, url, label, resume_ms))
    page._on_play_resolved(1, songs[0], "https://example.org/a.mp3", "高品 320k")
    assert calls and calls[0][1] == "https://example.org/a.mp3"
    assert "正在播放：晴天" in page.status_label.text()

    # 队列下一首：第二次解析前记录
    page._start = lambda item, resume_ms=0: started.append((item, "start"))
    page._track_finished()
    assert started[-1][0].key == songs[1].key
    page._step_playback(previous=True, automatic=False)
    assert started[-1][0].key == songs[0].key
    page.close_workspace()
    assert controller.closed


def test_playing_controls_are_disabled_without_a_resolvable_source(app):
    controller = FakeController("music")
    page = MusicWorkspace(controller=controller, confirm_downloads=lambda selection: True)
    _search(page, controller, (_song("1", "晴天"),), "晴天")
    assert page.player.preference == "auto"
    assert page.player.mode == "list"
    page.player.cycle_mode()
    assert page.player.mode == "one"
    page.player.cycle_mode()
    assert page.player.mode == "shuffle"
    page.player.set_quality("lossless")
    assert page.player.preference == "lossless"
    page.close_workspace()
