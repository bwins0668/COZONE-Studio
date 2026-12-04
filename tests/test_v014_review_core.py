"""v0.14 pre-release review, core fixes, offline.

* core-3: an updated yt-dlp (a kernel update, e.g. one v0.13 installed) whose ejs is not the bundled one says to use
  内核更新 / 恢复内置版本 - never 「请重新安装 OmniGrab」, which keeps that kernel - in 设置 → YouTube and as the task's
  error (before any request).
* core-4: a single B站 / YouTube video's progress bar counts its video and audio streams together, never falls back
  within an attempt (it jumped between the streams and fell to 0 % at each stream's end and during the merge), and
  「剩余」 is what is left of both.
* core-5: the chunk table is written before the .part gets its full length; a chunk table that does not fit its
  .part and a single-stream .part that cannot hold what it claims are started over - never renamed as complete with
  zeros after the prefix.
* core-6: THIRD_PARTY_NOTICES names what deno.exe embeds (V8, TypeScript, ICU data, Rust crates) with their notices.
"""
from __future__ import annotations

import hashlib
import io
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import yt_local as YT
from cozone.core import scheduler as S
from cozone.core import task_state as TS
from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base
from cozone.engines import js_runtime as JR

MB = 1024 * 1024
REAL_STATUS = JR.runtime_status


# ====================================================================== core-3: an unpaired updated kernel
@pytest.fixture
def unpaired(monkeypatch):
    """The bundled ejs against a yt-dlp that pairs with another one (vendor VERSION 0.9.0, as an overlay v0.13
    installed): ``ejs_problem`` says 不配套."""
    from yt_dlp.extractor.youtube.jsc._builtin.vendor import _info as vendor_info

    monkeypatch.setattr(vendor_info, "VERSION", "0.9.0")
    assert JR.ejs_problem().startswith("YouTube 解题脚本 yt-dlp-ejs ") and "不配套" in JR.ejs_problem()


def test_an_updated_kernel_without_its_ejs_names_the_kernel_update(unpaired, monkeypatch):
    if not JR.deno_path():
        pytest.skip("this venv has no deno")
    monkeypatch.setattr(JR, "updated_kernel", lambda: True)
    st = JR.runtime_status()
    assert st["ok"] is False and st["note"] == JR.UNPAIRED
    assert JR.REINSTALL not in st["note"] and "内核更新" in st["note"] and "恢复内置版本" in st["note"]
    assert set(st) == {"runtime", "version", "path", "ejs", "ok", "note"}
    from cozone.gui.settings_dialog import yt_solver_text

    assert yt_solver_text() == ("YouTube 解题器不可用：" + JR.UNPAIRED, False)
    # the bundled kernel itself: still 「请重新安装 OmniGrab」 (a broken install)
    monkeypatch.setattr(JR, "updated_kernel", lambda: False)
    assert JR.runtime_status()["note"].endswith(JR.REINSTALL)


def test_updated_kernel_reads_the_update_record(monkeypatch):
    from cozone.core import updater

    monkeypatch.setattr(updater, "recorded_dirs", lambda: {"yt_dlp": "x"})
    assert JR.updated_kernel() is True
    monkeypatch.setattr(updater, "recorded_dirs", lambda: {"gallery_dl": "x"})
    assert JR.updated_kernel() is False


def test_a_youtube_task_with_an_unpaired_kernel_stops_before_any_request(unpaired, monkeypatch, og_tmp, fresh_appdata):
    if not JR.deno_path():
        pytest.skip("this venv has no deno")
    w = YT.World(monkeypatch, og_tmp)
    try:
        monkeypatch.setattr(JR, "updated_kernel", lambda: True)
        monkeypatch.setattr(JR, "runtime_status", REAL_STATUS)          # (World fakes a working solver)
        w.video("unpaired001")
        r = w.run(YT.WATCH.format(id="unpaired001"))
        assert [(e["kind"], e["msg"]) for e in r.errors] == [
            ("permanent", f"{JR.SOLVER_UNPAIRED}\n{JR.UNPAIRED}")], r.errors
        assert w.fake.calls == [] and w.gv.gets() == []
    finally:
        w.close()


