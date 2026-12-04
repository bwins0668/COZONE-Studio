"""v0.44 音乐模块审计 P1 回归。

覆盖：歌单解析的累计 deadline 与取消语义、解析中搜索的竞态（迟到结果不劫持视图）、
“取消解析”按钮、网关直链缓存 60s TTL / invalidate / fresh 重解析、播放失败→重解析
一次→按播放模式步进、worker 生命周期走 qthreads.release、CoverCache 三块记忆有界。
全部离线：fake 传输 / fake 网关 / fake player，沿用 test_v037 的 FakeController 模式。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import base64
import json
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtNetwork import QNetworkReply
from PySide6.QtWidgets import QApplication

import cozone.core.music_playlists as playlists
import cozone.core.qing_gateway as qing_gateway
import cozone.gui.music_playlist_loader as loader_mod
import cozone.gui.music_player as player_mod
from cozone.core.aggregation_models import CatalogItem, ProviderInfo, SearchPage
from cozone.core.music_playlists import Playlist, PlaylistError, fetch_playlist
from cozone.core.qing_gateway import QingGateway
from cozone.gui import qthreads
from cozone.gui.music_player import CoverCache, PlaybackResolver, resolve_playback
from cozone.gui.music_playlist_loader import BatchDownloadResolver, PlaylistLoader
from cozone.gui.music_workspace import MusicWorkspace


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _wy_song(identity, title, artists=("歌手",), album="专辑", ms=200000):
    return dict(id=identity, name=title, ar=[dict(name=name) for name in artists],
                al=dict(name=album, picUrl=f"http://p1.music.126.net/{identity}.jpg"), dt=ms)


def _playlist(tracks, title="测试歌单", identifier="123"):
    return Playlist("wy", "playlist", identifier, title, "作者", "", "", len(tracks), tuple(tracks))


def _doc(payload):
    """fetch_document 的传输层响应：status + body 字节。"""
    return SimpleNamespace(status=200, body=json.dumps(payload).encode("utf-8"))


# ---- 1/2. 歌单解析：累计 deadline 与取消语义 ----------------------------------------

def test_playlist_timeout_budget_is_shared_across_batches(monkeypatch):
    """每个请求拿到的都是当前剩余预算；总 deadline 一到就停，不再按首批预算续命。"""
    clock = [1000.0]
    monkeypatch.setattr(playlists.time, "monotonic", lambda: clock[0])
    seen = []

    def fake_fetch(url, **kwargs):
        seen.append(kwargs["timeout"])
        clock[0] += 3.0                      # 每个慢请求吃掉 3 秒
        if "song/detail" in url:
            return _doc({"songs": []})
        return _doc({"playlist": {"name": "大歌单", "tracks": [_wy_song(1, "第一首")],
                                  "trackIds": [{"id": i} for i in range(1, 800)], "trackCount": 799}})

    monkeypatch.setattr(playlists, "fetch_document", fake_fetch)
    with pytest.raises(PlaylistError, match="超时"):
        fetch_playlist("wy:123", timeout=10)
    # 旧实现会把首批的 10 秒预算重复用于每个 batch；新实现逐次递减并在预算耗尽时停下。
    assert seen == [10.0, 7.0, 4.0]


def test_playlist_batches_finish_within_shared_budget(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(playlists.time, "monotonic", lambda: clock[0])
    seen = []
    extra = [0]

    def fake_fetch(url, **kwargs):
        seen.append(kwargs["timeout"])
        clock[0] += 1.0
        if "song/detail" in url:
            extra[0] += 1
            return _doc({"songs": [_wy_song(100 + extra[0], f"补全{extra[0]}")]})
        return _doc({"playlist": {"name": "歌单", "tracks": [_wy_song(1, "第一首")],
                                  "trackIds": [{"id": i} for i in range(1, 601)], "trackCount": 600}})

    monkeypatch.setattr(playlists, "fetch_document", fake_fetch)
    result = fetch_playlist("wy:123", timeout=20)
    assert seen == [20.0, 19.0, 18.0, 17.0]
    assert result.track_count == 4


def test_album_cancel_reraises_without_legacy_retry(monkeypatch):
    """取消不是接口失败：网易云专辑不得借“旧接口回落”再发一次请求。"""
    calls = []

    class MediaCancelled(Exception):
        pass

    def fake_fetch(url, **kwargs):
        calls.append(url)
        raise MediaCancelled("用户取消")

    monkeypatch.setattr(playlists, "fetch_document", fake_fetch)
    assert issubclass(playlists.PlaylistCancelled, PlaylistError)
    with pytest.raises(playlists.PlaylistCancelled, match="已取消解析"):
        fetch_playlist("wyalbum:456")
    assert len(calls) == 1


def test_cancel_between_batches_stops_immediately(monkeypatch):
    state = {"cancel": False}

    def fake_fetch(url, **kwargs):
        if "song/detail" in url:
            state["cancel"] = True           # 用户在第一批补全期间取消
            return _doc({"songs": []})
        return _doc({"playlist": {"name": "歌单", "tracks": [_wy_song(1, "第一首")],
                                  "trackIds": [{"id": i} for i in range(1, 401)]}})

    monkeypatch.setattr(playlists, "fetch_document", fake_fetch)
    with pytest.raises(playlists.PlaylistCancelled):
        fetch_playlist("wy:123", cancel=lambda: state["cancel"])


# ---- 4. 网关缓存：60s TTL、invalidate、fresh ----------------------------------------

class _FakeResponse:
    def __init__(self, payload, status=200):
        self._body = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self, amount=-1):
        return self._body if amount is None or amount < 0 else self._body[:amount]

    def close(self):
        pass


class _FakeOpener:
    def __init__(self):
        self.calls = []
        self.url = "https://cdn.example.test/a.mp3"

    def open(self, request, timeout=None):
        path = request.selector
        self.calls.append(path)
        if path.endswith("/gateway/ticket"):
            return _FakeResponse({"ticket": "ticket-1", "expiresAt": int((time.time() + 3600) * 1000)})
        return _FakeResponse({"code": 0, "data": {"url": self.url}})

    def resolve_count(self):
        return sum(1 for path in self.calls if path.endswith("/music/resolve-url"))


def test_gateway_cache_invalidate_and_fresh_resolve():
    opener = _FakeOpener()
    gateway = QingGateway(opener=opener)
    assert gateway.resolve("wy", "123", "standard")["url"] == opener.url
    assert opener.resolve_count() == 1
    gateway.resolve("wy", "123", "standard")                     # 命中缓存，不再请求
    assert opener.resolve_count() == 1
    gateway.invalidate("wy", "123", "standard")
    gateway.resolve("wy", "123", "standard")                     # 失效后重新解析
    assert opener.resolve_count() == 2
    gateway.resolve("wy", "123", "standard", fresh=True)         # fresh 绕过缓存
    assert opener.resolve_count() == 3
    gateway.resolve("wy", "123", "exhigh")
    assert opener.resolve_count() == 4
    gateway.invalidate("wy", "123")                              # 不带 level：清掉该曲全部档位
    gateway.resolve("wy", "123", "exhigh")
    assert opener.resolve_count() == 5
    gateway.resolve("wy", "123", "standard")
    assert opener.resolve_count() == 6


def test_gateway_cache_ttl_is_60_seconds(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(qing_gateway.time, "time", lambda: now[0])
    assert qing_gateway.CACHE_TTL_S == 60
    opener = _FakeOpener()
    gateway = QingGateway(opener=opener)
    gateway.resolve("wy", "123", "standard")
    gateway.resolve("wy", "123", "standard")
    assert opener.resolve_count() == 1
    now[0] += 59                                                 # 60 秒内仍命中
    gateway.resolve("wy", "123", "standard")
    assert opener.resolve_count() == 1
    now[0] += 2                                                  # 过期后必须重新解析
    gateway.resolve("wy", "123", "standard")
    assert opener.resolve_count() == 2


def test_resolve_playback_passes_fresh_to_gateway():
    class Gateway:
        def __init__(self):
            self.calls = []

        def resolve(self, source, rid, level, *, cancel=None, timeout=12, fresh=False):
            self.calls.append(fresh)
            return {"url": "https://cdn.example.test/a.mp3"}

    item = CatalogItem("qing_wy", "123", "music", "歌")
    fresh_gateway = Gateway()
    url, _label = resolve_playback(item, "auto", {}, fresh_gateway, fresh=True)
    assert url == "https://cdn.example.test/a.mp3" and fresh_gateway.calls == [True]
    plain_gateway = Gateway()
    resolve_playback(item, "auto", {}, plain_gateway)
    assert plain_gateway.calls == [False]


def test_playback_resolver_fresh_invalidates_and_releases_worker(app, monkeypatch):
    released = []
    real_release = loader_mod.release

    def spy(worker):
        released.append(worker)
        return real_release(worker)

    monkeypatch.setattr(player_mod, "release", spy)

    class Gateway:
        def __init__(self):
            self.invalidated = []
            self.fresh = []

        def invalidate(self, source, rid, level=None):
            self.invalidated.append((source, rid, level))

        def resolve(self, source, rid, level, *, cancel=None, timeout=12, fresh=False):
            self.fresh.append(fresh)
            return {"url": "https://cdn.example.test/a.mp3"}

    gateway = Gateway()
    resolver = PlaybackResolver(gateway_factory=lambda proxy: gateway)
    events = []
    resolver.resolved.connect(lambda request, item, url, label: events.append((request, url)))
    resolver.failed.connect(lambda request, message: events.append(("failed", message)))
    item = CatalogItem("qing_wy", "123", "music", "歌")
    request = resolver.play(item, "auto", fresh=True)
    assert _wait_until(lambda: events), "resolver 没有发出结果信号"
    assert events[0][0] == request and events[0][1] == "https://cdn.example.test/a.mp3"
    assert gateway.invalidated == [("wy", "123", None)]
    assert gateway.fresh == [True]
    assert len(released) == 1 and isinstance(released[0], qthreads.FnWorker)
    resolver.close()


# ---- 5. worker 生命周期：release 而不是 deleteLater / 丢引用 -------------------------

def test_playlist_loader_done_releases_worker(app, monkeypatch):
    released = []
    real_release = loader_mod.release

    def spy(worker):
        released.append(worker)
        return real_release(worker)

    monkeypatch.setattr(loader_mod, "release", spy)
    loader = PlaylistLoader(fetcher=lambda text, **kwargs: _playlist([CatalogItem("qing_wy", "1", "music", "歌")]))
    events = []
    loader.loaded.connect(lambda request, result: events.append((request, result)))
    loader.failed.connect(lambda request, message: events.append(("failed", message)))
    request = loader.load("wy:1")
    assert _wait_until(lambda: events), "loader 没有发出结果信号"
    assert events[0][0] == request and events[0][1].track_count == 1
    assert len(released) == 1 and isinstance(released[0], qthreads.FnWorker)
    loader.close()


def test_batch_resolver_releases_finished_workers(app, monkeypatch):
    released = []
    real_release = loader_mod.release

    def spy(worker):
        released.append(worker)
        return real_release(worker)

    monkeypatch.setattr(loader_mod, "release", spy)

    class Gateway:
        def resolve(self, source, rid, level, *, cancel=None, timeout=12, fresh=False):
            return {"url": "https://cdn.example.test/a.mp3"}

    resolver = BatchDownloadResolver(gateway_factory=lambda proxy: Gateway())
    events = []
    resolver.finished.connect(lambda ok, failed: events.append((ok, failed)))
    items = [CatalogItem("qing_wy", str(i), "music", f"歌{i}") for i in range(3)]
    resolver.start(items)
    assert _wait_until(lambda: events), "批量解析没有结束"
    assert events == [(3, 0)]
    assert len(released) == 3 and all(isinstance(worker, qthreads.FnWorker) for worker in released)
    resolver.close()


# ---- 3. 页面：解析中搜索竞态、取消解析按钮、请求号校验 -------------------------------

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
    page.covers.request = lambda url, **kwargs: None
    page.show()
    return page


def _search(page, controller, items, query="x"):
    page.query_edit.setText(query)
    page.search()
    controller.search_finished.emit(controller.generation, (SearchPage("qing_wy", items=tuple(items)),))


def test_search_during_parse_cancels_and_late_result_cannot_hijack(app):
    controller = FakeController()
    page = _page(controller)
    song = CatalogItem("qing_wy", "9", "music", "晴天", creators=("周杰伦",))
    _search(page, controller, (song,), "晴天")
    assert page.results_table.rowCount() == 1

    cancelled = []
    page.playlist_loader.load = lambda text, timeout=25: 7
    page.playlist_loader.cancel = lambda: cancelled.append(True)
    page.playlist_edit.setText("wy:123")
    page.playlist_button.click()
    assert page._pending_playlist and page._playlist_request == 7
    assert page.playlist_button.text() == "取消解析" and page.playlist_button.isEnabled()

    page.query_edit.setText("雨天")
    page.search()                                   # 解析中搜索：必须取消解析
    assert cancelled == [True]
    assert not page._pending_playlist
    assert page.playlist_button.text() == "解析歌单/专辑" and page.playlist_button.isEnabled()

    late = _playlist([CatalogItem("qing_wy", "1", "music", "歌1")], title="迟到歌单")
    page._on_playlist_loaded(7, late)               # 迟到结果不得劫持搜索视图
    page._on_playlist_failed(7, "迟到的失败")
    assert not page._playlist_mode and page.results_table.rowCount() == 0
    rain = CatalogItem("qing_wy", "10", "music", "雨天")
    controller.search_finished.emit(controller.generation, (SearchPage("qing_wy", items=(rain,)),))
    assert page.results_table.rowCount() == 1 and page.results_table.item(0, 0).text() == "雨天"
    page.close_workspace()


def test_late_result_cannot_hijack_a_newer_parse_request(app):
    controller = FakeController()
    page = _page(controller)
    counter = iter(range(1, 100))
    page.playlist_loader.load = lambda text, timeout=25: next(counter)
    page.playlist_edit.setText("wy:1")
    page.playlist_button.click()                    # 请求 1
    page.query_edit.setText("歌")
    page.search()                                   # 取消请求 1
    page.playlist_edit.setText("wy:2")
    page.playlist_button.click()                    # 请求 2
    assert page._playlist_request == 2
    page._on_playlist_loaded(1, _playlist([CatalogItem("qing_wy", "1", "music", "旧歌")], title="旧歌单"))
    assert not page._playlist_mode                  # 旧请求的结果被丢弃
    page._on_playlist_loaded(2, _playlist([CatalogItem("qing_wy", "2", "music", "新歌")], title="新歌单"))
    assert page._playlist_mode and page.results_table.rowCount() == 1
    assert "新歌单" in page.playlist_label.text()
    page.close_workspace()


def test_parse_button_cancels_and_ignores_late_signals(app):
    controller = FakeController()
    page = _page(controller)
    cancelled = []
    page.playlist_loader.load = lambda text, timeout=25: 3
    page.playlist_loader.cancel = lambda: cancelled.append(True)
    page.playlist_edit.setText("wy:123")
    page.playlist_button.click()
    assert page._pending_playlist
    page.playlist_button.click()                    # 解析中再点一次 = 取消解析
    assert cancelled == [True]
    assert not page._pending_playlist
    assert page.playlist_button.text() == "解析歌单/专辑" and page.playlist_button.isEnabled()
    assert "取消" in page.status_label.text()
    page._on_playlist_failed(3, "已取消解析")
    page._on_playlist_loaded(3, _playlist([CatalogItem("qing_wy", "1", "music", "歌")]))
    assert not page._playlist_mode and "取消" in page.status_label.text()
    page.close_workspace()


def test_reset_context_cancels_pending_parse(app):
    controller = FakeController()
    page = _page(controller)
    cancelled = []
    page.playlist_loader.load = lambda text, timeout=25: 5
    page.playlist_loader.cancel = lambda: cancelled.append(True)
    page.playlist_edit.setText("wy:123")
    page.playlist_button.click()
    assert page._pending_playlist
    page.reset_context()
    assert cancelled == [True]
    assert not page._pending_playlist
    assert page.playlist_button.text() == "解析歌单/专辑" and page.playlist_button.isEnabled()
    page.close_workspace()


def test_cancel_button_stops_real_loader_worker(app):
    controller = FakeController()
    page = _page(controller)
    before = qthreads.orphans()
    started = threading.Event()
    finish = threading.Event()

    def slow_fetch(text, *, proxy=None, timeout=25, cancel=None):
        started.set()
        while not finish.is_set():
            if callable(cancel) and cancel():
                raise playlists.PlaylistCancelled("已取消解析")
            time.sleep(0.01)
        return _playlist([CatalogItem("qing_wy", "1", "music", "歌")])

    page.playlist_loader._fetcher = slow_fetch
    page.playlist_edit.setText("wy:1")
    page.playlist_button.click()
    assert started.wait(3), "后台解析没有开始"
    assert page._pending_playlist and page.playlist_button.text() == "取消解析"
    page.playlist_button.click()
    assert not page._pending_playlist and page.playlist_loader._worker is None
    finish.set()
    page.close_workspace()
    qthreads.wait_orphans(3000)
    QApplication.processEvents()
    assert qthreads.orphans() <= before


# ---- 4. 播放韧性：失败→绕过缓存重解析一次→按模式步进 ---------------------------------

def _play_page(controller, songs):
    page = _page(controller)
    _search(page, controller, songs)
    return page


def test_play_failure_retries_once_with_fresh_resolve(app):
    songs = (CatalogItem("qing_wy", "1", "music", "晴天"), CatalogItem("qing_wy", "2", "music", "雨天"))
    page = _play_page(FakeController(), songs)
    calls = []
    tracks = []
    page.player.set_track = lambda item, url, label, resume_ms=0: tracks.append((item.key, url))

    def fake_play(item, preference="auto", *, fresh=False):
        calls.append((item.item_id, fresh))
        request = len(calls)
        if fresh:
            page._on_play_resolved(request, item, "https://fresh.example.test/a.mp3", "标准音质")
        else:
            page._on_play_failed(request, "播放地址已过期")
        return request

    page.resolver.play = fake_play
    page.play(songs[0].key)
    assert calls == [("1", False), ("1", True)]                 # 只重解析一次，且 fresh
    assert tracks == [(songs[0].key, "https://fresh.example.test/a.mp3")]
    assert page._play_index == 0                                # 救回来了就不跳曲
    page.close_workspace()


def test_track_failed_skips_to_next_in_list_mode(app):
    songs = (CatalogItem("qing_wy", "1", "music", "晴天"), CatalogItem("qing_wy", "2", "music", "雨天"))
    page = _play_page(FakeController(), songs)
    calls = []
    starts = []
    real_start = page._start

    def spy_start(item, resume_ms=0):
        starts.append(item.item_id)
        real_start(item, resume_ms)

    page._start = spy_start

    def fake_play(item, preference="auto", *, fresh=False):
        calls.append((item.item_id, fresh))
        page._on_play_failed(len(calls), "没有可用地址")
        return len(calls)

    page.resolver.play = fake_play
    page.play(songs[0].key)
    # 每首都是“失败→fresh 重解析→仍失败”，列表循环逐首跳过；整圈失败后停下。
    assert calls == [("1", False), ("1", True), ("2", False), ("2", True)]
    assert starts == ["1", "2"]
    assert page._play_index == 1
    assert "停止" in page.player.status.fullText()
    assert not page.player.has_source
    page.close_workspace()


def test_track_failed_stops_in_single_loop_mode(app):
    songs = (CatalogItem("qing_wy", "1", "music", "晴天"), CatalogItem("qing_wy", "2", "music", "雨天"))
    page = _play_page(FakeController(), songs)
    page.player.cycle_mode()                        # list -> one
    assert page.player.mode == "one"
    calls = []

    def fake_play(item, preference="auto", *, fresh=False):
        calls.append((item.item_id, fresh))
        page._on_play_failed(len(calls), "没有可用地址")
        return len(calls)

    page.resolver.play = fake_play
    page.play(songs[0].key)
    assert calls == [("1", False), ("1", True)]     # 重解析一次后不再跳曲
    assert page._play_index == 0
    assert not page.player.has_source
    assert "单曲循环" in page.player.status.fullText()
    page.close_workspace()


def test_media_error_triggers_one_fresh_resolve_then_steps(app):
    songs = (CatalogItem("qing_wy", "1", "music", "晴天"), CatalogItem("qing_wy", "2", "music", "雨天"))
    page = _play_page(FakeController(), songs)
    calls = []
    tracks = []

    def fake_set_track(item, url, label, resume_ms=0):
        tracks.append(url)
        page.player._url = url                      # 与真实 set_track 相同的契约
        page.player._error_notified = False

    def fake_play(item, preference="auto", *, fresh=False):
        calls.append((item.item_id, fresh))
        url = f"https://cdn.example.test/{item.item_id}-{'fresh' if fresh else 'stale'}.mp3"
        page._on_play_resolved(len(calls), item, url, "标准音质")
        return len(calls)

    page.player.set_track = fake_set_track
    page.resolver.play = fake_play
    page.play(songs[0].key)
    assert tracks == ["https://cdn.example.test/1-stale.mp3"]

    page.player._error(QMediaPlayer.Error.ResourceError, "地址失效")
    assert calls == [("1", False), ("1", True)]     # 播放出错 → 绕过缓存重解析一次
    assert tracks[-1] == "https://cdn.example.test/1-fresh.mp3"
    assert page._play_index == 0

    page.player._error(QMediaPlayer.Error.ResourceError, "新地址也失效")
    assert calls == [("1", False), ("1", True), ("2", False)]   # 不再重解析，直接跳下一首
    assert page._play_index == 1
    assert tracks[-1] == "https://cdn.example.test/2-stale.mp3"
    page.close_workspace()


# ---- 6. CoverCache：失败/重试记忆 FIFO 有界，图片 LRU 有界 ---------------------------

_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")


class _FakeReply:
    def __init__(self, data):
        self._data = data

    def error(self):
        return QNetworkReply.NetworkError.NoError

    def read(self, amount=-1):
        return self._data

    def deleteLater(self):
        pass


def _offline_cache():
    cache = CoverCache()
    cache._pump = lambda: None                      # 单测不真的发起封面请求
    return cache


def test_cover_cache_failed_and_retried_marks_are_bounded(app):
    cache = _offline_cache()
    total = player_mod.MAX_COVER_MARKS + 40
    urls = [f"https://example.org/{i}.jpg" for i in range(total)]
    for url in urls:
        cache._finished(url, _FakeReply(b""))       # 空响应：第一次进重试记忆
    assert len(cache._retried) == player_mod.MAX_COVER_MARKS
    assert urls[0] not in cache._retried and urls[-1] in cache._retried
    cache._queue.clear()
    cache._queued.clear()
    remembered = urls[-player_mod.MAX_COVER_MARKS:]
    for url in remembered:
        cache._finished(url, _FakeReply(b""))       # 第二次：进失败记忆
    assert len(cache._failed) == player_mod.MAX_COVER_MARKS
    assert remembered[0] in cache._failed and urls[0] not in cache._failed
    cache.request(urls[-1])                         # 失败记忆内的不再请求
    assert urls[-1] not in cache._queued
    cache.request(urls[0])                          # 被 FIFO 淘汰的旧记忆允许再试
    assert urls[0] in cache._queued
    cache.close()


def test_cover_cache_images_are_lru_bounded(app):
    cache = _offline_cache()
    urls = [f"https://example.org/{i}.jpg" for i in range(player_mod.MAX_COVERS + 10)]
    for url in urls:
        cache._finished(url, _FakeReply(_PNG))
    assert len(cache._images) == player_mod.MAX_COVERS
    assert urls[0] not in cache._images and urls[10] in cache._images
    survivor, victim = urls[10], urls[11]
    cache.pixmap(survivor, 120)                     # 访问 → 最近使用，最后被淘汰
    cache._scaled[(victim, 60)] = QPixmap()         # 预置缩放变体，验证淘汰时一并清理
    cache._finished("https://example.org/new.jpg", _FakeReply(_PNG))
    assert len(cache._images) == player_mod.MAX_COVERS
    assert survivor in cache._images                # 刚用过的留下来了
    assert victim not in cache._images              # 最久未用的被淘汰
    assert not any(key[0] == victim for key in cache._scaled)
    cache.close()
