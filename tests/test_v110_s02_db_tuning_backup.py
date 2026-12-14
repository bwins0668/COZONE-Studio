"""TDD & fault-injection suite for COZONE Studio v1.1.0 S02.

Covers:
1. 7-DB SQLite connection PRAGMA tuning (WAL, MMAP, cache_size, busy_timeout, temp_store) &
   safe downgrade on read-only URIs, query_only connections, exclusive locks, and closed handles.
2. shrink_sqlite_memory (PRAGMA shrink_memory + passive wal_checkpoint) & thread-safe
   SqliteMemoryCoordinator (page-switch inactive cache shrink + close_all_registered WAL drain).
3. Windows file/MMAP handle hygiene under gc.disable(): immediate shutil.rmtree after close.
4. Diagnostics privacy: source_health_telemetry.json in NEVER_NAMES (raw file & derivatives blocked
   everywhere), desensitized source_health_summary (counts & avg EWMA ms only, zero URL/token/host/ID),
   7-DB WAL byte sizes, and db_tuning_profile snapshot.
5. Config backup capsule: Schema 1/2/3/4 restore compatibility, bidirectional browser_bridge.json guard,
   deterministic key-sorted compact JSON serialization, and shutil.disk_usage preflight rejection
   preserving existing files untouched.
"""
from __future__ import annotations

from collections import namedtuple
import errno
import gc
import hashlib
import json
from pathlib import Path
import secrets
import shutil
import sqlite3
import threading
import urllib.parse
import zipfile

import pytest

from cozone.core import config_backup, db_pool_tuning, diagnostics
from cozone.core.cinema_models import CinemaItem
from cozone.core.cinema_store import CinemaStore
from cozone.core.comic_models import ComicItem
from cozone.core.comic_store import ComicStore
from cozone.core.ebook_ast import BookMetadata
from cozone.core.ebook_store import EbookStore
from cozone.core.legacy_names import LEGACY_APP_NAME
from cozone.core.music_library_store import MusicLibraryStore
from tools import privacy_gate

_DiskUsage = namedtuple("usage", ["total", "used", "free"])


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _ro_uri(db_path: Path) -> str:
    posix = db_path.resolve().as_posix()
    if not posix.startswith("/"):
        posix = "/" + posix
    return f"file:{urllib.parse.quote(posix, safe='/:')}?mode=ro"


def _exec_scalar(conn: sqlite3.Connection, sql: str):
    cur = conn.execute(sql)
    try:
        row = cur.fetchone()
        return row[0] if row is not None else None
    finally:
        cur.close()


# ====================================================================== 1. SQLite PRAGMA Tuning & Memory Coordinator


def test_studio_subsystem_dbs_catalog_matches_diagnostics_7_dbs() -> None:
    assert len(db_pool_tuning.STUDIO_SUBSYSTEM_DBS) == 7
    tuning_map = dict(db_pool_tuning.STUDIO_SUBSYSTEM_DBS)
    diag_map = dict(diagnostics.SUBSYSTEM_DBS)
    assert tuning_map == diag_map
    assert set(tuning_map.values()) == {
        "library.db",
        "cinema_state.db",
        "music_library.db",
        "ebook_library.db",
        "comic_state.db",
        "resource_results.sqlite3",
        "bulk_queue.sqlite3",
    }
    for sub, fname in db_pool_tuning.STUDIO_SUBSYSTEM_DBS:
        assert db_pool_tuning.infer_subsystem_from_path(f"D:/sandbox/{fname}") == sub
        assert db_pool_tuning.normalize_subsystem_name(fname) == sub
        assert db_pool_tuning.normalize_subsystem_name(sub.upper()) == sub
    assert db_pool_tuning.normalize_subsystem_name("https://bad.example/path") == "default"


def test_apply_studio_sqlite_pragmas_enables_wal_mmap_cache_and_busy_timeout(tmp_path: Path) -> None:
    for _sub, fname in db_pool_tuning.STUDIO_SUBSYSTEM_DBS:
        db_file = tmp_path / fname
        conn = sqlite3.connect(str(db_file))
        try:
            res = db_pool_tuning.apply_studio_sqlite_pragmas(conn)
            assert res["ok"] is True
            assert res["degraded"] is False
            assert res["readonly"] is False
            assert res["journal_mode"] == "wal"
            assert res["mmap_bytes"] == 67_108_864
            assert res["cache_size"] == -8_192
            assert res["cache_kib"] == 8_192
            assert res["busy_timeout_ms"] == 5_000
            assert res["temp_store"] == 2  # MEMORY
            assert res["synchronous"] == 1  # NORMAL
            assert res["query_only"] is False

            assert _exec_scalar(conn, "PRAGMA journal_mode").lower() == "wal"
            assert int(_exec_scalar(conn, "PRAGMA mmap_size")) == 67_108_864
            assert int(_exec_scalar(conn, "PRAGMA cache_size")) == -8_192
            assert int(_exec_scalar(conn, "PRAGMA busy_timeout")) == 5_000
        finally:
            conn.close()


