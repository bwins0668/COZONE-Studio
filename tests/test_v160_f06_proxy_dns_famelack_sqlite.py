"""COZONE Studio v1.6.0 F06 verification suite.

Covers all WS-D6 (F06) deliverables:
1. Proxy & Outbound HTTP Low-Latency (`cinema_proxy.py`, `public_pooled_http.py`):
   - `TCP_NODELAY` / `disable_nagle_algorithm = True` and `request_queue_size = 64`.
   - Bounded 32-thread daemon pool in `_TrackedProxyHTTPServer`, cleanly drained on `shutdown()`.
   - HTTP 206 probe & MP4 header prewarm EOF drain before `release_conn()` for warm keep-alive reuse.
   - Batched `_record_bytes` (256 KiB / 100 ms) with O(1) sliding-window summation.
2. Core DNS TTL Cache (`live_catalog.py`):
   - `_ORIG_GETADDRINFO` capture, bounded 2048-entry TTL cache (300s positive, 30s negative),
     shared bounded 6-thread daemon pool, and mandatory monkeypatch bypass.
3. `famelack_catalog.py` & `LiveChannel` Peak Memory Reduction:
   - Removal of permanent `@lru_cache` on `_load_bundled_raw()` with `.cache_clear()` & `.__wrapped__()` compat.
   - Fast lightweight `get_famelack_summary_counts()` with zero `LiveChannel` instantiations.
   - `LiveChannel` `slots=True` compatibility.
4. SQLite Memory Coordinator, FFmpeg Pipe Close, EPG Deferral + Pooled Gzip Session, Bounded Music Caches:
   - Unified `DEFAULT_SQLITE_COORDINATOR` registration, 8 MiB secondary `mmap_size`, safe
     `PRAGMA wal_checkpoint(TRUNCATE)` on `close()` (including `gc.disable()` Windows `rmtree`),
     `cinema_store.metadata_cache` <= 8192 pruning, `music_taste_profile` capacity pruning.
   - `live_ffmpeg_bridge._terminate_proc` explicit `stdout` & `stderr` pipe close.
   - `live_epg` 250 ms `_load_cache_bg` deferral + pooled gzip `requests.Session` closed on `shutdown()`/`close()`.
   - Bounded `OrderedDict(max=8)` music sessions closing evicted sessions + <= 512 regex/cooldown caps.
"""
from __future__ import annotations

import ast
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import gc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import stat
import struct
import threading
import time
from types import SimpleNamespace
import urllib.request

import pytest
import requests

from cozone.core import (
    cinema_proxy,
    cinema_store,
    db_pool_tuning,
    famelack_catalog,
    free_music_hub,
    live_catalog,
    live_epg,
    live_ffmpeg_bridge,
    music_taste_profile,
    public_pooled_http,
    qing_music_provider,
    sqlite_base,
)
from cozone.core.bulk_queue import BulkQueue
from cozone.core.cinema_proxy import LocalCinemaProxy, _RegisteredStream, _TrackedProxyHTTPServer
from cozone.core.cinema_store import CinemaStore
from cozone.core.comic_store import ComicStore
from cozone.core.ebook_store import EbookStore
from cozone.core.library import Library
from cozone.core.live_catalog import LiveChannel, PublicHTTPURLError
from cozone.core.live_epg import LiveEpgService
from cozone.core.music_library_store import MusicLibraryStore
from cozone.core.music_taste_profile import TasteProfileStore
from cozone.core.resource_store import ResourceStore

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_synthetic_mp4(total_bytes: int) -> bytes:
    ftyp = struct.pack(">I4s", 24, b"ftyp") + b"isom\x00\x00\x02\x00isomiso2mp41"
    moov_body = b"MOOV_F06_" + bytes(range(256)) * 8
    moov = struct.pack(">I4s", 8 + len(moov_body), b"moov") + moov_body
    head = ftyp + moov
    mdat_total = max(16, total_bytes - len(head))
    return head + struct.pack(">I4s", mdat_total, b"mdat") + (b"\xAB" * (mdat_total - 8))


@contextmanager
def _keepalive_upstream(route_fn):
    peer_ports: list[int] = []
    seen_requests: list[tuple[str, str, str | None]] = []
    lock = threading.Lock()

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            return

        def _dispatch(self, method: str) -> None:
            with lock:
                peer_ports.append(int(self.client_address[1]))
                seen_requests.append((method, self.path, self.headers.get("Range")))
            try:
                route_fn(self, method)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                self.close_connection = True

        def do_HEAD(self):  # noqa: N802
            self._dispatch("HEAD")

        def do_GET(self):  # noqa: N802
            self._dispatch("GET")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    th.start()
    try:
        yield SimpleNamespace(port=int(srv.server_address[1]), peer_ports=peer_ports, seen=seen_requests, lock=lock)
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def _http_get(url: str, *, method: str = "GET", timeout: float = 5.0) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return int(resp.status), {k.lower(): v for k, v in resp.headers.items()}, resp.read()


def _wait_until(pred, *, timeout: float = 4.0) -> bool:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


# ==============================================================================
# 1. Proxy & Outbound HTTP Low-Latency
# ==============================================================================


