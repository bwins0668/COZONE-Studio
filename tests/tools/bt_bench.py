"""v0.14 G2 bandwidth bench for the BT engine: a swarm on 127.0.0.1 only (OG_BT_LOOPBACK=1 is forced here).

The downloader is the real engine in a real ``python -m cozone --worker`` child (its own process, as in the app;
CPU and private bytes are that process's); the seeders, leechers, delay relays and the tracker run in this process,
every session made by the production factory (engines/bt_session.py), seeders capped with libtorrent's local-network
exemption removed (``ignore_limits_on_local_network`` off, which puts 127.0.0.1 into the capped global peer class).

Measure: MB = 2^20 bytes of payload (the engine's ``done``); the middle 30 s of the transfer (the middle half when it
takes less than 50 s); the median of ``--runs`` runs; per run also the worker's CPU (cores) and peak private bytes,
libtorrent's performance alerts, and C:'s random-write speed measured right before (a run that misses a gate while
the disk wrote slower than 1.25 x the target is reported 「磁盘受限」).

Scenarios (gates S2 / S5; the others are reported only):
  S1  one seeder, no cap                       S5  upload cap 1 MB/s with 4 leechers vs no cap: >= 95 %
  S2  16 seeders x 7.5 MB/s: >= 114 MB/s       S6  TCP only / uTP only / mixed seeders
  S3  S2 behind a delay relay, RTT 100 / 200   S7  kill the worker, a new one resumes (re-fetched bytes)
                                               (S6 uses a factory session: the engine itself connects out over TCP)
  S4  metadata only (magnet -> metadata time)  S8  peers from a local HTTP tracker only (DHT off)

usage: python -X utf8 tests/tools/bt_bench.py [--scenarios S2,S5] [--runs 3] [--size-gib 6] [--work DIR] [--json F]
       [--python EXE]  (the worker child's interpreter; default: OG_TEST_PYTHON or this one)
Writes about size x runs per scenario to --work (deleted afterwards).  Never touches any network but 127.0.0.1.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from pathlib import Path

os.environ["OG_BT_LOOPBACK"] = "1"
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import bt_local as BL  # noqa: E402
from cozone.core import torrent_meta as TM  # noqa: E402
from cozone.core.events import parse_line  # noqa: E402
from cozone.engines import bt_session  # noqa: E402

MB = 1024 * 1024
GIB = 1024 * MB
DEFAULT_WORK = Path(tempfile.gettempdir()) / "og" / "v014_g2" / "bench"
PYTHON = os.environ.get("OG_TEST_PYTHON") or sys.executable
SEED_KB = int(7.5 * 1024)


# ====================================================================== the worker's process numbers
class _Times(ctypes.Structure):
    _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]


class _Mem(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
        (n, ctypes.c_size_t) for n in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                                       "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                                       "PagefileUsage", "PeakPagefileUsage", "PrivateUsage")]


_K32 = ctypes.WinDLL("kernel32", use_last_error=True)
_K32.OpenProcess.restype = wintypes.HANDLE
_K32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_K32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(_Times)] * 4
_K32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Mem), wintypes.DWORD]
_K32.CloseHandle.argtypes = [wintypes.HANDLE]


class _PE(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]


_K32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_K32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
_K32.Process32FirstW.argtypes = _K32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PE)]


def real_pid(pid: int, wait: float = 5.0) -> int:
    """The interpreter behind a venv's python.exe (a launcher that starts the base python as its child): that child's
    pid, else ``pid`` itself."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < wait:
        snap = _K32.CreateToolhelp32Snapshot(0x2, 0)
        try:
            pe = _PE()
            pe.dwSize = ctypes.sizeof(pe)
            ok = _K32.Process32FirstW(snap, ctypes.byref(pe))
            while ok:
                if pe.th32ParentProcessID == pid and pe.szExeFile.lower().startswith("python"):
                    return int(pe.th32ProcessID)
                ok = _K32.Process32NextW(snap, ctypes.byref(pe))
        finally:
            _K32.CloseHandle(snap)
        time.sleep(0.05)
    return pid