# ====================================================================== core-4: the bar of a single video
def _video_task() -> TS.TaskState:
    st = TS.TaskState(TaskSpec(url="https://www.youtube.com/watch?v=dQw4w9WgXcQ", platform="youtube", kind="single",
                               out_dir="."))
    st.status, st.total = S.RUNNING, 1
    return st


def _bytes(sch, st, name: str, done: int, total: int) -> None:
    st.cur_name, st.cur_done, st.cur_total = name, done, total
    sch._track_bytes(st, {"t": "bytes", "name": name, "done": done, "total": total})


@pytest.fixture
def sch():
    s = S.Scheduler(lambda: (1, {}), lambda st: None)
    yield s
    s.shutdown()


def test_the_bar_of_a_video_and_its_audio_never_falls_back(sch):
    """dash_progress: 13 %, 89 %, 0 % (audio done), 92 %, 0 % (video done / merge) - one bar for both streams now."""
    st = _video_task()
    seq = [("v.f137.mp4", 10, 48), ("v.f140.m4a", 3.5, 7), ("v.f140.m4a", 7, 7), ("v.f137.mp4", 44, 48),
           ("v.f137.mp4", 48, 48)]
    seen = []
    for name, done, total in seq:
        _bytes(sch, st, name, int(done * MB), total * MB)
        seen.append(st.display_progress())
    assert seen == sorted(seen) and seen[0] > 0, seen
    assert seen[0] == pytest.approx(10 / 48) and seen[1] == pytest.approx(13.5 / 55)
    assert seen[-1] == pytest.approx(TS.SHARE_MAX), "both streams done, the merge running: just below a whole file"
    st.cur_total = None                                    # (the merge: no bytes events)
    assert st.display_progress() == seen[-1]
    st.ok = 1                                              # the file event
    st.end_streams("v.mp4")
    assert st.display_progress() == 1.0 and st._file_totals == {}


def test_the_time_left_counts_both_streams(sch):
    from cozone.gui.task_model import ETA_MIN_BYTES, _web_info_text

    st = _video_task()
    _bytes(sch, st, "v.f137.mp4", 100 * MB, 200 * MB)
    _bytes(sch, st, "v.f140.m4a", 10 * MB, 20 * MB)
    assert 200 * MB >= ETA_MIN_BYTES
    st.speed, st.last_bytes_at = 10 * MB, __import__("time").monotonic()
    assert st.inflight() == (110 * MB, 220 * MB)
    assert _web_info_text(st).endswith("· 剩余 11 秒"), _web_info_text(st)       # 110 MB left at 10 MB/s


def test_a_file_event_ends_the_running_share_through_the_scheduler(monkeypatch, fresh_appdata):
    """The real ``Scheduler._run`` with a scripted worker: the streams of the merged file leave the share at its file
    event (their names are not the file's), the next file starts from there."""
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    monkeypatch.setattr(S, "net_reachable", lambda target: True)
    s = S.Scheduler(lambda: (6, {}), lambda st: None, auto_retry=lambda: 0)
    try:
        st = s.add(TaskSpec(url="https://www.bilibili.com/video/BV1xx411c7mD", platform="bilibili", kind="single",
                            out_dir="."))
        st.status = S.RUNNING
        samples = []
        evs = [{"t": "total", "n": 2},
               {"t": "bytes", "name": "a.fv.m4v", "done": 40 * MB, "total": 40 * MB},
               {"t": "bytes", "name": "a.fa.m4a", "done": 8 * MB, "total": 8 * MB},
               {"t": "file", "status": "ok", "path": "D:\\dl\\bilibili\\up\\a.mp4", "msg": ""},
               {"t": "bytes", "name": "b.fv.m4v", "done": 10 * MB, "total": 40 * MB},
               {"t": "done", "ok": 1, "skip": 0, "fail": 0, "incomplete": False}]

        def events(proc):
            for e in evs:
                yield dict(e)
                samples.append((st.display_progress(), dict(st._file_totals)))

        class Proc:
            pid, returncode = 0, 0

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        monkeypatch.setattr(S, "spawn_worker", lambda job=None: Proc())
        monkeypatch.setattr(S, "feed_spec", lambda proc, spec: None)
        monkeypatch.setattr(S, "iter_events", events)
        s._run(st)
        bars = [b for b, _ in samples]
        assert bars[3] == pytest.approx(0.5) and samples[3][1] == {}, samples[3]
        assert bars[4] == pytest.approx((1 + 10 / 40) / 2) and bars == sorted(bars[:5]) + bars[5:], bars
    finally:
        s.shutdown()


