"""Bandwidth gate of the HTTP download path (v0.14): the real MediaDownloader (engines/base.py) on an emulated 1 Gbps
line on 127.0.0.1.  No network beyond this machine.

    python -X utf8 tests/tools/bandwidth_bench.py [--dir DIR] [--runs 3] [--only prealloc,chunks4,chunks8,limit]
                                                  [--json OUT]
    python -X utf8 tests/tools/bandwidth_bench.py --only gates     # every v0.14 bandwidth gate in one command

``--only`` also takes ``youtube`` (the YouTube route: tests/test_youtube_speed.py's throughput benchmark in a pytest
child, a 2 GiB video + 128 MiB audio through the real engine, 3 runs, median >= 90 MB/s) and ``bt`` (the BT bench
tests/tools/bt_bench.py, scenarios S2 / S5 with ``--runs`` runs of ``--bt-size-gib`` GiB in ``<dir>\\bt``: S2 >= 114
MB/s, S5 >= 95 % of the uncapped median); ``gates`` = prealloc,chunks4,limit,youtube,bt (about 25 minutes, up to
about 13 GiB of disk at a time).  The last lines are one verdict per gate.

Run it on a quiet machine (other work on it skews every number): wrap it in the cooperative bench lock when other
jobs share the machine.  About 2 minutes; it writes up to 2 GiB at a time into ``--dir`` (default
%LOCALAPPDATA%\\Temp\\og\\bandwidth_bench) and deletes what it wrote.

The line: a server in a process of its own, 117 MB/s shared by every connection, 40 MB/s per connection, 20 ms before
each response, deterministic content (every file is checked).  MB = 2^20 bytes of payload.  A download is timed from
the first byte the server sends for it to the moment ``fetch()`` returns (the file complete under its name).

Gates (exit 1 when one misses):
* ``chunks4`` - the default (4 file workers x 4 chunks = 4 connections per file), a 2 GiB file: the median of
  ``--runs`` runs >= 90 MB/s; every range request asks for at most 4 MiB, the 4 MiB sub-requests of B站's CDN rule
  (``REQUEST_MAX``) unchanged
* ``prealloc`` - preallocating a 1 GiB .part (``base.preallocate``, sparse): the median < 0.1 s (v0.13's
  ``f.truncate`` is reported next to it)
* ``limit`` - a 5 MB/s per-task limit (``speed_limit_kb``), 64 MiB with 4 chunks: within +-10 %
Reported only: ``chunks8`` (8 connections, one run), the machine's CPU load during each run.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

MB = 1 << 20
GIB = 1 << 30
BUFLEN = 16 * MB
LINK = 117 * MB              # bytes/s shared by every connection (1 Gbps of payload)
CAP = 40 * MB                # bytes/s per connection
LATENCY = 0.020              # s before each response
REPO = Path(__file__).resolve().parents[2]
GATES = {"chunks4_mbps": 90.0, "prealloc_s": 0.1, "limit_rel": 0.10, "youtube_mbps": 90.0, "bt_s2_mbps": 114.0,
         "bt_s5_ratio": 0.95}
GATE_PARTS = "prealloc,chunks4,limit,youtube,bt"


# ====================================================================== the line (server process)
def _buf() -> bytes:
    return random.Random(20261106).randbytes(BUFLEN)


def serve(portfile: str) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlsplit

    buf = memoryview(_buf())
    lock = threading.Lock()
    link = {"t": 0.0}
    stats: dict = {"first": None, "last": None, "ranges": [], "requests": 0, "bytes": 0, "max_active": 0, "active": 0}

    def link_wait(n: int) -> None:
        with lock:
            now = time.monotonic()
            start = max(now, link["t"])
            link["t"] = start + n / LINK
            d = link["t"] - now
        if d > 0:
            time.sleep(d)

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            u = urlsplit(self.path)
            if u.path in ("/stats", "/reset"):
                with lock:
                    if u.path == "/reset":
                        stats.update(first=None, last=None, ranges=[], requests=0, bytes=0, max_active=0)
                    body = json.dumps(stats).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            size = int(parse_qs(u.query).get("size", [GIB])[0])
            with lock:
                stats["requests"] += 1
                stats["active"] += 1
                stats["max_active"] = max(stats["max_active"], stats["active"])
            try:
                time.sleep(LATENCY)
                rng = self.headers.get("Range")
                start, end, code = 0, size - 1, 200
                if rng:
                    a, _, b = rng.split("=", 1)[1].partition("-")
                    start, end, code = int(a), (min(int(b), size - 1) if b else size - 1), 206
                    if b:
                        with lock:
                            stats["ranges"].append(end - start + 1)
                self.send_response(code)
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", f'"bench-{size}"')
                if code == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                pos, left, sent, t0 = start, end - start + 1, 0, time.monotonic()
                while left:
                    off = pos % BUFLEN
                    k = min(256 * 1024, left, BUFLEN - off)
                    link_wait(k)
                    with lock:
                        stats["first"] = stats["first"] or time.time()
                    self.wfile.write(buf[off:off + k])
                    pos, left, sent = pos + k, left - k, sent + k
                    d = t0 + sent / CAP - time.monotonic()
                    if d > 0:
                        time.sleep(d)
                with lock:
                    stats["bytes"] += sent
                    stats["last"] = time.time()
            except OSError:
                pass
            finally:
                with lock:
                    stats["active"] -= 1

    class S(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 64

        def handle_error(self, request, client_address):
            pass                    # the client closes the Range probe early on purpose

    srv = S(("127.0.0.1", 0), H)
    Path(portfile).write_text(str(srv.server_address[1]), "utf-8")
    srv.serve_forever()


# ====================================================================== the client
def _cpu_times():
    """(idle, total) of the whole machine (GetSystemTimes), None outside Windows."""
    try:
        import ctypes
        from ctypes import wintypes

        idle, kern, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
        if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
            return None
        f = lambda t: (t.dwHighDateTime << 32) | t.dwLowDateTime  # noqa: E731
        return f(idle), f(kern) + f(user)
    except Exception:  # noqa: BLE001
        return None


def _busy(a, b):
    if not a or not b or b[1] == a[1]:
        return None
    return round(100.0 * (1 - (b[0] - a[0]) / (b[1] - a[1])), 1)


class Bench:
    def __init__(self, folder: Path):
        self.dir = folder
        self.dir.mkdir(parents=True, exist_ok=True)
        self.buf = _buf()
        self.proc = None
        self.port = 0
        self.results: list[dict] = []

    def __enter__(self):
        pf = Path(tempfile.mkdtemp(prefix="og-bwb-")) / "port"
        self.proc = subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve()), "--serve", str(pf)])
        for _ in range(400):
            if pf.exists() and pf.read_text("utf-8").strip():
                self.port = int(pf.read_text("utf-8"))
                return self
            if self.proc.poll() is not None:
                break
            time.sleep(0.025)
        code = self.proc.poll()
        self._stop()                     # (__exit__ never runs when __enter__ raises)
        raise RuntimeError("the line server did not start" + (f" (exit code {code})" if code is not None else ""))

    def _stop(self) -> None:
        if self.proc is not None:
            self.proc.kill()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                pass
            self.proc = None

    def __exit__(self, *a):
        self._stop()

    def _get(self, path: str) -> dict:
        import urllib.request

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{self.port}{path}", timeout=30) as r:
            return json.loads(r.read())

    def verify(self, path: Path, size: int, samples: int = 64) -> None:
        assert path.stat().st_size == size, f"{path.name}: size {path.stat().st_size} != {size}"
        rnd = random.Random(7)
        with open(path, "rb") as f:
            for off in [0, size - 4096] + [rnd.randrange(0, size - 4096) for _ in range(samples)]:
                f.seek(off)
                got = f.read(4096)
                want = bytearray()
                p = off
                while len(want) < 4096:
                    o = p % BUFLEN
                    k = min(4096 - len(want), BUFLEN - o)
                    want += self.buf[o:o + k]
                    p += k
                assert got == bytes(want), f"{path.name}: wrong content at {off}"

    def download(self, label: str, size: int, chunks: int, workers: int, limit_kb: int = 0) -> dict:
        import requests
        from requests.adapters import HTTPAdapter

        from cozone.core.models import TaskOptions, TaskSpec
        from cozone.engines import base

        class Em:
            def add_total(self, n=1):
                pass

            def bytes(self, name, done, total):
                pass

            def log(self, m, lvl="info"):
                pass

            def warn(self, m):
                pass

            def file(self, *a, **k):
                pass

        s = requests.Session()
        s.trust_env = False
        for scheme in ("http://", "https://"):
            s.mount(scheme, HTTPAdapter(pool_connections=16, pool_maxsize=32))
        spec = TaskSpec(url="x", platform="bilibili", kind="single", out_dir=str(self.dir),
                        options=TaskOptions(timeout=60, chunks=chunks, file_workers=workers, speed_limit_kb=limit_kb))
        dl = base.MediaDownloader(spec, Em(), s)
        path = self.dir / f"{label}.mp4"
        for p in (path, path.with_name(path.name + ".part"), path.with_name(path.name + ".part.json")):
            p.unlink(missing_ok=True)
        self._get("/reset")
        c0, cpu0 = _cpu_times(), time.process_time()
        dl.fetch(f"http://127.0.0.1:{self.port}/f.mp4?size={size}", path)
        t_end = time.time()
        c1, cpu = _cpu_times(), time.process_time() - cpu0
        dl.pool.shutdown(wait=False)
        st = self._get("/stats")
        try:
            self.verify(path, size)
        finally:
            path.unlink(missing_ok=True)
        dt = t_end - st["first"]
        r = {"label": label, "MiB": size // MB, "connections": dl.chunks, "seconds": round(dt, 2),
             "MBps": round(size / MB / dt, 1), "requests": st["requests"], "max_active": st["max_active"],
             "max_range_MiB": round(max(st["ranges"] or [0]) / MB, 2),
             "ranges_at_request_max": sum(1 for n in st["ranges"] if n == base.MediaDownloader.REQUEST_MAX),
             "ranges_over_request_max": sum(1 for n in st["ranges"] if n > base.MediaDownloader.REQUEST_MAX),
             "client_cpu_s": round(cpu, 2), "machine_busy_pct": _busy(c0, c1)}
        self.results.append(r)
        print(json.dumps(r), flush=True)
        return r

    def prealloc(self, sparse: bool) -> float:
        from cozone.engines import base

        p = self.dir / "prealloc.part"
        p.unlink(missing_ok=True)
        t = time.perf_counter()
        with open(p, "wb") as f:
            got = base.preallocate(f, GIB, sparse and base.sparse_capable(p))
        dt = time.perf_counter() - t
        p.unlink(missing_ok=True)
        r = {"label": "prealloc-sparse" if sparse else "prealloc-truncate(v0.13)", "seconds": round(dt, 4),
             "sparse": got}
        self.results.append(r)
        print(json.dumps(r), flush=True)
        return dt


# ====================================================================== the YouTube route and the BT bench
def youtube_part() -> dict:
    """tests/test_youtube_speed.py's throughput benchmark (``OG_YT_BENCH=1``) in a pytest child -> its 'YOUTUBE
    THROUGHPUT' report (3 runs and their median), or ``{"error"}``."""
    env = {**os.environ, "OG_YT_BENCH": "1", "OG_YT_SPEED_GATE": "0", "PYTHONPATH": str(REPO)}
    cmd = [sys.executable, "-X", "utf8", "-m", "pytest", "tests/test_youtube_speed.py", "-k", "throughput", "-s",
           "-q", "-n", "0", "-p", "no:cacheprovider"]
    p = subprocess.run(cmd, cwd=str(REPO), env=env, capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    line = next((x for x in p.stdout.splitlines() if x.startswith("YOUTUBE THROUGHPUT ")), "")
    if not line:
        return {"error": f"pytest exit {p.returncode}: {(p.stdout + p.stderr).strip()[-600:]}"}
    r = json.loads(line[len("YOUTUBE THROUGHPUT "):])
    print(json.dumps({"label": "youtube", **r}), flush=True)
    return r


def bt_part(folder: Path, runs: int, size_gib: float) -> dict:
    """tests/tools/bt_bench.py --scenarios S2,S5 in a child (127.0.0.1 only; its payload in ``folder``\\bt, deleted
    afterwards; its run lines go to this output) -> its JSON (``results`` / ``summary``), or ``{"error"}``."""
    out = folder / "bt_bench.json"
    out.unlink(missing_ok=True)
    cmd = [sys.executable, "-X", "utf8", str(REPO / "tests" / "tools" / "bt_bench.py"), "--scenarios", "S2,S5",
           "--runs", str(runs), "--size-gib", str(size_gib), "--work", str(folder / "bt"), "--json", str(out)]
    p = subprocess.run(cmd, cwd=str(REPO), env={**os.environ, "PYTHONPATH": str(REPO)})
    try:
        return json.loads(out.read_text("utf-8"))
    except (OSError, ValueError):
        return {"error": f"bt_bench exit {p.returncode}"}
    finally:
        out.unlink(missing_ok=True)


def verdicts(gates: dict) -> list[str]:
    """One line per gate: PASS / FAIL, the gate and what was measured."""
    out = []
    for key, g in gates.items():
        seen = {k: v for k, v in g.items() if k not in ("pass", "gate")}
        out.append(f"{'PASS' if g.get('pass') else 'FAIL'}  {key}  (gate {g.get('gate', '')})  "
                   f"{json.dumps(seen, ensure_ascii=False)}")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--serve", metavar="PORTFILE", help=argparse.SUPPRESS)
    ap.add_argument("--dir", default=str(Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir()))
                                         / "Temp" / "og" / "bandwidth_bench"))
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--only", default="prealloc,chunks4,chunks8,limit",
                    help=f"parts: prealloc, chunks4, chunks8, limit, youtube, bt; gates = {GATE_PARTS}")
    ap.add_argument("--bt-size-gib", type=float, default=6.0, help="the BT payload (bt part)")
    ap.add_argument("--json", default="")
    a = ap.parse_args(argv)
    if a.serve:
        serve(a.serve)
        return 0
    os.environ.setdefault("OG_VISITOR", "0")
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    only = {x.strip() for x in a.only.split(",") if x.strip()}
    if "gates" in only:
        only = (only - {"gates"}) | set(GATE_PARTS.split(","))
    summary: dict = {"gates": {}, "report": {}}
    ok = True
    with Bench(Path(a.dir)) as b:
        if "prealloc" in only:
            sparse = [b.prealloc(True) for _ in range(a.runs)]
            trunc = b.prealloc(False)
            med = statistics.median(sparse)
            passed = med < GATES["prealloc_s"]
            summary["gates"]["prealloc_1GiB_s"] = {"median": round(med, 4), "runs": [round(x, 4) for x in sparse],
                                                   "gate": f"< {GATES['prealloc_s']}", "pass": passed}
            summary["report"]["prealloc_truncate_v013_s"] = round(trunc, 3)
            ok &= passed
        if "chunks4" in only:
            runs = [b.download(f"chunks4-{i + 1}", 2 * GIB, chunks=4, workers=4) for i in range(a.runs)]
            med = statistics.median(r["MBps"] for r in runs)
            ranges_ok = all(r["max_range_MiB"] == 4 and r["ranges_over_request_max"] == 0 for r in runs)
            passed = med >= GATES["chunks4_mbps"] and ranges_ok
            summary["gates"]["chunks4_2GiB_MBps"] = {"median": med, "runs": [r["MBps"] for r in runs],
                                                     "gate": f">= {GATES['chunks4_mbps']}", "pass": passed,
                                                     "busy_pct": [r["machine_busy_pct"] for r in runs]}
            summary["gates"]["bilibili_4MiB_subrequests"] = {"max_range_MiB": [r["max_range_MiB"] for r in runs],
                                                             "gate": "<= 4 MiB", "pass": ranges_ok}
            ok &= passed
        if "chunks8" in only:
            r = b.download("chunks8", 2 * GIB, chunks=8, workers=1)
            summary["report"]["chunks8_2GiB_MBps"] = {"MBps": r["MBps"], "busy_pct": r["machine_busy_pct"]}
        if "limit" in only:
            r = b.download("limit5", 64 * MB, chunks=4, workers=4, limit_kb=5 * 1024)
            rel = abs(r["MBps"] - 5.0) / 5.0
            passed = rel <= GATES["limit_rel"]
            summary["gates"]["limit_5MBps"] = {"MBps": r["MBps"], "gate": "5 MB/s +-10 %", "pass": passed}
            ok &= passed
    if "youtube" in only:                  # (after the line server is gone: nothing else runs meanwhile)
        r = youtube_part()
        med = r.get("median_mb_s")
        passed = isinstance(med, (int, float)) and med >= GATES["youtube_mbps"]
        summary["gates"]["youtube_2GiB_MBps"] = {"median": med, "runs": r.get("runs_mb_s"),
                                                 "gate": f">= {GATES['youtube_mbps']}", "pass": passed,
                                                 **({"error": r["error"]} if "error" in r else {})}
        ok &= passed
    if "bt" in only:
        r = bt_part(Path(a.dir), a.runs, a.bt_size_gib)
        res, sm = r.get("results") or {}, r.get("summary") or {}
        s2, s5 = sm.get("S2") or {}, sm.get("S5") or {}
        summary["gates"]["bt_S2_MBps"] = {"median": s2.get("median_mb_s"),
                                          "runs": [x.get("mb_s") for x in res.get("S2", [])],
                                          "disk_probe_MBps": [x.get("disk_probe") for x in res.get("S2", [])],
                                          "note": s2.get("note", ""), "gate": f">= {GATES['bt_s2_mbps']}",
                                          "pass": bool(s2.get("pass")),
                                          **({"error": r["error"]} if "error" in r else {})}
        summary["gates"]["bt_S5_ratio"] = {"ratio": s5.get("ratio"), "uncapped_median": s5.get("uncapped_median"),
                                           "capped_median": s5.get("capped_median"),
                                           "gate": f">= {GATES['bt_s5_ratio']}", "pass": bool(s5.get("pass"))}
        ok &= bool(s2.get("pass")) and bool(s5.get("pass"))
    summary["ok"] = ok
    summary["runs"] = b.results
    text = json.dumps(summary, indent=1)
    print(text)
    print("VERDICTS")
    for line in verdicts(summary["gates"]):
        print(line)
    if a.json:
        Path(a.json).write_text(text, "utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
