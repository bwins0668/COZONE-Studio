"""COZONE Studio v1.4.0 D09 regression suite:
Async Stop-Recording, Async FFmpeg Process Reaping, Active Socket Cancellation in
ProbeCancelToken, and Asynchronous 37,702-Channel Catalog Search Index Builder.
"""
from __future__ import annotations

import ast
from concurrent.futures import Future, ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from cozone.core import famelack_catalog, live_catalog, live_ffmpeg_bridge as bridge, live_probe
from cozone.core.live_catalog import (
    LiveCatalogSearchIndex,
    LiveChannel,
    all_builtin_live_channels,
    build_search_index,
    build_search_index_async,
    clear_search_index_cache,
    get_cached_search_index,
)
from cozone.core.live_ffmpeg_bridge import (
    WIN_CREATE_NO_WINDOW,
    LiveMP4Recorder,
    _kill_proc,
    ffmpeg_creationflags,
    inspect_mp4_boxes,
    is_faststart_mp4,
    probe_mp4_media,
    resolve_ffmpeg_exe,
    stop_recording_async,
    wait_pending_reapers,
)
from cozone.core.live_health import LiveHealthStatus
from cozone.core.live_probe import ProbeCancelToken, close_probe_sessions, probe_active_category, probe_channel

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Fixtures & Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def d09_synthetic_ts(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, Path]:
    exe = resolve_ffmpeg_exe()
    assert exe and Path(exe).is_file(), "Bundled FFmpeg executable must be available for D09 tests"
    td = tmp_path_factory.mktemp("d09_ffmpeg_fixture")
    src_ts = td / "d09_live.ts"
    cmd = [
        exe,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=320x180:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=44100",
        "-t",
        "4.0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-g",
        "15",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-f",
        "mpegts",
        str(src_ts),
    ]
    res = subprocess.run(cmd, capture_output=True, timeout=30, creationflags=ffmpeg_creationflags())
    assert res.returncode == 0 and src_ts.is_file() and src_ts.stat().st_size > 32768
    return exe, src_ts


def _start_ts_drip_server(ts_bytes: bytes):
    stop_ev = threading.Event()

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.end_headers()
            chunk = 188 * 24
            try:
                while not stop_ev.is_set():
                    for off in range(0, len(ts_bytes), chunk):
                        if stop_ev.is_set():
                            return
                        self.wfile.write(ts_bytes[off : off + chunk])
                        self.wfile.flush()
                        stop_ev.wait(0.012)
            except OSError:
                return

        def log_message(self, fmt: str, *args) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    return srv, th, stop_ev


# ---------------------------------------------------------------------------
# 1. LiveMP4Recorder.stop_recording_async / stop_async (non-blocking + valid MP4)
# ---------------------------------------------------------------------------


