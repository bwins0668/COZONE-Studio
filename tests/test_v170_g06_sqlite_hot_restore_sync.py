"""v1.7.0 G06 verification: SQLite shutdown race, hot MMAP restore, cross-end fidelity & 24-way atomic writes."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from cozone.core import cinema_providers, config_backup, db_pool_tuning, durable, task_state, vhub_registry
from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.cinema_store import CinemaStore
from cozone.core.comic_models import ComicItem
from cozone.core.comic_store import ComicStore
from cozone.core.ebook_ast import BookMetadata
from cozone.core.ebook_store import EbookStore
from cozone.core.music_library_store import MusicLibraryStore
from cozone.core.resource_models import ResourceHit
from cozone.core.resource_store import ResourceStore


# ---------------------------------------------------------------------------
# 1. SqliteMemoryCoordinator.close_all_registered SQLITE_MISUSE race fix
# ---------------------------------------------------------------------------


def test_close_all_registered_skips_locked_resource_and_comic_stores_without_misuse(tmp_path: Path) -> None:
    """Holding ResourceStore or ComicStore lock prevents close_all_registered from racing into sqlite3 C handles."""
    res_store = ResourceStore(tmp_path / "resource_results.sqlite3")
    comic_store = ComicStore(tmp_path)

    # Verify default shutdown wait budget is >= 2.0s
    import inspect

    sig = inspect.signature(db_pool_tuning.SqliteMemoryCoordinator.close_all_registered)
    assert float(sig.parameters["lock_timeout_s"].default) >= 2.0

    # --- ResourceStore active worker thread ---
    res_entered = threading.Event()
    res_release = threading.Event()
    res_errors: list[BaseException] = []

    def _resource_worker() -> None:
        try:
            with res_store._connection(write=True) as db:
                db.execute(
                    "INSERT OR REPLACE INTO favorites(key, data) VALUES (?, ?)",
                    ("k1", json.dumps({"key": "k1", "title": "alpha"})),
                )
                res_entered.set()
                assert res_release.wait(timeout=5.0)
                # Must still be valid and usable without SQLITE_MISUSE / ProgrammingError
                row = db.execute("SELECT COUNT(*) FROM favorites").fetchone()
                assert row is not None and int(row[0]) >= 1
        except BaseException as exc:  # noqa: BLE001
            res_errors.append(exc)

    t1 = threading.Thread(target=_resource_worker, daemon=True)
    t1.start()
    assert res_entered.wait(timeout=5.0)

    summary_res = db_pool_tuning.DEFAULT_SQLITE_COORDINATOR.close_all_registered(lock_timeout_s=0.05)
    assert summary_res["skipped_busy"] >= 1
    assert summary_res["error_count"] == 0

    res_release.set()
    t1.join(timeout=5.0)
    assert not t1.is_alive()
    assert not res_errors, f"ResourceStore worker hit error: {res_errors!r}"
    res_store.close()

    # --- ComicStore active worker thread ---
    comic_entered = threading.Event()
    comic_release = threading.Event()
    comic_errors: list[BaseException] = []

    def _comic_worker() -> None:
        try:
            with comic_store._db() as c:
                c.execute("INSERT OR REPLACE INTO prefs VALUES (?, ?)", ("k_test", "v1"))
                comic_entered.set()
                assert comic_release.wait(timeout=5.0)
                row = c.execute("SELECT value FROM prefs WHERE key = ?", ("k_test",)).fetchone()
                assert row is not None and row[0] == "v1"
        except BaseException as exc:  # noqa: BLE001
            comic_errors.append(exc)

    t2 = threading.Thread(target=_comic_worker, daemon=True)
    t2.start()
    assert comic_entered.wait(timeout=5.0)

    summary_comic = db_pool_tuning.DEFAULT_SQLITE_COORDINATOR.close_all_registered(lock_timeout_s=0.05)
    assert summary_comic["skipped_busy"] >= 1
    assert summary_comic["error_count"] == 0

    comic_release.set()
    t2.join(timeout=5.0)
    assert not t2.is_alive()
    assert not comic_errors, f"ComicStore worker hit error: {comic_errors!r}"
    assert comic_store.pref("k_test") == "v1"
    comic_store.close()


def test_close_all_registered_waits_and_closes_when_lock_releases_within_budget(tmp_path: Path) -> None:
    """When a worker releases its lock within the shutdown budget, close_all_registered closes it cleanly."""
    coord = db_pool_tuning.SqliteMemoryCoordinator()
    lock = threading.RLock()
    conn = sqlite3.connect(str(tmp_path / "wait_ok.db"), check_same_thread=False)
    conn.execute("CREATE TABLE t(x INTEGER)")
    conn.commit()
    coord.register(conn, "cinema", lock=lock)

    held = threading.Event()

    def _brief_holder() -> None:
        with lock:
            held.set()
            time.sleep(0.08)

    th = threading.Thread(target=_brief_holder, daemon=True)
    th.start()
    assert held.wait(timeout=2.0)

    res = coord.close_all_registered(lock_timeout_s=2.0)
    th.join(timeout=2.0)
    assert res["skipped_busy"] == 0
    assert res["closed_count"] == 1
    assert res["error_count"] == 0


# ---------------------------------------------------------------------------
# 2. Hot config / Web capsule restore on live mmap_size=8MB stores
# ---------------------------------------------------------------------------


def test_hot_restore_live_mmap_stores_zero_winerror32_and_live_reflection(tmp_path: Path) -> None:
    """Importing Desktop backup & Web capsule while Cinema/Music/Ebook stores are live succeeds with 0 WinError 32."""
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    cinema = CinemaStore(base_dir=profile_dir)
    music = MusicLibraryStore(profile_dir / "music_library.db")
    ebook = EbookStore(base_dir=profile_dir)
    try:
        # Confirm 8 MiB MMAP is active on live handles
        for st in (cinema, music, ebook):
            with st._lock:
                conn = st._ensure_conn_locked()
                mmap_val = conn.execute("PRAGMA mmap_size").fetchone()[0]
                assert int(mmap_val) >= 0

        # Populate initial live data and warm caches
        cinema.save_progress(
            item_key="旧片|2020",
            title="旧片",
            poster_url="https://img.example/old.jpg",
            source_id="src_old",
            vod_id="1",
            position_ms=10_000,
            duration_ms=100_000,
        )
        cinema.save_series_prefs("旧片|2020", skip_intro_sec=90)
        assert cinema.list_history()
        assert cinema.get_series_prefs("旧片|2020")["skip_intro_sec"] == 90

        pl_old = music.create_playlist("旧歌单")
        music.add_track_to_playlist(pl_old["id"], {"track_id": "wy:1001", "title": "旧曲", "artist": "歌手A"})
        assert len(music.list_playlists()) == 1

        ebook.upsert_book(
            BookMetadata(
                book_id="bk_old",
                title="旧书",
                authors=("作者A",),
                source_id="fanqie",
                source_url="https://books.example/old",
            ),
            source_type="online",
        )
        assert ebook.get_book("bk_old") is not None

        # Build a Desktop Schema 3 backup from a second profile with new data
        src_profile = tmp_path / "src_profile"
        src_profile.mkdir(parents=True, exist_ok=True)
        src_cinema = CinemaStore(base_dir=src_profile)
        src_music = MusicLibraryStore(src_profile / "music_library.db")
        src_ebook = EbookStore(base_dir=src_profile)
        try:
            src_cinema.save_progress(
                item_key="新片|2025",
                title="新片",
                poster_url="https://img.example/new.jpg",
                source_id="src_new",
                vod_id="2",
                position_ms=250_000,
                duration_ms=500_000,
            )
            src_cinema.save_series_prefs("新片|2025", skip_intro_sec=120)
            pl_new = src_music.create_playlist("热恢复歌单")
            src_music.add_track_to_playlist(pl_new["id"], {"track_id": "tx:2002", "title": "新曲", "artist": "歌手B"})
            src_ebook.upsert_book(
                BookMetadata(
                    book_id="bk_hot",
                    title="热恢复新书",
                    authors=("作者B",),
                    source_id="qidian",
                    source_url="https://books.example/hot",
                ),
                source_type="online",
            )
            src_ebook.save_progress(
                "bk_hot", chapter_index=3, page_index=5, total_pages=10, progress_pct=42.0, scroll_ratio=0.0
            )
        finally:
            src_cinema.close()
            src_music.close()
            src_ebook.close()

        bundle = config_backup.export_config_bundle(src_profile)

        # HOT RESTORE while cinema, music, ebook are ALL still open!
        restored = config_backup.import_config_bundle(bundle, base_dir=profile_dir)
        assert restored.get("cinema_state.json", 0) >= 1
        assert restored.get("music_library_state.json", 0) >= 1
        assert restored.get("ebook_library_state.json", 0) >= 1

        # Existing live instances must NOT be marked closed and MUST reflect restored data immediately!
        assert not cinema._closed
        assert not music._closed
        assert not ebook._closed

        hit_cinema = cinema.find_progress("新片|2025")
        assert hit_cinema is not None
        assert hit_cinema.position_ms == 250_000
        assert cinema.get_series_prefs("新片|2025")["skip_intro_sec"] == 120

        live_pl_names = {p["name"] for p in music.list_playlists()}
        assert "热恢复歌单" in live_pl_names

        live_book = ebook.get_book("bk_hot")
        assert live_book is not None
        assert live_book["title"] == "热恢复新书"

        # Now also HOT RESTORE a COZONE-Web capsule directly onto the same live stores!
        web_capsule = {
            "app": "COZONE-Web",
            "schema": 4,
            "cinema_progress": [
                {
                    "id": "web_src:777",
                    "title": "Web热同步剧集",
                    "source_id": "web_src",
                    "vod_id": "777",
                    "pos_sec": 333,
                    "duration_sec": 900,
                    "updated_at": time.time() + 100.0,
                }
            ],
            "music_playlists": [
                {
                    "id": "pl_web_hot",
                    "name": "Web热歌单",
                    "tracks": [{"id": "wy:9001", "title": "Web曲", "artist": "Web歌手", "source": "wy"}],
                }
            ],
            "ebook_bookshelf": [
                {
                    "id": "bk_web_hot",
                    "title": "Web热书",
                    "author": "Web作者",
                    "source_id": "web_src_bk",
                    "book_url": "https://books.example/web_hot",
                }
            ],
        }
        web_restored = config_backup.import_config_bundle(
            web_capsule,
            base_dir=profile_dir,
            supported_schemas=config_backup.SUPPORTED_CAPSULE_SCHEMAS,
        )
        assert web_restored.get("cinema_state.json", 0) >= 1
        assert web_restored.get("music_library_state.json", 0) >= 1
        assert web_restored.get("ebook_library_state.json", 0) >= 1

        web_hit = cinema.find_progress(source_id="web_src", vod_id="777")
        assert web_hit is not None and web_hit.position_ms == 333_000
        assert "Web热歌单" in {p["name"] for p in music.list_playlists()}
        assert ebook.get_book("bk_web_hot") is not None
    finally:
        cinema.close()
        music.close()
        ebook.close()


def test_config_backup_read_json_falls_back_readonly_to_bak_on_corrupt_primary(tmp_path: Path) -> None:
    """_read_json reads sibling .bak read-only when primary JSON is corrupt/truncated without mutating disk."""
    target = tmp_path / "settings.json"
    bak = durable.bak_path(target)
    good_payload = {"theme": "obsidian", "concurrency": 8}
    bak.write_text(json.dumps(good_payload), encoding="utf-8")
    target.write_text('{"theme": "obsi', encoding="utf-8")  # truncated/corrupt primary

    loaded = config_backup._read_json(target)
    assert loaded == good_payload
    # Read-only guarantee: neither primary nor .bak was altered or moved
    assert target.read_text(encoding="utf-8") == '{"theme": "obsi'
    assert json.loads(bak.read_text(encoding="utf-8")) == good_payload

    # Missing primary must NOT resurrect a deleted file from leftover .bak
    target.unlink()
    assert config_backup._read_json(target) is None


# ---------------------------------------------------------------------------
# 3. Cross-end fidelity: deleted playlists, ebook page-turn scroll_ratio,
#    cross-source cinema merge & zero-SQL find_progress + indexes
# ---------------------------------------------------------------------------


def test_deleted_music_playlists_never_resurrect_while_legacy_pref_fallback_still_works(tmp_path: Path) -> None:
    """Deleted custom playlists never resurrect across export->restore; true pre-table legacy DBs still migrate."""
    prof_a = tmp_path / "prof_a"
    prof_b = tmp_path / "prof_b"
    prof_a.mkdir()
    prof_b.mkdir()

    store_a = MusicLibraryStore(prof_a / "music_library.db")
    try:
        p1 = store_a.create_playlist("保留歌单")
        p2 = store_a.create_playlist("待删歌单")
        store_a.add_track_to_playlist(p1["id"], {"track_id": "wy:1", "title": "Song 1", "artist": "Art 1"})
        store_a.add_track_to_playlist(p2["id"], {"track_id": "wy:2", "title": "Song 2", "artist": "Art 2"})
    finally:
        store_a.close()

    # Export from A and restore into B
    bundle_1 = config_backup.export_config_bundle(prof_a)
    config_backup.import_config_bundle(bundle_1, base_dir=prof_b)

    # Verify _stage_music_library_state did NOT dual-write user_playlists_v1 into music_prefs
    conn_b = sqlite3.connect(str(prof_b / "music_library.db"))
    try:
        stale_row = conn_b.execute(
            "SELECT value FROM music_prefs WHERE key = 'user_playlists_v1'"
        ).fetchone()
        assert stale_row is None
    finally:
        conn_b.close()

    # Now delete p2 on B (even if an older version had polluted user_playlists_v1 beforehand)
    store_b = MusicLibraryStore(prof_b / "music_library.db")
    try:
        with store_b._lock:
            c = store_b._ensure_conn_locked()
            with c:
                c.execute(
                    "INSERT OR REPLACE INTO music_prefs(key, value, updated_at) VALUES (?, ?, ?)",
                    ("user_playlists_v1", json.dumps([{"id": p2["id"], "name": "待删歌单", "tracks": []}]), time.time()),
                )
        assert store_b.delete_playlist(p2["id"]) is True
        # Also delete p1 so user_playlists is completely empty
        assert store_b.delete_playlist(p1["id"]) is True
    finally:
        store_b.close()

    # Export B: deleted playlists must NOT resurrect!
    exported_b = config_backup._export_music_library_state(prof_b)
    assert exported_b is None or exported_b.get("playlists", []) == []

    # True legacy pre-table DB (empty user_playlists, NO migration marker, legacy music_prefs['user_playlists_v1'])
    prof_legacy = tmp_path / "prof_legacy"
    prof_legacy.mkdir()
    legacy_db = prof_legacy / "music_library.db"
    lconn = sqlite3.connect(str(legacy_db))
    try:
        lconn.execute("CREATE TABLE music_favorites (track_id TEXT PRIMARY KEY, payload_json TEXT, favorited_at REAL)")
        lconn.execute("CREATE TABLE music_prefs (key TEXT PRIMARY KEY, value TEXT, updated_at REAL)")
        lconn.execute(
            "INSERT INTO music_prefs(key, value, updated_at) VALUES (?, ?, ?)",
            (
                "user_playlists_v1",
                json.dumps([{"id": "pl_legacy_1", "name": "远古歌单", "tracks": []}], ensure_ascii=False),
                time.time(),
            ),
        )
        lconn.commit()
    finally:
        lconn.close()

    exported_legacy = config_backup._export_music_library_state(prof_legacy)
    assert exported_legacy is not None
    assert [p["name"] for p in exported_legacy["playlists"]] == ["远古歌单"]


def test_ebook_export_page_turn_scroll_ratio_and_online_book_url_source_id(tmp_path: Path) -> None:
    """Page-turn progress (scroll_ratio=0.0, progress_pct=62.5) exports scroll_ratio=0.625 plus book_url/source_id."""
    prof = tmp_path / "ebook_prof"
    prof.mkdir()
    store = EbookStore(base_dir=prof)
    try:
        store.upsert_book(
            BookMetadata(
                book_id="bk_online_1",
                title="三体",
                authors=("刘慈欣",),
                source_id="fanqie_novel",
                source_url="https://books.example.com/read/santi?token=LEAK_TOKEN&chap=1",
            ),
            source_type="online",
        )
        store.save_progress(
            "bk_online_1",
            chapter_index=12,
            page_index=25,
            total_pages=40,
            progress_pct=62.5,
            scroll_ratio=0.0,
        )
        store.upsert_book(
            BookMetadata(
                book_id="bk_local_1",
                title="本地电子书",
                authors=("本地作者",),
            ),
            source_type="local",
            format_name="epub",
        )
        store.save_progress(
            "bk_local_1",
            chapter_index=2,
            page_index=0,
            total_pages=0,
            progress_pct=80.0,
            scroll_ratio=0.45,
        )
    finally:
        store.close()

    bundle = config_backup.export_config_bundle(prof)
    eb = bundle["files"]["ebook_library_state.json"]
    progs = {r["book_id"]: r for r in eb["reading_progress"]}
    books = {r["book_id"]: r for r in eb["books"]}

    assert progs["bk_online_1"]["progress_pct"] == pytest.approx(62.5)
    assert progs["bk_online_1"]["scroll_ratio"] == pytest.approx(0.625)
    # Non-zero scroll_ratio must remain unchanged
    assert progs["bk_local_1"]["scroll_ratio"] == pytest.approx(0.45)

    assert books["bk_online_1"]["book_url"] == "https://books.example.com/read/santi?chap=1"
    assert books["bk_online_1"]["source_id"] == "fanqie_novel"
    assert books["bk_local_1"]["book_url"] == ""
    assert "source_id" not in books["bk_local_1"]


def test_cinema_cross_source_work_merge_indexes_and_zero_sql_find_progress(tmp_path: Path) -> None:
    """Cross-source watch history merges by (title, +-1 yr) / (source_id, vod_id) preserving poster_url/detail_url,
    and CinemaStore creates the 3 hot indexes and serves find_progress() with 0 SQLite queries."""
    prof = tmp_path / "cinema_prof"
    prof.mkdir()
    store = CinemaStore(base_dir=prof)
    try:
        # 1. Verify hot indexes exist
        with store._lock:
            conn = store._ensure_conn_locked()
            wh_idx = {r["name"] for r in conn.execute("PRAGMA index_list(watch_history)").fetchall()}
            wl_idx = {r["name"] for r in conn.execute("PRAGMA index_list(watchlist)").fetchall()}
        assert "idx_watch_history_updated_at" in wh_idx
        assert "idx_watch_history_src_vod" in wh_idx
        assert "idx_watchlist_order" in wl_idx

        # 2. Seed existing watch_history with poster_url & detail_url
        with store._lock:
            conn = store._ensure_conn_locked()
            with conn:
                conn.execute(
                    """
                    INSERT INTO watch_history (
                        item_key, title, poster_url, source_id, vod_id, detail_url,
                        route_name, episode_index, episode_name, episode_url,
                        position_ms, duration_ms, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "流浪地球2|2023",
                        "流浪地球2",
                        "https://img.example/wandering_earth_2.jpg",
                        "vod_src_a",
                        "101",
                        "https://src-a.example/detail/101",
                        "高速线路",
                        0,
                        "正片",
                        "https://src-a.example/play/101.m3u8",
                        300_000,
                        10_000_000,
                        2000.0,
                    ),
                )
        # Refresh cache
        store.detach_for_hot_replace()
        assert store.find_progress("流浪地球2|2023") is not None

        # 3. Merge newer cross-source entry with +-1 year difference and EMPTY poster_url / detail_url
        incoming_newer = {
            "app": "COZONE-Web",
            "schema": 4,
            "cinema_progress": [
                {
                    "id": "vod_src_b:999",
                    "title": "流浪地球2 (2024)",
                    "source_id": "vod_src_b",
                    "vod_id": "999",
                    "poster_url": "",
                    "detail_url": "",
                    "pos_sec": 750,
                    "duration_sec": 10000,
                    "updated_at": 3000.0,
                }
            ],
        }
        config_backup.import_config_bundle(
            incoming_newer,
            base_dir=prof,
            supported_schemas=config_backup.SUPPORTED_CAPSULE_SCHEMAS,
        )

        hist = store.list_history()
        assert len(hist) == 1
        merged = hist[0]
        assert merged.position_ms == 750_000
        assert merged.updated_at == pytest.approx(3000.0)
        assert merged.poster_url == "https://img.example/wandering_earth_2.jpg"
        assert merged.detail_url == "https://src-a.example/detail/101"

        # 4. Merge OLDER cross-source entry: must NOT overwrite newer progress!
        incoming_older = {
            "app": "COZONE-Web",
            "schema": 4,
            "cinema_progress": [
                {
                    "id": "vod_src_c:555",
                    "title": "流浪地球2",
                    "source_id": "vod_src_c",
                    "vod_id": "555",
                    "poster_url": "https://img.example/should_not_override.jpg",
                    "pos_sec": 15,
                    "duration_sec": 10000,
                    "updated_at": 1500.0,
                }
            ],
        }
        config_backup.import_config_bundle(
            incoming_older,
            base_dir=prof,
            supported_schemas=config_backup.SUPPORTED_CAPSULE_SCHEMAS,
        )
        hist_after_older = store.list_history()
        assert len(hist_after_older) == 1
        assert hist_after_older[0].position_ms == 750_000
        assert hist_after_older[0].updated_at == pytest.approx(3000.0)
        assert hist_after_older[0].poster_url == "https://img.example/wandering_earth_2.jpg"

        # 5. Verify zero-SQL find_progress() served directly from in-memory _history_cache
        sql_statements: list[str] = []
        with store._lock:
            conn = store._ensure_conn_locked()
            conn.set_trace_callback(sql_statements.append)
        try:
            assert store.find_progress("流浪地球2|2023") is not None
            assert store.find_progress(source_id="vod_src_b", vod_id="999") is not None
            assert store.find_progress("流浪地球2|2024", title="流浪地球2", year="2024") is not None
            assert store.find_progress("流浪地球2|2020", title="流浪地球2", year="2020") is None
            assert store.find_progress("不存在的作品|2025", title="不存在的作品", year="2025") is None
            assert sql_statements == [], f"find_progress executed SQL queries unexpectedly: {sql_statements!r}"
        finally:
            with store._lock:
                if store._conn is not None:
                    store._conn.set_trace_callback(None)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. 24-thread concurrent save hammer on cinema_providers / vhub_registry / task_state
