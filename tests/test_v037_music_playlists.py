"""v0.37 歌单/专辑解析：链接识别、四类接口、QQ/网易云条目，以及页面里选歌下载。"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QItemSelectionModel, QObject, Signal
from PySide6.QtWidgets import QAbstractItemView, QApplication

import cozone.core.music_playlists as playlists
from cozone.core.aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from cozone.core.audio_quality import AudioQuality
from cozone.core.music_playback import QING_SOURCES, option_from_url, resolve_download_option
from cozone.core.music_playlists import Playlist, PlaylistError, fetch_playlist, parse_ref
from cozone.gui.music_workspace import MusicWorkspace


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _wy_song(identity, title, artists=("歌手",), album="专辑", ms=200000):
    return dict(id=identity, name=title, ar=[dict(name=name) for name in artists],
                al=dict(name=album, picUrl=f"http://p1.music.126.net/{identity}.jpg"), dt=ms)


def _qq_song(mid, title, artists=("歌手",), album="专辑", seconds=200):
    return dict(songmid=mid, songname=title, singer=[dict(name=name) for name in artists],
                album=dict(name=album, mid="002eFUFm2XYZ7z"), interval=seconds)


def test_parse_ref_accepts_links_and_prefixes():
    assert parse_ref("https://music.163.com/playlist?id=3778678") == ("wy", "playlist", "3778678")
    assert parse_ref("https://music.163.com/#/album?id=376083836") == ("wy", "album", "376083836")
    assert parse_ref("https://y.music.163.com/m/playlist?id=123") == ("wy", "playlist", "123")
    assert parse_ref("https://y.qq.com/n/ryqq/playlist/7707261125") == ("tx", "playlist", "7707261125")
    assert parse_ref("https://y.qq.com/n/ryqq/albumDetail/002eFUFm2XYZ7z") == ("tx", "album", "002eFUFm2XYZ7z")
    assert parse_ref("wy:123") == ("wy", "playlist", "123")
    assert parse_ref("wyalbum:123") == ("wy", "album", "123")
    assert parse_ref("qq:7707261125") == ("tx", "playlist", "7707261125")
    assert parse_ref("qqalbum:002eFUFm2XYZ7z") == ("tx", "album", "002eFUFm2XYZ7z")
    for bad in ("", "https://example.org/playlist?id=1", "wy:", "qq:abc", "qqalbum:short"):
        with pytest.raises(PlaylistError):
            parse_ref(bad)


def test_netease_playlist_metadata_and_missing_track_completion(monkeypatch):
    calls = []

    def fake(url, **_kwargs):
        calls.append(url)
        if "song/detail" in url:
            return {"songs": [_wy_song(3, "第三首")]}
        return {"playlist": {
            "name": "测试歌单", "coverImgUrl": "http://p1.music.126.net/cover.jpg",
            "creator": {"nickname": "作者"}, "description": "说明", "trackCount": 3,
            "tracks": [_wy_song(1, "第一首"), _wy_song(2, "第二首")],
            "trackIds": [{"id": 1}, {"id": 2}, {"id": 3}],
        }}

    monkeypatch.setattr(playlists, "_fetch_json", fake)
    result = fetch_playlist("wy:123")
    assert result.source == "wy" and result.kind == "playlist"
    assert result.title == "测试歌单" and result.creator == "作者"
    assert result.cover_url == "https://p1.music.126.net/cover.jpg"
    assert [item.title for item in result.tracks] == ["第一首", "第二首", "第三首"]
    assert result.tracks[0].duration == 200 and result.tracks[0].provider_id == "qing_wy"
    assert result.tracks[0].artwork_url.startswith("https://p1.music.126.net/")
    assert any("song/detail" in url for url in calls)


def test_netease_album_and_private_playlist_errors(monkeypatch):
    def fake(url, **_kwargs):
        if "/api/v6/playlist/detail" in url:
            return {"playlist": None}
        return {"album": {"name": "专辑名", "picUrl": "https://p1.music.126.net/a.jpg",
                          "artists": [{"name": "歌手"}], "size": 1, "description": "介绍"},
                "songs": [_wy_song(11, "专辑曲")]}

    monkeypatch.setattr(playlists, "_fetch_json", fake)
    result = fetch_playlist("wyalbum:456")
    assert result.kind == "album" and result.title == "专辑名" and result.creator == "歌手"
    assert result.tracks[0].title == "专辑曲" and result.tracks[0].album == "专辑"
    with pytest.raises(PlaylistError, match="私密|不存在"):
        fetch_playlist("wy:999")


def test_qq_playlist_and_album(monkeypatch):
    def fake(url, **_kwargs):
        if "fcg_v8_playlist_cp" in url:
            return {"data": {"cdlist": [{
                "dissname": "QQ歌单", "nickname": "QQ作者", "logo": "http://qpic.y.qq.com/cover.jpg",
                "desc": "说明", "songnum": 2,
                "songlist": [_qq_song("002xTzGb2UBQRk", "你的"), _qq_song("003O5GaP1SYe94", "牛仔很忙")],
            }]}}
        return {"data": {"name": "我很忙", "singername": "周杰伦", "mid": "002eFUFm2XYZ7z",
                         "desc": "专辑说明", "list": [_qq_song("003O5GaP1SYe94", "牛仔很忙")]}}

    monkeypatch.setattr(playlists, "_fetch_json", fake)
    playlist = fetch_playlist("qq:7707261125")
    assert playlist.title == "QQ歌单" and playlist.creator == "QQ作者" and playlist.track_count == 2
    assert playlist.cover_url == "https://qpic.y.qq.com/cover.jpg"
    assert playlist.tracks[0].provider_id == "qing_tx" and playlist.tracks[0].duration == 200
    album = fetch_playlist("qqalbum:002eFUFm2XYZ7z")
    assert album.kind == "album" and album.title == "我很忙" and album.creator == "周杰伦"
    assert album.cover_url.endswith("M000002eFUFm2XYZ7z.jpg")


def test_playlist_deduplicates_and_caps_tracks():
    item = CatalogItem("qing_wy", "1", "music", "同名")
    result = playlists._playlist("wy", "playlist", "1", "歌单", "作者", "", "", 1, (item, item))
    assert result.track_count == 1 and result.truncated is False
    many = tuple(CatalogItem("qing_wy", str(index), "music", f"歌{index}") for index in range(playlists.MAX_TRACKS + 5))
    capped = playlists._playlist("wy", "playlist", "1", "大歌单", "", "", "", len(many), many)
    assert capped.track_count == playlists.MAX_TRACKS and capped.truncated is True


def test_option_from_url_and_qq_gateway_source():
    item = CatalogItem("qing_tx", "002xTzGb2UBQRk", "music", "你的")
    assert QING_SOURCES["qing_tx"] == "qq"
    option = option_from_url(item, "https://m.qqmusic.qq.com/F000.flac", "lossless", "qq")
    assert option.format == "FLAC" and option.mime == "audio/flac" and option.quality.lossless is True
    low = option_from_url(item, "https://m.qqmusic.qq.com/F000.mp3", "lossless", "qq")
    assert low.format == "MP3" and low.quality.lossless is False and low.quality.label == "MP3"
    assert option_from_url(item, "https://example.org/a.unknownext", "standard", "qq") is None

    seen = []

    class Gateway:
        def resolve(self, source, rid, level, **_kwargs):
            seen.append((source, rid, level))
            if level != "lossless":
                raise ValueError("该档位没有")
            return {"url": "https://m.qqmusic.qq.com/F000.flac"}

    option = resolve_download_option(item, "lossless", Gateway(), timeout=5)
    assert option.format == "FLAC" and seen[0][0] == "qq"


class FakeController(QObject):
    search_finished = Signal(int, object)
    detail_finished = Signal(int, object, object)
    failed = Signal(int, str)

    def __init__(self, kind="music"):
        super().__init__()
        self.kind, self.generation, self.calls, self.closed = kind, 0, [], False
        self.provider_infos = (ProviderInfo("qing_wy", "小云源", kind),)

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


def _page(controller):
    page = MusicWorkspace(controller=controller, confirm_downloads=lambda selection: True)
    page.show()
    return page


def test_music_page_loads_playlist_selects_tracks_and_batches(app):
    controller = FakeController()
    page = _page(controller)
    page.covers.request = lambda url, **kwargs: None
    # 先有一批搜索结果，退出歌单时要能恢复
    page.query_edit.setText("晴天")
    page.search()
    song = CatalogItem("qing_wy", "9", "music", "晴天", creators=("周杰伦",))
    controller.search_finished.emit(controller.generation, (SearchPage("qing_wy", items=(song,)),))

    loaded = []
    page.playlist_loader.load = lambda text, timeout=25: loaded.append(text) or 1
    page.playlist_edit.setText("https://music.163.com/playlist?id=123")
    page.playlist_button.click()
    assert loaded == ["https://music.163.com/playlist?id=123"]
    # v0.44 审计 P1：解析中按钮变为可点击的“取消解析”（原契约是禁用+“解析中…”）。
    assert page.playlist_button.text() == "取消解析" and page.playlist_button.isEnabled()

    tracks = tuple(CatalogItem("qing_wy", str(index), "music", f"歌{index}", creators=("歌手",))
                   for index in range(3))
    playlist = Playlist("wy", "playlist", "123", "测试歌单", "作者", "", "", 3, tracks)
    page._on_playlist_loaded(1, playlist)
    assert page.playlist_button.text() == "解析歌单/专辑" and page.playlist_button.isEnabled()
    assert page._playlist_mode and page.results_table.rowCount() == 3
    assert page.results_table.horizontalHeaderItem(len(page.COLUMNS)).text() == "下载"
    assert "测试歌单" in page.playlist_label.text() and "作者" in page.playlist_label.text()
    assert page.results_table.selectionMode() == QAbstractItemView.SelectionMode.ExtendedSelection
    assert page._playlist_info.isVisible() and page.playlist_back.isVisible()

    model = page.results_table.model()
    selection = page.results_table.selectionModel()
    for row in (0, 2):
        selection.select(model.index(row, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
    assert page.batch_button.text() == "下载选中（2）" and page.batch_button.isEnabled()

    started = []
    page.batch_resolver.start = lambda items, preference="lossless": started.append((tuple(items), preference))
    page.batch_button.click()
    assert started and [item.title for item in started[0][0]] == ["歌0", "歌2"]
    assert page._batch_active and not page.batch_button.isEnabled()

    emitted = []
    page.download_requested.connect(emitted.append)
    option = DownloadOption("qing_wy", "0", "batch-lossless", title="歌0", url="https://example.org/a.flac",
                            format="FLAC", mime="audio/flac", quality=AudioQuality(codec="flac", lossless=True),
                            availability="public", recording_id="gw:wy:0")
    page._on_batch_resolved(tracks[0], option)
    page._on_batch_failed(tracks[2], "该曲目没有完整文件")
    page._on_batch_finished(1, 1)
    assert emitted == [(tracks[0], option)]
    assert not page._batch_active and "已加入 1 首" in page.status_label.text()

    page.exit_playlist()
    assert not page._playlist_mode and not page._playlist_info.isVisible()
    assert page.results_table.rowCount() == 1 and page.results_table.item(0, 0).text() == "晴天"
    page.close_workspace()
    assert controller.closed


def test_playlist_loader_failure_is_reported(app):
    controller = FakeController()
    page = _page(controller)
    page.playlist_loader.load = lambda text, timeout=25: 1
    page.playlist_edit.setText("qq:1")
    page.playlist_button.click()
    page._on_playlist_failed(1, "歌单不存在、未公开")
    assert "解析失败" in page.status_label.text() and page.playlist_button.isEnabled()
    page.close_workspace()