def test_apply_studio_sqlite_pragmas_readonly_flag_and_ro_uri_graceful_downgrade(tmp_path: Path) -> None:
    db_file = tmp_path / "ro_target.db"
    seed = sqlite3.connect(str(db_file))
    try:
        cur = seed.execute("PRAGMA journal_mode=DELETE")
        cur.close()
        cur = seed.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, title TEXT)")
        cur.close()
        cur = seed.execute("INSERT INTO items VALUES (1, 'hello')")
        cur.close()
        seed.commit()
    finally:
        seed.close()

    # 1. Explicit readonly=True on mode=ro URI -> clean, non-degraded readonly tuning
    ro_conn1 = sqlite3.connect(_ro_uri(db_file), uri=True)
    try:
        res_explicit = db_pool_tuning.apply_studio_sqlite_pragmas(
            ro_conn1,
            readonly=True,
            mmap_bytes=33_554_432,
            cache_kib=4_096,
            busy_timeout_ms=2_500,
        )
        assert res_explicit["ok"] is True
        assert res_explicit["readonly"] is True
        assert res_explicit["query_only"] is True
        assert res_explicit["degraded"] is False
        assert res_explicit["mmap_bytes"] == 33_554_432
        assert res_explicit["cache_kib"] == 4_096
        assert res_explicit["busy_timeout_ms"] == 2_500
        assert _exec_scalar(ro_conn1, "SELECT title FROM items WHERE id = 1") == "hello"
    finally:
        ro_conn1.close()

    # 2. Implicit readonly=False on a mode=ro URI over DELETE-journal DB -> degrades journal_mode without raising
    ro_conn2 = sqlite3.connect(_ro_uri(db_file), uri=True)
    try:
        res_implicit = db_pool_tuning.apply_studio_sqlite_pragmas(ro_conn2, readonly=False)
        assert res_implicit["ok"] is True
        assert res_implicit["degraded"] is True
        assert res_implicit["readonly"] is True
        assert res_implicit["cache_kib"] == 8_192
        assert _exec_scalar(ro_conn2, "SELECT COUNT(*) FROM items") == 1
    finally:
        ro_conn2.close()


def test_apply_studio_sqlite_pragmas_busy_exclusive_lock_graceful_downgrade(tmp_path: Path) -> None:
    db_file = tmp_path / "locked_target.db"
    holder = sqlite3.connect(str(db_file), timeout=0.05, isolation_level=None)
    contender = sqlite3.connect(str(db_file), timeout=0.05)
    try:
        cur = holder.execute("PRAGMA journal_mode=DELETE")
        cur.close()
        cur = holder.execute("CREATE TABLE t (x INTEGER)")
        cur.close()
        cur = holder.execute("BEGIN EXCLUSIVE")
        cur.close()
        cur = holder.execute("INSERT INTO t VALUES (42)")
        cur.close()

        res = db_pool_tuning.apply_studio_sqlite_pragmas(contender, busy_timeout_ms=15, cache_kib=2048)
        assert res["ok"] is True
        assert res["degraded"] is True
        assert res["busy_timeout_ms"] == 15
        assert any(err.startswith("journal_mode:") for err in res["errors"])

        cur = holder.execute("ROLLBACK")
        cur.close()
        res_after = db_pool_tuning.apply_studio_sqlite_pragmas(contender, busy_timeout_ms=15, cache_kib=2048)
        assert res_after["degraded"] is False
        assert res_after["cache_kib"] == 2048
        assert res_after["journal_mode"] == "wal"
    finally:
        try:
            cur = holder.execute("ROLLBACK")
            cur.close()
        except sqlite3.Error:
            pass
        contender.close()
        holder.close()

    # Closed connection degrades safely without raising
    closed_conn = sqlite3.connect(str(db_file))
    closed_conn.close()
    res_closed = db_pool_tuning.apply_studio_sqlite_pragmas(closed_conn)
    assert res_closed["ok"] is False
    assert res_closed["closed"] is True
    assert res_closed["degraded"] is True


def test_shrink_sqlite_memory_reclaims_cache_and_runs_passive_wal_checkpoint(tmp_path: Path) -> None:
    db_file = tmp_path / "ebook_library.db"
    conn = sqlite3.connect(str(db_file))
    try:
        db_pool_tuning.apply_studio_sqlite_pragmas(conn)
        cur = conn.execute("PRAGMA wal_autocheckpoint=0")
        cur.close()
        cur = conn.execute("CREATE TABLE pages (id INTEGER PRIMARY KEY, body TEXT)")
        cur.close()
        for idx in range(60):
            cur = conn.execute("INSERT INTO pages VALUES (?, ?)", (idx, "payload_" * 128))
            cur.close()
        conn.commit()

        wal_file = Path(f"{db_file}-wal")
        assert wal_file.is_file() and wal_file.stat().st_size > 0

        # Populate page cache via full scan
        cur = conn.execute("SELECT SUM(LENGTH(body)) FROM pages")
        total_len = cur.fetchone()[0]
        cur.close()
        assert total_len > 0

        res = db_pool_tuning.shrink_sqlite_memory(conn)
        assert res["ok"] is True
        assert res["shrunk"] is True
        assert res["checkpointed"] is True
        assert res["degraded"] is False
        assert res["wal_checkpointed_frames"] > 0
    finally:
        conn.close()