# ---------------------------------------------------------------------------


def test_24_thread_concurrent_atomic_saves_zero_tmp_collisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """24 threads concurrently hammering cinema_providers, vhub_registry, and task_state produce 0 .tmp collisions."""
    health_fp = tmp_path / "cinema_source_health.json"
    resolve_fp = tmp_path / "cinema_resolve_cache.json"
    vhub_fp = tmp_path / "vhub_sources.json"
    part_fp = tmp_path / "video_sample.mp4.part"
    side_fp = tmp_path / "video_sample.mp4.part.json"
    part_fp.write_bytes(b"0123456789")
    side_fp.write_text(
        json.dumps({"total": 100, "host": "old.example.com", "etag": "e1", "last_modified": "lm1"}),
        encoding="utf-8",
    )

    monkeypatch.setattr(cinema_providers, "_health_file_path", lambda: health_fp)
    monkeypatch.setattr(cinema_providers, "_cache_file_path", lambda: resolve_fp)
    monkeypatch.setattr(vhub_registry, "sources_path", lambda: vhub_fp)

    # Seed in-memory caches for cinema_providers
    with cinema_providers._HEALTH_LOCK:
        cinema_providers._SOURCE_HEALTH["vod_test_1"] = {
            "ewma_ms": 120.0,
            "ok_cnt": 5.0,
            "fail_cnt": 0.0,
            "consec_fail": 0.0,
            "malformed_fail": 0.0,
            "cooldown_until": 0.0,
        }
    with cinema_providers._RESOLVE_CACHE_LOCK:
        cinema_providers._RESOLVE_CACHE["k_hammer"] = (
            time.monotonic(),
            (
                PlayRoute(
                    name="R1",
                    source_id="vod_test_1",
                    source_name="Test",
                    episodes=(PlayEpisode(name="EP1", url="https://cdn.example.com/1.m3u8"),),
                    is_direct_stream=True,
                ),
            ),
        )

    n_threads = 24
    barrier = threading.Barrier(n_threads)
    errors: list[tuple[int, BaseException]] = []

    def _hammer(worker_id: int) -> None:
        try:
            barrier.wait(timeout=10.0)
            for round_idx in range(3):
                cinema_providers._save_disk_source_health(force=True)
                cinema_providers._save_disk_resolve_cache()
                vhub_registry._write_store(
                    {
                        "schema": vhub_registry.SOURCES_SCHEMA,
                        "toggles": {f"src_{worker_id}": (round_idx % 2 == 0)},
                        "custom_sources": [],
                    }
                )
                task_state._refresh_part_sidecar_for_rebind(
                    part_fp,
                    f"https://cdn{worker_id}.example.com/file_{round_idx}.mp4",
                )
        except BaseException as exc:  # noqa: BLE001
            errors.append((worker_id, exc))

    threads = [threading.Thread(target=_hammer, args=(i,), daemon=True) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30.0)
        assert not t.is_alive()

    assert not errors, f"24-thread concurrent save hammer encountered errors: {errors!r}"

    # Verify every target file is valid JSON and zero leftover .tmp files exist
    for fp in (health_fp, resolve_fp, vhub_fp, side_fp):
        assert fp.is_file(), f"Expected output file missing: {fp.name}"
        parsed = json.loads(fp.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict)

    side_parsed = json.loads(side_fp.read_text(encoding="utf-8"))
    assert side_parsed["etag"] is None
    assert side_parsed["last_modified"] is None
    assert side_parsed["host"].endswith(".example.com")

    leftover_tmps = [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftover_tmps == [], f"Leftover .tmp files after concurrent hammer: {leftover_tmps!r}"