def _proc_numbers(pid: int) -> tuple[float, int]:
    """(CPU seconds, private bytes) of the process ``pid`` (0, 0 when it cannot be read)."""
    h = _K32.OpenProcess(0x1000 | 0x0010, False, pid)        # QUERY_LIMITED_INFORMATION | VM_READ
    if not h:
        return 0.0, 0
    try:
        c, e, k, u = _Times(), _Times(), _Times(), _Times()
        cpu = 0.0
        if _K32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
            cpu = (((k.hi << 32) | k.lo) + ((u.hi << 32) | u.lo)) / 1e7
        m = _Mem()
        m.cb = ctypes.sizeof(m)
        priv = m.PrivateUsage if _K32.K32GetProcessMemoryInfo(h, ctypes.byref(m), m.cb) else 0
        return cpu, int(priv)
    finally:
        _K32.CloseHandle(h)


# ====================================================================== C: random writes (the disk's share)
def disk_probe(folder: Path, size: int = 1 * GIB, piece: int = 4 * MB, block: int = 16 * 1024) -> float:
    """MB/s of writing ``size`` bytes in random 4 MiB pieces of 16 KiB blocks into a sparse file, flushed."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "disk_probe.bin"
    order = list(range(size // piece))
    random.Random(7).shuffle(order)
    blk = os.urandom(block)
    t0 = time.perf_counter()
    with open(path, "wb") as f:
        f.truncate(0)
        for p in order:
            f.seek(p * piece)
            for _ in range(piece // block):
                f.write(blk)
        f.flush()
        os.fsync(f.fileno())
    dt = time.perf_counter() - t0
    path.unlink()
    return size / MB / dt


# ====================================================================== a run
class Worker:
    def __init__(self, spec, appdata: Path):
        env = dict(os.environ)
        env.update({"APPDATA": str(appdata), "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
                    "OG_BT_LOOPBACK": "1"})
        env.pop("PYTEST_CURRENT_TEST", None)
        self.p = subprocess.Popen([PYTHON, "-X", "utf8", "-m", "cozone", "--worker"], cwd=str(ROOT),
                                  env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.events: list = []
        self.samples: list = []                  # (wall, cpu, private)
        self.pid = real_pid(self.p.pid)
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._sample, daemon=True).start()
        self.p.stdin.write(spec.to_json().encode() + b"\n")
        self.p.stdin.flush()

    def _read(self) -> None:
        for raw in self.p.stdout:
            line = raw.decode("utf-8", "replace")
            if line.strip():
                self.events.append((time.monotonic(), parse_line(line)))

    def _sample(self) -> None:
        while self.p.poll() is None:
            cpu, priv = _proc_numbers(self.pid)
            self.samples.append((time.monotonic(), cpu, priv))
            time.sleep(0.5)

    def transfers(self) -> list:
        return [(t, e) for t, e in list(self.events) if e.get("t") == "transfer"]

    def done(self) -> int:
        return max([int(e.get("done") or 0) for _, e in self.transfers()] or [0])

    def finish(self, timeout: float) -> int:
        try:
            return self.p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.p.kill()
            return -1
        finally:
            try:
                self.p.stdin.close()
            except OSError:
                pass


def window(points: list, total: int) -> tuple[float, float, float]:
    """(MB/s, start, end) over the middle 30 s of [(time, done)] (the middle half when shorter than 50 s)."""
    pts = [(t, d) for t, d in points if 0 < d]
    if len(pts) < 3:
        return 0.0, 0.0, 0.0
    t_first = next(t for t, d in pts if d > 0)
    t_last = next((t for t, d in pts if d >= total), pts[-1][0])
    dur = t_last - t_first
    mid = t_first + dur / 2
    half = 15.0 if dur >= 50 else dur / 4
    a, b = mid - half, mid + half

    def at(x: float) -> float:
        prev = pts[0]
        for p in pts:
            if p[0] >= x:
                if p[0] == prev[0]:
                    return p[1]
                return prev[1] + (p[1] - prev[1]) * (x - prev[0]) / (p[0] - prev[0])
            prev = p
        return pts[-1][1]

    return (at(b) - at(a)) / MB / (b - a), a, b


class Swarm:
    """Seeders (optionally behind delay relays, TCP / uTP only), leechers of the engine and a tracker."""

    def __init__(self, data: bytes, src: Path, n: int, seed_kb: int, delay: float = 0.0, mode: str = "mixed"):
        self.seeders, self.relays = [], []
        for i in range(n):
            # default: both; tcp / utp: that one only; mixed: every other seeder TCP only, the rest uTP only
            tcp = mode in ("default", "tcp") or (mode == "mixed" and i % 2 == 0)
            utp = mode in ("default", "utp") or (mode == "mixed" and i % 2 == 1)
            s = BL.Seeder(data, src, up_kb=seed_kb, utp=utp, tcp=tcp)
            self.seeders.append(s)
            if delay:
                self.relays.append(BL.DelayRelay((BL.LOOP, s.port), delay))

    def peers(self) -> list:
        if self.relays:
            return [f"{BL.LOOP}:{r.port}" for r in self.relays]
        return [s.peer for s in self.seeders]

    def pump(self) -> None:
        for s in self.seeders:
            s.pump()

    def close(self) -> None:
        for r in self.relays:
            r.close()
        for s in self.seeders:
            s.close()


def run_once(name: str, data: bytes, src: Path, work: Path, n: int, seed_kb: int, up_kb: int = 1024,
             delay: float = 0.0, mode: str = "default", leechers: int = 0, tracker: bool = False,
             kill_after: float = 0.0) -> dict:
    info = TM.read_torrent(data)
    appdata = work / "appdata"
    shutil.rmtree(appdata, ignore_errors=True)
    root = work / "dl" / "bt"
    shutil.rmtree(work / "dl", ignore_errors=True)
    disk = disk_probe(work / "probe")
    swarm = Swarm(data, src, n, seed_kb, delay, mode)
    trk = BL.MiniTracker() if tracker else None
    extra_leech: list = []
    try:
        if trk is not None:
            for s in swarm.seeders:
                s.handle.add_tracker({"url": trk.url, "tier": 0})
                s.handle.force_reannounce()
            time.sleep(1.0)
            magnet = BL.magnet_of(data, trackers=[trk.url])
            peers: list = []
        else:
            magnet = BL.magnet_of(data)
            peers = swarm.peers()
        spec = BL.bt_spec(magnet, root, peers=peers, up_kb=up_kb, connections=500)
        w = Worker(spec, appdata)
        t0 = time.monotonic()
        joined = False
        killed_at = None
        while w.p.poll() is None and time.monotonic() - t0 < 900:
            swarm.pump()
            if leechers and not joined and w.done() > 64 * MB:
                joined = True
                port = _engine_port(w)
                for _ in range(leechers):
                    extra_leech.append(_leecher(data, work / f"leech{len(extra_leech)}", port))
            if kill_after and killed_at is None and time.monotonic() - t0 >= kill_after:
                killed_at = (time.monotonic(), w.done())
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(w.p.pid)], capture_output=True)   # (the tree)
                break
            time.sleep(0.2)
        rc = w.finish(60)
        out: dict = {"scenario": name, "rc": rc, "disk_probe": round(disk, 1)}
        if kill_after:
            w2 = Worker(spec, appdata)
            rc2 = w2.finish(900)
            got2 = max([int(e.get("got") or 0) for _, e in w2.transfers()] or [0])
            first_dl = next((t for t, e in w2.transfers() if e.get("state") == "downloading"), None)
            out.update(rc2=rc2, killed_done=killed_at[1] if killed_at else 0,
                       refetched_mb=round((killed_at[1] - (info.total - got2)) / MB, 1) if killed_at else None,
                       resume_start_s=round(first_dl - w2.events[0][0], 2) if first_dl and w2.events else None)
            w = w2
        xf = w.transfers()
        meta = next((t for t, e in xf if e.get("state") != "metadata"), None)
        rate, a, b = window([(t, int(e.get("done") or 0)) for t, e in xf], info.total)
        samples = [s for s in w.samples if a <= s[0] <= b] or w.samples
        cpu = (samples[-1][1] - samples[0][1]) / max(1e-6, samples[-1][0] - samples[0][0]) if len(samples) > 1 else 0
        perf = [e.get("msg") for _, e in w.events if e.get("t") == "log" and "BT 性能提示次数" in str(e.get("msg"))]
        hints = sorted({e.get("hint") for _, e in xf if e.get("hint")})
        errors = [e.get("msg") for _, e in w.events if e.get("t") == "error"]
        out.update(mb_s=round(rate, 1), window_s=round(b - a, 1), cpu_cores=round(cpu, 2),
                   private_mb=round(max([s[2] for s in w.samples] or [0]) / MB, 1),
                   metadata_s=round(meta - w.events[0][0], 2) if meta and w.events else None,
                   perf=perf[-1] if perf else "", hints=hints, errors=errors[:3],
                   uploaded_mb=round(max([int(e.get("uploaded") or 0) for _, e in xf] or [0]) / MB, 1))
        return out
    finally:
        for s in extra_leech:
            s.close()
        if trk is not None:
            trk.close()
        swarm.close()
        shutil.rmtree(work / "dl", ignore_errors=True)
        for p in work.glob("leech*"):
            shutil.rmtree(p, ignore_errors=True)


def transport_run(mode: str, data: bytes, src: Path, work: Path, n: int = 16, seed_kb: int = SEED_KB) -> dict:
    """S6, the transports themselves: a factory session with the engine's settings but the outgoing transport of
    ``mode`` (the engine connects out over TCP), against seeders that take TCP only / uTP only / every other one."""
    L = BL.lt()
    info = TM.read_torrent(data)
    disk = disk_probe(work / "probe")
    swarm = Swarm(data, src, n, seed_kb, mode=mode)
    s = bt_session.open_session({**BL.QUIET, "up_kb": 1024}, loopback=True,
                                extra={"enable_outgoing_utp": mode != "tcp", "enable_outgoing_tcp": mode != "utp"})
    try:
        p = L.add_torrent_params()
        p.ti = L.torrent_info(L.bdecode(data))
        p.save_path = str(work / "dl")
        p.flags = int(p.flags) & ~int(L.torrent_flags.auto_managed) & ~int(L.torrent_flags.paused)
        h = s.ses.add_torrent(p)
        for peer in swarm.peers():
            host, port = peer.rsplit(":", 1)
            h.connect_peer((host, int(port)))
        pts = []
        t0 = time.monotonic()
        while time.monotonic() - t0 < 900:
            s.alerts()
            swarm.pump()
            st = h.status()
            pts.append((time.monotonic(), int(st.total_wanted_done)))
            if st.is_finished:
                break
            time.sleep(0.5)
        rate, a, b = window(pts, info.total)
        return {"scenario": f"S6_{mode}", "mb_s": round(rate, 1), "window_s": round(b - a, 1),
                "disk_probe": round(disk, 1), "finished": bool(h.status().is_finished), "hints": []}
    finally:
        s.close()
        swarm.close()
        shutil.rmtree(work / "dl", ignore_errors=True)


def _engine_port(w: Worker) -> int:
    """The engine's listen port (the worker logs nothing about it: ask Windows which 127.0.0.1 port it listens on)."""
    out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3] == "LISTENING" and parts[4] == str(w.pid) and parts[1].startswith(BL.LOOP):
            return int(parts[1].rsplit(":", 1)[1])
    raise RuntimeError("the engine's port was not found")


