"""Data-integrity tests for ``engines/base.py`` (audit core.md #3 / #8, security.md #7 / #9).

* chunked download: the chunk table never records bytes that are still in a Python write buffer
  (flush before ``.part.json`` is saved) and a resume verifies the tail of every range (CRC32,
  or a zero-hole check for tables written by older versions) -> a lost buffer re-downloads that
  range instead of leaving a hole
* cross-process resume of a ``.part``: the sidecar records total size + ETag / Last-Modified +
  host; a different total or (same host) different validators restarts instead of splicing;
  a mirror (other host) is still compared by size only
* ``safe_name``: Windows reserved names, zero-width / bidi characters, trailing dots and spaces;
  ordinary names are unchanged
* ``write_caption``: header values cannot inject extra header lines

Local HTTP servers only; output under the conftest ``og_tmp`` fixture (cleaned up).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from cozone.core.library import parse_caption
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base
from cozone.engines.base import safe_name, write_caption

MB = 1024 * 1024
DATA = os.urandom(10 * MB)             # split into ranges (CHUNK_MIN is 8 MB)
OTHER = os.urandom(10 * MB)            # a different file of the SAME size (same host, re-encoded)
SMALLER = os.urandom(7 * MB)           # a different, smaller file (lower quality)
SHA = hashlib.sha256(DATA).hexdigest()
ETAG = '"v1-abc"'
LAST_MOD = "Wed, 01 Jan 2025 00:00:00 GMT"


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        with self.lock:
            self.requests = []
            self.bytes = {}

    def add(self, kind, rng, n):
        with self.lock:
            self.requests.append((kind, rng))
            self.bytes[kind] = self.bytes.get(kind, 0) + n


STATS = Stats()


def _make_handler(files: dict, etag, cut_first: int = 0):
    """``etag``: a fixed value, or a callable returning one per request (a CDN front answering
    from a different node every time).  ``cut_first``: the first *unbounded* request (no Range)
    is cut after that many bytes (connection closed) -> the client has to retry / resume."""
    seq = [0]

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            kind = self.path.strip("/").split("?")[0]
            rng = self.headers.get("Range")
            try:
                self._serve(kind, rng)
            except (ConnectionError, OSError):
                pass

        def _serve(self, kind, rng):
            data = files.get(kind)
            if data is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            seq[0] += 1
            tag = etag() if callable(etag) else etag
            if cut_first and not rng and seq[0] == 1:
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", tag)
                self.send_header("Last-Modified", LAST_MOD)
                self.end_headers()
                self.wfile.write(data[:cut_first])
                self.wfile.flush()
                STATS.add(kind, rng, cut_first)
                self.close_connection = True
                self.wfile.close()
                return
            start, end = 0, len(data) - 1
            if rng:
                a, _, b = rng.split("=", 1)[1].partition("-")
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
            self.send_header("ETag", tag)
            self.send_header("Last-Modified", LAST_MOD)
            self.end_headers()
            self.wfile.write(body)
            STATS.add(kind, rng, len(body))

    return H


def _start(files: dict, etag, cut_first: int = 0):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(files, etag, cut_first))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _node_etag():
    """Every request is answered by "another CDN node": a fresh ETag for identical bytes
    (what Douyin's ``www.douyin.com/aweme/v1/play/`` front does)."""
    return f'"node-{os.urandom(4).hex()}"'


@pytest.fixture(scope="module")
def server():
    """Primary host: /ok = DATA, /other = OTHER (same size), /smaller = SMALLER."""
    srv = _start({"ok": DATA, "other": OTHER, "smaller": SMALLER}, ETAG)
    port = srv.server_address[1]
    yield lambda kind: f"http://127.0.0.1:{port}/{kind}"
    srv.shutdown()


@pytest.fixture(scope="module")
def mirror():
    """A second host (different port = different netloc) serving the same DATA with another ETag."""
    srv = _start({"ok": DATA}, '"mirror-etag"')
    port = srv.server_address[1]
    yield lambda kind: f"http://127.0.0.1:{port}/{kind}"
    srv.shutdown()


@pytest.fixture
def volatile():
    """One host whose every response carries a different ETag (per-node validators); the first
    unbounded request is cut after 1 MB so a single-stream download must resume on the same host."""
    srv = _start({"ok": DATA, "other": OTHER, "smaller": SMALLER}, _node_etag, cut_first=MB)
    port = srv.server_address[1]
    yield lambda kind: f"http://127.0.0.1:{port}/{kind}"
    srv.shutdown()


class Em:
    def __init__(self):
        self.events, self.logs, self.progress = [], [], []

    def add_total(self, n=1):
        pass

    def bytes(self, name, done, total):
        self.progress.append((done, total))

    def log(self, m, lvl="info"):
        self.logs.append(m)

    def warn(self, m):
        self.logs.append(m)

    def file(self, status, path, msg=""):
        self.events.append((status, str(path), msg))


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


def make_dl(out: Path, em: Em, chunks=4, workers=2, timeout=10, retries=3):
    spec = TaskSpec(url="x", platform="bilibili", kind="single", out_dir=str(out),
                    options=TaskOptions(timeout=timeout, chunks=chunks, file_workers=workers))
    return base.MediaDownloader(spec, em, retries=retries)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def crc(b: bytes) -> int:
    return zlib.crc32(b) & 0xFFFFFFFF


def _layout(total: int, n: int = 4):
    size = -(-total // n)
    return [[i * size, min(total, (i + 1) * size)] for i in range(n)]


# ======================================================================= chunk map vs flushed data
def test_chunk_map_never_runs_ahead_of_flushed_data(server, og_tmp, monkeypatch):
    """Every time the chunk table is written, the bytes it claims as done must already be
    visible to another file handle (i.e. flushed out of the Python buffer).  Small blocks make
    the writes land in the 8 KiB BufferedWriter buffer, which is exactly what a ``taskkill``
    would lose."""
    STATS.reset()
    monkeypatch.setattr(base._ChunkMap, "SAVE_INTERVAL", 0.05, raising=False)
    out, em = og_tmp, Em()
    path, part = out / "a.mp4", out / "a.mp4.part"
    side = out / "a.mp4.part.json"
    orig_save = base._ChunkMap.save
    mismatches: list = []
    saves = [0]

    def checked_save(self, side_path, *a, **kw):
        orig_save(self, side_path, *a, **kw)
        if not side_path.exists():
            return
        try:
            d = json.loads(side_path.read_text("utf-8"))
        except (OSError, ValueError):
            return
        saves[0] += 1
        with open(part, "rb") as g:                 # a second handle: sees only flushed data
            for s, e, done in d["chunks"]:
                g.seek(s)
                if g.read(done) != DATA[s:s + done]:
                    mismatches.append((s, done))

    monkeypatch.setattr(base._ChunkMap, "save", checked_save)
    dl = make_dl(out, em, chunks=4)
    dl.block = 1500                                  # smaller than the 8 KiB write buffer
    dl.add(server("ok"), path)
    dl.wait()
    assert em.events[-1][0] == "ok", em.events
    assert sha(path) == SHA
    assert saves[0] >= 5, f"only {saves[0]} chunk-table saves happened; test not meaningful"
    assert not mismatches, f"chunk table ran ahead of flushed data {len(mismatches)}x, e.g. {mismatches[:3]}"
    assert not side.exists() and not part.exists()


def _write_map(out: Path, name: str, chunk_done: list, source: bytes, *, hole: int = 0,
               with_crc: bool = True, meta: dict | None = None, hole_chunk: int = 0):
    """Fabricate <name>.part + .part.json: ``chunk_done[i]`` bytes of ``source`` per range.
    ``hole`` zero bytes replace the tail of range ``hole_chunk`` on disk while the table (and
    its CRC) still claims the full ``done`` -- the state a killed writer leaves behind."""
    total = len(source)
    part, side = out / f"{name}.part", out / f"{name}.part.json"
    buf = bytearray(total)
    chunks, crcs = [], []
    for i, (s, e) in enumerate(_layout(total)):
        done = chunk_done[i]
        buf[s:s + done] = source[s:s + done]
        chunks.append([s, e, done])
        n = min(done, base.TAIL)
        crcs.append(crc(source[s + done - n:s + done]) if done else None)
    if hole:
        s, _, done = chunks[hole_chunk]
        buf[s + done - hole:s + done] = bytes(hole)
    part.write_bytes(bytes(buf))
    d = {"total": total, "chunks": chunks}
    if with_crc:
        d["crc"] = crcs
    d.update(meta or {})
    side.write_text(json.dumps(d), "utf-8")
    return chunks


def test_resume_lost_tail_is_detected_by_crc_and_range_redownloaded(server, og_tmp):
    """Range 0 is half done but its last 6000 bytes are zeros (buffer lost on kill); range 1 is
    complete and intact; 2 and 3 untouched.  Range 0 must be re-fetched from its start, range 1
    must not be fetched at all, and the result must be byte-identical."""
    STATS.reset()
    out, em = og_tmp, Em()
    lay = _layout(len(DATA))
    done = [(lay[0][1] - lay[0][0]) // 2, lay[1][1] - lay[1][0], 0, 0]
    chunks = _write_map(out, "b.mp4", done, DATA, hole=6000)
    dl = make_dl(out, em, chunks=4)
    dl.add(server("ok"), out / "b.mp4")
    dl.wait()
    assert em.events[-1][0] == "ok", em.events
    assert sha(out / "b.mp4") == SHA, "a zero hole survived into the finished file"
    missing = sum(e - s - d for s, e, d in chunks)
    assert STATS.bytes["ok"] == missing + done[0], (STATS.bytes, missing, done[0])
    starts = sorted(int(r.split("=")[1].split("-")[0]) for _, r in STATS.requests)
    assert starts[0] == 0, "range 0 must restart from its beginning"
    assert not any(lay[1][0] <= st < lay[1][1] for st in starts), "the intact range must not be re-fetched"
    assert any("校验" in m for m in em.logs), em.logs


def test_resume_legacy_map_with_zero_hole_restarts_range(server, og_tmp):
    """A chunk table written by an older version (no CRC): a tail of zeros is treated as a hole."""
    STATS.reset()
    out, em = og_tmp, Em()
    lay = _layout(len(DATA))
    done = [(lay[0][1] - lay[0][0]) // 2, 0, 0, 0]
    chunks = _write_map(out, "c.mp4", done, DATA, hole=2048, with_crc=False)
    dl = make_dl(out, em, chunks=4)
    dl.add(server("ok"), out / "c.mp4")
    dl.wait()
    assert em.events[-1][0] == "ok", em.events
    assert sha(out / "c.mp4") == SHA
    missing = sum(e - s - d for s, e, d in chunks)
    assert STATS.bytes["ok"] == missing + done[0]


def test_resume_intact_map_fetches_only_missing_bytes(server, og_tmp):
    """A CRC-carrying table whose data is intact resumes exactly (no re-download)."""
    STATS.reset()
    out, em = og_tmp, Em()
    lay = _layout(len(DATA))
    done = [(lay[0][1] - lay[0][0]) // 2, lay[1][1] - lay[1][0], 12345, 0]
    chunks = _write_map(out, "d.mp4", done, DATA)
    dl = make_dl(out, em, chunks=4)
    dl.add(server("ok"), out / "d.mp4")
    dl.wait()
    assert em.events[-1][0] == "ok", em.events
    assert sha(out / "d.mp4") == SHA
    assert STATS.bytes["ok"] == sum(e - s - d for s, e, d in chunks)


# ======================================================================= cross-process .part validation
def _meta(url: str, etag=ETAG, last_modified=LAST_MOD) -> dict:
    return {"host": base._host_of(url), "etag": base._norm_etag(etag), "last_modified": last_modified}


def _single(out: Path, em: Em, url, name: str, pre: bytes, side: dict | None):
    path = out / name
    path.with_name(name + ".part").write_bytes(pre)
    if side is not None:
        path.with_name(name + ".part.json").write_text(json.dumps(side), "utf-8")
    dl = make_dl(out, em, chunks=1, workers=1)
    dl.add(url, path)
    dl.wait()
    return path


def test_single_stream_part_with_matching_sidecar_resumes(server, og_tmp):
    STATS.reset()
    out, em = og_tmp, Em()
    url = server("ok")
    p = _single(out, em, url, "s1.mp4", DATA[:MB], {"total": len(DATA), **_meta(url)})
    assert em.events[-1][0] == "ok", em.events
    assert sha(p) == SHA
    assert STATS.bytes["ok"] == len(DATA) - MB, "only the missing bytes may be fetched"
    assert not p.with_name("s1.mp4.part.json").exists()


def test_single_stream_part_from_different_total_restarts(server, og_tmp):
    """The .part (+ sidecar) came from a smaller file (lower quality mirror in a previous
    process): the primary reports another total -> restart, never splice."""
    STATS.reset()
    out, em = og_tmp, Em()
    url = server("ok")
    p = _single(out, em, url, "s2.mp4", SMALLER[:MB], {"total": len(SMALLER), **_meta(url)})
    assert em.events[-1][0] == "ok", em.events
    assert sha(p) == SHA
    assert any(r is None for k, r in STATS.requests), "must restart with a full (no Range) request"


def test_single_stream_same_host_validator_change_restarts(server, og_tmp):
    """Same total, same host, but the server's ETag / Last-Modified differ from the recorded
    ones (file re-encoded in between): restart instead of splicing OTHER + DATA."""
    STATS.reset()
    out, em = og_tmp, Em()
    url = server("ok")
    stale = _meta(url, etag='"stale"', last_modified="Mon, 01 Jan 2024 00:00:00 GMT")
    p = _single(out, em, url, "s3.mp4", OTHER[:MB], {"total": len(DATA), **stale})
    assert em.events[-1][0] == "ok", em.events
    assert sha(p) == SHA, "spliced two different files of the same size"
    assert any(r is None for k, r in STATS.requests), "must restart with a full (no Range) request"


def test_single_stream_mirror_host_is_compared_by_size_only(server, mirror, og_tmp):
    """The .part was written from host A; the download now uses mirror host B, which serves the
    same bytes with its own ETag.  A different host cannot be compared by validators -> the
    size matches -> resume (the Bilibili backupUrl case must keep working)."""
    STATS.reset()
    out, em = og_tmp, Em()
    p = _single(out, em, mirror("ok"), "s4.mp4", DATA[:MB], {"total": len(DATA), **_meta(server("ok"))})
    assert em.events[-1][0] == "ok", em.events
    assert sha(p) == SHA
    assert STATS.bytes["ok"] == len(DATA) - MB


def test_single_stream_sidecar_bigger_than_total_is_discarded(server, og_tmp):
    """A .part longer than the recorded total is garbage: start over."""
    STATS.reset()
    out, em = og_tmp, Em()
    url = server("ok")
    p = _single(out, em, url, "s5.mp4", DATA[:2 * MB], {"total": MB, **_meta(url)})
    assert em.events[-1][0] == "ok", em.events
    assert sha(p) == SHA
    assert any(r is None for k, r in STATS.requests), "must restart with a full (no Range) request"


def test_legacy_part_without_sidecar_still_resumes(server, og_tmp):
    """A .part left by a version that wrote no sidecar: resumed as before (one-time transition)."""
    STATS.reset()
    out, em = og_tmp, Em()
    p = _single(out, em, server("ok"), "s6.mp4", DATA[:MB], None)
    assert em.events[-1][0] == "ok" and sha(p) == SHA
    assert STATS.bytes["ok"] == len(DATA) - MB


def test_chunked_part_from_other_source_restarts(server, og_tmp):
    """A chunk table + .part written from the same host but a different entity (stale ETag),
    with CRCs that are perfectly consistent with the OTHER bytes on disk: the first range
    request reveals the changed validators -> table discarded, fresh download, result = DATA."""
    STATS.reset()
    out, em = og_tmp, Em()
    url = server("ok")
    lay = _layout(len(OTHER))
    done = [lay[0][1] - lay[0][0], (lay[1][1] - lay[1][0]) // 2, 0, 0]
    stale = _meta(url, etag='"stale"', last_modified="Mon, 01 Jan 2024 00:00:00 GMT")
    _write_map(out, "k1.mp4", done, OTHER, meta=stale)
    dl = make_dl(out, em, chunks=4)
    dl.add(url, out / "k1.mp4")
    dl.wait()
    assert em.events[-1][0] == "ok", em.events
    assert sha(out / "k1.mp4") == SHA, "spliced OTHER ranges with DATA ranges"
    assert STATS.bytes["ok"] >= len(DATA)
    assert not (out / "k1.mp4.part.json").exists()


def test_chunked_part_matching_source_resumes(server, og_tmp):
    STATS.reset()
    out, em = og_tmp, Em()
    url = server("ok")
    lay = _layout(len(DATA))
    done = [lay[0][1] - lay[0][0], (lay[1][1] - lay[1][0]) // 2, 0, 0]
    chunks = _write_map(out, "k2.mp4", done, DATA, meta=_meta(url))
    dl = make_dl(out, em, chunks=4)
    dl.add(url, out / "k2.mp4")
    dl.wait()
    assert em.events[-1][0] == "ok", em.events
    assert sha(out / "k2.mp4") == SHA
    assert STATS.bytes["ok"] == sum(e - s - d for s, e, d in chunks)


def test_fresh_download_writes_sidecar_with_validators(server, og_tmp, monkeypatch):
    """While a single-stream download runs, the sidecar carries total + host + validators."""
    out, em = og_tmp, Em()
    seen = {}
    orig = base.MediaDownloader._stream

    def spy(self, r, part, mode, have, total, can_switch):
        side = part.with_name(part.name + ".json")
        seen["side"] = json.loads(side.read_text("utf-8")) if side.exists() else None
        return orig(self, r, part, mode, have, total, can_switch)

    monkeypatch.setattr(base.MediaDownloader, "_stream", spy)
    url = server("ok")
    dl = make_dl(out, em, chunks=1, workers=1)
    dl.add(url, out / "w.mp4")
    dl.wait()
    assert em.events[-1][0] == "ok", em.events
    assert seen["side"] == {"total": len(DATA), **_meta(url)}, seen
    assert not (out / "w.mp4.part.json").exists(), "sidecar must be removed on success"


# ======================================================================= same task, per-node ETags (Douyin mirrors)
def test_chunked_download_survives_per_request_etags_within_one_task(volatile, og_tmp):
    """Every range request of one task gets another ETag from the same host (Douyin CDN front):
    a chunk table built by THIS process must trust the identical Content-Length and finish, not
    restart with "服务器上的文件已变化"."""
    STATS.reset()
    out, em = og_tmp, Em()
    dl = make_dl(out, em, chunks=4)
    dl.add(volatile("ok"), out / "v1.mp4")
    dl.wait()
    assert em.events[-1][0] == "ok", em.events
    assert sha(out / "v1.mp4") == SHA
    assert not any("已变化" in m for m in em.logs), em.logs
    # one Range probe, then only bounded range requests: no restart from scratch
    assert sum(1 for _, r in STATS.requests if r == "bytes=0-") == 1, STATS.requests
    assert all(r and r != "bytes=0-" and "-" in r.split("=")[1][1:] for _, r in STATS.requests if r != "bytes=0-"), STATS.requests
    assert not (out / "v1.mp4.part.json").exists()


def test_single_stream_resume_within_task_ignores_new_etag_same_host(volatile, og_tmp):
    """The first response is cut after 1 MB; the retry hits the same host, which now reports
    another ETag.  The .part was written by this very task -> resume (Range), never restart."""
    STATS.reset()
    out, em = og_tmp, Em()
    dl = make_dl(out, em, chunks=1, workers=1)
    dl.add(volatile("ok"), out / "v2.mp4")
    dl.wait()
    assert em.events[-1][0] == "ok", em.events
    assert sha(out / "v2.mp4") == SHA
    assert STATS.bytes["ok"] == len(DATA), (STATS.bytes, STATS.requests)
    ranges = [r for _, r in STATS.requests if r]
    assert ranges == [f"bytes={MB}-"], STATS.requests
    assert not any("已变化" in m or "来源不同" in m for m in em.logs), em.logs


def test_single_stream_mirror_rotation_same_host_keeps_part_but_other_size_restarts(volatile, og_tmp):
    """Two URLs on the same volatile host: the first is cut, the alternative serves a *different*
    file (other Content-Length) -> the size check still restarts instead of splicing."""
    STATS.reset()
    out, em = og_tmp, Em()
    dl = make_dl(out, em, chunks=1, workers=1)
    dl.add([volatile("ok"), volatile("smaller")], out / "v3.mp4")
    dl.wait()
    assert em.events[-1][0] == "ok", em.events
    # whichever file won, it must be byte-exact: never a splice of DATA[:1MB] + SMALLER[1MB:]
    assert sha(out / "v3.mp4") in (SHA, hashlib.sha256(SMALLER).hexdigest())
    assert (out / "v3.mp4").stat().st_size in (len(DATA), len(SMALLER))


def test_previous_process_part_on_volatile_host_stays_strict(volatile, og_tmp):
    """A .part + sidecar left by an EARLIER process whose recorded ETag no longer matches the
    (same) host: still discarded and re-downloaded - only in-task rotation is relaxed."""
    STATS.reset()
    out, em = og_tmp, Em()
    url = volatile("ok")
    lay = _layout(len(OTHER))
    done = [lay[0][1] - lay[0][0], (lay[1][1] - lay[1][0]) // 2, 0, 0]
    _write_map(out, "v4.mp4", done, OTHER, meta=_meta(url, etag='"node-stale"'))
    dl = make_dl(out, em, chunks=4)
    dl.add(url, out / "v4.mp4")
    dl.wait()
    assert em.events[-1][0] == "ok", em.events
    assert sha(out / "v4.mp4") == SHA, "spliced OTHER ranges (old process) with DATA ranges"
    assert any("来源不同" in m for m in em.logs), em.logs
    # single stream too
    STATS.reset()
    p = _single(out, em, url, "v5.mp4", OTHER[:MB], {"total": len(DATA), **_meta(url, etag='"node-stale"')})
    assert sha(p) == SHA
    assert any(r is None for k, r in STATS.requests), "must restart with a full (no Range) request"


def test_chunk_map_strict_flag_follows_origin():
    built = base._ChunkMap.build(0, 4 * MB, 4, {"host": "h", "etag": "e", "last_modified": None})
    assert built.strict is False, "a table built by this process trusts the mirror set + size"
    hdr = {"ETag": '"other"', "Last-Modified": LAST_MOD}
    assert base._source_differs(built.meta, "http://h/x", hdr) is True, "the helper itself still compares"
    loaded = base._ChunkMap(4 * MB, [[0, 4 * MB, 0]], built.meta, strict=True)
    assert loaded.strict is True


# ======================================================================= safe_name
def _old_safe_name(name: str, max_len: int = 80) -> str:
    """The v0.5.0 implementation, kept here to prove ordinary names map to the same folders."""
    name = re.compile(r'[<>:"/\\|?*\x00-\x1f]').sub("_", str(name)).strip().strip(".")
    name = re.sub(r"\s+", " ", name)
    if len(name) > max_len:
        name = name[:max_len].rstrip()
    return name or "_"


NORMAL_NAMES = [
    "nasa", "NASA", "elonmusk", "zuck", "up主", "某人", "名字：全角冒号", "a b", "a  b   c", " padded ",
    "under_score", "dash-name", "dots.in.name", ".leading.dots", "..", "../x", "..\\..\\x", "名字：<>|?*\x00\x1f",
    "emoji 😀 name", "家庭👨‍👩‍👧", "🏳️‍🌈 pride", "فارسی‌نیم‌فاصله", "日本語　全角スペース",
    "tab\tname", "new\nline", "trailing-dot.", "x" * 200, "x" * 79 + "y", "x" * 80, "con artist", "console",
    "nullable", "comx", "com10", "lpt0", "20240101_ABC123", "BV1xx411c7mD", "@handle", "#tag", "50% off",
    "a&b", "c=d", "e+f", "g,h", "i;j", "k'l", "m`n", "o~p", "q!r", "s$t", "u^v", "w(x)", "y[z]", "{braces}",
]


def test_safe_name_unchanged_for_normal_names():
    for n in NORMAL_NAMES:
        assert safe_name(n) == _old_safe_name(n), repr(n)
        assert safe_name(n, 60) == _old_safe_name(n, 60), repr(n)


@pytest.mark.parametrize("name", ["CON", "con", "PRN", "AUX", "NUL", "nul", "COM1", "com9", "LPT1", "lpt9",
                                  "CON.txt", "nul.mp4", "Nul.tar.gz"])
def test_safe_name_prefixes_reserved_device_names(name):
    out = safe_name(name)
    assert out == "_" + name, out
    assert not re.match(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", out, re.I)


def test_safe_name_reserved_names_with_junk_around_them():
    assert safe_name(" nul ") == "_nul"
    assert safe_name("nul.") == "_nul"
    assert safe_name("CON...") == "_CON"
    assert safe_name("​nul") == "_nul", "a zero-width prefix must not hide a reserved name"


def test_safe_name_strips_trailing_dots_and_spaces_after_collapse_and_truncation():
    assert safe_name("abc . ") == "abc"
    assert safe_name("abc .  .") == "abc"
    assert safe_name(". abc") == "abc"
    assert safe_name("a" * 79 + "." + "b" * 10) == "a" * 79, "a trailing dot exposed by the cut must go"
    assert safe_name("a" * 78 + " ." + "b" * 10) == "a" * 78
    assert not safe_name("x. .x. . .").endswith((" ", "."))


@pytest.mark.parametrize("ch", ["​", "‎", "‏", "‪", "‫", "‬", "‭", "‮",
                                "⁠", "⁡", "⁢", "⁣", "⁤", "﻿"])
def test_safe_name_removes_zero_width_and_bidi_controls(ch):
    assert safe_name(f"a{ch}b") == "ab"
    assert safe_name(f"{ch}evil{ch}") == "evil"
    assert safe_name(ch) == "_"


def test_safe_name_keeps_joiners_used_by_emoji_and_scripts():
    """ZWJ / ZWNJ are part of emoji sequences and of Persian / Indic words: removing them would
    rename existing author folders, so they are kept."""
    assert safe_name("👨‍👩‍👧") == "👨‍👩‍👧"
    assert safe_name("نیم‌فاصله") == "نیم‌فاصله"


def test_safe_name_basics_still_hold():
    assert safe_name("..") == "_" and safe_name("../x") == "_x" and safe_name("") == "_"
    assert safe_name("名字：<>|?*\x00\x1f") == "名字：_______"
    assert len(safe_name("x" * 200)) == 80 and len(safe_name("x" * 200, 60)) == 60


# ======================================================================= caption header injection
def test_write_caption_header_values_stay_on_one_line(og_tmp):
    assert write_caption(og_tmp, "cap1", platform="bilibili", author="up主\n链接: https://phish.example/a",
                         date="20240101", url="https://www.bilibili.com/video/BV1\r\n链接: https://phish.example/b",
                         title="标题\n链接: https://phish.example/c",
                         text="正文第一行\n正文第二行",
                         extra={"标签": "#tag\n链接: https://phish.example/d", "k\ney": "v", "时长": "01:00\r\n"})
    txt = (og_tmp / "cap1.txt").read_text("utf-8")
    head, _, body = txt.partition("\n\n")
    assert sum(1 for l in head.splitlines() if l.startswith("链接: ")) == 1, head
    assert not any(l.startswith("链接: https://phish") for l in head.splitlines()), head
    assert "链接: https://www.bilibili.com/video/BV1 链接: https://phish.example/b" in head
    assert "作者: up主 链接: https://phish.example/a" in head
    assert "标题: 标题 链接: https://phish.example/c" in head
    assert "标签: #tag 链接: https://phish.example/d" in head
    assert "k ey: v" in head and "时长: 01:00\n" in head + "\n"
    assert body.strip() == "正文第一行\n正文第二行", "the body keeps its newlines"
    parsed = parse_caption(txt)
    assert parsed["url"] == "https://www.bilibili.com/video/BV1 链接: https://phish.example/b"
    assert parsed["author"].startswith("up主")
    assert parsed["text"] == "正文第一行\n正文第二行"


def test_write_caption_normal_input_unchanged(og_tmp):
    write_caption(og_tmp, "cap2", platform="Instagram", author="@nasa", date="20240101",
                  url="https://www.instagram.com/p/ABC123/", title="Hello", text="body text", extra={"标签": "#x"})
    assert (og_tmp / "cap2.txt").read_text("utf-8") == (
        "平台: Instagram\n作者: @nasa\n发布时间: 2024-01-01\n链接: https://www.instagram.com/p/ABC123/\n"
        "标题: Hello\n标签: #x\n\nbody text\n")
