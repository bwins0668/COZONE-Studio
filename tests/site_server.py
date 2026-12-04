"""v0.18 offline site server for the new-platform engines (contract C4: the interface below is frozen; G2 may add
helpers, G1 may import it).  127.0.0.1 only, nothing ever leaves this machine.

* :class:`SiteServer` (``SiteServer(fixtures_root=None)``) answers for any number of hosts on 127.0.0.1 - one port per
  host, so a request keeps its exact path and query - from fixtures matched by (host, path, query subset, method).
  Every request is counted (``hits`` / :meth:`SiteServer.count`); one without a fixture gets 404 and is listed in
  ``misses``.  Bodies and header values may name a host's local origin as ``@@<host>@@`` (``@@www.nicovideo.jp@@/x``
  -> ``http://127.0.0.1:<its port>/x``), so media and HLS links of a fixture point at 127.0.0.1 directly.  A playlist
  (``.m3u8``) with an absolute link off 127.0.0.1 is never served: 500, and the link goes to ``problems`` (FFmpeg
  would fetch it itself, out of every Python guard).  Ranges are honoured (206) for the downloaders.
  Fixtures: :meth:`SiteServer.add` / :meth:`SiteServer.add_json` / :meth:`SiteServer.add_files` in code, and from
  ``fixtures_root``: ``routes.json`` (a list of ``{"host", "path", "query": {...} (a subset of the request's),
  "method", "status", "headers", "file" | "body" | "json", "times"}``) and plain files ``<host>/<path>`` (GET of that
  very path).  The fixture with the most query items wins, then the one added last; ``times`` = served that often,
  then the next match answers.
* :func:`rewrite_transport` (``rewrite_transport(monkeypatch, server, hosts)``): requests to ``https://<host>/…`` of
  the listed hosts go to the server instead.  It works where every HTTP request of gallery-dl's
  ``Extractor.request``, its downloader, OmniGrab's ``MediaDownloader`` and yt-dlp's ``YoutubeDL.urlopen`` (its
  requests handler, preferred for every http(s) request) ends - ``requests.adapters.HTTPAdapter.send`` - with a copy
  of the request, so cookies, redirects and ``response.url`` keep the public host and real extractors with their
  hard-coded hosts run unchanged.  ``hosts``: exact names, or ``*.<domain>`` for every sub-domain.
* :func:`local_only` (``with local_only(*servers) as guard:``): any connection or name lookup off 127.0.0.1, and any
  child process (FFmpeg …) handed a link off 127.0.0.1, is refused at once and fails the block at its end (also when
  the code swallowed the refusal); so does a ``problems`` entry of a server given.  ``guard.attempts`` lists them,
  ``guard.handed`` every link a child process got.
* :func:`install_ies` (``install_ies(monkeypatch, *classes)``): fake yt-dlp extractors tried before the bundled ones.
* media made by the bundled FFmpeg (``imageio_ffmpeg``; lavfi, as ``tests/yt_local.py``): :func:`mp4_bytes`,
  :func:`hls_files` (a VOD playlist with relative links, optionally AES-128 with its key) and :func:`add_hls`.
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional, Union
from urllib.parse import parse_qs, urlsplit, urlunsplit

LOCAL = "127.0.0.1"
_TOKEN = re.compile(r"@@([A-Za-z0-9.-]+)@@")
_LINK = re.compile(r"(?i)\b(?:https?|rtmps?|rtsp|wss?|ftp|tcp|udp)://[^\s'\"<>,]+")
_CTYPES = {".json": "application/json", ".m3u8": "application/vnd.apple.mpegurl", ".ts": "video/mp2t",
           ".mp4": "video/mp4", ".m4a": "audio/mp4", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
           ".webp": "image/webp", ".gif": "image/gif", ".html": "text/html; charset=utf-8", ".htm": "text/html",
           ".xml": "application/xml", ".txt": "text/plain; charset=utf-8", ".key": "application/octet-stream",
           ".bin": "application/octet-stream"}


@dataclass
class Hit:
    """One request the server got: ``host`` is the host the client asked for (the port says which)."""
    method: str
    host: str
    path: str
    query: dict                     # name -> first value
    status: int
    body: bytes = b""


@dataclass
class _Fixture:
    host: str
    path: str
    body: Union[bytes, Callable] = b""
    query: dict = field(default_factory=dict)
    method: str = "GET"
    status: int = 200
    headers: dict = field(default_factory=dict)
    times: Optional[int] = None
    served: int = 0

    def matches(self, method: str, host: str, path: str, query: dict) -> bool:
        if self.times is not None and self.served >= self.times:
            return False
        if self.host != host or self.path != path:
            return False
        if self.method != method and not (self.method == "GET" and method == "HEAD"):
            return False
        return all(query.get(k) == str(v) for k, v in self.query.items())


def _ctype(path: str) -> str:
    return _CTYPES.get(os.path.splitext(path.lower())[1], "application/octet-stream")


class SiteServer:
    """The fixture server (module docstring)."""

    def __init__(self, fixtures_root=None):
        self.root = Path(fixtures_root) if fixtures_root else None
        self.fixtures: list[_Fixture] = []
        self.hits: list[Hit] = []
        self.misses: list[Hit] = []
        self.problems: list[str] = []
        self.lock = threading.RLock()
        self._servers: dict[str, ThreadingHTTPServer] = {}
        self._host_of: dict[int, str] = {}
        if self.root is not None and (self.root / "routes.json").is_file():
            for r in json.loads((self.root / "routes.json").read_text("utf-8")):
                self._add_route(r)

    # -- addresses
    def origin(self, host: str) -> str:
        """``http://127.0.0.1:<port>`` of ``host`` (its listener starts on first use)."""
        host = str(host).lower()
        with self.lock:
            srv = self._servers.get(host)
            if srv is None:
                srv = self._start(host)
            return f"http://{LOCAL}:{srv.server_address[1]}"

    def url(self, host: str, path: str = "/") -> str:
        """The local URL of ``path`` (may carry a query) on ``host``."""
        return self.origin(host) + (path if path.startswith("/") else "/" + path)

    def host_of_port(self, port: int) -> str:
        return self._host_of.get(int(port), "")

    def local(self, url: str) -> str:
        """``url`` on this server (its host's origin, same path and query)."""
        u = urlsplit(url)
        return urlunsplit(("http", f"{LOCAL}:{urlsplit(self.origin(u.hostname or '')).port}", u.path or "/",
                           u.query, ""))

    def public(self, url: str) -> str:
        """A local URL of this server as the client asked for it (``https://<host>/…``); other URLs as they are."""
        try:
            u = urlsplit(str(url))
            host = self._host_of.get(u.port or 0, "") if u.hostname == LOCAL else ""
        except ValueError:
            return url
        return urlunsplit(("https", host, u.path or "/", u.query, u.fragment)) if host else url

    def fill(self, text: str) -> str:
        """``@@<host>@@`` tokens -> local origins."""
        return _TOKEN.sub(lambda m: self.origin(m.group(1)), str(text))

    # -- fixtures
    def add(self, host: str, path: str, body: Union[bytes, str, Callable] = b"", *, query: Optional[dict] = None,
            method: str = "GET", status: int = 200, headers: Optional[dict] = None, content_type: str = "",
            times: Optional[int] = None) -> _Fixture:
        """A fixture: ``body`` bytes / text, or ``callable(hit) -> (status, headers, bytes)`` for an answer computed
        per request.  ``query`` items must all be in the request's query."""
        hdrs = dict(headers or {})
        if content_type or not any(k.lower() == "content-type" for k in hdrs):
            hdrs["Content-Type"] = content_type or _ctype(path)
        fx = _Fixture(str(host).lower(), path if path.startswith("/") else "/" + path,
                      body.encode("utf-8") if isinstance(body, str) else body, dict(query or {}), method.upper(),
                      int(status), hdrs, times)
        with self.lock:
            self.fixtures.append(fx)
        self.origin(host)
        return fx

    def add_json(self, host: str, path: str, data, **kw) -> _Fixture:
        return self.add(host, path, json.dumps(data, ensure_ascii=False), content_type="application/json", **kw)

    def add_files(self, host: str, base: str, files: dict) -> None:
        """``files`` (name -> bytes) under ``base`` ('/hls/' …) on ``host``."""
        base = "/" + base.strip("/") + "/" if base.strip("/") else "/"
        for name, data in files.items():
            self.add(host, base + name, data)

    def _add_route(self, r: dict) -> None:
        if "json" in r:
            body = json.dumps(r["json"], ensure_ascii=False).encode("utf-8")
        elif "file" in r:
            body = (self.root / r["file"]).read_bytes()
        else:
            body = str(r.get("body", "")).encode("utf-8")
        self.add(r["host"], r["path"], body, query=r.get("query"), method=r.get("method", "GET"),
                 status=r.get("status", 200), headers=r.get("headers"), times=r.get("times"),
                 content_type=r.get("content_type", "application/json" if "json" in r else ""))

    # -- counting
    def count(self, host: Optional[str] = None, path: Optional[str] = None, method: Optional[str] = None) -> int:
        """Requests that match (None = any)."""
        with self.lock:
            return sum(1 for h in self.hits if (host is None or h.host == host.lower())
                       and (path is None or h.path == path) and (method is None or h.method == method.upper()))

    # -- serving
    def _start(self, host: str) -> ThreadingHTTPServer:
        srv = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                srv._serve(self, "GET")

            def do_HEAD(self):
                srv._serve(self, "HEAD")

            def do_POST(self):
                srv._serve(self, "POST")

            def do_PUT(self):
                srv._serve(self, "PUT")

            def do_OPTIONS(self):
                srv._serve(self, "OPTIONS")

        class S(ThreadingHTTPServer):
            daemon_threads = True
            request_queue_size = 64

            def handle_error(self, request, client_address):
                pass                    # a client closing early (a size probe, a cancelled range) is expected

        s = S((LOCAL, 0), H)
        self._servers[host] = s
        self._host_of[s.server_address[1]] = host
        threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
                         name=f"og-site-{host}").start()
        return s

    def _serve(self, h: BaseHTTPRequestHandler, method: str) -> None:
        host = self._host_of.get(h.server.server_address[1], "")
        u = urlsplit(h.path)
        query = {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
        n = int(h.headers.get("Content-Length") or 0)
        sent = h.rfile.read(n) if n > 0 else b""
        hit = Hit(method, host, u.path or "/", query, 0, sent)
        status, headers, body = self._answer(hit, h.headers.get("Range"))
        hit.status = status
        with self.lock:
            self.hits.append(hit)
            if status == 404 and headers.get("X-OG-Miss"):
                self.misses.append(hit)
        h.send_response(status)
        for k, v in headers.items():
            h.send_header(k, v)
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        if method != "HEAD":
            h.wfile.write(body)

    def _answer(self, hit: Hit, rng: Optional[str]) -> tuple[int, dict, bytes]:
        with self.lock:
            # the fixture with the most query items wins, then the one added last
            found = [(len(f.query), i, f) for i, f in enumerate(self.fixtures)
                     if f.matches(hit.method, hit.host, hit.path, hit.query)]
            fx = max(found, key=lambda t: t[:2])[2] if found else None
            if fx is not None:
                fx.served += 1
        if fx is None:
            data = self._file(hit) if hit.method in ("GET", "HEAD") else None
            if data is None:
                return 404, {"Content-Type": "text/plain", "X-OG-Miss": "1"}, b"no fixture"
            status, headers, body = 200, {"Content-Type": _ctype(hit.path)}, data
        elif callable(fx.body):
            status, headers, body = fx.body(hit)
            headers = dict(headers or {})
            body = body.encode("utf-8") if isinstance(body, str) else bytes(body or b"")
        else:
            status, headers, body = fx.status, dict(fx.headers), fx.body
        headers = {k: self.fill(v) for k, v in headers.items()}
        if b"@@" in body:
            try:
                body = self.fill(body.decode("utf-8")).encode("utf-8")
            except UnicodeDecodeError:
                pass                                    # (media bytes: never touched)
        if hit.path.lower().endswith(".m3u8") or body.lstrip()[:7] == b"#EXTM3U":
            off = [x for x in _LINK.findall(body.decode("utf-8", "replace")) if urlsplit(x).hostname != LOCAL]
            if off:
                with self.lock:
                    self.problems.extend(f"playlist {hit.host}{hit.path} links {x}" for x in off)
                return 500, {"Content-Type": "text/plain"}, b"playlist links off 127.0.0.1"
        if status == 200 and rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            try:
                start = int(a) if a else max(0, len(body) - int(b))
                end = min(int(b), len(body) - 1) if (a and b) else len(body) - 1
            except ValueError:
                start, end = 0, len(body) - 1
            if start >= len(body):
                return 416, {"Content-Range": f"bytes */{len(body)}"}, b""
            headers["Content-Range"] = f"bytes {start}-{end}/{len(body)}"
            headers["Accept-Ranges"] = "bytes"
            return 206, headers, body[start:end + 1]
        if status == 200:
            headers.setdefault("Accept-Ranges", "bytes")
        return status, headers, body

    def _file(self, hit: Hit) -> Optional[bytes]:
        """``fixtures_root/<host>/<path>`` (never outside it)."""
        if self.root is None:
            return None
        base = (self.root / hit.host).resolve()
        p = (base / hit.path.lstrip("/")).resolve()
        if base not in p.parents or not p.is_file():
            return None
        return p.read_bytes()

    def close(self) -> None:
        with self.lock:
            servers = list(self._servers.values())
            self._servers.clear()
        for s in servers:
            s.shutdown()
            s.server_close()

    def __enter__(self) -> "SiteServer":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# ====================================================================== the transport
def _host_matcher(hosts) -> Callable[[str], bool]:
    exact = {str(h).lower() for h in hosts if not str(h).startswith("*.")}
    subs = tuple("." + str(h)[2:].lower() for h in hosts if str(h).startswith("*."))

    def want(host: str) -> bool:
        h = str(host or "").lower().rstrip(".")
        return h in exact or (bool(subs) and (h.endswith(subs) or "." + h in subs))
    return want


def rewrite_transport(monkeypatch, server: SiteServer, hosts) -> None:
    """Requests to the listed ``hosts`` go to ``server`` (module docstring); undone with ``monkeypatch``."""
    import requests.adapters

    want = _host_matcher(hosts)
    orig_send = requests.adapters.HTTPAdapter.send

    def send(self, request, *args, **kwargs):
        try:
            host = urlsplit(request.url).hostname or ""
        except ValueError:
            host = ""
        if not want(host):
            return orig_send(self, request, *args, **kwargs)
        local = request.copy()
        local.url = server.local(request.url)
        if len(args) < 5:
            kwargs["proxies"] = {}                  # (never through a proxy of the environment)
        resp = orig_send(self, local, *args, **kwargs)
        resp.url = server.public(resp.url)          # (cookies and links of the answer keep the public host)
        resp.request = request
        return resp

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)


