"""v0.45 音乐：分享短链解析（手机/电脑客户端）+ 歌单收藏 + 增量下载。"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from cozone.core import music_playlists as MP
from cozone.core.aggregation_models import CatalogItem, DownloadOption, ProviderInfo
from cozone.core.music_favorites import PlaylistFavorites, canonical_ref, new_tracks
from cozone.core.music_playlists import Playlist
from cozone.gui.music_workspace import MusicWorkspace

SHARE = "https://c6.y.qq.com/base/fcgi-bin/u?__=JGiPkpPKqrGG"
CANON = "https://y.qq.com/n/ryqq_v2/playlist/9668913255?ADTAG=h5_share_playlist"


def test_parse_ref_canonical_forms_unchanged():
    assert MP.parse_ref("https://y.qq.com/n/ryqq/playlist/123") == ("tx", "playlist", "123")
    assert MP.parse_ref(CANON) == ("tx", "playlist", "9668913255")
    assert MP.parse_ref("https://y.qq.com/n/ryqq/albumDetail/abcdef12") == ("tx", "album", "abcdef12")
    assert MP.parse_ref("https://music.163.com/playlist?id=42") == ("wy", "playlist", "42")
    assert MP.parse_ref("qq:77") == ("tx", "playlist", "77")


def test_is_share_link_detects_mobile_and_pc_short_links():
    assert MP._is_share_link(SHARE)
    assert MP._is_share_link("https://c.y.qq.com/base/fcgi-bin/u?__=abc")
    assert MP._is_share_link("https://163cn.tv/xyz")
    assert not MP._is_share_link(CANON)
    assert not MP._is_share_link("https://music.163.com/playlist?id=42")


def test_resolve_share_link_follows_redirect(monkeypatch):
    seen = []

    def fake(url, **kw):
        seen.append(url)
        return SimpleNamespace(url=CANON, body=b"", status=200)

    monkeypatch.setattr(MP, "fetch_document", fake)
    assert MP._resolve_share_link(SHARE, proxy=None, cancel=None, timeout=10) == CANON
    assert seen == [SHARE]


def test_resolve_share_link_extracts_canonical_from_body(monkeypatch):
    html = f'<html><link rel="canonical" href="{CANON}"></html>'.encode()

    def fake(url, **kw):
        return SimpleNamespace(url=url, body=html, status=200)

    monkeypatch.setattr(MP, "fetch_document", fake)
    resolved = MP._resolve_share_link(SHARE, proxy=None, cancel=None, timeout=10)
    assert MP.parse_ref(resolved) == ("tx", "playlist", "9668913255")


def test_fetch_playlist_resolves_share_link_end_to_end(monkeypatch):
    payload = {"data": {"cdlist": [{"dissname": "收藏2", "nickname": "作者", "logo": "", "songnum": 1,
                                    "songlist": [{"songmid": "abcdef12", "songname": "歌一",
                                                  "singer": [{"name": "歌手"}], "interval": 60}]}]}}

    def fake(url, **kw):
        if url.startswith("https://c6.y.qq.com/base/fcgi-bin/u"):
            return SimpleNamespace(url=CANON, body=b"", status=200)
        if "fcg_v8_playlist_cp" in url and "id=9668913255" in url:
            return SimpleNamespace(url=url, body=json.dumps(payload).encode(), status=200)
        raise AssertionError("unexpected url " + url)

    monkeypatch.setattr(MP, "fetch_document", fake)
    playlist = MP.fetch_playlist(SHARE, timeout=20)
    assert playlist.source == "tx" and playlist.kind == "playlist"
    assert playlist.playlist_id == "9668913255" and playlist.title == "收藏2"
    assert playlist.track_count == 1 and playlist.tracks[0].title == "歌一"


def _playlist(track_ids):
    tracks = tuple(SimpleNamespace(item_id=i) for i in track_ids)
    return SimpleNamespace(source="tx", kind="playlist", playlist_id="9", title="T",
                           creator="C", cover_url="", tracks=tracks)


def test_favorites_roundtrip_dedupe_and_incremental(tmp_path):
    store = PlaylistFavorites(tmp_path)
    assert store.list() == ()
    fav = store.add(_playlist(["a", "b"]))
    assert fav.key == "tx:playlist:9" and fav.ref == canonical_ref("tx", "playlist", "9")
    assert store.get(fav.key).title == "T"
    # 增量：未下载过 -> 全部
    assert [t.item_id for t in new_tracks(fav, _playlist(["a", "b", "c"]))] == ["a", "b", "c"]
    store.mark_downloaded(fav.key, ["a", "b"])
    fav2 = store.get(fav.key)
    assert [t.item_id for t in new_tracks(fav2, _playlist(["a", "b", "c"]))] == ["c"]
    # 重新收藏同 key 保留已下载记录
    store.add(_playlist(["a", "b", "c"]))
    assert set(store.get(fav.key).downloaded) == {"a", "b"}
    # 持久化 roundtrip
    reloaded = PlaylistFavorites(tmp_path)
    assert set(reloaded.get(fav.key).downloaded) == {"a", "b"}
    reloaded.remove(fav.key)
    assert PlaylistFavorites(tmp_path).list() == ()


def test_favorites_corrupt_file_fails_closed(tmp_path):
    (tmp_path / "music_playlist_favorites.json").write_bytes(b"{bad")
    store = PlaylistFavorites(tmp_path)
    assert store.list() == ()
    store.add(_playlist(["a"]))
    assert len(store.list()) == 1


# ---- GUI：收藏按钮 / 增量批量 / 下载归属 ----
@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class _Controller(QObject):
    search_finished = Signal(int, object)
    detail_finished = Signal(int, object, object)
    failed = Signal(int, str)

    def __init__(self):
        super().__init__()
        self.kind, self.generation, self.proxy, self.registry = "music", 0, None, None
        self.provider_infos = (ProviderInfo("qing_tx", "小Q源", "music"),)

    def search(self, *a, **k):
        self.generation += 1
        return self.generation

    def detail(self, *a, **k):
        self.generation += 1
        return self.generation

    def cancel(self):
        self.generation += 1

    def close(self):
        pass


def _tx_playlist():
    tracks = tuple(CatalogItem("qing_tx", f"mid{i:04d}", "music", f"歌{i}", creators=("歌手",))
                   for i in range(3))
    return Playlist("tx", "playlist", "9", "收藏2", "作者", "", "", 3, tracks)


def test_gui_favorite_save_enabled_and_incremental_batch(app, monkeypatch):
    page = MusicWorkspace(controller=_Controller(), confirm_downloads=lambda selection: True)
    page.covers.request = lambda url, **kwargs: None
    playlist = _tx_playlist()
    page._enter_playlist(playlist)
    assert page.favorite_save_button.isEnabled()

    fav = page.favorites.add(playlist)
    page._favorite_active_key = fav.key
    page.favorites.mark_downloaded(fav.key, [playlist.tracks[0].item_id, playlist.tracks[1].item_id])

    started = []
    monkeypatch.setattr(page.batch_resolver, "start", lambda items, **kw: started.append(list(items)))
    page._favorite_pending_download = "new"
    page._maybe_favorite_download(playlist)
    assert [i.item_id for i in started[-1]] == [playlist.tracks[2].item_id]
    page._batch_active = False
    page._favorite_pending_download = "all"
    page._maybe_favorite_download(playlist)
    assert len(started[-1]) == 3

    # 下载成功后归属到当前收藏的已下载集合
    page._batch_active = True
    option = DownloadOption("qing_tx", playlist.tracks[2].item_id, "opt", format="mp3",
                            mime="audio/mpeg", availability="public", url="https://example.org/a.mp3")
    assert page._on_batch_resolved(playlist.tracks[2], option) is None
    assert playlist.tracks[2].item_id in page.favorites.get(fav.key).downloaded
    page.close_workspace()
