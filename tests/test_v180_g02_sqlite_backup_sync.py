"""COZONE v1.8.0 G02: SQLite concurrency, dead-thread MMAP reaping, index plans, batched scans & backup sync guards."""
from __future__ import annotations

from contextlib import closing
import gc
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import threading
import time
import weakref

import pytest
from PySide6.QtCore import QCoreApplication

from cozone.core import comic_store as comic_store_mod
from cozone.core import config_backup, db_pool_tuning, durable
from cozone.core import ebook_store as ebook_store_mod
from cozone.core import music_library_store as music_store_mod
from cozone.core.comic_models import ComicItem
from cozone.core.comic_store import ComicStore, Download, detach_live_comic_stores_for_path
from cozone.core.ebook_ast import BookMetadata, ChapterNode
from cozone.core.ebook_store import EbookStore, shared_ebook_store
from cozone.core.library import Library
from cozone.core.music_library_store import LocalMusicTrack, MusicLibraryStore, probe_audio_file
from cozone.gui.qthreads import FnWorker
from tools import privacy_gate

REPO_ROOT = Path(__file__).resolve().parents[1]

OWNED_G02_FILES: tuple[str, ...] = (
    "cozone/core/library.py",
    "cozone/core/ebook_store.py",
    "cozone/core/music_library_store.py",
    "cozone/core/comic_store.py",
    "cozone/core/config_backup.py",
    "tests/test_v180_g02_sqlite_backup_sync.py",
)


def _ensure_qapp() -> QCoreApplication:
    app = QCoreApplication.instance()
    if app is None:
        app = QCoreApplication([])
    return app


def _seed_media_file(root: Path, platform: str, author: str, name: str, payload: bytes = b"\x89PNG\r\n\x1a\n1234") -> Path:
    fp = root / platform / author / name
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_bytes(payload)
    return fp