def install_ies(monkeypatch, *classes) -> None:
    """yt-dlp extractor classes (a test's fake site) that every ``YoutubeDL`` tries before the bundled ones, one
    instance per ``YoutubeDL``; undone with ``monkeypatch``.  A ``url_result`` names a fake one by its ``ie_key()``."""
    import yt_dlp

    orig = yt_dlp.YoutubeDL.add_default_info_extractors

    def add_default_info_extractors(ydl):
        for cls in classes:
            ydl.add_info_extractor(cls())
        return orig(ydl)

    monkeypatch.setattr(yt_dlp.YoutubeDL, "add_default_info_extractors", add_default_info_extractors)


# ====================================================================== nothing off this machine
class _Guard:
    """What :func:`local_only` refused: ``attempts`` (texts), ``handed`` (links child processes got)."""

    def __init__(self, servers):
        self.servers = servers
        self.attempts: list[str] = []
        self.handed: list[str] = []
        self.lock = threading.Lock()

    def refuse(self, what: str) -> None:
        with self.lock:
            self.attempts.append(what)

    @property
    def count(self) -> int:
        return len(self.attempts)


def _ok_host(host) -> bool:
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "replace")
    return host in (None, "", LOCAL)


# options whose value is no link a child process opens (a header, a cookie, a tag): FFmpeg's -headers carry yt-dlp's
# Referer, which names the site
_NOT_OPENED = {"-headers", "-referer", "-user_agent", "-user-agent", "-cookies", "-metadata", "-title"}