def test_shrink_sqlite_memory_readonly_and_busy_lock_degrades_without_raising(tmp_path: Path) -> None:
    db_file = tmp_path / "cinema_state.db"
    seed = sqlite3.connect(str(db_file))
    try:
        db_pool_tuning.apply_studio_sqlite_pragmas(seed)
        cur = seed.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, v TEXT)")
        cur.close()
        cur = seed.execute("INSERT INTO items VALUES (1, 'ok')")
        cur.close()
        seed.commit()
    finally:
        seed.close()

    # (a1) mode=ro URI connection while live writer holds uncheckpointed WAL frames
    live_writer = sqlite3.connect(str(db_file))
    ro_uri_live = sqlite3.connect(_ro_uri(db_file), uri=True)
    try:
        db_pool_tuning.apply_studio_sqlite_pragmas(live_writer)
        cur = live_writer.execute("PRAGMA wal_autocheckpoint=0")
        cur.close()
        cur = live_writer.execute("INSERT INTO items VALUES (10, 'uncheckpointed_wal_frame')")
        cur.close()
        live_writer.commit()

        r_ro_live = db_pool_tuning.shrink_sqlite_memory(ro_uri_live)
        assert r_ro_live["shrunk"] is True
        assert r_ro_live["checkpointed"] is False
        assert r_ro_live["degraded"] is True
    finally:
        ro_uri_live.close()
        live_writer.close()

    # (a2) mode=ro URI connection when WAL is clean -> shrinks without raising
    ro_uri_clean = sqlite3.connect(_ro_uri(db_file), uri=True)
    try:
        r_ro_clean = db_pool_tuning.shrink_sqlite_memory(ro_uri_clean)
        assert r_ro_clean["ok"] is True
        assert r_ro_clean["shrunk"] is True
    finally:
        ro_uri_clean.close()

    # (b) query_only=ON connection
    qo_conn = sqlite3.connect(str(db_file))
    try:
        db_pool_tuning.apply_studio_sqlite_pragmas(qo_conn, readonly=True)
        r_qo = db_pool_tuning.shrink_sqlite_memory(qo_conn)
        assert r_qo["shrunk"] is True
        assert r_qo["readonly"] is True
        assert r_qo["checkpointed"] is False
        assert r_qo["degraded"] is True
    finally:
        qo_conn.close()

    # (c) busy WAL lock / pinned reader snapshot contention on another connection
    reader = sqlite3.connect(str(db_file), timeout=0.05, isolation_level=None)
    writer = sqlite3.connect(str(db_file), timeout=0.05)
    contender = sqlite3.connect(str(db_file), timeout=0.05)
    try:
        cur = contender.execute("PRAGMA busy_timeout=15")
        cur.close()
        cur = reader.execute("BEGIN")
        cur.close()
        cur = reader.execute("SELECT COUNT(*) FROM items")
        _ = cur.fetchone()
        cur.close()

        cur = writer.execute("PRAGMA wal_autocheckpoint=0")
        cur.close()
        cur = writer.execute("INSERT INTO items VALUES (2, 'pinned_wal_frame')")
        cur.close()
        writer.commit()

        r_busy = db_pool_tuning.shrink_sqlite_memory(contender)
        assert r_busy["shrunk"] is True
        assert r_busy["busy"] is True
        assert r_busy["degraded"] is True
    finally:
        try:
            cur = reader.execute("ROLLBACK")
            cur.close()
        except sqlite3.Error:
            pass
        contender.close()
        writer.close()
        reader.close()

    # (d) closed connection
    closed_conn = sqlite3.connect(str(db_file))
    closed_conn.close()
    r_closed = db_pool_tuning.shrink_sqlite_memory(closed_conn)
    assert r_closed["ok"] is False
    assert r_closed["closed"] is True
    assert r_closed["degraded"] is True


def test_coordinator_page_switch_shrinks_only_inactive_subsystems_thread_safely(tmp_path: Path) -> None:
    coord = db_pool_tuning.SqliteMemoryCoordinator()
    busy_lock = threading.Lock()
    conns: dict[str, sqlite3.Connection] = {}

    try:
        for sub, fname in db_pool_tuning.STUDIO_SUBSYSTEM_DBS:
            lock = busy_lock if sub == "bulk_queue" else None
            c = coord.open_tuned_connection(tmp_path / fname, subsystem=sub, register=False)
            coord.register(c, subsystem=sub, lock=lock)
            conns[sub] = c
            cur = c.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, note TEXT)")
            cur.close()
            cur = c.execute("INSERT INTO sample VALUES (1, ?)", (sub,))
            cur.close()
            c.commit()

        assert coord.registered_count() == 7

        # Externally close one connection ("comic") to test stale handle auto-pruning
        conns["comic"].close()

        # Hold busy_lock on "bulk_queue" while switching active page to "cinema"
        busy_lock.acquire()
        try:
            summary = coord.shrink_inactive("cinema", lock_timeout_s=0.01)
        finally:
            busy_lock.release()

        assert summary["skipped_active"] == 1  # cinema
        assert summary["skipped_busy"] >= 1    # bulk_queue
        assert summary["pruned_closed"] == 1   # comic
        assert summary["shrunk_count"] == 4    # library, music, ebook, resource
        assert summary["subsystems_shrunk"] == ["ebook", "library", "music", "resource"]
        assert coord.registered_count() == 6

        prof = coord.profile_snapshot()
        assert prof["profile"] == db_pool_tuning.TUNING_PROFILE_NAME
        assert prof["subsystem_count"] == 7
        assert prof["coordinator"]["registered_connections"] == 6
        assert prof["coordinator"]["shrink_runs"] == 1
    finally:
        coord.close_all_registered()
        conns.clear()