def _leecher(data: bytes, save: Path, port: int):
    L = BL.lt()
    s = bt_session.open_session(BL.QUIET, loopback=True)
    p = L.add_torrent_params()
    p.ti = L.torrent_info(L.bdecode(data))
    p.save_path = str(save)
    p.flags = int(p.flags) & ~int(L.torrent_flags.auto_managed) & ~int(L.torrent_flags.paused)
    h = s.ses.add_torrent(p)
    h.connect_peer((BL.LOOP, port))
    return s


# ====================================================================== the scenarios
def make_payload(work: Path, size: int) -> tuple[bytes, Path]:
    src = work / "src"
    files = {f"payload/part{i:02d}.bin": GIB for i in range(size // GIB)}
    if size % GIB:
        files[f"payload/part{len(files):02d}.bin"] = size % GIB
    if not all((src / k).is_file() and (src / k).stat().st_size == v for k, v in files.items()):
        shutil.rmtree(src, ignore_errors=True)
        BL.payload(src, files, seed=11)
    return BL.make_torrent(src, "payload", "v1", piece=4 * MB), src


def main(argv=None) -> int:
    global PYTHON
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scenarios", default="S1,S2,S3,S4,S5,S6,S7,S8")
    ap.add_argument("--runs", type=int, default=3, help="runs of each gate (S2, S5); report-only scenarios run once")
    ap.add_argument("--size-gib", type=float, default=6.0)
    ap.add_argument("--work", default=str(DEFAULT_WORK))
    ap.add_argument("--json", default="")
    ap.add_argument("--keep", action="store_true", help="keep the payload afterwards")
    ap.add_argument("--python", default=PYTHON,
                    help="interpreter of the worker child (default: OG_TEST_PYTHON or this interpreter)")
    a = ap.parse_args(argv)
    PYTHON = a.python
    if not Path(PYTHON).is_file():
        ap.error(f"--python {PYTHON} does not exist (set OG_TEST_PYTHON or omit --python)")
    work = Path(a.work)
    work.mkdir(parents=True, exist_ok=True)
    size = int(a.size_gib * GIB)
    t0 = time.monotonic()
    data, src = make_payload(work, size)
    print(f"payload {size / GIB:.1f} GiB ready in {time.monotonic() - t0:.0f} s", flush=True)
    want = [s.strip().upper() for s in a.scenarios.split(",") if s.strip()]
    results: dict = {}

    def runs(key: str, count: int, **kw) -> list:
        out = []
        for _ in range(count):
            r = run_once(key, data, src, work, **kw)
            print(json.dumps(r, ensure_ascii=False), flush=True)
            out.append(r)
        return out

    if "S1" in want:
        results["S1"] = runs("S1", 1, n=1, seed_kb=0)
    if "S2" in want:
        results["S2"] = runs("S2", a.runs, n=16, seed_kb=SEED_KB)
    if "S3" in want:
        results["S3_100ms"] = runs("S3_100ms", 1, n=16, seed_kb=SEED_KB, delay=0.05)
        results["S3_200ms"] = runs("S3_200ms", 1, n=16, seed_kb=SEED_KB, delay=0.10)
    if "S4" in want:
        results["S4"] = runs("S4", 1, n=4, seed_kb=0)
    if "S5" in want:
        results["S5_uncapped"] = runs("S5_uncapped", a.runs, n=16, seed_kb=SEED_KB, up_kb=0, leechers=4)
        results["S5_capped"] = runs("S5_capped", a.runs, n=16, seed_kb=SEED_KB, up_kb=1024, leechers=4)
    if "S6" in want:
        for mode in ("tcp", "utp", "mixed"):
            r = transport_run(mode, data, src, work)
            print(json.dumps(r, ensure_ascii=False), flush=True)
            results[f"S6_{mode}"] = [r]
    if "S7" in want:
        results["S7"] = runs("S7", 1, n=16, seed_kb=SEED_KB, kill_after=40.0)
    if "S8" in want:
        results["S8"] = runs("S8", 1, n=16, seed_kb=SEED_KB, tracker=True)

    def med(key: str) -> float:
        return statistics.median([r["mb_s"] for r in results.get(key, [])] or [0.0])

    summary: dict = {}
    if "S2" in results:
        m = med("S2")
        disk_slow = any(r["disk_probe"] < 1.25 * 114 or "磁盘跟不上" in r["hints"] for r in results["S2"])
        summary["S2"] = {"median_mb_s": m, "gate": 114, "pass": m >= 114,
                         "note": "磁盘受限" if m < 114 and disk_slow else ""}
    if "S5_capped" in results:
        m0, m1 = med("S5_uncapped"), med("S5_capped")
        summary["S5"] = {"uncapped_median": m0, "capped_median": m1, "ratio": round(m1 / m0, 3) if m0 else 0,
                         "pass": bool(m0) and m1 >= 0.95 * m0}
    for k in results:
        if not k.startswith(("S2", "S5")):
            summary[k] = {"mb_s": med(k)}
    print("SUMMARY " + json.dumps(summary, ensure_ascii=False), flush=True)
    if a.json:
        Path(a.json).write_text(json.dumps({"results": results, "summary": summary}, ensure_ascii=False, indent=1),
                                "utf-8")
    if not a.keep:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