def _opened_links(args) -> list[str]:
    """The links among a child process's arguments: an argument that is a link (FFmpeg's ``-i <url>``, a URL of a
    command line) - not a value of ``_NOT_OPENED``.  A whole command line (a string) is split on spaces."""
    if isinstance(args, (str, bytes, os.PathLike)):
        args = (os.fsdecode(args) if not isinstance(args, str) else args).split()
    out, skip = [], False
    for a in args or ():
        a = (os.fsdecode(a) if isinstance(a, (bytes, os.PathLike)) else str(a)).strip().strip('"')
        if skip:
            skip = False
            continue
        if a in _NOT_OPENED or a.startswith("-metadata"):
            skip = True
            continue
        m = _LINK.match(a)
        if m:
            out.append(m.group(0))
    return out


class local_only:  # noqa: N801  (used like a function: ``with local_only():``)
    """Nothing off 127.0.0.1 while the block runs (module docstring)."""

    def __init__(self, *servers: SiteServer):
        self.guard = _Guard(servers)
        self._undo: list = []

    def __enter__(self) -> _Guard:
        g = self.guard
        real_gai, real_ghbn, real_ghbn_ex = socket.getaddrinfo, socket.gethostbyname, socket.gethostbyname_ex
        real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex
        real_popen = subprocess.Popen.__init__

        def getaddrinfo(host, *a, **k):
            if not _ok_host(host):
                g.refuse(f"DNS {host!r}")
                raise socket.gaierror(socket.EAI_NONAME, f"site_server.local_only: looked up {host!r}")
            return real_gai(host, *a, **k)

        def gethostbyname(host):
            if not _ok_host(host):
                g.refuse(f"DNS {host!r}")
                raise socket.gaierror(socket.EAI_NONAME, f"site_server.local_only: looked up {host!r}")
            return real_ghbn(host)

        def gethostbyname_ex(host):
            if not _ok_host(host):
                g.refuse(f"DNS {host!r}")
                raise socket.gaierror(socket.EAI_NONAME, f"site_server.local_only: looked up {host!r}")
            return real_ghbn_ex(host)

        def _target(address):
            return address[0] if isinstance(address, tuple) and address else None

        def connect(sock, address):
            if isinstance(address, tuple) and not _ok_host(_target(address)):
                g.refuse(f"connect {address!r}")
                raise ConnectionRefusedError(10061, f"site_server.local_only: connected to {address!r}")
            return real_connect(sock, address)

        def connect_ex(sock, address):
            if isinstance(address, tuple) and not _ok_host(_target(address)):
                g.refuse(f"connect {address!r}")
                return 10061
            return real_connect_ex(sock, address)

        def popen_init(proc, args, *a, **k):
            links = _opened_links(args)
            with g.lock:
                g.handed.extend(links)
            off = [x for x in links if urlsplit(x).hostname != LOCAL]
            if off:
                g.refuse(f"child process got {off[0]}")
                raise PermissionError(f"site_server.local_only: a child process was handed {off[0]}")
            return real_popen(proc, args, *a, **k)

        for obj, name, new in ((socket, "getaddrinfo", getaddrinfo), (socket, "gethostbyname", gethostbyname),
                               (socket, "gethostbyname_ex", gethostbyname_ex),
                               (socket.socket, "connect", connect), (socket.socket, "connect_ex", connect_ex),
                               (subprocess.Popen, "__init__", popen_init)):
            self._undo.append((obj, name, getattr(obj, name)))
            setattr(obj, name, new)
        return g

    def __exit__(self, exc_type, exc, tb) -> None:
        for obj, name, old in reversed(self._undo):
            setattr(obj, name, old)
        self._undo.clear()
        g = self.guard
        problems = [p for s in g.servers for p in s.problems]
        if (g.attempts or problems) and exc_type is None:
            raise AssertionError("site_server.local_only: off 127.0.0.1: " + "; ".join((g.attempts + problems)[:5]))


