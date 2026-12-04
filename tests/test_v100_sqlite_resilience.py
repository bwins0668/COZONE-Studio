"""v1.0.0 SQLite corruption auto-quarantine recovery, 16-thread lock contention & deterministic Windows close tests."""
from __future__ import annotations

import gc
import logging
from pathlib import Path
import shutil
import sqlite3
import threading
import types

import pytest

from cozone.core import diagnostics, durable
from cozone.core.cinema_models import CinemaItem
from cozone.core.cinema_store import SQLITE_BUSY_TIMEOUT_MS as CINEMA_BUSY_MS, CinemaStore
from cozone.core.music_library_store import (
    SQLITE_BUSY_TIMEOUT_MS as MUSIC_BUSY_MS,
    LocalMusicTrack,
    MusicLibraryStore,
)


def _sample_cinema_item(idx: int = 1) -> CinemaItem:
    return CinemaItem(
        key=f"v100_item_{idx}|2026",
        title=f"测试影片 {idx}",
        source_id="src_test",
        source_name="测试源",
        vod_id=f"vod_{idx}",
        year="2026",
        category="电影",
        remarks="HD",
    )


def _sample_music_track(tmp_dir: Path, idx: int = 1) -> LocalMusicTrack:
    track_path = str((tmp_dir / f"track_{idx:03d}.flac").resolve())
    return LocalMusicTrack(
        id=f"trk_{idx:04d}",
        path=track_path,
        title=f"测试曲目 {idx}",
        artist="测试歌手",
        album="测试专辑",
        codec="flac",
        sample_rate=96000,
        bit_depth=24,
        bitrate=2_304_000,
        duration_sec=215.5,
        size_bytes=60_000_000,
        mtime_ns=1_700_000_000_000_000_000 + idx,
        lossless=True,
    )


def _build_corrupt_payload(seed_dir: Path, mode: str) -> bytes:
    if mode == "garbage":
        return b"NOT_A_SQLITE_DATABASE_POWER_LOSS_JUNK_" * 16
    if mode == "zeros":
        return b"\x00" * 1024
    if mode == "truncated_header":
        return b"SQLite format 3\x00\x10\x00\x02\x02\x00@  "

    seed_db = seed_dir / f"_seed_{mode}.db"
    conn = sqlite3.connect(str(seed_db))
    try:
        conn.execute("CREATE TABLE seed_items (k TEXT PRIMARY KEY, body TEXT)").close()
        for i in range(120):
            conn.execute("INSERT INTO seed_items VALUES (?, ?)", (f"k_{i}", "payload_" * 40)).close()
        conn.commit()
    finally:
        conn.close()
    raw = seed_db.read_bytes()
    seed_db.unlink()
    assert len(raw) >= 8192

    if mode == "truncated_mid_page":
        return raw[:4096 + 380]
    if mode == "corrupt_btree_page2":
        mutated = bytearray(raw)
        mutated[4096:4608] = b"\xff\xaa\x55\x00" * 128
        return bytes(mutated)
    raise ValueError(f"Unknown mode: {mode}")


# ---------------------------------------------------------------------------
# 1. durable.quarantine_corrupt_sqlite contract & collision/privacy checks
# ---------------------------------------------------------------------------


def test_quarantine_corrupt_sqlite_preserves_bytes_sidecars_and_never_overwrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "absent.db"
    assert durable.quarantine_corrupt_sqlite(missing) is None

    monkeypatch.setattr(
        durable,
        "time",
        types.SimpleNamespace(
            strftime=lambda _fmt: "20261203-190500",
            time=durable.time.time,
            monotonic=durable.time.monotonic,
        ),
    )

    db_path = tmp_path / "cinema_state.db"
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    db_bytes = b"corrupt-main-bytes"
    wal_bytes = b"corrupt-wal-frames"
    shm_bytes = b"corrupt-shm-index"
    db_path.write_bytes(db_bytes)
    wal_path.write_bytes(wal_bytes)
    shm_path.write_bytes(shm_bytes)

    first = durable.quarantine_corrupt_sqlite(db_path)
    assert first == tmp_path / "cinema_state.db.corrupt.20261203-190500.bak"
    assert not db_path.exists()
    assert not wal_path.exists()
    assert not shm_path.exists()
    assert first.read_bytes() == db_bytes
    assert (tmp_path / "cinema_state.db-wal.corrupt.20261203-190500.bak").read_bytes() == wal_bytes
    assert (tmp_path / "cinema_state.db-shm.corrupt.20261203-190500.bak").read_bytes() == shm_bytes

    # Same-second collision appends -2 without overwriting the first quarantine backup
    second_bytes = b"second-corrupt-payload"
    db_path.write_bytes(second_bytes)
    second = durable.quarantine_corrupt_sqlite(db_path)
    assert second == tmp_path / "cinema_state.db.corrupt.20261203-190500-2.bak"
    assert first.read_bytes() == db_bytes
    assert second.read_bytes() == second_bytes

    # Quarantined .bak files must never be included in diagnostic bundles
    if hasattr(diagnostics, "never_bundled"):
        assert diagnostics.never_bundled(first.name) is True
        assert diagnostics.never_bundled(second.name) is True


