"""v0.14 MediaDownloader (engines/base.py): the declared change for every platform and the ``refresh`` hook.

Offline: a Range-capable server on 127.0.0.1 in this process, output under ``og_tmp`` (C:, NTFS).

* sparse .part files: a chunked download preallocates its .part sparse (nothing allocated, no zeros written) and the
  finished file is an ordinary one again, byte-identical; ``preallocate`` of 1 GiB allocates nothing; a failing
  FSCTL_SET_SPARSE (exFAT / FAT32 / a network drive answer like that) or a volume without sparse support falls back to
  v0.13's ``f.truncate``; a .part + chunk table of v0.13 resumes as before
* a full disk: two parallel 64 MiB chunked files, ENOSPC from 80 % of one on: both sparse .part files and their chunk
  tables stay, the task stops as a local disk problem (it waits at the disk gate), and after room is back both resume
  from their tables and come out byte-identical; a resumed sparse .part that fills the disk again keeps its data too;
  a single-stream .part and the .part of the truncate fallback still go (v0.13)
* the 保留空间 check counts what the task's other sparse files still have to write: two files that each fit alone but
  not together -> the second is refused with ``RESERVE_TAG``; a resumed sparse .part counts its missing ranges; a file
  that ended (done or failed) no longer counts; with none in flight the check is v0.13's
* ``fetch(refresh=...)``: 403 / 410 / a 404 of an expired link -> exactly one ``refresh()``, the .part and its table are
  kept and the download resumes; ranges still refused in parallel -> one range at a time on one connection; the last
  failure keeps the .part; ``refresh=None`` is v0.13 (retries, then the .part goes, the HTTP error is raised)
* everything else is v0.13's: 23 scenarios (one stream, parallel ranges, leftovers, the size cap, 保留空间, a full
  disk, the pool, dry-run) run in child processes on 64574b0's code (the gate's ``git archive``) and on this tree give
  the same requests, events, errors and files - except the declared full disk on a chunked .part
"""
from __future__ import annotations

import ctypes
import errno
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone.core import task_state as TS
from cozone.core.errors import DiskFullError
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base
from tools.archive_package import package_at

pytestmark = pytest.mark.skipif(os.name != "nt", reason="sparse .part files are a Windows / NTFS feature")

MB = 1024 * 1024
BIG = os.urandom(64 * MB)                  # chunked (CHUNK_MIN is 8 MB)
BIG2 = os.urandom(64 * MB)
MID = os.urandom(24 * MB)
SMALL = os.urandom(300 * 1024)             # one stream


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def allocated(path) -> int:
    """Bytes the volume allocated for ``path`` (GetCompressedFileSizeW)."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.GetCompressedFileSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    k.GetCompressedFileSizeW.restype = wintypes.DWORD
    hi = wintypes.DWORD()
    lo = k.GetCompressedFileSizeW(str(path), ctypes.byref(hi))
    return (hi.value << 32) | lo


@pytest.fixture(autouse=True)
def _offline_and_fast(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(base, "DRY_RUN", False)
    monkeypatch.setattr(base, "RETRY_BACKOFF_STEP", 0.02)
    monkeypatch.setattr(base, "RETRY_BACKOFF_MAX", 0.05)


# ====================================================================== the server
class Site:
    """``/<name>?tok=<t>[&expire=<unix>]``: ``files[name]`` with Range support.  Per token: ``refuse`` (403 at once),
    ``refuse_after`` (``(bytes, status)``: that status once that many bytes of it were served), ``refuse_parallel``
    (403 while another request of it streams, after a short grace for a stream the client has just closed), ``rate``
    (bytes/s per response); per file ``rate`` and ``gate`` (bounded range requests wait for the event)."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.lock = threading.Lock()
        self.port = 0
        self.reset()

    def reset(self):
        with self.lock:
            self.requests: list[tuple] = []       # (name, tok, range, status)
            self.served: Counter = Counter()      # name -> body bytes sent
            self.tok_served: Counter = Counter()  # tok -> body bytes sent
            self.streaming: Counter = Counter()   # tok -> responses streaming now
            self.max_streaming: Counter = Counter()
            self.refuse: set = set()
            self.refuse_after: dict = {}
            self.refuse_parallel: set = set()
            self.rate: dict = {}                  # file name or token -> bytes/s per response
            self.gate: dict = {}

    def url(self, name: str, tok: str = "a", **q) -> str:
        extra = "".join(f"&{k}={v}" for k, v in q.items())
        return f"http://127.0.0.1:{self.port}/{name}?tok={tok}{extra}"


@pytest.fixture(scope="module")
def site():
    s = Site()
    s.files.update({"big.mp4": BIG, "big2.mp4": BIG2, "mid.mp4": MID, "mid2.mp4": MID, "small.jpg": SMALL})

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            u = urlsplit(self.path)
            name, tok = u.path.strip("/"), (parse_qs(u.query).get("tok") or [""])[0]
            rng = self.headers.get("Range")
            data = s.files.get(name)
            if tok in s.refuse_parallel:
                t0 = time.monotonic()
                while s.streaming[tok] > 0 and time.monotonic() - t0 < 0.15:
                    time.sleep(0.005)
            code = 206 if rng else 200
            with s.lock:                             # (the decision and the count are one step)
                status = 0
                if data is None:
                    status = 404
                elif tok in s.refuse or (tok in s.refuse_parallel and s.streaming[tok] > 0):
                    status = 403
                elif tok in s.refuse_after and s.tok_served[tok] >= s.refuse_after[tok][0]:
                    status = s.refuse_after[tok][1]
                s.requests.append((name, tok, rng, status or code))
                if not status:
                    s.streaming[tok] += 1
                    s.max_streaming[tok] = max(s.max_streaming[tok], s.streaming[tok])
            if status:
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = 0, len(data) - 1
            if rng:
                a, _, b = rng.split("=", 1)[1].partition("-")
                start = int(a)
                end = min(int(b), len(data) - 1) if b else len(data) - 1
                bounded = bool(b)
            else:
                bounded = False
            try:
                gate = s.gate.get(name)
                if gate is not None and bounded:
                    gate.wait(30)
                self.send_response(code)
                if rng:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                body = data[start:end + 1]
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", f'"{name}"')
                self.end_headers()
                rate = s.rate.get(tok) or s.rate.get(name)
                step = 64 * 1024
                t0 = time.monotonic()
                for i in range(0, len(body), step):
                    piece = body[i:i + step]
                    self.wfile.write(piece)
                    with s.lock:
                        s.served[name] += len(piece)
                        s.tok_served[tok] += len(piece)
                    if rate:
                        d = t0 + (i + len(piece)) / rate - time.monotonic()
                        if d > 0:
                            time.sleep(d)
            except OSError:
                pass
            finally:
                with s.lock:
                    s.streaming[tok] -= 1

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    s.port = srv.server_address[1]
    yield s
    srv.shutdown()