def test_f06_proxy_nodelay_queue_size_and_pooled_http_tcp_nodelay(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _TrackedProxyHTTPServer.request_queue_size == 64
    assert _TrackedProxyHTTPServer.disable_nagle_algorithm is True
    assert _TrackedProxyHTTPServer.max_workers == 32

    # Verify cinema_proxy.create_connection enables TCP_NODELAY even when socket_options=None
    proxy = LocalCinemaProxy()
    try:
        def _ok(handler, _method):
            handler.send_response(200)
            handler.send_header("Content-Length", "2")
            handler.end_headers()
            handler.wfile.write(b"ok")

        with _keepalive_upstream(_ok) as up:
            reg_url = proxy.register_stream(f"http://127.0.0.1:{up.port}/ok", public_only=False)
            tok = proxy._extract_token(reg_url)
            with proxy._upstream_request_ctx(tok):
                sock = cinema_proxy.create_connection(("127.0.0.1", up.port), timeout=3.0, socket_options=None)
                try:
                    assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) != 0
                finally:
                    proxy._unregister_inflight_upstream_socket(sock, tok)
                    sock.close()

        # Verify handler inside LocalCinemaProxy has disable_nagle_algorithm = True
        proxy.start()
        assert proxy._server is not None
        assert proxy._server.RequestHandlerClass.disable_nagle_algorithm is True
        assert proxy._server.request_queue_size == 64

        # Verify public_pooled_http sets TCP_NODELAY on created sockets
        observed_nodelay: list[int] = []
        real_socket = socket.socket

        class _SpySocket(real_socket):
            def connect(self, address):
                observed_nodelay.append(int(self.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY)))
                if isinstance(address, tuple) and address[0] == "93.184.216.34":
                    return super().connect(("127.0.0.1", address[1]))
                return super().connect(address)

        with _keepalive_upstream(_ok) as up:
            monkeypatch.setattr(public_pooled_http.socket, "socket", _SpySocket)
            public_pooled_http.close_pooled_http()
            try:
                res = public_pooled_http.fetch_pooled_document(f"http://93.184.216.34:{up.port}/ping", timeout=3.0)
                assert res.status == 200 and res.body == b"ok"
                assert observed_nodelay and all(v != 0 for v in observed_nodelay)
            finally:
                public_pooled_http.close_pooled_http()
    finally:
        assert proxy.shutdown(timeout=1.5) is True


def test_f06_proxy_server_bounded_32_worker_daemon_pool_and_clean_shutdown() -> None:
    gate = threading.Event()
    in_flight = 0
    peak_in_flight = 0
    in_lock = threading.Lock()

    def _slow_ok(handler, _method):
        nonlocal in_flight, peak_in_flight
        with in_lock:
            in_flight += 1
            if in_flight > peak_in_flight:
                peak_in_flight = in_flight
        try:
            gate.wait(timeout=2.0)
            handler.send_response(200)
            handler.send_header("Content-Length", "2")
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(b"ok")
        finally:
            with in_lock:
                in_flight -= 1

    with _keepalive_upstream(_slow_ok) as up:
        proxy = LocalCinemaProxy()
        try:
            proxy_url = proxy.register_stream(
                f"http://127.0.0.1:{up.port}/item.ts",
                public_only=False,
                clear_seg_cache=False,
            )
            assert proxy._server is not None

            def _fetch(_idx: int) -> int:
                try:
                    st, _h, _b = _http_get(proxy_url, timeout=4.0)
                    return st
                except Exception:
                    return 0

            with ThreadPoolExecutor(max_workers=40) as client_pool:
                futs = [client_pool.submit(_fetch, i) for i in range(40)]
                assert _wait_until(lambda: len(proxy._server.active_worker_threads()) >= 8, timeout=2.0)
                workers = proxy._server.active_worker_threads()
                assert 1 <= len(workers) <= 32
                assert all(t.daemon for t in workers)
                gate.set()
                statuses = [f.result(timeout=5.0) for f in futs]

            assert all(st == 200 for st in statuses)
            assert len(proxy._server.active_worker_threads()) <= 32
        finally:
            t0 = time.perf_counter()
            assert proxy.shutdown(timeout=2.0) is True
            assert (time.perf_counter() - t0) < 1.0
            assert proxy.active_worker_count() == 0