def test_gc_disabled_close_all_registered_drains_wal_and_allows_immediate_rmtree_on_windows(
    tmp_path: Path,
) -> None:
    db_dir = tmp_path / "win_handles_sbox"
    db_dir.mkdir(parents=True)
    coord = db_pool_tuning.SqliteMemoryCoordinator()

    was_enabled = gc.isenabled()
    gc.disable()
    try:
        for idx, (sub, fname) in enumerate(db_pool_tuning.STUDIO_SUBSYSTEM_DBS):
            conn = coord.open_tuned_connection(
                db_dir / fname,
                subsystem=sub,
                mmap_bytes=67_108_864,
                cache_kib=8_192,
            )
            cur = conn.execute("PRAGMA wal_autocheckpoint=0")
            cur.close()
            cur = conn.execute("CREATE TABLE records (id INTEGER PRIMARY KEY, payload TEXT)")
            cur.close()
            for r in range(25):
                cur = conn.execute("INSERT INTO records VALUES (?, ?)", (r, f"{sub}_{r}_" + ("Z" * 512)))
                cur.close()
            conn.commit()
            # Trigger real MMAP page views via read scan
            cur = conn.execute("SELECT COUNT(*), MAX(LENGTH(payload)) FROM records")
            _ = cur.fetchone()
            cur.close()
            # Leave an open uncommitted transaction on the last connection to verify rollback + WAL drain
            if idx == len(db_pool_tuning.STUDIO_SUBSYSTEM_DBS) - 1:
                cur = conn.execute("INSERT INTO records VALUES (999, 'uncommitted_tail')")
                cur.close()
            del conn

        assert coord.registered_count() == 7
        close_res = coord.close_all_registered(truncate_wal=True)
        assert close_res["closed_count"] == 7
        assert close_res["error_count"] == 0
        assert coord.registered_count() == 0

        # Immediately delete the directory while GC is STILL DISABLED (no gc.collect() allowed!)
        shutil.rmtree(db_dir)
        assert not db_dir.exists()
    finally:
        if was_enabled:
            gc.enable()


# ====================================================================== 2. Diagnostics Telemetry Privacy & DB Summary


def test_never_names_blocks_source_health_telemetry_json_and_all_derivatives() -> None:
    assert "source_health_telemetry.json" in diagnostics.NEVER_NAMES
    for blocked in (
        "source_health_telemetry.json",
        "SOURCE_HEALTH_TELEMETRY.JSON",
        "nested/logs/source_health_telemetry.json",
        r"captures\demo\source_health_telemetry.json",
        "source_health_telemetry.json.bak",
        "source_health_telemetry.json.1234.5678.tmp",
        "source_health_telemetry.json.bad",
        "source_health_telemetry.json.bad-20261213-120000",
        "source_health_telemetry.json.corrupt-20261213",
    ):
        assert diagnostics.never_bundled(blocked) is True, blocked


def test_source_health_summary_aggregates_namespaces_and_strips_urls_tokens_hosts_and_ids(
    tmp_path: Path,
) -> None:
    now_ts = 1_800_000_000.0
    sentinels = [
        "https://vip-vod.secret-host-alpha.example:8443/api/provide/vod/?token=VodSecretTok_112233",
        "vip-vod.secret-host-alpha.example",
        "VodSecretTok_112233",
        "CustomSourceId_PrivateNode_778899",
        "Bearer SuperSecretHeaderTok_445566",
        "https://evil-ns. leak-domain.example/v1?apikey=NsLeakKey_9900",
        "leak-domain.example",
        "NsLeakKey_9900",
        "legado://private.reader.internal/source?cookie=ReaderCookie_3344",
        "private.reader.internal",
        "ReaderCookie_3344",
    ]
    telemetry_payload = {
        "schema": 1,
        "updated_at": now_ts,
        "namespaces": {
            "cinema": {
                sentinels[0]: {
                    "ewma_ms": 120.0,
                    "cool_until": 0.0,
                    "ok": 15,
                    "fail": 0,
                    "url": sentinels[0],
                    "headers": {"Authorization": sentinels[4]},
                },
                sentinels[3]: {
                    "ewma_latency_ms": 240.0,
                    "cool_until": now_ts + 1800.0,
                    "fails": 4,
                    "last_error": f"HTTP 403 at {sentinels[1]} with {sentinels[2]}",
                },
                "expired_cooldown_node": {
                    "ewma_ms": 90.0,
                    "cool_until": now_ts - 60.0,
                    "ok": 5,
                },
            },
            "ebook": {
                sentinels[8]: {
                    "avg_ms": 310.5,
                    "status": "open_circuit",
                    "host": sentinels[9],
                },
                "clean_book_src": {
                    "ewma_ms": 189.5,
                    "status": "healthy",
                },
            },
            sentinels[5]: {
                "rogue_src": {
                    "ewma_ms": 400.0,
                    "breaker_open": True,
                }
            },
        },
    }
    (tmp_path / "source_health_telemetry.json").write_text(
        json.dumps(telemetry_payload, ensure_ascii=False),
        encoding="utf-8",
    )

    summary = diagnostics.collect_source_health_summary(tmp_path, now=now_ts)
    assert summary["telemetry_present"] is True
    assert summary["namespace_count"] == 3
    assert set(summary["namespaces"].keys()) == {"cinema", "custom", "ebook"}

    cinema_ns = summary["namespaces"]["cinema"]
    assert cinema_ns["total_count"] == 3
    assert cinema_ns["healthy_count"] == 2
    assert cinema_ns["cooling_count"] == 1
    assert cinema_ns["avg_ewma_ms"] == pytest.approx(150.0)  # (120 + 240 + 90) / 3

    ebook_ns = summary["namespaces"]["ebook"]
    assert ebook_ns["total_count"] == 2
    assert ebook_ns["healthy_count"] == 1
    assert ebook_ns["cooling_count"] == 1
    assert ebook_ns["avg_ewma_ms"] == pytest.approx(250.0)  # (310.5 + 189.5) / 2

    custom_ns = summary["namespaces"]["custom"]
    assert custom_ns["total_count"] == 1
    assert custom_ns["healthy_count"] == 0
    assert custom_ns["cooling_count"] == 1
    assert custom_ns["avg_ewma_ms"] == pytest.approx(400.0)

    assert summary["total_sources"] == 6
    assert summary["healthy_count"] == 3
    assert summary["cooling_count"] == 3

    serialized = json.dumps(summary, ensure_ascii=False)
    for secret in sentinels:
        assert secret not in serialized, f"Leaked sensitive fragment: {secret}"


