"""Unit, persistence, privacy, Keep-Alive pooling, and 24-thread stress tests for S01."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time

import pytest
import requests

from cozone.core import durable
from cozone.core import media_transport as T
from cozone.core import public_source_session as PSS
from cozone.core.source_health_router import (
    CLOCK_EPSILON,
    DEFAULT_COOLDOWN_SECONDS,
    TELEMETRY_FILENAME,
    WORKSPACE_NAMESPACES,
    SourceHealthRouter,
    is_empty_shell_payload,
    reset_shared_source_router,
    shared_source_router,
)


class FakeClock:
    """Deterministic controllable clock for circuit-breaker and EWMA tests."""

    def __init__(self, initial: float = 1_700_000_000.0) -> None:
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
def keepalive_local_server(route_fn):
    """Run an HTTP/1.1 Keep-Alive server on 127.0.0.1 counting raw TCP socket accepts."""
    stats = {"accepts": 0, "requests": 0}
    stats_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_GET(self):
            with stats_lock:
                stats["requests"] += 1
            status, body, content_type = route_fn(self.path)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(body)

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


def test_ewma_convergence_and_success_rate_tracking(tmp_path: Path):
    clock = FakeClock()
    router = SourceHealthRouter(
        tmp_path / TELEMETRY_FILENAME,
        clock=clock,
        ewma_alpha=0.35,
    )

    first = router.record_outcome("cinema", "vod_fast", ok=True, latency_ms=600.0, status_code=200)
    assert first["ewma_ms"] == pytest.approx(600.0, abs=0.1)
    assert first["success_rate"] == 1.0
    assert first["state"] == "healthy"

    prev_ewma = first["ewma_ms"]
    for _ in range(18):
        snap = router.record_outcome("cinema", "vod_fast", ok=True, latency_ms=80.0, status_code=200)
        assert snap["ewma_ms"] < prev_ewma
        prev_ewma = snap["ewma_ms"]

    assert prev_ewma == pytest.approx(80.0, abs=1.5)

    # A single transient 503 degrades EWMA without overreacting or tripping 15-min cooldown.
    after_503 = router.record_outcome("cinema", "vod_fast", ok=False, latency_ms=400.0, status_code=503)
    assert after_503["ewma_ms"] > prev_ewma
    assert after_503["last_status"] == 503
    assert after_503["ok_count"] == 19
    assert after_503["total_count"] == 20
    assert after_503["success_rate"] == pytest.approx(19 / 20, abs=1e-4)
    assert not router.is_cooling("cinema", "vod_fast")


def test_cross_workspace_namespace_isolation_and_shared_singleton(tmp_path: Path, monkeypatch):
    assert set(WORKSPACE_NAMESPACES) == {
        "cinema",
        "ebook",
        "music",
        "netdisk",
        "live",
        "vhub",
        "comic",
    }
    clock = FakeClock()
    router = SourceHealthRouter(tmp_path / TELEMETRY_FILENAME, clock=clock)

    # Trip 'shared_id' in cinema; all other 6 namespaces must stay unaffected.
    router.record_outcome("cinema", "shared_id", ok=False, latency_ms=100.0, status_code=403)
    router.record_outcome("cinema", "shared_id", ok=False, latency_ms=100.0, status_code=403)
    assert router.is_cooling("cinema", "shared_id")

    for ns in WORKSPACE_NAMESPACES:
        if ns == "cinema":
            continue
        assert not router.is_cooling(ns, "shared_id")
        w1, w2 = router.split_waves(ns, ["shared_id"], fast_k=3)
        assert w1 == ["shared_id"] and w2 == []

    # Verify shared_source_router() binds cleanly to app_dir().
    sandbox_appdata = tmp_path / "appdata_singleton"
    sandbox_appdata.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(sandbox_appdata))
    reset_shared_source_router()
    try:
        r1 = shared_source_router()
        r2 = shared_source_router()
        assert r1 is r2
        assert r1.telemetry_path.name == TELEMETRY_FILENAME
        assert sandbox_appdata in r1.telemetry_path.parents
    finally:
        reset_shared_source_router()


def test_split_waves_fast_lane_and_gentle_unexplored_priority(tmp_path: Path):
    clock = FakeClock()
    router = SourceHealthRouter(tmp_path / TELEMETRY_FILENAME, clock=clock)

    for idx, ms in enumerate((60.0, 90.0, 120.0, 150.0, 180.0, 210.0), start=1):
        router.record_outcome("ebook", f"fast_{idx}", ok=True, latency_ms=ms, status_code=200)
    router.record_outcome("ebook", "sluggish_1", ok=True, latency_ms=2200.0, status_code=200)

    original_config = [
        "sluggish_1",
        "fast_6",
        "fast_5",
        "new_explore_1",
        "fast_4",
        "fast_3",
        "new_explore_2",
        "new_explore_3",
        "fast_2",
        "fast_1",
    ]
    frozen_copy = list(original_config)

    wave1, wave2 = router.split_waves(original_config, namespace="ebook", fast_k=6)
    # Input list is never mutated.
    assert original_config == frozen_copy
    assert len(wave1) == 6
    assert set(wave1).isdisjoint(set(wave2))
    assert set(wave1) | set(wave2) == set(original_config)

    # Top proven fastest lead Wave-1, and gentle exploration reserves slots for unseen sources.
    assert "fast_1" in wave1 and "fast_2" in wave1 and "fast_3" in wave1 and "fast_4" in wave1
    assert any(src.startswith("new_explore_") for src in wave1)
    assert "sluggish_1" in wave2


@pytest.mark.parametrize("bad_status", [403, 404, 410])
def test_hard_failure_403_404_410_trips_after_two_consecutive_failures(tmp_path: Path, bad_status: int):
    clock = FakeClock()
    router = SourceHealthRouter(tmp_path / TELEMETRY_FILENAME, clock=clock)
    router.record_outcome("cinema", "healthy_peer", ok=True, latency_ms=110.0, status_code=200)

    m1 = router.record_outcome("cinema", "broken_vod", ok=False, latency_ms=95.0, status_code=bad_status)
    assert m1["consecutive_hard_failures"] == 1
    assert m1["state"] == "degraded"
    assert not router.is_cooling("cinema", "broken_vod")

    m2 = router.record_outcome("cinema", "broken_vod", ok=False, latency_ms=95.0, status_code=bad_status)
    assert m2["consecutive_hard_failures"] == 2
    assert m2["state"] == "cooling"
    assert m2["cooldown_remaining_s"] == pytest.approx(DEFAULT_COOLDOWN_SECONDS, abs=1e-3)
    assert router.is_cooling("cinema", "broken_vod")

    # Cooling source is skipped in wave routing without modifying source_ids.
    source_ids = ["broken_vod", "healthy_peer"]
    w1, w2 = router.split_waves("cinema", source_ids, fast_k=4)
    assert w1 == ["healthy_peer"] and w2 == []
    assert source_ids == ["broken_vod", "healthy_peer"]


def test_connection_error_and_read_timeout_trip_and_explicit_refused_immediate_trip(tmp_path: Path):
    clock = FakeClock()
    router = SourceHealthRouter(tmp_path / TELEMETRY_FILENAME, clock=clock)

    # ReadTimeout + ConnectionError: 2 consecutive hard transport errors trip 15-min cooldown.
    router.record_outcome(
        "netdisk",
        "flaky_timeout",
        ok=False,
        latency_ms=2200.0,
        error=requests.exceptions.ReadTimeout("read timed out"),
    )
    assert not router.is_cooling("netdisk", "flaky_timeout")

    router.record_outcome(
        "netdisk",
        "flaky_timeout",
        ok=False,
        latency_ms=2200.0,
        error=requests.exceptions.ConnectionError("connection reset by peer"),
    )
    assert router.is_cooling("netdisk", "flaky_timeout")

    # Explicit ConnectionRefusedError trips IMMEDIATELY on the very first attempt.
    refused_exc = ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
    wrapped_refused = requests.exceptions.ConnectionError(refused_exc)
    snap = router.record_outcome(
        "netdisk",
        "dead_port_src",
        ok=False,
        latency_ms=15.0,
        error=wrapped_refused,
    )
    assert snap["state"] == "cooling"
    assert snap["trip_count"] == 1
    assert router.is_cooling("netdisk", "dead_port_src")


def test_half_open_clock_epsilon_boundary_and_probe_recovery(tmp_path: Path):
    clock = FakeClock(1_000_000.0)
    router = SourceHealthRouter(tmp_path / TELEMETRY_FILENAME, clock=clock)

    router.record_outcome("live", "iptv_node", ok=False, latency_ms=40.0, connection_refused=True)
    assert router.is_cooling("live", "iptv_node")

    # 1 ms before 15-minute expiry -> still cooling (outside 1e-6 epsilon).
    clock.advance(DEFAULT_COOLDOWN_SECONDS - 1e-3)
    assert router.is_cooling("live", "iptv_node")
    assert not router.is_half_open("live", "iptv_node")
    assert router.split_waves("live", ["iptv_node", "backup_new"], fast_k=2) == (["backup_new"], [])

    # Advance to within 5e-7 s of cooldown_until (inside 1e-6 CLOCK_EPSILON tolerance!).
    clock.advance(1e-3 - 5e-7)
    assert CLOCK_EPSILON == 1e-6
    assert not router.is_cooling("live", "iptv_node")
    assert router.is_half_open("live", "iptv_node")
    assert router.circuit_state("live", "iptv_node") == "half_open"

    # Half-open source is eligible again in wave splitting.
    w1, w2 = router.split_waves("live", ["iptv_node", "backup_new"], fast_k=1)
    assert w1 == ["backup_new"] and w2 == ["iptv_node"]

    # Successful half-open probe closes circuit completely.
    rec = router.record_outcome("live", "iptv_node", ok=True, latency_ms=95.0, status_code=200)
    assert rec["state"] == "healthy"
    assert rec["cooldown_until"] == 0.0
    assert rec["consecutive_hard_failures"] == 0


def test_half_open_failed_probe_immediately_reopens_cooldown(tmp_path: Path):
    clock = FakeClock(2_000_000.0)
    router = SourceHealthRouter(tmp_path / TELEMETRY_FILENAME, clock=clock)

    router.record_outcome("vhub", "mirror_1", ok=False, latency_ms=80.0, status_code=404)
    router.record_outcome("vhub", "mirror_1", ok=False, latency_ms=80.0, status_code=404)
    assert router.is_cooling("vhub", "mirror_1")

    clock.advance(DEFAULT_COOLDOWN_SECONDS)
    assert router.is_half_open("vhub", "mirror_1")

    # A single hard failure while half-open immediately re-trips another 15-min cooldown.
    again = router.record_outcome("vhub", "mirror_1", ok=False, latency_ms=70.0, status_code=404)
    assert again["state"] == "cooling"
    assert again["trip_count"] == 2
    assert again["cooldown_remaining_s"] == pytest.approx(DEFAULT_COOLDOWN_SECONDS, abs=1e-3)


def test_http_200_empty_24b_shell_soft_demotion_without_circuit_trip(tmp_path: Path):
    assert is_empty_shell_payload(b"")
    assert is_empty_shell_payload(b"{}")
    assert is_empty_shell_payload(b'{"code":0,"data":null}')  # 22 bytes <= 24B
    assert is_empty_shell_payload(b'{"code":200,"result":[]}')  # 24 bytes == 24B
    assert not is_empty_shell_payload(b'{"code":200,"list":[{"id":1,"name":"valid"}]}')

    clock = FakeClock()
    router = SourceHealthRouter(tmp_path / TELEMETRY_FILENAME, clock=clock)
    router.record_outcome("comic", "real_manga", ok=True, latency_ms=260.0, status_code=200)

    # Even 5 consecutive HTTP 200 24B empty-shell responses never hard-trip cooldown,
    # but demote the source behind both healthy and unexplored sources.
    for _ in range(5):
        snap = router.record_outcome(
            "comic",
            "shell_24b_src",
            ok=True,
            latency_ms=45.0,
            status_code=200,
            empty_payload=True,
        )
    assert snap["state"] == "degraded"
    assert snap["empty_payload_count"] == 5
    assert snap["soft_fail_count"] == 5
    assert snap["ok_count"] == 0
    assert snap["success_rate"] == 0.0
    assert not router.is_cooling("comic", "shell_24b_src")

    w1, w2 = router.split_waves("comic", ["shell_24b_src", "unseen_src", "real_manga"], fast_k=2)
    assert w1 == ["real_manga", "unseen_src"]
    assert w2 == ["shell_24b_src"]


def test_all_sources_tripped_fallback_releases_optimal_candidate(tmp_path: Path):
    clock = FakeClock()
    router = SourceHealthRouter(tmp_path / TELEMETRY_FILENAME, clock=clock)

    # Source A had strong historical performance before a transient 2x timeout trip.
    for _ in range(6):
        router.record_outcome("cinema", "best_historical", ok=True, latency_ms=85.0, status_code=200)
    router.record_outcome("cinema", "best_historical", ok=False, latency_ms=1500.0, status_code=0)
    router.record_outcome("cinema", "best_historical", ok=False, latency_ms=1500.0, status_code=0)

    # Source B never succeeded and failed repeatedly at high latency.
    for _ in range(4):
        router.record_outcome("cinema", "worst_dead", ok=False, latency_ms=4000.0, status_code=403)

    assert router.is_cooling("cinema", "best_historical")
    assert router.is_cooling("cinema", "worst_dead")

    w1, w2 = router.split_waves(
        ["worst_dead", "best_historical"],
        namespace="cinema",
        fast_k=6,
        include_cooling_if_all_tripped=True,
    )
    assert w1 == ["best_historical"]
    assert w2 == []

    w1_strict, w2_strict = router.split_waves(
        ["worst_dead", "best_historical"],
        namespace="cinema",
        fast_k=6,
        include_cooling_if_all_tripped=False,
    )
    assert w1_strict == [] and w2_strict == []


def test_reset_circuit_scoped_and_global(tmp_path: Path):
    clock = FakeClock()
    router = SourceHealthRouter(tmp_path / TELEMETRY_FILENAME, clock=clock)

    for ns, sid in (("cinema", "c1"), ("cinema", "c2"), ("ebook", "e1"), ("music", "m1")):
        router.record_outcome(ns, sid, ok=False, latency_ms=50.0, connection_refused=True)
        assert router.is_cooling(ns, sid)

    # Scoped single-source reset
    assert router.reset_circuit("cinema", "c1") == 1
    assert not router.is_cooling("cinema", "c1")
    assert router.is_cooling("cinema", "c2")

    # Scoped namespace reset
    assert router.reset_circuit("cinema") == 1
    assert not router.is_cooling("cinema", "c2")
    assert router.is_cooling("ebook", "e1")

    # Global reset across remaining namespaces
    assert router.reset_circuit() == 2
    assert not router.is_cooling("ebook", "e1")
    assert not router.is_cooling("music", "m1")


def test_atomic_persistence_roundtrip_and_corrupt_json_self_healing(tmp_path: Path):
    telemetry_file = tmp_path / TELEMETRY_FILENAME
    clock = FakeClock(5_000_000.0)

    r1 = SourceHealthRouter(telemetry_file, clock=clock, save_interval_s=0.0)
    r1.record_outcome("cinema", "vod_alpha", ok=True, latency_ms=130.0, status_code=200)
    r1.record_outcome("netdisk", "nd_beta", ok=False, latency_ms=50.0, connection_refused=True)
    assert r1.flush() is True
    assert telemetry_file.is_file()

    # Reload into a brand-new router instance sharing the clock.
    r2 = SourceHealthRouter(telemetry_file, clock=clock)
    m_alpha = r2.get_source_metrics("cinema", "vod_alpha")
    assert m_alpha is not None and m_alpha["ewma_ms"] == pytest.approx(130.0, abs=0.5)
    assert r2.is_cooling("netdisk", "nd_beta")

    # Case A: Truncated / corrupt JSON without .bak -> quarantined to .bad and self-healed.
    durable.bak_path(telemetry_file).unlink(missing_ok=True)
    telemetry_file.write_bytes(b'{"version": 1, "namespaces": {"cinema": broken_garbage\x00\x00')

    r3 = SourceHealthRouter(telemetry_file, clock=clock)
    assert r3.snapshot_summary()["total_sources"] == 0
    bad_files = list(tmp_path.glob(f"{TELEMETRY_FILENAME}.bad*"))
    assert len(bad_files) >= 1
    healed_payload = json.loads(telemetry_file.read_text(encoding="utf-8"))
    assert healed_payload["namespaces"] == {}

    # Case B: Wrong root JSON type (list instead of dict) -> self-healed cleanly without raising.
    telemetry_file.write_text("[1, 2, 3]", encoding="utf-8")
    r4 = SourceHealthRouter(telemetry_file, clock=clock)
    assert r4.snapshot_summary()["total_sources"] == 0
    assert isinstance(json.loads(telemetry_file.read_text(encoding="utf-8")), dict)


def test_persistence_write_failure_is_silently_tolerated(tmp_path: Path, monkeypatch):
    telemetry_file = tmp_path / TELEMETRY_FILENAME
    router = SourceHealthRouter(telemetry_file, save_interval_s=0.0)

    def broken_write(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "simulated read-only disk")

    monkeypatch.setattr(durable, "atomic_write_json", broken_write)

    # Business operations must never crash even if every disk write raises OSError.
    snap = router.record_outcome("cinema", "vod_ok", ok=True, latency_ms=120.0, status_code=200)
    assert snap["state"] == "healthy"
    router.record_outcome("cinema", "vod_bad", ok=False, latency_ms=50.0, connection_refused=True)
    assert router.flush() is False
    w1, w2 = router.split_waves("cinema", ["vod_bad", "vod_ok"], fast_k=2)
    assert w1 == ["vod_ok"] and w2 == []
    assert router.reset_circuit("cinema", "vod_bad") == 1


def test_privacy_redaction_never_persists_private_urls_or_tokens(tmp_path: Path):
    telemetry_file = tmp_path / TELEMETRY_FILENAME
    router = SourceHealthRouter(telemetry_file, save_interval_s=0.0)

    secret_url_fast = (
        "https://vip_owner:super_secret_pw@private-iptv.internal:8443/live/playlist.m3u8"
        "?token=sk-live-token-998877&api_key=MY_PRIVATE_KEY"
    )
    secret_url_dead = "https://another-private.internal/vod?auth=BEARER_TOP_SECRET_123"

    router.record_outcome("live", secret_url_fast, ok=True, latency_ms=95.0, status_code=200)
    router.record_outcome("live", secret_url_dead, ok=False, latency_ms=40.0, connection_refused=True)
    assert router.flush() is True

    # Caller's original identifiers still route accurately in memory.
    w1, w2 = router.split_waves("live", [secret_url_dead, secret_url_fast], fast_k=2)
    assert w1 == [secret_url_fast] and w2 == []

    # Neither snapshot_summary nor on-disk JSON may contain any URL, host, user, or token substring.
    raw_disk = telemetry_file.read_text(encoding="utf-8")
    summary_dump = json.dumps(router.snapshot_summary(), ensure_ascii=False)
    forbidden_fragments = (
        "https://",
        "vip_owner",
        "super_secret_pw",
        "private-iptv.internal",
        "playlist.m3u8",
        "sk-live-token-998877",
        "MY_PRIVATE_KEY",
        "another-private.internal",
        "BEARER_TOP_SECRET_123",
    )
    for fragment in forbidden_fragments:
        assert fragment not in raw_disk
        assert fragment not in summary_dump


def test_concurrent_24_threads_read_write_split_reset_no_deadlock(tmp_path: Path):
    telemetry_file = tmp_path / TELEMETRY_FILENAME
    clock = FakeClock()
    router = SourceHealthRouter(telemetry_file, clock=clock, save_interval_s=0.05)
    barrier = threading.Barrier(24)
    errors: list[BaseException] = []
    err_lock = threading.Lock()
    source_pool = [f"src_{i:02d}" for i in range(18)]

    def worker(tid: int) -> None:
        try:
            barrier.wait(timeout=10.0)
            ns = WORKSPACE_NAMESPACES[tid % len(WORKSPACE_NAMESPACES)]
            for step in range(80):
                sid = source_pool[(tid + step) % len(source_pool)]
                mode = (tid + step) % 6
                if mode in (0, 1, 2):
                    router.record_outcome(ns, sid, ok=True, latency_ms=60.0 + (step % 200), status_code=200)
                elif mode == 3:
                    router.record_outcome(
                        ns, sid, ok=True, latency_ms=40.0, status_code=200, empty_payload=True
                    )
                elif mode == 4:
                    router.record_outcome(ns, sid, ok=False, latency_ms=500.0, status_code=403)
                else:
                    w1, w2 = router.split_waves(ns, source_pool, fast_k=6)
                    assert len(w1) <= 6
                    assert set(w1).isdisjoint(set(w2))
                if step % 25 == 0:
                    snap = router.snapshot_summary(ns)
                    assert snap["total_sources"] >= 0
                if step == 50 and tid % 8 == 0:
                    clock.advance(5.0)
                    router.reset_circuit(ns, sid)
        except BaseException as exc:  # pragma: no cover - failure collector
            with err_lock:
                errors.append(exc)

    with ThreadPoolExecutor(max_workers=24) as pool:
        futures = [pool.submit(worker, idx) for idx in range(24)]
        for fut in futures:
            fut.result(timeout=20.0)

    assert errors == []
    assert router.flush() is True
    summary = router.snapshot_summary()
    assert summary["total_sources"] > 0
    persisted = json.loads(telemetry_file.read_text(encoding="utf-8"))
    assert set(persisted["namespaces"]).issubset(set(WORKSPACE_NAMESPACES))


def test_public_source_session_keepalive_adapter_24_and_host_isolation():
    PSS.close_public_sessions()
    try:
        s_a1 = PSS.get_public_http_session("https://vod-a.example.test/api.php/provide/vod/?ac=list&token=abc")
        s_a2 = PSS.get_public_http_session("http://vod-a.example.test/api.php/provide/vod/?wd=test")
        s_b = PSS.get_public_http_session("https://vod-b.example.test/v1/catalog")
        s_a_proxied = PSS.get_public_http_session(
            "https://vod-a.example.test/api",
            proxy="http://127.0.0.1:7890",
        )

        assert s_a1 is s_a2
        assert s_a1 is not s_b
        assert s_a1 is not s_a_proxied
        assert s_a1.trust_env is False
        assert s_a1.headers.get("Connection") == "keep-alive"

        for prefix in ("https://", "http://"):
            adapter = s_a1.get_adapter(prefix)
            assert adapter._pool_connections == 24
            assert adapter._pool_maxsize == 48

        stats = PSS.public_session_pool_stats()
        assert stats["active_host_pools"] == 3
        assert stats["pool_connections"] == 24
        assert stats["pool_maxsize"] == 48
    finally:
        closed = PSS.close_public_sessions()
        assert closed >= 0
        assert PSS.public_session_pool_stats()["active_host_pools"] == 0


def test_public_source_session_real_tcp_keepalive_reuse_and_close_drain():
    def route(_path: str):
        return 200, b'{"code":200,"items":[{"id":1,"title":"ok"}]}', "application/json"

    PSS.close_public_sessions()
    with keepalive_local_server(route) as (base_url, stats):
        for i in range(6):
            resp = PSS.pooled_public_request("GET", f"{base_url}/catalog?page={i}", timeout=(2.0, 4.0))
            assert resp.status_code == 200

        # All 6 sequential HTTP/1.1 requests reused a single TCP Keep-Alive socket!
        assert stats["requests"] == 6
        assert stats["accepts"] == 1

        # Concurrent 24-thread drain & re-acquire must never deadlock or fail.
        barrier = threading.Barrier(24)

        def drain_or_acquire(tid: int) -> None:
            barrier.wait(timeout=5.0)
            if tid % 4 == 0:
                PSS.close_public_sessions()
            else:
                sess = PSS.get_public_http_session(base_url)
                assert sess is not None

        with ThreadPoolExecutor(max_workers=24) as pool:
            for fut in [pool.submit(drain_or_acquire, idx) for idx in range(24)]:
                fut.result(timeout=10.0)

        PSS.close_public_sessions()
        assert PSS.public_session_pool_stats()["active_host_pools"] == 0

        # Next request after drain cleanly opens a fresh TCP connection.
        resp2 = PSS.pooled_public_request("GET", f"{base_url}/catalog?page=99", timeout=(2.0, 4.0))
        assert resp2.status_code == 200
        assert stats["accepts"] == 2


def test_pooled_public_request_and_timing_hook_integrate_with_router(tmp_path: Path):
    def route(path: str):
        if path.startswith("/ok"):
            return 200, b'{"code":0,"list":[{"vod_id":101,"vod_name":"Sample Title"}]}', "application/json"
        if path.startswith("/shell24"):
            return 200, b'{"code":0,"data":null}', "application/json"  # 22B empty shell
        return 403, b"Forbidden", "text/plain"

    router = SourceHealthRouter(tmp_path / TELEMETRY_FILENAME, save_interval_s=0.0)
    with keepalive_local_server(route) as (base_url, _stats):
        r_ok = PSS.pooled_public_request(
            "GET",
            f"{base_url}/ok",
            namespace="cinema",
            source_id="src_good",
            router=router,
        )
        assert r_ok.status_code == 200

        r_shell = PSS.pooled_public_request(
            "GET",
            f"{base_url}/shell24",
            namespace="cinema",
            source_id="src_shell",
            router=router,
        )
        assert r_shell.status_code == 200

        for _ in range(2):
            r_403 = PSS.pooled_public_request(
                "GET",
                f"{base_url}/denied",
                namespace="cinema",
                source_id="src_403",
                router=router,
            )
            assert r_403.status_code == 403

    assert router.circuit_state("cinema", "src_good") == "healthy"
    assert router.circuit_state("cinema", "src_shell") == "degraded"
    assert router.get_source_metrics("cinema", "src_shell")["empty_payload_count"] == 1
    assert router.is_cooling("cinema", "src_403")

    w1, w2 = router.split_waves("cinema", ["src_403", "src_shell", "src_good"], fast_k=1)
    assert w1 == ["src_good"]
    assert w2 == ["src_shell"]


def test_bili_and_netease_guest_session_backward_compat_and_optional_router(tmp_path: Path, monkeypatch):
    router = SourceHealthRouter(tmp_path / TELEMETRY_FILENAME, save_interval_s=0.0)

    def fake_run_owned(request, **_kwargs):
        policy = request["public_session"]
        if policy["policy"] == "netease_public":
            body = b'{"code":200,"result":{"songs":[{"id":1,"name":"Track"}]}}'
            return {
                "operation": "metadata",
                "url": request["url"],
                "body": base64.b64encode(body).decode("ascii"),
                "content_type": "application/json",
                "status": 200,
                "headers": {},
                "body_truncated": False,
                "total_bytes": len(body),
                "public_session_state": [],
            }
        raise T.MediaTransportError("媒体返回HTTP 403")

    monkeypatch.setattr(T, "_run_owned", fake_run_owned)

    ne_session = PSS.NetEasePublicSession(router=router)
    resp = ne_session.fetch("search", {"s": "piano", "limit": 3})
    assert resp.status == 200
    ne_metrics = router.get_source_metrics("music", "netease_public")
    assert ne_metrics is not None and ne_metrics["ok_count"] == 1 and ne_metrics["state"] == "healthy"

    bili_session = PSS.BiliGuestSession(router=router)
    for _ in range(2):
        with pytest.raises(PSS.PublicSourceSessionError, match="403"):
            bili_session.fetch("search", {"keyword": "piano"})
    assert router.is_cooling("music", "bilibili")
    assert router.get_source_metrics("music", "bilibili")["last_status"] == 403
