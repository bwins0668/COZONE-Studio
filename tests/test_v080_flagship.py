"""Flagship regression tests for COZONE v0.80.0 (Plans A + B + C)."""
from __future__ import annotations

import io
import subprocess
import time
from pathlib import Path

import pytest

from cozone import __version__
from cozone.core.cinema_metadata import CinemaMetadataResult, normalize_meta_title
from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.cinema_proxy import LocalCinemaProxy
from cozone.core.cinema_store import CinemaStore
from cozone.core.live_catalog import LiveChannel
from cozone.core.live_ffmpeg_bridge import (
    LiveFFmpegRemuxSession,
    LiveMP4Recorder,
    make_cinema_cache_path,
    make_live_recording_path,
)
from cozone.core.live_sources_store import LiveCustomSourceStore
from tests.qt_helpers import qapp as _shared_qapp


@pytest.fixture
def qapp(request):
    return _shared_qapp(request)


def test_version_is_080() -> None:
    assert tuple(int(x) for x in __version__.split(".")[:2]) >= (0, 80)


def test_live_custom_sources_store_roundtrip(tmp_path: Path) -> None:
    store = LiveCustomSourceStore(tmp_path / "custom.json")
    assert store.list_sources() == []

    added = store.add_source("我的台湾源", "https://93.184.216.34/tw.m3u")
    assert added.name == "我的台湾源"
    assert added.url == "https://93.184.216.34/tw.m3u"

    reloaded = LiveCustomSourceStore(tmp_path / "custom.json").list_sources()
    assert len(reloaded) == 1
    assert reloaded[0].key == added.key

    # Upsert same URL updates name instead of duplicating
    updated = store.add_source("台湾精选源", "https://93.184.216.34/tw.m3u")
    assert updated.key == added.key
    assert len(store.list_sources()) == 1
    assert store.list_sources()[0].name == "台湾精选源"

    # Remove
    assert store.remove_source(added.key) is True
    assert store.list_sources() == []


def test_cinema_metadata_cache_and_normalize(tmp_path: Path) -> None:
    assert normalize_meta_title("鬼灭之刃：无限城篇 第一季") == "鬼灭之刃：无限城篇"
    assert normalize_meta_title("三体 HD中字") == "三体"

    store = CinemaStore(tmp_path / "cinema.db")
    try:
        assert store.get_cached_metadata("三体") is None
        res = CinemaMetadataResult(
            title_key="三体",
            rating="8.7",
            poster_url="https://93.184.216.34/poster.jpg",
            summary="地球文明与三体文明的首次接触。",
        )
        store.save_cached_metadata(
            res.title_key,
            rating=res.rating,
            poster_url=res.poster_url,
            summary=res.summary,
        )
        cached = store.get_cached_metadata("三体")
        assert cached is not None
        assert cached["rating"] == "8.7"
        assert "三体" in cached["summary"]
    finally:
        store.close()