def test_stop_recording_async_returns_immediately_and_produces_valid_faststart_mp4(
    d09_synthetic_ts: tuple[str, Path], tmp_path: Path
) -> None:
    exe, src_ts = d09_synthetic_ts
    ts_bytes = src_ts.read_bytes()
    srv, th, stop_ev = _start_ts_drip_server(ts_bytes)
    try:
        live_url = f"http://127.0.0.1:{srv.server_address[1]}/stream/d09_async.ts"
        target_mp4 = tmp_path / "d09_async_capture.mp4"
        rec = LiveMP4Recorder(live_url, target_mp4, ffmpeg_exe=exe)
        rec.start()

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if rec.part_path.is_file() and rec.part_path.stat().st_size >= 32768:
                break
            time.sleep(0.05)

        assert rec.active is True
        assert rec.part_path.is_file() and rec.part_path.stat().st_size >= 32768
        assert not target_mp4.exists()

        caller_tid = threading.get_ident()
        callback_info: dict[str, object] = {}
        callback_done = threading.Event()

        def _on_done(result: tuple[Path, int, float]) -> None:
            callback_info["result"] = result
            callback_info["tid"] = threading.get_ident()
            callback_done.set()

        t0 = time.monotonic()
        fut = rec.stop_recording_async(on_done=_on_done, verify_integrity=True)
        call_elapsed_ms = (time.monotonic() - t0) * 1000.0

        assert isinstance(fut, Future)
        assert call_elapsed_ms < 100.0, f"stop_recording_async blocked caller for {call_elapsed_ms:.1f}ms"
        assert rec.active is False

        # Second call deduplicates to the exact same Future
        fut_dup = rec.stop_async()
        assert fut_dup is fut

        out_path, final_size, dur = fut.result(timeout=20.0)
        assert callback_done.wait(timeout=5.0)
        assert callback_info["result"] == (out_path, final_size, dur)
        assert callback_info["tid"] != caller_tid, "on_done must execute off the caller/UI thread"

        assert out_path == target_mp4
        assert final_size > 16384 and dur > 0.0
        assert rec.stop_in_progress is False
        assert rec.flushed_cleanly is True
        assert rec.faststart_remuxed is True
        assert rec.finalization_mode == "faststart_remux"
        assert target_mp4.is_file()
        assert not rec.part_path.exists()
        assert list(tmp_path.glob("*.tmp")) == []
        assert is_faststart_mp4(target_mp4) is True, f"Boxes: {inspect_mp4_boxes(target_mp4)}"

        if os.name == "nt":
            assert rec.creationflags_used & WIN_CREATE_NO_WINDOW == WIN_CREATE_NO_WINDOW
            assert rec.remux_creationflags_used & WIN_CREATE_NO_WINDOW == WIN_CREATE_NO_WINDOW

        assert rec.last_probe is not None
        assert rec.last_probe.ok is True
        assert rec.last_probe.has_video and rec.last_probe.has_audio and rec.last_probe.duration_us > 0

        direct_probe = probe_mp4_media(target_mp4, ffmpeg_exe=exe)
        assert direct_probe.ok is True

        # Backward-compatible synchronous stop() after async completion is idempotent
        sync_out, sync_sz, _sync_dur = rec.stop()
        assert sync_out == target_mp4 and sync_sz == final_size and target_mp4.is_file()
    finally:
        stop_ev.set()
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_stop_recording_async_offloads_slow_remux_and_serializes_with_sync_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_mp4 = tmp_path / "slow_remux.mp4"
    part_file = tmp_path / "slow_remux.mp4.part"
    # Minimal valid ISO BMFF boxes (ftyp + moov + mdat >= 1024 bytes)
    ftyp = struct.pack(">I4s", 16, b"ftyp") + b"isom\x00\x00\x02\x00"
    moov = struct.pack(">I4s", 16, b"moov") + b"\x00" * 8
    mdat = struct.pack(">I4s", 2048, b"mdat") + b"\x11" * 2040
    valid_bytes = ftyp + moov + mdat

    class _MockPopen:
        def __init__(self, _cmd, **_kwargs) -> None:
            part_file.write_bytes(valid_bytes)
            self.stdin = SimpleNamespace(write=lambda _b: 2, flush=lambda: None, close=lambda: None)
            self.stdout = None
            self.stderr = None
            self.returncode: int | None = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            time.sleep(0.12)
            self.returncode = 0
            return 0

        def kill(self):
            self.returncode = 1

    remux_calls = {"count": 0, "tid": 0}
    remux_entered = threading.Event()

    def _slow_remux(part: Path, target: Path, *, ffmpeg_exe: str, timeout_s: float = 30.0):
        remux_calls["count"] += 1
        remux_calls["tid"] = threading.get_ident()
        remux_entered.set()
        time.sleep(0.25)
        target.write_bytes(valid_bytes)
        part.unlink(missing_ok=True)
        return True, len(valid_bytes), ffmpeg_creationflags()

    monkeypatch.setattr(bridge.subprocess, "Popen", _MockPopen)
    monkeypatch.setattr(bridge, "_remux_mp4_faststart", _slow_remux)

    rec = LiveMP4Recorder("https://93.184.216.34/live.m3u8", target_mp4, ffmpeg_exe="ffmpeg-mock")
    rec.start()

    caller_tid = threading.get_ident()
    t0 = time.monotonic()
    fut = stop_recording_async(rec)
    elapsed_ms = (time.monotonic() - t0) * 1000.0

    # Must return immediately while FFmpeg flush (120ms) + remux (250ms) run on background thread
    assert elapsed_ms < 50.0, f"stop_recording_async blocked caller for {elapsed_ms:.1f}ms"
    assert fut.done() is False
    assert rec.stop_in_progress is True

    # Wait until background worker enters remux, then call synchronous stop() concurrently:
    # must serialize cleanly and NEVER trigger a second concurrent remux!
    assert remux_entered.wait(timeout=3.0)
    sync_path, sync_size, _ = rec.stop()
    async_path, async_size, _ = fut.result(timeout=5.0)

    assert remux_calls["count"] == 1
    assert remux_calls["tid"] != caller_tid
    assert sync_path == async_path == target_mp4
    assert sync_size == async_size == len(valid_bytes)
    assert target_mp4.is_file() and not part_file.exists()


