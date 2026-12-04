"""v0.14 G2 test helpers: a BitTorrent swarm on 127.0.0.1 only.

* :func:`payload` / :func:`make_torrent` - files with random content and their .torrent (v1 / v2 / hybrid, made by
  libtorrent itself), :func:`magnet_of`;
* :class:`Seeder` - a seeding session made by the production factory (``bt_session.open_session(loopback=True)``),
  with an optional upload cap that also holds for loopback peers (``ignore_limits_on_local_network`` off), optionally
  serving a corrupted copy (bad pieces);
* :class:`DelayRelay` - a TCP relay on 127.0.0.1 that delivers every chunk ``delay`` seconds later in each direction
  (RTT = 2 x delay), for the round-trip benchmarks;
* :class:`MiniTracker` - an HTTP tracker on 127.0.0.1 (``/announce``, compact peers) for the tracker path with DHT off;
* :func:`bad_torrent` - hand-made .torrent files written with ``torrent_meta.bencode`` (traversal, reserved names,
  bidi characters, long names, many files, case-only duplicates, symlink / pad attributes);
* :func:`run_engine` / :class:`Events` - the real ``run_worker`` with the BT engine in this process, its events read
  back; :func:`assert_loopback` - nothing but 127.0.0.1 in what the alerts named.

Everything listens and connects on 127.0.0.1; every session comes from the production factory, so the loopback rule
of ``OG_BT_LOOPBACK`` (conftest sets it) applies to all of them.
"""
from __future__ import annotations

import collections
import hashlib
import io
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import parse_qs, quote_from_bytes, unquote_to_bytes, urlsplit

from cozone.core import torrent_meta as TM
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec

MB = 1024 * 1024
LOOP = "127.0.0.1"
# the options of a test task: nothing that the loopback rule refuses
QUIET = {"dht": False, "lsd": False, "upnp": False, "pex": False, "up_kb": 0, "down_kb": 0, "port": 0,
         "encryption": "enabled", "connections": 500, "meta_minutes": 30, "stall_minutes": 60, "keep_awake": False}


def lt():
    import libtorrent

    return libtorrent


# ====================================================================== payloads and torrents
def payload(base: Path, files: dict, seed: int = 1) -> Path:
    """Write ``files`` ({relative path: size}) below ``base`` with pseudo-random content (``seed``); returns base."""
    import random

    rnd = random.Random(seed)
    for rel, size in files.items():
        p = Path(base) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "wb") as f:
            left = int(size)
            while left > 0:
                n = min(left, 4 * MB)
                f.write(rnd.randbytes(n))
                left -= n
    return Path(base)


def make_torrent(parent: Path, top: str, version: str = "v1", piece: int = 256 * 1024, trackers: Iterable = (),
                 private: bool = False, web_seeds: Iterable = ()) -> bytes:
    """The .torrent of ``parent/top`` (a file or a folder), made by libtorrent: ``version`` v1 / v2 / hybrid."""
    L = lt()
    fs = L.file_storage()
    L.add_files(fs, str(Path(parent) / top))
    flags = {"v1": L.create_torrent.v1_only, "v2": L.create_torrent.v2_only, "hybrid": 0}[version]
    ct = L.create_torrent(fs, piece, flags=flags)
    for i, t in enumerate(trackers):
        ct.add_tracker(t, i)
    for w in web_seeds:
        ct.add_url_seed(w)
    if private:
        ct.set_priv(True)
    L.set_piece_hashes(ct, str(parent))
    return L.bencode(ct.generate())


def magnet_of(data: bytes, name: bool = True, trackers: Iterable = ()) -> str:
    info = TM.read_torrent(data)
    parts = []
    if info.btih:
        parts.append(f"xt=urn:btih:{info.btih}")
    if info.btmh:
        parts.append(f"xt=urn:btmh:{info.btmh}")
    if name and info.name:
        parts.append("dn=" + quote_from_bytes(info.name.encode("utf-8"), safe=""))
    parts += ["tr=" + quote_from_bytes(t.encode(), safe="") for t in trackers]
    return "magnet:?" + "&".join(parts)


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(4 * MB), b""):
            h.update(block)
    return h.hexdigest()