# ---------------------------------------------------------------------------
# 2. (a) Corrupt / truncated / garbage cinema.db & music_library.db recovery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mode",
    ["garbage", "zeros", "truncated_header", "truncated_mid_page", "corrupt_btree_page2"],
)
@pytest.mark.parametrize("explicit_cinema_db_file", [False, True])
def test_corrupt_cinema_db_auto_quarantines_and_recovers_rw(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    mode: str,
    explicit_cinema_db_file: bool,
) -> None:
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    corrupt_bytes = _build_corrupt_payload(seed_dir, mode)

    work_dir = tmp_path / f"cinema_{mode}_{int(explicit_cinema_db_file)}"
    work_dir.mkdir()
    target_db = (work_dir / "cinema.db") if explicit_cinema_db_file else (work_dir / "cinema_state.db")
    target_db.write_bytes(corrupt_bytes)
    Path(f"{target_db}-wal").write_bytes(b"stale-corrupt-wal-bytes")
    Path(f"{target_db}-shm").write_bytes(b"stale-corrupt-shm-bytes")

    with caplog.at_level(logging.WARNING):
        store = CinemaStore(target_db if explicit_cinema_db_file else work_dir)
    try:
        bak_files = sorted(work_dir.glob(f"{target_db.name}.corrupt.*.bak"))
        wal_baks = sorted(work_dir.glob(f"{target_db.name}-wal.corrupt.*.bak"))
        shm_baks = sorted(work_dir.glob(f"{target_db.name}-shm.corrupt.*.bak"))
        assert len(bak_files) == 1
        assert len(wal_baks) == 1
        assert len(shm_baks) == 1
        assert bak_files[0].read_bytes() == corrupt_bytes
        assert store.last_quarantined_path == bak_files[0]
        assert any(target_db.name in rec.getMessage() for rec in caplog.records)

        # Verify PRAGMAs on recovered store connection
        conn = store._connect()
        assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == CINEMA_BUSY_MS == 5000
        assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert int(conn.execute("PRAGMA synchronous").fetchone()[0]) == 1  # NORMAL

        # Verify full R/W works cleanly after recovery
        item = _sample_cinema_item(1)
        store.record_progress(
            item,
            route_name="主线路",
            episode_index=2,
            episode_name="第03集",
            episode_url="https://vod.example.invalid/ep3.m3u8",
            position_ms=95_000,
            duration_ms=1_800_000,
        )
        prog = store.get_progress(item.key)
        assert prog is not None and prog.position_ms == 95_000 and prog.episode_index == 2
        assert store.toggle_watchlist(item) is True
        assert store.is_in_watchlist(item.key) is True
        store.record_search("星际测试")
        assert store.list_recent_searches() == ["星际测试"]
        store.save_cached_metadata("星际测试", rating="9.1", summary="恢复正常")
        meta = store.get_cached_metadata("星际测试")
        assert meta is not None and meta["rating"] == "9.1"
    finally:
        store.close()


