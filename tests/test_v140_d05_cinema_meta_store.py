"""COZONE v1.4.0 D05 tests:
1. Prebuilt O(1) exact + stripped-season `_RATING_INDEX` in `cinema_curated.py` (<5us across 1,000 queries).
2. Thread-safe, zero-SQLite in-memory rating cache (`lookup_rating_fast` + `warm_rating_cache`) in `cinema_metadata.py`.
3. Coalesced single-thread background watch-progress writer (`save_progress_async`, `flush_pending_writes`,
   synchronous `save_progress` compat, flush-on-close persistence, and clean Windows `shutil.rmtree` under `gc.disable()`).
"""
from __future__ import annotations

import gc
import inspect
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRect
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem

from cozone.core import cinema_curated, cinema_store
from cozone.core.cinema_curated import (
    CuratedEntry,
    _RATING_INDEX,
    curated_entry_to_cinema_item,
    lookup_curated_metadata,
    lookup_curated_rating,
    reset_curated_runtime_state,
    strip_season_suffix,
)
from cozone.core.cinema_metadata import (
    CinemaMetadataResult,
    clear_rating_cache,
    lookup_rating_fast,
    rating_cache_stats,
    resolve_rating_badge,
    update_rating_cache,
    warm_rating_cache,
)
from cozone.core.cinema_models import CinemaItem
from cozone.core.cinema_store import CinemaStore


@pytest.fixture(autouse=True)
def _reset_rating_caches():
    reset_curated_runtime_state()
    clear_rating_cache()
    yield
    reset_curated_runtime_state()
    clear_rating_cache()


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _make_item(
    idx: int,
    *,
    source_id: str = "src_d05",
    vod_id: str | None = None,
    title: str | None = None,
    poster_url: str = "https://img.example.invalid/d05.jpg",
    key: str | None = None,
    remarks: str = "更新至第12集",
) -> CinemaItem:
    vid = vod_id if vod_id is not None else f"vod_{idx}"
    ttl = title if title is not None else f"三体 第{idx}季"
    ik = key if key is not None else f"d05_item_{idx}|2026"
    return CinemaItem(
        key=ik,
        title=ttl,
        source_id=source_id,
        source_name="测试片源",
        vod_id=vid,
        poster_url=poster_url,
        year="2026",
        category="剧集",
        remarks=remarks,
    )


# ==============================================================================
# 1. Prebuilt O(1) Exact + Stripped-Season Rating Index in cinema_curated.py
# ==============================================================================


