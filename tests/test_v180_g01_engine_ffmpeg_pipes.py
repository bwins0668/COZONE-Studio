"""v1.8.0 Group 01 regression tests: Engine atomic sidecar/commit, session lifecycle, FFmpeg stderr/zombie guard, and worker pipe closure."""
from __future__ import annotations

import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
import requests

from cozone.core import durable, post_process as PP, scheduler as S, worker_proc as WP
from cozone.core.models import LinkKind, TaskOptions, TaskSpec
from cozone.engines import (
    aliyun_engine,
    baidu_engine,
    base,
    bilibili_engine,
    common,
    ctfile_engine,
    lanzou_engine,
    netdisk,
    pan123_engine,
    quark_engine,
    web_content,
    xunlei_engine,
    youtube_engine,
)


def _busy_perm_error(path: Path | str = "busy") -> PermissionError:
    err = PermissionError(errno.EACCES, "Sharing violation", str(path))
    err.winerror = 32
    return err


class _QuietEmitter:
    def __init__(self) -> None:
        self.fail = 0
        self.ok = 0
        self.skip = 0
        self.logs: list[str] = []
        self.files: list[tuple[str, str, str]] = []
        self.control = SimpleNamespace(check=lambda: None, wait=lambda _t: False)

    def add_total(self, _n: int = 1) -> None:
        pass

    def bytes(self, _name: str, _done: int, _total: int | None) -> None:
        pass

    def log(self, msg: str, _level: str = "info") -> None:
        self.logs.append(msg)

    def warn(self, msg: str) -> None:
        self.logs.append(msg)

    def file(self, status: str, path: str, msg: str = "", **_kw) -> None:
        if status == "ok":
            self.ok += 1
        elif status == "skip":
            self.skip += 1
        else:
            self.fail += 1
        self.files.append((status, str(path), msg))


@pytest.fixture
def local_http_file():
    payload = b"COZONE-V180-G01-" * 4096  # 64 KiB

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args) -> None:
            pass

        def do_GET(self) -> None:
            rng = self.headers.get("Range")
            start, end = 0, len(payload) - 1
            if rng and rng.startswith("bytes="):
                s_raw, _, e_raw = rng[6:].partition("-")
                start = int(s_raw or 0)
                if e_raw:
                    end = min(int(e_raw), len(payload) - 1)
                body = payload[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
            else:
                body = payload
                self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", '"v180-etag"')
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/sample.bin", payload
    finally:
        srv.shutdown()
        srv.server_close()


# ===========================================================================
# 1. _ChunkMap 16-thread contention, PID/TID tmp_path, and monotonic anti-ABA
# ===========================================================================
def test_chunk_map_16_thread_concurrent_save_no_tmp_collision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(durable, "_sleep", lambda _s: None)
    chunk_size = 1024 * 1024
    total = 16 * chunk_size
    cmap = base._ChunkMap.build(0, total, 16, {"host": "127.0.0.1", "etag": "e1", "last_modified": None})
    assert isinstance(cmap._io_lock, type(threading.Lock()))
    assert cmap._seq == 0

    side = tmp_path / "archive.bin.part.json"
    seen_tmps: list[Path] = []
    seen_lock = threading.Lock()
    orig_tmp_path = durable.tmp_path

    def _spy_tmp_path(p):
        tp = orig_tmp_path(p)
        with seen_lock:
            seen_tmps.append(tp)
        return tp

    monkeypatch.setattr(durable, "tmp_path", _spy_tmp_path)

    barrier = threading.Barrier(16)
    rounds = 16
    block = b"x" * 1024
    errors: list[BaseException] = []

    def _worker(ci: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            for _ in range(rounds):
                cmap.advance(ci, block)
                cmap.save(side, force=True)
        except BaseException as exc:  # noqa: BLE001
            with seen_lock:
                errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,), daemon=True) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors
    assert side.is_file()
    assert not list(tmp_path.glob("*.tmp")), "no orphan .tmp files may remain"
    assert seen_tmps and all(str(os.getpid()) in p.name for p in seen_tmps)
    assert not any(p.name == "archive.bin.part.json.tmp" for p in seen_tmps)

    saved = json.loads(side.read_text("utf-8"))
    expected_done = 16 * rounds * len(block)
    assert sum(c[2] for c in saved["chunks"]) == expected_done
    assert cmap.done() == expected_done
    assert cmap._seq >= 16