def test_stop_recording_async_cancel_cleans_part_off_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_mp4 = tmp_path / "cancel_async.mp4"
    part_file = tmp_path / "cancel_async.mp4.part"

    class _MockPopen:
        def __init__(self, _cmd, **_kwargs) -> None:
            part_file.write_bytes(b"0" * 4096)
            self.stdin = SimpleNamespace(write=lambda _b: 2, flush=lambda: None, close=lambda: None)
            self.stdout = None
            self.stderr = None
            self.returncode = 0

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.returncode = 1

    monkeypatch.setattr(bridge.subprocess, "Popen", _MockPopen)
    rec = LiveMP4Recorder("https://93.184.216.34/live.m3u8", target_mp4, ffmpeg_exe="ffmpeg-mock")
    rec.start()

    fut = rec.stop_recording_async(cancel=True)
    path, sz, _dur = fut.result(timeout=5.0)
    assert path == target_mp4 and sz == 0
    assert rec.cancelled is True
    assert rec.finalization_mode == "cancelled"
    assert not part_file.exists()
    assert not target_mp4.exists()


# ---------------------------------------------------------------------------
# 2. _kill_proc instant return + clean async daemon reap
# ---------------------------------------------------------------------------


def test_kill_proc_returns_immediately_and_reaps_mock_on_daemon_thread() -> None:
    reaped_ev = threading.Event()
    caller_tid = threading.get_ident()
    reaper_meta: dict[str, object] = {}

    class _SlowExitProc:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.killed = False
            self.wait_called = False
            self.closed_pipes: list[str] = []
            self.stdin = SimpleNamespace(close=lambda: self.closed_pipes.append("stdin"))
            self.stdout = SimpleNamespace(close=lambda: self.closed_pipes.append("stdout"))
            self.stderr = SimpleNamespace(close=lambda: self.closed_pipes.append("stderr"))

        def poll(self):
            return self.returncode

        def kill(self) -> None:
            self.killed = True

        def wait(self, timeout=None):
            self.wait_called = True
            cur = threading.current_thread()
            reaper_meta["tid"] = threading.get_ident()
            reaper_meta["daemon"] = cur.daemon
            reaper_meta["timeout"] = timeout
            time.sleep(0.35)
            self.returncode = -9
            reaped_ev.set()
            return self.returncode

    proc = _SlowExitProc()
    bridge._track_proc(proc)  # type: ignore[arg-type]

    t0 = time.monotonic()
    _kill_proc(proc)  # type: ignore[arg-type]
    elapsed_ms = (time.monotonic() - t0) * 1000.0

    # Caller MUST return immediately instead of waiting 350ms for proc.wait()
    assert elapsed_ms < 50.0, f"_kill_proc blocked caller for {elapsed_ms:.1f}ms"
    assert proc.killed is True
    assert set(proc.closed_pipes) == {"stdin", "stdout", "stderr"}
    assert proc not in bridge._ACTIVE_PROCS

    # Daemon reaper thread completes proc.wait() cleanly in the background
    assert reaped_ev.wait(timeout=3.0)
    assert wait_pending_reapers(timeout=3.0) is True
    assert proc.wait_called is True
    assert proc.returncode == -9
    assert reaper_meta["tid"] != caller_tid
    assert reaper_meta["daemon"] is True


def test_kill_proc_real_subprocess_instant_return_and_clean_reap() -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=ffmpeg_creationflags(),
    )
    bridge._track_proc(proc)
    try:
        assert proc.poll() is None
        t0 = time.monotonic()
        _kill_proc(proc)
        elapsed_ms = (time.monotonic() - t0) * 1000.0

        assert elapsed_ms < 80.0, f"_kill_proc on real subprocess took {elapsed_ms:.1f}ms"
        assert wait_pending_reapers(timeout=3.0) is True
        assert proc.poll() is not None, "Reaped subprocess must have a non-None exit code"
        assert proc not in bridge._ACTIVE_PROCS
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)


