"""MediaDownloader against a local ThreadingHTTPServer (ported from the ad-hoc dl_test.py).

Cases: slow-node switch, resume after a dropped connection, reuse of a leftover .part,
restart when the server ignores Range, no splicing of two different files, all URLs dead.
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

MB = 1024 * 1024


class _State:
    def __init__(self):
        self.data = os.urandom(3 * MB)          # 3 MB "video"
        self.other = os.urandom(2 * MB)         # a different file (lower quality)
        self.sha = hashlib.sha256(self.data).hexdigest()
        self.served = {"slow": 0, "fast": 0, "flaky": 0, "norange": 0, "other": 0}
        self.served_bytes = {"fast": 0}
        self.port = 0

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
            state.served[kind] = state.served.get(kind, 0) + 1
            if kind not in ("slow", "fast", "flaky", "norange", "other"):
                self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers(); return
            data = state.other if kind == "other" else state.data
            start, end = 0, len(data) - 1
            rng = self.headers.get("Range")
            if rng and kind != "norange":
                start = int(rng.split("=")[1].split("-")[0])
                if start >= len(data):
                    self.send_response(416); self.send_header("Content-Length", "0"); self.end_headers(); return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            else:
                self.send_response(200)
            body = data[start:end + 1]
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if kind == "slow":                      # ~40 KB/s forever
                for i in range(0, len(body), 8192):
                    self.wfile.write(body[i:i + 8192]); self.wfile.flush(); time.sleep(0.2)
                return
            if kind == "flaky" and state.served["flaky"] == 1:   # first request: drop after 1 MB
                self.wfile.write(body[:MB]); self.wfile.flush()
                self.connection.close()
                return
            self.wfile.write(body)
            if kind == "fast":
                state.served_bytes["fast"] += len(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state.port = srv.server_address[1]
    yield state
    srv.shutdown()


class Em:
    """Minimal stand-in for core.events.Emitter: records log / file events."""

    def __init__(self):
        self.events = []

    def add_total(self, n=1):
        pass

    def bytes(self, *a):
        pass

    def log(self, m, lvl="info"):
        self.events.append(("log", m))

    def file(self, status, path, msg=""):
        self.events.append((status, path, msg))


@pytest.fixture(autouse=True)
def _fast_slow_window(monkeypatch):
    monkeypatch.setattr(base.MediaDownloader, "SLOW_WINDOW", 2.0)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")   # never send loopback through a proxy


@pytest.fixture
def run(server, og_tmp):
    def _run(urls, name, pre_part=None, timeout=5, headers=None):
        out = og_tmp / name.replace(".", "_")
        out.mkdir()
        path = out / name
        if pre_part is not None:
            path.with_name(name + ".part").write_bytes(pre_part)
        spec = TaskSpec(url="x", platform="douyin", kind="single", out_dir=str(out),
                        options=TaskOptions(timeout=timeout))
        em = Em()
        dl = base.MediaDownloader(spec, em, retries=3)
        t = time.time()
        dl.add(urls, path, headers={"Referer": "x"} if headers is None else headers)
        dl.wait()
        ok = path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == server.sha
        return ok, time.time() - t, em.events, path

    return _run


def test_slow_node_switches_to_fast_mirror(server, run):
    """slow node first, fast mirror second -> must switch and finish correctly, fast."""
    ok, dt, ev, _ = run([server.url("slow"), server.url("fast")], "a.mp4")
    print(f"slow->fast switch: ok={ok} {dt:.1f}s events={[e[0] for e in ev]}")
    assert ok and dt < 8
    assert any("切换备用地址" in e[1] for e in ev if e[0] == "log")


def test_resume_after_dropped_connection(server, run):
    """connection dropped after 1 MB -> resume with Range; two requests in total."""
    server.served["flaky"] = 0
    ok, dt, ev, _ = run([server.url("flaky")], "b.mp4")
    print(f"resume after drop: ok={ok} requests={server.served['flaky']} events={[e[0] for e in ev]}")
    assert ok and server.served["flaky"] == 2


def test_leftover_part_is_reused_with_range(server, run):
    """leftover .part (first 1 MB) + Range-capable server -> only the rest is fetched."""
    server.served_bytes["fast"] = 0
    ok, dt, ev, _ = run([server.url("fast")], "c.mp4", pre_part=server.data[:MB])
    print(f"reuse .part: ok={ok} bytes served={server.served_bytes['fast']}")
    assert ok and server.served_bytes["fast"] == len(server.data) - MB


def test_leftover_part_restarts_when_server_ignores_range(server, run):
    """leftover .part but the server answers 200 -> restart from scratch, still correct."""
    ok, dt, ev, _ = run([server.url("norange")], "d.mp4", pre_part=server.data[:MB])
    print(f"no-Range restart: ok={ok}")
    assert ok


def test_fallback_to_a_different_file_is_not_spliced(server, og_tmp):
    """first URL drops, second URL is a DIFFERENT (smaller) file -> never splice the two."""
    server.served["flaky"] = 0
    out = og_tmp / "e"
    out.mkdir()
    spec = TaskSpec(url="x", platform="douyin", kind="single", out_dir=str(out), options=TaskOptions(timeout=5))
    em = Em()
    dl = base.MediaDownloader(spec, em, retries=3)
    dl.add([server.url("flaky"), server.url("other")], out / "e.mp4")
    dl.wait()
    got = (out / "e.mp4").read_bytes()
    print("mismatch handling:", "DATA" if got == server.data else "OTHER" if got == server.other
          else f"CORRUPT {len(got)}")
    assert got in (server.data, server.other)


def test_all_urls_dead_reports_fail_and_leaves_no_part(server, run):
    """all URLs 404 -> a 'fail' event and no .part file left behind."""
    ok, dt, ev, path = run([server.url("nope"), server.url("nope2")], "f.mp4")
    leftovers = [p.name for p in Path(ev[-1][1]).parent.iterdir() if p.suffix == ".part"]
    print("dead urls:", [e[0] for e in ev], "part left:", leftovers)
    assert not ok
    assert ev[-1][0] == "fail"
    assert not leftovers