def test_f06_http_206_probe_and_mp4_prewarm_drain_to_eof_reuses_warm_connection() -> None:
    mp4_payload = _make_synthetic_mp4(600_000)

    def _route(handler, method: str) -> None:
        if handler.path == "/audio.mp3":
            if method == "HEAD":
                handler.send_response(405)
                handler.send_header("Content-Length", "0")
                handler.send_header("Connection", "keep-alive")
                handler.end_headers()
                return
            rng = handler.headers.get("Range")
            if rng == "bytes=0-0":
                handler.send_response(206)
                handler.send_header("Content-Type", "audio/mpeg")
                handler.send_header("Content-Range", "bytes 0-0/1024")
                handler.send_header("Content-Length", "1")
                handler.send_header("Connection", "keep-alive")
                handler.end_headers()
                handler.wfile.write(b"X")
                return
            body = b"A" * 1024
            handler.send_response(200)
            handler.send_header("Content-Type", "audio/mpeg")
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Connection", "keep-alive")
            handler.end_headers()
            handler.wfile.write(body)
            return

        if handler.path in ("/ep1.mp4", "/ep2.mp4"):
            rng = handler.headers.get("Range") or ""
            if rng.startswith("bytes=0-"):
                end = min(len(mp4_payload) - 1, int(rng.split("-", 1)[1]))
                chunk = mp4_payload[: end + 1]
                handler.send_response(206)
                handler.send_header("Content-Type", "video/mp4")
                handler.send_header("Accept-Ranges", "bytes")
                handler.send_header("Content-Range", f"bytes 0-{end}/{len(mp4_payload)}")
                handler.send_header("Content-Length", str(len(chunk)))
                handler.send_header("Connection", "keep-alive")
                handler.end_headers()
                handler.wfile.write(chunk)
                return
            handler.send_response(200)
            handler.send_header("Content-Type", "video/mp4")
            handler.send_header("Content-Length", str(len(mp4_payload)))
            handler.send_header("Connection", "keep-alive")
            handler.end_headers()
            handler.wfile.write(mp4_payload)

    with _keepalive_upstream(_route) as up:
        proxy = LocalCinemaProxy()
        try:
            # 1) Audio HEAD -> 405 -> 206 bytes=0-0 probe -> 1-byte EOF drained -> warm socket reused on GET
            audio_url = proxy.register_audio_stream(f"http://127.0.0.1:{up.port}/audio.mp3", ext="mp3")
            st_h, hdr_h, _ = _http_get(audio_url, method="HEAD")
            assert st_h == 200 and hdr_h.get("content-length") == "1024"
            st_g, _hdr_g, body_g = _http_get(audio_url, method="GET")
            assert st_g == 200 and len(body_g) == 1024
            with up.lock:
                # GET(206 bytes=0-0) drains its 1-byte body to EOF before release_conn(),
                # so the following GET(200) reuses the exact same keep-alive socket port!
                assert len(up.peer_ports) == 3
                assert up.peer_ports[1] == up.peer_ports[2], (
                    f"206 probe closed warm socket instead of reusing: {up.peer_ports}"
                )

            # 2) Direct MP4 prewarm 206 (512 KiB) drains EOF & returns warm socket to urllib3 pool
            with up.lock:
                start_idx = len(up.peer_ports)
            ep1 = proxy.prewarm_next_stream(f"http://127.0.0.1:{up.port}/ep1.mp4", public_only=False)
            tok1 = proxy._extract_token(ep1)
            assert _wait_until(
                lambda: proxy._seg_cache.get(f"{tok1}|http://127.0.0.1:{up.port}/ep1.mp4", ttl=600.0) is not None,
                timeout=4.0,
            )
            ep2 = proxy.prewarm_next_stream(f"http://127.0.0.1:{up.port}/ep2.mp4", public_only=False)
            tok2 = proxy._extract_token(ep2)
            assert _wait_until(
                lambda: proxy._seg_cache.get(f"{tok2}|http://127.0.0.1:{up.port}/ep2.mp4", ttl=600.0) is not None,
                timeout=4.0,
            )
            with up.lock:
                mp4_ports = up.peer_ports[start_idx:]
                assert len(mp4_ports) == 2
                assert mp4_ports[0] == mp4_ports[1], f"MP4 206 prewarm failed to reuse warm socket: {mp4_ports}"

            # 3) Oversized unread 206 is NOT drained (guard against draining huge bodies)
            released = []
            huge_raw = SimpleNamespace(
                length_remaining=10 * 1024 * 1024,
                read=lambda *_a, **_kw: pytest.fail("must not drain oversized 206"),
                release_conn=lambda: released.append(True),
            )
            huge_resp = SimpleNamespace(status_code=206, raw=huge_raw, _content_consumed=False)
            assert LocalCinemaProxy._drain_small_206_and_release(huge_resp) is False
            assert not released
        finally:
            assert proxy.shutdown(timeout=1.5) is True