def test_prebuilt_rating_index_exact_and_stripped_season_matching() -> None:
    # Prebuilt eagerly at module level (non-empty immediately without manual warm-up)
    assert len(_RATING_INDEX) >= 80
    assert _RATING_INDEX.get("三体") == "8.7"
    assert _RATING_INDEX.get("绝命毒师") == "9.6"
    # Stripped-season base titles from multi-season seeds are pre-indexed in O(1)
    assert _RATING_INDEX.get("地球脉动") == "9.7"
    assert _RATING_INDEX.get("地球脉动第三季") == "9.7"
    assert _RATING_INDEX.get("吹响悠风号") == "8.8"
    assert _RATING_INDEX.get("大侦探") == "8.5"
    assert _RATING_INDEX.get("种地吧") == "9.0"
    assert _RATING_INDEX.get("灵能百分百") == "9.0"
    assert _RATING_INDEX.get("进击的巨人") == "9.3"

    # Exact entry takes precedence over stripped-season base fallback
    assert lookup_curated_rating("葬送的芙莉莲") == "9.1"
    assert lookup_curated_rating("葬送的芙莉莲 第二季") == "9.0"
    assert lookup_curated_rating("葬送的芙莉莲 第三季") == "9.1"

    # Season-stripped query matching across CN/EN/noise variants
    assert strip_season_suffix("三体 第一季") == "三体"
    assert strip_season_suffix("绝命毒师 第五季") == "绝命毒师"
    assert strip_season_suffix("绝命毒师 Season 5") == "绝命毒师"
    assert strip_season_suffix("绝命毒师 S05") == "绝命毒师"
    assert strip_season_suffix("灵能百分百 III") == "灵能百分百"
    assert strip_season_suffix("进击的巨人 完结篇") == "进击的巨人"

    assert lookup_curated_rating("三体 第一季") == "8.7"
    assert lookup_curated_rating("三体第一季") == "8.7"
    assert lookup_curated_rating("三体 Season 1") == "8.7"
    assert lookup_curated_rating("三体 S01") == "8.7"
    assert lookup_curated_rating("三体 第一季 HD1080P 中字") == "8.7"
    assert lookup_curated_rating("绝命毒师 第五季") == "9.6"
    assert lookup_curated_rating("绝命毒师第五季") == "9.6"
    assert lookup_curated_rating("绝命毒师 Season 5") == "9.6"
    assert lookup_curated_rating("绝命毒师 最终季") == "9.6"
    assert lookup_curated_rating("地球脉动 第一季") == "9.7"
    assert lookup_curated_rating("進擊的巨人 第二季") == "9.3"

    # Non-season numeric/middle-part titles are NOT over-stripped
    assert strip_season_suffix("沙丘2") == "沙丘2"
    assert strip_season_suffix("流浪地球2") == "流浪地球2"
    assert strip_season_suffix("怪兽8号") == "怪兽8号"
    assert strip_season_suffix("封神第一部：朝歌风云") == "封神第一部：朝歌风云"
    assert lookup_curated_rating("沙丘2") == "8.2"
    assert lookup_curated_rating("封神第一部：朝歌风云") == "7.8"

    # Dynamic indexing also populates both exact and stripped-season base titles + metadata
    curated_entry_to_cinema_item(
        CuratedEntry("庆余年 第二季", "7.8", "2024", "", "剧集", "中国大陆", "范闲归来。", 0, "tv_hot")
    )
    assert _RATING_INDEX.get("庆余年") == "7.8"
    assert lookup_curated_rating("庆余年") == "7.8"
    assert lookup_curated_rating("庆余年 第三季") == "7.8"
    meta = lookup_curated_metadata("庆余年 第一季")
    assert meta is not None and meta.rating == "7.8"

    # Structural check: lookup_curated_rating performs ZERO O(N) loop over _RATING_INDEX
    src = inspect.getsource(lookup_curated_rating)
    assert ".items()" not in src and "for " not in src


def test_o1_rating_lookup_under_5us_across_1000_queries() -> None:
    # 1) Warm 1,000-query throughput across exact, season-stripped, and miss titles
    warm_queries = (
        "三体",
        "三体 第一季",
        "绝命毒师 第五季",
        "肖申克的救赎",
        "地球脉动 第一季",
        "葬送的芙莉莲 第二季",
        "葬送的芙莉莲 第三季",
        "吹响悠风号 第一季",
        "不存在的测试影片A",
        "不存在的测试影片B 第二季",
    ) * 100
    assert len(warm_queries) == 1000

    # Prime once
    for q in warm_queries[:10]:
        lookup_curated_rating(q)
        lookup_rating_fast(q)

    t0 = time.perf_counter()
    res_curated = [lookup_curated_rating(q) for q in warm_queries]
    curated_us = (time.perf_counter() - t0) * 1e6 / len(warm_queries)

    t1 = time.perf_counter()
    res_fast = [lookup_rating_fast(q) for q in warm_queries]
    fast_us = (time.perf_counter() - t1) * 1e6 / len(warm_queries)

    assert res_curated[:8] == ["8.7", "8.7", "9.6", "9.7", "9.7", "9.0", "9.1", "8.8"]
    assert res_curated[8:10] == ["", ""]
    assert res_fast == res_curated
    assert curated_us < 5.0, f"Warm lookup_curated_rating averaged {curated_us:.3f}us/query (expected <5us)"
    assert fast_us < 5.0, f"Warm lookup_rating_fast averaged {fast_us:.3f}us/query (expected <5us)"

    # 2) O(1) scaling verification: bloat _RATING_INDEX with 2,500 synthetic entries + 1,000 cold distinct misses
    for i in range(2500):
        cinema_curated._index_entry(CuratedEntry(f"合成测试剧集{i} 第一季", "8.4", "2025", "", "剧集"))

    cold_distinct_queries = [
        f"三体 第{(i % 9) + 1}季" if i % 4 == 0 else f"未知冷门片{i} 第一季"
        for i in range(1000)
    ]
    t2 = time.perf_counter()
    cold_results = [lookup_rating_fast(q) for q in cold_distinct_queries]
    cold_us = (time.perf_counter() - t2) * 1e6 / len(cold_distinct_queries)

    assert cold_results[0] == "8.7"
    assert cold_results[1] == ""
    assert cold_us < 5.0, f"Cold 1,000-query O(1) lookup under 2,500+ index entries took {cold_us:.3f}us/query"