# ====================================================================== seeders
class Seeder:
    """A seeding session on 127.0.0.1 (the production factory): ``data`` is the .torrent, ``save`` the folder that
    holds its content; ``up_kb`` an upload cap (KB/s) that holds for loopback peers too; ``corrupt`` = byte offsets
    whose byte is flipped in a private copy of the content (the seeder then sends bad pieces)."""

    def __init__(self, data: bytes, save: Path, up_kb: int = 0, corrupt: Iterable[int] = (), utp: bool = True,
                 tcp: bool = True, extra: Optional[dict] = None, work: Optional[Path] = None):
        from cozone.engines import bt_session

        L = lt()
        self.data = data
        save = Path(save)
        corrupt = list(corrupt)
        if corrupt:
            work = Path(work or save.parent / f"bad-{id(self)}")
            info = TM.read_torrent(data)
            for f in info.files:
                if f.pad:
                    continue
                src, dst = save.joinpath(*f.path), work.joinpath(*f.path)
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(src.read_bytes())
            blob = _flat(work, info)
            for off in corrupt:
                _flip(blob, off)
            save = work
        settings = {"upload_rate_limit": int(up_kb) * 1024, "enable_incoming_utp": utp, "enable_outgoing_utp": utp,
                    "enable_incoming_tcp": tcp, "enable_outgoing_tcp": tcp}
        settings.update(extra or {})
        self.session = bt_session.open_session(QUIET, loopback=True, extra=settings)
        self.handle = None
        self.save = save
        try:
            p = L.add_torrent_params()
            p.ti = L.torrent_info(L.bdecode(data))
            p.save_path = str(save)
            p.flags = (int(p.flags) | int(L.torrent_flags.seed_mode)) & ~int(L.torrent_flags.auto_managed) \
                & ~int(L.torrent_flags.paused)
            self.handle = self.session.ses.add_torrent(p)
            self._wait_ready()
        except BaseException:
            self.close()
            raise

    def _wait_ready(self, timeout: float = 10.0) -> None:
        """Never hand a downloader port 0 or a torrent that cannot yet serve metadata.  Native startup is
        asynchronous; waiting on its conditions also gives a useful failure instead of a 120 s peers=0 timeout."""
        deadline = time.monotonic() + timeout
        recent = []
        while True:
            for alert in self.session.alerts():
                kind = type(alert).__name__
                recent.append(f"{kind}: {alert.message()}")
                recent = recent[-8:]
                if kind in ("listen_failed_alert", "torrent_error_alert", "file_error_alert"):
                    raise AssertionError("BT test seeder failed to start: " + recent[-1])
            status = self.handle.status()
            port = self.port
            if port > 0 and status.is_seeding:
                return
            if time.monotonic() >= deadline:
                raise AssertionError(f"BT test seeder not ready: port={port}, is_seeding={status.is_seeding}, "
                                     f"state={status.state}, alerts={recent!r}")
            self.session.wait(50)

    @property
    def port(self) -> int:
        return int(self.session.ses.listen_port())

    @property
    def peer(self) -> str:
        return f"{LOOP}:{self.port}"

    def pump(self) -> None:
        self.session.alerts()

    def close(self) -> None:
        try:
            self.pump()
        except Exception:  # noqa: BLE001
            pass
        self.handle = None
        self.session.close()


def _flat(base: Path, info) -> list:
    """(path, offset, size) of every real file of ``info`` below ``base`` in torrent order (pad files skipped)."""
    out, off = [], 0
    for f in info.files:
        if not f.pad:
            out.append((base.joinpath(*f.path), off, f.size))
        off += f.size
    return out


def _flip(blob: list, offset: int) -> None:
    for path, start, size in blob:
        if start <= offset < start + size:
            with open(path, "r+b") as fh:
                fh.seek(offset - start)
                b = fh.read(1)
                fh.seek(offset - start)
                fh.write(bytes([b[0] ^ 0xFF]))
            return