def test_f06_record_bytes_batched_256kb_100ms_and_o1_sliding_window(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(cinema_proxy.time, "monotonic", lambda: clock[0])

    proxy = LocalCinemaProxy()
    try:
        reg = _RegisteredStream(token="tok-bw", url="https://cdn.example/live.ts", target_duration=2.0)

        # 1) Sub-threshold chunks (< 256 KiB and < 100 ms) are batched with zero sample appends
        for _ in range(10):
            proxy._record_bytes(16 * 1024, reg)  # 160 KiB total
        assert len(proxy._bw_samples) == 0
        assert proxy._bw_samples_total == 0
        assert reg.last_bytes_ts == pytest.approx(1000.0)

        # 2) Crossing 256 KiB flushes in ONE single sample and updates O(1) running totals
        proxy._record_bytes(96 * 1024, reg)  # 256 KiB exact
        assert len(proxy._bw_samples) == 1
        assert proxy._bw_samples_total == 256 * 1024
        assert len(reg._bw_window) == 1
        assert reg._bw_window_total == 256 * 1024
        assert reg.measured_bitrate_bps > 0

        # 3) Advancing >= 100 ms flushes sub-256 KiB batch on next call
        clock[0] = 1000.05
        proxy._record_bytes(8 * 1024, reg)
        assert len(proxy._bw_samples) == 1
        clock[0] = 1000.16  # 110 ms since batch started at 1000.05
        proxy._record_bytes(8 * 1024, reg)
        assert len(proxy._bw_samples) == 2
        assert proxy._bw_samples_total == (256 + 16) * 1024
        assert reg._bw_window_total == (256 + 16) * 1024

        # 4) Sliding window expiration subtracts expired samples in O(1)
        clock[0] = 1004.0  # > 3.5s after both samples -> stats() drains all expired
        st = proxy.stats()
        assert st["speed_bps"] == 0
        assert len(proxy._bw_samples) == 0
        assert proxy._bw_samples_total == 0
    finally:
        proxy.shutdown(timeout=1.0)


# ==============================================================================
# 2. Core DNS TTL Cache + Shared 6-Thread Pool + Monkeypatch Bypass
# ==============================================================================


def test_f06_dns_ttl_cache_positive_negative_eviction_pool_and_monkeypatch_bypass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_catalog.clear_dns_cache()
    clock = [500.0]
    monkeypatch.setattr(live_catalog.time, "monotonic", lambda: clock[0])

    # A. Positive 300s TTL & Negative 30s TTL when socket.getaddrinfo IS _ORIG_GETADDRINFO
    calls: list[tuple[str, int]] = []

    def _controlled_gai(host, port, *_args, **_kwargs):
        calls.append((host, int(port)))
        if host == "ok.public.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", int(port)))]
        if host == "fail.public.test":
            raise socket.gaierror(11001, "getaddrinfo failed")
        if host == "private.public.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", int(port)))]
        if host.startswith("evict-"):
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.35", int(port)))]
        raise AssertionError(f"Unexpected host: {host}")

    monkeypatch.setattr(live_catalog, "_ORIG_GETADDRINFO", _controlled_gai)
    monkeypatch.setattr(socket, "getaddrinfo", _controlled_gai)

    try:
        # Positive hit within 300s
        r1 = live_catalog.resolve_public_addresses("ok.public.test", 443)
        r2 = live_catalog.resolve_public_addresses("ok.public.test", 443)
        assert r1 == r2
        assert len(calls) == 1

        # Positive expiry after 300s
        clock[0] = 801.0
        r3 = live_catalog.resolve_public_addresses("ok.public.test", 443)
        assert r3 == r1
        assert len(calls) == 2

        # Negative TTL (30s) for both gaierror and non-public IP rejection
        with pytest.raises(PublicHTTPURLError):
            live_catalog.resolve_public_addresses("fail.public.test", 443)
        with pytest.raises(PublicHTTPURLError):
            live_catalog.resolve_public_addresses("fail.public.test", 443)
        assert sum(1 for h, _p in calls if h == "fail.public.test") == 1

        with pytest.raises(PublicHTTPURLError):
            live_catalog.resolve_public_addresses("private.public.test", 443)
        with pytest.raises(PublicHTTPURLError):
            live_catalog.resolve_public_addresses("private.public.test", 443)
        assert sum(1 for h, _p in calls if h == "private.public.test") == 1

        # After 30s negative TTL expires -> re-queries DNS
        clock[0] = 832.0
        with pytest.raises(PublicHTTPURLError):
            live_catalog.resolve_public_addresses("fail.public.test", 443)
        assert sum(1 for h, _p in calls if h == "fail.public.test") == 2

        # Bounded max=2048 cache eviction
        for idx in range(2100):
            live_catalog.resolve_public_addresses(f"evict-{idx}.public.test", 80)
        assert len(live_catalog._DNS_TTL_CACHE) <= 2048

        # Shared bounded 6-thread daemon pool for deadline resolution
        res_deadline = live_catalog.resolve_public_addresses("ok.public.test", 80, deadline=clock[0] + 5.0)
        assert res_deadline[0][3][0] == "93.184.216.34"
        pool = live_catalog._DNS_RESOLVE_POOL
        assert pool is not None
        assert pool._max_workers == 6
        assert all(t.daemon for t in list(pool._threads))

        # B. MANDATORY MONKEYPATCH BYPASS: patching socket.getaddrinfo bypasses cached positive & negative entries!
        bypass_calls: list[str] = []

        def _monkey_gai(host, port, *_args, **_kwargs):
            bypass_calls.append(host)
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.99", int(port)))]

        monkeypatch.setattr(socket, "getaddrinfo", _monkey_gai)
        assert socket.getaddrinfo is not live_catalog._ORIG_GETADDRINFO
        # Even though ok.public.test and fail.public.test are still hot in _DNS_TTL_CACHE,
        # monkeypatched socket.getaddrinfo MUST bypass the cache completely on every call!
        b1 = live_catalog.resolve_public_addresses("ok.public.test", 443)
        b2 = live_catalog.resolve_public_addresses("ok.public.test", 443)
        b3 = live_catalog.resolve_public_addresses("fail.public.test", 443)
        assert b1[0][3][0] == "93.184.216.99"
        assert b2[0][3][0] == "93.184.216.99"
        assert b3[0][3][0] == "93.184.216.99"
        assert bypass_calls == ["ok.public.test", "ok.public.test", "fail.public.test"]
    finally:
        live_catalog.clear_dns_cache()