# ==============================================================================
# 2. Thread-Safe Zero-SQLite Rating Cache in cinema_metadata.py
# ==============================================================================


def test_metadata_warm_rating_cache_and_zero_sqlite_on_delegate_paint(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cozone.gui.studio.cinema_poster_wall import (
        _CARD_H,
        _CARD_W,
        _CinemaGridModel,
        _CinemaPosterDelegate,
        _PosterCache,
    )

    # Seed SQLite metadata in a first store instance, then reopen cleanly
    seed_store = CinemaStore(tmp_path)
    try:
        seed_store.save_cached_metadata("星海远征", rating="9.2", summary="自定义科幻剧")
        seed_store.save_cached_metadata("青云志 第二季", rating="8.1", summary="仙侠")
        seed_store.save_cached_metadata("三体|2024", rating="7.1", summary="美版三体")
    finally:
        seed_store.close()

    store = CinemaStore(tmp_path)
    try:
        loaded = warm_rating_cache(store)
        assert loaded >= 3
        # Also test warming with explicit mapping & incremental updates
        extra = warm_rating_cache({"暗黑 第一季": "9.3", "白夜追凶": CinemaMetadataResult("白夜追凶", rating="9.0")})
        assert extra == 2
        update_rating_cache("自定义年度片", "8.9", year="2026")
        stats = rating_cache_stats()
        assert stats["sqlite_snapshot_keys"] >= 5
        assert stats["curated_index_keys"] >= 80

        # Block ALL SQLite reads & connects -> UI paint and fast lookups must NEVER touch SQLite!
        def _forbid_sqlite(*args, **kwargs):
            raise AssertionError(f"Forbidden SQLite access during UI paint / fast rating lookup: {args!r}")

        monkeypatch.setattr(sqlite3, "connect", _forbid_sqlite)
        monkeypatch.setattr(cinema_store, "_query_one", _forbid_sqlite)
        monkeypatch.setattr(cinema_store, "_query_all", _forbid_sqlite)

        # Direct lookup_rating_fast hits SQLite snapshot + curated index with 0 SQLite queries
        assert lookup_rating_fast("星海远征") == "9.2"
        assert lookup_rating_fast("星海远征 第二季") == "9.2"
        assert lookup_rating_fast("青云志") == "8.1"
        assert lookup_rating_fast("青云志 第一季") == "8.1"
        assert lookup_rating_fast("暗黑 第三季") == "9.3"
        assert lookup_rating_fast("白夜追凶 第二季") == "9.0"
        assert lookup_rating_fast("三体", year="2024") == "7.1"
        assert lookup_rating_fast("三体", year="2023") == "8.7"
        assert lookup_rating_fast("三体 第一季") == "8.7"
        assert lookup_rating_fast("绝命毒师 第五季") == "9.6"
        assert lookup_rating_fast("自定义年度片", year="2026") == "8.9"
        assert lookup_rating_fast("自定义年度片") == "8.9"
        assert lookup_rating_fast("完全未知影片XYZ") == ""

        # resolve_rating_badge(..., store=store) ALSO makes 0 SQLite queries on hits AND misses
        assert resolve_rating_badge("星海远征", store=store) == "9.2"
        assert resolve_rating_badge("绝命毒师 第五季", store=store) == "9.6"
        assert resolve_rating_badge("完全未知影片XYZ", store=store) == ""
        assert resolve_rating_badge("无名影片", remarks="豆瓣 9.5 · 更新至第8集", store=store) == "9.5"

        # Paint multiple cards through real Qt _CinemaPosterDelegate with SQLite blocked
        items = [
            _make_item(1, title="星海远征", remarks="HD"),
            _make_item(2, title="三体 第一季", remarks="全30集"),
            _make_item(3, title="绝命毒师 第五季", remarks="完结"),
            _make_item(4, title="未收录测试片", remarks="HD"),
        ]
        model = _CinemaGridModel()
        model.set_items(items)
        cache = _PosterCache(disk_dir=None, max_items=16)
        delegate = _CinemaPosterDelegate(
            cache=cache,
            request_poster_fn=lambda _u: None,
            watchlist_keys_fn=lambda: set(),
            rating_lookup_fn=lambda it: resolve_rating_badge(it.title, remarks=it.remarks, store=store, year=it.year),
        )
        canvas = QImage(_CARD_W, _CARD_H, QImage.Format_ARGB32)
        canvas.fill(QColor("#111111"))
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, _CARD_W, _CARD_H)
        painter = QPainter(canvas)
        try:
            for row in range(len(items)):
                delegate.paint(painter, opt, model.index(row, 0))
        finally:
            painter.end()
    finally:
        monkeypatch.undo()
        store.close()


