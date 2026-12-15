"""Unit, pooling, concurrency, and fast-path routing tests for v1.1.5 S09."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import math
import os
from pathlib import Path
import threading
import time

import pytest
import requests

from cozone.core import durable
from cozone.core import public_source_session as PSS
from cozone.core.source_health_router import (
    DEFAULT_COOLDOWN_SECONDS,
    DEFAULT_MAX_COOLDOWN_MULTIPLIER,
    DEFAULT_SLOW_LATENCY_MS,
    TELEMETRY_FILENAME,
    TIMEOUT_STATUS_CODES,
    SourceHealthRouter,
)


class FakeClock:
    """Deterministic controllable clock for cooldown & backoff verification."""

    def __init__(self, initial: float = 1_750_000_000.0) -> None:
        self._now = float(initial)
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> float:
        with self._lock:
            self._now += float(seconds)
            return self._now


@contextmanager
def keepalive_echo_server():
    """Local HTTP/1.1 Keep-Alive server echoing request headers & counting raw TCP accepts."""
    stats = {"accepts": 0, "requests": 0}
    stats_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_GET(self):
            with stats_lock:
                stats["requests"] += 1
            ua = self.headers.get("User-Agent", "")
            probe = self.headers.get("X-Probe-Id", "")
            payload = f'{{"ua":"{ua}","probe":"{probe}","path":"{self.path}"}}'.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(payload)

    class CountingServer(ThreadingHTTPServer):
        daemon_threads = True

        def get_request(self):
            conn, addr = super().get_request()
            with stats_lock:
                stats["accepts"] += 1
            return conn, addr

    server = CountingServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", stats
    finally:
        PSS.close_public_sessions()
        server.shutdown()
        server.server_close()
        thread.join(3)


# ---------------------------------------------------------------------------
# 1. Canonical durable.file_identity & durable.unlink_if_owned
# ---------------------------------------------------------------------------


def test_file_identity_returns_dev_ino_for_str_and_path_and_none_for_missing(tmp_path: Path, monkeypatch):
    f1 = tmp_path / "alpha.txt"
    f2 = tmp_path / "beta.txt"
    f1.write_text("alpha", encoding="utf-8")
    f2.write_text("beta", encoding="utf-8")

    st1 = os.stat(f1)
    id_path = durable.file_identity(f1)
    id_str = durable.file_identity(str(f1))
    id_f2 = durable.file_identity(f2)

    assert id_path == (int(st1.st_dev), int(st1.st_ino))
    assert id_str == id_path
    assert isinstance(id_path[0], int) and isinstance(id_path[1], int)
    assert id_f2 is not None and id_f2 != id_path

    # Hardlink shares identical (st_dev, st_ino)
    link = tmp_path / "alpha_link.txt"
    os.link(f1, link)
    assert durable.file_identity(link) == id_path

    # Missing, empty, None, or embedded NUL paths return None safely
    assert durable.file_identity(tmp_path / "does_not_exist.bin") is None
    assert durable.file_identity("") is None
    assert durable.file_identity(None) is None  # type: ignore[arg-type]
    assert durable.file_identity("bad\x00path") is None

    # Filesystem reporting st_ino == 0 returns None
    fake_stat = type("FakeStat", (), {"st_dev": 1, "st_ino": 0})()
    monkeypatch.setattr(os, "stat", lambda *_a, **_k: fake_stat)
    assert durable.file_identity(f1) is None


def test_unlink_if_owned_unlinks_matching_and_preserves_replaced_inode(tmp_path: Path):
    target = tmp_path / "export.tmp"
    target.write_bytes(b"original-owned-temp")
    owned_id = durable.file_identity(target, follow_symlinks=False)
    assert owned_id is not None

    # Simulate an external writer replacing target with a different inode
    intruder = tmp_path / "intruder.tmp"
    intruder.write_bytes(b"user-important-file")
    os.replace(intruder, target)
    new_id = durable.file_identity(target, follow_symlinks=False)
    assert new_id is not None and new_id != owned_id

    # Must NOT unlink a replaced file!
    assert durable.unlink_if_owned(target, owned_id) is False
    assert target.exists()
    assert target.read_bytes() == b"user-important-file"

    # Unlinking with the current matching identity succeeds and returns True
    assert durable.unlink_if_owned(str(target), new_id) is True
    assert not target.exists()

    # Second call on already-missing file returns False cleanly
    assert durable.unlink_if_owned(target, new_id) is False


def test_unlink_if_owned_optional_guards_and_none_fallback(tmp_path: Path):
    # require_empty=True refuses non-empty files and removes 0-byte files
    non_empty = tmp_path / "non_empty.tmp"
    non_empty.write_bytes(b"data")
    ne_id = durable.file_identity(non_empty, follow_symlinks=False)
    assert durable.unlink_if_owned(non_empty, ne_id, require_empty=True) is False
    assert non_empty.exists()

    empty_slot = tmp_path / "empty_slot.tmp"
    empty_slot.write_bytes(b"")
    es_id = durable.file_identity(empty_slot, follow_symlinks=False)
    assert durable.unlink_if_owned(empty_slot, es_id, require_empty=True) is True
    assert not empty_slot.exists()

    # forbidden_id blocks deletion even when expected_id is None
    protected = tmp_path / "protected.json"
    protected.write_text("{}", encoding="utf-8")
    prot_id = durable.file_identity(protected, follow_symlinks=False)
    assert durable.unlink_if_owned(protected, None, forbidden_id=prot_id) is False
    assert protected.exists()

    # expected_id=None fallback unlinks an unforbidden file cleanly
    plain = tmp_path / "plain.tmp"
    plain.write_text("scratch", encoding="utf-8")
    assert durable.unlink_if_owned(plain, None) is True
    assert not plain.exists()

    # Malformed expected_id or empty path returns False safely
    assert durable.unlink_if_owned(non_empty, ("bad",)) is False  # type: ignore[arg-type]
    assert durable.unlink_if_owned("", None) is False


def test_durable_existing_public_api_unchanged_and_exported(tmp_path: Path):
    assert "file_identity" in durable.__all__
    assert "unlink_if_owned" in durable.__all__
    for sym in (
        "atomic_write_text",
        "atomic_export_bytes",
        "atomic_export_text",
        "atomic_write_json",
        "fsync_replace",
        "read_json",
        "ReadResult",
        "set_aside",
        "quarantine_corrupt_sqlite",
        "WriteHealth",
        "bak_path",
        "tmp_path",
        "is_busy",
        "is_full",
        "describe",
    ):
        assert sym in durable.__all__
        assert hasattr(durable, sym)

    out = tmp_path / "state.json"
    durable.atomic_write_json(out, {"version": 115, "ok": True}, keep_bak=0)
    res = durable.read_json(out, expect=dict)
    assert res.source == "main"
    assert res.data == {"version": 115, "ok": True}


# ---------------------------------------------------------------------------
# 2. PublicSourceSession HTTP connection pooling (24 / 48) & contracts
# ---------------------------------------------------------------------------


def test_public_source_session_pool_24_48_and_tls_proxy_header_contracts():
    PSS.close_public_sessions()
    try:
        assert PSS.PUBLIC_POOL_CONNECTIONS == 24
        assert PSS.PUBLIC_POOL_MAXSIZE == 48

        s_direct = PSS.get_public_http_session("https://mirror-a.example.test/api/list?token=xyz")
        s_same = PSS.get_public_http_session("http://mirror-a.example.test/api/detail")
        s_other = PSS.get_public_http_session("https://mirror-b.example.test/api")
        s_proxy = PSS.get_public_http_session(
            "https://mirror-a.example.test/api",
            proxy="http://127.0.0.1:7890",
        )

        assert s_direct is s_same
        assert s_direct is not s_other
        assert s_direct is not s_proxy

        # Proxy / header / TLS verification contracts remain strict
        assert s_direct.trust_env is False
        assert s_direct.verify is True
        assert s_direct.proxies == {}
        assert s_direct.headers.get("Connection") == "keep-alive"
        assert s_direct.headers.get("User-Agent") == PSS.DEFAULT_PUBLIC_USER_AGENT
        assert s_proxy.verify is True
        assert s_proxy.trust_env is False
        assert s_proxy.proxies == {
            "http": "http://127.0.0.1:7890",
            "https": "http://127.0.0.1:7890",
        }

        for prefix in ("http://", "https://"):
            adapter = s_direct.get_adapter(prefix)
            assert adapter._pool_connections == 24
            assert adapter._pool_maxsize == 48
            proxy_adapter = s_proxy.get_adapter(prefix)
            assert proxy_adapter._pool_connections == 24
            assert proxy_adapter._pool_maxsize == 48

        stats = PSS.public_session_pool_stats()
        assert stats["active_host_pools"] == 3
        assert stats["pool_connections"] == 24
        assert stats["pool_maxsize"] == 48
    finally:
        PSS.close_public_sessions()
        assert PSS.public_session_pool_stats()["active_host_pools"] == 0


def test_concurrent_24_source_probes_keepalive_reuse_and_per_request_headers():
    PSS.close_public_sessions()
    with keepalive_echo_server() as (base_url, stats):
        # Warm one connection then issue 48 probes across 24 threads
        warm = PSS.pooled_public_request("GET", f"{base_url}/warm", timeout=(2.0, 4.0))
        assert warm.status_code == 200

        def probe(idx: int) -> tuple[int, dict]:
            custom_ua = f"COZONE-Probe/{idx}"
            custom_headers = {"X-Probe-Id": f"p-{idx}"}
            resp = PSS.pooled_public_request(
                "GET",
                f"{base_url}/probe/{idx}",
                user_agent=custom_ua,
                headers=custom_headers,
                timeout=(2.0, 4.0),
            )
            return resp.status_code, resp.json()

        with ThreadPoolExecutor(max_workers=24) as pool:
            results = list(pool.map(probe, range(48)))

        assert len(results) == 48
        for idx, (code, body) in enumerate(results):
            assert code == 200
            assert body["ua"] == f"COZONE-Probe/{idx}"
            assert body["probe"] == f"p-{idx}"
            assert body["path"] == f"/probe/{idx}"

        # Keep-Alive reuse kept raw TCP accepts well below total 49 HTTP requests
        assert stats["requests"] == 49
        assert stats["accepts"] < 30

        # Shared session's default User-Agent was not clobbered by per-request overrides
        shared_sess = PSS.get_public_http_session(base_url)
        assert shared_sess.headers.get("User-Agent") == PSS.DEFAULT_PUBLIC_USER_AGENT


# ---------------------------------------------------------------------------
# 3. SourceHealthRouter exponential cooldown, slow demotion, < 50ms bypass
# ---------------------------------------------------------------------------


def test_exponential_cooldown_demotion_1x_1x_2x_4x_cap_and_recovery_reset(tmp_path: Path):
    clock = FakeClock(3_000_000.0)
    telemetry_file = tmp_path / TELEMETRY_FILENAME
    router = SourceHealthRouter(telemetry_file, clock=clock, save_interval_s=0.0)

    assert DEFAULT_MAX_COOLDOWN_MULTIPLIER == 4.0
    assert router.cooldown_duration_for_trip(1) == pytest.approx(DEFAULT_COOLDOWN_SECONDS)
    assert router.cooldown_duration_for_trip(2) == pytest.approx(DEFAULT_COOLDOWN_SECONDS)
    assert router.cooldown_duration_for_trip(3) == pytest.approx(DEFAULT_COOLDOWN_SECONDS * 2.0)
    assert router.cooldown_duration_for_trip(4) == pytest.approx(DEFAULT_COOLDOWN_SECONDS * 4.0)
    assert router.cooldown_duration_for_trip(7) == pytest.approx(DEFAULT_COOLDOWN_SECONDS * 4.0)

    # Trip #1 (2 consecutive timeouts): 1x (900s)
    router.record_outcome("cinema", "mirror_exp", ok=False, latency_ms=2500.0, error=requests.exceptions.ReadTimeout("t1"))
    m1 = router.record_outcome("cinema", "mirror_exp", ok=False, latency_ms=2500.0, error=requests.exceptions.ReadTimeout("t2"))
    assert m1["state"] == "cooling"
    assert m1["trip_count"] == 1
    assert m1["consecutive_trips"] == 1
    assert m1["cooldown_multiplier"] == 1.0
    assert m1["cooldown_remaining_s"] == pytest.approx(DEFAULT_COOLDOWN_SECONDS, abs=1e-3)
    assert router.should_bypass("cinema", "mirror_exp") is True

    # Expire #1 -> half-open -> Trip #2: stays 1x (900s) for v1.1.0 half-open 2nd-trip contract
    clock.advance(DEFAULT_COOLDOWN_SECONDS)
    assert router.is_half_open("cinema", "mirror_exp")
    assert router.should_bypass("cinema", "mirror_exp") is False
    m2 = router.record_outcome("cinema", "mirror_exp", ok=False, latency_ms=100.0, status_code=404)
    assert m2["trip_count"] == 2
    assert m2["consecutive_trips"] == 2
    assert m2["cooldown_multiplier"] == 1.0
    assert m2["cooldown_remaining_s"] == pytest.approx(DEFAULT_COOLDOWN_SECONDS, abs=1e-3)

    # Expire #2 -> half-open -> Trip #3: exponential 2x (1800s)
    clock.advance(DEFAULT_COOLDOWN_SECONDS)
    assert router.is_half_open("cinema", "mirror_exp")
    m3 = router.record_outcome("cinema", "mirror_exp", ok=False, latency_ms=100.0, status_code=504)
    assert m3["trip_count"] == 3
    assert m3["consecutive_trips"] == 3
    assert m3["cooldown_multiplier"] == 2.0
    assert m3["cooldown_remaining_s"] == pytest.approx(DEFAULT_COOLDOWN_SECONDS * 2.0, abs=1e-3)

    # Still cooling after 1x (900s), becomes half-open at 2x (1800s)
    clock.advance(DEFAULT_COOLDOWN_SECONDS)
    assert router.is_cooling("cinema", "mirror_exp")
    clock.advance(DEFAULT_COOLDOWN_SECONDS)
    assert router.is_half_open("cinema", "mirror_exp")

    # Trip #4: exponential 4x (3600s cap)
    m4 = router.record_outcome("cinema", "mirror_exp", ok=False, latency_ms=100.0, status_code=403)
    assert m4["trip_count"] == 4
    assert m4["consecutive_trips"] == 4
    assert m4["cooldown_multiplier"] == 4.0
    assert m4["cooldown_remaining_s"] == pytest.approx(DEFAULT_COOLDOWN_SECONDS * 4.0, abs=1e-3)

    # Persistence roundtrip preserves full 4x cooldown without truncation!
    assert router.flush() is True
    reloaded = SourceHealthRouter(telemetry_file, clock=clock, save_interval_s=0.0)
    rm4 = reloaded.get_source_metrics("cinema", "mirror_exp")
    assert rm4 is not None
    assert rm4["consecutive_trips"] == 4
    assert rm4["cooldown_remaining_s"] == pytest.approx(DEFAULT_COOLDOWN_SECONDS * 4.0, abs=1e-3)

    # Expire #4 -> half-open -> Trip #5 stays capped at 4x (3600s)
    clock.advance(DEFAULT_COOLDOWN_SECONDS * 4.0)
    assert reloaded.is_half_open("cinema", "mirror_exp")
    m5 = reloaded.record_outcome("cinema", "mirror_exp", ok=False, latency_ms=120.0, status_code=403)
    assert m5["trip_count"] == 5
    assert m5["consecutive_trips"] == 5
    assert m5["cooldown_multiplier"] == 4.0
    assert m5["cooldown_remaining_s"] == pytest.approx(DEFAULT_COOLDOWN_SECONDS * 4.0, abs=1e-3)

    # Expire #5 -> recovery probe SUCCEEDS -> clears cooldown & resets backoff streak
    clock.advance(DEFAULT_COOLDOWN_SECONDS * 4.0)
    assert reloaded.is_half_open("cinema", "mirror_exp")
    recovered = reloaded.record_outcome("cinema", "mirror_exp", ok=True, latency_ms=95.0, status_code=200)
    assert recovered["state"] == "healthy"
    assert recovered["cooldown_until"] == 0.0
    assert recovered["consecutive_trips"] == 0
    assert recovered["trip_count"] == 5  # Historical count retained

    # A fresh future failure restarts backoff from 1x
    re_tripped = reloaded.record_outcome("cinema", "mirror_exp", ok=False, latency_ms=30.0, connection_refused=True)
    assert re_tripped["consecutive_trips"] == 1
    assert re_tripped["cooldown_multiplier"] == 1.0
    assert re_tripped["cooldown_remaining_s"] == pytest.approx(DEFAULT_COOLDOWN_SECONDS, abs=1e-3)


@pytest.mark.parametrize("timeout_status", sorted(TIMEOUT_STATUS_CODES))
def test_timeout_http_status_codes_trip_cooldown_and_slow_source_demotion(tmp_path: Path, timeout_status: int):
    clock = FakeClock()
    router = SourceHealthRouter(tmp_path / TELEMETRY_FILENAME, clock=clock, persist=False)

    # Two consecutive gateway/request timeout statuses trip cooldown
    router.record_outcome("cinema", "timeout_src", ok=False, latency_ms=3200.0, status_code=timeout_status)
    assert not router.is_cooling("cinema", "timeout_src")
    router.record_outcome("cinema", "timeout_src", ok=False, latency_ms=3200.0, status_code=timeout_status)
    assert router.is_cooling("cinema", "timeout_src")
    assert router.score_source("cinema", "timeout_src") == math.inf

    # Slow healthy source (>= DEFAULT_SLOW_LATENCY_MS) stays healthy but is strongly demoted
    fast = router.record_outcome("cinema", "fast_mirror", ok=True, latency_ms=110.0, status_code=200)
    slow = router.record_outcome("cinema", "slow_mirror", ok=True, latency_ms=DEFAULT_SLOW_LATENCY_MS + 650.0, status_code=200)
    assert fast["slow"] is False
    assert slow["state"] == "healthy"
    assert slow["slow"] is True
    assert router.get_ewma_ms("cinema", "fast_mirror") == pytest.approx(110.0, abs=0.5)
    assert router.get_ewma_ms("cinema", "never_seen") == 0.0
    assert router.score_source("cinema", "fast_mirror") < router.score_source("cinema", "unseen_mirror")
    assert router.score_source("cinema", "unseen_mirror") < router.score_source("cinema", "slow_mirror")

    w1, w2 = router.split_waves("cinema", ["timeout_src", "slow_mirror", "unseen_mirror", "fast_mirror"], fast_k=2)
    assert w1 == ["fast_mirror", "unseen_mirror"]
    assert w2 == ["slow_mirror"]


def test_fast_path_bypass_under_50ms_and_half_open_recovery_probe(tmp_path: Path):
    clock = FakeClock(4_000_000.0)
    router = SourceHealthRouter(tmp_path / TELEMETRY_FILENAME, clock=clock, persist=False)

    fast_ids = [f"fast_{i:02d}" for i in range(30)]
    slow_ids = [f"slow_{i:02d}" for i in range(30)]
    dead_ids = [f"dead_{i:02d}" for i in range(60)]
    all_ids = dead_ids + slow_ids + fast_ids

    for i, sid in enumerate(fast_ids):
        router.record_outcome("cinema", sid, ok=True, latency_ms=60.0 + i * 5.0, status_code=200)
    for i, sid in enumerate(slow_ids):
        router.record_outcome("cinema", sid, ok=True, latency_ms=2000.0 + i * 30.0, status_code=200)
    for sid in dead_ids:
        router.record_outcome("cinema", sid, ok=False, latency_ms=3000.0, error=requests.exceptions.ConnectTimeout("timeout"))
        router.record_outcome("cinema", sid, ok=False, latency_ms=3000.0, error=requests.exceptions.ConnectTimeout("timeout"))

    # Subsequent searches bypass all 60 failed/timed-out mirrors in well under 50ms
    t0 = time.perf_counter()
    for _ in range(20):
        w1, w2 = router.split_waves("cinema", all_ids, fast_k=6)
        active, bypassed = router.filter_active_sources("cinema", all_ids)
        ranked = router.rank_sources("cinema", all_ids, include_cooling=False)
        bypass_hits = sum(1 for sid in dead_ids if router.should_bypass("cinema", sid))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 50.0, f"20 full 120-source fast-path routing passes took {elapsed_ms:.2f}ms (budget < 50ms)"
    assert w1 == fast_ids[:6]
    assert set(dead_ids).isdisjoint(set(w1) | set(w2))
    assert set(bypassed) == set(dead_ids)
    assert bypass_hits == len(dead_ids)
    assert active == ranked
    assert active[:30] == fast_ids
    assert active[30:] == slow_ids

    # After cooldown expires, failed mirrors become half-open and eligible for recovery probe
    clock.advance(DEFAULT_COOLDOWN_SECONDS)
    w1_after, w2_after = router.split_waves("cinema", all_ids, fast_k=6)
    assert w1_after == fast_ids[:6]
    assert set(dead_ids).issubset(set(w2_after))
    assert all(not router.should_bypass("cinema", sid) for sid in dead_ids)
    assert all(router.is_half_open("cinema", sid) for sid in dead_ids)
