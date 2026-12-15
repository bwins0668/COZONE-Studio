"""COZONE Studio v1.1.5 S14 tests:
1. CinemaStore thread-safe write-through memory cache & strict invalidation (0 redundant SQLite queries).
2. LocalCinemaProxy initial HLS startup burst (first 2 media segments prioritized before background prefetch
   queue), rapid episode-switch prefetch cancellation, far-seek abort & clean shutdown(timeout=...) drain.
3. cinema_providers.py 100% source retention + parallel route matching early-exit, canonical URL dedup,
   and concurrent in-flight request coalescing.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import threading
import time
import urllib.request

import pytest
import requests

from cozone.core import cinema_providers, cinema_store
from cozone.core.cinema_models import CinemaItem, CinemaSource, PlayEpisode, PlayRoute
from cozone.core.cinema_providers import (
    SITE_ADAPTER_REGISTRY,
    _BUILTIN_SEED_LATENCY_MS,
    builtin_vod_sources,
    match_playable_routes,
    record_source_health,
    reset_source_health,
)
from cozone.core.cinema_proxy import LocalCinemaProxy
from cozone.core.cinema_sources import default_cinema_sources
from cozone.core.cinema_store import CinemaStore


def _make_item(idx: int, *, poster: str = "https://img.example.invalid/p.jpg", remarks: str = "更新至第08集") -> CinemaItem:
    return CinemaItem(
        key=f"s14_item_{idx}|2026",
        title=f"测试影片{idx}",
        source_id="src_s14",
        source_name="测试源",
        vod_id=f"vod_{idx}",
        poster_url=poster,
        year="2026",
        category="剧集",
        remarks=remarks,
    )


def _ts_payload(tag: bytes, packets: int = 12) -> bytes:
    body = (tag + b"_" * 187)[:187]
    return (b"\x47" + body) * packets


# ==============================================================================
# 1. CinemaStore Thread-Safe Write-Through Memory Cache & Strict Invalidation
# ==============================================================================


def test_s14_cinema_store_zero_sqlite_reads_on_cached_history_watchlist_and_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = CinemaStore(tmp_path)
    try:
        for i in range(1, 6):
            it = _make_item(i)
            store.record_progress(
                it,
                route_name="主线",
                episode_index=i,
                episode_name=f"第{i:02d}集",
                episode_url=f"https://cdn.example.invalid/{i}.m3u8",
                position_ms=i * 10_000,
                duration_ms=600_000,
            )
        assert store.toggle_watchlist(_make_item(1)) is True
        assert store.toggle_watchlist(_make_item(2)) is True
        assert store.mark_update(_make_item(1).key, "更新至第12集") is True

        sql_calls: list[str] = []
        real_q_all = cinema_store._query_all
        real_q_one = cinema_store._query_one

        def _spy_q_all(conn, sql, params=()):
            sql_calls.append(f"ALL:{sql.strip().split()[0]}:{sql}")
            return real_q_all(conn, sql, params)

        def _spy_q_one(conn, sql, params=()):
            sql_calls.append(f"ONE:{sql.strip().split()[0]}:{sql}")
            return real_q_one(conn, sql, params)

        monkeypatch.setattr(cinema_store, "_query_all", _spy_q_all)
        monkeypatch.setattr(cinema_store, "_query_one", _spy_q_one)

        # Cold reads hit SQLite once each (and list_watchlist also warms count_updates + is_in_watchlist!)
        hist_1 = store.list_history(limit=60)
        assert len(hist_1) == 5
        assert len(sql_calls) == 1

        wl_1 = store.list_watchlist()
        assert len(wl_1) == 2
        assert len(sql_calls) == 2

        # count_updates & is_in_watchlist immediately hit the warm watchlist cache -> 0 extra SQLite queries!
        assert store.count_updates() == 1
        assert store.is_in_watchlist(_make_item(1).key) is True
        assert store.is_in_watchlist("nonexistent|2026") is False
        assert len(sql_calls) == 2

        # Simulate switching away & back to Cinema 15 times -> 0 additional SQLite queries!
        for _ in range(15):
            h60 = store.list_history(limit=60)
            h80 = store.list_history(limit=80)
            h2 = store.list_history(limit=2)
            wl = store.list_watchlist()
            cnt = store.count_updates()
            assert len(h60) == 5 and len(h80) == 5 and len(h2) == 2
            assert len(wl) == 2 and cnt == 1
            # Caller mutating returned list must NOT corrupt internal cache
            h60.clear()
            wl.clear()

        assert len(sql_calls) == 2, f"Expected 0 redundant SQLite queries, saw {len(sql_calls)}: {sql_calls}"

        # High-water-mark limit behavior (> _HISTORY_CACHE_MIN_FETCH rows)
        for i in range(6, 145):
            store.record_progress(
                _make_item(i),
                route_name="主线",
                episode_index=0,
                episode_name="正片",
                episode_url=f"https://cdn.example.invalid/{i}.m3u8",
                position_ms=1_000,
                duration_ms=60_000,
            )
        sql_calls.clear()
        first_60 = store.list_history(limit=60)
        assert len(first_60) == 60
        assert len(sql_calls) == 1
        # limit=80 is <= _HISTORY_CACHE_MIN_FETCH (128), so still 0 extra SQLite queries!
        next_80 = store.list_history(limit=80)
        assert len(next_80) == 80
        assert len(sql_calls) == 1
        # limit=150 exceeds 128 -> 1 SQLite query, marks complete (144 < 150), subsequent reads 0 queries!
        all_150 = store.list_history(limit=150)
        assert len(all_150) == 144
        assert len(sql_calls) == 2
        assert len(store.list_history(limit=300)) == 144
        assert len(sql_calls) == 2
    finally:
        store.close()


def test_s14_cinema_store_strict_invalidation_on_write_delete_clear_close_and_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = CinemaStore(tmp_path)
    peer = CinemaStore(tmp_path)
    try:
        it1 = _make_item(1, poster="https://img.example.invalid/keep.jpg")
        it2 = _make_item(2)

        # Warm empty caches on both stores
        assert store.list_history() == []
        assert store.list_watchlist() == []
        assert store.count_updates() == 0
        assert peer.list_history() == []
        assert peer.list_watchlist() == []
        assert peer.count_updates() == 0

        # 1) record_progress invalidates history cache (and peer cache)
        store.record_progress(
            it1,
            route_name="主线",
            episode_index=1,
            episode_name="第01集",
            episode_url="https://cdn.example.invalid/1.m3u8",
            position_ms=25_000,
            duration_ms=120_000,
        )
        assert store._history_cache is None
        assert peer._history_cache is None
        assert [h.item_key for h in store.list_history()] == [it1.key]
        assert [h.item_key for h in peer.list_history()] == [it1.key]

        # Updating with empty poster preserves existing poster from SQLite (write-through consistency)
        it1_noposter = _make_item(1, poster="")
        store.record_progress(
            it1_noposter,
            route_name="主线",
            episode_index=2,
            episode_name="第02集",
            episode_url="https://cdn.example.invalid/2.m3u8",
            position_ms=50_000,
            duration_ms=120_000,
        )
        refreshed = store.list_history()
        assert refreshed[0].poster_url == "https://img.example.invalid/keep.jpg"
        assert refreshed[0].episode_index == 2

        # 2) delete_history strictly invalidates
        store.record_progress(
            it2,
            route_name="主线",
            episode_index=0,
            episode_name="正片",
            episode_url="https://cdn.example.invalid/2b.m3u8",
            position_ms=10_000,
            duration_ms=120_000,
        )
        assert len(store.list_history()) == 2
        store.delete_history(it1.key)
        assert store._history_cache is None
        assert [h.item_key for h in store.list_history()] == [it2.key]
        assert [h.item_key for h in peer.list_history()] == [it2.key]

        # 3) clear_all_history strictly invalidates
        store.clear_all_history()
        assert store._history_cache is None
        assert store.list_history() == []
        assert peer.list_history() == []

        # 4) toggle_watchlist, mark_update, clear_update_flag strictly invalidate watchlist + count_updates
        assert store.toggle_watchlist(it1) is True
        assert store._watchlist_cache is None and store._updates_count_cache is None
        assert len(store.list_watchlist()) == 1
        assert store.count_updates() == 0
        assert len(peer.list_watchlist()) == 1

        # Count updates cold path (when only count_updates is queried before list_watchlist)
        assert store.mark_update(it1.key, "更新至第20集") is True
        assert store._watchlist_cache is None and store._updates_count_cache is None
        assert peer._watchlist_cache is None and peer._updates_count_cache is None

        q_count = 0
        real_q_one = cinema_store._query_one

        def _count_q_one(conn, sql, params=()):
            nonlocal q_count
            q_count += 1
            return real_q_one(conn, sql, params)

        monkeypatch.setattr(cinema_store, "_query_one", _count_q_one)
        assert store.count_updates() == 1
        assert q_count == 1
        assert store.count_updates() == 1
        assert store.count_updates() == 1
        assert q_count == 1  # 0 redundant SQLite queries

        # clear_update_flag invalidates immediately
        store.clear_update_flag(it1.key)
        assert store._updates_count_cache is None
        assert store.count_updates() == 0
        assert peer.count_updates() == 0

        # toggle_watchlist removal invalidates immediately
        assert store.toggle_watchlist(it1) is False
        assert store._watchlist_cache is None and store._updates_count_cache is None
        assert store.list_watchlist() == []
        assert store.is_in_watchlist(it1.key) is False
        assert peer.list_watchlist() == []

        # 5) close() strictly invalidates all caches
        store.save_cached_metadata("测试影片", rating="9.0")
        _ = store.list_history()
        _ = store.list_watchlist()
        _ = store.count_updates()
        assert store._history_cache is not None
        assert store._watchlist_cache is not None
        assert store._updates_count_cache is not None
        assert len(store._meta_cache) >= 1

        store.close()
        assert store._history_cache is None
        assert store._watchlist_cache is None
        assert store._watchlist_keys_cache is None
        assert store._updates_count_cache is None
        assert len(store._meta_cache) == 0

        # Writing via peer while store is closed -> store reopens fresh without stale RAM cache
        peer.toggle_watchlist(it2)
        assert [e.item_key for e in store.list_watchlist()] == [it2.key]
    finally:
        store.close()
        peer.close()


def test_s14_cinema_store_concurrent_16_thread_cache_coherence(tmp_path: Path) -> None:
    store = CinemaStore(tmp_path)
    errors: list[str] = []
    err_lock = threading.Lock()
    barrier = threading.Barrier(16, timeout=15.0)

    def _worker(tid: int) -> None:
        try:
            barrier.wait()
            for step in range(20):
                it = _make_item((tid * 4 + step) % 10)
                store.record_progress(
                    it,
                    route_name=f"r_{tid}",
                    episode_index=step % 5,
                    episode_name=f"EP{step % 5 + 1}",
                    episode_url=f"https://cdn.example.invalid/{tid}/{step}.m3u8",
                    position_ms=(step + 1) * 1000,
                    duration_ms=300_000,
                )
                _ = store.list_history(limit=15)
                if step % 3 == 0:
                    store.toggle_watchlist(it)
                    _ = store.list_watchlist()
                    _ = store.count_updates()
                if step % 5 == 0:
                    store.mark_update(it.key, f"更新至第{step + 10}集")
                    _ = store.count_updates()
                    store.clear_update_flag(it.key)
                if step % 9 == 0:
                    store.delete_history(_make_item(9).key)
        except BaseException as exc:  # noqa: BLE001
            with err_lock:
                errors.append(f"t{tid}: {type(exc).__name__}: {exc}")

    try:
        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(16)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=20.0)
            assert not th.is_alive()

        assert errors == []
        # Final cached results must match fresh SQLite read after invalidation
        cached_hist = store.list_history(limit=50)
        cached_wl = store.list_watchlist()
        cached_cnt = store.count_updates()
        with store._lock:
            store._invalidate_all_caches_locked()
        assert store.list_history(limit=50) == cached_hist
        assert store.list_watchlist() == cached_wl
        assert store.count_updates() == cached_cnt
    finally:
        store.close()


# ==============================================================================
# 2. LocalCinemaProxy Startup Burst, Rapid Switch Abort & Clean Shutdown Drain
# ==============================================================================


def test_s14_proxy_startup_burst_prioritizes_first_2_segments_before_background_prefetch() -> None:
    events_lock = threading.Lock()
    events: list[tuple[str, str, float]] = []
    seg_burst_done = threading.Event()
    seg2_done = threading.Event()
    seg_hits: dict[str, int] = {}

    manifest = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:4\n"
        "#EXTINF:4.0,\nseg0.ts\n"
        "#EXTINF:4.0,\nseg1.ts\n"
        "#EXTINF:4.0,\nseg2.ts\n"
        "#EXTINF:4.0,\nseg3.ts\n"
        "#EXTINF:4.0,\nseg4.ts\n"
        "#EXT-X-ENDLIST\n"
    ).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            return

        def do_GET(self):  # noqa: N802
            p = self.path
            with events_lock:
                events.append(("start", p, time.monotonic()))
                seg_hits[p] = seg_hits.get(p, 0) + 1
            if p == "/vod.m3u8":
                body = manifest
                ctype = "application/vnd.apple.mpegurl"
            elif p.startswith("/seg") and p.endswith(".ts"):
                # Small delay on seg0/seg1 so any premature seg2 request would overlap clearly
                if p in ("/seg0.ts", "/seg1.ts"):
                    time.sleep(0.05)
                body = _ts_payload(p.encode("ascii"))
                ctype = "video/mp2t"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            with events_lock:
                events.append(("end", p, time.monotonic()))
                ended = {path for kind, path, _t in events if kind == "end"}
                if "/seg0.ts" in ended and "/seg1.ts" in ended:
                    seg_burst_done.set()
                if "/seg2.ts" in ended:
                    seg2_done.set()

    up = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    up.daemon_threads = True
    up_port = up.server_address[1]
    t_up = threading.Thread(target=up.serve_forever, daemon=True)
    t_up.start()

    proxy = LocalCinemaProxy()
    release_bg_pool = threading.Event()
    bg_entered_cnt = 0
    bg_entered_lock = threading.Lock()
    all_bg_saturated = threading.Event()

    try:
        proxy.start()
        # Saturate ALL workers in the background _prefetch_pool to prove the startup burst
        # for first 2 segments is NEVER blocked behind the background prefetch queue!
        bg_workers = getattr(proxy._prefetch_pool, "_max_workers", 6)

        def _hold_bg_slot() -> None:
            nonlocal bg_entered_cnt
            with bg_entered_lock:
                bg_entered_cnt += 1
                if bg_entered_cnt >= bg_workers:
                    all_bg_saturated.set()
            release_bg_pool.wait(timeout=5.0)

        for _ in range(bg_workers):
            proxy._prefetch_pool.submit(_hold_bg_slot)
        assert all_bg_saturated.wait(timeout=2.0)

        local_m3u8 = proxy.register_stream(f"http://127.0.0.1:{up_port}/vod.m3u8", public_only=False)
        tok = proxy._extract_token(local_m3u8)

        t0 = time.monotonic()
        with urllib.request.urlopen(local_m3u8, timeout=3.0) as resp:
            rewritten = resp.read().decode("utf-8")
        assert ".ts?" in rewritten

        # First 2 media segments MUST complete promptly even while _prefetch_pool is 100% blocked!
        assert seg_burst_done.wait(timeout=1.5), "First 2 media segments stalled behind background prefetch pool!"
        burst_elapsed = time.monotonic() - t0
        assert burst_elapsed < 1.0

        # Wait briefly for cache puts to settle and verify seg0 & seg1 are cached in RAM while seg2 is still queued
        deadline = time.monotonic() + 0.5
        s0_key = f"{tok}|http://127.0.0.1:{up_port}/seg0.ts"
        s1_key = f"{tok}|http://127.0.0.1:{up_port}/seg1.ts"
        while time.monotonic() < deadline:
            if proxy._seg_cache.get(s0_key) is not None and proxy._seg_cache.get(s1_key) is not None:
                break
            time.sleep(0.01)
        assert proxy._seg_cache.get(s0_key) is not None
        assert proxy._seg_cache.get(s1_key) is not None
        assert seg2_done.is_set() is False

        # Now release background prefetch pool -> seg2 finishes cleanly AFTER seg0 & seg1!
        release_bg_pool.set()
        assert seg2_done.wait(timeout=2.0), "Background prefetch seg2 never completed after burst"

        with events_lock:
            end_s0 = next(t for k, p, t in events if k == "end" and p == "/seg0.ts")
            end_s1 = next(t for k, p, t in events if k == "end" and p == "/seg1.ts")
            start_s2 = next(t for k, p, t in events if k == "start" and p == "/seg2.ts")
        assert start_s2 >= min(end_s0, end_s1), "seg2 started before startup burst finished"
        # First 2 media segments completed BEFORE background seg2 started
        assert start_s2 >= max(end_s0, end_s1) - 0.01
    finally:
        release_bg_pool.set()
        assert proxy.shutdown(timeout=3.0) is True
        assert proxy.active_worker_count() == 0
        up.shutdown()
        up.server_close()
        t_up.join(timeout=2.0)


def test_s14_proxy_rapid_episode_switch_aborts_superseded_prefetches_and_clean_shutdown() -> None:
    release_all = threading.Event()
    held_conns: list[socket.socket] = []
    held_lock = threading.Lock()

    ep1_seg_hit = threading.Event()
    ep1_seg_aborted = threading.Event()
    prewarm_hit = threading.Event()
    prewarm_aborted = threading.Event()
    ep5_burst_ready = threading.Event()
    ep5_seen: list[str] = []

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(32)
    up_port = srv.getsockname()[1]

    def _handle_conn(conn: socket.socket) -> None:
        try:
            conn.settimeout(2.0)
            req = conn.recv(4096).decode("latin1", errors="ignore")
            first_line = req.splitlines()[0] if req else ""
            path = first_line.split(" ")[1] if len(first_line.split(" ")) >= 2 else "/"

            if path == "/ep1.m3u8":
                body = b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\nep1_seg0.ts\n#EXTINF:4.0,\nep1_seg1.ts\n#EXT-X-ENDLIST\n"
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/vnd.apple.mpegurl\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
                conn.close()
                return

            if path in ("/ep1_seg0.ts", "/ep1_seg1.ts", "/prewarm_slow.m3u8"):
                # Send 200 headers + first small chunk, then stall until proxy aborts the socket!
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\nContent-Length: 4194304\r\n\r\n"
                    + _ts_payload(b"STALL", packets=4)
                )
                if path.startswith("/ep1_seg"):
                    ep1_seg_hit.set()
                else:
                    prewarm_hit.set()
                # Detect peer socket close/reset quickly via recv()
                conn.settimeout(4.0)
                try:
                    data = conn.recv(64)
                    if data == b"":
                        if path.startswith("/ep1_seg"):
                            ep1_seg_aborted.set()
                        else:
                            prewarm_aborted.set()
                except OSError:
                    if path.startswith("/ep1_seg"):
                        ep1_seg_aborted.set()
                    else:
                        prewarm_aborted.set()
                return

            if path == "/ep5.m3u8":
                body = b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\nep5_seg0.ts\n#EXTINF:4.0,\nep5_seg1.ts\n#EXTINF:4.0,\nep5_seg2.ts\n#EXT-X-ENDLIST\n"
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/vnd.apple.mpegurl\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
                conn.close()
                return

            if path.startswith("/ep5_seg"):
                body = _ts_payload(path.encode("ascii"), packets=6)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
                conn.close()
                with held_lock:
                    ep5_seen.append(path)
                    if "/ep5_seg0.ts" in ep5_seen and "/ep5_seg1.ts" in ep5_seen:
                        ep5_burst_ready.set()
                return

            conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            conn.close()
        except OSError:
            pass

    def _accept_loop() -> None:
        srv.settimeout(0.1)
        while not release_all.is_set():
            try:
                c, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with held_lock:
                held_conns.append(c)
            threading.Thread(target=_handle_conn, args=(c,), daemon=True).start()

    t_srv = threading.Thread(target=_accept_loop, daemon=True)
    t_srv.start()

    proxy = LocalCinemaProxy()
    try:
        # 1. Start Ep1 -> manifest triggers stalling Ep1 startup burst prefetches
        ep1_url = proxy.register_stream(f"http://127.0.0.1:{up_port}/ep1.m3u8", public_only=False)
        with urllib.request.urlopen(ep1_url, timeout=3.0) as resp:
            assert b"ep1_seg0" in resp.read()
        assert ep1_seg_hit.wait(timeout=3.0), "Ep1 prefetch never connected to stalling upstream"

        # 2. Also start a background prewarm for an unchosen episode that stalls upstream
        _prewarm_url = proxy.prewarm_next_stream(f"http://127.0.0.1:{up_port}/prewarm_slow.m3u8", public_only=False)
        assert prewarm_hit.wait(timeout=3.0), "Background prewarm never connected to stalling upstream"

        # 3. Rapid episode switch burst: Ep2 -> Ep3 -> Ep4 -> Ep5!
        # Registering Ep2..Ep5 with default clear_seg_cache=True MUST immediately abort Ep1 & prewarm prefetches!
        t_switch = time.monotonic()
        ep_urls = [ep1_url]
        for idx in (2, 3, 4):
            u = proxy.register_stream(f"http://127.0.0.1:{up_port}/ep{idx}.m3u8", public_only=False)
            proxy.cancel_stream(ep_urls[-1])
            ep_urls.append(u)
        ep5_url = proxy.register_stream(f"http://127.0.0.1:{up_port}/ep5.m3u8", public_only=False)
        proxy.cancel_stream(ep_urls[-1])

        assert ep1_seg_aborted.wait(timeout=0.5), "Superseded Ep1 prefetch socket was not aborted promptly!"
        assert prewarm_aborted.wait(timeout=0.5), "Superseded prewarm socket was not aborted promptly!"
        switch_ms = (time.monotonic() - t_switch) * 1000.0
        assert switch_ms < 300.0, f"Rapid switch cancellation took {switch_ms:.1f}ms (expected <300ms)"

        # 4. Ep5 manifest + first 2 segments warm cleanly with zero starvation
        with urllib.request.urlopen(ep5_url, timeout=3.0) as resp:
            ep5_body = resp.read().decode("utf-8")
        assert "ep5_seg0" in ep5_body
        assert ep5_burst_ready.wait(timeout=2.0), "Ep5 startup burst did not complete promptly"

        # Verify Ep5 seg0 hits RAM cache (seg_hits increments!)
        seg_lines = [ln.strip() for ln in ep5_body.splitlines() if ln.strip().startswith("http://127.0.0.1:")]
        deadline = time.monotonic() + 1.0
        ep5_tok = proxy._extract_token(ep5_url)
        s0_ckey = f"{ep5_tok}|http://127.0.0.1:{up_port}/ep5_seg0.ts"
        while time.monotonic() < deadline and proxy._seg_cache.get(s0_ckey) is None:
            time.sleep(0.01)
        hits_before = proxy.stats()["seg_hits"]
        with urllib.request.urlopen(seg_lines[0], timeout=3.0) as resp:
            assert resp.read() == _ts_payload(b"/ep5_seg0.ts", packets=6)
        assert proxy.stats()["seg_hits"] >= hits_before + 1

        # 5. Deterministic shutdown(timeout=...) drains BOTH _burst_pool and _prefetch_pool + HTTP workers!
        bound_port = proxy.port
        assert bound_port > 0
        assert proxy.shutdown(timeout=3.0) is True
        assert proxy.running is False
        assert proxy.port == 0
        assert proxy.active_worker_count() == 0
        with pytest.raises(OSError):
            probe = socket.create_connection(("127.0.0.1", bound_port), timeout=0.5)
            probe.close()

        # Clean restartability after shutdown recreates both pools
        new_port = proxy.start()
        assert new_port > 0 and proxy.running is True
        assert proxy._burst_pool.submit(lambda: "burst-ok").result(timeout=2.0) == "burst-ok"
        assert proxy._prefetch_pool.submit(lambda: "bg-ok").result(timeout=2.0) == "bg-ok"
        assert proxy.shutdown(timeout=2.0) is True
        assert proxy.active_worker_count() == 0
    finally:
        release_all.set()
        with held_lock:
            for c in held_conns:
                try:
                    c.close()
                except OSError:
                    pass
        try:
            srv.close()
        except OSError:
            pass
        proxy.shutdown(timeout=2.0)
        t_srv.join(timeout=1.5)


def test_s14_proxy_far_seek_aborts_stale_head_burst_and_prioritizes_seek_target() -> None:
    release_all = threading.Event()
    head_hit = threading.Event()
    head_aborted = threading.Event()
    seek_burst_hit = threading.Event()
    seen_seek: set[str] = set()
    lock = threading.Lock()
    held_conns: list[socket.socket] = []

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(32)
    up_port = srv.getsockname()[1]

    manifest_lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:4"]
    for i in range(16):
        manifest_lines.append("#EXTINF:4.0,")
        manifest_lines.append(f"s{i:02d}.ts")
    manifest_lines.append("#EXT-X-ENDLIST")
    manifest_bytes = ("\n".join(manifest_lines) + "\n").encode("utf-8")

    def _handle(conn: socket.socket) -> None:
        try:
            conn.settimeout(2.0)
            req = conn.recv(4096).decode("latin1", errors="ignore")
            first = req.splitlines()[0] if req else ""
            path = first.split(" ")[1] if len(first.split(" ")) >= 2 else "/"
            if path == "/seek.m3u8":
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/vnd.apple.mpegurl\r\n"
                    + f"Content-Length: {len(manifest_bytes)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + manifest_bytes
                )
                conn.close()
                return
            if path in ("/s00.ts", "/s01.ts"):
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\nContent-Length: 4194304\r\n\r\n"
                    + _ts_payload(b"HEAD", packets=2)
                )
                head_hit.set()
                conn.settimeout(4.0)
                try:
                    if conn.recv(64) == b"":
                        head_aborted.set()
                except OSError:
                    head_aborted.set()
                return
            if path.startswith("/s") and path.endswith(".ts"):
                body = _ts_payload(path.encode("ascii"), packets=4)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
                conn.close()
                with lock:
                    seen_seek.add(path)
                    if "/s11.ts" in seen_seek and "/s12.ts" in seen_seek:
                        seek_burst_hit.set()
                return
            conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            conn.close()
        except OSError:
            pass

    def _serve() -> None:
        srv.settimeout(0.1)
        while not release_all.is_set():
            try:
                c, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with lock:
                held_conns.append(c)
            threading.Thread(target=_handle, args=(c,), daemon=True).start()

    t_srv = threading.Thread(target=_serve, daemon=True)
    t_srv.start()

    proxy = LocalCinemaProxy()
    try:
        m3u8_url = proxy.register_stream(f"http://127.0.0.1:{up_port}/seek.m3u8", public_only=False)
        with urllib.request.urlopen(m3u8_url, timeout=3.0) as resp:
            txt = resp.read().decode("utf-8")
        seg_urls = [ln.strip() for ln in txt.splitlines() if ln.strip().startswith("http://127.0.0.1:")]
        assert len(seg_urls) == 16
        assert head_hit.wait(timeout=3.0)

        # Resume/seek straight to segment 10 -> must abort stalled s00/s01 head burst & burst s11/s12!
        with urllib.request.urlopen(seg_urls[10], timeout=3.0) as resp:
            assert resp.read() == _ts_payload(b"/s10.ts", packets=4)
        assert head_aborted.wait(timeout=0.8), "Stale head burst was not aborted on far seek"
        assert seek_burst_hit.wait(timeout=2.0), "Seek target segments s11/s12 were not prefetched promptly"
    finally:
        release_all.set()
        with lock:
            for c in held_conns:
                try:
                    c.close()
                except OSError:
                    pass
        try:
            srv.close()
        except OSError:
            pass
        assert proxy.shutdown(timeout=3.0) is True
        assert proxy.active_worker_count() == 0
        t_srv.join(timeout=1.5)


# ==============================================================================
# 3. cinema_providers.py Sources Intact + Route Matching Early-Exit & Dedup
# ==============================================================================


def test_s14_cinema_providers_all_sources_intact() -> None:
    sources = default_cinema_sources()
    enabled = [s for s in sources if s.enabled]
    vods = builtin_vod_sources(enabled_only=True)

    assert len(sources) >= 50
    assert len(enabled) >= 50
    assert len(vods) >= 48
    assert len(_BUILTIN_SEED_LATENCY_MS) >= 35
    for expected_kind in (
        "rrdynb_catalog",
        "hot_aggregator",
        "maccms_json",
        "maccms_xml",
        "m3u_playlist",
        "archive_open",
    ):
        assert expected_kind in SITE_ADAPTER_REGISTRY


def test_s14_match_playable_routes_early_exit_cuts_straggler_latency_fast_and_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cinema_providers, "_health_file_path", lambda: tmp_path / "cinema_health.json")
    monkeypatch.setattr(cinema_providers, "_cache_file_path", lambda: tmp_path / "cinema_resolve_cache.json")
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no net")))
    monkeypatch.setattr(requests.Session, "send", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no http")))
    reset_source_health()
    cinema_providers._RESOLVE_CACHE.clear()

    release_slow = threading.Event()
    slow_stopped_early = threading.Event()

    # Build 10 sources: 6 fast + 4 slow stragglers
    sources = [
        CinemaSource(f"fast_{i}", f"快线{i}", "maccms_json", f"https://fast{i}.example.org/api")
        for i in range(6)
    ] + [
        CinemaSource(f"slow_{i}", f"慢线{i}", "maccms_json", f"https://slow{i}.example.org/api")
        for i in range(4)
    ]
    for i in range(6):
        record_source_health(f"fast_{i}", ok=True, latency_ms=100 + i * 25)
    for i in range(4):
        record_source_health(f"slow_{i}", ok=True, latency_ms=1500 + i * 100)

    def _mock_catalog(src: CinemaSource, *, keyword: str = "", stop=None, **_kw):
        if src.id.startswith("fast_"):
            idx = int(src.id.split("_")[1])
            # In fast_mode test, let fast_3..fast_5 stall to verify 3-route fast early-exit
            if keyword == "三体快速测试" and idx >= 3:
                for _ in range(40):
                    if stop is not None and (stop() if callable(stop) else stop.is_set()):
                        slow_stopped_early.set()
                        return [], []
                    if release_slow.wait(timeout=0.05):
                        break
                return [], []
            time.sleep(0.01)
            ep = PlayEpisode("第01集", f"https://cdn.{src.id}.example.org/{keyword}/ep1.m3u8", 0)
            rt = PlayRoute(f"{src.name} · m3u8", src.id, src.name, (ep,), quality="1080P")
            return [
                CinemaItem(
                    key=f"{keyword}|2025",
                    title=keyword,
                    source_id=src.id,
                    source_name=src.name,
                    year="2025",
                    routes=(rt,),
                )
            ], []

        # Slow Wave-2 stragglers hang for up to 3.0s unless stopped early
        for _ in range(60):
            if stop is not None and (stop() if callable(stop) else stop.is_set()):
                slow_stopped_early.set()
                return [], []
            if release_slow.wait(timeout=0.05):
                break
        return [], []

    monkeypatch.setattr(cinema_providers, "fetch_cinema_catalog", _mock_catalog)

    try:
        # 1) fast_mode=True: 3 fast routes arrive -> immediate early-exit in <0.4s (never waits 2.5s!)
        t0 = time.perf_counter()
        fast_routes = match_playable_routes(sources, "三体快速测试", year="2025", timeout=2.5, fast_mode=True)
        fast_elapsed = time.perf_counter() - t0
        assert len(fast_routes) == 3
        assert fast_elapsed < 0.45, f"fast_mode early-exit took {fast_elapsed:.3f}s (expected <0.45s)"
        assert [r.source_id for r in fast_routes] == ["fast_0", "fast_1", "fast_2"]
        assert slow_stopped_early.wait(timeout=0.5), "Early-exit did not signal done_early stop to stragglers"

        # 2) fast_mode=False: 6 fast routes arrive while 4 slow stragglers hang -> early-exit in <0.45s (never waits 4.0s!)
        cinema_providers._RESOLVE_CACHE.clear()
        slow_stopped_early.clear()
        t1 = time.perf_counter()
        full_routes = match_playable_routes(sources, "凡人修仙传全量测试", year="2025", timeout=4.0, fast_mode=False)
        full_elapsed = time.perf_counter() - t1
        assert len(full_routes) == 6
        assert full_elapsed < 0.45, f"full_mode early-exit took {full_elapsed:.3f}s (expected <0.45s)"
        assert full_routes[0].source_id == "fast_0"
        assert full_routes[0].latency_ms <= full_routes[-1].latency_ms
    finally:
        release_slow.set()
        reset_source_health()
        cinema_providers._RESOLVE_CACHE.clear()


def test_s14_match_playable_routes_canonical_dedup_and_inflight_coalescing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cinema_providers, "_health_file_path", lambda: tmp_path / "cinema_health.json")
    monkeypatch.setattr(cinema_providers, "_cache_file_path", lambda: tmp_path / "cinema_resolve_cache.json")
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no net")))
    monkeypatch.setattr(requests.Session, "send", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no http")))
    reset_source_health()
    cinema_providers._RESOLVE_CACHE.clear()

    release_slow = threading.Event()
    sources = [
        CinemaSource(f"m{i}", f"镜像{i}", "maccms_json", f"https://m{i}.example.org/api")
        for i in range(6)
    ]
    record_source_health("m0", ok=True, latency_ms=400)
    record_source_health("m1", ok=True, latency_ms=150)
    record_source_health("m2", ok=True, latency_ms=300)
    record_source_health("m3", ok=True, latency_ms=220)
    record_source_health("m4", ok=True, latency_ms=900)
    record_source_health("m5", ok=True, latency_ms=950)

    def _mock_mirror_catalog(src: CinemaSource, *, keyword: str = "", stop=None, **_kw):
        # m0, m1, m2 all return canonical-equivalent mirror URLs pointing to the SAME CDN path!
        if src.id == "m0":
            url = "http://SHARED-CDN.EXAMPLE.ORG:80/vod/ep1.m3u8"
        elif src.id == "m1":
            url = "https://shared-cdn.example.org:443/vod/ep1.m3u8"
        elif src.id == "m2":
            url = "https://shared-cdn.example.org/vod/ep1.m3u8"
        elif src.id == "m3":
            # Distinct backup CDN arrives at 45ms -> must NOT be missed by mirror-duplicate early-exit!
            time.sleep(0.045)
            url = "https://distinct-cdn.example.org/vod/ep1.m3u8"
        else:
            for _ in range(40):
                if stop is not None and (stop() if callable(stop) else stop.is_set()):
                    return [], []
                if release_slow.wait(timeout=0.05):
                    break
            return [], []
        ep = PlayEpisode("第01集", url, 0)
        rt = PlayRoute(f"{src.name} · m3u8", src.id, src.name, (ep,), quality="1080P")
        return [CinemaItem("星际去重|2026", "星际去重", src.id, src.name, year="2026", routes=(rt,))], []

    monkeypatch.setattr(cinema_providers, "fetch_cinema_catalog", _mock_mirror_catalog)
    try:
        t0 = time.perf_counter()
        routes = match_playable_routes(sources, "星际去重", year="2026", timeout=2.5, fast_mode=True)
        elapsed = time.perf_counter() - t0
        # Exactly 2 unique streams: fastest HTTPS version of shared-cdn (m1, 150ms) + distinct-cdn (m3, 220ms)
        assert len(routes) == 2
        assert [r.source_id for r in routes] == ["m1", "m3"]
        assert routes[0].episodes[0].url.startswith("https://")
        assert elapsed < 0.65, f"Grace-window exit took {elapsed:.3f}s (expected <0.65s)"
    finally:
        release_slow.set()

    # In-flight coalescing: 4 concurrent cold callers invoke each resolver ONCE, not 4x!
    cinema_providers._RESOLVE_CACHE.clear()
    call_counts: dict[str, int] = {}
    call_lock = threading.Lock()
    coal_sources = sources[:3]

    def _mock_coalesce_catalog(src: CinemaSource, *, keyword: str = "", **_kw):
        with call_lock:
            call_counts[src.id] = call_counts.get(src.id, 0) + 1
        time.sleep(0.06)
        ep = PlayEpisode("第01集", f"https://coal.{src.id}.example.org/1.m3u8", 0)
        rt = PlayRoute(f"{src.name} · m3u8", src.id, src.name, (ep,), quality="1080P")
        return [CinemaItem("并发合流|2026", "并发合流", src.id, src.name, year="2026", routes=(rt,))], []

    monkeypatch.setattr(cinema_providers, "fetch_cinema_catalog", _mock_coalesce_catalog)
    start_barrier = threading.Barrier(4, timeout=5.0)
    results: list[tuple[PlayRoute, ...]] = []
    res_lock = threading.Lock()

    def _caller() -> None:
        start_barrier.wait()
        r = match_playable_routes(coal_sources, "并发合流", year="2026", timeout=2.0, fast_mode=True)
        with res_lock:
            results.append(r)

    threads = [threading.Thread(target=_caller) for _ in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=5.0)
        assert not th.is_alive()

    assert len(results) == 4
    assert all(len(r) == 3 for r in results)
    assert all(r == results[0] for r in results)
    assert all(cnt == 1 for cnt in call_counts.values()), f"Expected 1 fetch per source via coalescing, got {call_counts}"

    reset_source_health()
    cinema_providers._RESOLVE_CACHE.clear()