def _spec(out: Path, **opts) -> TaskSpec:
    o = dict(file_workers=2, chunks=4, timeout=10, sleep=0)
    o.update(opts)
    return TaskSpec(url="https://www.bilibili.com/video/BV1xx411c7mD", platform="bilibili", kind="single",
                    out_dir=str(out), options=TaskOptions(**o))


def _dl(out: Path, em=None, **opts) -> base.MediaDownloader:
    return base.MediaDownloader(_spec(out, **opts), em or Emitter(io.StringIO()))


def _events(em: Emitter) -> list[dict]:
    return [parse_line(ln) for ln in em._stream.getvalue().splitlines()]


def _logs(em: Emitter) -> str:
    return "\n".join(e.get("msg", "") for e in _events(em) if e.get("t") == "log")


# ====================================================================== sparse preallocation
def test_preallocate_one_gib_allocates_nothing_and_is_fast(og_tmp):
    p = og_tmp / "pre.part"
    t = time.perf_counter()
    with open(p, "wb") as f:
        assert base.preallocate(f, 1024 * MB, base.sparse_capable(p)) is True
    dt = time.perf_counter() - t
    assert p.stat().st_size == 1024 * MB and base.is_sparse(p)
    assert allocated(p) < MB, allocated(p)
    assert dt < 0.5, f"preallocating 1 GiB took {dt:.3f} s (the bandwidth bench gates < 0.1 s)"
    assert base._clear_sparse(p) and not base.is_sparse(p)


def test_a_chunked_download_writes_a_sparse_part_and_ends_an_ordinary_file(site, og_tmp, monkeypatch):
    site.reset()
    seen: list = []
    orig = base.MediaDownloader._chunked

    def spy(self, urls, idx, part, side, headers, cmap, **kw):
        seen.append((base.is_sparse(part), part.stat().st_size, allocated(part)))
        return orig(self, urls, idx, part, side, headers, cmap, **kw)

    monkeypatch.setattr(base.MediaDownloader, "_chunked", spy)
    em = Emitter(io.StringIO())
    dl = _dl(og_tmp, em)
    path = og_tmp / "bilibili" / "a.mp4"
    dl.fetch(site.url("big.mp4"), path)
    dl.pool.shutdown(wait=True)
    assert seen and seen[0][:2] == (True, len(BIG)), seen
    assert seen[0][2] < 8 * MB, "a sparse .part allocates as its data arrives"
    assert path.read_bytes() == BIG and not base.is_sparse(path), "the finished file is an ordinary one"
    assert not path.with_name("a.mp4.part").exists() and not path.with_name("a.mp4.part.json").exists()
    assert dl._pending.total() == 0, "nothing stays counted after the file"


def test_a_failing_fsctl_falls_back_to_truncate(site, og_tmp, monkeypatch):
    """FSCTL_SET_SPARSE fails (what exFAT / FAT32 answer): v0.13's f.truncate preallocates the .part, nothing is
    counted as pending, and the download is the same."""
    site.reset()
    monkeypatch.setattr(base, "_set_sparse", lambda f, on=True: False)
    truncated: list = []
    real_open = open

    class Spy:
        def __init__(self, f):
            self._f = f

        def truncate(self, size=None):
            truncated.append(size)
            return self._f.truncate(size)

        def __getattr__(self, n):
            return getattr(self._f, n)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return self._f.__exit__(*a)

    def fake_open(file, mode="r", *a, **k):
        f = real_open(file, mode, *a, **k)
        return Spy(f) if str(file).endswith(".part") and mode in ("wb", "r+b") else f

    monkeypatch.setattr(base, "open", fake_open, raising=False)
    pend: list = []
    orig = base.MediaDownloader._chunked

    def spy(self, *a, **kw):
        with self._pending.lock:
            pend.append(self._pending.total())
        return orig(self, *a, **kw)

    monkeypatch.setattr(base.MediaDownloader, "_chunked", spy)
    dl = _dl(og_tmp, min_free_mb=1)
    path = og_tmp / "bilibili" / "t.mp4"
    dl.fetch(site.url("mid.mp4"), path)
    dl.pool.shutdown(wait=True)
    assert truncated == [len(MID)], truncated
    assert path.read_bytes() == MID and not base.is_sparse(path)
    assert pend == [0], "the truncated .part took its space at once: nothing counts as pending"


def test_a_volume_without_sparse_files_or_a_network_drive_is_not_used_sparse(monkeypatch):
    class K:
        drive, flags = 3, base.FILE_SUPPORTS_SPARSE_FILES

        def GetVolumePathNameW(self, path, buf, n):  # noqa: N802
            buf.value = "X:\\"
            return True

        def GetDriveTypeW(self, root):  # noqa: N802
            return self.drive

        def GetVolumeInformationW(self, root, a, b, c, d, flags, fs, n):  # noqa: N802
            flags._obj.value = self.flags
            return True

    k = K()
    monkeypatch.setattr(base, "_kernel32", lambda: k)
    monkeypatch.setattr(base, "_sparse_volumes", {})
    assert base.sparse_capable("X:\\dl\\a.mp4.part") is True
    monkeypatch.setattr(base, "_sparse_volumes", {})
    k.flags = 0x3                                        # exFAT / FAT32: no FILE_SUPPORTS_SPARSE_FILES
    assert base.sparse_capable("X:\\dl\\a.mp4.part") is False
    monkeypatch.setattr(base, "_sparse_volumes", {})
    k.flags, k.drive = base.FILE_SUPPORTS_SPARSE_FILES, base.DRIVE_REMOTE
    assert base.sparse_capable("X:\\dl\\a.mp4.part") is False, "a network drive always uses f.truncate"


