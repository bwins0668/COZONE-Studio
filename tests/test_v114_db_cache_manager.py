"""Offline tests for PortalCacheManager & local download engine (v1.1.4)."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import threading
import time
import zipfile

import pytest
from yt_dlp.aes import aes_cbc_encrypt_bytes

from cozone.core import settings
from cozone.core.comic_local import page_names
from cozone.core.db_cache_manager import (
    CACHE_STATE_FILENAME,
    PortalCacheManager,
    PortalCacheSettings,
    PortalCacheTask,
    SECTION_SUBFOLDERS,
    _sanitize_filename,
    reset_shared_portal_cache_manager,
    resolve_default_cache_dir,
    shared_portal_cache_manager,
)
from cozone.core.live_ffmpeg_bridge import ffmpeg_creationflags, probe_mp4_media, resolve_ffmpeg_exe


def _pkcs7_pad(data: bytes, block: int = 16) -> bytes:
    pad = block - (len(data) % block)
    return data + bytes([pad]) * pad


def _wait_for_status(
    mgr: PortalCacheManager,
    task_id: str,
    wanted: set[str],
    *,
    timeout: float = 15.0,
) -> PortalCacheTask:
    deadline = time.monotonic() + timeout
    last: PortalCacheTask | None = None
    while time.monotonic() < deadline:
        t = mgr.get_task(task_id)
        last = t
        if t is not None and t.status in wanted:
            return t
        time.sleep(0.02)
    raise AssertionError(f"Task {task_id!r} did not reach {wanted}; last={last!r}")


def _wait_worker_idle(mgr: PortalCacheManager, task_id: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with mgr._lock:  # noqa: SLF001 - test synchronization helper
            if task_id not in mgr._active_workers:  # noqa: SLF001
                return
        time.sleep(0.02)
    raise AssertionError(f"Worker for {task_id!r} did not exit within {timeout}s")


def _build_sample_mpegts(tmp_path: Path) -> bytes:
    """Synthesize a genuine 1-second MPEG-TS sample using bundled FFmpeg when available."""
    exe = resolve_ffmpeg_exe()
    if not exe:
        return b"\x47\x40\x00\x10" + (b"\xaa" * 184) * 32
    ts_path = tmp_path / "sample_src.ts"
    cmd = [
        exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=64x64:d=1.0:r=10",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=44100:cl=mono",
        "-t",
        "1.0",
        "-c:v",
        "mpeg2video",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-f",
        "mpegts",
        str(ts_path),
    ]
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=20,
        creationflags=ffmpeg_creationflags(),
        check=False,
    )
    if proc.returncode != 0 or not ts_path.is_file() or ts_path.stat().st_size <= 0:
        return b"\x47\x40\x00\x10" + (b"\xaa" * 184) * 32
    return ts_path.read_bytes()


class _LocalTestServer:
    """Thread-safe local HTTP server supporting Range 206, redirects, gates, and request logs."""

    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.redirects: dict[str, str] = {}
        self.range_enabled: set[str] = set()
        self.chunk_gate: dict[str, tuple[int, threading.Event, threading.Event]] = {}
        self.path_gate: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.fail_once_paths: set[str] = set()
        self.hits: dict[str, int] = {}
        self.requests_log: list[dict[str, object]] = []
        self._lock = threading.Lock()
        server_ref = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                raw_path = self.path
                path_only = raw_path.split("?", 1)[0]
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                with server_ref._lock:
                    server_ref.hits[path_only] = server_ref.hits.get(path_only, 0) + 1
                    server_ref.requests_log.append(
                        {"path": raw_path, "path_only": path_only, "headers": hdrs}
                    )
                    should_fail = path_only in server_ref.fail_once_paths
                    if should_fail:
                        server_ref.fail_once_paths.discard(path_only)
                    redir = server_ref.redirects.get(path_only)
                    pgate = server_ref.path_gate.get(path_only)
                    cgate = server_ref.chunk_gate.get(path_only)
                    route = server_ref.routes.get(path_only)
                    allow_range = path_only in server_ref.range_enabled

                if pgate is not None:
                    reached, release = pgate
                    reached.set()
                    release.wait(timeout=10.0)

                if should_fail:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                if redir is not None:
                    self.send_response(302)
                    self.send_header("Location", redir)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                if route is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                status, extra_hdrs, body = route
                start = 0
                end = len(body) - 1
                out_status = status
                out_hdrs = dict(extra_hdrs)
                if allow_range and "range" in hdrs and body:
                    rng = hdrs["range"].strip().lower()
                    if rng.startswith("bytes="):
                        spec = rng[6:].split(",", 1)[0]
                        lo_s, hi_s = spec.split("-", 1)
                        start = int(lo_s) if lo_s else 0
                        end = int(hi_s) if hi_s else (len(body) - 1)
                        if start >= len(body):
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{len(body)}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        end = min(end, len(body) - 1)
                        out_status = 206
                        out_hdrs["Content-Range"] = f"bytes {start}-{end}/{len(body)}"
                        out_hdrs["Accept-Ranges"] = "bytes"
                payload = body[start : end + 1] if body else b""
                self.send_response(out_status)
                for k, v in out_hdrs.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()

                if cgate is not None and start == 0 and payload:
                    split_at, reached, release = cgate
                    head = payload[:split_at]
                    tail = payload[split_at:]
                    try:
                        self.wfile.write(head)
                        self.wfile.flush()
                    except OSError:
                        return
                    reached.set()
                    release.wait(timeout=10.0)
                    try:
                        if tail:
                            self.wfile.write(tail)
                            self.wfile.flush()
                    except OSError:
                        return
                else:
                    try:
                        self.wfile.write(payload)
                        self.wfile.flush()
                    except OSError:
                        return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True, name="test-cache-http")
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3.0)


@pytest.fixture()
def isolated_appdata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    app_root = tmp_path / "appdata"
    local_root = tmp_path / "localappdata"
    app_root.mkdir(parents=True, exist_ok=True)
    local_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(app_root))
    monkeypatch.setenv("LOCALAPPDATA", str(local_root))
    reset_shared_portal_cache_manager()
    yield app_root
    reset_shared_portal_cache_manager()


@pytest.fixture()
def http_server() -> _LocalTestServer:
    srv = _LocalTestServer()
    try:
        yield srv
    finally:
        srv.close()


# ====================================================================== 1. Settings & Cold Load
def test_settings_persistence_clamping_custom_dir_and_cold_restore(tmp_path: Path, isolated_appdata: Path) -> None:
    state_file = tmp_path / CACHE_STATE_FILENAME
    mgr = PortalCacheManager(state_path=state_file, allow_loopback_for_tests=True)
    events: list[tuple[str, object]] = []
    unbind = mgr.add_listener(lambda ev, payload: events.append((ev, payload)))

    # Default output dir uses isolated settings.app_dir()/portal_cache
    assert mgr.effective_output_dir() == resolve_default_cache_dir()
    assert str(isolated_appdata) in str(resolve_default_cache_dir())

    # Clamping boundaries
    custom_out = tmp_path / "my_cache_root"
    updated = mgr.update_settings(
        output_dir=str(custom_out),
        organize_by_section=False,
        max_concurrent_tasks=99,
        segment_workers=64,
        remux_to_mp4=False,
        save_cover_sidecar=False,
        comic_format="invalid_fmt",
    )
    assert updated.output_dir == str(custom_out)
    assert updated.organize_by_section is False
    assert updated.max_concurrent_tasks == 4
    assert updated.segment_workers == 16
    assert updated.remux_to_mp4 is False
    assert updated.save_cover_sidecar is False
    assert updated.comic_format == "cbz"
    assert mgr.effective_output_dir() == custom_out
    override_dir = tmp_path / "per_task_override"
    assert mgr.effective_output_dir(str(override_dir)) == override_dir
    assert events and events[-1][0] == "settings_changed"

    # Lower clamp bounds + folder comic format
    updated2 = mgr.update_settings(max_concurrent_tasks=0, segment_workers=-5, comic_format="folder")
    assert updated2.max_concurrent_tasks == 1
    assert updated2.segment_workers == 1
    assert updated2.comic_format == "folder"
    unbind()
    mgr.shutdown()

    # Inject previously running & queued tasks into persisted state to verify cold restore -> paused
    raw = json.loads(state_file.read_text(encoding="utf-8"))
    raw["tasks"] = [
        PortalCacheTask(
            task_id="vhub:src1:v1",
            section_key="vhub",
            source_key="src1",
            item_id="v1",
            title="RunningTask",
            kind="video",
            status="running",
            stream_url="https://example.com/v1.mp4",
        ).to_dict(),
        PortalCacheTask(
            task_id="p5vod:p5vod:v2",
            section_key="p5vod",
            source_key="p5vod",
            item_id="v2",
            title="QueuedTask",
            kind="video",
            status="queued",
            stream_url="https://example.com/v2.mp4",
        ).to_dict(),
    ]
    state_file.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")

    mgr2 = PortalCacheManager(state_path=state_file, allow_loopback_for_tests=True)
    try:
        loaded_cfg = mgr2.get_settings()
        assert loaded_cfg.output_dir == str(custom_out)
        assert loaded_cfg.organize_by_section is False
        assert loaded_cfg.max_concurrent_tasks == 1
        assert loaded_cfg.segment_workers == 1
        assert loaded_cfg.comic_format == "folder"
        assert mgr2.active_count() == 0
        t1 = mgr2.get_task("vhub:src1:v1")
        t2 = mgr2.get_task("p5vod:p5vod:v2")
        assert t1 is not None and t1.status == "paused"
        assert t2 is not None and t2.status == "paused"
    finally:
        mgr2.shutdown()


# ====================================================================== 2. Direct MP4 + HTTP 206 Resume
def test_direct_mp4_download_and_http_206_range_resume(
    tmp_path: Path, isolated_appdata: Path, http_server: _LocalTestServer
) -> None:
    payload = b"\x00\x00\x00\x18ftypmp42" + (bytes(range(256)) * 1024)  # ~262 KiB
    reached = threading.Event()
    release = threading.Event()
    http_server.routes["/direct/movie.mp4"] = (200, {"Content-Type": "video/mp4"}, payload)
    http_server.range_enabled.add("/direct/movie.mp4")
    http_server.chunk_gate["/direct/movie.mp4"] = (65536, reached, release)

    out_root = tmp_path / "out"
    mgr = PortalCacheManager(state_path=tmp_path / CACHE_STATE_FILENAME, allow_loopback_for_tests=True)
    mgr.update_settings(output_dir=str(out_root), organize_by_section=True, save_cover_sidecar=False)
    try:
        task, tag = mgr.enqueue_video(
            section_key="vhub",
            source_key="demo",
            item_id="mp4_01",
            title="Direct Sample",
            stream_url=f"{http_server.base_url}/direct/movie.mp4",
        )
        assert tag == "queued"
        assert reached.wait(timeout=5.0)
        # Allow first chunk to flush onto disk before pausing
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            snap = mgr.get_task(task.task_id)
            if snap and snap.bytes_written >= 65536:
                break
            time.sleep(0.02)

        assert mgr.pause_task(task.task_id) is True
        release.set()
        _wait_worker_idle(mgr, task.task_id)

        paused = mgr.get_task(task.task_id)
        assert paused is not None and paused.status == "paused"
        part_files = list((out_root / SECTION_SUBFOLDERS["vhub"]).glob("*.part"))
        assert len(part_files) == 1
        partial_sz = part_files[0].stat().st_size
        assert 0 < partial_sz < len(payload)

        # Resume and finish via HTTP 206 Partial Content
        http_server.chunk_gate.pop("/direct/movie.mp4", None)
        assert mgr.resume_task(task.task_id) is True
        done = _wait_for_status(mgr, task.task_id, {"completed"})
        assert done.bytes_written == len(payload)
        assert done.progress_pct == 100.0
        out_path = Path(done.output_path)
        assert out_path.is_file()
        assert out_path.parent == out_root / SECTION_SUBFOLDERS["vhub"]
        assert out_path.read_bytes() == payload
        assert not list((out_root / SECTION_SUBFOLDERS["vhub"]).glob("*.part"))
        assert mgr.is_cached("vhub", "demo", "mp4_01") is True
        assert mgr.find_cached_path("vhub", "demo", "mp4_01") == out_path

        # Confirm server received Range header on resume
        range_reqs = [
            r for r in http_server.requests_log
            if r["path_only"] == "/direct/movie.mp4" and "range" in r["headers"]  # type: ignore[operator]
        ]
        assert len(range_reqs) >= 1
        assert str(range_reqs[0]["headers"]["range"]).startswith(f"bytes={partial_sz}-")  # type: ignore[index]
    finally:
        release.set()
        mgr.shutdown()


def test_direct_mp4_restart_cleanly_when_server_ignores_range(
    tmp_path: Path, isolated_appdata: Path, http_server: _LocalTestServer
) -> None:
    payload = b"\x00\x00\x00\x18ftypisom" + (b"ABCD1234" * 4096)
    http_server.routes["/direct/norange.mp4"] = (200, {"Content-Type": "video/mp4"}, payload)
    # range_enabled NOT set -> server replies 200 OK even when Range header is sent

    out_root = tmp_path / "out_flat"
    mgr = PortalCacheManager(state_path=tmp_path / CACHE_STATE_FILENAME, allow_loopback_for_tests=True)
    mgr.update_settings(output_dir=str(out_root), organize_by_section=False, save_cover_sidecar=False)
    try:
        # Pre-seed a stale .part file to force Range request & 200 OK restart
        task_id = "vhub:demo:norange"
        from cozone.core.db_cache_manager import _short_hash

        out_root.mkdir(parents=True, exist_ok=True)
        stale_part = out_root / f"NoRange__{_short_hash(task_id)}.part"
        stale_part.write_bytes(b"STALE_JUNK_BYTES")

        task, _ = mgr.enqueue_video(
            section_key="vhub",
            source_key="demo",
            item_id="norange",
            title="NoRange",
            stream_url=f"{http_server.base_url}/direct/norange.mp4",
        )
        done = _wait_for_status(mgr, task.task_id, {"completed"})
        out_path = Path(done.output_path)
        assert out_path.parent == out_root  # organize_by_section=False
        assert out_path.read_bytes() == payload
    finally:
        mgr.shutdown()


# ====================================================================== 3. HLS Master -> Media + AES-128 + FFmpeg Remux + Fallback + Pause/Resume
def test_hls_master_aes128_real_ffmpeg_remux_and_ts_fallback(
    tmp_path: Path, isolated_appdata: Path, http_server: _LocalTestServer
) -> None:
    raw_ts = _build_sample_mpegts(tmp_path)
    # Split MPEG-TS into 4 aligned chunks
    chunk_sz = max(188, ((len(raw_ts) // 4) // 188) * 188)
    parts = [
        raw_ts[0:chunk_sz],
        raw_ts[chunk_sz : chunk_sz * 2],
        raw_ts[chunk_sz * 2 : chunk_sz * 3],
        raw_ts[chunk_sz * 3 :],
    ]
    parts = [p for p in parts if p]
    assert b"".join(parts) == raw_ts

    aes_key = b"0123456789abcdef"
    explicit_iv = bytes.fromhex("00112233445566778899aabbccddeeff")
    media_seq = 10

    http_server.routes["/hls/key.bin"] = (200, {"Content-Type": "application/octet-stream"}, aes_key)
    for idx, seg_plain in enumerate(parts):
        # First 2 segments use explicit IV; remaining segments use implicit media sequence IV
        iv = explicit_iv if idx < 2 else (media_seq + idx).to_bytes(16, "big")
        ct = aes_cbc_encrypt_bytes(_pkcs7_pad(seg_plain), aes_key, iv)
        http_server.routes[f"/hls/seg_{idx}.ts"] = (200, {"Content-Type": "video/mp2t"}, ct)

    media_lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-TARGETDURATION:4",
        f"#EXT-X-MEDIA-SEQUENCE:{media_seq}",
        '#EXT-X-KEY:METHOD=AES-128,URI="key.bin",IV=0x00112233445566778899aabbccddeeff',
    ]
    for idx in range(len(parts)):
        if idx == 2:
            # Switch key tag without IV to exercise sequence-number IV derivation
            media_lines.append('#EXT-X-KEY:METHOD=AES-128,URI="key.bin"')
        media_lines.append("#EXTINF:1.0,")
        media_lines.append(f"seg_{idx}.ts")
    media_lines.append("#EXT-X-ENDLIST")
    media_m3u8 = "\n".join(media_lines).encode("utf-8")

    master_m3u8 = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=640x360\n"
        "low.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1920x1080\n"
        "high.m3u8\n"
    ).encode("utf-8")

    http_server.routes["/hls/master.m3u8"] = (200, {"Content-Type": "application/vnd.apple.mpegurl"}, master_m3u8)
    http_server.routes["/hls/high.m3u8"] = (200, {"Content-Type": "application/vnd.apple.mpegurl"}, media_m3u8)
    http_server.routes["/hls/low.m3u8"] = (200, {"Content-Type": "application/vnd.apple.mpegurl"}, b"#EXTM3U\n")
    # Also serve same master playlist at a URL without .m3u8 extension (body-sniffed HLS!)
    http_server.routes["/hls/stream_body_detect"] = (200, {"Content-Type": "application/vnd.apple.mpegurl"}, master_m3u8)

    # Case A: Real FFmpeg lossless remux -> .mp4
    out_mp4_dir = tmp_path / "hls_mp4"
    mgr_mp4 = PortalCacheManager(state_path=tmp_path / "state_mp4.json", allow_loopback_for_tests=True)
    mgr_mp4.update_settings(output_dir=str(out_mp4_dir), remux_to_mp4=True, save_cover_sidecar=False)
    try:
        t_mp4, _ = mgr_mp4.enqueue_video(
            section_key="p5vod",
            source_key="p5vod",
            item_id="hls_aes_mp4",
            title="Encrypted HLS MP4",
            stream_url=f"{http_server.base_url}/hls/master.m3u8",
        )
        done_mp4 = _wait_for_status(mgr_mp4, t_mp4.task_id, {"completed"})
        out_p = Path(done_mp4.output_path)
        assert out_p.is_file()
        assert out_p.parent == out_mp4_dir / SECTION_SUBFOLDERS["p5vod"]
        assert http_server.hits.get("/hls/high.m3u8", 0) == 1
        assert http_server.hits.get("/hls/low.m3u8", 0) == 0
        # Temp dir must be completely cleaned up
        assert not list(out_p.parent.glob("_tmp_*"))

        if resolve_ffmpeg_exe():
            assert out_p.suffix == ".mp4"
            probe = probe_mp4_media(out_p)
            assert probe.ok is True
            assert probe.has_video is True
    finally:
        mgr_mp4.shutdown()

    # Case B: Missing FFmpeg (ffmpeg_exe="") + body-sniffed HLS -> clean .ts fallback with exact decrypted bytes
    out_ts_dir = tmp_path / "hls_ts"
    mgr_ts = PortalCacheManager(
        state_path=tmp_path / "state_ts.json",
        allow_loopback_for_tests=True,
        ffmpeg_exe="",
    )
    mgr_ts.update_settings(output_dir=str(out_ts_dir), remux_to_mp4=True, save_cover_sidecar=False)
    try:
        t_ts, _ = mgr_ts.enqueue_video(
            section_key="vhub",
            source_key="s1",
            item_id="hls_fallback_ts",
            title="HLS Fallback TS",
            stream_url=f"{http_server.base_url}/hls/stream_body_detect",
        )
        done_ts = _wait_for_status(mgr_ts, t_ts.task_id, {"completed"})
        ts_path = Path(done_ts.output_path)
        assert ts_path.suffix == ".ts"
        assert ts_path.read_bytes() == raw_ts
        assert not list(ts_path.parent.glob("_tmp_*"))
    finally:
        mgr_ts.shutdown()


def test_hls_pause_resume_reuses_segments_and_init_map(
    tmp_path: Path, isolated_appdata: Path, http_server: _LocalTestServer
) -> None:
    init_bytes = b"\x00\x00\x00\x14ftypisom\x00\x00\x02\x00isom"
    segs = [f"SEG_DATA_{i:02d}_".encode("ascii") * 64 for i in range(4)]

    http_server.routes["/cmaf/init.mp4"] = (200, {"Content-Type": "video/mp4"}, init_bytes)
    for i, data in enumerate(segs):
        http_server.routes[f"/cmaf/part_{i}.m4s"] = (200, {"Content-Type": "video/mp4"}, data)

    m3u8 = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        '#EXT-X-MAP:URI="init.mp4"\n'
        "#EXTINF:2.0,\npart_0.m4s\n"
        "#EXTINF:2.0,\npart_1.m4s\n"
        "#EXTINF:2.0,\npart_2.m4s\n"
        "#EXTINF:2.0,\npart_3.m4s\n"
        "#EXT-X-ENDLIST\n"
    ).encode("utf-8")
    http_server.routes["/cmaf/index.m3u8"] = (200, {"Content-Type": "application/vnd.apple.mpegurl"}, m3u8)

    seg2_reached = threading.Event()
    seg2_release = threading.Event()
    http_server.path_gate["/cmaf/part_2.m4s"] = (seg2_reached, seg2_release)

    out_dir = tmp_path / "cmaf_out"
    mgr = PortalCacheManager(
        state_path=tmp_path / CACHE_STATE_FILENAME,
        allow_loopback_for_tests=True,
        ffmpeg_exe="",
    )
    # segment_workers=1 guarantees deterministic order: 0 -> 1 -> (blocked on 2)
    mgr.update_settings(
        output_dir=str(out_dir),
        segment_workers=1,
        remux_to_mp4=False,
        save_cover_sidecar=False,
    )
    try:
        t, _ = mgr.enqueue_video(
            section_key="vhub",
            source_key="cmaf",
            item_id="ep1",
            title="CMAF Resume Test",
            stream_url=f"{http_server.base_url}/cmaf/index.m3u8",
        )
        assert seg2_reached.wait(timeout=5.0)
        assert mgr.pause_task(t.task_id) is True
        seg2_release.set()
        _wait_worker_idle(mgr, t.task_id)

        sec_dir = out_dir / SECTION_SUBFOLDERS["vhub"]
        tmp_dirs = list(sec_dir.glob("_tmp_*"))
        assert len(tmp_dirs) == 1
        assert (tmp_dirs[0] / "init_000.seg").is_file()
        assert (tmp_dirs[0] / "000000.seg").is_file()
        assert (tmp_dirs[0] / "000001.seg").is_file()
        assert http_server.hits["/cmaf/part_0.m4s"] == 1
        assert http_server.hits["/cmaf/part_1.m4s"] == 1

        # Remove gate and resume -> segments 0, 1 and init MUST NOT be re-fetched!
        http_server.path_gate.pop("/cmaf/part_2.m4s", None)
        assert mgr.resume_task(t.task_id) is True
        done = _wait_for_status(mgr, t.task_id, {"completed"})
        assert http_server.hits["/cmaf/init.mp4"] == 1
        assert http_server.hits["/cmaf/part_0.m4s"] == 1
        assert http_server.hits["/cmaf/part_1.m4s"] == 1
        assert Path(done.output_path).read_bytes() == init_bytes + b"".join(segs)
        # Temp dir cleaned up after completion
        assert not list(sec_dir.glob("_tmp_*"))
    finally:
        seg2_release.set()
        mgr.shutdown()


# ====================================================================== 4. stream_resolver & cover_fetcher
def test_stream_resolver_lazy_and_cover_fetcher_sidecar(
    tmp_path: Path, isolated_appdata: Path, http_server: _LocalTestServer
) -> None:
    video_bytes = b"\x00\x00\x00\x18ftypmp42" + b"MEDIA" * 2048
    cover_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x11\x22\x33" * 64
    http_server.routes["/lazy/clip.mp4"] = (200, {"Content-Type": "video/mp4"}, video_bytes)

    resolver_called = threading.Event()

    def _resolver() -> tuple[str, dict[str, str], bool]:
        resolver_called.set()
        return (
            f"{http_server.base_url}/lazy/clip.mp4",
            {"X-Custom-Header": "p5-demo", "Referer": f"{http_server.base_url}/page"},
            True,
        )

    out_dir = tmp_path / "lazy_out"
    mgr = PortalCacheManager(state_path=tmp_path / CACHE_STATE_FILENAME, allow_loopback_for_tests=True)
    mgr.update_settings(output_dir=str(out_dir), save_cover_sidecar=True)
    try:
        t, tag = mgr.enqueue_video(
            section_key="p5vod",
            source_key="p5vod",
            item_id="p5_9001",
            title="Lazy P5 Item",
            stream_resolver=_resolver,
            cover_fetcher=lambda: cover_bytes,
        )
        assert tag == "queued"
        done = _wait_for_status(mgr, t.task_id, {"completed"})
        assert resolver_called.is_set()
        assert done.is_preview is True
        assert Path(done.output_path).read_bytes() == video_bytes
        cover_p = Path(done.cover_path)
        assert cover_p.is_file()
        assert cover_p == Path(done.output_path).with_suffix(".jpg")
        assert cover_p.read_bytes() == cover_bytes

        # Confirm resolved header was sent to HTTP server
        reqs = [r for r in http_server.requests_log if r["path_only"] == "/lazy/clip.mp4"]
        assert reqs and reqs[0]["headers"].get("x-custom-header") == "p5-demo"  # type: ignore[union-attr]

        # Cover fetcher error MUST NOT fail the video download
        def _bad_cover() -> bytes:
            raise RuntimeError("cover boom")

        t2, _ = mgr.enqueue_video(
            section_key="p5vod",
            source_key="p5vod",
            item_id="p5_9002",
            title="Broken Cover OK Video",
            stream_url=f"{http_server.base_url}/lazy/clip.mp4",
            cover_fetcher=_bad_cover,
        )
        done2 = _wait_for_status(mgr, t2.task_id, {"completed"})
        assert Path(done2.output_path).read_bytes() == video_bytes
        assert done2.cover_path == ""
    finally:
        mgr.shutdown()


# ====================================================================== 5. Comic CBZ, Folder & Empty Rejection
def test_comic_cbz_folder_signatures_and_empty_rejection(tmp_path: Path, isolated_appdata: Path) -> None:
    jpg_bytes = b"\xff\xd8\xff\xe0" + b"JPGDATA" * 128
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"PNGDATA" * 128
    cover_bytes = b"\xff\xd8\xff\xe0" + b"COVER" * 64

    out_dir = tmp_path / "comic_out"
    mgr = PortalCacheManager(state_path=tmp_path / CACHE_STATE_FILENAME, allow_loopback_for_tests=True)
    mgr.update_settings(output_dir=str(out_dir), organize_by_section=True, comic_format="cbz", save_cover_sidecar=True)
    try:
        # 5a. CBZ format with 2-arg (progress_cb, cancel_check) fetcher returning (name, bytes)
        def _fetch_two_args(progress_cb, cancel_check):
            assert cancel_check() is False
            progress_cb(1, 2)
            progress_cb(2, 2)
            return [("001.jpg", jpg_bytes), ("002.png", png_bytes)]

        t_cbz, tag = mgr.enqueue_comic_chapter(
            source_key="webtoon",
            comic_id="c100",
            comic_title="Sample Comic",
            chapter_id="ch01",
            chapter_title="Episode 1",
            page_fetcher=_fetch_two_args,
            cover_fetcher=lambda: cover_bytes,
        )
        assert tag == "queued"
        assert t_cbz.task_id == "comic:webtoon:c100::ch01"
        assert t_cbz.item_id == "c100::ch01"
        assert t_cbz.title == "Sample Comic - Episode 1"

        done_cbz = _wait_for_status(mgr, t_cbz.task_id, {"completed"})
        cbz_path = Path(done_cbz.output_path)
        assert cbz_path.is_file() and cbz_path.suffix == ".cbz"
        assert cbz_path.parent == out_dir / SECTION_SUBFOLDERS["comic"] / "Sample Comic"
        with zipfile.ZipFile(cbz_path, "r") as zf:
            assert zf.testzip() is None
            assert zf.namelist() == ["001.jpg", "002.png"]
            assert zf.read("001.jpg") == jpg_bytes
            assert zf.read("002.png") == png_bytes
        assert page_names(cbz_path) == ["001.jpg", "002.png"]
        assert Path(done_cbz.cover_path).read_bytes() == cover_bytes
        assert mgr.find_cached_path("comic", "webtoon", "c100::ch01") == cbz_path

        # 5b. Folder format with 0-arg lambda returning list[bytes] (auto-named 001.jpg, 002.png)
        t_dir, _ = mgr.enqueue_comic_chapter(
            source_key="xkcd",
            comic_id="x1",
            comic_title="Folder Comic",
            chapter_id="ch02",
            chapter_title="Chapter Two",
            page_fetcher=lambda: [jpg_bytes, png_bytes],
            cover_fetcher=lambda: cover_bytes,
            comic_format="folder",
        )
        done_dir = _wait_for_status(mgr, t_dir.task_id, {"completed"})
        folder_path = Path(done_dir.output_path)
        assert folder_path.is_dir()
        assert page_names(folder_path) == ["001.jpg", "002.png"]
        assert (folder_path / "001.jpg").read_bytes() == jpg_bytes
        assert (folder_path / "002.png").read_bytes() == png_bytes
        # Cover sidecar sits beside the folder (not inside it) so page list stays pure
        assert Path(done_dir.cover_path).parent == folder_path.parent
        assert mgr.find_cached_path("comic", "xkcd", "x1::ch02") == folder_path

        # 5c. 1-arg (progress_cb) fetcher
        def _fetch_one_arg(progress_cb):
            progress_cb(1, 1)
            return [jpg_bytes]

        t_one, _ = mgr.enqueue_comic_chapter(
            source_key="mangadex",
            comic_id="m1",
            comic_title="OneArg",
            chapter_id="ch1",
            chapter_title="P1",
            page_fetcher=_fetch_one_arg,
        )
        done_one = _wait_for_status(mgr, t_one.task_id, {"completed"})
        assert done_one.done_units == 1 and done_one.total_units == 1

        # 5d. Empty page list rejection
        t_empty, _ = mgr.enqueue_comic_chapter(
            source_key="webtoon",
            comic_id="c100",
            comic_title="Empty Comic",
            chapter_id="ch99",
            chapter_title="Blank",
            page_fetcher=lambda: [],
        )
        failed = _wait_for_status(mgr, t_empty.task_id, {"failed"})
        assert failed.error == "未获取到任何漫画页面"
        assert mgr.is_cached("comic", "webtoon", "c100::ch99") is False
    finally:
        mgr.shutdown()


# ====================================================================== 6. Dedup, Remove, Clear, Retry & Listener Safety
def test_dedup_remove_clear_retry_and_listener_safety(
    tmp_path: Path, isolated_appdata: Path, http_server: _LocalTestServer
) -> None:
    video_bytes = b"\x00\x00\x00\x18ftypmp42" + b"Z" * 8192
    cover_bytes = b"\xff\xd8\xff\xe0" + b"C" * 512
    http_server.routes["/ops/v1.mp4"] = (200, {"Content-Type": "video/mp4"}, video_bytes)
    http_server.routes["/ops/v2.mp4"] = (200, {"Content-Type": "video/mp4"}, video_bytes)
    http_server.routes["/ops/v_fail.mp4"] = (200, {"Content-Type": "video/mp4"}, video_bytes)
    http_server.fail_once_paths.add("/ops/v_fail.mp4")

    reached = threading.Event()
    release = threading.Event()
    http_server.path_gate["/ops/v2.mp4"] = (reached, release)

    mgr = PortalCacheManager(state_path=tmp_path / CACHE_STATE_FILENAME, allow_loopback_for_tests=True)
    mgr.update_settings(output_dir=str(tmp_path / "ops_out"), save_cover_sidecar=True)

    seen_events: list[str] = []
    # Broken listener must be swallowed without impacting engine or sibling listeners
    mgr.add_listener(lambda ev, payload: (_ for _ in ()).throw(RuntimeError("listener crash")))
    unbind_good = mgr.add_listener(lambda ev, payload: seen_events.append(ev))

    try:
        # Enqueue v1 & finish
        t1, tag1 = mgr.enqueue_video(
            section_key="vhub",
            source_key="s",
            item_id="v1",
            title="Item 1",
            stream_url=f"{http_server.base_url}/ops/v1.mp4",
            cover_fetcher=lambda: cover_bytes,
        )
        assert tag1 == "queued"
        done1 = _wait_for_status(mgr, t1.task_id, {"completed"})
        assert "task_completed" in seen_events

        # Dedup -> already_cached
        _, tag_dup = mgr.enqueue_video(
            section_key="vhub",
            source_key="s",
            item_id="v1",
            title="Item 1",
            stream_url=f"{http_server.base_url}/ops/v1.mp4",
        )
        assert tag_dup == "already_cached"

        # Dedup with force=True -> requeued
        _, tag_force = mgr.enqueue_video(
            section_key="vhub",
            source_key="s",
            item_id="v1",
            title="Item 1",
            stream_url=f"{http_server.base_url}/ops/v1.mp4",
            cover_fetcher=lambda: cover_bytes,
            force=True,
        )
        assert tag_force == "requeued"
        done1 = _wait_for_status(mgr, t1.task_id, {"completed"})
        v1_out = Path(done1.output_path)
        v1_cov = Path(done1.cover_path)
        assert v1_out.is_file() and v1_cov.is_file()

        # Enqueue v2 (blocked) -> dedup returns already_queued
        t2, tag2 = mgr.enqueue_video(
            section_key="vhub",
            source_key="s",
            item_id="v2",
            title="Item 2",
            stream_url=f"{http_server.base_url}/ops/v2.mp4",
        )
        assert tag2 == "queued"
        assert reached.wait(timeout=5.0)
        _, tag2_dup = mgr.enqueue_video(
            section_key="vhub",
            source_key="s",
            item_id="v2",
            title="Item 2",
            stream_url=f"{http_server.base_url}/ops/v2.mp4",
        )
        assert tag2_dup == "already_queued"
        assert mgr.active_count() >= 1
        release.set()
        done2 = _wait_for_status(mgr, t2.task_id, {"completed"})
        v2_out = Path(done2.output_path)

        # Enqueue v_fail -> fails on 503 -> retry_all_failed succeeds
        tf, _ = mgr.enqueue_video(
            section_key="javdb",
            source_key="j1",
            item_id="vf",
            title="Flaky Item",
            stream_url=f"{http_server.base_url}/ops/v_fail.mp4",
        )
        failed = _wait_for_status(mgr, tf.task_id, {"failed"})
        assert "503" in failed.error
        assert len(mgr.list_tasks(status_filter="failed")) == 1
        assert len(mgr.list_tasks(section_key="javdb")) == 1
        assert mgr.retry_all_failed() == 1
        done_f = _wait_for_status(mgr, tf.task_id, {"completed"})
        assert Path(done_f.output_path).parent == tmp_path / "ops_out" / SECTION_SUBFOLDERS["javdb"]

        # remove_task(delete_files=False) keeps file on disk
        assert mgr.remove_task(t2.task_id, delete_files=False) is True
        assert mgr.get_task(t2.task_id) is None
        assert v2_out.is_file()

        # remove_task(delete_files=True) deletes output and cover sidecar
        assert mgr.remove_task(t1.task_id, delete_files=True) is True
        assert not v1_out.exists()
        assert not v1_cov.exists()

        # clear_completed(delete_files=True) clears remaining completed task
        cleared = mgr.clear_completed(delete_files=True)
        assert cleared == 1
        assert not Path(done_f.output_path).exists()
        assert mgr.list_tasks() == []

        unbind_good()
    finally:
        release.set()
        mgr.shutdown()


# ====================================================================== 7. SSRF, Secret Stripping, Filenames & Collision
def test_ssrf_rejection_secret_stripping_and_windows_filenames(
    tmp_path: Path, isolated_appdata: Path, http_server: _LocalTestServer
) -> None:
    # 7a. SSRF rejection when allow_loopback_for_tests=False
    strict_mgr = PortalCacheManager(state_path=tmp_path / "strict.json", allow_loopback_for_tests=False)
    try:
        bad_urls = [
            f"{http_server.base_url}/video.mp4",
            "http://localhost:8080/video.mp4",
            "http://192.168.1.10/video.mp4",
            "http://169.254.169.254/latest/meta-data",
            ("fi" + "le") + ":///c:/windows/win.ini",
        ]
        for bad in bad_urls:
            with pytest.raises(ValueError):
                strict_mgr.enqueue_video(
                    section_key="vhub",
                    source_key="s",
                    item_id="bad",
                    title="Bad URL",
                    stream_url=bad,
                )
    finally:
        strict_mgr.shutdown()

    # 7b. Even with allow_loopback_for_tests=True, non-HTTP schemes and private-IP redirects are rejected
    state_path = tmp_path / "sec_state.json"
    out_dir = tmp_path / "sec_out"
    mgr = PortalCacheManager(state_path=state_path, allow_loopback_for_tests=True)
    mgr.update_settings(output_dir=str(out_dir), save_cover_sidecar=False)
    try:
        for bad_scheme in (("fi" + "le") + ":///etc/passwd", ("ft" + "p") + "://127.0.0.1/v.mp4"):
            with pytest.raises(ValueError):
                mgr.enqueue_video(
                    section_key="vhub",
                    source_key="s",
                    item_id="bad_scheme",
                    title="Bad Scheme",
                    stream_url=bad_scheme,
                )

        # Redirect to private link-local IP fails SSRF check inside worker
        http_server.redirects["/ssrf/bounce"] = "http://169.254.169.254/meta"
        t_redir, _ = mgr.enqueue_video(
            section_key="vhub",
            source_key="s",
            item_id="redir_ssrf",
            title="Redirect SSRF",
            stream_url=f"{http_server.base_url}/ssrf/bounce",
        )
        failed_redir = _wait_for_status(mgr, t_redir.task_id, {"failed"})
        assert failed_redir.error

        # 7c. Secret header & URL query stripping on disk while active run sends real secrets
        video_bytes = b"\x00\x00\x00\x18ftypmp42" + b"S" * 4096
        http_server.routes["/secret/play.mp4"] = (200, {"Content-Type": "video/mp4"}, video_bytes)
        secret_headers = {
            "Authorization": "Bearer super_secret_auth_val",
            "Cookie": "sid=super_secret_cookie_val",
            "Token": "super_secret_token_val",
            "X-Token": "super_secret_xtoken_val",
            "X-Auth-Token": "super_secret_xauth_val",
            "Set-Cookie": "super_secret_setcookie_val",
            "User-Agent": "SafeAgent/1.0",
            "Referer": f"{http_server.base_url}/watch?token=ref_secret_val&page=2",
        }
        secret_url = (
            f"{http_server.base_url}/secret/play.mp4"
            "?token=url_secret_tok&sig=url_secret_sig&quality=1080"
        )
        t_sec, _ = mgr.enqueue_video(
            section_key="vhub",
            source_key="s",
            item_id="sec_item",
            title='CON: <>:"/\\|?* Reserved.. ',
            stream_url=secret_url,
            headers=secret_headers,
        )
        done_sec = _wait_for_status(mgr, t_sec.task_id, {"completed"})
        assert Path(done_sec.output_path).read_bytes() == video_bytes

        # Verify in-flight request carried the real credentials
        sec_reqs = [r for r in http_server.requests_log if r["path_only"] == "/secret/play.mp4"]
        assert sec_reqs
        req_hdrs = sec_reqs[0]["headers"]
        assert req_hdrs["authorization"] == "Bearer super_secret_auth_val"  # type: ignore[index]
        assert req_hdrs["cookie"] == "sid=super_secret_cookie_val"  # type: ignore[index]
        assert req_hdrs["x-auth-token"] == "super_secret_xauth_val"  # type: ignore[index]
        assert "url_secret_tok" in str(sec_reqs[0]["path"])

        # Verify db_cache_state.json on disk contains ZERO secret values
        disk_text = state_path.read_text(encoding="utf-8")
        for forbidden_val in (
            "super_secret_auth_val",
            "super_secret_cookie_val",
            "super_secret_token_val",
            "super_secret_xtoken_val",
            "super_secret_xauth_val",
            "super_secret_setcookie_val",
            "ref_secret_val",
            "url_secret_tok",
            "url_secret_sig",
        ):
            assert forbidden_val not in disk_text
        assert "SafeAgent/1.0" in disk_text
        assert "quality=1080" in disk_text

        # 7d. Windows reserved/illegal filename sanitization
        assert _sanitize_filename("CON") == "_CON"
        assert _sanitize_filename("nul.txt").startswith("_")
        assert _sanitize_filename("COM1") == "_COM1"
        assert _sanitize_filename("LPT9") == "_LPT9"
        cleaned = _sanitize_filename('a<b>c:d"e/f\\g|h?i*j\x01...')
        for ch in '<>:"/\\|?*\x01':
            assert ch not in cleaned
        assert not cleaned.endswith((".", " "))

        # 7e. Collision suffix avoids overwriting unrelated pre-existing file
        from cozone.core.db_cache_manager import _short_hash

        coll_tid = "vhub:s:coll_1"
        sec_folder = out_dir / SECTION_SUBFOLDERS["vhub"]
        sec_folder.mkdir(parents=True, exist_ok=True)
        existing_unrelated = sec_folder / f"CollisionTitle__{_short_hash(coll_tid)}.mp4"
        existing_unrelated.write_bytes(b"KEEP_ME_INTACT")

        t_col, _ = mgr.enqueue_video(
            section_key="vhub",
            source_key="s",
            item_id="coll_1",
            title="CollisionTitle",
            stream_url=f"{http_server.base_url}/secret/play.mp4",
        )
        done_col = _wait_for_status(mgr, t_col.task_id, {"completed"})
        assert Path(done_col.output_path) != existing_unrelated
        assert "(2)" in Path(done_col.output_path).name
        assert existing_unrelated.read_bytes() == b"KEEP_ME_INTACT"
        assert Path(done_col.output_path).read_bytes() == video_bytes
    finally:
        mgr.shutdown()


# ====================================================================== 8. Singleton Auto-Rebind & Clean Shutdown (0 Leaked Threads)
def test_shared_singleton_auto_rebind_and_zero_thread_leaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, http_server: _LocalTestServer
) -> None:
    app_a = tmp_path / "app_a"
    app_b = tmp_path / "app_b"
    app_a.mkdir()
    app_b.mkdir()

    reset_shared_portal_cache_manager()
    monkeypatch.setenv("APPDATA", str(app_a))
    m_a = shared_portal_cache_manager()
    assert m_a is shared_portal_cache_manager()
    assert m_a.state_path == Path(settings.app_dir()) / CACHE_STATE_FILENAME

    # Changing APPDATA -> settings.app_dir() changes -> singleton auto-rebinds!
    monkeypatch.setenv("APPDATA", str(app_b))
    m_b = shared_portal_cache_manager()
    assert m_b is not m_a
    assert m_b.state_path == Path(settings.app_dir()) / CACHE_STATE_FILENAME
    reset_shared_portal_cache_manager()

    # Shutdown cleanly interrupts active worker with 0 leaked worker/hls threads
    payload = b"X" * (128 * 1024)
    reached = threading.Event()
    release = threading.Event()
    http_server.routes["/slow/stream.mp4"] = (200, {"Content-Type": "video/mp4"}, payload)
    http_server.chunk_gate["/slow/stream.mp4"] = (16384, reached, release)

    mgr = PortalCacheManager(state_path=tmp_path / "shut.json", allow_loopback_for_tests=True)
    mgr.update_settings(output_dir=str(tmp_path / "shut_out"), save_cover_sidecar=False)
    try:
        t, _ = mgr.enqueue_video(
            section_key="vhub",
            source_key="s",
            item_id="slow1",
            title="Slow Shutdown",
            stream_url=f"{http_server.base_url}/slow/stream.mp4",
        )
        assert reached.wait(timeout=5.0)
        release.set()
        mgr.shutdown(timeout=2.0)
        # Idempotent second shutdown
        mgr.shutdown(timeout=2.0)
    finally:
        release.set()
        mgr.shutdown(timeout=2.0)

    leaked = [
        th.name
        for th in threading.enumerate()
        if th.is_alive() and (th.name.startswith("portal-cache-") or th.name.startswith("hls-"))
    ]
    assert leaked == []


# ====================================================================== 9. Extra Edge Cases: Cancel Cleanup, Bulk Controls, Fake FFmpeg, Playlist SSRF
def test_cancel_hls_cleanup_pause_resume_all_and_sorting(
    tmp_path: Path, isolated_appdata: Path, http_server: _LocalTestServer
) -> None:
    seg_bytes = b"\x47\x40\x00\x10" + (b"\x55" * 184) * 8
    http_server.routes["/cancel_hls/s0.ts"] = (200, {"Content-Type": "video/mp2t"}, seg_bytes)
    http_server.routes["/cancel_hls/s1.ts"] = (200, {"Content-Type": "video/mp2t"}, seg_bytes)
    m3u8 = b"#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:2.0,\ns0.ts\n#EXTINF:2.0,\ns1.ts\n#EXT-X-ENDLIST\n"
    http_server.routes["/cancel_hls/play.m3u8"] = (200, {"Content-Type": "application/vnd.apple.mpegurl"}, m3u8)

    s1_reached = threading.Event()
    s1_release = threading.Event()
    http_server.path_gate["/cancel_hls/s1.ts"] = (s1_reached, s1_release)

    out_dir = tmp_path / "cancel_out"
    # Fake non-existent ffmpeg path exercises graceful .ts fallback
    mgr = PortalCacheManager(
        state_path=tmp_path / CACHE_STATE_FILENAME,
        allow_loopback_for_tests=True,
        ffmpeg_exe=str(tmp_path / "missing_ffmpeg_bin.exe"),
    )
    mgr.update_settings(
        output_dir=str(out_dir),
        max_concurrent_tasks=1,
        segment_workers=1,
        remux_to_mp4=True,
        save_cover_sidecar=False,
    )
    try:
        t1, _ = mgr.enqueue_video(
            section_key="vhub",
            source_key="s",
            item_id="c1",
            title="Cancel HLS",
            stream_url=f"{http_server.base_url}/cancel_hls/play.m3u8",
        )
        t2, _ = mgr.enqueue_video(
            section_key="vhub",
            source_key="s",
            item_id="c2",
            title="Queued Second",
            stream_url=f"{http_server.base_url}/cancel_hls/play.m3u8",
        )
        assert s1_reached.wait(timeout=5.0)

        # pause_all pauses both running (t1) and queued (t2)
        paused_n = mgr.pause_all()
        assert paused_n == 2
        s1_release.set()
        _wait_worker_idle(mgr, t1.task_id)
        assert len(mgr.list_tasks(status_filter="paused")) == 2
        assert len(mgr.list_tasks(status_filter="active")) == 2

        # cancel_task removes _tmp_<hash> working directory on disk
        assert mgr.cancel_task(t1.task_id) is True
        sec_dir = out_dir / SECTION_SUBFOLDERS["vhub"]
        assert not list(sec_dir.glob("_tmp_*"))
        assert len(mgr.list_tasks(status_filter="canceled")) == 1

        # Remove gate, resume_all resumes t2, and fake ffmpeg cleanly falls back to .ts
        http_server.path_gate.pop("/cancel_hls/s1.ts", None)
        assert mgr.resume_all() == 1
        done2 = _wait_for_status(mgr, t2.task_id, {"completed"})
        out2 = Path(done2.output_path)
        assert out2.suffix == ".ts"
        assert out2.read_bytes() == seg_bytes * 2

        # Deleting cached file externally makes is_cached False and allows requeue without force
        out2.unlink()
        assert mgr.find_cached_path("vhub", "s", "c2") is None
        assert mgr.is_cached("vhub", "s", "c2") is False
        _, tag_re = mgr.enqueue_video(
            section_key="vhub",
            source_key="s",
            item_id="c2",
            title="Queued Second",
            stream_url=f"{http_server.base_url}/cancel_hls/play.m3u8",
        )
        assert tag_re == "requeued"
        _wait_for_status(mgr, t2.task_id, {"completed"})

        # retry_task works on canceled task too
        assert mgr.retry_task(t1.task_id) is True
        _wait_for_status(mgr, t1.task_id, {"completed"})
    finally:
        s1_release.set()
        mgr.shutdown()


def test_hls_playlist_ssrf_and_dataclass_roundtrip(
    tmp_path: Path, isolated_appdata: Path, http_server: _LocalTestServer
) -> None:
    # Playlist pointing a segment to link-local metadata IP must fail SSRF check
    evil_m3u8 = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXTINF:2.0,\n"
        "http://169.254.169.254/latest/meta-data\n"
        "#EXT-X-ENDLIST\n"
    ).encode("utf-8")
    http_server.routes["/evil/play.m3u8"] = (200, {"Content-Type": "application/vnd.apple.mpegurl"}, evil_m3u8)

    mgr = PortalCacheManager(state_path=tmp_path / CACHE_STATE_FILENAME, allow_loopback_for_tests=True)
    mgr.update_settings(output_dir=str(tmp_path / "evil_out"), save_cover_sidecar=False)
    try:
        t, _ = mgr.enqueue_video(
            section_key="vhub",
            source_key="s",
            item_id="evil_seg",
            title="Evil HLS",
            stream_url=f"{http_server.base_url}/evil/play.m3u8",
        )
        failed = _wait_for_status(mgr, t.task_id, {"failed"})
        assert failed.error
    finally:
        mgr.shutdown()

    # Dataclass to_dict / from_dict roundtrip and malformed input tolerance
    cfg = PortalCacheSettings.from_dict({"max_concurrent_tasks": "3", "segment_workers": 12, "comic_format": "folder"})
    assert PortalCacheSettings.from_dict(cfg.to_dict()) == cfg
    assert PortalCacheSettings.from_dict("not-a-dict") == PortalCacheSettings()

    task = PortalCacheTask(
        task_id="vhub:s:1",
        section_key="vhub",
        source_key="s",
        item_id="1",
        title="Demo",
        kind="video",
        status="completed",
        headers={"User-Agent": "UA"},
        done_units=5,
        total_units=5,
        bytes_written=1024,
        progress_pct=100.0,
    )
    assert PortalCacheTask.from_dict(task.to_dict()) == task
    fallback = PortalCacheTask.from_dict({"task_id": "x", "kind": "unknown", "status": "bogus", "bytes_written": -9})
    assert fallback.kind == "video"
    assert fallback.status == "paused"
    assert fallback.bytes_written == 0