# ==============================================================================
# 3. Famelack Peak Memory Reduction & LiveChannel slots=True
# ==============================================================================


def test_f06_famelack_no_raw_lru_fast_summary_zero_livechannel_and_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) _load_bundled_raw is NOT permanently LRU-cached, yet cache_clear() and __wrapped__() stay compatible
    assert not hasattr(famelack_catalog._load_bundled_raw, "cache_info")
    assert callable(famelack_catalog._load_bundled_raw.cache_clear)
    assert callable(famelack_catalog._load_bundled_raw.__wrapped__)
    famelack_catalog._load_bundled_raw.cache_clear()

    # 2) get_famelack_summary_counts() computes exact counts without instantiating ANY LiveChannel
    famelack_catalog.clear_famelack_cache()
    monkeypatch.setattr(
        famelack_catalog,
        "_build_channel_from_fields",
        lambda *_a, **_kw: pytest.fail("get_famelack_summary_counts must not instantiate LiveChannel"),
    )
    monkeypatch.setattr(
        famelack_catalog,
        "LiveChannel",
        lambda *_a, **_kw: pytest.fail("get_famelack_summary_counts must not instantiate LiveChannel"),
    )
    summary = famelack_catalog.get_famelack_summary_counts()
    assert summary == {
        "tv": 7392,
        "radio": 26498,
        "webcams": 3812,
        "total": 37702,
        "categories": 78,
    }
    # Cached hit is < 5ms
    t0 = time.perf_counter()
    summary2 = famelack_catalog.get_famelack_summary_counts()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert summary2 == summary
    assert elapsed_ms < 5.0

    # Category counts also work without building LiveChannel objects
    tv_cats = famelack_catalog.get_famelack_category_counts("tv")
    assert tv_cats["all"] == 7392
    assert len(tv_cats) == 30

    # 3) LiveChannel uses slots=True
    assert hasattr(LiveChannel, "__slots__")
    ch = LiveChannel(
        key="f06-1",
        name="Test Channel",
        provider="Test",
        country="日本",
        language="日语",
        category="新闻",
        url="https://93.184.216.34/live.m3u8",
        source_type="hls",
        backup_urls=("https://93.184.216.35/live.m3u8",),
    )
    assert not hasattr(ch, "__dict__")
    assert LiveChannel.from_dict(ch.to_dict()) == ch


# ==============================================================================
# 4. SQLite Coordinator, 8 MiB Secondary MMAP, WAL Truncate, Capacity Pruning
# ==============================================================================


def _pragma_scalar(conn: sqlite3.Connection, sql: str):
    cur = conn.execute(sql)
    try:
        row = cur.fetchone()
        return row[0] if row is not None else None
    finally:
        cur.close()


def test_f06_sqlite_coordinator_8mib_secondary_mmap_wal_truncate_and_gc_disabled_rmtree(
    tmp_path: Path,
) -> None:
    coord = db_pool_tuning.DEFAULT_SQLITE_COORDINATOR
    assert db_pool_tuning.SECONDARY_MMAP_BYTES == 8 * 1024 * 1024
    assert db_pool_tuning.DEFAULT_MMAP_BYTES == 64 * 1024 * 1024

    sandbox = tmp_path / "all_stores_gc_off"
    sandbox.mkdir()

    lib = Library(sandbox / "library.db")
    cstore = CinemaStore(sandbox / "cinema_state.db")
    estore = EbookStore(db_path=sandbox / "ebook_library.db")
    mstore = MusicLibraryStore(sandbox / "music_library.db")
    bq = BulkQueue(sandbox / "bulk_queue.sqlite3")
    comic = ComicStore(sandbox)
    rstore = ResourceStore(sandbox / "resource_results.sqlite3")

    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        # Trigger reader & kept writer on BulkQueue
        bq.keep_connection()
        batch = bq.import_text("https://x.com/demo/status/1001")
        _ = bq.platform_counts(batch["id"])

        # Persistent stores are registered in DEFAULT_SQLITE_COORDINATOR with exact MMAP sizes
        subs = set(coord.registered_subsystems())
        assert {"library", "cinema", "ebook", "music", "bulk_queue"}.issubset(subs)

        assert int(_pragma_scalar(lib._conn(), "PRAGMA mmap_size")) == 64 * 1024 * 1024
        assert int(_pragma_scalar(cstore._conn, "PRAGMA mmap_size")) == 8 * 1024 * 1024
        assert int(_pragma_scalar(estore._conn, "PRAGMA mmap_size")) == 8 * 1024 * 1024
        assert int(_pragma_scalar(mstore._conn, "PRAGMA mmap_size")) == 8 * 1024 * 1024
        assert int(_pragma_scalar(bq._read_conn, "PRAGMA mmap_size")) == 8 * 1024 * 1024

        # Ephemeral-connection stores (ComicStore & ResourceStore) register while active and use 8 MiB mmap
        with comic._db() as c_conn:
            assert "comic" in coord.registered_subsystems()
            assert int(_pragma_scalar(c_conn, "PRAGMA mmap_size")) == 8 * 1024 * 1024
            c_conn.execute("INSERT OR REPLACE INTO prefs VALUES ('k', 'v')")
        with rstore._connection(write=True) as r_conn:
            assert "resource" in coord.registered_subsystems()
            assert int(_pragma_scalar(r_conn, "PRAGMA mmap_size")) == 8 * 1024 * 1024

        # Write data to create WAL frames on CinemaStore & Library
        cstore.save_cached_metadata("test_movie", rating="9.1", summary="hello")
        lib._conn().execute("INSERT INTO items(platform, author, work_id, date, url, caption, folder, added_at) VALUES ('x','a','1','2026-01-01','https://x.com/a/1','','',1.0)")
        lib._conn().commit()

        # Close all stores deterministically (safe wal_checkpoint(TRUNCATE) + unregister)
        lib.close_all()
        cstore.close()
        estore.close()
        mstore.close()
        bq.close()
        comic.close()
        rstore.close()

        # WAL files truncated or removed cleanly
        for db_name in ("library.db", "cinema_state.db", "ebook_library.db", "music_library.db", "bulk_queue.sqlite3"):
            wal = sandbox / f"{db_name}-wal"
            assert not wal.exists() or wal.stat().st_size == 0

        # Immediate rmtree under gc.disable() proves zero lingering Windows MMAP/file handles!
        shutil.rmtree(sandbox)
        assert not sandbox.exists()
    finally:
        for st in (lib, cstore, estore, mstore, bq, comic, rstore):
            try:
                if hasattr(st, "close_all"):
                    st.close_all()
                else:
                    st.close()
            except Exception:
                pass
        if gc_was_enabled:
            gc.enable()