def test_ffmpeg_bridge_paths_and_safe_stop(tmp_path: Path, monkeypatch) -> None:
    rec_path = make_live_recording_path(tmp_path, "TVBS 新闻/台")
    assert rec_path.parent.name == "LiveRecordings"
    assert rec_path.suffix == ".mp4"
    assert "/" not in rec_path.name

    cache_path = make_cinema_cache_path(tmp_path, "鬼灭之刃:无限城", "第01集")
    assert cache_path.parent.parent.name == "CinemaCache"
    assert cache_path.suffix == ".mp4"

    class _DummyProc:
        def __init__(self, *_a, **_kw) -> None:
            self.stdin = None
            self.stdout = io.BytesIO(b"")
            self.stderr = None
            self._rc: int | None = None

        def poll(self):
            return self._rc

        def terminate(self) -> None:
            self._rc = 0

        def wait(self, timeout=None) -> int:
            self._rc = 0
            return 0

        def kill(self) -> None:
            self._rc = -9

    monkeypatch.setattr("cozone.core.live_ffmpeg_bridge.resolve_ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "Popen", _DummyProc)

    sess = LiveFFmpegRemuxSession("https://93.184.216.34/live.m3u8")
    assert sess._closed is False
    sess.close()
    assert sess._closed is True

    rec = LiveMP4Recorder("https://93.184.216.34/live.m3u8", rec_path)
    assert rec._proc is None
    out_p, size_b, dur_s = rec.stop()
    assert out_p == rec_path
    assert size_b == 0 and dur_s == 0.0


def test_proxy_register_remux_stream() -> None:
    proxy = LocalCinemaProxy()
    try:
        url = proxy.register_remux_stream("https://93.184.216.34/live.m3u8", public_only=True)
        assert "/remux/" in url
        assert url.endswith("/live.ts")
    finally:
        proxy.stop()


def test_virtual_channel_list_5000_channels_and_compat(qapp) -> None:
    from cozone.gui.studio.live_list_view import VirtualChannelListView, VirtualChannelRow

    view = VirtualChannelListView()
    rows = [
        VirtualChannelRow(
            channel=LiveChannel(
                key=f"ch-{i}",
                name=f"频道 {i}",
                provider="测试源",
                country="台湾",
                language="中文",
                category="新闻" if i % 2 == 0 else "体育",
                url=f"https://93.184.216.34/live/{i}.m3u8",
                source_type="hls",
            ),
            status_key="verified",
            status_label="可用",
            resolution="1080p",
            is_favorite=(i in {1, 3}),
            is_active=(i == 0),
            tooltip=f"频道 {i}",
        )
        for i in range(5000)
    ]

    t0 = time.monotonic()
    view.set_rows(rows, selected_key="ch-0")
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0, f"5000-channel virtual bind took too long: {elapsed:.3f}s"
    assert view.count() == 5000
    it = view.item(1)
    assert it is not None
    assert it.data(256) == "ch-1"
    w = view.itemWidget(it)
    assert w is not None
    assert view.channel_model.row_at(1).is_favorite is True

    view.setCurrentRow(2)
    cur = view.currentItem()
    assert cur is not None and cur.data(256) == "ch-2"


def test_studio_window_v080_unified_shell_and_live_subnav(qapp, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])

    from cozone.core.settings import Settings
    from cozone.gui.studio.window import StudioWindow

    s = Settings(out_dir=str(tmp_path))
    win = StudioWindow(s)
    if win.page_cinema is not None:
        win.page_cinema._init_load_timer.stop()
    win.show()
    qapp.processEvents()
    try:
        assert win.windowTitle() == "COZONE"
        assert set(win._ws_rail_buttons.keys()) == {"cinema", "live", "music", "grab", "ebook"}
        assert win.nav_rail.width() == 68
        assert win.pip_window is not None
        assert win.pip_window.is_active is False

        # Switch to Live workspace via rail button
        win.switch_workspace("live")
        qapp.processEvents()
        assert win._current_workspace == "live"
        assert win._ws_rail_buttons["live"].isChecked() is True
        assert win._nav_buttons["live_home"].isVisible() is True
        assert win._nav_buttons["live_fav"].isVisible() is True
        assert win._nav_buttons["live_sources"].isVisible() is True
        assert win._nav_buttons["cinema_discover"].isVisible() is False

        # Switch to live_fav, live_sources, and back to live_home
        win.switch_page("live_fav")
        assert win.page_live is not None
        assert win.page_live.availability_combo.currentData() == "favorite"
        win.switch_page("live_sources")
        assert win.page_live._side_stack.currentIndex() == 1
        win.switch_page("live_home")
        assert win.page_live._side_stack.currentIndex() == 0
        assert win.page_live.availability_combo.currentData() != "favorite"

        # Live fullscreen OSD drawer toggles without exiting fullscreen
        win._set_live_fullscreen(True)
        assert win._live_fullscreen is True
        win.page_live.show_channel_list()
        assert win._live_fullscreen is True
        assert win.page_live._fs_drawer.isVisible() is True
        win.page_live.show_channel_list()
        assert win.page_live._fs_drawer.isVisible() is False
        win._set_live_fullscreen(False)
    finally:
        win.shutdown()
        win.close()


def test_cinema_player_local_file_fastpath(qapp) -> None:
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    player = CinemaPlayerWidget(None)
    try:
        item = CinemaItem(key="test:1", source_id="test", source_name="测试源", vod_id="1", title="测试片")
        route = PlayRoute(source_id="test", source_name="测试源", name="本地", episodes=())
        ep = PlayEpisode(name="第01集", url="file:///C:/nonexistent_demo.mp4")
        called = []
        orig = player._proxy.register_stream
        player._proxy.register_stream = lambda *a, **kw: (called.append(a), orig(*a, **kw))[1]  # type: ignore[assignment]
        player.play_episode(item, route, ep)
        assert called == []
        assert player._cur_proxy_url == ep.url
    finally:
        player.shutdown()