# ====================================================================== a delay relay
class DelayRelay:
    """``127.0.0.1:<port>`` forwarding to ``target`` (host, port): every chunk read is written ``delay`` seconds later
    (each direction, order kept), so the round trip grows by 2 x delay.  ``close()`` stops it."""

    CHUNK = 256 * 1024

    def __init__(self, target: tuple, delay: float):
        self.target, self.delay = target, float(delay)
        self.srv = socket.socket()
        self.srv.bind((LOOP, 0))
        self.srv.listen(64)
        self.port = self.srv.getsockname()[1]
        self.alive = True
        self.socks: list = []
        threading.Thread(target=self._accept, daemon=True, name="relay-accept").start()

    def _accept(self) -> None:
        while self.alive:
            try:
                a, _ = self.srv.accept()
            except OSError:
                return
            try:
                b = socket.create_connection(self.target, timeout=10)
                b.settimeout(None)
            except OSError:
                a.close()
                continue
            self.socks += [a, b]
            for s, d in ((a, b), (b, a)):
                self._pipe(s, d)

    def _pipe(self, src, dst) -> None:
        q: collections.deque = collections.deque()
        cv = threading.Condition()
        state = {"done": False}

        def read() -> None:
            while True:
                try:
                    data = src.recv(self.CHUNK)
                except OSError:
                    data = b""
                with cv:
                    if not data:
                        state["done"] = True
                        cv.notify()
                        return
                    q.append((time.perf_counter() + self.delay, data))
                    cv.notify()

        def write() -> None:
            while True:
                with cv:
                    while not q and not state["done"]:
                        cv.wait()
                    if not q:
                        break
                    due, data = q.popleft()
                wait = due - time.perf_counter()
                if wait > 0:
                    time.sleep(wait)
                try:
                    dst.sendall(data)
                except OSError:
                    break
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass

        threading.Thread(target=read, daemon=True, name="relay-read").start()
        threading.Thread(target=write, daemon=True, name="relay-write").start()

    def close(self) -> None:
        self.alive = False
        for s in [self.srv] + self.socks:
            try:
                s.close()
            except OSError:
                pass


# ====================================================================== a mini HTTP tracker
class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        pass                            # (a peer that drops its announce connection: nothing to report)


class MiniTracker:
    """An HTTP tracker on 127.0.0.1: ``/announce`` answers every info-hash with the peers that announced it (compact,
    127.0.0.1 only); ``announces`` counts the requests per info-hash (hex)."""

    def __init__(self):
        peers: dict = collections.defaultdict(dict)
        registry_lock = threading.Lock()
        self.announces: collections.Counter = collections.Counter()
        self.requests: list[dict] = []
        tracker = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                u = urlsplit(self.path)
                if u.path != "/announce":
                    self.send_error(404)
                    return
                raw = {}
                for part in u.query.split("&"):
                    k, _, v = part.partition("=")
                    raw[k] = unquote_to_bytes(v)
                ih = raw.get("info_hash", b"").hex()
                q = parse_qs(u.query)
                try:
                    port = int(q.get("port", ["0"])[0])
                except ValueError:
                    port = 0
                with registry_lock:
                    tracker.announces[ih] += 1
                    if port and q.get("event", [""])[0] != "stopped":
                        peers[ih][port] = time.time()
                    elif port:
                        peers[ih].pop(port, None)
                    ports = tuple(p for p in peers[ih] if p != port)
                    tracker.requests.append({"info_hash": ih, "port": port,
                        "event": q.get("event", [""])[0], "client": self.client_address[0],
                        "returned_ports": ports})
                compact = b"".join(socket.inet_aton(LOOP) + p.to_bytes(2, "big") for p in ports)
                body = TM.bencode({"interval": 30, "min interval": 5, "peers": compact})
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = _QuietServer((LOOP, 0), Handler)
        self.url = f"http://{LOOP}:{self.httpd.server_address[1]}/announce"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True, name="mini-tracker")
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


# ====================================================================== bad torrents
def _pieces(n: int = 1) -> bytes:
    return b"\x11" * (20 * n)


