"""Per-task download speed limit (TaskOptions.speed_limit_kb) against a local HTTP server.

* 2 MB at 400 KB/s takes about 5 s (>= 4, <= 9), the file is byte-identical
* a limit below MIN_SPEED never triggers the slow-node switch, even with a mirror available
* limit 0 is the old behaviour (full speed, slow-node switch armed)
* the limit is shared by the parallel byte ranges of a chunked download
* yt-dlp receives ``ratelimit`` in bytes/s
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base

KB, MB = 1024, 1024 * 1024
DATA = os.urandom(2 * MB)
SMALL = os.urandom(512 * KB)
SHA = hashlib.sha256(DATA).hexdigest()


class Em:
    def __init__(self):
        self.events, self.logs, self.progress = [], [], []

    def add_total(self, n):
        pass

    def log(self, m, level="info"):
        self.logs.append(m)

    def warn(self, m):
        self.logs.append(m)

    def bytes(self, name, done, total):
        self.progress.append((done, total))

    def file(self, status, path, msg=""):
        self.events.append((status, str(path), msg))


class _State:
    def __init__(self):
        self.port = 0
        self.lock = threading.Lock()
        self.hits: dict[str, int] = {}
        self.ranges: list[str] = []

    def url(self, kind: str) -> str:
        return f"http://127.0.0.1:{self.port}/{kind}"


@pytest.fixture(scope="module")
def server():
    state = _State()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            kind = self.path.strip("/").split("?")[0]
            with state.lock:
                state.hits[kind] = state.hits.get(kind, 0) + 1
                state.ranges.append(self.headers.get("Range") or "")
            data = {"data": DATA, "mirror": DATA, "small": SMALL, "small2": SMALL}.get(kind)
            if data is None:
                self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers(); return
            start, end = 0, len(data) - 1
            rng = self.headers.get("Range")
            if rng:
                a, _, b = rng.split("=")[1].partition("-")
                start = int(a)
                if b:
                    end = min(end, int(b))
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            else:
                self.send_response(200)
            body = data[start:end + 1]
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state.port = srv.server_address[1]
    yield state
    srv.shutdown()


def make_dl(out: Path, em: Em, limit_kb: int, chunks=1, workers=1) -> base.MediaDownloader:
    spec = TaskSpec(url="x", platform="bilibili", kind="single", out_dir=str(out),
                    options=TaskOptions(timeout=10, chunks=chunks, file_workers=workers, speed_limit_kb=limit_kb))
    return base.MediaDownloader(spec, em, retries=2)


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


# ------------------------------------------------------------------------- tests
def test_limit_400kb_takes_about_five_seconds(server, og_tmp):
    em = Em()
    dl = make_dl(og_tmp, em, 400)
    assert dl.limiter.active and dl.limiter.rate == 400 * KB
    assert dl.min_speed == 0 and dl.block < dl.BLOCK
    path = og_tmp / "a.bin"
    t0 = time.monotonic()
    dl.add(server.url("data"), path)
    dl.wait()
    el = time.monotonic() - t0
    assert em.events == [("ok", str(path), "")], em.events
    assert 4.0 <= el <= 9.0, f"2 MB at 400 KB/s took {el:.1f}s"
    assert sha(path) == SHA
    assert not any("切换备用地址" in m for m in em.logs)
    assert em.progress[-1] == (len(DATA), len(DATA))


def test_limit_below_min_speed_never_switches_mirror(server, og_tmp, monkeypatch):
    monkeypatch.setattr(base.MediaDownloader, "SLOW_WINDOW", 1.5)
    em = Em()
    dl = make_dl(og_tmp, em, 100)                        # 100 KB/s < MIN_SPEED (150 KB/s)
    before = server.hits.get("small2", 0)
    path = og_tmp / "s.bin"
    t0 = time.monotonic()
    dl.add([server.url("small"), server.url("small2")], path)      # a mirror IS available
    dl.wait()
    el = time.monotonic() - t0
    assert em.events[-1][0] == "ok", em.events
    assert 4.0 <= el <= 9.0, f"512 KB at 100 KB/s took {el:.1f}s"
    assert server.hits.get("small2", 0) == before, "throttled stream must not be mistaken for a slow node"
    assert not any("切换备用地址" in m or "太慢" in m for m in em.logs), em.logs
    assert sha(path) == hashlib.sha256(SMALL).hexdigest()


def test_limit_zero_is_unchanged(server, og_tmp):
    em = Em()
    dl = make_dl(og_tmp, em, 0)
    assert not dl.limiter.active and dl.min_speed == dl.MIN_SPEED and dl.block == dl.BLOCK
    path = og_tmp / "z.bin"
    t0 = time.monotonic()
    dl.add(server.url("data"), path)
    dl.wait()
    assert time.monotonic() - t0 < 2.5
    assert em.events[-1][0] == "ok" and sha(path) == SHA


def test_limit_is_shared_by_parallel_chunks(server, og_tmp, monkeypatch):
    monkeypatch.setattr(base.MediaDownloader, "CHUNK_MIN", 1 * MB)
    em = Em()
    dl = make_dl(og_tmp, em, 400, chunks=4, workers=1)
    n0 = len(server.ranges)
    path = og_tmp / "c.bin"
    t0 = time.monotonic()
    dl.add(server.url("data"), path)
    dl.wait()
    el = time.monotonic() - t0
    assert em.events[-1][0] == "ok", em.events
    bounded = [r for r in server.ranges[n0:] if r and not r.endswith("-")]
    assert len(bounded) >= 2, "file should have been split into ranges"
    assert 4.0 <= el <= 10.0, f"chunked 2 MB at 400 KB/s took {el:.1f}s (limit must be shared, not per chunk)"
    assert sha(path) == SHA and not (og_tmp / "c.bin.part.json").exists()


def test_rate_limiter_unit():
    lim = base.RateLimiter(4000)
    t0 = time.monotonic()
    lim.throttle(2000)
    lim.throttle(2000)
    el = time.monotonic() - t0
    assert 0.8 <= el <= 2.0, el
    off = base.RateLimiter(0)
    t0 = time.monotonic()
    for _ in range(100):
        off.throttle(10 * MB)
    assert time.monotonic() - t0 < 0.1 and not off.active


def test_ytdl_runner_gets_ratelimit(og_tmp):
    from cozone.engines.ytdl_runner import YtdlRunner

    spec = TaskSpec(url="x", platform="bilibili", kind="single", out_dir=str(og_tmp),
                    options=TaskOptions(speed_limit_kb=300))
    with YtdlRunner(spec, Em(), outtmpl=str(og_tmp / "%(id)s.%(ext)s")) as yr:
        assert yr.ydl.params.get("ratelimit") == 300 * KB
    spec.options.speed_limit_kb = 0
    with YtdlRunner(spec, Em(), outtmpl=str(og_tmp / "%(id)s.%(ext)s")) as yr:
        assert "ratelimit" not in yr.ydl.params or not yr.ydl.params["ratelimit"]