def test_f06_close_wal_checkpoint_degrades_gracefully_on_readonly_and_busy(tmp_path: Path) -> None:
    db_file = tmp_path / "ro_busy.db"
    st = CinemaStore(db_file)
    st.save_cached_metadata("movie_a", rating="8.5")

    # Hold exclusive lock from external connection -> close() must not block or raise
    ext = sqlite3.connect(str(db_file), timeout=0.05, isolation_level=None)
    try:
        ext.execute("BEGIN EXCLUSIVE")
        t0 = time.perf_counter()
        st.close()
        assert (time.perf_counter() - t0) < 1.5
    finally:
        try:
            ext.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        ext.close()

    # Readonly file -> close_healthy_conn must not raise
    os.chmod(db_file, stat.S_IREAD)
    try:
        ro_conn = sqlite3.connect(f"file:{db_file.as_posix()}?mode=ro", uri=True)
        sqlite_base.close_healthy_conn(ro_conn)
    finally:
        os.chmod(db_file, stat.S_IWRITE | stat.S_IREAD)


def test_f06_cinema_metadata_cache_and_music_taste_profile_bounded_pruning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert cinema_store.MAX_METADATA_CACHE_ROWS == 8192

    # 1) CinemaStore.metadata_cache auto-pruning & explicit prune_metadata_cache
    monkeypatch.setattr(cinema_store, "MAX_METADATA_CACHE_ROWS", 12)
    cstore = CinemaStore(tmp_path / "cinema_prune.db")
    try:
        for i in range(25):
            cstore.save_cached_metadata(f"title_{i:03d}", rating="8.0", summary=f"s{i}")
        cnt = int(_pragma_scalar(cstore._conn, "SELECT COUNT(*) FROM metadata_cache"))
        assert cnt <= 12
        # Newest entry survives
        assert cstore.get_cached_metadata("title_024") is not None
        # Explicit prune to smaller cap
        removed = cstore.prune_metadata_cache(max_rows=5)
        assert removed >= 7
        assert int(_pragma_scalar(cstore._conn, "SELECT COUNT(*) FROM metadata_cache")) == 5
    finally:
        cstore.close()

    # 2) TasteProfileStore bounded capacity pruning (events, cooccurrence, disliked)
    monkeypatch.setattr(music_taste_profile, "MAX_TASTE_EVENTS", 10)
    monkeypatch.setattr(music_taste_profile, "MAX_COOCCURRENCE_EDGES", 12)
    monkeypatch.setattr(music_taste_profile, "MAX_DISLIKED_ENTITIES", 6)

    with TasteProfileStore(tmp_path / "music_prune.db") as tp:
        t0 = 1_800_000_000.0
        for i in range(20):
            tp.record_play_event(f"tr_{i:02d}", title=f"Song {i}", artist="Artist", genre_ids=["cpop"], created_at=t0 + i)
        for i in range(10):
            tp.record_dislike(f"bad_{i:02d}", artist=f"BadArt{i}", genre_id="hiphop", created_at=t0 + 100 + i)
        tp.record_cooccurrence_session([f"node_{i}" for i in range(12)], window=3, now_ts=t0 + 200)

        def _counts(conn: sqlite3.Connection) -> tuple[int, int, int]:
            e = int(_pragma_scalar(conn, "SELECT COUNT(*) FROM music_taste_events"))
            c = int(_pragma_scalar(conn, "SELECT COUNT(*) FROM music_cooccurrence"))
            d = int(_pragma_scalar(conn, "SELECT COUNT(*) FROM music_disliked_entities"))
            return e, c, d

        ev_n, co_n, dis_n = tp._run_locked(_counts)
        assert ev_n <= 10
        assert co_n <= 12
        assert dis_n <= 6

        pruned = tp.prune_tables(max_events=4, max_cooccurrence=4, max_disliked=3)
        assert pruned["events_pruned"] >= 6
        assert pruned["cooccurrence_pruned"] >= 8
        assert pruned["disliked_pruned"] >= 3
        ev_n2, co_n2, dis_n2 = tp._run_locked(_counts)
        assert (ev_n2, co_n2, dis_n2) == (4, 4, 3)