def test_chunk_map_monotonic_seq_prevents_aba_rollback_and_cleans_tmp_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(durable, "_sleep", lambda _s: None)
    cmap = base._ChunkMap(2 * 1024 * 1024, [[0, 1024 * 1024, 0], [1024 * 1024, 2 * 1024 * 1024, 0]])
    side = tmp_path / "video.mp4.part.json"

    seq1_captured = threading.Event()
    allow_seq1_write = threading.Event()
    orig_write_side = cmap._write_side

    def _controlled_write_side(side_path: Path, text: str, seq: int) -> None:
        if seq == 1:
            seq1_captured.set()
            assert allow_seq1_write.wait(timeout=5.0)
        orig_write_side(side_path, text, seq)

    monkeypatch.setattr(cmap, "_write_side", _controlled_write_side)

    cmap.advance(0, b"a" * 1024)
    t1 = threading.Thread(target=cmap.save, args=(side,), kwargs={"force": True}, daemon=True)
    t1.start()
    assert seq1_captured.wait(timeout=5.0)

    # Thread 2 advances further and persists seq=2 before Thread 1 enters _io_lock.
    cmap.advance(1, b"b" * 4096)
    cmap.save(side, force=True)
    assert json.loads(side.read_text("utf-8"))["chunks"][1][2] == 4096

    allow_seq1_write.set()
    t1.join(timeout=5.0)

    # Stale seq=1 MUST NOT roll back seq=2 on disk.
    after = json.loads(side.read_text("utf-8"))
    assert after["chunks"][0][2] == 1024
    assert after["chunks"][1][2] == 4096

    # Verify failed _replace cleans up the PID/TID temp file.
    def _boom_replace(_src, _dst, *_a, **_kw):
        raise OSError(errno.EIO, "disk write error")

    monkeypatch.setattr(durable, "_replace", _boom_replace)
    assert base._write_side(side, '{"broken": false}') is False
    assert not list(tmp_path.glob("*.tmp"))


# ===========================================================================
# 2. _replace-before-_unlink in MediaDownloader._fetch & engine durable._replace
# ===========================================================================
def test_fetch_commits_replace_before_unlink_and_survives_transient_defender_lock(
    tmp_path: Path, local_http_file, monkeypatch: pytest.MonkeyPatch
) -> None:
    url, payload = local_http_file
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(durable, "_sleep", lambda _s: None)

    target = tmp_path / "movie.bin"
    part = tmp_path / "movie.bin.part"
    side = tmp_path / "movie.bin.part.json"

    orig_os_replace = os.replace
    target_attempts = [0]
    side_existed_during_replace: list[bool] = []

    def _flaky_os_replace(src, dst):
        if Path(dst) == target:
            side_existed_during_replace.append(side.exists())
            target_attempts[0] += 1
            if target_attempts[0] <= 2:
                raise _busy_perm_error(dst)
        return orig_os_replace(src, dst)

    monkeypatch.setattr(os, "replace", _flaky_os_replace)

    spec = TaskSpec(
        url=url,
        platform="bilibili",
        kind="single",
        out_dir=str(tmp_path),
        options=TaskOptions(timeout=5, chunks=1, file_workers=1),
    )
    dl = base.MediaDownloader(spec, _QuietEmitter(), retries=1)
    try:
        dl.fetch(url, target)
    finally:
        dl.close()

    assert target_attempts[0] == 3
    assert side_existed_during_replace == [True, True, True], "sidecar must still exist until _replace commits"
    assert target.read_bytes() == payload
    assert not part.exists()
    assert not side.exists()