def test_a_v013_part_and_chunk_table_resume_as_before(site, og_tmp, monkeypatch):
    """A zero-filled .part + chunk table of v0.13: only the missing bytes are fetched, nothing is counted as pending,
    the result is byte-identical."""
    site.reset()
    folder = og_tmp / "bilibili"
    folder.mkdir()
    total, n = len(MID), 4
    size = -(-total // n)
    chunks, buf = [], bytearray(total)
    for i in range(n):
        s, e = i * size, min(total, (i + 1) * size)
        d = (e - s) // 3 if i % 2 == 0 else 0
        buf[s:s + d] = MID[s:s + d]
        chunks.append([s, e, d])
    (folder / "v13.mp4.part").write_bytes(bytes(buf))
    (folder / "v13.mp4.part.json").write_text(json.dumps({"total": total, "chunks": chunks}), "utf-8")
    assert not base.is_sparse(folder / "v13.mp4.part")
    dl = _dl(og_tmp, min_free_mb=1)
    pend: list = []
    orig = base.MediaDownloader._chunked

    def spy(self, *a, **kw):
        with self._pending.lock:
            pend.append(self._pending.total())
        return orig(self, *a, **kw)

    monkeypatch.setattr(base.MediaDownloader, "_chunked", spy)
    dl.fetch(site.url("mid.mp4"), folder / "v13.mp4")
    dl.pool.shutdown(wait=True)
    assert (folder / "v13.mp4").read_bytes() == MID
    assert site.served["mid.mp4"] == sum(e - s - d for s, e, d in chunks)
    assert pend == [0]


# ====================================================================== a full disk
class _Disk:
    """Writes to .part files through base.open: ENOSPC once ``full``; ``trip`` = (file name, fraction): the write that
    would take that file past the fraction of its size fills the disk."""

    def __init__(self):
        self.full = False
        self.trip: tuple = ()
        self.written: Counter = Counter()
        self.lock = threading.Lock()


@pytest.fixture
def disk_writes(monkeypatch):
    state = _Disk()
    real_open = open

    class F:
        def __init__(self, f, name):
            self._f, self._name = f, name

        def write(self, b):
            with state.lock:
                if not state.full and state.trip and state.trip[0] == self._name:
                    total = state.trip[2]
                    if state.written[self._name] + len(b) >= state.trip[1] * total:
                        state.full = True
                if state.full:
                    raise OSError(errno.ENOSPC, "No space left on device")
                state.written[self._name] += len(b)
            return self._f.write(b)

        def __getattr__(self, n):
            return getattr(self._f, n)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return self._f.__exit__(*a)

    def fake_open(file, mode="r", *a, **k):
        f = real_open(file, mode, *a, **k)
        if str(file).endswith(".part") and any(c in mode for c in "wa+"):
            return F(f, Path(str(file)).name)
        return f

    monkeypatch.setattr(base, "open", fake_open, raising=False)
    return state


def _table(part: Path) -> dict:
    return json.loads(part.with_name(part.name + ".json").read_text("utf-8"))


def test_two_parallel_sparse_files_keep_their_parts_and_tables_on_a_full_disk(site, og_tmp, disk_writes):
    site.reset()
    site.rate["big.mp4"] = 32 * MB                      # per response: x reaches 80 % in about 0.4 s ...
    site.rate["big2.mp4"] = 4 * MB                      # ... while y has a few MB: both are in flight
    disk_writes.trip = ("x.mp4.part", 0.8, len(BIG))
    folder = og_tmp / "bilibili" / "up"
    em = Emitter(io.StringIO())
    dl = _dl(og_tmp, em)
    x, y = folder / "x.mp4", folder / "y.mp4"
    dl.add(site.url("big.mp4"), x)
    dl.add(site.url("big2.mp4"), y)
    with pytest.raises(DiskFullError) as ei:
        dl.wait()
    assert ei.value.local == "disk" and isinstance(em.local_error, DiskFullError)
    fails = [e for e in _events(em) if e.get("t") == "file" and e.get("status") == "fail"]
    assert len(fails) == 2 and all(e.get("local") is True for e in fails), fails
    assert em.failed == [] and em.ok == 0
    missing = {}
    for p, data in ((x, BIG), (y, BIG2)):
        part = p.with_name(p.name + ".part")
        assert part.exists() and part.stat().st_size == len(data) and base.is_sparse(part), p.name
        t = _table(part)
        assert t["total"] == len(data) and len(t["chunks"]) == 4, t
        done = sum(c[2] for c in t["chunks"])
        assert 0 < done < len(data), (p.name, done)
        with open(part, "rb") as f:                          # the table claims only bytes the file holds
            for s, _end, d in t["chunks"]:
                f.seek(s)
                assert f.read(d) == data[s:s + d]
        missing[p.name] = len(data) - done
    assert missing["x.mp4"] <= 0.25 * len(BIG)
    # room again: the next attempt resumes both from their tables, byte-identical
    disk_writes.full, disk_writes.trip = False, ()
    site.reset()
    em2 = Emitter(io.StringIO())
    dl2 = _dl(og_tmp, em2)
    dl2.add(site.url("big.mp4"), x)
    dl2.add(site.url("big2.mp4"), y)
    dl2.wait()
    assert em2.ok == 2 and em2.fail == 0
    assert sha(x.read_bytes()) == sha(BIG) and sha(y.read_bytes()) == sha(BIG2)
    assert site.served["big.mp4"] == missing["x.mp4"] and site.served["big2.mp4"] == missing["y.mp4"]
    assert not base.is_sparse(x) and not base.is_sparse(y)
    assert not list(folder.glob("*.part*"))


def test_a_full_disk_still_removes_a_single_stream_part(site, og_tmp, disk_writes):
    """v0.13's rule for a small single-stream file is unchanged (also pinned by test_disk_guard)."""
    site.reset()
    disk_writes.full = True
    folder = og_tmp / "weibo" / "someone"
    dl = _dl(og_tmp, chunks=1, file_workers=1)
    with pytest.raises(DiskFullError):
        dl.fetch(site.url("small.jpg"), folder / "s.jpg")
    dl.pool.shutdown(wait=True)
    assert not list(folder.glob("*.part*"))


def test_a_full_disk_removes_the_part_of_the_truncate_fallback(site, og_tmp, disk_writes, monkeypatch):
    """Without a sparse .part (a volume without sparse files) a chunked .part goes on a full disk, as in v0.13."""
    site.reset()
    monkeypatch.setattr(base, "_set_sparse", lambda f, on=True: False)
    disk_writes.trip = ("f.mp4.part", 0.5, len(MID))
    folder = og_tmp / "bilibili" / "up"
    dl = _dl(og_tmp)
    with pytest.raises(DiskFullError):
        dl.fetch(site.url("mid.mp4"), folder / "f.mp4")
    dl.pool.shutdown(wait=True)
    assert not list(folder.glob("*.part*"))


# ====================================================================== 保留空间 with sparse files in flight
@pytest.fixture
def free(monkeypatch):
    """``free(bytes)``: what free_space says for every folder from now on."""
    box = {"free": 100 * 1024 * MB}
    monkeypatch.setattr(base, "free_space", lambda p: (box["free"], 200 * 1024 * MB))

    def set_(n):
        box["free"] = int(n)

    return set_


def test_two_files_that_fit_alone_but_not_together_refuse_the_second(site, og_tmp, free):
    site.reset()
    gate = threading.Event()
    site.gate["mid.mp4"] = gate                          # the first file's ranges wait: nothing of it is written yet
    free(140 * MB)                                       # 保留空间 100 MB: 24 MB fit once, not twice
    folder = og_tmp / "bilibili" / "up"
    em = Emitter(io.StringIO())
    dl = _dl(og_tmp, em, min_free_mb=100)
    a, b = folder / "a.mp4", folder / "b.mp4"
    try:
        dl.add(site.url("mid.mp4"), a)
        t0 = time.monotonic()
        while time.monotonic() - t0 < 10:
            with dl._pending.lock:
                if dl._pending.total() == len(MID):
                    break
            time.sleep(0.01)
        with pytest.raises(DiskFullError) as ei:
            dl.fetch(site.url("mid2.mp4"), b)
        msg = str(ei.value)
        assert TS.RESERVE_TAG in msg and "这个文件需要 24 MB" in msg, msg
        assert not b.with_name("b.mp4.part").exists()
    finally:
        gate.set()                                       # (a failed assertion must not leave the ranges waiting)
    with pytest.raises(DiskFullError):
        dl.wait()                                        # (the task stopped on the refusal ...)
    assert a.read_bytes() == MID                         # (... the first file still finished, as in v0.13)
    with dl._pending.lock:
        assert dl._pending.total() == 0 and not dl._pending._left, "a finished file leaves the registry"
    site.gate.clear()
    dl2 = _dl(og_tmp, min_free_mb=100)                   # alone it fits
    dl2.fetch(site.url("mid2.mp4"), b)
    dl2.pool.shutdown(wait=True)
    assert b.read_bytes() == MID


def test_a_resumed_sparse_part_counts_its_missing_ranges(site, og_tmp, free, disk_writes):
    site.reset()
    disk_writes.trip = ("r.mp4.part", 0.5, len(MID))
    folder = og_tmp / "bilibili" / "up"
    dl = _dl(og_tmp)
    with pytest.raises(DiskFullError):
        dl.fetch(site.url("mid.mp4"), folder / "r.mp4")
    dl.pool.shutdown(wait=True)
    part = folder / "r.mp4.part"
    assert base.is_sparse(part)
    left = len(MID) - sum(c[2] for c in _table(part)["chunks"])
    disk_writes.full, disk_writes.trip = False, ()
    free(100 * MB + left - MB)                           # 保留空间 100 MB: the missing ranges do not fit
    dl2 = _dl(og_tmp, min_free_mb=100)
    with pytest.raises(DiskFullError) as ei:
        dl2.fetch(site.url("mid.mp4"), folder / "r.mp4")
    dl2.pool.shutdown(wait=True)
    assert TS.RESERVE_TAG in str(ei.value) and part.exists() and part.with_name("r.mp4.part.json").exists()
    free(100 * MB + left + MB)
    dl3 = _dl(og_tmp, min_free_mb=100)
    dl3.fetch(site.url("mid.mp4"), folder / "r.mp4")
    dl3.pool.shutdown(wait=True)
    assert (folder / "r.mp4").read_bytes() == MID


def test_a_resumed_sparse_part_keeps_its_data_when_the_disk_fills_again(site, og_tmp, disk_writes):
    """The disk gate let the task go on, the resume of a sparse .part fills the disk once more: the .part and its table
    stay again (with what the resume added), and the next attempt still needs only the missing bytes."""
    site.reset()
    disk_writes.trip = ("g.mp4.part", 0.3, len(MID))
    folder = og_tmp / "bilibili" / "up"
    path, part = folder / "g.mp4", folder / "g.mp4.part"
    dl = _dl(og_tmp)
    with pytest.raises(DiskFullError):
        dl.fetch(site.url("mid.mp4"), path)
    dl.pool.shutdown(wait=True)
    done1 = sum(c[2] for c in _table(part)["chunks"])
    disk_writes.full, disk_writes.trip = False, ("g.mp4.part", 0.6, len(MID))     # room for a while, then full again
    dl2 = _dl(og_tmp)
    with pytest.raises(DiskFullError):
        dl2.fetch(site.url("mid.mp4"), path)
    dl2.pool.shutdown(wait=True)
    assert part.exists() and base.is_sparse(part), "the resumed sparse .part keeps what it holds"
    t = _table(part)
    done2 = sum(c[2] for c in t["chunks"])
    assert done1 < done2 < len(MID), (done1, done2)
    with open(part, "rb") as f:                          # (the table claims only bytes the file holds)
        for s, _end, d in t["chunks"]:
            f.seek(s)
            assert f.read(d) == MID[s:s + d]
    disk_writes.full, disk_writes.trip = False, ()
    site.reset()
    dl3 = _dl(og_tmp)
    dl3.fetch(site.url("mid.mp4"), path)
    dl3.pool.shutdown(wait=True)
    assert path.read_bytes() == MID and site.served["mid.mp4"] == len(MID) - done2


def test_a_failed_sparse_file_no_longer_counts_as_pending(site, og_tmp, free, monkeypatch):
    """A sparse chunked file that fails (refresh=None, a 403 from half the file on: v0.13's retries, then the .part
    goes) leaves the task's registry at once - the next files must see the free space as it is."""
    site.reset()
    site.refuse_after["old"] = (len(BIG) // 2, 403)
    free(100 * 1024 * MB)
    seen: list = []
    orig = base.MediaDownloader._chunked

    def spy(self, *a, **kw):
        with self._pending.lock:
            seen.append(self._pending.total())
        return orig(self, *a, **kw)

    monkeypatch.setattr(base.MediaDownloader, "_chunked", spy)
    dl = _dl(og_tmp, min_free_mb=100, timeout=5)
    with pytest.raises(OSError):
        dl.fetch(site.url("big.mp4", "old"), og_tmp / "bilibili" / "up" / "f.mp4")
    dl.pool.shutdown(wait=True)
    assert seen and seen[0] == len(BIG), "while it ran the sparse file counted with what it still had to write"
    with dl._pending.lock:
        assert dl._pending.total() == 0 and not dl._pending._left


def test_without_files_in_flight_the_check_is_v013s(og_tmp, free):
    free(3.5 * 1024 * MB)
    dl = _dl(og_tmp, min_free_mb=2048)
    with pytest.raises(DiskFullError) as ei:
        dl._check_room(int(1.6 * 1024 * MB))
    assert str(ei.value) == f"磁盘空间不足：剩余 3.5 GB，这个文件需要 1.6 GB，下载后会{TS.RESERVE_TAG} 2 GB"
    dl.pool.shutdown(wait=True)


def test_the_check_counts_what_sparse_files_in_flight_still_write(og_tmp, free):
    """What the task's sparse files still have to write is taken from the free space (and said so: 「剩余」 is what is
    left for this file); a passing check with ``hold`` registers the file in the same step."""
    free(3584 * MB)
    em = Emitter(io.StringIO())
    dl = _dl(og_tmp, em, min_free_mb=2048)
    other = object()
    with dl._pending.lock:
        dl._pending.put(other, lambda: 1200 * MB)
    dl._check_room(200 * MB)                                    # 3584 - 1200 - 200 >= 2048: fits
    mine = object()
    dl._check_room(300 * MB, hold=(mine, 300 * MB))
    with dl._pending.lock:
        assert dl._pending.total() == 1500 * MB
        assert dl._pending.total(exclude=mine) == 1200 * MB
    dl2 = _dl(og_tmp, em, min_free_mb=2048)                     # (another downloader of the same task)
    with pytest.raises(DiskFullError) as ei:
        dl2._check_room(512 * MB)                               # 3584 - 1500 - 512 < 2048
    assert str(ei.value) == (f"磁盘空间不足：剩余 {TS.gb_text(2084 * MB)}，这个文件需要 512 MB，下载后会"
                             f"{TS.RESERVE_TAG} 2 GB")
    dl._pending.drop(other)
    dl._pending.drop(mine)
    with dl._pending.lock:
        assert dl._pending.total() == 0
    for d in (dl, dl2):
        d.pool.shutdown(wait=True)


def test_the_pending_registry_is_one_per_task(og_tmp):
    em = Emitter(io.StringIO())
    a, b, c = _dl(og_tmp, em), _dl(og_tmp, em.side()), _dl(og_tmp)
    assert a._pending is b._pending and a._pending is not c._pending
    for d in (a, b, c):
        d.pool.shutdown(wait=True)


# ====================================================================== refresh
def test_a_refused_single_stream_link_is_refreshed_once_and_resumes(site, og_tmp):
    site.reset()
    site.refuse_after["old"] = (1, 403)                  # the first response streams on, later ones are refused
    site.rate["old"] = 1 * MB
    calls: list = []
    dl = _dl(og_tmp, chunks=1, file_workers=1)
    path = og_tmp / "youtube" / "s.jpg"

    def refresh():
        calls.append(1)
        return site.url("small.jpg", "new")

    real_stream = base.MediaDownloader._stream

    def cut(self, r, part, mode, have, total, can_switch):
        # the first response breaks off after 100 KB (what a dropped connection leaves): the retry is refused
        if not have:
            with open(part, mode) as f:
                for block in r.iter_content(chunk_size=50 * 1024):
                    f.write(block)
                    if f.tell() >= 100 * 1024:
                        break
            raise OSError("连接中断")
        return real_stream(self, r, part, mode, have, total, can_switch)

    base_stream, base.MediaDownloader._stream = base.MediaDownloader._stream, cut
    try:
        dl.fetch(site.url("small.jpg", "old"), path, refresh=refresh)
    finally:
        base.MediaDownloader._stream = base_stream
    dl.pool.shutdown(wait=True)
    assert path.read_bytes() == SMALL and calls == [1]
    new = [r for r in site.requests if r[1] == "new"]
    assert new and new[0][2] and new[0][2].startswith("bytes=") and new[0][2] != "bytes=0-", \
        "the fresh link resumes from the .part"


@pytest.mark.parametrize("how", ["403", "410", "expired404"])
def test_a_refused_chunked_download_refreshes_once_and_keeps_its_table(site, og_tmp, how):
    site.reset()
    if how in ("403", "410"):
        site.refuse_after["old"] = (len(BIG) // 2, int(how))    # the old link is refused from half the file on
    calls: list = []
    em = Emitter(io.StringIO())
    dl = _dl(og_tmp, em)
    path = og_tmp / "youtube" / "c.mp4"

    def refresh():
        calls.append(1)
        return [site.url("big.mp4", "new")]

    if how == "expired404":
        # a link whose expire time passed answers 404
        dl.fetch(site.url("missing.mp4", "old", expire=int(time.time()) - 60), path, refresh=refresh)
    else:
        dl.fetch(site.url("big.mp4", "old"), path, refresh=refresh)
    dl.pool.shutdown(wait=True)
    assert path.read_bytes() == BIG and calls == [1], (calls, site.requests[-5:])
    if how != "expired404":
        assert site.served["big.mp4"] < 1.5 * len(BIG), "the table was kept: nothing was fetched twice"
        resumed = [r for r in site.requests if r[1] == "new" and r[2] and r[3] == 206]
        assert resumed, "the fresh link fetched ranges"
    assert "已重新获取地址" in _logs(em)


def test_a_404_of_a_link_without_an_expiry_is_no_refusal(site, og_tmp):
    site.reset()
    calls: list = []
    dl = _dl(og_tmp, chunks=1, file_workers=1)
    with pytest.raises(OSError) as ei:
        dl.fetch(site.url("missing.mp4", "a"), og_tmp / "youtube" / "m.mp4", refresh=lambda: calls.append(1))
    dl.pool.shutdown(wait=True)
    assert calls == [] and "404" in str(ei.value)


def test_parallel_ranges_still_refused_after_the_refresh_go_one_at_a_time(site, og_tmp):
    site.reset()
    # (refused early: every range still has megabytes to go on the fresh link, so a second one always meets the first
    # one streaming - at 3/4 a range left with less than the site's 0.15 s grace let the second in now and then, and
    # the switch to one range at a time never came; about 1 run in 10 under a loaded machine)
    site.refuse_after["old"] = (len(BIG) // 4, 403)
    site.refuse_parallel.add("new")                    # the fresh link refuses a second stream at a time
    site.rate["new"] = 16 * MB
    em = Emitter(io.StringIO())
    dl = _dl(og_tmp, em)
    path = og_tmp / "youtube" / "p.mp4"
    dl.fetch(site.url("big.mp4", "old"), path, refresh=lambda: site.url("big.mp4", "new"))
    dl.pool.shutdown(wait=True)
    assert path.read_bytes() == BIG
    assert site.max_streaming["new"] == 1, "one connection at a time on the fresh link"
    assert "逐段单连接" in _logs(em)
    assert site.served["big.mp4"] < 1.5 * len(BIG)


def test_the_last_failure_keeps_the_part_with_refresh(site, og_tmp):
    site.reset()
    site.refuse_after["old"] = (len(BIG) // 2, 403)
    site.refuse.add("new")
    calls: list = []
    dl = _dl(og_tmp)
    path = og_tmp / "youtube" / "k.mp4"
    with pytest.raises(OSError) as ei:
        dl.fetch(site.url("big.mp4", "old"), path, refresh=lambda: calls.append(1) or site.url("big.mp4", "new"))
    dl.pool.shutdown(wait=True)
    assert calls == [1] and "403" in str(ei.value)
    part = path.with_name("k.mp4.part")
    assert part.exists() and part.with_name("k.mp4.part.json").exists()
    assert 0 < sum(c[2] for c in _table(part)["chunks"]) < len(BIG)


@pytest.mark.parametrize("answer", ["raises", "empty"])
def test_a_refresh_that_fails_ends_the_file_with_its_part_kept(site, og_tmp, answer):
    site.reset()
    site.refuse_after["old"] = (len(BIG) // 2, 403)

    def refresh():
        if answer == "raises":
            raise RuntimeError("视频已删除")
        return []

    em = Emitter(io.StringIO())
    dl = _dl(og_tmp, em)
    path = og_tmp / "youtube" / "f.mp4"
    with pytest.raises(OSError):
        dl.fetch(site.url("big.mp4", "old"), path, refresh=refresh)
    dl.pool.shutdown(wait=True)
    assert path.with_name("f.mp4.part").exists()
    if answer == "raises":
        assert "重新获取下载地址失败" in _logs(em)


def test_without_refresh_a_403_is_v013(site, og_tmp):
    """refresh=None: the 403 is retried like any HTTP error (retries + mirrors - 1 attempts), then the .part goes and
    the HTTPError is raised."""
    import requests

    site.reset()
    site.refuse.add("old")
    dl = _dl(og_tmp, chunks=1, file_workers=1, timeout=5)
    path = og_tmp / "bilibili" / "n.jpg"
    with pytest.raises(requests.HTTPError) as ei:
        dl.fetch(site.url("small.jpg", "old"), path)
    dl.pool.shutdown(wait=True)
    assert ei.value.response.status_code == 403
    assert len(site.requests) == dl.retries
    assert not list(path.parent.glob("*.part*"))


def test_without_refresh_a_chunked_403_is_v013(site, og_tmp):
    site.reset()
    site.refuse_after["old"] = (len(BIG) // 2, 403)
    dl = _dl(og_tmp, timeout=5)
    path = og_tmp / "bilibili" / "n.mp4"
    with pytest.raises(OSError):
        dl.fetch(site.url("big.mp4", "old"), path)
    dl.pool.shutdown(wait=True)
    assert not list(path.parent.glob("*.part*")), "the .part and its table go after the last attempt (v0.13)"


# ====================================================================== refresh=None: the rest is v0.13's
# The probe below runs in a child process, once with the 64574b0 archive (the gate's cache) and once with this tree,
# each with a server of its own on 127.0.0.1.  It records the requests (in order for one stream, sorted for parallel
# ranges), the events other than byte progress, the error and the files left behind (content, chunk tables).
V013_PROBE = r'''
import errno
import hashlib
import io
import json
import random
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

TREE, OUT, WORK, PACKAGE = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
sys.path.insert(0, TREE)

events = import_module(f"{PACKAGE}.core.events")
models = import_module(f"{PACKAGE}.core.models")
base = import_module(f"{PACKAGE}.engines.base")
Emitter, parse_line = events.Emitter, events.parse_line
TaskOptions, TaskSpec = models.TaskOptions, models.TaskSpec

base.RETRY_BACKOFF_STEP = 0.0
base.RETRY_BACKOFF_MAX = 0.0
MB = 1 << 20
rnd = random.Random(20261106)
FILES = {"small": rnd.randbytes(300 * 1024), "mid": rnd.randbytes(24 * MB)}
LOG: dict = {}
COUNT: dict = {}
LOCK = threading.Lock()


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):  # noqa: N802
        u = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        tok, mode = q.get("tok", ""), q.get("mode", "ok")
        data = FILES.get(u.path.strip("/"))
        size = len(data) if data else 0
        rng = self.headers.get("Range")
        start, end, bounded = 0, size - 1, False
        if rng:
            a, _, b = rng.split("=", 1)[1].partition("-")
            start, bounded = int(a), bool(b)
            end = min(int(b), size - 1) if b else size - 1
        with LOCK:
            n = COUNT[tok] = COUNT.get(tok, 0) + 1
            status = 206 if rng else 200
            if data is None or mode == "404":
                status = 404
            elif mode == "403" or (mode == "range403" and bounded and start == int(q["at"])):
                status = 403
            elif mode == "500once" and n == 1:
                status = 500
            elif rng and start >= size:
                status = 416
            elif mode == "norange" and (bounded or n > 1):
                status, start, end = 200, 0, size - 1
            LOG.setdefault(tok, []).append((rng, status))
        if status >= 400:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = data[start:end + 1]
        self.send_response(status)
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", f'"{u.path}-{size}"')
        self.end_headers()
        try:
            if mode == "cut" and n == 1:
                self.wfile.write(body[:100 * 1024])
                self.wfile.flush()
                self.close_connection = True
                return
            for i in range(0, len(body), 256 * 1024):
                self.wfile.write(body[i:i + 256 * 1024])
        except OSError:
            pass


class Srv(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass                                     # (the client closes probes and refused ranges early)


SRV = Srv(("127.0.0.1", 0), H)
threading.Thread(target=SRV.serve_forever, daemon=True).start()
PORT = SRV.server_address[1]


def url(name, tok, **q):
    return f"http://127.0.0.1:{PORT}/{name}?tok={tok}" + "".join(f"&{k}={v}" for k, v in q.items())


def norm(x, d):
    if isinstance(x, dict):
        return {k: norm(v, d) for k, v in x.items()}
    if isinstance(x, list):
        return [norm(v, d) for v in x]
    if isinstance(x, (str, BaseException)):
        return str(x).replace(str(d), "<dir>").replace(f"127.0.0.1:{PORT}", "127.0.0.1:PORT")
    return x


def files_of(d: Path) -> list:
    out = []
    for p in sorted(d.rglob("*")):
        if p.is_file():
            rel, data = p.relative_to(d).as_posix(), p.read_bytes()
            item = [rel, len(data), hashlib.sha256(data).hexdigest()[:16]]
            if rel.endswith(".json"):
                item.append(json.loads(data.decode("utf-8")))
            out.append(item)
    return out


class Full:
    """A .part opened for writing whose every write meets a full disk."""

    def __init__(self, f):
        self._f = f

    def write(self, b):
        raise OSError(errno.ENOSPC, "No space left on device")

    def __getattr__(self, n):
        return getattr(self._f, n)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return self._f.__exit__(*a)


def run(name, urls, fname="a.mp4", *, opts=None, pre=None, size=None, add=False, free=None, enospc=False,
        ordered=True, focus=None):
    d = WORK / name
    d.mkdir(parents=True)
    if pre:
        pre(d)
    o = dict(file_workers=2, chunks=4, timeout=10, sleep=0)
    o.update(opts or {})
    spec = TaskSpec(url="https://www.bilibili.com/video/BV1xx411c7mD", platform="bilibili", kind="single",
                    out_dir=str(d), options=TaskOptions(**o))
    em = Emitter(io.StringIO())
    real_free, real_open = base.free_space, open
    if free is not None:
        base.free_space = lambda p: (free, 1000 * 1024 * MB)
    if enospc:
        base.open = lambda f, mode="r", *a, **k: (Full(real_open(f, mode, *a, **k))
                                                 if str(f).endswith(".part") and mode != "rb"
                                                 else real_open(f, mode, *a, **k))
    dl = base.MediaDownloader(spec, em)
    err = None
    try:
        if add:
            for i, u in enumerate(urls):
                dl.add(u, d / "up" / f"f{i}.jpg")
            dl.wait()
        else:
            dl.fetch(urls, d / "up" / fname, size=size)
    except BaseException as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {norm(e, d)}"
    finally:
        dl.pool.shutdown(wait=True)
        base.free_space = real_free
        base.__dict__.pop("open", None)
    evs = [norm(ev, d) for ev in map(parse_line, em._stream.getvalue().splitlines())
           if ev.get("t") not in ("bytes", "progress")]
    toks = sorted({parse_qs(urlsplit(u).query)["tok"][0] for u in ([urls] if isinstance(urls, str) else urls)})
    reqs = {t: (LOG.get(t, []) if ordered else sorted(LOG.get(t, []), key=str)) for t in toks}
    rec = {"error": err, "events": evs if ordered else sorted(evs, key=lambda e: json.dumps(e, sort_keys=True)),
           "counts": [em.ok, em.skip, em.fail], "local": type(getattr(em, "local_error", None)).__name__,
           "requests": reqs, "files": norm(files_of(d), d)}
    return focus(rec) if focus else rec


def the_refused_range_only(rec):
    """Parallel ranges: how far the others got before the refusal stopped them depends on timing."""
    rec["requests"] = {t: [r for r in v if r[1] == 403] for t, v in rec["requests"].items()}
    rec["events"] = [e for e in rec["events"] if "段并行下载" not in str(e.get("msg", ""))]
    return rec


def the_fallback_only(rec):
    """A server that stops honouring Range: how many ranges asked before the first 200 stopped them is timing."""
    rec["requests"] = {t: [r for r in v if not r[0] or r[0].endswith("-")] + [any(r[0] and not r[0].endswith("-")
                                                                                and r[1] == 200 for r in v)]
                       for t, v in rec["requests"].items()}
    return rec


def v013_table(d: Path):
    total, n = len(FILES["mid"]), 4
    size = -(-total // n)
    chunks, buf = [], bytearray(total)
    for i in range(n):
        s, e = i * size, min(total, (i + 1) * size)
        k = (e - s) // 3 if i % 2 == 0 else 0
        buf[s:s + k] = FILES["mid"][s:s + k]
        chunks.append([s, e, k])
    (d / "up").mkdir()
    (d / "up" / "a.mp4.part").write_bytes(bytes(buf))
    (d / "up" / "a.mp4.part.json").write_text(json.dumps({"total": total, "chunks": chunks}), "utf-8")


def single_part(total_said, keep=100 * 1024):
    def pre(d: Path):
        (d / "up").mkdir()
        (d / "up" / "a.mp4.part").write_bytes(FILES["small"][:keep])
        (d / "up" / "a.mp4.part.json").write_text(json.dumps({"total": total_said}), "utf-8")
    return pre


ONE = {"chunks": 1, "file_workers": 1}
S = len(FILES["small"])
SCENARIOS = {
    "single_ok": lambda: run("single_ok", url("small", "s1"), opts=ONE),
    "single_403": lambda: run("single_403", url("small", "s2", mode="403"), opts=ONE),
    "single_404_then_mirror": lambda: run("single_404_then_mirror", [url("small", "s3a", mode="404"),
                                                                     url("small", "s3b")], opts=ONE),
    "single_500_once": lambda: run("single_500_once", url("small", "s4", mode="500once"), opts=ONE),
    "single_cut_resumes": lambda: run("single_cut_resumes", url("small", "s5", mode="cut"), opts=ONE),
    "probe_206_small_file": lambda: run("probe_206_small_file", url("small", "s6")),
    "chunked_ok": lambda: run("chunked_ok", url("mid", "c1"), ordered=False),
    "chunked_range_403": lambda: run("chunked_range_403", url("mid", "c2", mode="range403", at=6 * MB),
                                     ordered=False, focus=the_refused_range_only),
    "chunked_no_range": lambda: run("chunked_no_range", url("mid", "c3", mode="norange"), ordered=False,
                                    focus=the_fallback_only),
    "v013_table_resumes": lambda: run("v013_table_resumes", url("mid", "c4"), pre=v013_table, ordered=False),
    "part_resumes": lambda: run("part_resumes", url("small", "p1"), pre=single_part(S), opts=ONE),
    "part_of_another_size": lambda: run("part_of_another_size", url("small", "p2"), pre=single_part(S + 1),
                                        opts=ONE),
    "complete_part_416": lambda: run("complete_part_416", url("small", "p3"), pre=single_part(S, S), opts=ONE),
    "too_large": lambda: run("too_large", url("mid", "t1"), opts={"max_file_mb": 1}, ordered=False),
    "too_large_hint": lambda: run("too_large_hint", url("mid", "t2"), opts={"max_file_mb": 1}, size=24 * MB),
    "reserve_after_length": lambda: run("reserve_after_length", url("mid", "r1"), opts={"min_free_mb": 100},
                                        free=110 * MB),
    "reserve_before_request": lambda: run("reserve_before_request", url("mid", "r2"), opts={"min_free_mb": 100},
                                          free=90 * MB),
    "reserve_fits": lambda: run("reserve_fits", url("mid", "r3"), opts={"min_free_mb": 100}, free=200 * MB,
                                ordered=False),
    "reserve_after_length_one_stream": lambda: run("reserve_after_length_one_stream", url("small", "r4"),
                                                   opts={"min_free_mb": 100, **ONE}, free=100 * MB + 100 * 1024),
    "full_disk_one_stream": lambda: run("full_disk_one_stream", url("small", "e1"), opts=ONE, enospc=True),
    "pool_two_files": lambda: run("pool_two_files", [url("small", "q1"), url("small", "q2")], add=True,
                                  ordered=False),
    "dry_run": lambda: run("dry_run", [url("small", "d1")], opts={"dry_run": True}, add=True),
    # the declared change: a full disk keeps a (sparse) chunked .part and its table
    "full_disk_chunked": lambda: run("full_disk_chunked", url("mid", "e2"), enospc=True, ordered=False,
                                     focus=the_refused_range_only),
}

OUT.write_text(json.dumps({name: fn() for name, fn in SCENARIOS.items()}, ensure_ascii=False), "utf-8")
print("@@PROBE done")
'''
DECLARED = "full_disk_chunked"


def _v013_tree() -> Path:
    """The archived package of 64574b0 (tests/tools/behaviour_diff.py's ``git archive`` cache)."""
    tool = Path(__file__).resolve().parent / "tools" / "behaviour_diff.py"
    spec = importlib.util.spec_from_file_location("behaviour_diff_dl_v014", tool)
    bd = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = bd                          # (its dataclasses look their module up)
    spec.loader.exec_module(bd)
    try:
        return bd.tree_for_ref(bd.V013_REF)
    except (bd.GateError, OSError) as e:
        pytest.skip(f"{bd.V013_REF} is not available here ({e})")


def test_without_refresh_every_other_path_is_v013s(og_tmp, child_env):
    """The declared change is the only one: one stream (ok, 403 / 404 / 500 / a cut connection, mirrors, a leftover
    .part of the same or another size, a complete one), parallel ranges (ok, a refused range, a server that stops
    honouring Range, a v0.13 chunk table), the size cap, 保留空间 and a full disk on one stream, the pool and dry-run
    behave exactly as 64574b0's MediaDownloader: the same requests, events, errors and files.  A full disk on a
    chunked download: v0.13 removed the .part, v0.14 keeps it and its table."""
    probe = og_tmp / "dl_probe.py"
    probe.write_text(V013_PROBE, "utf-8")
    env = child_env()
    env.pop("PYTHONPATH", None)                          # (each child imports its own tree only)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    root = Path(__file__).resolve().parents[1]
    procs = {}
    for side, tree in (("old", _v013_tree()), ("new", root)):
        work = og_tmp / side
        work.mkdir()
        out = og_tmp / f"{side}.json"
        cmd = [sys.executable, "-I", "-X", "utf8", str(probe), str(tree), str(out), str(work), package_at(tree)]
        procs[side] = (subprocess.Popen(cmd, cwd=str(work), env=env, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE), out)
    got = {}
    for side, (p, out) in procs.items():
        try:
            o, e = p.communicate(timeout=240)
        except subprocess.TimeoutExpired:
            p.kill()
            raise
        text = o.decode("utf-8", "replace") + e.decode("utf-8", "replace")
        assert p.returncode == 0 and "@@PROBE done" in text, f"{side} probe failed:\n{text[-4000:]}"
        got[side] = json.loads(out.read_text("utf-8"))
    old, new = got["old"], got["new"]
    assert set(old) == set(new) and len(old) == 23
    for name in old:
        if name != DECLARED:
            assert new[name] == old[name], name
    o, n = old[DECLARED], new[DECLARED]
    assert {k: v for k, v in n.items() if k != "files"} == {k: v for k, v in o.items() if k != "files"}
    assert o["error"].startswith("DiskFullError") and o["files"] == [], "v0.13: the .part went"
    assert [f[0] for f in n["files"]] == ["up/a.mp4.part", "up/a.mp4.part.json"], n["files"]
    assert n["files"][1][3]["total"] == n["files"][0][1] == 24 * MB, "v0.14: the .part and its chunk table stay"