def test_a_new_attempt_starts_its_bar_again(sch):
    st = _video_task()
    _bytes(sch, st, "v.f137.mp4", 40 * MB, 48 * MB)
    assert st.display_progress() > 0.8
    sch._requeue(st, keep_logs=False)
    st.status, st.total = S.RUNNING, 1
    assert st.display_progress() == 0.0 and st._file_totals == {} and not st._tracked


# ====================================================================== core-5: preallocation and the chunk table
DATA = os.urandom(24 * MB)


@pytest.fixture(scope="module")
def big_server():
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            rng = self.headers.get("Range")
            start, end = 0, len(DATA) - 1
            if rng:
                a, _, b = rng.split("=", 1)[1].partition("-")
                start = int(a)
                if start >= len(DATA):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{len(DATA)}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                end = min(int(b), len(DATA) - 1) if b else len(DATA) - 1
            body = DATA[start:end + 1]
            self.send_response(206 if rng else 200)
            if rng:
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(DATA)}")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", '"big"')
            self.end_headers()
            try:
                for i in range(0, len(body), 256 * 1024):
                    self.wfile.write(body[i:i + 256 * 1024])
            except OSError:
                pass

    class Quiet(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            pass                                # (a client closing a range early is expected)

    srv = Quiet(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/big.mp4"
    srv.shutdown()


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(base, "DRY_RUN", False)
    monkeypatch.setattr(base, "RETRY_BACKOFF_STEP", 0.02)
    monkeypatch.setattr(base, "RETRY_BACKOFF_MAX", 0.05)


def _downloader(out: Path, chunks: int = 4) -> base.MediaDownloader:
    spec = TaskSpec(url="https://www.bilibili.com/video/BV1xx411c7mD", platform="bilibili", kind="single",
                    out_dir=str(out), options=TaskOptions(file_workers=1, chunks=chunks, timeout=10, sleep=0))
    return base.MediaDownloader(spec, Emitter(io.StringIO()))


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_the_chunk_table_is_saved_before_the_part_gets_its_full_length(og_tmp, big_server, offline, monkeypatch):
    seen = []
    real = base._ChunkMap.save

    def save(self, side, force=False, fsync_fd=None):
        part = side.with_name(side.name[:-len(".json")])
        seen.append(part.stat().st_size if part.exists() else 0)
        return real(self, side, force, fsync_fd)

    monkeypatch.setattr(base._ChunkMap, "save", save)
    dl = _downloader(og_tmp)
    p = og_tmp / "v" / "big.mp4"
    dl.fetch(big_server, p)
    dl.pool.shutdown(wait=True)
    assert _sha(p) == hashlib.sha256(DATA).hexdigest()
    assert seen and seen[0] < len(DATA), "the first table went to disk before the preallocation"


def _single_sidecar(part: Path) -> None:
    import json

    part.with_name(part.name + ".json").write_text(json.dumps({"total": len(DATA), "host": "127.0.0.1", "etag": "big",
                                                               "last_modified": None}), "utf-8")


@pytest.mark.parametrize("how", ["zeros", "sparse"])
def test_a_full_length_part_of_a_killed_chunked_attempt_is_started_over(og_tmp, big_server, offline, how):
    """prealloc_crash: a single-stream attempt left 10 MB and its sidecar, the chunked attempt was killed between its
    preallocation and its table: the .part is full length - renamed as complete, zeros after 10 MB."""
    p = og_tmp / "v" / "big.mp4"
    part = p.with_name(p.name + ".part")
    part.parent.mkdir(parents=True)
    with open(part, "wb") as f:
        f.write(DATA[:10 * MB])
        if how == "sparse":
            assert base.preallocate(f, len(DATA), base.sparse_capable(part)), "this volume makes sparse files"
        else:
            f.truncate(len(DATA))
    _single_sidecar(part)
    dl = _downloader(og_tmp)
    dl.fetch(big_server, p)
    dl.pool.shutdown(wait=True)
    assert _sha(p) == hashlib.sha256(DATA).hexdigest()


def test_a_chunk_table_that_cannot_be_read_is_never_resumed_as_one_stream(og_tmp, big_server, offline, monkeypatch):
    p = og_tmp / "v" / "big.mp4"
    p.parent.mkdir(parents=True)
    dl = _downloader(og_tmp)
    real_chunked = base.MediaDownloader._chunked

    class Killed(BaseException):
        pass

    def chunked(self, *a, **k):
        raise Killed()                                   # (killed right after the table and the preallocation)

    monkeypatch.setattr(base.MediaDownloader, "_chunked", chunked)
    with pytest.raises(Killed):
        dl._fetch([big_server], p, {}, None, object())
    part = p.with_name(p.name + ".part")
    assert part.stat().st_size == len(DATA) and '"chunks"' in part.with_name(part.name + ".json").read_text("utf-8")
    monkeypatch.setattr(base.MediaDownloader, "_chunked", real_chunked)
    monkeypatch.setattr(base._ChunkMap, "load", classmethod(lambda cls, info, part: None))      # (an OSError, say)
    dl2 = _downloader(og_tmp)
    dl2.fetch(big_server, p)
    dl2.pool.shutdown(wait=True)
    assert _sha(p) == hashlib.sha256(DATA).hexdigest()


def test_a_single_stream_part_still_resumes(og_tmp, big_server, offline):
    p = og_tmp / "v" / "big.mp4"
    part = p.with_name(p.name + ".part")
    part.parent.mkdir(parents=True)
    part.write_bytes(DATA[:6 * MB])
    _single_sidecar(part)
    dl = _downloader(og_tmp, chunks=1)
    dl.fetch(big_server, p)
    dl.pool.shutdown(wait=True)
    assert _sha(p) == hashlib.sha256(DATA).hexdigest()


# ====================================================================== core-6: what deno.exe embeds
def test_the_notices_name_what_deno_exe_embeds():
    text = (Path(__file__).resolve().parents[1] / "THIRD_PARTY_NOTICES.md").read_text("utf-8")
    row = next(line for line in text.splitlines() if line.startswith("| deno"))
    for part in ("V8", "BSD-3-Clause", "TypeScript", "Apache-2.0", "ICU", "Unicode-3.0", "Rust crates"):
        assert part in row, part
    assert "Copyright 2014, the V8 project authors" in text and "UNICODE LICENSE V3" in text
    assert "Copyright (c) Microsoft Corporation — TypeScript" in text
    deno = JR.deno_path()
    if deno:                                  # (the bundled binary's own ICU data, read without running it)
        import re

        icu = set(re.findall(rb"icudt(\d+)l", Path(deno).read_bytes()))
        assert icu and all(f"ICU {v.decode()} 数据" in row for v in icu), icu