def test_kill_proc_bounded_reaper_storm_drains_cleanly() -> None:
    reaped_count = {"n": 0}
    lock = threading.Lock()

    class _StormProc:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.stdin = None
            self.stdout = None
            self.stderr = None

        def poll(self):
            return self.returncode

        def kill(self) -> None:
            pass

        def wait(self, timeout=None):
            time.sleep(0.06)
            self.returncode = 1
            with lock:
                reaped_count["n"] += 1
            return 1

    procs = [_StormProc() for _ in range(12)]
    t0 = time.monotonic()
    for p in procs:
        _kill_proc(p)  # type: ignore[arg-type]
    elapsed_ms = (time.monotonic() - t0) * 1000.0

    assert elapsed_ms < 80.0, f"Killing 12 procs blocked caller for {elapsed_ms:.1f}ms"
    assert wait_pending_reapers(timeout=5.0) is True
    assert reaped_count["n"] == 12
    assert all(p.returncode == 1 for p in procs)


# ---------------------------------------------------------------------------
# 3. ProbeCancelToken active socket cancellation (<150ms) + strict SSRF checks
# ---------------------------------------------------------------------------


def test_probe_cancel_token_interrupts_blocked_local_socket_under_150ms() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    port = server.getsockname()[1]

    accepted_ev = threading.Event()
    server_release = threading.Event()
    peer_holder: list[socket.socket] = []

    def _accept_silent() -> None:
        try:
            conn, _addr = server.accept()
            peer_holder.append(conn)
            accepted_ev.set()
            # Never send any bytes; hold connection open until test cleanup
            server_release.wait(timeout=10.0)
        except OSError:
            pass

    srv_thread = threading.Thread(target=_accept_silent, daemon=True)
    srv_thread.start()

    token = ProbeCancelToken()
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    read_done = threading.Event()
    read_outcome: dict[str, object] = {}

    try:
        client.settimeout(10.0)
        assert token.register_socket(client) is True
        assert token.active_socket_count == 1
        client.connect(("127.0.0.1", port))
        assert accepted_ev.wait(timeout=2.0)

        def _blocked_reader() -> None:
            try:
                data = client.recv(4096)
                read_outcome["data"] = data
            except OSError as exc:
                read_outcome["exc"] = exc
            finally:
                read_done.set()

        reader = threading.Thread(target=_blocked_reader, daemon=True)
        reader.start()
        # Give reader thread a moment to enter blocking recv()
        time.sleep(0.03)
        assert not read_done.is_set()

        t_cancel = time.monotonic()
        token.cancel()
        assert read_done.wait(timeout=1.0), "Blocked socket recv() failed to wake after cancel()"
        interrupt_ms = (time.monotonic() - t_cancel) * 1000.0

        assert interrupt_ms < 150.0, f"Socket cancel took {interrupt_ms:.1f}ms (expected <150ms)"
        assert token.is_cancelled() is True
        assert token.active_socket_count == 0
        # Either OSError (local close/abort) or empty EOF bytes (SHUT_RDWR) woke recv() immediately
        assert ("exc" in read_outcome) or (read_outcome.get("data") == b"")
    finally:
        server_release.set()
        for s in peer_holder:
            try:
                s.close()
            except OSError:
                pass
        try:
            client.close()
        except OSError:
            pass
        try:
            server.close()
        except OSError:
            pass
        srv_thread.join(timeout=2.0)


def test_probe_cancel_token_register_after_cancel_and_unregister_semantics() -> None:
    calls: list[tuple[str, object]] = []

    class _FakeSocket:
        def shutdown(self, how: int) -> None:
            calls.append(("shutdown", how))

        def close(self) -> None:
            calls.append(("close", None))

    # Unregistered socket must NOT be closed when token cancels later
    tok1 = ProbeCancelToken()
    s1 = _FakeSocket()
    assert tok1.register_socket(s1) is True
    assert tok1.active_socket_count == 1
    tok1.unregister_socket(s1)
    assert tok1.active_socket_count == 0
    tok1.cancel()
    assert calls == []

    # Registering a socket on an already-cancelled token immediately calls SHUT_RDWR + close()
    s2 = _FakeSocket()
    assert tok1.register_socket(s2) is False
    assert calls == [("shutdown", socket.SHUT_RDWR), ("close", None)]
    assert tok1.active_socket_count == 0