def test_source_health_summary_supports_flat_and_records_telemetry_layouts(tmp_path: Path) -> None:
    now_ts = 1_800_000_000.0
    # 1. Flat {source_id: metric_dict} must NOT leak source_id as a namespace key
    flat_dir = tmp_path / "flat_profile"
    flat_dir.mkdir()
    (flat_dir / "source_health_telemetry.json").write_text(
        json.dumps(
            {
                "my_custom_private_id": {"ewma_ms": 80.0, "cool_until": 0.0},
                "netdisk:https://pan-secret.example/s?tok=ND_TOK": {
                    "ewma_ms": 160.0,
                    "cool_until": now_ts + 600.0,
                },
            }
        ),
        encoding="utf-8",
    )
    flat_sum = diagnostics.collect_source_health_summary(flat_dir, now=now_ts)
    assert "my_custom_private_id" not in json.dumps(flat_sum)
    assert "pan-secret.example" not in json.dumps(flat_sum)
    assert "ND_TOK" not in json.dumps(flat_sum)
    assert flat_sum["namespaces"]["default"]["healthy_count"] == 1
    assert flat_sum["namespaces"]["netdisk"]["cooling_count"] == 1

    # 2. Records list layout
    rec_dir = tmp_path / "records_profile"
    rec_dir.mkdir()
    (rec_dir / "source_health_telemetry.json").write_text(
        json.dumps(
            {
                "records": [
                    {"namespace": "vhub", "source_id": "priv_vhub_1", "ewma_ms": 210.0, "is_cooling": False},
                    {"namespace": "vhub", "source_id": "priv_vhub_2", "ewma_ms": 290.0, "is_cooling": True},
                ]
            }
        ),
        encoding="utf-8",
    )
    rec_sum = diagnostics.collect_source_health_summary(rec_dir, now=now_ts)
    assert "priv_vhub_1" not in json.dumps(rec_sum)
    assert rec_sum["namespaces"]["vhub"] == {
        "total_count": 2,
        "healthy_count": 1,
        "cooling_count": 1,
        "avg_ewma_ms": 250.0,
    }


def test_diagnostics_bundle_forbids_raw_telemetry_and_includes_summary_wal_sizes_and_tuning_profile(
    tmp_path: Path,
) -> None:
    app = tmp_path / "app_profile"
    app.mkdir()
    now_ts = 1_797_163_200.0  # 2026-12-13

    holders: list[sqlite3.Connection] = []
    sentinels = [
        "CustomTelemetrySource_Alpha_998877",
        "https://telemetry-secret. internal-vod.example/api?token=TelToken_554433",
        "internal-vod.example",
        "TelToken_554433",
        "BridgeToken_DiagV110_1234567890ABCDEF",
        "SearchQuery_PrivateV110_Secret",
    ]

    default_coord = db_pool_tuning.get_sqlite_memory_coordinator()
    reg_tok: str | None = None
    try:
        for idx, (sub, fname) in enumerate(diagnostics.SUBSYSTEM_DBS):
            db_p = app / fname
            c = sqlite3.connect(str(db_p))
            holders.append(c)
            db_pool_tuning.apply_studio_sqlite_pragmas(c)
            cur = c.execute("PRAGMA wal_autocheckpoint=0")
            cur.close()
            cur = c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, secret TEXT)")
            cur.close()
            for r in range(12):
                cur = c.execute("INSERT INTO t VALUES (?, ?)", (r, f"ROW_SECRET_{idx}_{r}_" + ("X" * 400)))
                cur.close()
            c.commit()
            if idx == 0:
                reg_tok = default_coord.register(c, subsystem=sub)

        tel_raw = json.dumps(
            {
                "namespaces": {
                    "cinema": {
                        sentinels[0]: {"ewma_ms": 110.0, "cool_until": 0.0, "url": sentinels[1]},
                        sentinels[1]: {"ewma_ms": 330.0, "cool_until": now_ts + 900.0},
                    },
                    "music": {
                        "music_src_ok": {"ewma_ms": 75.0, "cool_until": 0.0},
                    },
                }
            },
            ensure_ascii=False,
        )
        # Drop source_health_telemetry.json in root, captures/, and logs/<today>/
        cap_dir = app / "captures" / "demo"
        log_day = app / "logs" / "2026-12-13"
        cap_dir.mkdir(parents=True)
        log_day.mkdir(parents=True)
        for folder in (app, cap_dir, log_day):
            (folder / "source_health_telemetry.json").write_text(tel_raw, encoding="utf-8")
            (folder / "source_health_telemetry.json.bak").write_text(tel_raw, encoding="utf-8")

        (app / "browser_bridge.json").write_text(json.dumps({"token": sentinels[4], "schema": 1}), encoding="utf-8")
        (app / "search_history.json").write_text(json.dumps({"q": [sentinels[5]]}), encoding="utf-8")

        bundle_zip = diagnostics.build_bundle(
            tmp_path / "diag_out",
            app_dir=app,
            settings_dict={},
            now=now_ts,
        )
    finally:
        if reg_tok is not None:
            default_coord.unregister(reg_tok)
        for c in holders:
            c.close()

    with zipfile.ZipFile(bundle_zip, "r") as zf:
        names = zf.namelist()
        assert "subsystem_health.json" in names
        assert not any("source_health_telemetry" in n.lower() for n in names)

        for n in names:
            blob = zf.read(n)
            for s in sentinels:
                assert s.encode("utf-8") not in blob, f"Sentinel {s!r} leaked in {n}"

        report = json.loads(zf.read("subsystem_health.json").decode("utf-8"))
        # 1. 7-DB WAL sizes
        assert len(report["wal_bytes_by_db"]) == 7
        for _sub, fname in diagnostics.SUBSYSTEM_DBS:
            assert report["wal_bytes_by_db"][fname] > 0
            assert report["databases"][fname]["wal_bytes"] == report["wal_bytes_by_db"][fname]
        assert report["total_wal_bytes"] == sum(report["wal_bytes_by_db"].values())

        # 2. db_tuning_profile
        prof = report["db_tuning_profile"]
        assert prof["profile"] == db_pool_tuning.TUNING_PROFILE_NAME
        assert prof["subsystem_count"] == 7
        assert prof["defaults"]["mmap_bytes"] == 67_108_864
        assert prof["defaults"]["cache_kib"] == 8_192
        assert prof["coordinator"]["registered_connections"] >= 1

        # 3. source_health_summary readable & desensitized
        shs = report["source_health_summary"]
        assert shs["telemetry_present"] is True
        assert shs["namespaces"]["cinema"] == {
            "total_count": 2,
            "healthy_count": 1,
            "cooling_count": 1,
            "avg_ewma_ms": 220.0,
        }
        assert shs["namespaces"]["music"] == {
            "total_count": 1,
            "healthy_count": 1,
            "cooling_count": 0,
            "avg_ewma_ms": 75.0,
        }