# ==============================================================================
# 5. live_ffmpeg_bridge Pipe Close, live_epg 250ms Deferral + Gzip Pooled Session
# ==============================================================================


def test_f06_live_ffmpeg_bridge_terminate_proc_explicitly_closes_pipes() -> None:
    closed_pipes: list[str] = []

    class _TrackedPipe(io.BytesIO):
        def __init__(self, label: str) -> None:
            super().__init__(b"")
            self._label = label

        def close(self) -> None:
            closed_pipes.append(self._label)
            super().close()

    class _StubProc:
        def __init__(self) -> None:
            self.stdin = _TrackedPipe("stdin")
            self.stdout = _TrackedPipe("stdout")
            self.stderr = _TrackedPipe("stderr")
            self.terminated = False
            self.killed = False
            self._rc: int | None = None

        def poll(self):
            return self._rc

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout=None) -> int:
            raise TimeoutError("simulated hang")

        def kill(self) -> None:
            self.killed = True
            self._rc = -9

    proc = _StubProc()
    live_ffmpeg_bridge._terminate_proc(proc, timeout=0.05)
    assert proc.terminated is True
    assert proc.killed is True
    assert proc.stdin.closed is True
    assert proc.stdout.closed is True
    assert proc.stderr.closed is True
    assert {"stdin", "stdout", "stderr"} <= set(closed_pipes)


def test_f06_live_epg_250ms_deferral_and_pooled_gzip_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert LiveEpgService._CACHE_LOAD_DEFER_SEC == pytest.approx(0.25)

    # 1) 250ms startup deferral: _load_cache does NOT fire immediately; fires after ~250ms
    load_times: list[float] = []
    cache_file = tmp_path / "epg_cache.json"
    cache_file.write_text(json.dumps({"version": 1, "channels": {}, "programmes": {}}), encoding="utf-8")

    orig_load = LiveEpgService._load_cache

    def _spy_load(self):
        load_times.append(time.perf_counter())
        return orig_load(self)

    monkeypatch.setattr(LiveEpgService, "_load_cache", _spy_load)

    t_start = time.perf_counter()
    svc = LiveEpgService(cache_path=cache_file, logo_dir=tmp_path / "logos")
    try:
        assert svc._cache_loaded.is_set() is False
        assert svc.wait_for_cache(timeout=2.0) is True
        assert len(load_times) == 1
        assert (load_times[0] - t_start) >= 0.20
    finally:
        svc.close()

    # Shutdown during the 250ms window cancels deferral immediately without reading disk
    load_times.clear()
    t_cancel = time.perf_counter()
    svc2 = LiveEpgService(cache_path=cache_file, logo_dir=tmp_path / "logos2")
    svc2.shutdown()
    assert svc2.wait_for_cache(timeout=0.5) is True
    assert (time.perf_counter() - t_cancel) < 0.20
    assert load_times == []

    # 2) Pooled session reuse + gzip Accept-Encoding + clean close on close()/shutdown()
    created_sessions: list[object] = []
    seen_headers: list[dict[str, str]] = []
    closed_sessions: list[object] = []

    class _FakeResp:
        status_code = 200

        def iter_content(self, chunk_size: int = 65536):
            yield b"<tv></tv>"

        def close(self) -> None:
            return None

    class _SpyPublicSession:
        def __init__(self, *args, **kwargs) -> None:
            self.trust_env = False
            created_sessions.append(self)

        def mount(self, *_a, **_kw) -> None:
            return None

        def get(self, url, headers=None, **_kw):
            seen_headers.append(dict(headers or {}))
            return _FakeResp()

        def close(self) -> None:
            closed_sessions.append(self)

    monkeypatch.setattr(cinema_proxy, "_PublicSession", _SpyPublicSession)
    monkeypatch.setattr(live_catalog, "validate_public_http_url", lambda u, **_kw: u)

    epg = LiveEpgService(cache_path=tmp_path / "epg_pool.json", logo_dir=tmp_path / "logos3", cache_load_defer_sec=0.0)
    try:
        b1 = epg._fetch_feed_bytes("https://epg.example.test/a.xml.gz")
        b2 = epg._fetch_feed_bytes("https://epg.example.test/b.xml.gz")
        assert b1 == b"<tv></tv>" and b2 == b"<tv></tv>"
        assert len(created_sessions) == 1, "EPG must reuse a pooled session across fetches"
        assert len(seen_headers) == 2
        assert all("gzip" in h.get("Accept-Encoding", "").lower() for h in seen_headers)
        assert closed_sessions == []
    finally:
        epg.close()
    assert closed_sessions == created_sessions


