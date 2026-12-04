"""MediaDownloader chunked (parallel byte-range) download tests against a local
Range-capable HTTP server. Self-contained: no conftest, no network.

    python -m pytest tests/test_chunked_download.py -q
"""
import hashlib
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cozone.core.models import TaskOptions, TaskSpec  # noqa: E402
from cozone.engines import base  # noqa: E402

MB = 1024 * 1024
DATA = os.urandom(20 * MB)          # big enough to be split (CHUNK_MIN is 8 MB)
OTHER = os.urandom(18 * MB)         # a different file (e.g. a lower quality on a mirror)
SHA = hashlib.sha256(DATA).hexdigest()


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        with self.lock:
            self.requests = []          # (kind, range header)
            self.bytes = {}             # kind -> body bytes written
            self.active = 0
            self.max_active = 0
            self.flaky_dropped = 0

    def enter(self, kind, rng):
        with self.lock:
            self.requests.append((kind, rng))
            self.active += 1
            self.max_active = max(self.max_active, self.active)

    def leave(self):
        with self.lock:
            self.active -= 1

    def served(self, kind, n):
        with self.lock:
            self.bytes[kind] = self.bytes.get(kind, 0) + n


STATS = Stats()


class Handler(BaseHTTPRequestHandler):
    """Paths:
      /ok       Range-capable, fast
      /norange  ignores Range (always 200, full body)
      /other    Range-capable but a DIFFERENT, smaller file
      /flaky    Range-capable; the first bounded range request (bytes=a-b, i.e. a chunk
                worker, not the bytes=0- probe) is cut after 64 KB
      /slow     Range-capable, ~50 KB/s
    """
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        kind = self.path.strip("/").split("?")[0]
        rng = self.headers.get("Range")
        STATS.enter(kind, rng)
        try:
            self._serve(kind, rng)
        except (ConnectionError, OSError):
            pass
        finally:
            STATS.leave()

    def _serve(self, kind, rng):
        if kind not in ("ok", "norange", "other", "flaky", "slow"):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = OTHER if kind == "other" else DATA
        start, end = 0, len(data) - 1
        if rng and kind != "norange":
            spec = rng.split("=", 1)[1]
            a, _, b = spec.partition("-")
            start = int(a)
            if b:
                end = min(int(b), len(data) - 1)
            if start >= len(data):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(data)}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        else:
            self.send_response(200)
        body = data[start:end + 1]
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        if kind == "flaky" and rng and "-" in rng and not rng.endswith("-"):
            with STATS.lock:
                drop = STATS.flaky_dropped == 0
                if drop:
                    STATS.flaky_dropped += 1
            if drop:
                self.wfile.write(body[:64 * 1024])
                self.wfile.flush()
                STATS.served(kind, 64 * 1024)
                self.connection.close()
                return
        if kind == "slow":
            for i in range(0, len(body), 16 * 1024):
                self.wfile.write(body[i:i + 16 * 1024])
                self.wfile.flush()
                STATS.served(kind, len(body[i:i + 16 * 1024]))
                time.sleep(0.3)
            return
        self.wfile.write(body)
        STATS.served(kind, len(body))


@pytest.fixture(scope="module")
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    port = srv.server_address[1]
    yield lambda kind: f"http://127.0.0.1:{port}/{kind}"
    srv.shutdown()


class Em:
    def __init__(self):
        self.events = []
        self.progress = []

    def add_total(self, n=1):
        pass

    def bytes(self, name, done, total):
        self.progress.append((done, total))

    def log(self, m, lvl="info"):
        self.events.append(("log", m))

    def warn(self, m):
        self.events.append(("log", m))

    def file(self, status, path, msg=""):
        self.events.append((status, str(path), msg))


@pytest.fixture
def tmp_dir(og_tmp) -> Path:
    """Output dir of one test: the conftest ``og_tmp`` (short path, removed after the test --
    the old module-level mkdtemp left a 20 MB ``dl_chunk_*`` directory behind per test)."""
    return og_tmp


def make_dl(out: Path, em: Em, chunks=4, workers=2, timeout=10, retries=3):
    spec = TaskSpec(url="x", platform="bilibili", kind="single", out_dir=str(out),
                    options=TaskOptions(timeout=timeout, chunks=chunks, file_workers=workers))
    return base.MediaDownloader(spec, em, retries=retries)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ------------------------------------------------------------------------- tests
def test_parallel_chunks_identical_file(server, tmp_dir):
    STATS.reset()
    out, em = tmp_dir, Em()
    dl = make_dl(out, em, chunks=4)
    path = out / "a.mp4"
    dl.add(server("ok"), path, headers={"Referer": "x"})
    dl.wait()
    assert em.events[-1][0] == "ok", em.events
    assert path.exists() and sha(path) == SHA
    assert STATS.max_active >= 2, "chunks must be fetched concurrently"
    bounded = [r for k, r in STATS.requests if k == "ok" and r and not r.endswith("-")]
    assert len(bounded) >= 4, STATS.requests
    assert not (out / "a.mp4.part").exists()
    assert not (out / "a.mp4.part.json").exists(), "chunk table must be removed on success"
    assert em.progress and em.progress[-1] == (len(DATA), len(DATA))
    assert all(d <= len(DATA) for d, _ in em.progress)