def test_metadata_rating_cache_concurrent_thread_safety() -> None:
    errors: list[str] = []
    stop_evt = threading.Event()

    def _writer() -> None:
        try:
            for i in range(60):
                update_rating_cache(f"并发影片{i % 10}", f"{8.0 + (i % 10) * 0.1:.1f}")
                if i % 15 == 0:
                    warm_rating_cache({f"并发批量{i}": "8.8"})
        except BaseException as exc:  # noqa: BLE001
            errors.append(f"writer: {type(exc).__name__}: {exc}")
        finally:
            stop_evt.set()

    def _reader(tid: int) -> None:
        try:
            i = 0
            while not stop_evt.is_set() or i < 200:
                r1 = lookup_rating_fast("三体 第一季")
                assert r1 == "8.7"
                _ = lookup_rating_fast(f"并发影片{(tid + i) % 10} 第二季")
                _ = lookup_rating_fast("绝命毒师 第五季")
                i += 1
        except BaseException as exc:  # noqa: BLE001
            errors.append(f"reader-{tid}: {type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=_writer)] + [threading.Thread(target=_reader, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
        assert not t.is_alive()
    assert errors == []


# ==============================================================================
# 3. Coalesced Async Watch-Progress Writer, Sync Compat, Flush-on-Close & gc.disable()
# ==============================================================================


def test_async_coalesced_progress_writes_and_sync_save_progress_compat(tmp_path: Path) -> None:
    store = CinemaStore(tmp_path, write_coalesce_delay_sec=0.04)
    try:
        # 1) Immediate synchronous save_progress compatibility (CinemaItem & direct source_id/vod_id kwargs)
        sync_item = _make_item(1, source_id="src_sync", vod_id="vod_sync_1", title="三体")
        store.save_progress(
            sync_item,
            route_name="主线",
            episode_index=2,
            episode_name="第03集",
            episode_url="https://cdn.example.invalid/ep3.m3u8",
            position_ms=42_000,
            duration_ms=2_700_000,
        )
        got_sync = store.get_progress(sync_item.key)
        assert got_sync is not None
        assert got_sync.position_ms == 42_000
        assert got_sync.episode_index == 2

        store.save_progress(
            source_id="src_kw",
            vod_id="vod_kw_9",
            title="漫长的季节",
            route_name="极速",
            episode_index=4,
            episode_name="第05集",
            episode_url="https://cdn.example.invalid/ep5.m3u8",
            position_ms=99_000,
            duration_ms=3_600_000,
        )
        got_kw = store.find_progress(source_id="src_kw", vod_id="vod_kw_9")
        assert got_kw is not None
        assert got_kw.position_ms == 99_000
        assert got_kw.episode_name == "第05集"

        # 2) Rapid 100 async updates for the SAME (source_id, vod_id) coalesce without blocking caller
        same_item_with_poster = _make_item(
            10,
            source_id="src_fast",
            vod_id="vod_coal_1",
            title="绝命毒师 第五季",
            poster_url="https://img.example.invalid/bb.jpg",
        )
        same_item_no_poster = _make_item(
            10,
            source_id="src_fast",
            vod_id="vod_coal_1",
            title="绝命毒师 第五季",
            poster_url="",
        )
        other_item = _make_item(
            11,
            source_id="src_fast",
            vod_id="vod_coal_2",
            title="繁花",
            poster_url="https://img.example.invalid/fh.jpg",
        )

        t0 = time.perf_counter()
        for step in range(1, 101):
            store.save_progress_async(
                same_item_with_poster if step == 1 else same_item_no_poster,
                route_name="线路A",
                episode_index=step // 25,
                episode_name=f"第{step // 25 + 1:02d}集",
                episode_url=f"https://cdn.example.invalid/bb_{step}.m3u8",
                position_ms=step * 5_000,
                duration_ms=2_800_000,
            )
        # Also enqueue a distinct (source_id, vod_id) in the same burst
        for step in range(1, 11):
            store.save_progress_async(
                other_item,
                route_name="线路B",
                episode_index=1,
                episode_name="第02集",
                episode_url="https://cdn.example.invalid/fh_2.m3u8",
                position_ms=step * 3_000,
                duration_ms=2_400_000,
            )
        enqueue_ms = (time.perf_counter() - t0) * 1000.0
        assert enqueue_ms < 80.0, f"110 async progress enqueues blocked caller for {enqueue_ms:.2f}ms"

        assert store.flush_pending_writes(timeout=5.0) is True
        assert store.pending_write_count() == 0

        stats = store.async_write_stats()
        assert stats["coalesced"] >= 100, f"Expected heavy coalescing, got {stats}"
        assert stats["committed_batches"] <= 3, f"Expected <=3 SQLite batches for 110 coalesced writes, got {stats}"
        assert stats["committed_rows"] <= 4, f"Expected <=4 SQLite rows for 2 distinct items, got {stats}"

        # Final persisted rows reflect latest positions AND preserved poster from first coalesced write
        persisted_bb = store.find_progress(source_id="src_fast", vod_id="vod_coal_1")
        assert persisted_bb is not None
        assert persisted_bb.position_ms == 500_000
        assert persisted_bb.episode_index == 4
        assert persisted_bb.poster_url == "https://img.example.invalid/bb.jpg"

        persisted_fh = store.find_progress(source_id="src_fast", vod_id="vod_coal_2")
        assert persisted_fh is not None
        assert persisted_fh.position_ms == 30_000

        # 3) Synchronous delete_history cancels superseded pending async write so deleted row never resurrects
        store.save_progress_async(other_item, route_name="线路B", episode_index=2, episode_name="第03集", episode_url="https://cdn.example.invalid/fh_3.m3u8", position_ms=77_000, duration_ms=2_400_000)
        store.delete_history(other_item.key)
        assert store.flush_pending_writes(timeout=5.0) is True
        assert store.get_progress(other_item.key) is None
    finally:
        store.close()


def test_async_progress_flush_on_close_persistence_and_reopen(tmp_path: Path) -> None:
    store = CinemaStore(tmp_path, write_coalesce_delay_sec=0.25)
    items = [
        _make_item(i, source_id="src_close", vod_id=f"vod_c{i}", title=f"收尾测试剧{i}")
        for i in range(1, 6)
    ]

    # Burst enqueue then immediately close() WITHOUT calling flush_pending_writes()
    for round_i in range(1, 21):
        for idx, it in enumerate(items, start=1):
            store.save_progress_async(
                it,
                route_name="主线",
                episode_index=idx,
                episode_name=f"第{idx:02d}集",
                episode_url=f"https://cdn.example.invalid/c{idx}.m3u8",
                position_ms=round_i * 5_000 + idx * 100,
                duration_ms=3_000_000,
            )

    t0 = time.perf_counter()
    store.close()
    close_sec = time.perf_counter() - t0
    assert close_sec < 2.0, f"close() took too long draining async queue: {close_sec:.3f}s"
    assert store._conn is None
    assert store._writer_thread is None
    assert store.pending_write_count() == 0

    # Reopen brand-new store on same directory and verify every final progress survived
    reopened = CinemaStore(tmp_path)
    try:
        for idx, it in enumerate(items, start=1):
            got = reopened.find_progress(source_id="src_close", vod_id=f"vod_c{idx}")
            assert got is not None, f"Missing persisted progress for vod_c{idx} after flush-on-close"
            assert got.position_ms == 20 * 5_000 + idx * 100
            assert got.episode_index == idx
    finally:
        reopened.close()

    # Calling save_progress_async again on a previously closed store cleanly restarts writer & drains on close
    store.save_progress_async(
        items[0],
        route_name="主线",
        episode_index=9,
        episode_name="第10集",
        episode_url="https://cdn.example.invalid/c1_10.m3u8",
        position_ms=888_000,
        duration_ms=3_000_000,
    )
    store.close()
    verify = CinemaStore(tmp_path)
    try:
        got = verify.get_progress(items[0].key)
        assert got is not None and got.position_ms == 888_000 and got.episode_index == 9
    finally:
        verify.close()


def test_clean_directory_rmtree_under_gc_disable_zero_wal_leaks(tmp_path: Path) -> None:
    work_dir = tmp_path / "gc_disabled_cinema_store"
    work_dir.mkdir(parents=True, exist_ok=True)

    was_gc_enabled = gc.isenabled()
    gc.disable()
    try:
        for cycle in range(3):
            store = CinemaStore(work_dir, write_coalesce_delay_sec=0.01)
            item = _make_item(cycle + 1, source_id="src_gc", vod_id=f"vod_gc_{cycle}", title="三体 第一季")
            store.save_cached_metadata(f"句柄测试片_{cycle}", rating="8.9", summary="无句柄泄漏")
            warm_rating_cache(store)
            assert lookup_rating_fast(f"句柄测试片_{cycle}") == "8.9"

            # Sync + rapid async coalesced writes + explicit flush + close-drain write
            store.save_progress(
                item,
                route_name="主线",
                episode_index=0,
                episode_name="第01集",
                episode_url="https://cdn.example.invalid/gc1.m3u8",
                position_ms=10_000,
                duration_ms=2_000_000,
            )
            for tick in range(1, 25):
                store.save_progress_async(
                    item,
                    route_name="主线",
                    episode_index=1,
                    episode_name="第02集",
                    episode_url="https://cdn.example.invalid/gc2.m3u8",
                    position_ms=tick * 5_000,
                    duration_ms=2_000_000,
                )
            assert store.flush_pending_writes(timeout=5.0) is True
            # Queue one more right before close() so close() drains it and releases WAL cleanly
            store.save_progress_async(
                item,
                route_name="主线",
                episode_index=2,
                episode_name="第03集",
                episode_url="https://cdn.example.invalid/gc3.m3u8",
                position_ms=150_000,
                duration_ms=2_000_000,
            )
            _ = store.list_history(limit=20)
            store.close()
            assert store._conn is None
            assert store._writer_thread is None

        # Must delete DB + any WAL/SHM files immediately on Windows with GC STILL disabled!
        assert gc.isenabled() is False
        shutil.rmtree(work_dir)
        assert not work_dir.exists()
    finally:
        if was_gc_enabled:
            gc.enable()


def test_d05_owned_files_pass_privacy_gate_zero_hits() -> None:
    from tools import privacy_gate

    repo_root = Path(__file__).resolve().parent.parent
    owned = (
        repo_root / "cozone" / "core" / "cinema_curated.py",
        repo_root / "cozone" / "core" / "cinema_metadata.py",
        repo_root / "cozone" / "core" / "cinema_store.py",
        repo_root / "tests" / "test_v140_d05_cinema_meta_store.py",
    )
    needles = privacy_gate.words()
    assert needles, "privacy_gate.words() must return active needles"
    for fp in owned:
        raw = fp.read_bytes()
        assert not privacy_gate.hit(fp.name.encode("utf-8") + b"\n" + raw, needles), (
            f"privacy_gate hit in {fp.relative_to(repo_root).as_posix()}"
        )