def test_fetch_preserves_part_and_sidecar_when_final_replace_exhausts_retries(
    tmp_path: Path, local_http_file, monkeypatch: pytest.MonkeyPatch
) -> None:
    url, payload = local_http_file
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(durable, "_sleep", lambda _s: None)
    monkeypatch.setattr(base, "RETRY_BACKOFF_STEP", 0.0)

    target = tmp_path / "huge.bin"
    part = tmp_path / "huge.bin.part"
    side = tmp_path / "huge.bin.part.json"

    orig_os_replace = os.replace

    def _locked_target_replace(src, dst):
        if Path(dst) == target:
            raise _busy_perm_error(dst)
        return orig_os_replace(src, dst)

    monkeypatch.setattr(os, "replace", _locked_target_replace)

    spec = TaskSpec(
        url=url,
        platform="bilibili",
        kind="single",
        out_dir=str(tmp_path),
        options=TaskOptions(timeout=5, chunks=1, file_workers=1),
    )
    dl = base.MediaDownloader(spec, _QuietEmitter(), retries=1)
    try:
        with pytest.raises(PermissionError):
            dl.fetch(url, target)
    finally:
        dl.close()

    assert not target.exists()
    assert part.is_file() and part.read_bytes() == payload, "complete .part must never be deleted on lock failure"
    assert side.is_file() and json.loads(side.read_text("utf-8"))["total"] == len(payload)

    # Once Windows Defender releases the lock, retry commits cleanly from preserved .part + .part.json.
    monkeypatch.setattr(os, "replace", orig_os_replace)
    dl2 = base.MediaDownloader(spec, _QuietEmitter(), retries=1)
    try:
        dl2.fetch(url, target)
    finally:
        dl2.close()
    assert target.read_bytes() == payload
    assert not part.exists()
    assert not side.exists()


def test_engine_merge_and_single_stream_sites_use_durable_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(durable, "_sleep", lambda _s: None)
    orig_os_replace = os.replace
    flaky_targets: dict[Path, int] = {}

    def _once_busy_replace(src, dst):
        dst_p = Path(dst)
        cnt = flaky_targets.get(dst_p, 0)
        if dst_p in flaky_targets and cnt == 0:
            flaky_targets[dst_p] = 1
            raise _busy_perm_error(dst_p)
        flaky_targets[dst_p] = cnt + 1
        return orig_os_replace(src, dst)

    monkeypatch.setattr(os, "replace", _once_busy_replace)

    # 2a) common.merge_streams
    merged_out = tmp_path / "merged.mp4"
    flaky_targets[merged_out] = 0
    monkeypatch.setattr(
        common.subprocess,
        "run",
        lambda cmd, **_kw: (Path(cmd[-1]).write_bytes(b"mp4data"), SimpleNamespace(returncode=0, stderr=b""))[1],
    )
    in_v = tmp_path / "in.m4v"
    in_v.write_bytes(b"v")
    common.merge_streams("ffmpeg", [in_v], merged_out)
    assert merged_out.read_bytes() == b"mp4data" and flaky_targets[merged_out] == 2

    # 2b) common.download_dash (video-only path)
    dash_out = tmp_path / "dash_only.mp4"
    flaky_targets[dash_out] = 0
    fake_dl = SimpleNamespace(
        max_bytes=0,
        em=_QuietEmitter(),
        fetch=lambda _u, p, _h=None: Path(p).write_bytes(b"dashvideo"),
    )
    common.download_dash(fake_dl, None, "https://cdn.example/v.mp4", None, dash_out)
    assert dash_out.read_bytes() == b"dashvideo" and flaky_targets[dash_out] == 2

    # 2c) BilibiliEngine._fetch_video (single stream with matching suffix)
    bili_out = tmp_path / "bili_single.mp4"
    flaky_targets[bili_out] = 0
    bili = bilibili_engine.BilibiliEngine()
    bili.spec = TaskSpec(url="https://www.bilibili.com/video/BV1xx411c7mD", platform="bilibili", kind="single", out_dir=str(tmp_path))
    bili.em = _QuietEmitter()

    class _ImmediatePool:
        @staticmethod
        def submit(fn, *args, **kwargs):
            fut = base.Future()
            try:
                fut.set_result(fn(*args, **kwargs))
            except Exception as exc:  # noqa: BLE001
                fut.set_exception(exc)
            return fut

    bili._dl = SimpleNamespace(
        pool=_ImmediatePool(),
        fetch=lambda _urls, dst, _hdr: Path(dst).write_bytes(b"bilimp4"),
    )
    fake_yr = SimpleNamespace(
        max_bytes=0,
        ydl=SimpleNamespace(prepare_filename=lambda _info: str(bili_out)),
        note_quality=lambda _info: None,
        capped_by_size=lambda _info: None,
        report=lambda *_a, **_kw: None,
    )
    bili._fetch_video(fake_yr, {"url": "https://upos.example/v.mp4", "ext": "mp4", "format_id": "80", "protocol": "https"})
    assert bili_out.read_bytes() == b"bilimp4" and flaky_targets[bili_out] == 2

    # 2d) YouTubeEngine._fetch (single stream with matching suffix)
    yt_out = tmp_path / "yt_single.mp4"
    flaky_targets[yt_out] = 0
    yt = youtube_engine.YouTubeEngine()
    yt.spec = TaskSpec(url="https://www.youtube.com/watch?v=dQw4w9WgXcQ", platform="youtube", kind="single", out_dir=str(tmp_path))
    yt.em = _QuietEmitter()
    yt._dl = SimpleNamespace(
        pool=_ImmediatePool(),
        fetch=lambda _urls, dst, _hdr, _sz=None, refresh=None: Path(dst).write_bytes(b"ytmp4"),
    )
    yt._fetch(
        {"http_headers": {}},
        yt_out,
        [{"url": "https://rr1.googlevideo.com/videoplayback", "ext": "mp4", "format_id": "18"}],
        SimpleNamespace(hook=lambda _f: None),
    )
    assert yt_out.read_bytes() == b"ytmp4" and flaky_targets[yt_out] == 2


