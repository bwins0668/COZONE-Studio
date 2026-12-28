"""v1.9.0 h01 regression tests: JobObject/Scheduler teardown, LAN server disconnect & DNS hardening,
PortalCacheManager FFmpeg 8 KiB stderr drain & durable replace, Netdisk FD/stream safety,
GlobalResumeHub/Diagnostics SQLite leak guards, and Engine session/downloader close_quietly lifecycle.
"""
from __future__ import annotations

import errno
import http.client
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace

import pytest
import requests

from cozone.core import (
    db_cache_manager as DCM,
    diagnostics as DIAG,
    durable,
    global_resume_hub as GRH,
    lan_remote as LR,
    netdisk_search_adapters as NSA,
    netdisk_search_store as NSS,
    scheduler as S,
    worker_proc as WP,
)
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import (
    base,
    bilibili_engine,
    huangguo,
    th_api,
    threads_engine,
    weibo_engine,
    x_engine,
)


def _busy_perm_error(path: Path | str = "busy") -> PermissionError:
    err = PermissionError(errno.EACCES, "Sharing violation", str(path))
    err.winerror = 32
    return err


class _QuietEmitter:
    def __init__(self) -> None:
        self.ok = 0
        self.skip = 0
        self.fail = 0
        self.logs: list[tuple[str, str]] = []
        self.files: list[tuple[str, str, str]] = []
        self.errors: list[str] = []
        self.incomplete: list[str] = []
        self.control = SimpleNamespace(check=lambda: None, wait=lambda _t: False, stopped=False)

    def log(self, msg: str, level: str = "info") -> None:
        self.logs.append((level, str(msg)))

    def warn(self, msg: str) -> None:
        self.log(msg, "warn")

    def add_total(self, _n: int = 1) -> None:
        pass

    def bytes(self, *_a, **_kw) -> None:
        pass

    def file(self, status: str, path: str, msg: str = "", **_kw) -> None:
        if status == "ok":
            self.ok += 1
        elif status == "skip":
            self.skip += 1
        else:
            self.fail += 1
        self.files.append((status, str(path), msg))

    def error(self, msg: str, **_kw) -> None:
        self.errors.append(str(msg))

    def mark_incomplete(self, reason: str = "") -> None:
        self.incomplete.append(str(reason))


# ===========================================================================
# 1. worker_proc._JobObject & scheduler.Scheduler loop join + job close
# ===========================================================================
def test_job_object_close_idempotent_and_del_closes_handle() -> None:
    job = WP._JobObject()
    closed_handles: list[int] = []
    if os.name == "nt" and job.handle:
        orig_k32 = job._k32
        orig_handle = job.handle

        class _SpyK32:
            def CloseHandle(self, h):  # noqa: N802
                closed_handles.append(int(h))
                return orig_k32.CloseHandle(h)

        job._k32 = _SpyK32()
        job.close()
        assert job.handle is None
        assert closed_handles == [int(orig_handle)]
        # Idempotent second close and __del__ must NOT invoke CloseHandle again
        job.close()
        job.__del__()
        assert closed_handles == [int(orig_handle)]
        assert job.assign(SimpleNamespace(_handle=1234)) is False
    else:
        # Synthetic handle verification on non-Windows or constrained environments
        fake_job = WP._JobObject()
        fake_job.handle = 98765
        fake_job._k32 = SimpleNamespace(CloseHandle=lambda h: closed_handles.append(int(h)))
        fake_job.close()
        fake_job.close()
        fake_job.__del__()
        assert fake_job.handle is None
        assert closed_handles == [98765]

    # __del__ closes an unclosed JobObject automatically
    job2 = WP._JobObject()
    del_closed: list[int] = []
    if os.name == "nt" and job2.handle:
        real_k32 = job2._k32
        h2 = int(job2.handle)
        job2._k32 = SimpleNamespace(
            CloseHandle=lambda h: (del_closed.append(int(h)), real_k32.CloseHandle(h))[1]
        )
        job2.__del__()
        assert del_closed == [h2]
        assert job2.handle is None


def test_scheduler_shutdown_joins_loop_thread_closes_job_and_tolerates_nothread_and_dummyjob(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sched = S.Scheduler(lambda: (2, {}), lambda _st: None)
    loop_t = sched._loop_thread
    assert isinstance(loop_t, threading.Thread)
    assert loop_t.is_alive()

    job_close_calls: list[int] = []
    orig_close = sched._job.close
    monkeypatch.setattr(sched._job, "close", lambda: (job_close_calls.append(1), orig_close())[1])

    sched.shutdown()
    assert not loop_t.is_alive(), "Scheduler.shutdown() must join _loop_thread"
    assert job_close_calls == [1]
    assert sched._job.handle is None

    # Compatibility with test_disk_model._NoThread (no is_alive / join) and _DummyJob (no close)
    class _NoThreadDouble:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None, name=None) -> None:
            self.target = target
            self.name = name

        def start(self) -> None:
            pass

    class _DummyJob:
        def assign(self, _proc) -> bool:
            return False

    monkeypatch.setattr(S.threading, "Thread", _NoThreadDouble)
    monkeypatch.setattr(S, "_JobObject", _DummyJob)
    sched_model = S.Scheduler(lambda: (2, {}), lambda _st: None)
    assert isinstance(sched_model._loop_thread, _NoThreadDouble)
    assert isinstance(sched_model._job, _DummyJob)
    # Must not raise AttributeError on missing is_alive/join/close or self-join
    sched_model.shutdown()
    sched_model._loop_thread = S.threading.current_thread()
    sched_model.shutdown()