# ====================================================================== 3. Config Backup Serialization, Schema 4 & Disk Preflight


def test_config_backup_capsule_deterministic_sorted_compact_serialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config_backup.time, "time", lambda: 1_800_123_456.0)

    p1 = tmp_path / "profile_order_a"
    p2 = tmp_path / "profile_order_b"
    p1.mkdir()
    p2.mkdir()

    # Write identical logical configs in opposite key insertion orders
    (p1 / "settings.json").write_text(
        json.dumps({"zebra": 1, "alpha": "light", "max_tasks": 6}),
        encoding="utf-8",
    )
    (p2 / "settings.json").write_text(
        json.dumps({"max_tasks": 6, "alpha": "light", "zebra": 1}),
        encoding="utf-8",
    )
    for prof, order in ((p1, ("a", "b")), (p2, ("b", "a"))):
        cs = CinemaStore(base_dir=prof)
        try:
            for k in order:
                cs.toggle_watchlist(
                    CinemaItem(key=f"s:{k}", source_id="s", source_name="S", vod_id=k, title=f"Title {k}")
                )
        finally:
            cs.close()
        # Normalise watchlist timestamps so logical DB content is identical
        raw_c = sqlite3.connect(str(prof / "cinema_state.db"))
        try:
            cur = raw_c.execute("UPDATE watchlist SET added_at = 1800000000.0, checked_at = 1800000000.0")
            cur.close()
            raw_c.commit()
        finally:
            raw_c.close()

    zip_a = tmp_path / "cap_a.zip"
    zip_b = tmp_path / "cap_b.zip"
    json_a = tmp_path / "cap_a.json"
    config_backup.export_migration_capsule(zip_a, base_dir=p1, include_sensitive=False)
    config_backup.export_migration_capsule(zip_b, base_dir=p2, include_sensitive=False)
    config_backup.export_migration_capsule(json_a, base_dir=p1, include_sensitive=False)

    raw_json_a = json_a.read_text(encoding="utf-8")
    assert "\n" not in raw_json_a
    assert '": ' not in raw_json_a

    with zipfile.ZipFile(zip_a, "r") as za, zipfile.ZipFile(zip_b, "r") as zb:
        bundle_bytes_a = za.read("bundle.json")
        bundle_bytes_b = zb.read("bundle.json")
        manifest_bytes_a = za.read("manifest.json")
        manifest_bytes_b = zb.read("manifest.json")

    assert bundle_bytes_a == bundle_bytes_b
    assert manifest_bytes_a == manifest_bytes_b
    assert bundle_bytes_a.decode("utf-8") == raw_json_a

    parsed = json.loads(raw_json_a)
    assert list(parsed.keys()) == sorted(parsed.keys())
    assert list(parsed["files"].keys()) == sorted(parsed["files"].keys())
    assert list(parsed["files"]["settings.json"].keys()) == ["alpha", "max_tasks", "zebra"]