def bad_torrent(files: list, name="show", piece: int = 16384, private: bool = False) -> bytes:
    """A v1 multi-file .torrent written with torrent_meta.bencode: ``files`` = [(path components (str / bytes), size,
    attr)] (attr '' / 'p' pad / 'l' symlink / 'x' ...).  The piece hashes are junk (only the layout matters)."""
    total = sum(int(f[1]) for f in files)
    entries = []
    for f in files:
        comps, size = f[0], int(f[1])
        attr = f[2] if len(f) > 2 else ""
        e = {"length": size, "path": [c if isinstance(c, bytes) else str(c).encode("utf-8") for c in comps]}
        if attr:
            e["attr"] = attr
            if "l" in attr:
                e["symlink path"] = [b"..", b"..", b"Windows"]
        entries.append(e)
    info = {"name": name if isinstance(name, bytes) else str(name).encode("utf-8"), "piece length": piece,
            "pieces": _pieces(max(1, -(-total // piece))), "files": entries}
    if private:
        info["private"] = 1
    return TM.bencode({"info": info})


# ====================================================================== the engine in this process
class Events(io.TextIOBase):
    """An Emitter stream that keeps every event (thread-safe)."""

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self.lines: list[str] = []
        self.times: list[float] = []

    def write(self, s: str) -> int:
        with self._lock:
            for ln in str(s).splitlines():
                if ln.strip():
                    self.lines.append(ln)
                    self.times.append(time.monotonic())
        return len(s)

    def flush(self) -> None:
        pass

    def events(self) -> list[dict]:
        with self._lock:
            return [parse_line(ln) for ln in self.lines]

    def timed(self) -> list[tuple[float, dict]]:
        with self._lock:
            return [(t, parse_line(ln)) for t, ln in zip(self.times, self.lines, strict=True)]

    def of(self, t: str) -> list[dict]:
        return [e for e in self.events() if e.get("t") == t]

    def logs(self) -> str:
        return "\n".join(str(e.get("msg")) for e in self.of("log"))


def bt_spec(url: str, root: Path, peers: Iterable[str] = (), **bt) -> TaskSpec:
    """A BT task as ``refresh_bt_spec`` leaves it: the root, QUIET options, ``peers`` to connect to."""
    opts = dict(QUIET)
    opts.update(bt)
    if peers:
        opts["peers"] = list(peers)
    min_free_mb = int(opts.pop("min_free_mb", 0))
    dry = bool(opts.pop("dry_run", False))
    return TaskSpec(url=url, platform="bt", kind="single", out_dir=str(root),
                    options=TaskOptions(bt=opts, min_free_mb=min_free_mb, dry_run=dry))


def run_engine(spec: TaskSpec, stop_when=None, timeout: float = 120.0, why: str = "pause"):
    """``run_worker(spec)`` with the BT engine in this process (a thread); ``stop_when(events)`` -> True puts a stop
    line into ``em.control``.  Returns (Events, Emitter)."""
    from cozone.core import worker

    ev = Events()
    em = Emitter(ev)
    th = threading.Thread(target=worker.run_worker, args=(spec, em), daemon=True, name="bt-engine")
    th.start()
    t0 = time.monotonic()
    stopped = False
    while th.is_alive() and time.monotonic() - t0 < timeout:
        if stop_when is not None and not stopped and stop_when(ev):
            em.control.put({"op": "stop", "why": why})
            stopped = True
        th.join(0.05)
    if th.is_alive():
        em.control.put({"op": "stop", "why": "exit"})
        th.join(30)
        raise AssertionError("the engine did not end in time:\n" + "\n".join(ev.lines[-40:]))
    return ev, em


def downloaded(ev: Events) -> int:
    """The highest ``done`` of the transfer events."""
    return max([int(e.get("done") or 0) for e in ev.of("transfer")] or [0])


def assert_loopback(*sessions) -> None:
    """No alert of these sessions named any address but 127.0.0.1."""
    for s in sessions:
        bad = sorted(a for a in getattr(s, "addresses", ()) if a != LOOP)
        assert not bad and not getattr(s, "violations", []), f"non-loopback addresses: {bad} {s.violations}"