# ===========================================================================
# 3. MediaDownloader.close() ownership + ContentEngineBase & Netdisk engines
# ===========================================================================
def test_media_downloader_close_idempotent_and_session_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created_sessions: list[SimpleNamespace] = []

    def _fake_make_session(_spec, headers=None):
        s = SimpleNamespace(close_calls=0, headers=dict(headers or {}), proxies={})
        s.close = lambda: setattr(s, "close_calls", s.close_calls + 1)
        created_sessions.append(s)
        return s

    monkeypatch.setattr(base, "make_session", _fake_make_session)
    spec = TaskSpec(url="https://example.com/a", platform="sites", kind="single", out_dir=str(tmp_path))

    # Self-owned session: closed exactly once across repeated close() calls.
    dl_owned = base.MediaDownloader(spec, _QuietEmitter(), session=None)
    assert dl_owned._owns_session is True
    dl_owned.close()
    dl_owned.close()
    assert created_sessions[0].close_calls == 1
    assert dl_owned.pool._shutdown is True

    # Caller-supplied session: pool shuts down, external session stays open.
    ext_sess = _fake_make_session(spec)
    dl_borrowed = base.MediaDownloader(spec, _QuietEmitter(), session=ext_sess)
    assert dl_borrowed._owns_session is False
    dl_borrowed.close()
    dl_borrowed.close()
    assert ext_sess.close_calls == 0
    assert dl_borrowed.pool._shutdown is True


def test_content_engine_base_closes_session_and_downloader_on_all_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions: list[SimpleNamespace] = []
    downloaders: list[base.MediaDownloader] = []

    def _fake_make_session(_spec, headers=None):
        s = SimpleNamespace(closed=0, headers=dict(headers or {}), proxies={})
        s.close = lambda: setattr(s, "closed", s.closed + 1)
        sessions.append(s)
        return s

    orig_md = web_content.MediaDownloader

    def _spy_md(*args, **kwargs):
        inst = orig_md(*args, **kwargs)
        monkeypatch.setattr(inst, "add", lambda *_a, **_k: False)
        downloaders.append(inst)
        return inst

    monkeypatch.setattr(web_content, "make_session", _fake_make_session)
    monkeypatch.setattr(web_content, "MediaDownloader", _spy_md)

    class _DummyContentEngine(web_content.ContentEngineBase):
        key = "zhihu"
        label = "知乎"
        mode = "ok"

        def extract(self, session, spec, em):
            if self.mode == "boom":
                raise RuntimeError("extract failed")
            if self.mode == "empty":
                return web_content.ContentPageResult(title="Empty", author="A")
            return web_content.ContentPageResult(
                title="Post",
                author="Author",
                items=[web_content.ContentMediaItem(url="https://img.example/1.jpg", media_type="image")],
            )

    eng = _DummyContentEngine()
    spec = TaskSpec(url="https://www.zhihu.com/question/1", platform="zhihu", kind="single", out_dir=str(tmp_path))

    # Path 1: extract raises
    eng.mode = "boom"
    with pytest.raises(RuntimeError, match="extract failed"):
        eng.run(spec, _QuietEmitter())
    assert sessions[-1].closed == 1

    # Path 2: empty media early return
    eng.mode = "empty"
    eng.run(spec, _QuietEmitter())
    assert sessions[-1].closed == 1

    # Path 3: normal media download completion
    eng.mode = "ok"
    eng.run(spec, _QuietEmitter())
    assert sessions[-1].closed == 1
    assert downloaders[-1]._closed is True