def _write_minimal_wav(path: Path, *, sample_rate: int = 44100, pcm_bytes: int = 128) -> None:
    channels = 2
    bits_per_sample = 16
    byte_rate = sample_rate * channels * (bits_per_sample // 8)
    block_align = channels * (bits_per_sample // 8)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + pcm_bytes,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        pcm_bytes,
    )
    path.write_bytes(header + (b"\x00" * pcm_bytes))


def _explain_plan(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> str:
    rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
    return " | ".join(str(r[-1]) for r in rows)


# ===========================================================================
# 1. Library: per-thread conn_lock, dead-thread reaping (Thread & FnWorker),
#    concurrent shrink_inactive(), and durable backup()
# ===========================================================================


def test_library_reaps_dead_threads_and_fnworkers_and_releases_mmap(tmp_path: Path) -> None:
    _ensure_qapp()
    db_dir = tmp_path / "lib_reap_sbox"
    dl_root = tmp_path / "downloads"
    db_path = db_dir / "library.db"

    lib = Library(db_path)
    coord = db_pool_tuning.DEFAULT_SQLITE_COORDINATOR
    for i in range(6):
        fp = _seed_media_file(dl_root, "x", "creator", f"20260401_work{i}_1.jpg")
        lib.add_file(fp, root=dl_root)

    worker_conn_ids: list[int] = []
    worker_locks: list[threading.RLock] = []
    lock_guard = threading.Lock()

    def _query_work() -> None:
        rows = lib.search(limit=20)
        assert len(rows) == 6
        assert lib.count() == 6
        assert lib.stats()["items"] == 6
        c = lib._conn()
        with lock_guard:
            worker_conn_ids.append(id(c))
            entry = lib._thread_conns.get(id(c))
            assert entry is not None
            t_ref, stored_c, stored_lock = entry
            assert isinstance(t_ref, weakref.ReferenceType)
            assert stored_c is c
            assert stored_lock is not lib._wlock
            worker_locks.append(stored_lock)

    # 1) Spawn standard Python threads that exit WITHOUT calling lib.close()
    py_threads = [threading.Thread(target=_query_work) for _ in range(6)]
    for t in py_threads:
        t.start()
    for t in py_threads:
        t.join(timeout=5.0)
        assert not t.is_alive()

    # 2) Spawn Qt FnWorker (QThread -> _DummyThread in CPython) workers that exit WITHOUT calling lib.close()
    qt_workers = [FnWorker(lambda _stop: _query_work()) for _ in range(4)]
    for w in qt_workers:
        w.start()
    for w in qt_workers:
        assert w.wait(5000)

    assert len(worker_conn_ids) == 10
    # Every worker thread got its own per-thread RLock distinct from _wlock
    assert len({id(lk) for lk in worker_locks}) == 10

    # Next _conn() / query on the main thread automatically reaps all 10 dead thread connections
    assert lib.count() == 6
    assert len(lib._connections) == 1
    assert len(lib._thread_conns) == 1
    main_conn = lib._conn()
    assert lib._connections == {main_conn}

    # Verify none of the reaped connections remain registered in SqliteMemoryCoordinator
    with coord._guard:
        remaining_tokens = [cid for cid in worker_conn_ids if cid in coord._conn_id_to_token]
    assert remaining_tokens == []

    # Closing the main thread connection truncates WAL and releases all Windows file/MMAP handles under gc.disable()
    was_gc = gc.isenabled()
    gc.disable()
    try:
        lib.close()
        assert len(lib._connections) == 0
        assert len(lib._thread_conns) == 0
        shutil.rmtree(db_dir)
        assert not db_dir.exists()
    finally:
        if was_gc:
            gc.enable()


def test_library_per_thread_conn_lock_prevents_concurrent_shrink_inactive_misuse(tmp_path: Path) -> None:
    db_path = tmp_path / "lib_race" / "library.db"
    dl_root = tmp_path / "dl"
    lib = Library(db_path)
    coord = db_pool_tuning.DEFAULT_SQLITE_COORDINATOR
    try:
        for i in range(15):
            fp = _seed_media_file(dl_root, "weibo", f"author_{i % 3}", f"20260402_post{i:03d}_1.jpg")
            lib.add_file(fp, root=dl_root, new=(i % 2 == 0), src="sub_1")

        # 1) Deterministic lock exclusion proof: holding _locked_conn() on a reader thread causes shrink_inactive
        #    to skip the busy connection cleanly instead of racing on the sqlite3 C handle.
        entered = threading.Event()
        release = threading.Event()
        holder_err: list[BaseException] = []

        def _hold_reader() -> None:
            try:
                with lib._locked_conn() as c:
                    cur = c.execute("SELECT id, caption FROM items")
                    _ = cur.fetchone()
                    entered.set()
                    assert release.wait(timeout=5.0)
                    rest = cur.fetchall()
                    cur.close()
                    assert len(rest) == 14
            except BaseException as exc:  # noqa: BLE001
                holder_err.append(exc)

        th = threading.Thread(target=_hold_reader, daemon=True)
        th.start()
        assert entered.wait(timeout=5.0)
        summary = coord.shrink_inactive(None, checkpoint=True, lock_timeout_s=0.01)
        assert summary["skipped_busy"] >= 1
        release.set()
        th.join(timeout=5.0)
        assert not holder_err

        # 2) Multi-threaded stress hammer: readers + writers + scope ops + concurrent shrink_inactive
        stop_flag = threading.Event()
        errors: list[tuple[str, BaseException]] = []

        def _reader_loop(tid: int) -> None:
            try:
                for step in range(30):
                    _ = lib.search(text="", limit=10, sort="date" if step % 2 == 0 else "size")
                    _ = lib.count(new=True)
                    _ = lib.stats()
                    _ = lib.platforms()
                    _ = lib.authors()
                    _ = lib.all_tags()
                    _ = lib.total_bytes()
                    _ = lib.usage("platform")
                    _ = lib.quick_check()
                _ = tid
            except BaseException as exc:  # noqa: BLE001
                errors.append((f"reader_{tid}", exc))
            finally:
                lib.close()

        def _writer_loop() -> None:
            try:
                for idx in range(20):
                    fp = _seed_media_file(dl_root, "x", "live_writer", f"20260403_live{idx:03d}_1.jpg")
                    res = lib.add_file(fp, root=dl_root)
                    if res:
                        lib.set_favorite(res["item_id"], True)
                        lib.add_tags(res["item_id"], ["tagA", "tagB"])
                    scope = lib.capture_scope({"platform": "x"})
                    if scope.count > 0:
                        lib.organize_scope(scope, mark_seen=True)
            except BaseException as exc:  # noqa: BLE001
                errors.append(("writer", exc))
            finally:
                lib.close()

        def _shrink_loop(sid: int) -> None:
            try:
                while not stop_flag.is_set():
                    coord.shrink_inactive(None, checkpoint=True, lock_timeout_s=0.005)
            except BaseException as exc:  # noqa: BLE001
                errors.append((f"shrink_{sid}", exc))

        shrinkers = [threading.Thread(target=_shrink_loop, args=(i,), daemon=True) for i in range(3)]
        readers = [threading.Thread(target=_reader_loop, args=(i,), daemon=True) for i in range(6)]
        writer = threading.Thread(target=_writer_loop, daemon=True)

        for s in shrinkers:
            s.start()
        writer.start()
        for r in readers:
            r.start()

        writer.join(timeout=20.0)
        for r in readers:
            r.join(timeout=20.0)
        stop_flag.set()
        for s in shrinkers:
            s.join(timeout=5.0)

        assert not errors, f"Concurrent Library + shrink_inactive errors: {errors!r}"
    finally:
        lib.close_all()


def test_library_backup_uses_durable_tmp_path_and_replace_with_busy_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dl_root = tmp_path / "dl"
    lib = Library(tmp_path / "library.db")
    try:
        fp = _seed_media_file(dl_root, "x", "alice", "20260405_bkp1_1.jpg")
        lib.add_file(fp, root=dl_root)

        tmp_calls: list[Path] = []
        replace_calls: list[tuple[Path, Path]] = []
        real_tmp_path = durable.tmp_path
        real_os_replace = os.replace
        attempts = {"n": 0}

        def _spy_tmp_path(p):
            res = real_tmp_path(p)
            tmp_calls.append(res)
            return res

        def _flaky_os_replace(src, dst):
            replace_calls.append((Path(src), Path(dst)))
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise PermissionError(13, "simulated transient sharing violation")
            return real_os_replace(src, dst)

        monkeypatch.setattr(durable, "tmp_path", _spy_tmp_path)
        monkeypatch.setattr(durable, "_sleep", lambda _s: None)
        monkeypatch.setattr(os, "replace", _flaky_os_replace)

        dest = tmp_path / "backups" / "library_snap.db"
        out = lib.backup(dest)
        assert out == dest
        assert dest.is_file()
        assert len(tmp_calls) == 1
        assert attempts["n"] == 2
        assert replace_calls[0][0] == tmp_calls[0]
        assert not any(p.name.endswith(".tmp") for p in dest.parent.iterdir())

        with closing(Library(dest)) as restored_lib:
            assert restored_lib.quick_check() == "ok"
            assert restored_lib.count() == 1
    finally:
        lib.close_all()


# ===========================================================================
# 2. EbookStore: covering/FK indexes, index-backed find_book_by_sha256,
#    and _SHARED_EBOOK_STORES eviction close()
# ===========================================================================


def test_ebook_store_indexes_explain_query_plan_and_sha256_lookup(tmp_path: Path) -> None:
    with closing(EbookStore(base_dir=tmp_path)) as store:
        bid_lower = store.upsert_book(
            BookMetadata(book_id="bk_low", title="Lower SHA"),
            source_type="local",
            content_sha256="abcdef0123456789" * 4,
            format_name="epub",
        )
        # Insert an uppercase digest directly to verify case-insensitive IN (?, ?) index lookup
        bid_upper = store.upsert_book(
            BookMetadata(book_id="bk_up", title="Upper SHA"),
            source_type="local",
            format_name="pdf",
        )
        upper_sha = ("FEDCBA9876543210" * 4).upper()
        store._run_locked(
            lambda c: c.execute("UPDATE books SET content_sha256 = ? WHERE book_id = ?", (upper_sha, bid_upper))
        )
        store._run_locked(lambda c: c.commit())

        assert store.save_chapter_atomic(bid_lower, ChapterNode(0, "Ch 1", content_text="Hello world " * 50))
        assert store.save_chapter_atomic(bid_lower, ChapterNode(1, "Ch 2", content_text="Second chapter " * 40))

        # Both lowercase and uppercase stored SHA-256 digests resolve regardless of query casing
        hit1 = store.find_book_by_sha256(("ABCDEF0123456789" * 4).upper())
        assert hit1 is not None and hit1["book_id"] == bid_lower
        hit2 = store.find_book_by_sha256(upper_sha.lower())
        assert hit2 is not None and hit2["book_id"] == bid_upper
        assert store.find_book_by_sha256("") is None

        def _inspect_plans(conn: sqlite3.Connection) -> None:
            idx_names = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
            }
            assert "idx_book_chapters_words" in idx_names
            assert "idx_book_collection_map_book" in idx_names
            assert "idx_cache_entries_book" in idx_names

            plan_words = _explain_plan(
                conn,
                "SELECT COALESCE(SUM(word_count), 0) AS total_w, COUNT(*) AS cnt "
                "FROM book_chapters WHERE book_id = ?",
                (bid_lower,),
            )
            assert "idx_book_chapters_words" in plan_words
            assert "COVERING INDEX" in plan_words.upper()

            plan_col_map = _explain_plan(
                conn,
                "SELECT collection_id FROM book_collection_map WHERE book_id = ?",
                (bid_lower,),
            )
            assert "idx_book_collection_map_book" in plan_col_map

            plan_cache_upd = _explain_plan(
                conn,
                "UPDATE cache_entries SET book_id = '' WHERE book_id != '' AND book_id = ?",
                (bid_lower,),
            )
            assert "idx_cache_entries_book" in plan_cache_upd

            plan_sha = _explain_plan(
                conn,
                f"{ebook_store_mod._JOINED_BOOKS_SELECT} "
                "WHERE b.content_sha256 != '' AND b.content_sha256 IN (?, ?) "
                "ORDER BY b.last_opened_at DESC, b.added_at DESC LIMIT 1",
                (upper_sha.lower(), upper_sha.upper()),
            )
            assert "idx_books_sha256" in plan_sha

        store._run_locked(_inspect_plans)


def test_shared_ebook_store_eviction_closes_evicted_store_handles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ebook_store_mod._close_all_ebook_stores()
    monkeypatch.setattr(ebook_store_mod, "_MAX_SHARED_STORE_CACHE", 2)

    dirs = [tmp_path / f"prof_{i}" for i in range(4)]
    opened: list[EbookStore] = []
    was_gc = gc.isenabled()
    gc.disable()
    try:
        for idx, d in enumerate(dirs):
            d.mkdir(parents=True, exist_ok=True)
            monkeypatch.setattr(ebook_store_mod._settings, "app_dir", lambda p=d: p)
            st = shared_ebook_store()
            st.upsert_book(BookMetadata(book_id=f"b_{idx}", title=f"Book {idx}"))
            opened.append(st)

        assert len(ebook_store_mod._SHARED_EBOOK_STORES) == 2
        # First two stores were evicted from LRU cache and MUST have been closed deterministically
        assert opened[0]._closed is True and opened[0]._conn is None
        assert opened[1]._closed is True and opened[1]._conn is None
        assert opened[2]._closed is False
        assert opened[3]._closed is False

        # Windows handle release check under gc.disable(): evicted profile dirs delete immediately
        shutil.rmtree(dirs[0])
        shutil.rmtree(dirs[1])
        assert not dirs[0].exists() and not dirs[1].exists()
    finally:
        ebook_store_mod._close_all_ebook_stores()
        if was_gc:
            gc.enable()


# ===========================================================================
# 3. MusicLibraryStore: idx_music_cue_audio, 200-row batched scan_folders(),
#    and probe_audio_file -nostdin / DEVNULL
# ===========================================================================


def test_music_store_cue_audio_index_plan_and_probe_nostdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(MusicLibraryStore(tmp_path / "music_library.db")) as store:
        store.upsert_cue_track(
            LocalMusicTrack(
                id="cue_1",
                path=str(tmp_path / "cd1.flac"),
                title="Track 01",
                codec="flac",
                size_bytes=50_000_000,
                lossless=True,
                cue_path=str(tmp_path / "cd1.cue"),
                cue_track_index=1,
            )
        )

        def _check_plan(conn: sqlite3.Connection) -> None:
            idx_names = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
            }
            assert "idx_music_cue_audio" in idx_names
            plan = _explain_plan(
                conn,
                "SELECT COALESCE(SUM(sz), 0) AS cue_bytes "
                "FROM (SELECT MAX(size_bytes) AS sz FROM music_cue_tracks GROUP BY audio_path)",
            )
            assert "idx_music_cue_audio" in plan
            assert "COVERING INDEX" in plan.upper()

        store._run_locked(_check_plan)
        assert store.stats()["total_bytes"] == 50_000_000

    # Verify probe_audio_file passes -nostdin and stdin=subprocess.DEVNULL
    wav_fp = tmp_path / "Artist - Song.wav"
    _write_minimal_wav(wav_fp)
    captured_calls: list[tuple[list[str], dict]] = []

    def _fake_run(cmd, **kwargs):
        captured_calls.append((list(cmd), dict(kwargs)))
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"Duration: 00:01:02.50, bitrate: 1411 kb/s\n")

    monkeypatch.setattr(music_store_mod, "resolve_ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(music_store_mod.subprocess, "run", _fake_run)

    probed = probe_audio_file(wav_fp, use_ffmpeg=True, timeout=2.0)
    assert probed.title == "Song"
    assert probed.artist == "Artist"
    assert len(captured_calls) == 1
    cmd_args, run_kwargs = captured_calls[0]
    assert "-nostdin" in cmd_args
    assert run_kwargs.get("stdin") == subprocess.DEVNULL


def test_music_scan_folders_batches_upserts_and_deletes_in_chunks_of_200(tmp_path: Path) -> None:
    audio_dir = tmp_path / "lossless_folder"
    audio_dir.mkdir(parents=True, exist_ok=True)
    wav_files: list[Path] = []
    for i in range(450):
        fp = audio_dir / f"Artist - Track_{i:04d}.wav"
        _write_minimal_wav(fp)
        wav_files.append(fp)

    with closing(MusicLibraryStore(tmp_path / "batched_music.db")) as store:
        store.add_folder(audio_dir)
        sql_log: list[str] = []
        with store._lock:
            conn = store._ensure_conn_locked()
            conn.set_trace_callback(sql_log.append)
        try:
            sql_log.clear()
            res_add = store.scan_folders(probe_ffmpeg=False, max_files=1000)
            assert res_add["scanned"] == 450
            assert res_add["added"] == 450
            assert res_add["total"] == 450
            add_commits = sum(1 for s in sql_log if s.strip().upper() == "COMMIT")
            # 450 files in chunks of 200 -> exactly 3 commits (200 + 200 + 50), not 450!
            assert add_commits == 3, f"Expected 3 batched upsert commits, got {add_commits}"

            # Remove 420 files from disk and rescan -> 3 batched delete commits (200 + 200 + 20)
            for fp in wav_files[:420]:
                fp.unlink()
            sql_log.clear()
            res_del = store.scan_folders(probe_ffmpeg=False, max_files=1000)
            assert res_del["removed"] == 420
            assert res_del["total"] == 30
            del_commits = sum(1 for s in sql_log if s.strip().upper() == "COMMIT")
            assert del_commits == 3, f"Expected 3 batched delete commits, got {del_commits}"
        finally:
            with store._lock:
                if store._conn is not None:
                    store._conn.set_trace_callback(None)


# ===========================================================================
# 4. ComicStore live detach & index + config_backup Web metadata & freshness guards
# ===========================================================================


def test_comic_store_live_registry_downloads_index_and_hot_restore(tmp_path: Path) -> None:
    prof_live = tmp_path / "comic_live"
    prof_src = tmp_path / "comic_src"
    prof_live.mkdir()
    prof_src.mkdir()

    live_comic = ComicStore(base=prof_live)
    assert live_comic in comic_store_mod._LIVE_COMIC_STORES

    live_comic.add(ComicItem("mangadex", "c_old", "Old Manga", "https://img.example/old.jpg", "Ch 1"))
    live_comic.save_progress("mangadex", "c_old", "ch_1", "Chapter 1", 3, 20, "vertical", False)
    live_comic.add_download(Download("ch_1", "c_old", "Chapter 1", 20, str(tmp_path / "dl"),))

    with live_comic._db() as conn:
        idx_names = {
            str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
        }
        assert "idx_comic_downloads_comic_at" in idx_names
        plan = _explain_plan(
            conn,
            "SELECT chapter, comic, title, pages, root FROM downloads WHERE comic=? ORDER BY at",
            ("c_old",),
        )
        assert "idx_comic_downloads_comic_at" in plan
        assert "TEMP B-TREE" not in plan.upper()

    # Explicit detach_live_comic_stores_for_path drains WAL sidecar for matching path only
    other_comic = ComicStore(base=tmp_path / "other_comic")
    other_comic.set_pref("k", "v")
    detached = detach_live_comic_stores_for_path(live_comic.path)
    assert detached == 1

    # Prepare backup from prof_src and HOT RESTORE while live_comic is alive
    src_comic = ComicStore(base=prof_src)
    src_comic.add(ComicItem("mangadex", "c_hot", "Hot Restored Manga", "https://img.example/hot.jpg", "Ch 9"))
    src_comic.save_progress("mangadex", "c_hot", "ch_9", "Chapter 9", 11, 24, "double", True)
    src_comic.close()

    bundle = config_backup.export_config_bundle(prof_src)
    # Re-dirty live_comic WAL right before hot restore
    live_comic.set_pref("dirty_wal", "1")
    restored = config_backup.import_config_bundle(bundle, base_dir=prof_live)
    assert restored.get("comic_state.json", 0) >= 2

    # Live ComicStore immediately reads the hot-restored comic_state.db without reopening
    assert live_comic.on_shelf("mangadex", "c_hot")
    prog = live_comic.progress("mangadex", "c_hot")
    assert prog is not None
    assert (prog.chapter, prog.page, prog.pages, prog.mode, prog.rtl) == ("ch_9", 11, 24, "double", True)
    live_comic.close()
    other_comic.close()


@pytest.mark.parametrize("local_fmt", ["epub", "pdf", "txt", "mobi", "azw3"])
def test_web_capsule_empty_defaults_never_clobber_rich_desktop_book_metadata(
    tmp_path: Path, local_fmt: str
) -> None:
    prof = tmp_path / f"prof_{local_fmt}"
    prof.mkdir()
    local_file = prof / "books" / f"masterpiece.{local_fmt}"
    local_cover = prof / "covers" / "masterpiece.jpg"

    with closing(EbookStore(base_dir=prof)) as store:
        bid = store.upsert_book(
            BookMetadata(
                book_id=f"bk_{local_fmt}",
                title="银河帝国：基地",
                subtitle="典藏精校版",
                authors=("艾萨克·阿西莫夫",),
                category="科幻",
                description="心理史学与银河帝国兴衰史的完整桌面简介",
                isbn="9787539949772",
                publisher="江苏凤凰文艺出版社",
                pub_year="2015",
                source_id="desktop_src",
                source_name="本地书库",
                format_hint=local_fmt,
            ),
            source_type="local",
            format_name=local_fmt,
            file_path=str(local_file),
            file_size=409_600,
            content_sha256="a1b2c3d4" * 8,
            cover_path=str(local_cover),
            total_chapters=36,
            is_favorite=True,
        )
        store.save_chapter_atomic(bid, ChapterNode(0, "第一章 心理史学家", content_text="哈里·谢顿抵达川陀。" * 200))
        seeded = store.get_book(bid)
        assert seeded is not None
        assert seeded["format"] == local_fmt
        orig_words = seeded["word_count"]
        assert orig_words >= 1000

    # 1) Import COZONE-Web flat capsule with empty defaults ("", 0, "stream" / omitted local format)
    web_capsule = {
        "app": "COZONE-Web",
        "schema_version": 3,
        "ebook_bookshelf": [
            {
                "book_id": f"bk_{local_fmt}",
                "title": "银河帝国：基地",
                "author": "",
                "category": "",
                "description": "",
                "format": "stream",
                "total_chapters": 0,
                "kind": "online",
                "added_at": time.time() + 500,
                "updated_at": 0,
            }
        ],
    }
    config_backup.import_config_bundle(
        web_capsule,
        base_dir=prof,
        supported_schemas=config_backup.SUPPORTED_CAPSULE_SCHEMAS,
    )

    # Also test Web local item with omitted format ("kind": "local", no "format" key)
    web_local_no_fmt = {
        "app": "COZONE-Web",
        "schema_version": 3,
        "ebook_bookshelf": [
            {
                "book_id": f"bk_{local_fmt}",
                "title": f"bk_{local_fmt}",
                "kind": "local",
                "is_local": True,
                "description": "",
                "category": "",
            }
        ],
    }
    config_backup.import_config_bundle(
        web_local_no_fmt,
        base_dir=prof,
        supported_schemas=config_backup.SUPPORTED_CAPSULE_SCHEMAS,
    )

    with closing(EbookStore(base_dir=prof)) as store:
        after = store.get_book(f"bk_{local_fmt}")
        assert after is not None
        assert after["title"] == "银河帝国：基地"
        assert after["subtitle"] == "典藏精校版"
        assert after["authors"] == ["艾萨克·阿西莫夫"]
        assert after["category"] == "科幻"
        assert after["description"] == "心理史学与银河帝国兴衰史的完整桌面简介"
        assert after["format"] == local_fmt
        assert after["source_type"] == "local"
        assert after["word_count"] == orig_words
        assert after["total_chapters"] == 36
        assert after["file_path"] == str(local_file)
        assert after["cover_path"] == str(local_cover)
        assert after["file_size"] == 409_600
        assert after["content_sha256"] == "a1b2c3d4" * 8
        assert after["is_favorite"] is True

    # 2) Non-empty partial update (test_v119_backup.py compatibility) MUST still apply supplied fields!
    partial_bundle = {
        "app": "COZONE",
        "schema": 3,
        "files": {
            "ebook_library_state.json": {
                "books": [
                    {
                        "book_id": f"bk_{local_fmt}",
                        "title": "银河帝国1：基地（修订版）",
                        "category": "硬科幻",
                        "description": "全新修订导读简介",
                    }
                ]
            }
        },
    }
    config_backup.import_config_bundle(partial_bundle, base_dir=prof)
    with closing(EbookStore(base_dir=prof)) as store:
        updated = store.get_book(f"bk_{local_fmt}")
        assert updated is not None
        assert updated["title"] == "银河帝国1：基地（修订版）"
        assert updated["category"] == "硬科幻"
        assert updated["description"] == "全新修订导读简介"
        assert updated["format"] == local_fmt
        assert updated["word_count"] == orig_words


def test_timestamp_freshness_guards_and_comic_page_sanitization(tmp_path: Path) -> None:
    prof = tmp_path / "sync_freshness"
    prof.mkdir()

    # Seed t=3000.0 state across EbookStore, MusicLibraryStore, and ComicStore
    with closing(EbookStore(base_dir=prof)) as estore:
        estore.upsert_book(BookMetadata(book_id="bk_sync", title="Sync Book"), total_chapters=20)
        estore._run_locked(
            lambda c: c.execute(
                """
                INSERT OR REPLACE INTO reading_progress (
                    book_id, chapter_index, page_index, total_pages, char_offset,
                    scroll_ratio, progress_pct, layout_mode, zoom_factor, reading_seconds, updated_at
                ) VALUES ('bk_sync', 10, 4, 12, 500, 0.5, 52.5, 'dual', 1.0, 300, 3000.0)
                """
            )
        )
        estore._run_locked(
            lambda c: c.execute(
                """
                INSERT OR REPLACE INTO annotations (
                    annotation_id, book_id, chapter_index, chapter_title, page_index,
                    start_offset, end_offset, quote_text, note_text, color_key, created_at, updated_at
                ) VALUES ('ann_1', 'bk_sync', 10, 'Ch 11', 4, 10, 30, 'Quote v2', 'Fresh Note @3000', 'sage', 1000.0, 3000.0)
                """
            )
        )
        estore._run_locked(lambda c: c.commit())

    with closing(MusicLibraryStore(prof / "music_library.db")) as mstore:
        with mstore._lock:
            mc = mstore._ensure_conn_locked()
            with mc:
                mc.execute(
                    "INSERT INTO user_playlists(id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                    ("pl_sync", "Fresh Playlist @3000", 1000.0, 3000.0),
                )
                mc.execute(
                    "INSERT INTO user_playlist_tracks(playlist_id, position, track_id, payload_json, added_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ("pl_sync", 0, "wy:fresh_1", json.dumps({"track_id": "wy:fresh_1", "title": "Fresh Song"}), 3000.0),
                )

    cstore = ComicStore(base=prof)
    with cstore._db() as cc:
        cc.execute(
            "INSERT OR REPLACE INTO progress(source, id, chapter, chapter_title, page, pages, mode, rtl, at) "
            "VALUES ('mangadex', 'cm_sync', 'ch_15', 'Ch 15', 18, 25, 'vertical', 0, 3000.0)"
        )
    cstore.close()

    # 1) Import STALE (t=2000.0) bundle -> must NOT overwrite fresher state, EXCEPT MAX(reading_seconds)=1200!
    stale_bundle = {
        "app": "COZONE",
        "schema": 3,
        "files": {
            "ebook_library_state.json": {
                "reading_progress": [
                    {
                        "book_id": "bk_sync",
                        "chapter_index": 2,
                        "page_index": 1,
                        "total_pages": 12,
                        "scroll_ratio": 0.1,
                        "progress_pct": 10.5,
                        "reading_seconds": 1200,
                        "updated_at": 2000.0,
                    }
                ],
                "annotations": [
                    {
                        "annotation_id": "ann_1",
                        "book_id": "bk_sync",
                        "chapter_index": 2,
                        "quote_text": "Quote v1",
                        "note_text": "Stale Note @2000",
                        "color_key": "sand",
                        "created_at": 1000.0,
                        "updated_at": 2000.0,
                    }
                ],
            },
            "music_library_state.json": {
                "playlists": [
                    {
                        "id": "pl_sync",
                        "name": "Stale Playlist @2000",
                        "created_at": 1000.0,
                        "updated_at": 2000.0,
                        "tracks": [{"track_id": "wy:stale_0", "source": "wy", "title": "Stale Song"}],
                    }
                ]
            },
            "comic_state.json": {
                "progress": [
                    {
                        "source": "mangadex",
                        "id": "cm_sync",
                        "chapter": "ch_1",
                        "chapter_title": "Ch 1",
                        "page": 1,
                        "pages": 20,
                        "mode": "vertical",
                        "rtl": 0,
                        "at": 2000.0,
                    }
                ]
            },
        },
    }
    config_backup.import_config_bundle(stale_bundle, base_dir=prof)

    with closing(EbookStore(base_dir=prof)) as estore:
        rp = estore.get_progress("bk_sync")
        assert rp is not None
        assert rp["chapter_index"] == 10
        assert rp["page_index"] == 4
        assert rp["updated_at"] == pytest.approx(3000.0)
        assert rp["reading_seconds"] == 1200  # MAX(300, 1200) preserved even from older device snapshot!

        anns = estore.list_annotations("bk_sync")
        assert len(anns) == 1
        assert anns[0].note_text == "Fresh Note @3000"
        assert anns[0].color_key == "sage"
        assert anns[0].updated_at == pytest.approx(3000.0)

    with closing(MusicLibraryStore(prof / "music_library.db")) as mstore:
        pls = {p["id"]: p for p in mstore.list_playlists()}
        assert pls["pl_sync"]["name"] == "Fresh Playlist @3000"
        assert pls["pl_sync"]["updated_at"] == pytest.approx(3000.0)
        assert [t["track_id"] for t in mstore.get_playlist_tracks("pl_sync")] == ["wy:fresh_1"]

    cstore = ComicStore(base=prof)
    cprog = cstore.progress("mangadex", "cm_sync")
    assert cprog is not None
    assert (cprog.chapter, cprog.page, cprog.at) == ("ch_15", 18, pytest.approx(3000.0))
    cstore.close()

    # 2) Import NEWER/EQUAL (t=3000.0 / t=4000.0) bundle + malformed comic page/pages -> applies & sanitizes!
    newer_bundle = {
        "app": "COZONE",
        "schema": 3,
        "files": {
            "ebook_library_state.json": {
                "reading_progress": [
                    {
                        "book_id": "bk_sync",
                        "chapter_index": 16,
                        "page_index": 8,
                        "total_pages": 12,
                        "scroll_ratio": 0.8,
                        "progress_pct": 84.0,
                        "reading_seconds": 500,  # lower than 1200 -> MAX(1200, 500) must stay 1200
                        "updated_at": 4000.0,
                    }
                ],
                "annotations": [
                    {
                        "annotation_id": "ann_1",
                        "book_id": "bk_sync",
                        "chapter_index": 10,
                        "quote_text": "Quote v3",
                        "note_text": "Updated Note @3000 Tie",
                        "color_key": "lavender",
                        "created_at": 1000.0,
                        "updated_at": 3000.0,
                    }
                ],
            },
            "music_library_state.json": {
                "playlists": [
                    {
                        "id": "pl_sync",
                        "name": "Newer Playlist @4000",
                        "created_at": 1500.0,
                        "updated_at": 4000.0,
                        "tracks": [
                            {"track_id": "wy:new_1", "source": "wy", "title": "New 1"},
                            {"track_id": "tx:new_2", "source": "tx", "title": "New 2"},
                        ],
                    }
                ]
            },
            "comic_state.json": {
                "progress": [
                    {
                        "source": "mangadex",
                        "id": "cm_sync",
                        "chapter": "ch_20",
                        "chapter_title": "Ch 20",
                        "page": -17,
                        "pages": "not_a_number",
                        "mode": "double",
                        "rtl": True,
                        "at": 4000.0,
                    },
                    {
                        "source": "mangadex",
                        "id": "cm_numeric_str",
                        "chapter": "ch_3",
                        "chapter_title": "Ch 3",
                        "page": "14",
                        "pages": "32",
                        "mode": "vertical",
                        "rtl": False,
                        "at": 3500.0,
                    },
                ]
            },
        },
    }
    config_backup.import_config_bundle(newer_bundle, base_dir=prof)

    with closing(EbookStore(base_dir=prof)) as estore:
        rp2 = estore.get_progress("bk_sync")
        assert rp2 is not None
        assert rp2["chapter_index"] == 16
        assert rp2["updated_at"] == pytest.approx(4000.0)
        assert rp2["reading_seconds"] == 1200

        anns2 = estore.list_annotations("bk_sync")
        assert anns2[0].note_text == "Updated Note @3000 Tie"
        assert anns2[0].color_key == "lavender"

    with closing(MusicLibraryStore(prof / "music_library.db")) as mstore:
        pls2 = {p["id"]: p for p in mstore.list_playlists()}
        assert pls2["pl_sync"]["name"] == "Newer Playlist @4000"
        assert pls2["pl_sync"]["created_at"] == pytest.approx(1000.0)  # earliest created_at preserved
        assert pls2["pl_sync"]["updated_at"] == pytest.approx(4000.0)
        assert [t["track_id"] for t in mstore.get_playlist_tracks("pl_sync")] == ["wy:new_1", "tx:new_2"]

    cstore = ComicStore(base=prof)
    cp1 = cstore.progress("mangadex", "cm_sync")
    assert cp1 is not None
    assert (cp1.chapter, cp1.page, cp1.pages, cp1.mode, cp1.rtl) == ("ch_20", 0, 0, "double", True)
    cp2 = cstore.progress("mangadex", "cm_numeric_str")
    assert cp2 is not None
    assert (cp2.page, cp2.pages) == (14, 32)
    cstore.close()


def test_g02_owned_files_utf8_lf_zero_bom_and_zero_privacy_hits() -> None:
    needles = privacy_gate.words()
    for rel in OWNED_G02_FILES:
        path = REPO_ROOT / rel
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {rel}"
        assert b"\r\n" not in raw and b"\r" not in raw, f"CR/CRLF forbidden in {rel}"
        assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), f"Privacy hit in {rel}"