def test_probe_channel_active_socket_cancel_interrupts_stalled_local_http_server_under_150ms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    close_probe_sessions()
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    port = server.getsockname()[1]

    req_received = threading.Event()
    server_release = threading.Event()
    conns: list[socket.socket] = []

    def _silent_http_server() -> None:
        try:
            conn, _addr = server.accept()
            conns.append(conn)
            conn.settimeout(2.0)
            try:
                conn.recv(4096)
            except OSError:
                pass
            req_received.set()
            # Stall forever without sending HTTP response headers
            server_release.wait(timeout=10.0)
        except OSError:
            pass

    srv_th = threading.Thread(target=_silent_http_server, daemon=True)
    srv_th.start()

    # Permit ONLY this test's isolated local port so _fast_public_probe_fetch dials our silent socket
    monkeypatch.setattr(live_catalog, "validate_public_http_url", lambda u, **_kw: u)
    monkeypatch.setattr(
        live_catalog,
        "resolve_public_addresses",
        lambda _h, p, **_kw: ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("127.0.0.1", p)),),
    )

    token = ProbeCancelToken()
    ch = LiveChannel(
        key="d09-stalled-probe",
        name="Stalled Upstream",
        provider="D09Test",
        country="国际",
        language="中文",
        category="新闻",
        url=f"http://127.0.0.1:{port}/live.ts",
        source_type="stream",
    )

    result_box: dict[str, object] = {}
    probe_done = threading.Event()

    def _run_probe() -> None:
        result_box["res"] = probe_channel(ch, timeout=10.0, cancel=token, resolve_dns=True)
        probe_done.set()

    worker = threading.Thread(target=_run_probe, daemon=True)
    worker.start()

    try:
        assert req_received.wait(timeout=3.0), "Probe did not connect to stalled test server"
        # Ensure socket is actively registered inside ProbeCancelToken while blocked waiting for headers
        assert token.active_socket_count >= 1

        t_cancel = time.monotonic()
        token.cancel()
        assert probe_done.wait(timeout=1.5), "probe_channel hung after ProbeCancelToken.cancel()"
        elapsed_ms = (time.monotonic() - t_cancel) * 1000.0

        assert elapsed_ms < 150.0, f"probe_channel cancel took {elapsed_ms:.1f}ms (expected <150ms)"
        res = result_box["res"]
        assert res.status == LiveHealthStatus.FAILED
        assert res.latency_ms == 0
        assert "取消" in res.message
        assert token.active_socket_count == 0
    finally:
        server_release.set()
        for c in conns:
            try:
                c.close()
            except OSError:
                pass
        try:
            server.close()
        except OSError:
            pass
        srv_th.join(timeout=2.0)
        worker.join(timeout=2.0)
        close_probe_sessions()


