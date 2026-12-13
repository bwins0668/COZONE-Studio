"""v1.0.9 media & discover speed, bounded concurrency, SWR cache, and animated shimmer tests."""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QSize
from PySide6.QtWidgets import QApplication, QLineEdit, QListView, QVBoxLayout, QWidget

from cozone.core import cinema_curated as CC
from cozone.core import cinema_providers as CP
from cozone.core import settings as S
from cozone.core.aggregation_models import CatalogItem, SearchPage
from cozone.core.cinema_models import CinemaCategory, CinemaItem, CinemaSource, PlayEpisode, PlayRoute
from cozone.core.free_music_hub import FreePlaylistCard
from cozone.core.netdisk_search_adapters import search_netdisk_sources
from cozone.core.netdisk_search_models import NetdiskSource
from cozone.gui.studio import page_music as PM
from cozone.gui.studio.cinema_poster_wall import (
    CinemaPosterWall,
    _CinemaGridModel,
    _CinemaPosterDelegate,
    _PosterCache,
)
from cozone.gui.studio.motion import (
    ShimmerSkeleton,
    attach_window_frame_clock,
    motion_enabled,
    set_force_motion_for_tests,
    window_frame_clock,
)
from cozone.gui.studio.page_discover import DiscoverHubPage
from cozone.gui.studio.theme import studio_theme
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request) -> QApplication:
    qapp = qt_helpers.qapp(request)
    studio_theme.apply("obsidian", app=qapp)
    return qapp