# ====================================================================== media made by FFmpeg
AES_KEY = bytes(range(16))
AES_IV = "0x000102030405060708090a0b0c0d0e0f"
_media_lock = threading.Lock()
_media: dict = {}


def ffmpeg_exe() -> str:
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def _scratch() -> Path:
    root = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "Temp" / "og"
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="ogsite_", dir=str(root)))


def _ffmpeg(args: list, cwd: Path) -> None:
    p = subprocess.run([ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", *args], cwd=str(cwd),
                       capture_output=True, timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if p.returncode != 0:
        raise RuntimeError("ffmpeg: " + p.stderr.decode("utf-8", "replace")[-500:])


def _clean(d: Path) -> None:
    for f in d.iterdir():
        try:
            f.unlink()
        except OSError:
            pass
    try:
        d.rmdir()
    except OSError:
        pass


_AV = ["-f", "lavfi", "-i", "testsrc=size=160x90:rate=10", "-f", "lavfi", "-i", "sine=frequency=440",
       "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "48k"]


def mp4_bytes(seconds: float = 1.0) -> bytes:
    """A small real H.264 + AAC .mp4 (made once per process)."""
    key = ("mp4", float(seconds))
    with _media_lock:
        if key not in _media:
            d = _scratch()
            try:
                _ffmpeg([*_AV, "-t", str(seconds), "-movflags", "+faststart", "out.mp4"], d)
                _media[key] = (d / "out.mp4").read_bytes()
            finally:
                _clean(d)
        return _media[key]


def hls_files(seconds: float = 2.0, *, encrypted: bool = False, segment: float = 1.0) -> dict:
    """A VOD HLS stream as files: ``index.m3u8`` (relative links only), ``seg<N>.ts`` and - ``encrypted`` - AES-128
    with ``key.bin`` (:data:`AES_KEY`, IV :data:`AES_IV`).  Made once per process."""
    key = ("hls", float(seconds), bool(encrypted), float(segment))
    with _media_lock:
        if key not in _media:
            d = _scratch()
            try:
                args = [*_AV, "-t", str(seconds), "-f", "hls", "-hls_time", str(segment), "-hls_playlist_type", "vod",
                        "-hls_segment_filename", "seg%d.ts"]
                if encrypted:
                    (d / "key.bin").write_bytes(AES_KEY)
                    (d / "keyinfo.txt").write_text(f"key.bin\n{d / 'key.bin'}\n{AES_IV[2:]}\n", "utf-8")
                    args += ["-hls_key_info_file", "keyinfo.txt"]
                _ffmpeg([*args, "index.m3u8"], d)
                _media[key] = {f.name: f.read_bytes() for f in d.iterdir()
                               if f.name == "index.m3u8" or f.suffix == ".ts" or f.name == "key.bin"}
            finally:
                _clean(d)
        return dict(_media[key])


def add_hls(server: SiteServer, host: str, base: str = "/hls/", *, encrypted: bool = False,
            seconds: float = 2.0) -> str:
    """:func:`hls_files` served under ``base`` on ``host``; returns the playlist's local URL (put it in a fixture as
    it is: FFmpeg gets it straight from yt-dlp)."""
    server.add_files(host, base, hls_files(seconds, encrypted=encrypted))
    return server.url(host, "/" + base.strip("/") + "/index.m3u8")