def test_netdisk_engines_close_sessions_and_downloaders_on_early_error_and_rolling_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tracked_sessions: list[requests.Session] = []
    closed_sessions: list[requests.Session] = []
    tracked_downloaders: list[base.MediaDownloader] = []

    orig_session_cls = requests.Session

    class _TrackedSession(orig_session_cls):
        def __init__(self) -> None:
            super().__init__()
            self.close_count = 0
            tracked_sessions.append(self)

        def close(self) -> None:
            self.close_count += 1
            closed_sessions.append(self)
            super().close()

    def _tracked_make_session(_spec, headers=None):
        s = _TrackedSession()
        if headers:
            s.headers.update(headers)
        return s

    orig_md = base.MediaDownloader

    def _tracked_md(spec, em, session=None, retries=3):
        dl = orig_md(spec, em, session=session, retries=retries)
        monkeypatch.setattr(dl, "add", lambda *_a, **_k: False)
        monkeypatch.setattr(dl, "fetch", lambda *_a, **_k: None)
        tracked_downloaders.append(dl)
        return dl

    monkeypatch.setattr(requests, "Session", _TrackedSession)
    monkeypatch.setattr(base, "MediaDownloader", _tracked_md)
    for mod in (
        base,
        netdisk,
        aliyun_engine,
        baidu_engine,
        quark_engine,
        pan123_engine,
        ctfile_engine,
        xunlei_engine,
        lanzou_engine,
    ):
        if hasattr(mod, "make_session"):
            monkeypatch.setattr(mod, "make_session", _tracked_make_session)
    monkeypatch.setattr(lanzou_engine, "MediaDownloader", _tracked_md)
    monkeypatch.setattr(aliyun_engine, "read_login_meta", lambda _k: {})
    monkeypatch.setattr(aliyun_engine, "write_login_meta", lambda *_a, **_k: None)
    monkeypatch.setattr(pan123_engine, "read_login_meta", lambda _k: {})

    def _make_fake_resolver(files_to_return, *, fail_open: bool = False):
        class _FakeResolver:
            access_token = ""
            refresh_token = ""

            def __init__(self, http, *_a, **_kw) -> None:
                self.http = http
                self.closed = 0

            def open_session(self, _url: str, _pwd: str = ""):
                if fail_open:
                    raise RuntimeError("open_session boom")
                return netdisk.NetdiskSession(platform="test", share_id="sh1", title="ShareTitle", root_id="root")

            def list(self, _share, _dir_id: str = ""):
                return list(files_to_return)

            def download_link(self, _share, file: netdisk.NetdiskFile):
                return netdisk.NetdiskLink(url=f"https://cdn.example/{file.fid}", name=file.name, size=128)

            def cleanup(self, _tok: str) -> None:
                pass

            def close(self) -> None:
                self.closed += 1

        return _FakeResolver

    two_files = [
        netdisk.NetdiskFile(fid="f1", name="one.bin", size=128),
        netdisk.NetdiskFile(fid="f2", name="two.bin", size=128),
    ]

    import cozone.engines.aliyun as aliyun_mod
    import cozone.engines.baidu as baidu_mod
    import cozone.engines.ctfile as ctfile_mod
    import cozone.engines.lanzou as lanzou_mod
    import cozone.engines.pan123 as pan123_mod
    import cozone.engines.xunlei as xunlei_mod

    for mode in ("fail_open", "empty", "ok"):
        tracked_sessions.clear()
        tracked_downloaders.clear()
        files = [] if mode == "empty" else two_files
        res_cls = _make_fake_resolver(files, fail_open=(mode == "fail_open"))

        monkeypatch.setattr(aliyun_mod, "AliyunResolver", res_cls)
        monkeypatch.setattr(baidu_mod, "BaiduResolver", res_cls)
        monkeypatch.setattr(quark_engine, "QuarkFamilyResolver", res_cls)
        monkeypatch.setattr(pan123_mod, "Pan123Resolver", res_cls)
        monkeypatch.setattr(ctfile_mod, "CtFileResolver", res_cls)
        monkeypatch.setattr(xunlei_mod, "XunleiResolver", res_cls)
        monkeypatch.setattr(lanzou_mod, "LanzouResolver", res_cls)

        class _SampleGenericEngine(netdisk.GenericNetdiskEngine):
            key = "uc_generic_test"
            label = "通用网盘"

            def make_resolver(self, http):
                return res_cls(http)

        cases = [
            (_SampleGenericEngine(), "uc_generic_test", "https://drive.example/s/abc12345"),
            (aliyun_engine.AliyunEngine(), "aliyun", "https://www.alipan.com/s/abc12345678"),
            (baidu_engine.BaiduEngine(), "baidu", "https://pan.baidu.com/s/1abc12345678"),
            (quark_engine.QuarkEngine(), "quark", "https://pan.quark.cn/s/abc12345678"),
            (pan123_engine.Pan123Engine(), "pan123", "https://www.123pan.com/s/AbCd-1234"),
            (ctfile_engine.CtFileEngine(), "ctfile", "https://url99.ctfile.com/f/123456-789012"),
            (xunlei_engine.XunleiEngine(), "xunlei", "https://pan.xunlei.com/s/VNabc12345678"),
            (lanzou_engine.LanzouEngine(), "lanzou", "https://wwm.lanzoux.com/iabc12345"),
        ]

        for eng, platform, url in cases:
            before_sess = len(tracked_sessions)
            before_dl = len(tracked_downloaders)
            spec = TaskSpec(url=url, platform=platform, kind=LinkKind.SINGLE.value, out_dir=str(tmp_path / platform))
            if mode == "fail_open":
                with pytest.raises(RuntimeError, match="open_session boom"):
                    eng.run(spec, _QuietEmitter())
            else:
                eng.run(spec, _QuietEmitter())
            run_sessions = tracked_sessions[before_sess:]
            run_dls = tracked_downloaders[before_dl:]
            assert run_sessions, f"{platform} ({mode}) should allocate at least an API session"
            assert all(s.close_count >= 1 for s in run_sessions), f"{platform} ({mode}) leaked an open requests.Session"
            assert all(d._closed for d in run_dls), f"{platform} ({mode}) leaked an unclosed MediaDownloader"