def test_config_backup_schema_1_2_3_4_capsule_restore_and_bidirectional_browser_bridge_guard(
    tmp_path: Path,
) -> None:
    assert config_backup.SUPPORTED_CAPSULE_SCHEMAS == frozenset({1, 2, 3, 4})

    # Verify Schema 1, 2, 3, and 4 capsules (.zip and .json) all inspect and restore losslessly
    for schema_ver in (1, 2, 3, 4):
        payload: dict = {
            "app": LEGACY_APP_NAME if schema_ver == 1 else "COZONE",
            "version": "1.1.0",
            "created_at": 1_800_000_000 + schema_ver,
            "files": {
                "settings.json": {"theme": f"theme_v{schema_ver}", "max_tasks": schema_ver},
                "live-prefs.json": {"region": "cn"},
            },
        }
        if schema_ver > 1:
            payload["schema"] = schema_ver

        cap_zip = tmp_path / f"capsule_s{schema_ver}.zip"
        with zipfile.ZipFile(cap_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("bundle.json", config_backup.serialize_capsule_json(payload))

        info = config_backup.inspect_backup(cap_zip)
        assert info["schema"] == schema_ver
        assert info["sections"] == {"settings.json": 2, "live-prefs.json": 1}

        dst = tmp_path / f"restored_s{schema_ver}"
        restored = config_backup.restore_backup(cap_zip, base_dir=dst)
        assert restored == {"settings.json": 2, "live-prefs.json": 1}
        saved_settings = json.loads((dst / "settings.json").read_text(encoding="utf-8"))
        assert saved_settings["theme"] == f"theme_v{schema_ver}"

    # Schema 4 JSON capsule also restores cleanly
    s4_json = tmp_path / "capsule_s4.json"
    s4_json.write_text(
        config_backup.serialize_capsule_json(
            {"app": "COZONE", "schema": 4, "files": {"settings.json": {"theme": "s4_json_ok"}}}
        ),
        encoding="utf-8",
    )
    dst_s4_json = tmp_path / "dst_s4_json"
    assert config_backup.restore_backup(s4_json, base_dir=dst_s4_json) == {"settings.json": 1}

    # Invalid schemas (0, 5, 99, "4", True) rejected on capsule restore too
    for bad_schema in (0, -1, 5, 99, "4", True):
        bad_json = tmp_path / f"bad_{str(bad_schema)}.json"
        bad_json.write_text(
            json.dumps({"app": "COZONE", "schema": bad_schema, "files": {"settings.json": {"theme": "x"}}}),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="schema"):
            config_backup.inspect_backup(bad_json)
        with pytest.raises(ValueError, match="schema"):
            config_backup.restore_backup(bad_json, base_dir=tmp_path / "never_created_bad")

    # Bidirectional browser_bridge.json guard still strictly rejects Schema 4 capsules carrying browser_bridge.json
    bridge_tok = secrets.token_urlsafe(24)
    evil_s4_zip = tmp_path / "evil_s4.zip"
    with zipfile.ZipFile(evil_s4_zip, "w") as zf:
        zf.writestr(
            "bundle.json",
            json.dumps(
                {
                    "app": "COZONE",
                    "schema": 4,
                    "files": {
                        "settings.json": {"theme": "dark"},
                        "browser_bridge.json": {"token": bridge_tok, "schema": 1},
                    },
                }
            ),
        )
    with pytest.raises(ValueError):
        config_backup.inspect_backup(evil_s4_zip)
    with pytest.raises(ValueError):
        config_backup.restore_backup(evil_s4_zip, base_dir=tmp_path / "never_created_evil")
    assert not (tmp_path / "never_created_evil").exists()


def test_restore_preflight_disk_usage_insufficient_rejects_early_and_preserves_originals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_dir = tmp_path / "space_src"
    dst_dir = tmp_path / "space_dst"
    src_dir.mkdir()
    dst_dir.mkdir()

    # Build a valid source capsule with settings + ebook + comic state
    (src_dir / "settings.json").write_text(json.dumps({"theme": "paper", "max_tasks": 12}), encoding="utf-8")
    es_src = EbookStore(base_dir=src_dir)
    try:
        es_src.upsert_book(BookMetadata(book_id="bk_incoming", title="Incoming Book"))
        es_src.save_progress("bk_incoming", chapter_index=8, progress_pct=88.0)
    finally:
        es_src.close()
    cs_src = ComicStore(base=src_dir)
    cs_src.add(ComicItem(source="s", id="c_in", title="Incoming Comic", cover="", subtitle=""))

    cap_zip = tmp_path / "valid_restore.zip"
    config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)

    # Seed existing target profile with original settings + ebook DB (+ uncheckpointed WAL) + comic DB
    orig_settings_p = dst_dir / "settings.json"
    orig_settings_p.write_text(json.dumps({"theme": "obsidian", "max_tasks": 2}), encoding="utf-8")
    es_dst = EbookStore(base_dir=dst_dir)
    try:
        es_dst.upsert_book(BookMetadata(book_id="bk_precious", title="Precious Original"))
        es_dst.save_progress("bk_precious", chapter_index=3, progress_pct=33.0)
    finally:
        es_dst.close()

    eb_db = dst_dir / "ebook_library.db"
    eb_wal = dst_dir / "ebook_library.db-wal"
    raw_c = sqlite3.connect(str(eb_db))
    try:
        cur = raw_c.execute("PRAGMA journal_mode=WAL")
        cur.close()
        cur = raw_c.execute("PRAGMA wal_autocheckpoint=0")
        cur.close()
        cur = raw_c.execute("INSERT OR REPLACE INTO reader_prefs(key, value) VALUES ('keep_wal', 'yes')")
        cur.close()
        raw_c.commit()
        snap_db = eb_db.read_bytes()
        snap_wal = eb_wal.read_bytes()
    finally:
        raw_c.close()
    eb_db.write_bytes(snap_db)
    eb_wal.write_bytes(snap_wal)

    before_settings_sha = _sha256(orig_settings_p)
    before_db_sha = _sha256(eb_db)
    before_wal_sha = _sha256(eb_wal)

    # Simulate nearly full disk via shutil.disk_usage (only 64 KiB free)
    monkeypatch.setattr(
        config_backup.shutil,
        "disk_usage",
        lambda _p: _DiskUsage(total=100 * 1024 * 1024, used=100 * 1024 * 1024 - 65_536, free=65_536),
    )

    with pytest.raises(config_backup.InsufficientDiskSpaceError) as exc_info:
        config_backup.restore_backup(cap_zip, base_dir=dst_dir)
    assert exc_info.value.errno == errno.ENOSPC

    # Originals + WAL sidecar are 100% untouched, zero partial stage dirs or temp files created
    assert _sha256(orig_settings_p) == before_settings_sha
    assert _sha256(eb_db) == before_db_sha
    assert eb_wal.is_file() and _sha256(eb_wal) == before_wal_sha
    assert list(dst_dir.glob("*.tmp")) == []
    assert list(dst_dir.glob(".restore-stage.*")) == []
    assert not (dst_dir / "settings.json.bak").exists()

    # Restoring into a brand-new non-existent target dir must not even create the directory
    brand_new_dst = tmp_path / "never_mkdir_dst"
    with pytest.raises(config_backup.InsufficientDiskSpaceError):
        config_backup.restore_backup(cap_zip, base_dir=brand_new_dst)
    assert not brand_new_dst.exists()