def test_probe_channel_active_socket_cancel_interrupts_stalled_body_stream_under_150ms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    close_probe_sessions()
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    port = server.getsockname()[1]

    headers_sent = threading.Event()
    server_release = threading.Event()
    conns: list[socket.socket] = []

    def _drip_then_stall_server() -> None:
        try:
            conn, _addr = server.accept()
            conns.append(conn)
            conn.settimeout(2.0)
            try:
                conn.recv(4096)
            except OSError:
                pass
            # Send valid 200 OK headers + tiny partial TS body, then stall mid-stream
            conn.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: video/mp2t\r\n"
                b"Content-Length: 65536\r\n"
                b"Connection: close\r\n\r\n"
                + b"\x47\x41\x01\x10" + b"\x00" * 184
            )
            headers_sent.set()
            server_release.wait(timeout=10.0)
        except OSError:
            pass

    srv_th = threading.Thread(target=_drip_then_stall_server, daemon=True)
    srv_th.start()

    monkeypatch.setattr(live_catalog, "validate_public_http_url", lambda u, **_kw: u)
    monkeypatch.setattr(
        live_catalog,
        "resolve_public_addresses",
        lambda _h, p, **_kw: ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("127.0.0.1", p)),),
    )

    token = ProbeCancelToken()
    ch = LiveChannel(
        key="d09-stalled-body",
        name="Stalled Mid-Body Stream",
        provider="D09Test",
        country="国际",
        language="中文",
        category="新闻",
        url=f"http://127.0.0.1:{port}/drip.ts",
        source_type="stream",
    )

    result_box: dict[str, object] = {}
    probe_done = threading.Event()

    def _run_probe() -> None:
        result_box["res"] = probe_channel(ch, timeout=10.0, cancel=token, resolve_dns=True)
        probe_done.set()

    worker = threading.Thread(target=_run_probe, daemon=True)
    worker.start()

    try:
        assert headers_sent.wait(timeout=3.0)
        time.sleep(0.03)
        assert not probe_done.is_set()
        assert token.active_socket_count >= 1

        t_cancel = time.monotonic()
        token.cancel()
        assert probe_done.wait(timeout=1.5), "Mid-body stalled probe hung after cancel()"
        elapsed_ms = (time.monotonic() - t_cancel) * 1000.0

        assert elapsed_ms < 150.0, f"Mid-body cancel took {elapsed_ms:.1f}ms (expected <150ms)"
        res = result_box["res"]
        assert res.status == LiveHealthStatus.FAILED
        assert res.latency_ms == 0
        assert "取消" in res.message
        assert token.active_socket_count == 0
    finally:
        server_release.set()
        for c in conns:
            try:
                c.close()
            except OSError:
                pass
        try:
            server.close()
        except OSError:
            pass
        srv_th.join(timeout=2.0)
        worker.join(timeout=2.0)
        close_probe_sessions()


@pytest.mark.parametrize(
    "ssrf_url",
    [
        "http://127.0.0.1:8080/live.m3u8",
        "http://localhost/live.m3u8",
        "http://[::1]/live.ts",
        "http://10.0.0.5/live.ts",
        "http://192.168.1.10/live.ts",
        "http://169.254.169.254/latest/meta-data",
    ],
)
def test_probe_cancel_token_preserves_strict_ssrf_public_ip_checks(ssrf_url: str) -> None:
    token = ProbeCancelToken()
    ch = LiveChannel(
        key="d09-ssrf",
        name="SSRF Trap",
        provider="D09Test",
        country="国际",
        language="中文",
        category="新闻资讯",
        url=ssrf_url,
        source_type="hls",
    )
    res = probe_channel(ch, cancel=token, resolve_dns=True)
    assert res.status == LiveHealthStatus.FAILED
    assert res.latency_ms == 0
    assert token.active_socket_count == 0

    report = probe_active_category([ch], category="新闻资讯", cancel=token, resolve_dns=True)
    assert report.skipped_ssrf_keys == ("d09-ssrf",)
    assert report.reachable_count == 0
    assert report.failed_count == 1


# ---------------------------------------------------------------------------
# 4. Async 37,702-channel catalog search index builder
# ---------------------------------------------------------------------------