def _pump_until(app_inst: QApplication, pred, *, timeout_s: float = 3.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app_inst.processEvents()
        if pred():
            return
        time.sleep(0.01)
    app_inst.processEvents()
    if not pred():
        raise TimeoutError("Timed out waiting for Qt condition")


def _make_playable_cinema_item(title: str, source_id: str = "fast_vod") -> CinemaItem:
    ep = PlayEpisode(name="正片", url="https://cdn.example.com/stream/index.m3u8", index=0)
    rt = PlayRoute(name="高速线路", source_id=source_id, source_name="高速源", episodes=(ep,))
    return CinemaItem(
        key=f"{source_id}:{title}",
        title=title,
        source_id=source_id,
        source_name="高速源",
        vod_id="101",
        year="2025",
        category="纪录片",
        remarks="HD",
        routes=(rt,),
    )


# ---------------------------------------------------------------------------
# (a) Cinema curated & search_cinema_sources bounded return under hanging sources
# ---------------------------------------------------------------------------
def test_cinema_curated_bounded_under_hanging_sources_and_warm_cache_fast(tmp_path: Path, monkeypatch) -> None:
    hang_release = threading.Event()
    fast_src = CinemaSource(
        id="vod_fast",
        name="FastVOD",
        kind="maccms_json",
        endpoint="https://fast.example.com/api.php/provide/vod/",
        role="resolver",
    )
    slow_src = CinemaSource(
        id="vod_slow",
        name="SlowVOD",
        kind="maccms_json",
        endpoint="https://slow.example.com/api.php/provide/vod/",
        role="resolver",
    )

    def _hanging_douban(_url: str, _timeout: float, _proxy: str | None):
        hang_release.wait(timeout=3.5)
        return None

    def _fake_catalog(src: CinemaSource, *, category: str = "", page: int = 1, keyword: str = "", proxy=None, timeout=12.0, stop=None):
        if src.id == "vod_slow":
            hang_release.wait(timeout=3.5)
            return [], []
        if not category:
            return [], [CinemaCategory("10", "纪录片", src.id)]
        return [_make_playable_cinema_item("蓝色星球纪录片", src.id)], []

    monkeypatch.setattr(CP, "fetch_cinema_catalog", _fake_catalog)

    try:
        # 1. fetch_maccms_vertical_items returns fast source results in < 1.0s without blocking on slow straggler
        t0 = time.monotonic()
        mc_items = CC.fetch_maccms_vertical_items(
            "documentary",
            sources=[fast_src, slow_src],
            timeout=0.35,
            base_dir=tmp_path,
            force_refresh=True,
        )
        mc_elapsed = time.monotonic() - t0
        assert mc_elapsed < 1.0, f"fetch_maccms_vertical_items blocked for {mc_elapsed:.2f}s"
        assert any(it.title == "蓝色星球纪录片" and it.playable for it in mc_items)

        # 2. get_curated_vertical_items returns < 1.0s even when Douban + slow MacCMS both hang
        t1 = time.monotonic()
        doc_items = CC.get_curated_vertical_items(
            "documentary",
            timeout=0.35,
            fetcher=_hanging_douban,
            sources=[fast_src, slow_src],
            base_dir=tmp_path,
            force_refresh=True,
        )
        doc_elapsed = time.monotonic() - t1
        assert doc_elapsed < 1.0, f"get_curated_vertical_items(documentary) blocked for {doc_elapsed:.2f}s"
        assert doc_items

        t2 = time.monotonic()
        cur_items = CC.get_curated_vertical_items(
            "curated",
            timeout=0.35,
            fetcher=_hanging_douban,
            base_dir=tmp_path,
            force_refresh=True,
        )
        cur_elapsed = time.monotonic() - t2
        assert cur_elapsed < 1.0, f"get_curated_vertical_items(curated) blocked for {cur_elapsed:.2f}s"
        assert cur_items
    finally:
        hang_release.set()

    # 3. Populate disk cache via fast fetcher, then verify warm read returns in < 50ms with 0 network calls
    def _fast_douban(url: str, _timeout: float, _proxy: str | None):
        return {
            "subjects": [
                {"id": "1001", "title": "星际穿越", "rate": "9.4", "year": "2014", "cover": "https://img1.doubanio.com/a.jpg"},
                {"id": "1002", "title": "盗梦空间", "rate": "9.3", "year": "2010", "cover": "https://img1.doubanio.com/b.jpg"},
            ]
        }

    seeded = CC.get_curated_vertical_items(
        "curated",
        timeout=1.5,
        fetcher=_fast_douban,
        base_dir=tmp_path,
        force_refresh=True,
    )
    assert any(it.title == "星际穿越" for it in seeded)

    def _forbid_network(_url: str, _timeout: float, _proxy: str | None):
        raise AssertionError("Warm disk cache should not call fetcher")

    t_warm = time.monotonic()
    warm = CC.get_curated_vertical_items(
        "curated",
        timeout=1.5,
        fetcher=_forbid_network,
        base_dir=tmp_path,
        force_refresh=False,
    )
    warm_ms = (time.monotonic() - t_warm) * 1000.0
    assert warm_ms < 50.0, f"Warm curated disk cache read took {warm_ms:.1f}ms (expected < 50ms)"
    assert any(it.title == "星际穿越" for it in warm)


def test_search_cinema_sources_bounded_under_hanging_straggler_and_streaming_batch(monkeypatch) -> None:
    hang_release = threading.Event()
    fast_vod = CinemaSource(
        id="fast_vod",
        name="FastVOD",
        kind="maccms_json",
        endpoint="https://fast.example.com/api.php/provide/vod/",
        role="resolver",
    )
    slow_vod = CinemaSource(
        id="slow_vod",
        name="SlowVOD",
        kind="maccms_json",
        endpoint="https://slow.example.com/api.php/provide/vod/",
        role="resolver",
    )
    cat_site = CinemaSource(
        id="cat_site",
        name="CatSite",
        kind="rrdynb_catalog",
        endpoint="https://cat.example.com/",
        role="catalog",
    )
    seen_timeouts: list[object] = []

    def _fake_catalog(src: CinemaSource, *, category: str = "", page: int = 1, keyword: str = "", proxy=None, timeout=12.0, stop=None):
        seen_timeouts.append(timeout)
        if src.id == "slow_vod":
            hang_release.wait(timeout=4.0)
            return [], []
        if src.id == "cat_site":
            return [
                CinemaItem(
                    key="cat:unmatched",
                    title="未匹配孤岛电影",
                    source_id=src.id,
                    source_name=src.name,
                    year="2025",
                )
            ], []
        return [_make_playable_cinema_item("沙丘2", src.id)], []

    monkeypatch.setattr(CP, "fetch_cinema_catalog", _fake_catalog)

    batches: list[tuple[float, int]] = []
    t0 = time.monotonic()

    def _on_batch(items, _done, _total):
        batches.append((time.monotonic() - t0, len(items)))

    try:
        items, statuses, _filtered = CP.search_cinema_sources(
            [cat_site, fast_vod, slow_vod],
            "沙丘",
            selected_site=cat_site,
            timeout=0.45,
            on_batch=_on_batch,
        )
        elapsed = time.monotonic() - t0
    finally:
        hang_release.set()

    assert elapsed < 1.0, f"search_cinema_sources blocked for {elapsed:.2f}s"
    assert any(it.title == "沙丘2" and it.playable for it in items)
    assert batches and batches[0][0] < 0.35 and batches[0][1] >= 1
    assert statuses.get("slow_vod") == "超时已跳过"
    assert all(isinstance(to, tuple) and len(to) == 2 and to[0] <= 1.2 and to[1] <= 2.2 for to in seen_timeouts)


# ---------------------------------------------------------------------------
# (b) CinemaPosterWall shimmer animation lifecycle
# ---------------------------------------------------------------------------
def test_cinema_poster_wall_shimmer_animation_lifecycle(app: QApplication) -> None:
    host = QWidget()
    host.resize(820, 560)
    lay = QVBoxLayout(host)
    clk = attach_window_frame_clock(host)

    cache = _PosterCache(max_items=16)
    model = _CinemaGridModel(host)
    wall = CinemaPosterWall(host)
    wall.setViewMode(QListView.IconMode)
    wall.setResizeMode(QListView.Adjust)
    wall.setUniformItemSizes(True)
    wall.setGridSize(QSize(186, 290))
    wall.setModel(model)
    delegate = _CinemaPosterDelegate(cache, lambda _u: None, lambda: set(), wall)
    wall.setItemDelegate(delegate)
    lay.addWidget(wall)

    prev_reduced = studio_theme.reduced_motion
    try:
        studio_theme.apply("obsidian", app=app, reduced_motion=False)
        set_force_motion_for_tests(True)
        assert window_frame_clock(wall) is clk

        host.show()
        wall.set_skeletons(8)
        app.processEvents()

        assert wall.skeleton_count() == 8
        assert wall.shimmer_active is True
        assert delegate.shimmer_enabled is True
        assert clk._active_count() >= 1

        phase_before = wall.shimmer_phase
        # Drive deterministic frame tick through the attached window FrameClock
        wall._on_shimmer_frame(time.perf_counter() + 0.37)
        app.processEvents()
        assert wall.shimmer_phase != phase_before
        pix = wall.grab()
        assert not pix.isNull() and pix.width() > 0

        # Clearing skeletons with real items -> 0 idle CPU
        model.set_items([_make_playable_cinema_item("流浪地球2")])
        app.processEvents()
        assert wall.skeleton_count() == 0
        assert wall.shimmer_active is False
        assert delegate.shimmer_enabled is False
        assert clk._active_count() == 0

        # Re-activate skeletons then hide host -> 0 idle CPU
        wall.set_skeletons(6)
        app.processEvents()
        assert wall.shimmer_active is True
        assert clk._active_count() >= 1

        host.hide()
        app.processEvents()
        assert wall.shimmer_active is False
        assert clk._active_count() == 0

        # Static fallback when motion is disabled (reduced_motion=True)
        host.show()
        studio_theme.apply("obsidian", app=app, reduced_motion=True)
        wall.apply_theme()
        app.processEvents()
        assert not motion_enabled(wall)
        assert wall.skeleton_count() == 6
        assert wall.shimmer_active is False
        assert delegate.shimmer_enabled is False
        assert clk._active_count() == 0
    finally:
        set_force_motion_for_tests(False)
        studio_theme.apply("obsidian", app=app, reduced_motion=prev_reduced)
        wall.shutdown()
        clk.close()
        host.close()
        host.deleteLater()
        app.processEvents()


# ---------------------------------------------------------------------------
# (c) MusicHubPage shimmer loading, SWR disk cache, and bounded progressive search
# ---------------------------------------------------------------------------
def _make_music_page(app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PM.MusicHubPage:
    app_root = tmp_path / "music_app"
    app_root.mkdir(parents=True, exist_ok=True)
    out_dir = tmp_path / "music_dl"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    monkeypatch.setattr(PM, "app_dir", lambda: app_root)

    toasts: list[str] = []
    host = SimpleNamespace(
        s=SimpleNamespace(out_dir=str(out_dir), proxy_for=lambda *_a: ""),
        admit_text=lambda text, **_kw: (1, 0, []),
        toast_requested=SimpleNamespace(emit=lambda msg: toasts.append(str(msg))),
        open_accounts=lambda *_a, **_kw: None,
    )
    page = PM.MusicHubPage(host)
    page._prefetch_covers = lambda *_a, **_kw: None
    page._prefetch_track_covers = lambda *_a, **_kw: None
    page.resize(1100, 720)
    page.show()
    app.processEvents()
    return page


def test_music_hub_discover_shimmer_and_swr_disk_cache(app: QApplication, tmp_path: Path, monkeypatch) -> None:
    page = _make_music_page(app, tmp_path, monkeypatch)
    cache_file = tmp_path / "music_app" / "music_discover_cache.json"
    if cache_file.exists():
        cache_file.unlink()

    cold_gate = threading.Event()
    cold_cards = [
        FreePlaylistCard(
            card_id="swr-card-1",
            source="qq",
            title="冷启动歌单",
            subtitle="测试副标题",
            category="hot",
            cover_url="https://y.gtimg.cn/music/cover.jpg?token=secret123&v=1",
            badge="官方榜",
            playlist_url="https://music.163.com/playlist?id=19723756&cookie=badcookie",
        )
    ]

    def _cold_featured(_cat: str = "all"):
        cold_gate.wait(timeout=3.0)
        return list(cold_cards)

    monkeypatch.setattr(page._hub, "featured_cards", _cold_featured)

    try:
        # 1. Cold miss shows animated ShimmerSkeleton immediately
        page._load_discover_cards("hot")
        app.processEvents()
        assert isinstance(page.discover_skeleton, ShimmerSkeleton)
        assert page.discover_grid_stack.currentWidget() is page.discover_skeleton

        cold_gate.set()
        _pump_until(app, lambda: page.discover_grid_stack.currentWidget() is page.album_grid, timeout_s=3.0)
        assert page.album_model.rowCount() == 1
        assert page.album_model.item_at(0).title == "冷启动歌单"
        assert cache_file.is_file()

        raw_cache_text = cache_file.read_text(encoding="utf-8")
        assert "secret123" not in raw_cache_text
        assert "badcookie" not in raw_cache_text
        cached_json = json.loads(raw_cache_text)
        assert "hot" in cached_json.get("categories", {})

        # 2. Warm SWR hit renders cached cards in < 50ms AND refreshes silently in background
        bg_gate = threading.Event()
        bg_called = threading.Event()
        refreshed_cards = [
            FreePlaylistCard(
                card_id="swr-card-2",
                source="wy",
                title="静默刷新歌单",
                subtitle="后台更新完成",
                category="hot",
                badge="热歌榜",
            )
        ]

        def _bg_featured(_cat: str = "all"):
            bg_called.set()
            bg_gate.wait(timeout=3.0)
            return list(refreshed_cards)

        monkeypatch.setattr(page._hub, "featured_cards", _bg_featured)
        t_warm = time.monotonic()
        page._load_discover_cards("hot")
        warm_ms = (time.monotonic() - t_warm) * 1000.0
        assert warm_ms < 50.0, f"Warm Music SWR open took {warm_ms:.1f}ms (expected < 50ms)"
        assert page.discover_grid_stack.currentWidget() is page.album_grid
        assert page.album_model.item_at(0).title == "冷启动歌单"

        assert bg_called.wait(timeout=2.0)
        bg_gate.set()
        _pump_until(
            app,
            lambda: page.album_model.rowCount() == 1 and page.album_model.item_at(0).title == "静默刷新歌单",
            timeout_s=3.0,
        )
    finally:
        cold_gate.set()
        page.shutdown()
        page.close()
        page.deleteLater()
        app.processEvents()


def test_music_hub_bounded_progressive_search_with_hanging_provider(app: QApplication, tmp_path: Path, monkeypatch) -> None:
    page = _make_music_page(app, tmp_path, monkeypatch)
    page._search_wall_budget_s = 0.45
    hang_release = threading.Event()

    class _FastProvider:
        info = SimpleNamespace(id="qing_tx")

        def search(self, query, *, limit=25, cancel=None, timeout=2.2, proxy=None):
            assert isinstance(timeout, (int, float)) and timeout <= 2.2
            time.sleep(0.02)
            item = CatalogItem(
                provider_id="qing_tx",
                item_id="001FAST",
                kind="music",
                title=f"{query} 原版",
                creators=("周杰伦",),
                album="叶惠美",
                duration=269,
                artwork_url="https://y.gtimg.cn/music/fast.jpg",
            )
            return SearchPage("qing_tx", (item,), "", (), False)

    class _SlowProvider:
        info = SimpleNamespace(id="qing_wy")

        def search(self, query, *, limit=25, cancel=None, timeout=2.2, proxy=None):
            hang_release.wait(timeout=4.0)
            return SearchPage("qing_wy", (), "", (), False)

    monkeypatch.setattr(page._hub, "_providers_by_source", lambda: {"qq": _FastProvider(), "wy": _SlowProvider()})

    try:
        t0 = time.monotonic()
        page._run_discover_search("晴天")
        app.processEvents()
        assert isinstance(page.tracklist_skeleton, ShimmerSkeleton)
        assert page.discover_stack.currentIndex() == 1
        assert page.tracklist_stack.currentWidget() is page.tracklist_skeleton

        # Progressive first-batch display clears skeleton quickly while slow provider is still hanging
        _pump_until(app, lambda: page.track_table.rowCount() >= 1, timeout_s=1.0)
        first_batch_elapsed = time.monotonic() - t0
        assert first_batch_elapsed < 0.6
        assert page.tracklist_stack.currentWidget() is page.track_table

        # Entire bounded search finishes well under 1.0s without waiting on the 4s hanging provider
        _pump_until(app, lambda: page._search_worker is None, timeout_s=1.2)
        total_elapsed = time.monotonic() - t0
        assert total_elapsed < 1.0, f"Music search blocked for {total_elapsed:.2f}s"
        assert page.track_table.rowCount() == 1
        assert "晴天 原版" in page.track_table.item(0, 1).text()
    finally:
        hang_release.set()
        page.shutdown()
        page.close()
        page.deleteLater()
        app.processEvents()


# ---------------------------------------------------------------------------
# (d) search_netdisk_sources bounded deadline + DiscoverHubPage loading shimmer
# ---------------------------------------------------------------------------
def test_netdisk_search_bounded_deadline_streams_partial_and_preserves_deterministic_mock() -> None:
    hang_release = threading.Event()
    fast_src = NetdiskSource(
        id="fast_wp",
        name="FastWP",
        kind="wp_json",
        endpoint="https://fast.example.com/wp-json/wp/v2/posts",
        platforms=("quark", "baidu"),
    )
    slow_src = NetdiskSource(
        id="slow_wp",
        name="SlowWP",
        kind="wp_json",
        endpoint="https://slow.example.com/wp-json/wp/v2/posts",
        platforms=("quark", "baidu"),
    )

    wp_payload = json.dumps(
        [
            {
                "id": 1,
                "date": "2026-03-01T10:00:00",
                "title": {"rendered": "Linux 内核合集"},
                "content": {"rendered": '<a href="https://pan.quark.cn/s/abc123456789">夸克网盘</a>'},
                "link": "https://fast.example.com/p/1",
            }
        ],
        ensure_ascii=False,
    )

    def _straggler_fetcher(url: str, **_kw):
        if "slow.example.com" in url:
            hang_release.wait(timeout=4.0)
            return 200, "[]", url
        time.sleep(0.015)
        return 200, wp_payload, url

    partials: list[tuple[float, int]] = []
    t0 = time.monotonic()

    try:
        hits, states = search_netdisk_sources(
            [fast_src, slow_src],
            "Linux",
            timeout=0.45,
            fetcher=_straggler_fetcher,
            on_partial=lambda snap, _st: partials.append((time.monotonic() - t0, len(snap))),
        )
        elapsed = time.monotonic() - t0
    finally:
        hang_release.set()

    assert elapsed < 1.0, f"search_netdisk_sources blocked for {elapsed:.2f}s"
    assert len(hits) == 1
    assert partials and partials[0][0] < 0.35 and partials[0][1] == 1
    assert states["fast_wp"]["state"] == "ok"
    assert states["slow_wp"]["state"] == "error"

    # Deterministic completion when fake fetcher is fast under default timeout=20.0
    def _fast_both(url: str, **_kw):
        if "slow.example.com" in url:
            body = json.dumps(
                [
                    {
                        "id": 2,
                        "date": "2026-03-02T10:00:00",
                        "title": {"rendered": "Linux 工具包"},
                        "content": {"rendered": '<a href="https://pan.baidu.com/s/1xyz987654321">百度网盘</a> 提取码: ab12'},
                        "link": "https://slow.example.com/p/2",
                    }
                ],
                ensure_ascii=False,
            )
            return 200, body, url
        return 200, wp_payload, url

    det_hits, det_states = search_netdisk_sources([fast_src, slow_src], "Linux", fetcher=_fast_both)
    assert len(det_hits) == 2
    assert det_states["fast_wp"]["state"] == "ok"
    assert det_states["slow_wp"]["state"] == "ok"


def test_discover_hub_loading_shimmer_and_stale_generation_isolation(app: QApplication, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    toasts: list[str] = []
    host = SimpleNamespace(
        toast_requested=SimpleNamespace(emit=toasts.append),
        tasks_updated=SimpleNamespace(emit=lambda: None),
        _tasks_dirty=False,
        s=SimpleNamespace(
            captions=False,
            out_dir=str(tmp_path),
            proxy_for=lambda _k: None,
            cookie_spec=lambda _p: "",
            cookie_choice=lambda _p: SimpleNamespace(mode="none"),
            reserve_gb=lambda: 1.0,
        ),
        sched=SimpleNamespace(admit=lambda *_a, **_kw: SimpleNamespace(created=True, task_id="t1")),
        proxy_manager=lambda: SimpleNamespace(acquire=lambda: None),
        admit_text=lambda *_a, **_kw: (1, 0, []),
    )

    page = DiscoverHubPage(host)
    for k in ("magnet", "netdisk", "music", "ebooks"):
        stub = QWidget(page)
        stub.keyword = QLineEdit(stub)
        stub.start_search = lambda: None
        stub.cancel_search = lambda: None
        page._built[k] = True
        page._widgets[k] = stub

    try:
        page.resize(940, 620)
        page.show()
        app.processEvents()

        assert isinstance(page.loading_shimmer, ShimmerSkeleton)
        assert page.loading_shimmer.isHidden()

        for tab in ("netdisk", "music", "ebooks"):
            page._on_tab_changed(tab)
            app.processEvents()
            assert page.loading_shimmer.isHidden()

            old_tok = page._begin_tab_search(tab, "old_kw", keep_count_zero=True)
            cur_tok = page._begin_tab_search(tab, "new_kw", keep_count_zero=True)
            app.processEvents()
            assert not page.loading_shimmer.isHidden(), f"Shimmer should be visible while {tab} is searching"

            # Stale generation results/errors MUST be ignored and keep shimmer active
            assert page.apply_search_results(tab, 4, token=old_tok) is False
            assert page.apply_search_error(tab, "stale timeout", token=old_tok) is False
            assert page.tab_state(tab) == "searching"
            assert not page.loading_shimmer.isHidden()

            # Switching to another idle tab hides shimmer immediately
            other = "magnet" if tab != "magnet" else "netdisk"
            page._on_tab_changed(other)
            app.processEvents()
            assert page.loading_shimmer.isHidden()

            # Switching back restores shimmer while search is still in flight
            page._on_tab_changed(tab)
            app.processEvents()
            assert not page.loading_shimmer.isHidden()

            # Current generation completion clears shimmer immediately
            assert page.apply_search_results(tab, 3, token=cur_tok) is True
            app.processEvents()
            assert page.tab_state(tab) == "ok"
            assert page.loading_shimmer.isHidden()

        # Hiding page stops shimmer & cancels in-flight search
        page._on_tab_changed("netdisk")
        page._begin_tab_search("netdisk", "final_kw", keep_count_zero=True)
        app.processEvents()
        assert not page.loading_shimmer.isHidden()
        page.hide()
        app.processEvents()
        assert page.loading_shimmer.isHidden()
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        app.processEvents()