def test_export_capsule_preflight_disk_usage_insufficient_preserves_existing_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_dir = tmp_path / "exp_space_src"
    src_dir.mkdir()
    (src_dir / "settings.json").write_text(json.dumps({"theme": "paper", "max_tasks": 4}), encoding="utf-8")

    existing_zip = tmp_path / "precious_backup.zip"
    existing_json = tmp_path / "precious_backup.json"
    config_backup.export_migration_capsule(existing_zip, base_dir=src_dir, include_sensitive=False)
    config_backup.export_migration_capsule(existing_json, base_dir=src_dir, include_sensitive=False)
    zip_sha_before = _sha256(existing_zip)
    json_sha_before = _sha256(existing_json)

    # Modify source profile, then simulate low disk free space during re-export
    (src_dir / "settings.json").write_text(json.dumps({"theme": "obsidian", "max_tasks": 99}), encoding="utf-8")
    monkeypatch.setattr(
        config_backup.shutil,
        "disk_usage",
        lambda _p: _DiskUsage(total=50_000_000, used=49_999_000, free=1_000),
    )

    with pytest.raises(config_backup.InsufficientDiskSpaceError) as exc_zip:
        config_backup.export_migration_capsule(existing_zip, base_dir=src_dir, include_sensitive=False)
    assert exc_zip.value.errno == errno.ENOSPC

    with pytest.raises(config_backup.InsufficientDiskSpaceError) as exc_js:
        config_backup.export_migration_capsule(existing_json, base_dir=src_dir, include_sensitive=False)
    assert exc_js.value.errno == errno.ENOSPC

    with pytest.raises(config_backup.InsufficientDiskSpaceError):
        config_backup.create_pre_restore_backup(src_dir)

    assert _sha256(existing_zip) == zip_sha_before
    assert _sha256(existing_json) == json_sha_before
    assert list(tmp_path.glob("*.tmp")) == []


def test_gc_disabled_config_backup_export_and_restore_release_all_windows_handles(tmp_path: Path) -> None:
    src_dir = tmp_path / "gc_backup_src"
    dst_dir = tmp_path / "gc_backup_dst"
    src_dir.mkdir()

    ms = MusicLibraryStore(src_dir / "music_library.db")
    es = EbookStore(base_dir=src_dir)
    cs = CinemaStore(base_dir=src_dir)
    try:
        ms.toggle_favorite_track({"track_id": "wy:88", "title": "GC Song", "artist": "Artist"})
        es.upsert_book(BookMetadata(book_id="bk_gc", title="GC Book"))
        es.save_progress("bk_gc", chapter_index=2, progress_pct=25.0)
        cs.toggle_watchlist(CinemaItem(key="s:v9", source_id="s", source_name="S", vod_id="v9", title="GC Film"))
    finally:
        cs.close()
        es.close()
        ms.close()
    ComicStore(base=src_dir).add(ComicItem(source="s", id="cm9", title="GC Comic", cover="", subtitle=""))

    cap_zip = tmp_path / "gc_capsule.zip"
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)
        restored = config_backup.restore_backup(cap_zip, base_dir=dst_dir)
        assert restored["ebook_library_state.json"] >= 1
        assert restored["cinema_state.json"] == 1
        assert restored["music_library_state.json"] == 1
        assert restored["comic_state.json"] == 1

        # Immediately delete both directories under gc.disable() -> proves zero leaked SQLite cursors/handles
        shutil.rmtree(src_dir)
        shutil.rmtree(dst_dir)
        assert not src_dir.exists()
        assert not dst_dir.exists()
    finally:
        if was_enabled:
            gc.enable()


def test_s02_whitelist_files_utf8_lf_zero_bom_and_zero_privacy_hits() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    needles = privacy_gate.words()
    s02_files = [
        repo_root / "cozone" / "core" / "db_pool_tuning.py",
        repo_root / "cozone" / "core" / "diagnostics.py",
        repo_root / "cozone" / "core" / "config_backup.py",
        Path(__file__).resolve(),
    ]
    for path in s02_files:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {path.name}"
        assert b"\r\n" not in raw and b"\r" not in raw, f"CR/CRLF forbidden in {path.name}"
        raw.decode("utf-8")
        assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), f"Privacy hit in {path.name}"