# ==============================================================================
# 6. Bounded Music Sessions OrderedDict(8) + <= 512 Regex & Cooldown Caps
# ==============================================================================


def test_f06_bounded_music_sessions_ordereddict_8_and_512_regex_cooldown_caps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    qing_music_provider.close_qing_http_sessions()
    free_music_hub.close_music_hub_sessions()
    qing_music_provider.reset_qing_circuit_breakers()

    assert isinstance(qing_music_provider._QING_SHARED_SESSIONS, OrderedDict)
    assert isinstance(free_music_hub._HUB_SHARED_SESSIONS, OrderedDict)
    assert isinstance(free_music_hub._ASCII_WORD_RE_CACHE, OrderedDict)
    assert isinstance(qing_music_provider._NODE_COOLDOWN_UNTIL, OrderedDict)

    closed_qing: list[str] = []
    closed_hub: list[str] = []

    def _mk_fake_sess(bucket: list[str], tag: str):
        class _FakeSess:
            def __init__(self) -> None:
                self.tag = tag
                self.closed = False

            def close(self) -> None:
                self.closed = True
                bucket.append(self.tag)

        return _FakeSess()

    monkeypatch.setattr(
        qing_music_provider,
        "build_qing_http_session",
        lambda proxy=None, **_kw: _mk_fake_sess(closed_qing, str(proxy or "")),
    )
    monkeypatch.setattr(
        free_music_hub,
        "build_music_hub_session",
        lambda proxy=None, **_kw: _mk_fake_sess(closed_hub, str(proxy or "")),
    )

    try:
        # Insert 12 distinct proxy keys -> strictly capped at 8 and oldest 4 closed via .close()
        for i in range(12):
            qing_music_provider.get_qing_http_session(f"http://127.0.0.1:{8000 + i}")
            free_music_hub.get_music_hub_session(f"http://127.0.0.1:{9000 + i}")

        assert len(qing_music_provider._QING_SHARED_SESSIONS) == 8
        assert len(free_music_hub._HUB_SHARED_SESSIONS) == 8
        assert len(closed_qing) == 4
        assert len(closed_hub) == 4
        assert closed_qing == [f"http://127.0.0.1:{8000 + i}" for i in range(4)]
        assert closed_hub == [f"http://127.0.0.1:{9000 + i}" for i in range(4)]

        # Cap cooldown & timeout dicts at 512
        for i in range(700):
            qing_music_provider.trip_qing_node(f"node-{i}.example.test", cooldown_s=60.0)
            qing_music_provider.record_qing_node_timeout(f"to-{i}.example.test", threshold=5, cooldown_s=60.0)
        assert len(qing_music_provider._NODE_COOLDOWN_UNTIL) <= 512
        assert len(qing_music_provider._NODE_TIMEOUT_COUNTS) <= 512

        # Cap regex cache at 512
        with free_music_hub._ASCII_WORD_RE_CACHE_LOCK:
            free_music_hub._ASCII_WORD_RE_CACHE.clear()
        for i in range(700):
            free_music_hub._contains_marker_token("some sample track", f"marker{i}")
        assert len(free_music_hub._ASCII_WORD_RE_CACHE) <= 512
    finally:
        qing_music_provider.close_qing_http_sessions()
        free_music_hub.close_music_hub_sessions()
        qing_music_provider.reset_qing_circuit_breakers()


# ==============================================================================
# 7. Hygiene: UTF-8 LF, 0 broad excepts in cinema_proxy, untouchables intact
# ==============================================================================


def test_f06_owned_files_utf8_lf_and_cinema_proxy_zero_broad_except() -> None:
    owned_rel = (
        "cozone/core/cinema_proxy.py",
        "cozone/core/public_pooled_http.py",
        "cozone/core/live_catalog.py",
        "cozone/core/famelack_catalog.py",
        "cozone/core/live_ffmpeg_bridge.py",
        "cozone/core/live_epg.py",
        "cozone/core/db_pool_tuning.py",
        "cozone/core/sqlite_base.py",
        "cozone/core/cinema_store.py",
        "cozone/core/ebook_store.py",
        "cozone/core/music_library_store.py",
        "cozone/core/music_taste_profile.py",
        "cozone/core/library.py",
        "cozone/core/comic_store.py",
        "cozone/core/resource_store.py",
        "cozone/core/bulk_queue.py",
        "cozone/core/qing_music_provider.py",
        "cozone/core/free_music_hub.py",
        "cozone/core/music_hires_open_sources.py",
        "tests/test_v160_f06_proxy_dns_famelack_sqlite.py",
    )
    for rel in owned_rel:
        raw = (REPO_ROOT / rel).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {rel}"
        assert b"\r\n" not in raw, f"CRLF in {rel}"
        raw.decode("utf-8")

    tree = ast.parse((REPO_ROOT / "cozone/core/cinema_proxy.py").read_text("utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            assert node.type is not None, f"Bare except in cinema_proxy.py:{node.lineno}"
            names = (
                [ast.unparse(e) for e in node.type.elts]
                if isinstance(node.type, ast.Tuple)
                else [ast.unparse(node.type)]
            )
            assert "Exception" not in names, f"Broad except Exception in cinema_proxy.py:{node.lineno}"