# ===========================================================================
# 2. lan_remote._LanHTTPServer DNS bypass, disconnect suppression & /api/media safety
# ===========================================================================
def test_lan_http_server_bypasses_getfqdn_suppresses_disconnects_and_joins_on_stop(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _forbidden_getfqdn(*_a, **_kw) -> str:
        raise AssertionError("socket.getfqdn must never be called during LanRemoteServer.start()")

    monkeypatch.setattr(socket, "getfqdn", _forbidden_getfqdn)

    remote = LR.LanRemoteServer(
        bind_host="127.0.0.1",
        port=0,
        status_provider=lambda: {"running": 1, "queued": 0, "done": 2, "speed_text": "0 B/s", "paused": False},
    )
    url, pin = remote.start()
    srv = remote._server
    th = remote._thread
    try:
        assert url and len(pin) == 6
        assert isinstance(srv, LR._LanHTTPServer)
        assert srv.daemon_threads is True
        assert srv.block_on_close is False
        assert srv.server_name == "127.0.0.1"
        assert srv.server_port == remote.port
        assert th is not None and th.is_alive()

        # Verify handle_error quietly suppresses client disconnect exceptions
        for disc_exc in (
            BrokenPipeError("broken pipe"),
            ConnectionResetError("conn reset"),
            ConnectionAbortedError("conn aborted"),
        ):
            try:
                raise disc_exc
            except OSError:
                srv.handle_error(None, ("127.0.0.1", 55555))
        captured = capsys.readouterr()
        assert captured.err == "" and captured.out == ""

        # Non-disconnect error still delegates to super().handle_error
        try:
            raise RuntimeError("unexpected handler bug")
        except RuntimeError:
            srv.handle_error(None, ("127.0.0.1", 55555))
        captured_bug = capsys.readouterr()
        assert "unexpected handler bug" in (captured_bug.err + captured_bug.out)

        # Verify index and status endpoints respond cleanly
        r_idx = requests.get(f"http://127.0.0.1:{remote.port}/", timeout=3)
        assert r_idx.status_code == 200 and "手机遥控" in r_idx.text
        r_st = requests.get(
            f"http://127.0.0.1:{remote.port}/api/status",
            headers={"X-COZONE-Pin": pin},
            timeout=3,
        )
        assert r_st.status_code == 200 and r_st.json()["ok"] is True
    finally:
        remote.stop()

    assert th is not None and not th.is_alive(), "LanRemoteServer.stop() must join server thread"
    assert remote.running is False


def test_lan_media_opens_before_200_and_never_appends_json_404_on_midstream_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    media_root = tmp_path / "media"
    media_root.mkdir()
    clip = media_root / "sample.mp4"
    payload = b"M" * (256 * 1024)  # 256 KiB (> 64 KiB read buffer)
    clip.write_bytes(payload)

    remote = LR.LanRemoteServer(
        bind_host="127.0.0.1",
        port=0,
        media_root_provider=lambda: str(media_root),
    )
    _, pin = remote.start()
    try:
        # 2a) Normal full stream succeeds with exact Content-Length and bytes
        r_ok = requests.get(
            f"http://127.0.0.1:{remote.port}/api/media",
            params={"path": "sample.mp4"},
            headers={"X-COZONE-Pin": pin},
            timeout=5,
        )
        assert r_ok.status_code == 200
        assert int(r_ok.headers["Content-Length"]) == len(payload)
        assert r_ok.content == payload

        # 2b) Pre-header open() failure -> clean 404 JSON response (never partial 200)
        real_open = open

        def _deny_open(file, *args, **kwargs):
            if Path(file).resolve() == clip.resolve():
                raise PermissionError(errno.EACCES, "locked before headers")
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr("builtins.open", _deny_open)
        r_err = requests.get(
            f"http://127.0.0.1:{remote.port}/api/media",
            params={"path": "sample.mp4"},
            headers={"X-COZONE-Pin": pin},
            timeout=5,
        )
        monkeypatch.setattr("builtins.open", real_open)
        assert r_err.status_code == 404
        assert r_err.json() == {"ok": False, "error": "read_failed"}

        # 2c) Mid-stream read/write OSError AFTER 200 headers committed -> must NOT append JSON 404!
        class _FlakyMediaFile:
            def __init__(self, raw_fp) -> None:
                self._fp = raw_fp
                self._reads = 0

            def fileno(self) -> int:
                return self._fp.fileno()

            def read(self, n: int = -1) -> bytes:
                self._reads += 1
                if self._reads == 1:
                    return self._fp.read(n)
                raise OSError(errno.EIO, "simulated mid-stream read error")

            def __enter__(self):
                return self

            def __exit__(self, *exc) -> None:
                self._fp.close()

        def _flaky_open(file, *args, **kwargs):
            fp = real_open(file, *args, **kwargs)
            if Path(file).resolve() == clip.resolve():
                return _FlakyMediaFile(fp)
            return fp

        monkeypatch.setattr("builtins.open", _flaky_open)
        conn = http.client.HTTPConnection("127.0.0.1", remote.port, timeout=5)
        try:
            conn.request("GET", "/api/media?path=sample.mp4", headers={"X-COZONE-Pin": pin})
            resp = conn.getresponse()
            assert resp.status == 200
            raw_stream = resp.fp.read()
        finally:
            conn.close()
            monkeypatch.setattr("builtins.open", real_open)

        assert raw_stream == payload[:65536]
        assert b"read_failed" not in raw_stream
        assert b"HTTP/1." not in raw_stream

        # 2d) Abrupt TCP client reset mid-stream on /api/media, /, and /api/status leaves server healthy
        for req_path in (f"/api/media?path=sample.mp4&pin={pin}", "/", f"/api/status?pin={pin}"):
            with socket.create_connection(("127.0.0.1", remote.port), timeout=3) as sock:
                req_bytes = (
                    f"GET {req_path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
                ).encode("ascii")
                sock.sendall(req_bytes)
                _ = sock.recv(64)
                # Immediate abortive close while handler may still be writing body

        r_after = requests.get(
            f"http://127.0.0.1:{remote.port}/api/status",
            headers={"X-COZONE-Pin": pin},
            timeout=3,
        )
        assert r_after.status_code == 200 and r_after.json()["ok"] is True
    finally:
        remote.stop()


# ===========================================================================
# 3. db_cache_manager: FFmpeg 8 KiB stderr drain, _terminate_proc pipes, durable._replace
# ===========================================================================
def test_db_cache_ffmpeg_remux_drains_large_stderr_without_deadlock_and_preserves_aac_adtstoasc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_ffmpeg = tmp_path / "fake_ffmpeg_remux.py"
    fake_ffmpeg.write_text(
        "import pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "out_mp4 = pathlib.Path(args[-1])\n"
        "# Emit >192 KiB to stderr (exceeding Windows 4 KiB pipe buffer by 48x!)\n"
        "chunk = ('[mpegts @ 0000] non-fatal packet warning ' + 'X' * 80 + '\\n') * 1600\n"
        "sys.stderr.write(chunk)\n"
        "if 'aac_adtstoasc' not in args:\n"
        "    sys.stderr.write(\"Error: Malformed AAC bitstream detected: use 'aac_adtstoasc' filter\\n\")\n"
        "    sys.stderr.write('Conversion failed!\\n' * 25)\n"
        "    sys.stderr.flush()\n"
        "    sys.exit(1)\n"
        "sys.stderr.flush()\n"
        "out_mp4.write_bytes(b'\\x00\\x00\\x00\\x18ftypmp42REMUXED_OK')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )

    orig_popen = DCM.subprocess.Popen
    seen_cmds: list[list[str]] = []
    seen_procs: list[DCM.subprocess.Popen] = []

    def _redirect_popen(cmd, *args, **kwargs):
        seen_cmds.append(list(cmd))
        p = orig_popen([sys.executable, str(fake_ffmpeg), *cmd[1:]], *args, **kwargs)
        seen_procs.append(p)
        return p

    monkeypatch.setattr(DCM.subprocess, "Popen", _redirect_popen)

    mgr = DCM.PortalCacheManager(state_path=tmp_path / "state.json", allow_loopback_for_tests=True)
    try:
        with mgr._lock:
            mgr._tasks["vhub:s:1"] = DCM.PortalCacheTask(
                task_id="vhub:s:1",
                section_key="vhub",
                source_key="s",
                item_id="1",
                title="RemuxTest",
                kind="video",
                status="running",
            )
            mgr._runtime["vhub:s:1"] = DCM._TaskRuntime()
        concat_ts = tmp_path / "concat.ts"
        concat_ts.write_bytes(b"\x47" * 188)
        out_tmp_mp4 = tmp_path / "out.tmp.mp4"

        t0 = time.monotonic()
        ok = mgr._run_ffmpeg_remux("fake-ffmpeg.exe", concat_ts, out_tmp_mp4, "vhub:s:1", 0)
        elapsed = time.monotonic() - t0

        assert ok is True
        assert elapsed < 10.0
        assert len(seen_cmds) == 2
        assert "aac_adtstoasc" not in seen_cmds[0]
        assert "aac_adtstoasc" in seen_cmds[1]
        assert out_tmp_mp4.read_bytes() == b"\x00\x00\x00\x18ftypmp42REMUXED_OK"
        assert all(p.stderr is not None and p.stderr.closed for p in seen_procs)
    finally:
        mgr.shutdown()


def test_db_cache_terminate_proc_closes_all_pipes_in_finally() -> None:
    class _Pipe:
        def __init__(self, *, fail_close: bool = False) -> None:
            self.closed = False
            self._fail_close = fail_close

        def close(self) -> None:
            self.closed = True
            if self._fail_close:
                raise OSError("pipe already broken")

    p_in, p_out, p_err = _Pipe(fail_close=True), _Pipe(), _Pipe()
    killed = [False]

    def _wait(timeout=None):
        if not killed[0]:
            raise DCM.subprocess.TimeoutExpired(cmd="ffmpeg", timeout=timeout or 0.5)
        return 0

    proc = SimpleNamespace(
        stdin=p_in,
        stdout=p_out,
        stderr=p_err,
        poll=lambda: None,
        terminate=lambda: None,
        kill=lambda: killed.__setitem__(0, True),
        wait=_wait,
    )
    DCM.PortalCacheManager._terminate_proc(proc)
    assert killed[0] is True
    assert p_in.closed and p_out.closed and p_err.closed


def test_db_cache_hls_init_segment_and_raw_fallback_use_durable_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_v114_db_cache_manager import _LocalTestServer, _wait_for_status

    monkeypatch.setattr(durable, "_sleep", lambda _s: None)
    srv = _LocalTestServer()
    try:
        init_bytes = b"\x00\x00\x00\x14ftypisomINIT"
        seg0_bytes = b"SEGMENT_ZERO_PAYLOAD" * 16
        srv.routes["/fmp4/init.mp4"] = (200, {"Content-Type": "video/mp4"}, init_bytes)
        srv.routes["/fmp4/s0.m4s"] = (200, {"Content-Type": "video/mp4"}, seg0_bytes)
        m3u8 = (
            "#EXTM3U\n#EXT-X-VERSION:7\n"
            '#EXT-X-MAP:URI="init.mp4"\n'
            "#EXTINF:2.0,\ns0.m4s\n#EXT-X-ENDLIST\n"
        ).encode("utf-8")
        srv.routes["/fmp4/index.m3u8"] = (200, {"Content-Type": "application/vnd.apple.mpegurl"}, m3u8)

        orig_os_replace = os.replace
        transient_hits: dict[str, int] = {"init": 0, "seg": 0, "raw_tmp": 0}

        def _flaky_replace(src, dst):
            dst_name = Path(dst).name
            if dst_name == "init_000.seg" and transient_hits["init"] == 0:
                transient_hits["init"] += 1
                raise _busy_perm_error(dst)
            if dst_name == "000000.seg" and transient_hits["seg"] == 0:
                transient_hits["seg"] += 1
                raise _busy_perm_error(dst)
            if dst_name.startswith(".") and dst_name.endswith(".tmp.mp4") and transient_hits["raw_tmp"] == 0:
                transient_hits["raw_tmp"] += 1
                raise _busy_perm_error(dst)
            return orig_os_replace(src, dst)

        monkeypatch.setattr(os, "replace", _flaky_replace)

        mgr = DCM.PortalCacheManager(
            state_path=tmp_path / "hls_durable.json",
            allow_loopback_for_tests=True,
            ffmpeg_exe="",
        )
        mgr.update_settings(output_dir=str(tmp_path / "out"), remux_to_mp4=False, save_cover_sidecar=False)
        try:
            task, _ = mgr.enqueue_video(
                section_key="vhub",
                source_key="s",
                item_id="fmp4_1",
                title="Durable HLS",
                stream_url=f"{srv.base_url}/fmp4/index.m3u8",
            )
            done = _wait_for_status(mgr, task.task_id, {"completed"})
            assert Path(done.output_path).read_bytes() == init_bytes + seg0_bytes
            assert transient_hits == {"init": 1, "seg": 1, "raw_tmp": 1}
        finally:
            mgr.shutdown()
    finally:
        srv.close()


# ===========================================================================
# 4. netdisk_search_store double-close race & netdisk_search_adapters stream resp.close()
# ===========================================================================
def test_netdisk_store_atomic_write_never_double_closes_fd_when_fsync_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "netdisk_sources.json"
    os_close_calls: list[int] = []
    orig_os_close = os.close

    def _spy_os_close(fd: int) -> None:
        os_close_calls.append(fd)
        orig_os_close(fd)

    monkeypatch.setattr(NSS.os, "close", _spy_os_close)

    def _boom_fsync(_fd: int) -> None:
        raise OSError(errno.ENOSPC, "disk full during fsync")

    monkeypatch.setattr(NSS, "_fsync_strict", _boom_fsync)
    with pytest.raises(OSError, match="disk full during fsync"):
        NSS.atomic_write_validated_text(target, '{"ok": true}')

    # os.fdopen already took ownership and closed fd on context exit; finally MUST NOT call os.close(fd)!
    assert os_close_calls == []
    assert not list(tmp_path.glob("*.tmp"))

    # Conversely, if os.fdopen itself fails BEFORE taking ownership, finally MUST close fd once.
    def _boom_fdopen(_fd: int, *_a, **_kw):
        raise RuntimeError("fdopen failed before taking ownership")

    monkeypatch.setattr(NSS.os, "fdopen", _boom_fdopen)
    with pytest.raises(RuntimeError, match="fdopen failed"):
        NSS.atomic_write_validated_text(target, '{"ok": true}')
    assert len(os_close_calls) == 1
    assert not list(tmp_path.glob("*.tmp"))


def test_netdisk_adapters_default_http_request_closes_stream_response_on_body_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed_resps: list[int] = []

    class _FakeStreamResp:
        url = "https://pansou.example/api/search"
        status_code = 200
        headers = {"Content-Type": "application/json; charset=utf-8"}
        encoding = "utf-8"

        def close(self) -> None:
            closed_resps.append(1)

    class _FakeSess:
        trust_env = True

        def __enter__(self):
            return self

        def __exit__(self, *_a) -> None:
            pass

        def request(self, **_kw):
            assert _kw.get("stream") is True
            return _FakeStreamResp()

    monkeypatch.setattr(NSA.requests, "Session", _FakeSess)
    monkeypatch.setattr(NSA, "_is_private_or_loopback_host", lambda _u: False)

    def _boom_read(_resp):
        raise ValueError("response exceeded max body cap")

    monkeypatch.setattr(NSA, "_read_bounded_body", _boom_read)
    with pytest.raises(ValueError, match="exceeded max body cap"):
        NSA._http_fetch("https://pansou.example/api/search")
    assert closed_resps == [1], "stream=True response must be closed in finally when _read_bounded_body raises"


# ===========================================================================
# 5. global_resume_hub & diagnostics SQLite connection/cursor leak protection
# ===========================================================================
class _TrackedCursor:
    def __init__(self, real_cur: sqlite3.Cursor) -> None:
        self._cur = real_cur
        self.closed = False

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    def close(self) -> None:
        self.closed = True
        self._cur.close()


class _TrackedConnection:
    def __init__(self, real_conn: sqlite3.Connection, *, fail_on_sql: str = "") -> None:
        self._conn = real_conn
        self._fail_on_sql = fail_on_sql
        self.closed = False
        self.cursors: list[_TrackedCursor] = []

    @property
    def row_factory(self):
        return self._conn.row_factory

    @row_factory.setter
    def row_factory(self, val) -> None:
        self._conn.row_factory = val

    def execute(self, sql: str, params=()):
        if self._fail_on_sql and self._fail_on_sql in sql:
            raise sqlite3.OperationalError("database is locked during PRAGMA")
        cur = _TrackedCursor(self._conn.execute(sql, params) if params else self._conn.execute(sql))
        self.cursors.append(cur)
        return cur

    def close(self) -> None:
        self.closed = True
        self._conn.close()


def test_global_resume_hub_sqlite_closes_conn_on_pragma_failure_and_closes_all_cursors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cinema_db = tmp_path / GRH.CINEMA_DB_FILENAME
    with sqlite3.connect(str(cinema_db)) as c:
        c.execute(
            "CREATE TABLE watch_history (item_key TEXT, title TEXT, position_s REAL, duration_s REAL, updated_at REAL)"
        )
        c.execute("INSERT INTO watch_history VALUES ('k1', 'Sample Movie', 120.0, 3600.0, 1700000000.0)")
        c.commit()

    real_connect = sqlite3.connect
    tracked_conns: list[_TrackedConnection] = []
    fail_target = ["PRAGMA query_only=ON"]

    def _spy_connect(*args, **kwargs):
        tc = _TrackedConnection(real_connect(*args, **kwargs), fail_on_sql=fail_target[0])
        tracked_conns.append(tc)
        return tc

    monkeypatch.setattr(GRH.sqlite3, "connect", _spy_connect)

    # Case A: PRAGMA query_only=ON raises inside _open_readonly_sqlite_uri -> conn MUST be closed immediately!
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        GRH._open_readonly_sqlite_uri(cinema_db)
    assert len(tracked_conns) == 1
    assert tracked_conns[0].closed is True
    assert all(cur.closed for cur in tracked_conns[0].cursors)

    # Case B: Normal query closes all PRAGMA & SELECT cursors and connection
    tracked_conns.clear()
    fail_target[0] = ""
    hub = GRH.GlobalResumeHub(app_data_dir=tmp_path, local_data_dir=tmp_path, cache_ttl_s=0.0)
    entries = hub.list_cinema_recent(limit=3)
    assert len(entries) == 1 and entries[0].title == "Sample Movie"
    assert len(tracked_conns) == 1
    assert tracked_conns[0].closed is True
    assert tracked_conns[0].cursors and all(cur.closed for cur in tracked_conns[0].cursors)


def test_diagnostics_sqlite_helpers_close_conns_and_cursors_across_all_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    music_db = tmp_path / "music_library.db"
    with sqlite3.connect(str(music_db)) as c:
        c.execute("PRAGMA journal_mode=WAL")
        for tbl in DIAG._MUSIC_TASTE_REQUIRED_TABLES:
            c.execute(f"CREATE TABLE {tbl} (id INTEGER PRIMARY KEY)")
        c.commit()

    real_connect = sqlite3.connect
    tracked_conns: list[_TrackedConnection] = []
    fail_sql = [""]

    def _spy_connect(*args, **kwargs):
        tc = _TrackedConnection(real_connect(*args, **kwargs), fail_on_sql=fail_sql[0])
        tracked_conns.append(tc)
        return tc

    monkeypatch.setattr(DIAG.sqlite3, "connect", _spy_connect)

    # Normal runs of all 3 SQLite helpers
    qc, jmode = DIAG._inspect_sqlite_readonly(music_db)
    assert qc == "ok" and jmode in ("wal", "delete", "memory", "persist", "truncate", "")
    assert DIAG._inspect_music_taste_tables_readonly(music_db) is True
    cp_res = DIAG.checkpoint_subsystem_databases(tmp_path)
    assert cp_res["checked"] == 1 and cp_res["checkpointed"] == 1
    assert tracked_conns and all(tc.closed for tc in tracked_conns)
    assert all(cur.closed for tc in tracked_conns for cur in tc.cursors)

    # Injected PRAGMA failure in all 3 helpers MUST still close every connection and cursor
    tracked_conns.clear()
    fail_sql[0] = "PRAGMA quick_check"
    qc_err, _ = DIAG._inspect_sqlite_readonly(music_db)
    assert qc_err == "busy"
    assert DIAG._inspect_music_taste_tables_readonly(music_db) is False

    fail_sql[0] = "PRAGMA wal_checkpoint"
    cp_err = DIAG.checkpoint_subsystem_databases(tmp_path)
    assert cp_err["checked"] == 1 and cp_err["checkpointed"] == 0
    assert tracked_conns and all(tc.closed for tc in tracked_conns)
    assert all(cur.closed for tc in tracked_conns for cur in tc.cursors)


# ===========================================================================
# 6. Engines close_quietly lifecycle + FakeSession/FakeDownloader compatibility
# ===========================================================================
def test_close_quietly_compatible_with_fakes_without_close_and_swallows_close_exceptions() -> None:
    for mod in (bilibili_engine, weibo_engine, threads_engine, x_engine, huangguo):
        cq = mod.close_quietly
        # None, object without .close, and non-callable .close
        cq(None)
        cq(SimpleNamespace(files=[]))
        cq(SimpleNamespace(close="not-a-function"))

        # Normal .close() and raising .close()
        calls: list[int] = []
        cq(SimpleNamespace(close=lambda: calls.append(1)))
        assert calls == [1]

        def _boom() -> None:
            calls.append(2)
            raise RuntimeError("close error")

        cq(SimpleNamespace(close=_boom))
        assert calls == [1, 2]


def test_huangguo_resolve_playlist_closes_only_self_owned_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_sessions: list[SimpleNamespace] = []

    def _make_fake_session(*, status_code: int = 200, raise_exc: bool = False):
        class _Resp:
            def __init__(self) -> None:
                self.status_code = status_code
                self.closed = 0

            def json(self):
                return {"data": {"title": "第1集", "streams": {"main": "https://cdn.example/ep1.m3u8"}}}

            def close(self) -> None:
                self.closed += 1

        resp = _Resp()
        sess = SimpleNamespace(
            trust_env=True,
            proxies={},
            closed=0,
            resp=resp,
        )

        def _post(*_a, **_kw):
            if raise_exc:
                raise requests.ConnectionError("net down")
            return resp

        sess.post = _post
        sess.close = lambda: setattr(sess, "closed", sess.closed + 1)
        return sess

    # 6a) Self-owned session (session=None): closed on success AND on error
    monkeypatch.setattr(
        huangguo.requests,
        "Session",
        lambda: (created_sessions.append(_make_fake_session()), created_sessions[-1])[1],
    )
    title, main = huangguo.resolve_playlist("https://huangguoai.com/video/4808/", proxy="http://127.0.0.1:7890")
    assert title == "第1集" and main.endswith(".m3u8")
    assert created_sessions[-1].closed == 1
    assert created_sessions[-1].resp.closed == 1

    monkeypatch.setattr(
        huangguo.requests,
        "Session",
        lambda: (created_sessions.append(_make_fake_session(raise_exc=True)), created_sessions[-1])[1],
    )
    with pytest.raises(Exception):
        huangguo.resolve_playlist("https://huangguoai.com/video/4808/")
    assert created_sessions[-1].closed == 1

    # 6b) Caller-supplied session (session=ext_sess), including a FakeSession WITHOUT .close: NEVER closed!
    ext_sess = _make_fake_session()
    huangguo.resolve_playlist("https://huangguoai.com/video/4808/", session=ext_sess)
    assert ext_sess.closed == 0

    fake_sess_no_close = SimpleNamespace(
        post=lambda *_a, **_kw: SimpleNamespace(
            status_code=200,
            json=lambda: {"data": {"title": "第2集", "streams": {"main": "https://cdn.example/ep2.m3u8"}}},
        )
    )
    t2, _ = huangguo.resolve_playlist("https://huangguoai.com/video/4808/ep-2/", session=fake_sess_no_close)
    assert t2 == "第2集"


def test_social_and_bilibili_engines_close_sessions_and_downloaders_in_finally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for mod in (bilibili_engine, weibo_engine, threads_engine, x_engine):
        if hasattr(mod, "time"):
            monkeypatch.setattr(mod.time, "sleep", lambda _s: None, raising=False)

    created_sessions: list[requests.Session] = []
    created_dls: list[base.MediaDownloader] = []
    orig_session_cls = requests.Session
    orig_md_cls = base.MediaDownloader

    class _TrackedSession(orig_session_cls):
        def __init__(self) -> None:
            super().__init__()
            self.close_calls = 0
            created_sessions.append(self)

        def close(self) -> None:
            self.close_calls += 1
            super().close()

    def _make_tracked_session(responder):
        def _factory(_spec, headers=None):
            s = _TrackedSession()
            if headers:
                s.headers.update(headers)
            monkeypatch.setattr(s, "get", lambda url, **kw: responder("GET", url, kw))
            monkeypatch.setattr(s, "post", lambda url, **kw: responder("POST", url, kw))
            return s

        return _factory

    def _tracked_md(spec, em, session=None, retries=3):
        dl = orig_md_cls(spec, em, session=session, retries=retries)
        monkeypatch.setattr(dl, "add", lambda *_a, **_k: False)
        monkeypatch.setattr(dl, "fetch", lambda *_a, **_k: None)
        created_dls.append(dl)
        return dl

    def _json_resp(body: dict, status: int = 200, url: str = "https://example.com"):
        raw = json.dumps(body, ensure_ascii=False)
        return SimpleNamespace(
            status_code=status,
            url=url,
            text=raw,
            headers={"Content-Type": "application/json"},
            json=lambda: body,
            raise_for_status=lambda: (_ for _ in ()).throw(requests.HTTPError(f"HTTP {status}"))
            if status >= 400
            else None,
            close=lambda: None,
        )

    # 1) WeiboEngine (single success + single NeedLogin error)
    created_sessions.clear()
    created_dls.clear()

    def _weibo_responder(_method: str, url: str, _kw: dict):
        if "statuses/show" in url:
            return _json_resp(
                {
                    "ok": 1,
                    "idstr": "5000000000000001",
                    "created_at": "Mon Jan 01 12:00:00 +0800 2026",
                    "user": {"idstr": "12345", "screen_name": "WeiboTester"},
                    "pic_ids": ["abc123jpg"],
                    "pic_infos": {"abc123jpg": {"largest": {"url": "https://wx1.sinaimg.cn/large/abc123jpg.jpg"}}},
                },
                url=url,
            )
        return _json_resp({"ok": 0}, status=404, url=url)

    monkeypatch.setattr(weibo_engine, "make_session", _make_tracked_session(_weibo_responder))
    monkeypatch.setattr(weibo_engine, "MediaDownloader", _tracked_md)
    wb_spec = TaskSpec(
        url="https://weibo.com/12345/5000000000000001",
        platform="weibo",
        kind="single",
        out_dir=str(tmp_path / "wb"),
        options=TaskOptions(captions=False),
    )
    weibo_engine.WeiboEngine().run(wb_spec, _QuietEmitter())
    assert len(created_sessions) == 1 and created_sessions[0].close_calls >= 1
    assert len(created_dls) == 1 and created_dls[0]._closed is True

    # Error path in WeiboEngine also closes session
    created_sessions.clear()
    monkeypatch.setattr(
        weibo_engine,
        "make_session",
        _make_tracked_session(lambda _m, u, _k: _json_resp({"ok": 0}, url=u)),
    )
    with pytest.raises(Exception):
        weibo_engine.WeiboEngine().run(wb_spec, _QuietEmitter())
    assert len(created_sessions) == 1 and created_sessions[0].close_calls >= 1

    # 2) ThreadsEngine (single success + invalid-route PermanentError)
    created_sessions.clear()
    created_dls.clear()
    monkeypatch.setattr(threads_engine, "make_session", _make_tracked_session(lambda _m, u, _k: _json_resp({}, url=u)))
    monkeypatch.setattr(threads_engine, "MediaDownloader", _tracked_md)
    monkeypatch.setattr(
        th_api.Client,
        "get_page",
        lambda _self, url: ("<html></html>", url),
    )
    monkeypatch.setattr(
        th_api,
        "find_post",
        lambda _blobs, code: {
            "code": code,
            "pk": "111",
            "taken_at": 1700000000,
            "user": {"username": "th_user", "pk": "99"},
            "image_versions2": {"candidates": [{"url": "https://cdn.threads.net/1.jpg", "width": 800, "height": 800}]},
        },
    )
    th_spec = TaskSpec(
        url="https://www.threads.com/@th_user/post/C123456",
        platform="threads",
        kind="single",
        out_dir=str(tmp_path / "th"),
        options=TaskOptions(captions=False),
    )
    threads_engine.ThreadsEngine().run(th_spec, _QuietEmitter())
    assert len(created_sessions) == 1 and created_sessions[0].close_calls >= 1
    assert len(created_dls) == 1 and created_dls[0]._closed is True

    # 3) XEngine (_single syndication + _profile syndication fallback closing BOTH timeline & download sessions)
    created_sessions.clear()
    created_dls.clear()

    def _x_responder(_method: str, url: str, _kw: dict):
        if "tweet-result" in url:
            return _json_resp(
                {
                    "id_str": "1800000000000000001",
                    "created_at": "2026-01-02T00:00:00.000Z",
                    "text": "hello",
                    "user": {"screen_name": "xtester", "name": "XTester"},
                    "mediaDetails": [{"type": "photo", "media_url_https": "https://pbs.twimg.com/media/Abc.jpg"}],
                },
                url=url,
            )
        if "timeline-profile" in url:
            next_data = {
                "props": {
                    "pageProps": {
                        "timeline": {
                            "entries": [
                                {
                                    "content": {
                                        "tweet": {
                                            "id_str": "1800000000000000002",
                                            "created_at": "Fri Jan 02 00:00:00 +0000 2026",
                                            "full_text": "timeline post",
                                            "user": {"screen_name": "xtester", "name": "XTester"},
                                            "entities": {
                                                "media": [
                                                    {
                                                        "type": "photo",
                                                        "media_url_https": "https://pbs.twimg.com/media/Def.jpg",
                                                    }
                                                ]
                                            },
                                        }
                                    }
                                }
                            ]
                        }
                    }
                }
            }
            html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data)}</script>'
            return SimpleNamespace(status_code=200, text=html, close=lambda: None)
        return _json_resp({}, status=404, url=url)

    monkeypatch.setattr(x_engine, "make_session", _make_tracked_session(_x_responder))
    monkeypatch.setattr(x_engine, "MediaDownloader", _tracked_md)
    monkeypatch.setattr(x_engine, "run_gallery_dl", lambda *_a, **_kw: (_ for _ in ()).throw(x_engine.NeedLogin("guest blocked")))

    x_single_spec = TaskSpec(
        url="https://x.com/xtester/status/1800000000000000001",
        platform="x",
        kind="single",
        out_dir=str(tmp_path / "x"),
        options=TaskOptions(captions=False),
    )
    x_engine.XEngine().run(x_single_spec, _QuietEmitter())
    assert len(created_sessions) == 1 and created_sessions[0].close_calls >= 1
    assert len(created_dls) == 1 and created_dls[0]._closed is True

    created_sessions.clear()
    created_dls.clear()
    x_prof_spec = TaskSpec(
        url="https://x.com/xtester",
        platform="x",
        kind="profile",
        out_dir=str(tmp_path / "x_prof"),
        options=TaskOptions(captions=False),
    )
    x_engine.XEngine().run(x_prof_spec, _QuietEmitter())
    assert len(created_sessions) == 2 and all(s.close_calls >= 1 for s in created_sessions)
    assert len(created_dls) == 1 and created_dls[0]._closed is True

    # 4) BilibiliEngine (covers mode + CDN downloader + error path closes API session, CDN sessions & downloaders)
    created_sessions.clear()
    created_dls.clear()

    def _bili_responder(_method: str, url: str, _kw: dict):
        if "/x/web-interface/view" in url:
            return _json_resp(
                {
                    "code": 0,
                    "data": {
                        "bvid": "BV1xx411c7mD",
                        "title": "DemoVideo",
                        "pubdate": 1700000000,
                        "pic": "https://i0.hdslb.com/bfs/archive/cover.jpg",
                        "owner": {"mid": 42, "name": "BiliTester"},
                    },
                },
                url=url,
            )
        return _json_resp({"code": 0, "data": {}}, url=url)

    monkeypatch.setattr(bilibili_engine, "make_session", _make_tracked_session(_bili_responder))
    monkeypatch.setattr(bilibili_engine, "MediaDownloader", _tracked_md)
    bili_cover_spec = TaskSpec(
        url="https://www.bilibili.com/video/BV1xx411c7mD",
        platform="bilibili",
        kind="single",
        out_dir=str(tmp_path / "bili"),
        options=TaskOptions(videos=False, images=True, captions=False),
    )
    eng = bilibili_engine.BilibiliEngine()
    eng.run(bili_cover_spec, _QuietEmitter())
    assert created_sessions and all(s.close_calls >= 1 for s in created_sessions)
    assert created_dls and all(d._closed for d in created_dls)

    # Also verify _downloader() + _cdn_session() cleanup through _close_resources()
    created_sessions.clear()
    created_dls.clear()
    eng2 = bilibili_engine.BilibiliEngine()
    eng2.spec = TaskSpec(
        url="https://www.bilibili.com/video/BV1xx411c7mD",
        platform="bilibili",
        kind="single",
        out_dir=str(tmp_path / "bili2"),
    )
    eng2.em = _QuietEmitter()
    eng2.api = bilibili_engine.BiliApi(eng2.spec, eng2.em)
    _ = eng2._downloader()
    eng2._close_resources()
    assert len(created_sessions) == 2 and all(s.close_calls >= 1 for s in created_sessions)
    assert len(created_dls) == 1 and created_dls[0]._closed is True