def test_resume_half_finished_chunk_map(server, tmp_dir):
    """A .part + chunk table left by an interrupted run: only the missing bytes are fetched."""
    STATS.reset()
    out, em = tmp_dir, Em()
    path = out / "b.mp4"
    part = out / "b.mp4.part"
    side = out / "b.mp4.part.json"
    total = len(DATA)
    size = -(-total // 4)
    chunks = []
    buf = bytearray(total)
    for i in range(4):
        start, end = i * size, min(total, (i + 1) * size)
        done = (end - start) // 2 if i % 2 == 0 else (end - start if i == 1 else 0)
        buf[start:start + done] = DATA[start:start + done]
        chunks.append([start, end, done])
    part.write_bytes(bytes(buf))
    side.write_text(json.dumps({"total": total, "chunks": chunks}), "utf-8")
    missing = sum(e - s - d for s, e, d in chunks)
    dl = make_dl(out, em, chunks=4)
    dl.add(server("ok"), path)
    dl.wait()
    assert em.events[-1][0] == "ok", em.events
    assert sha(path) == SHA
    assert STATS.bytes.get("ok", 0) == missing, (STATS.bytes, missing)
    assert not any(r is None or r.endswith("-") for k, r in STATS.requests), "no probe / full requests"
    assert not side.exists() and not part.exists()


def test_server_ignoring_range_uses_single_stream(server, tmp_dir):
    STATS.reset()
    out, em = tmp_dir, Em()
    dl = make_dl(out, em, chunks=4)
    path = out / "c.mp4"
    dl.add(server("norange"), path)
    dl.wait()
    assert em.events[-1][0] == "ok", em.events
    assert sha(path) == SHA
    assert STATS.max_active == 1
    assert len(STATS.requests) == 1
    assert not (out / "c.mp4.part.json").exists()


def test_mirror_with_different_size_is_not_spliced(server, tmp_dir):
    """A chunk worker's first request is cut; it rotates to the mirror, which is a different
    (smaller) file -> that mirror must be rejected, and the result must be the original."""
    STATS.reset()
    out, em = tmp_dir, Em()
    dl = make_dl(out, em, chunks=4)
    path = out / "d.mp4"
    dl.add([server("flaky"), server("other")], path)
    dl.wait()
    assert em.events[-1][0] == "ok", em.events
    assert STATS.flaky_dropped == 1
    assert any(k == "other" for k, _ in STATS.requests), "the mirror must have been tried"
    assert sha(path) == SHA, "bytes from a different file were spliced in"
    assert any("镜像文件大小不同" in m for t, m in em.events if t == "log")


def test_chunks_one_disables_splitting(server, tmp_dir):
    STATS.reset()
    out, em = tmp_dir, Em()
    dl = make_dl(out, em, chunks=1)
    path = out / "e.mp4"
    dl.add(server("ok"), path)
    dl.wait()
    assert em.events[-1][0] == "ok", em.events
    assert sha(path) == SHA
    assert STATS.max_active == 1 and len(STATS.requests) == 1
    assert STATS.requests[0][1] is None, "no Range probe when chunking is off"


def test_connection_cap_limits_chunks(tmp_dir):
    out, em = tmp_dir, Em()
    assert make_dl(out, em, chunks=4, workers=4).chunks == 4
    assert make_dl(out, em, chunks=4, workers=8).chunks == 2
    assert make_dl(out, em, chunks=8, workers=32).chunks == 1
    assert make_dl(out, em, chunks=0, workers=1).chunks == 1


def test_slow_chunk_switches_mirror(server, tmp_dir):
    """A slow node is abandoned per chunk: with the slow URL first and the fast mirror
    second the download finishes far faster than the slow node alone could."""
    STATS.reset()
    out, em = tmp_dir, Em()
    old = base.MediaDownloader.SLOW_WINDOW
    base.MediaDownloader.SLOW_WINDOW = 2.0
    try:
        dl = make_dl(out, em, chunks=4, timeout=15)
        path = out / "f.mp4"
        t0 = time.time()
        dl.add([server("slow"), server("ok")], path)
        dl.wait()
        dt = time.time() - t0
    finally:
        base.MediaDownloader.SLOW_WINDOW = old
    assert em.events[-1][0] == "ok", em.events
    assert sha(path) == SHA
    assert dt < 60, f"took {dt:.0f}s: slow node was not abandoned"
    assert any("切换备用地址" in m for t, m in em.events if t == "log")
    assert STATS.bytes.get("ok", 0) > len(DATA) // 2