@pytest.mark.parametrize(
    "mode",
    ["garbage", "zeros", "truncated_header", "truncated_mid_page", "corrupt_btree_page2"],
)
def test_corrupt_music_library_db_auto_quarantines_and_recovers_rw(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    mode: str,
) -> None:
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    corrupt_bytes = _build_corrupt_payload(seed_dir, mode)

    work_dir = tmp_path / f"music_{mode}"
    work_dir.mkdir()
    db_path = work_dir / "music_library.db"
    db_path.write_bytes(corrupt_bytes)
    Path(f"{db_path}-wal").write_bytes(b"stale-corrupt-music-wal")
    Path(f"{db_path}-shm").write_bytes(b"stale-corrupt-music-shm")

    with caplog.at_level(logging.WARNING):
        store = MusicLibraryStore(db_path)
    try:
        bak_files = sorted(work_dir.glob("music_library.db.corrupt.*.bak"))
        wal_baks = sorted(work_dir.glob("music_library.db-wal.corrupt.*.bak"))
        shm_baks = sorted(work_dir.glob("music_library.db-shm.corrupt.*.bak"))
        assert len(bak_files) == 1
        assert len(wal_baks) == 1
        assert len(shm_baks) == 1
        assert bak_files[0].read_bytes() == corrupt_bytes
        assert store.last_quarantined_path == bak_files[0]
        assert any("music_library.db" in rec.getMessage() for rec in caplog.records)

        # Verify PRAGMAs on recovered store connection
        assert store._conn is not None
        assert int(store._conn.execute("PRAGMA busy_timeout").fetchone()[0]) == MUSIC_BUSY_MS == 5000
        assert str(store._conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert int(store._conn.execute("PRAGMA synchronous").fetchone()[0]) == 1  # NORMAL

        # Verify full R/W works cleanly after recovery
        track = _sample_music_track(work_dir, 1)
        store.upsert_track(track)
        loaded = store.get_track(track.id)
        assert loaded is not None and loaded.title == track.title and loaded.is_hires is True
        assert store.stats()["total"] == 1

        store.set_preferred_quality("hires")
        assert store.get_preferred_quality() == "hires"
        assert store.toggle_favorite_track({"track_id": "qq:101", "title": "晴天"}) is True
        assert store.is_favorite("qq:101") is True
    finally:
        store.close()


def test_locked_error_is_never_quarantined_as_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = CinemaStore(tmp_path)
    try:
        item = _sample_cinema_item(99)
        store.record_progress(
            item,
            route_name="线路A",
            episode_index=0,
            episode_name="第01集",
            episode_url="https://vod.example.invalid/1.m3u8",
            position_ms=12_000,
            duration_ms=60_000,
        )
        monkeypatch.setattr("cozone.core.cinema_store._LOCK_RETRY_TIMEOUT_SEC", 0.02)

        def _raise_locked(_conn: sqlite3.Connection) -> None:
            raise sqlite3.OperationalError("database is locked")

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            store._run_locked(_raise_locked)

        assert list(tmp_path.glob("*.corrupt.*.bak")) == []
        assert store.get_progress(item.key) is not None
    finally:
        store.close()


def test_mid_session_corruption_auto_heals_without_crash(tmp_path: Path) -> None:
    cinema_dir = tmp_path / "mid_heal_cinema"
    music_db = tmp_path / "mid_heal_music" / "music_library.db"
    c_store = CinemaStore(cinema_dir)
    m_store = MusicLibraryStore(music_db)
    try:
        item = _sample_cinema_item(7)
        c_store.record_progress(
            item,
            route_name="主线",
            episode_index=0,
            episode_name="第01集",
            episode_url="https://vod.example.invalid/1.m3u8",
            position_ms=15_000,
            duration_ms=90_000,
        )
        trk = _sample_music_track(tmp_path, 7)
        m_store.upsert_track(trk)

        calls = {"c": 0, "m": 0}

        def _flaky_cinema_op(conn: sqlite3.Connection) -> int:
            calls["c"] += 1
            if calls["c"] == 1:
                raise sqlite3.DatabaseError("database disk image is malformed")
            return int(conn.execute("SELECT COUNT(*) FROM watch_history").fetchone()[0])

        def _flaky_music_op(conn: sqlite3.Connection) -> int:
            calls["m"] += 1
            if calls["m"] == 1:
                raise sqlite3.DatabaseError("file is not a database")
            return int(conn.execute("SELECT COUNT(*) FROM music_tracks").fetchone()[0])

        assert c_store._run_locked(_flaky_cinema_op) == 0
        assert m_store._run_locked(_flaky_music_op) == 0
        assert len(list(cinema_dir.glob("cinema_state.db.corrupt.*.bak"))) == 1
        assert len(list(music_db.parent.glob("music_library.db.corrupt.*.bak"))) == 1

        # Stores remain 100% writable & readable immediately after mid-session heal
        assert c_store.toggle_watchlist(item) is True
        assert c_store.is_in_watchlist(item.key) is True
        m_store.upsert_track(trk)
        assert m_store.get_track(trk.id) is not None
    finally:
        c_store.close()
        m_store.close()


# ---------------------------------------------------------------------------
# 3. (b) 16-thread concurrent read/write contention -> 0 database is locked
# ---------------------------------------------------------------------------


def test_16_thread_concurrent_rw_contention_cinema_and_music_zero_locked_errors(
    tmp_path: Path,
) -> None:
    cinema_dir = tmp_path / "cinema_concurrent"
    music_db = tmp_path / "music_concurrent" / "music_library.db"
    shared_cinema = CinemaStore(cinema_dir)
    shared_music = MusicLibraryStore(music_db)

    num_threads = 16
    iterations = 25
    barrier = threading.Barrier(num_threads, timeout=20.0)
    errors: list[tuple[int, str, str]] = []
    err_lock = threading.Lock()

    def _worker(tid: int) -> None:
        # Half the threads share the singleton stores; half open independent store connections
        # on the exact same SQLite files to stress cross-connection WAL write contention too!
        own_cinema = CinemaStore(cinema_dir) if tid % 2 == 1 else None
        own_music = MusicLibraryStore(music_db) if tid % 2 == 1 else None
        c_store = own_cinema or shared_cinema
        m_store = own_music or shared_music
        try:
            barrier.wait()
            for step in range(iterations):
                item = _sample_cinema_item((tid * 8 + step) % 12)
                c_store.record_progress(
                    item,
                    route_name=f"route_{tid}",
                    episode_index=step % 10,
                    episode_name=f"EP{step % 10 + 1}",
                    episode_url=f"https://vod.example.invalid/{tid}/{step}.m3u8",
                    position_ms=(step + 1) * 1000,
                    duration_ms=600_000,
                )
                c_store.get_progress(item.key)
                c_store.list_history(limit=10)
                if step % 3 == 0:
                    c_store.toggle_watchlist(item)
                    c_store.list_watchlist()
                if step % 4 == 0:
                    c_store.record_search(f"关键词_{tid}_{step % 5}")
                    c_store.list_recent_searches(limit=6)
                    c_store.save_series_prefs(item.key, volume=50 + (step % 40))
                    c_store.get_series_prefs(item.key)
                c_store.save_cached_metadata(f"title_{step % 10}", rating="8.8", summary=f"by_{tid}")
                c_store.get_cached_metadata(f"title_{step % 10}")

                trk = _sample_music_track(tmp_path, (tid * 8 + step) % 16)
                m_store.upsert_track(trk)
                m_store.get_track(trk.id)
                m_store.list_tracks(query="测试", limit=20)
                if step % 3 == 0:
                    m_store.toggle_favorite_track({"track_id": f"fav_{step % 8}", "title": f"歌_{step}"})
                    m_store.list_favorites()
                if step % 5 == 0:
                    m_store.set_preferred_quality("hires" if step % 2 == 0 else "lossless")
                    m_store.get_preferred_quality()
                m_store.stats()
        except BaseException as exc:  # noqa: BLE001
            with err_lock:
                errors.append((tid, type(exc).__name__, str(exc)))
        finally:
            if own_cinema is not None:
                own_cinema.close()
            if own_music is not None:
                own_music.close()

    try:
        threads = [threading.Thread(target=_worker, args=(i,), name=f"sql-stress-{i}") for i in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30.0)
            assert not t.is_alive(), f"Worker thread {t.name} hung"

        assert errors == [], f"Concurrent SQLite R/W contention errors: {errors}"
        assert len(shared_cinema.list_history(limit=20)) >= 1
        assert shared_music.stats()["total"] >= 1
        assert list(cinema_dir.glob("*.corrupt.*.bak")) == []
        assert list(music_db.parent.glob("*.corrupt.*.bak")) == []
    finally:
        shared_cinema.close()
        shared_music.close()


# ---------------------------------------------------------------------------
# 4. (c) Deterministic .close() releases Windows file locks without GC
# ---------------------------------------------------------------------------


def test_deterministic_close_releases_windows_locks_immediately_without_gc(tmp_path: Path) -> None:
    cinema_dir = tmp_path / "win_lock_cinema"
    music_dir = tmp_path / "win_lock_music"
    music_dir.mkdir(parents=True, exist_ok=True)
    music_db = music_dir / "music_library.db"

    was_enabled = gc.isenabled()
    gc.disable()
    try:
        c_store = CinemaStore(cinema_dir)
        m_store = MusicLibraryStore(music_db)

        # Perform writes & reads so WAL frames, cursors, and shared-memory indexes are exercised
        for i in range(5):
            item = _sample_cinema_item(i)
            c_store.record_progress(
                item,
                route_name="主线",
                episode_index=i,
                episode_name=f"第{i + 1}集",
                episode_url=f"https://vod.example.invalid/{i}.m3u8",
                position_ms=30_000,
                duration_ms=120_000,
            )
            c_store.toggle_watchlist(item)
            _ = c_store.get_progress(item.key)

            trk = _sample_music_track(music_dir, i)
            m_store.upsert_track(trk)
            m_store.toggle_favorite_track({"track_id": f"id_{i}", "title": f"Song {i}"})
            _ = m_store.get_track(trk.id)

        cinema_db = c_store.db_path
        assert cinema_db.is_file()
        assert music_db.is_file()

        # Idempotent .close() calls must succeed cleanly and release all handles immediately
        c_store.close()
        c_store.close()
        m_store.close()
        m_store.close()

        # Without gc.collect(), immediate unlink() and rmtree() MUST succeed on Windows!
        cinema_db.unlink()
        music_db.unlink()
        assert not cinema_db.exists()
        assert not music_db.exists()
        assert not Path(f"{cinema_db}-wal").exists()
        assert not Path(f"{cinema_db}-shm").exists()
        assert not Path(f"{music_db}-wal").exists()
        assert not Path(f"{music_db}-shm").exists()

        shutil.rmtree(cinema_dir)
        shutil.rmtree(music_dir)
        assert not cinema_dir.exists()
        assert not music_dir.exists()
    finally:
        if was_enabled:
            gc.enable()