# ===========================================================================
# 4. post_process: >128KB stderr drain, callback exception cleanup, embed_audio_metadata
# ===========================================================================
def test_run_ffmpeg_with_progress_drains_over_128kb_stderr_without_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_ff = tmp_path / "fake_ffmpeg_flood.py"
    fake_ff.write_text(
        "import sys\n"
        "assert '-nostdin' in sys.argv, f'missing -nostdin in {sys.argv}'\n"
        "assert '-progress' in sys.argv, f'missing -progress in {sys.argv}'\n"
        "assert sys.stdin.read() == '', 'stdin must be DEVNULL'\n"
        "# Write >192 KiB to stderr BEFORE emitting stdout progress lines.\n"
        "line = 'W' * 120 + '\\n'\n"
        "for i in range(1700):\n"
        "    sys.stderr.write(f'{i:04d}:{line}')\n"
        "sys.stderr.flush()\n"
        "sys.stdout.write('out_time_us=5000000\\nprogress=end\\n')\n"
        "sys.stdout.flush()\n",
        encoding="utf-8",
    )

    orig_popen = PP._popen_no_window
    seen_stdin_arg: list[object] = []

    def _redirect_fake_ffmpeg(cmd, *args, **kwargs):
        seen_stdin_arg.append(kwargs.get("stdin"))
        real_cmd = [sys.executable, str(fake_ff), *cmd[1:]]
        return orig_popen(real_cmd, *args, **kwargs)

    monkeypatch.setattr(PP, "_popen_no_window", _redirect_fake_ffmpeg)

    seen_progress: list[float] = []
    res = PP.run_ffmpeg_with_progress(
        ["fake-ffmpeg", "-i", "input.mkv", "output.mp4"],
        duration_s=10.0,
        progress_cb=seen_progress.append,
        timeout=10,
    )
    assert seen_stdin_arg == [subprocess.DEVNULL]
    assert res.returncode == 0
    assert seen_progress == [0.5, 1.0]
    err_lines = [ln for ln in res.stderr.splitlines() if ln]
    assert 0 < len(err_lines) <= 64, f"stderr tail deque must cap at 64 lines, got {len(err_lines)}"
    assert err_lines[-1].startswith("1699:")