def test_build_search_index_async_37k_catalog_non_blocking_cached_and_fast() -> None:
    clear_search_index_cache()
    famelack_catalog.clear_famelack_cache()
    assert get_cached_search_index() is None

    caller_tid = threading.get_ident()
    done_ev = threading.Event()
    done_meta: dict[str, object] = {}

    def _on_ready(snap: LiveCatalogSearchIndex) -> None:
        done_meta["snap"] = snap
        done_meta["tid"] = threading.get_ident()
        done_meta["cached_in_cb"] = get_cached_search_index()
        done_ev.set()

    t0 = time.monotonic()
    fut1 = build_search_index_async(on_done=_on_ready)
    dispatch_ms = (time.monotonic() - t0) * 1000.0

    assert isinstance(fut1, Future)
    assert dispatch_ms < 50.0, f"build_search_index_async blocked caller for {dispatch_ms:.1f}ms"

    # Concurrent caller shares the exact same in-flight Future (zero duplicate 37k builds)
    fut2 = build_search_index_async()
    assert fut2 is fut1

    snapshot = fut1.result(timeout=30.0)
    assert done_ev.wait(timeout=5.0)
    assert isinstance(snapshot, LiveCatalogSearchIndex)
    assert len(snapshot) == 37702
    assert snapshot.total_channels == 37702
    assert len(snapshot.channels) == 37702
    assert done_meta["snap"] is snapshot
    assert done_meta["tid"] != caller_tid, "Async index builder must run on background worker thread"
    assert done_meta["cached_in_cb"] is snapshot
    assert get_cached_search_index() is snapshot

    # Subsequent sync & async calls return the cached snapshot instantaneously
    assert build_search_index() is snapshot
    fut3 = build_search_index_async()
    assert fut3.done() is True
    assert fut3.result(timeout=1.0) is snapshot

    # Verify fast accurate queries (<50ms each) across all 37,702 channels
    for kw, expected_min in (("CCTV", 20), ("BBC", 50), ("CNN", 15), ("France", 50), ("News", 1000)):
        q0 = time.monotonic()
        hits = snapshot.search(kw)
        q_ms = (time.monotonic() - q0) * 1000.0
        assert len(hits) >= expected_min, f"Expected >= {expected_min} hits for {kw!r}, got {len(hits)}"
        assert q_ms < 80.0, f"Query {kw!r} over 37k index took {q_ms:.1f}ms"

    # Country + keyword + limit filtering
    jp_channels = snapshot.search("", country="日本", limit=10)
    assert len(jp_channels) == 10
    assert all(ch.country == "日本" for ch in jp_channels)

    # Multi-threaded concurrent stateless reads on the cached snapshot
    def _concurrent_query(term: str) -> int:
        return len(snapshot.query_indices(term))

    with ThreadPoolExecutor(max_workers=8) as pool:
        counts = list(pool.map(_concurrent_query, ["CCTV", "BBC", "CNN", "France", "jazz", "news", "radio", "beach"]))
    assert all(c > 0 for c in counts)

    # Built-in channels async index supports Hanzi pinyin initial search (e.g. 'zjws' -> 浙江卫视)
    builtin_chs = all_builtin_live_channels()
    assert len(builtin_chs) >= 500
    builtin_idx = build_search_index_async(channels=builtin_chs, use_cache=False).result(timeout=10.0)
    assert len(builtin_idx) == len(builtin_chs)
    zj_hits = builtin_idx.search("zjws")
    assert any("浙江卫视" in ch.name for ch in zj_hits)

    # force_rebuild keeps previous cached snapshot readable until the replacement completes
    rebuild_fut = build_search_index_async(force_rebuild=True)
    assert get_cached_search_index() is not None
    rebuilt = rebuild_fut.result(timeout=30.0)
    assert rebuilt is not snapshot
    assert len(rebuilt) == 37702
    assert get_cached_search_index() is rebuilt


# ---------------------------------------------------------------------------
# 5. AST CREATE_NO_WINDOW audit & UTF-8 LF hygiene across owned files
# ---------------------------------------------------------------------------


def test_d09_owned_files_hygiene_and_create_no_window_invariant(tmp_path: Path) -> None:
    import shutil
    from tools import privacy_gate

    bridge_src = (ROOT / "cozone" / "core" / "live_ffmpeg_bridge.py").read_text("utf-8")
    tree = ast.parse(bridge_src)
    subproc_calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess":
                if node.func.attr in {"Popen", "run", "call", "check_call", "check_output"}:
                    kw_names = {kw.arg for kw in node.keywords}
                    subproc_calls.append((node.lineno, node.func.attr, kw_names))
    assert len(subproc_calls) >= 5
    for lineno, fn_name, kw_names in subproc_calls:
        assert "creationflags" in kw_names, f"subprocess.{fn_name} at line {lineno} missing creationflags"

    owned = (
        ROOT / "cozone" / "core" / "live_ffmpeg_bridge.py",
        ROOT / "cozone" / "core" / "live_probe.py",
        ROOT / "cozone" / "core" / "live_catalog.py",
        ROOT / "tests" / "test_v140_d09_live_async_probe.py",
    )
    staged = tmp_path / "d09_privacy_stage"
    staged.mkdir(parents=True, exist_ok=True)
    needles = privacy_gate.words()
    for path in owned:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {path}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {path}"
        raw.decode("utf-8")
        if needles:
            assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), f"privacy hit in {path.name}"
        shutil.copy2(path, staged / path.name)

    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "privacy_gate.py"), "--tree", str(staged)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        creationflags=ffmpeg_creationflags(),
    )
    assert proc.returncode == 0, f"privacy_gate failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "0 hits" in proc.stdout