def test_run_ffmpeg_with_progress_kills_child_and_closes_pipes_on_callback_error_and_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_procs: list[subprocess.Popen] = []
    orig_popen = PP._popen_no_window

    sleeper_py = tmp_path / "ff_sleeper.py"
    sleeper_py.write_text(
        "import sys, time\n"
        "sys.stdout.write('out_time_us=2000000\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    streamer_py = tmp_path / "ff_streamer.py"
    streamer_py.write_text(
        "import sys, time\n"
        "while True:\n"
        "    sys.stdout.write('out_time_us=1000000\\n')\n"
        "    sys.stdout.flush()\n"
        "    time.sleep(0.03)\n",
        encoding="utf-8",
    )

    def _spy_popen(cmd, *args, **kwargs):
        target_py = sleeper_py if cmd[0] == "ff-sleeper" else streamer_py
        p = orig_popen([sys.executable, str(target_py), *cmd[1:]], *args, **kwargs)
        captured_procs.append(p)
        return p

    monkeypatch.setattr(PP, "_popen_no_window", _spy_popen)

    # Case A: progress_cb raises ValueError (must NOT be swallowed, must kill sleeping child & close pipes)
    def _abort_cb(_frac: float) -> None:
        raise ValueError("user cancelled post-process")

    t0 = time.monotonic()
    with pytest.raises(ValueError, match="user cancelled post-process"):
        PP.run_ffmpeg_with_progress(
            ["ff-sleeper", "-i", "in.mkv", "out.mp4"],
            duration_s=10.0,
            progress_cb=_abort_cb,
            timeout=30,
        )
    assert time.monotonic() - t0 < 5.0
    proc_a = captured_procs[-1]
    assert proc_a.poll() is not None, "child process must be killed and reaped when progress_cb raises"
    assert proc_a.stdout is not None and proc_a.stdout.closed
    assert proc_a.stderr is not None and proc_a.stderr.closed

    # Case B: child streams stdout progress lines past timeout -> deadline inside stdout loop kills child
    t1 = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        PP.run_ffmpeg_with_progress(
            ["ff-streamer", "-i", "in.mkv", "out.mp4"],
            duration_s=10.0,
            progress_cb=lambda _f: None,
            timeout=0.25,
        )
    assert time.monotonic() - t1 < 5.0
    proc_b = captured_procs[-1]
    assert proc_b.poll() is not None, "child process must be killed on stdout-loop deadline expiry"
    assert proc_b.stdout is not None and proc_b.stdout.closed
    assert proc_b.stderr is not None and proc_b.stderr.closed


def test_embed_audio_metadata_uses_pid_tid_tmp_path_and_durable_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(durable, "_sleep", lambda _s: None)
    song = tmp_path / "track.mp3"
    song.write_bytes(b"ORIG-MP3")

    seen_cmds: list[list[str]] = []

    def _fake_run_ffmpeg(cmd, **_kwargs):
        seen_cmds.append(list(cmd))
        out_file = Path(cmd[-1])
        out_file.write_bytes(b"TAGGED-MP3")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(PP, "run_ffmpeg_with_progress", _fake_run_ffmpeg)

    orig_os_replace = os.replace
    replace_tries = [0]

    def _flaky_replace(src, dst):
        if Path(dst) == song:
            replace_tries[0] += 1
            if replace_tries[0] == 1:
                raise _busy_perm_error(dst)
        return orig_os_replace(src, dst)

    monkeypatch.setattr(os, "replace", _flaky_replace)

    res = PP.embed_audio_metadata(song, title="SongTitle", artist="Artist", ffmpeg_bin=__file__)
    assert res == song
    assert song.read_bytes() == b"TAGGED-MP3"
    assert replace_tries[0] == 2
    expected_tmp_name = durable.tmp_path(song).name
    assert Path(seen_cmds[0][-1]).name == expected_tmp_name
    assert not list(tmp_path.glob("*.tmp"))

    # Failure cleanup leaves original song untouched and removes temp file
    monkeypatch.setattr(
        PP,
        "run_ffmpeg_with_progress",
        lambda cmd, **_kw: (Path(cmd[-1]).write_bytes(b"PARTIAL"), subprocess.CompletedProcess(cmd, 1, "", "err"))[1],
    )
    with pytest.raises(RuntimeError, match="元数据写入失败"):
        PP.embed_audio_metadata(song, title="Broken", ffmpeg_bin=__file__)
    assert song.read_bytes() == b"TAGGED-MP3"
    assert not list(tmp_path.glob("*.tmp"))


# ===========================================================================
# 5. worker_proc.feed_spec & scheduler_runner._run_attempt pipe closure
# ===========================================================================
def test_feed_spec_closes_stdin_in_finally_when_not_keep_open() -> None:
    class _BrokenStdin:
        def __init__(self) -> None:
            self.closed = False

        def write(self, _b: bytes) -> int:
            raise BrokenPipeError("worker exited early")

        def flush(self) -> None:
            pass

        def close(self) -> None:
            self.closed = True

    short_proc = SimpleNamespace(stdin=_BrokenStdin())
    short_spec = TaskSpec(url="https://www.bilibili.com/video/BV1xx411c7mD", platform="bilibili", kind="single", out_dir="D:\\dl")
    with pytest.raises(BrokenPipeError):
        WP.feed_spec(short_proc, short_spec)
    assert short_proc.stdin.closed is True, "short-task stdin must be closed in finally even on BrokenPipeError"

    class _GoodStdin:
        def __init__(self) -> None:
            self.closed = False
            self.buf = b""

        def write(self, b: bytes) -> int:
            self.buf += b
            return len(b)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            self.closed = True

    long_proc = SimpleNamespace(stdin=_GoodStdin())
    long_spec = TaskSpec(url="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", platform="bt", kind="single", out_dir="D:\\dl")
    assert long_spec.platform in WP.LONG_PLATFORMS
    WP.feed_spec(long_proc, long_spec)
    assert long_proc.stdin.closed is False, "LONG_PLATFORMS stdin stays open until _run_attempt closes control"


def test_scheduler_run_attempt_closes_stdout_stderr_and_control_under_24_way_concurrency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _TrackStream:
        def __init__(self, lines: list[bytes] | None = None, *, fail_midway: bool = False) -> None:
            self._lines = list(lines or [])
            self._fail_midway = fail_midway
            self.closed = False
            self.buf = b""

        def write(self, b: bytes) -> int:
            self.buf += b
            return len(b)

        def flush(self) -> None:
            pass

        def __iter__(self):
            for ln in self._lines:
                yield ln
            if self._fail_midway:
                raise OSError("broken stdout pipe")

        def close(self) -> None:
            self.closed = True

    spawn_lock = threading.Lock()
    spawned: list[SimpleNamespace] = []

    def _fake_spawn_worker(_job, **_kwargs):
        with spawn_lock:
            idx = len(spawned)
            fail_this = (idx % 4 == 3)
            done_line = json.dumps({"t": "done", "incomplete": False}).encode("utf-8") + b"\n"
            p = SimpleNamespace(
                pid=90000 + idx,
                stdin=_TrackStream(),
                stdout=_TrackStream([] if fail_this else [done_line], fail_midway=fail_this),
                stderr=_TrackStream(),
                poll=lambda: 0,
                wait=lambda timeout=None: 0,
                kill=lambda: None,
            )
            spawned.append(p)
            return p

    monkeypatch.setattr(S, "spawn_worker", _fake_spawn_worker)
    monkeypatch.setattr(S, "_kill_tree", lambda _p: None)
    monkeypatch.setattr("cozone.core.bt_policy.require_download_supported", lambda _spec: None)

    out_dir = tmp_path / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    done_ev = threading.Event()
    tasks: list[S.TaskState] = []

    def _on_change(_st: S.TaskState) -> None:
        if tasks and all(not t.active for t in tasks):
            done_ev.set()

    sched = S.Scheduler(lambda: (24, {}), _on_change, auto_retry=lambda: 0)
    monkeypatch.setattr(sched, "_retire_bt", lambda _st: False)
    try:
        sched.set_paused(True)
        for i in range(24):
            if i % 3 == 0:
                spec = TaskSpec(
                    url=f"magnet:?xt=urn:btih:{i:040x}",
                    platform="bt",
                    kind="single",
                    out_dir=str(out_dir),
                )
            else:
                spec = TaskSpec(
                    url=f"https://www.bilibili.com/video/BV1xx411c7{i:02d}",
                    platform="bilibili",
                    kind="single",
                    out_dir=str(out_dir),
                )
            tasks.append(sched.add(spec))
        sched.set_paused(False)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not all(not t.active for t in tasks):
            done_ev.wait(timeout=0.2)
            done_ev.clear()
        assert all(not t.active for t in tasks)
    finally:
        sched.shutdown()

    assert len(spawned) == 24
    assert all(p.stdin.closed for p in spawned), "every worker stdin/control pipe must be closed"
    assert all(p.stdout.closed for p in spawned), "every worker stdout pipe must be closed"
    assert all(p.stderr.closed for p in spawned), "every worker stderr pipe must be closed"
