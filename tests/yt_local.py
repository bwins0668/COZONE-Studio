"""v0.14 G1 YouTube test helpers, offline (127.0.0.1 only).

* :class:`GoogleVideo` - a fake googlevideo: ``/videoplayback?id=<blob>&itag=<n>&c=<client>[&expire=<unix>]``, Range
  headers and googlevideo's ``range=a-b`` query, a per-connection cap, a per-request latency, a link cap shared by
  every response, refusals on demand (``deny``: 403 / 410 for the next N requests of a blob, from byte M on) and
  expiring URLs (``expire`` in the past -> 403).  Blobs are real bytes (media made by FFmpeg) or a synthetic size
  (``add_size``: content ``pattern_at`` of each offset, so any window can be checked).  ``python tests/yt_local.py
  serve <portfile> ...`` runs it in its own process (benchmarks).
* :func:`media` - small real streams made by the bundled FFmpeg (``imageio_ffmpeg``; lavfi ``testsrc`` / ``sine``):
  H.264 / VP9 / AV1 video-only, AAC / Opus audio-only.
* :func:`fmt` / :func:`ladder` / :func:`video_info` / :func:`entry` - info dicts shaped like yt-dlp's YoutubeIE /
  YoutubeTabIE results (format ids, codecs, ``quality``, ``_format_sort_fields``, ``c=`` client tags).
* :class:`FakeYouTube` - monkeypatches ``YoutubeIE._real_extract`` (videos by id: an info dict, an exception, a
  callable; warnings reported through the extractor exactly like yt-dlp's solve-failure warnings) and
  ``YoutubeTabIE._real_extract`` (channels / tabs / playlists as ``playlist_result`` with lazy pages; a page can
  raise - 429, incomplete data - or loop, which calls the extractor's ``write_debug`` like yt-dlp).  ``pages``
  counts every listing request (first pages included), ``calls`` every video extraction, ``stamps`` its time.
* :class:`FakeClock` (``World.fake_clock``) - the engine's wall clock (also its pace record), moved on by its waits.
"""
from __future__ import annotations

import copy
import hashlib
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parents[1]
UC = "UC" + "a_b-c" * 4 + "xy"                         # a channel id with '_' and '-' (24 characters)
assert len(UC) == 24
WATCH = "https://www.youtube.com/watch?v={id}"

# ====================================================================== media made by FFmpeg
MEDIA_KINDS = {
    "h264": (["-f", "lavfi", "-i", "testsrc=size=320x180:rate=25", "-t", "2", "-c:v", "libx264", "-preset",
              "ultrafast", "-pix_fmt", "yuv420p", "-an", "-f", "mp4"], "mp4"),
    "vp9": (["-f", "lavfi", "-i", "testsrc=size=320x180:rate=25", "-t", "2", "-c:v", "libvpx-vp9", "-deadline",
             "realtime", "-cpu-used", "8", "-b:v", "150k", "-an", "-f", "webm"], "webm"),
    "av1": (["-f", "lavfi", "-i", "testsrc=size=160x90:rate=10", "-t", "1", "-c:v", "libaom-av1", "-cpu-used", "8",
             "-b:v", "60k", "-an", "-f", "mp4"], "mp4"),
    "aac": (["-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:a", "aac", "-b:a", "64k", "-vn", "-f",
             "ipod"], "m4a"),
    "opus": (["-f", "lavfi", "-i", "sine=frequency=660:duration=2", "-c:a", "libopus", "-b:a", "32k", "-vn", "-f",
              "webm"], "webm"),
}
_media_lock = threading.Lock()
_media: dict[str, bytes] = {}


def ffmpeg_exe() -> str:
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def media(kind: str) -> bytes:
    """A small real stream of ``kind`` (MEDIA_KINDS), made once per process."""
    with _media_lock:
        if kind not in _media:
            args, ext = MEDIA_KINDS[kind]
            d = Path(tempfile.mkdtemp(prefix="ogyt_media_", dir=_tmp_root()))
            out = d / f"{kind}.{ext}"
            p = subprocess.run([ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", *args, str(out)],
                               capture_output=True, timeout=120,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if p.returncode != 0 or not out.is_file():
                raise RuntimeError(f"ffmpeg {kind}: {p.stderr.decode('utf-8', 'replace')[-500:]}")
            _media[kind] = out.read_bytes()
            try:
                out.unlink()
                d.rmdir()
            except OSError:
                pass
        return _media[kind]


def _tmp_root() -> str:
    root = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "Temp" / "og"
    root.mkdir(parents=True, exist_ok=True)
    return str(root)


def probe_streams(path) -> list[str]:
    """``codec_type:codec_name`` of every stream of a file (ffmpeg -i), e.g. ["video:h264", "audio:aac"]."""
    p = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", str(path)], capture_output=True, timeout=60,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    out = []
    for line in p.stderr.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if line.startswith("Stream #") and ": Video: " in line:
            out.append("video:" + line.split(": Video: ", 1)[1].split()[0].rstrip(","))
        elif line.startswith("Stream #") and ": Audio: " in line:
            out.append("audio:" + line.split(": Audio: ", 1)[1].split()[0].rstrip(","))
    return out


# ====================================================================== a fake googlevideo
PATTERN = random.Random(14).randbytes(1 << 20)


def pattern_at(offset: int, n: int) -> bytes:
    """``n`` bytes of a synthetic blob from ``offset`` on."""
    out = bytearray()
    while n > 0:
        off = offset % len(PATTERN)
        k = min(n, len(PATTERN) - off)
        out += PATTERN[off:off + k]
        offset += k
        n -= k
    return bytes(out)


class _Link:
    """A token schedule every response shares: the sum of all streams stays at ``rate`` bytes/s."""

    def __init__(self):
        self.lock = threading.Lock()
        self.t = 0.0

    def wait(self, n: int, rate: float) -> None:
        with self.lock:
            now = time.monotonic()
            start = max(now, self.t)
            self.t = start + n / rate
            d = self.t - now
        if d > 0:
            time.sleep(d)


class GoogleVideo:
    """127.0.0.1 server of stream blobs (module docstring).  ``requests`` records (method, blob, start, end, status,
    connection serial); ``max_active`` the most responses at once."""

    def __init__(self, conn_cap: float = 0.0, latency: float = 0.0, link_cap: float = 0.0):
        self.blobs: dict[str, bytes] = {}
        self.sizes: dict[str, int] = {}
        self.conn_cap, self.latency, self.link_cap = conn_cap, latency, link_cap
        self.requests: list[tuple] = []
        self.denials: dict[str, list] = {}
        self.cuts: dict[str, list] = {}
        self.revoked: set[str] = set()
        self.lock = threading.Lock()
        self.active = self.max_active = 0
        self.sent = 0
        self._link = _Link()
        srv = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                srv._serve(self, head=False)

            def do_HEAD(self):
                srv._serve(self, head=True)

        class S(ThreadingHTTPServer):
            daemon_threads = True
            request_queue_size = 64

            def handle_error(self, request, client_address):
                pass                    # clients closing early (a size probe, a cancelled range) are expected

        self.httpd = S(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True, name="og-fake-googlevideo")
        self.thread.start()

    # -- setup
    def add(self, key: str, data: bytes) -> str:
        self.blobs[key] = bytes(data)
        self.sizes[key] = len(data)
        return key

    def add_size(self, key: str, size: int) -> str:
        self.sizes[key] = int(size)
        return key

    def size(self, key: str) -> int:
        return self.sizes[key]

    def content(self, key: str) -> bytes:
        return self.blobs[key] if key in self.blobs else pattern_at(0, self.sizes[key])

    def url(self, key: str, itag, client: str = "TVHTML5", expire: Optional[float] = None, **query) -> str:
        q = {"id": key, "itag": str(itag), "c": client, "n": "solved", **{k: str(v) for k, v in query.items()}}
        if expire is not None:
            q["expire"] = str(int(expire))
        return f"http://127.0.0.1:{self.port}/videoplayback?" + urllib.parse.urlencode(q)

    def deny(self, key: str, status: int = 403, times: int = 1, after: int = 0) -> None:
        """The next ``times`` requests of ``key`` that start at byte ``after`` or later get ``status``."""
        with self.lock:
            self.denials.setdefault(key, []).append([status, times, after])

    def cut(self, key: str, at: int, revoke: bool = True) -> None:
        """The next response of ``key`` stops after byte ``at`` (the connection drops); ``revoke``: the URL token
        (``tok``) it was asked with is refused (403) from then on - an expired googlevideo URL."""
        with self.lock:
            self.cuts.setdefault(key, []).append([int(at), bool(revoke)])

    def gets(self, key: str = "") -> list:
        return [r for r in self.requests if r[0] == "GET" and (not key or r[1] == key)]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    # -- serving
    def _refusal(self, key: str, start: int) -> int:
        with self.lock:
            for d in self.denials.get(key, []):
                if d[1] > 0 and start >= d[2]:
                    d[1] -= 1
                    return d[0]
        return 0

    def _serve(self, h: BaseHTTPRequestHandler, head: bool) -> None:
        u = urllib.parse.urlsplit(h.path)
        q = urllib.parse.parse_qs(u.query)
        key = (q.get("id") or [""])[0]
        if key not in self.sizes:
            self._status(h, 404)
            self.requests.append((h.command, key, 0, 0, 404, "", ""))
            return
        size = self.sizes[key]
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if self.latency:
                time.sleep(self.latency)
            rng = ("bytes=" + q["range"][0]) if "range" in q else h.headers.get("Range")
            by_query = "range" in q
            start, end, status = 0, size - 1, 200
            if rng:
                a, _, b = rng.split("=", 1)[1].partition("-")
                start = int(a or 0)
                end = min(int(b), size - 1) if b else size - 1
                if start >= size:
                    self.requests.append((h.command, key, start, end, 416, "", ""))
                    h.send_response(416)
                    h.send_header("Content-Range", f"bytes */{size}")
                    h.send_header("Content-Length", "0")
                    h.end_headers()
                    return
                status = 200 if by_query else 206           # googlevideo answers range= with 200 + the slice
            expire = (q.get("expire") or [""])[0]
            tok = (q.get("tok") or [""])[0]
            refused = self._refusal(key, start) or (403 if expire and float(expire) < time.time() else 0) or (
                403 if tok and tok in self.revoked else 0)
            itag = (q.get("itag") or [""])[0]
            if refused:
                self.requests.append((h.command, key, start, end, refused, tok, itag))
                self._status(h, refused)
                return
            self.requests.append((h.command, key, start, end, status, tok, itag))
            n = end - start + 1
            stop_at = None
            if not head:
                with self.lock:
                    pending = self.cuts.get(key) or []
                    if pending and start < pending[0][0]:
                        at, revoke = pending.pop(0)
                        stop_at = at
                        if revoke and tok:
                            self.revoked.add(tok)
            h.send_response(status)
            h.send_header("Content-Length", str(n))
            h.send_header("Content-Type", "application/octet-stream")
            h.send_header("Accept-Ranges", "bytes")
            h.send_header("ETag", '"%s"' % hashlib.md5(key.encode()).hexdigest())
            if status == 206:
                h.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            h.end_headers()
            if head:
                return
            piece = 256 * 1024 if (self.conn_cap or self.link_cap) else 1024 * 1024
            pos, left, sent, t0 = start, n, 0, time.monotonic()
            data = self.blobs.get(key)
            while left:
                k = min(piece, left)
                if stop_at is not None:
                    k = min(k, stop_at - pos)
                    if k <= 0:
                        h.wfile.flush()
                        h.close_connection = True
                        try:
                            h.connection.shutdown(2)
                        except OSError:
                            pass
                        return
                chunk = data[pos:pos + k] if data is not None else pattern_at(pos, k)
                if self.link_cap:
                    self._link.wait(k, self.link_cap)
                h.wfile.write(chunk)
                pos += k
                left -= k
                sent += k
                with self.lock:
                    self.sent += k
                if self.conn_cap:
                    d = t0 + sent / self.conn_cap - time.monotonic()
                    if d > 0:
                        time.sleep(d)
        except (ConnectionError, OSError):
            pass
        finally:
            with self.lock:
                self.active -= 1

    @staticmethod
    def _status(h: BaseHTTPRequestHandler, status: int) -> None:
        h.send_response(status)
        h.send_header("Content-Length", "0")
        h.end_headers()


class RemoteGoogleVideo:
    """The same server in its own process (benchmarks: the client is not slowed by the server's threads), serving
    synthetic blobs of the sizes given; ``url`` like :class:`GoogleVideo`."""

    def __init__(self, sizes: dict[str, int], conn_cap: float = 0.0, latency: float = 0.0, link_cap: float = 0.0,
                 env: Optional[dict] = None):
        d = Path(tempfile.mkdtemp(prefix="ogyt_srv_", dir=_tmp_root()))
        self.portfile = d / "port.txt"
        args = [sys.executable, "-X", "utf8", str(Path(__file__).resolve()), "serve", str(self.portfile),
                "--conn-cap", str(conn_cap), "--latency", str(latency), "--link-cap", str(link_cap)]
        for k, v in sizes.items():
            args += ["--blob", f"{k}={int(v)}"]
        self.sizes = dict(sizes)
        self.proc = subprocess.Popen(args, cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        t0 = time.monotonic()
        while not (self.portfile.is_file() and self.portfile.read_text().strip()):
            if self.proc.poll() is not None or time.monotonic() - t0 > 30:
                raise RuntimeError("fake googlevideo did not start: " + self.proc.stderr.read().decode()[-500:])
            time.sleep(0.05)
        self.port = int(self.portfile.read_text().strip())

    def size(self, key: str) -> int:
        return self.sizes[key]

    def url(self, key: str, itag, client: str = "TVHTML5", **query) -> str:
        q = {"id": key, "itag": str(itag), "c": client, "n": "solved", **{k: str(v) for k, v in query.items()}}
        return f"http://127.0.0.1:{self.port}/videoplayback?" + urllib.parse.urlencode(q)

    def close(self) -> None:
        self.proc.kill()
        self.proc.wait(10)
        try:
            self.portfile.unlink(missing_ok=True)
            self.portfile.parent.rmdir()
        except OSError:
            pass


def _serve_main(argv: list[str]) -> None:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("portfile")
    ap.add_argument("--conn-cap", type=float, default=0.0)
    ap.add_argument("--latency", type=float, default=0.0)
    ap.add_argument("--link-cap", type=float, default=0.0)
    ap.add_argument("--blob", action="append", default=[])
    a = ap.parse_args(argv)
    gv = GoogleVideo(conn_cap=a.conn_cap, latency=a.latency, link_cap=a.link_cap)
    for b in a.blob:
        k, _, v = b.partition("=")
        gv.add_size(k, int(v))
    Path(a.portfile).write_text(str(gv.port))
    gv.thread.join()


# ====================================================================== info dicts like yt-dlp's
QUALITY = ("tiny", "audio_quality_ultralow", "audio_quality_low", "audio_quality_medium", "audio_quality_high",
           "small", "medium", "large", "hd720", "hd1080", "hd1440", "hd2160", "hd2880", "highres")
_LABEL = {144: "tiny", 240: "small", 360: "medium", 480: "large", 720: "hd720", 1080: "hd1080", 1440: "hd1440",
          2160: "hd2160", 4320: "highres"}
FORMAT_SORT_FIELDS = ("quality", "res", "fps", "hdr:12", "source", "vcodec", "channels", "acodec", "lang", "proto")
VIDEO_ITAGS = {("avc1", 144): 160, ("avc1", 240): 133, ("avc1", 360): 134, ("avc1", 480): 135, ("avc1", 720): 136,
               ("avc1", 1080): 137, ("vp9", 144): 278, ("vp9", 240): 242, ("vp9", 360): 243, ("vp9", 480): 244,
               ("vp9", 720): 247, ("vp9", 1080): 248, ("vp9", 1440): 271, ("vp9", 2160): 313, ("av01", 144): 394,
               ("av01", 240): 395, ("av01", 360): 396, ("av01", 480): 397, ("av01", 720): 398, ("av01", 1080): 399,
               ("av01", 1440): 400, ("av01", 2160): 401, ("av01", 4320): 571}
VCODECS = {"avc1": ("avc1.640028", "mp4", "h264"), "vp9": ("vp9", "webm", "vp9"),
           "av01": ("av01.0.08M.08", "mp4", "av1")}
ACODECS = {"mp4a": (140, "mp4a.40.2", "m4a", "aac", 129.5), "opus": (251, "opus", "webm", "opus", 135.0)}


def fmt(gv, key: str, itag, *, vcodec: str = "none", acodec: str = "none", width: int = 0, height: int = 0,
        ext: str = "mp4", filesize: Optional[int] = None, client: str = "TVHTML5", fps: Optional[int] = None,
        tbr: float = 0.0, abr: float = 0.0, available_at: Optional[int] = None, expire: Optional[float] = None,
        quality: Optional[str] = None, tok: str = "") -> dict:
    """One https format of a fake googlevideo blob (``filesize`` defaults to the blob's size; ``tok`` = the URL token
    :meth:`GoogleVideo.cut` can revoke)."""
    query = {"tok": tok} if tok else {}
    if expire is not None:
        query["expire"] = int(expire)
    f = {"format_id": str(itag), "url": gv.url(key, itag, client, **query), "ext": ext, "vcodec": vcodec,
         "acodec": acodec, "protocol": "https",
         "filesize": gv.size(key) if filesize is None else filesize, "tbr": tbr or None,
         "quality": QUALITY.index(quality) if quality in QUALITY else None, "has_drm": False,
         "available_at": int(time.time()) if available_at is None else available_at,
         "downloader_options": {"http_chunk_size": 10 << 20}}
    if vcodec != "none":
        f.update(width=width, height=height, fps=fps or 25, container=f"{ext}_dash",
                 quality=QUALITY.index(quality or _LABEL.get(min(width, height) or height, "hd720")))
    if acodec != "none":
        f.update(abr=abr or tbr or None, asr=48000, audio_channels=2, container=f"{ext}_dash",
                 quality=QUALITY.index(quality or "audio_quality_medium"))
    return f


def ladder(gv, vid: str, heights=(1080, 720, 360), codecs=("avc1", "vp9"), audio=("mp4a", "opus"),
           portrait: bool = False, client: str = "TVHTML5", blobs: Optional[dict] = None,
           expire: Optional[float] = None, tok: str = "", available_at: Optional[int] = None) -> list[dict]:
    """A YouTube-like format ladder for ``vid``: every codec at every height its itag table knows (portrait: Shorts,
    e.g. 1080x1920), plus the audio formats.  ``blobs`` maps a codec / audio name to the blob key it serves (default:
    ``<vid>-<codec>`` registered from :func:`media`)."""
    out = []
    blobs = dict(blobs or {})
    for codec in codecs:
        key = blobs.get(codec) or f"{vid}-{codec}"
        if key not in gv.sizes:
            gv.add(key, media({"avc1": "h264", "vp9": "vp9", "av01": "av1"}[codec]))
        vcodec, ext, _ = VCODECS[codec]
        for h in heights:
            itag = VIDEO_ITAGS.get((codec, h))
            if itag is None:
                continue
            w = h * 16 // 9
            width, height = (h, w) if portrait else (w, h)
            out.append(fmt(gv, key, itag, vcodec=vcodec, width=width, height=height, ext=ext, client=client,
                           tbr=float(h) * (0.8 if codec == "av01" else 1.0), expire=expire, tok=tok,
                           available_at=available_at))
    for a in audio:
        key = blobs.get(a) or f"{vid}-{a}"
        if key not in gv.sizes:
            gv.add(key, media({"mp4a": "aac", "opus": "opus"}[a]))
        itag, acodec, ext, _, abr = ACODECS[a]
        out.append(fmt(gv, key, itag, acodec=acodec, ext=ext, client=client, abr=abr, tbr=abr, expire=expire,
                       tok=tok, available_at=available_at))
    return out


def video_info(vid: str, formats: list, *, title: str = "", channel: str = "测试频道", channel_id: str = UC,
               timestamp: int = 1717000000, duration: int = 2, live_status: str = "not_live",
               availability: str = "public", description: str = "简介第一行\n第二行", tags=("tag1", "标签二"),
               thumbnail: str = "") -> dict:
    """An info dict as YoutubeIE returns it (the fields OmniGrab reads, and what yt-dlp's selection needs)."""
    return {
        "id": vid, "title": title or f"视频 {vid}", "formats": formats,
        "thumbnails": [{"url": thumbnail, "id": "0"}] if thumbnail else [], "thumbnail": thumbnail or None,
        "description": description, "channel_id": channel_id, "channel": channel, "uploader": channel,
        "uploader_id": "@" + channel_id.lower()[:8], "channel_url": f"https://www.youtube.com/channel/{channel_id}",
        "duration": duration, "view_count": 1, "age_limit": 0, "webpage_url": WATCH.format(id=vid),
        "categories": ["People & Blogs"], "tags": list(tags), "live_status": live_status,
        "availability": availability, "timestamp": timestamp, "release_timestamp": None,
        "_format_sort_fields": FORMAT_SORT_FIELDS,
    }


def entry(vid: str, title: str = "", *, live_status=None, availability=None, timestamp=None,
          shorts: bool = False) -> dict:
    """A flat listing entry as YoutubeTabIE yields it."""
    url = f"https://www.youtube.com/shorts/{vid}" if shorts else WATCH.format(id=vid)
    return {"_type": "url", "ie_key": "Youtube", "id": vid, "url": url, "title": title or f"视频 {vid}",
            "live_status": live_status, "availability": availability, "timestamp": timestamp,
            "channel_id": UC, "channel": "测试频道"}


def ids(n: int, prefix: str = "v") -> list[str]:
    """``n`` distinct 11-character video ids (distinct for every ``prefix`` too) with '_' and '-' in changing
    places after the prefix."""
    out = []
    for i in range(n):
        s = list(f"{prefix[:1]}{i:05d}xyzAB"[:11])
        s[6 + i % 5] = "_" if i % 2 else "-"
        out.append("".join(s))
    return out


def odd_ids() -> list[str]:
    """Eleven video ids with '_' or '-' at each position 0 .. 10."""
    out = []
    for pos in range(11):
        s = list(f"q{pos:02d}uvwxyzAB")
        s[pos] = "_" if pos % 2 == 0 else "-"
        out.append("".join(s))
    assert len(set(out)) == 11
    return out


# ====================================================================== fake extractors
class Page(list):
    """One listing page (a list of entries); ``error`` raised instead of serving it, ``loop`` = the continuation of
    the page before repeats (yt-dlp's feed-looping end)."""

    def __init__(self, entries=(), error: Optional[BaseException] = None, loop: bool = False):
        super().__init__(entries)
        self.error, self.loop = error, loop


class Listed:
    """A channel tab / playlist: its pages (the first one comes with the page request of the tab itself)."""

    def __init__(self, pages, title: str = "测试频道 - Videos", webpage_url: str = "", meta: Optional[dict] = None):
        self.pages = [p if isinstance(p, Page) else Page(p) for p in pages]
        self.title, self.webpage_url = title, webpage_url
        self.meta = dict(meta or {})


def chunk(entries: list, size: int) -> list:
    return [entries[i:i + size] for i in range(0, len(entries), size)] or [[]]


class FakeYouTube:
    """Patches the two YouTube extractors (module docstring).  ``videos[id]``: an info dict (copied per call), an
    exception (raised by the extractor), or ``callable(ie, url) -> info``; ``warnings[id]``: texts the extractor
    reports for the video (``report_warning(text, video_id=id)``, as yt-dlp's JS-challenge warnings);
    ``listings[url]``: a :class:`Listed`, a list of ``(tab, Listed)`` for a channel without a tab, or an
    exception."""

    def __init__(self, monkeypatch):
        from yt_dlp.extractor.youtube import YoutubeIE, YoutubeTabIE

        self.videos: dict = {}
        self.warnings: dict[str, list] = {}
        self.listings: dict = {}
        self.calls: list[str] = []
        self.clock: Callable[[], float] = time.time
        self.stamps: list[tuple[float, str]] = []      # (clock time, video id) of every video extraction
        self.pages = 0
        self.page_log: list[tuple] = []
        self.listing_args: list = []        # youtube:raise_incomplete_data as each listing saw it
        fake = self
        monkeypatch.setattr(YoutubeIE, "_real_extract", lambda ie, url: fake._video(ie, url))
        monkeypatch.setattr(YoutubeTabIE, "_real_extract", lambda ie, url: fake._tab(ie, url))

    # -- videos
    @staticmethod
    def vid_of(url: str) -> str:
        u = urllib.parse.urlsplit(url)
        v = urllib.parse.parse_qs(u.query).get("v")
        return v[0] if v else u.path.rstrip("/").rsplit("/", 1)[-1]

    def _video(self, ie, url: str) -> dict:
        from yt_dlp.utils import ExtractorError

        vid = self.vid_of(url)
        self.calls.append(vid)
        self.stamps.append((self.clock(), vid))
        for w in self.warnings.get(vid, ()):
            ie.report_warning(w, video_id=vid, only_once=True)
        item = self.videos.get(vid)
        if item is None:
            raise ExtractorError("Video unavailable. This video is unavailable", expected=True, video_id=vid)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            item = item(ie, url)
        return copy.deepcopy(item)

    # -- listings
    @staticmethod
    def key(url: str) -> str:
        u = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(u.query)
        return u.path.rstrip("/") + (f"?list={q['list'][0]}" if q.get("list") else "")

    def _gen(self, ie, listed: Listed, name: str):
        for k, page in enumerate(listed.pages):
            if k:
                self.pages += 1                         # a continuation request
                self.page_log.append((name, k))
                if page.error is not None:
                    raise page.error
                if page.loop:
                    ie.write_debug("Detected YouTube feed looping - assuming end of feed.")
                    return
            yield from page

    def _playlist(self, ie, listed: Listed, url: str, name: str) -> dict:
        self.pages += 1                                 # the tab's own page
        self.page_log.append((name, 0))
        first = listed.pages[0] if listed.pages else Page()
        if first.error is not None:
            raise first.error
        meta = {"channel": "测试频道", "channel_id": UC, "uploader": "测试频道", "uploader_id": "@test",
                **listed.meta}
        res = ie.playlist_result(self._gen(ie, listed, name), meta.pop("id", UC), listed.title, **meta)
        res["webpage_url"] = listed.webpage_url or url
        res["extractor_key"], res["extractor"] = "YoutubeTab", "youtube:tab"
        return res

    def _tab(self, ie, url: str) -> dict:
        from yt_dlp.utils import ExtractorError

        self.listing_args.append(ie._configuration_arg("raise_incomplete_data", ie_key="youtube"))
        item = self.listings.get(self.key(url))
        if item is None:
            raise ExtractorError("This channel does not exist.", expected=True)
        if isinstance(item, BaseException):
            self.pages += 1
            raise item
        if callable(item):
            self.pages += 1
            return item(ie, url)
        if isinstance(item, list):                      # a channel without a tab: one playlist per tab
            base = url.rstrip("/")
            tabs = [self._playlist(ie, listed, f"{base}/{name}", name) for name, listed in item]
            # (the channel as its first tab's meta names it, the test channel by default)
            meta = {"channel": "测试频道", "channel_id": UC, "uploader": "测试频道",
                    **(item[0][1].meta if item else {})}
            meta.pop("id", None)
            res = ie.playlist_result(tabs, meta["channel_id"], meta["channel"], **meta)
            res["webpage_url"] = base + "/videos"
            return res
        return self._playlist(ie, item, url, "")


def http_error(status: int = 429, what: str = "API page"):
    """The ExtractorError yt-dlp raises for a refused page request (the cause carried in the text)."""
    from yt_dlp.utils import ExtractorError

    reason = {429: "Too Many Requests", 403: "Forbidden", 404: "Not Found"}.get(status, "Error")
    return ExtractorError(f"Unable to download {what}: HTTP Error {status}: {reason} "
                          f"(caused by <HTTPError {status}: {reason}>)", expected=True)


def incomplete_error():
    from yt_dlp.utils import ExtractorError

    return ExtractorError("Incomplete data received", expected=True)


# ====================================================================== one test's YouTube world
SOLVER_OK = {"runtime": "deno", "version": "2.9.8", "path": "deno.exe", "ejs": "0.8.0", "ok": True, "note": ""}


class FakeClock:
    """A wall clock for the engine (``youtube_engine._now``, also its pace record) that only the engine's waits move
    on (:meth:`World.fake_clock`)."""

    def __init__(self, t: float = 1_800_000_000.0):
        self.t = float(t)
        self.lock = threading.Lock()

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        with self.lock:
            self.t += max(0.0, float(s))


class Result:
    """The events of one worker run."""

    def __init__(self, text: str):
        from cozone.core.events import PREFIX, parse_line

        self.events = [parse_line(ln) for ln in text.splitlines() if ln.startswith(PREFIX)]

    def of(self, t: str) -> list[dict]:
        return [e for e in self.events if e.get("t") == t]

    def files(self, status: str = "") -> list[tuple]:
        return [(e["status"], e["path"], e.get("msg", "")) for e in self.of("file")
                if not status or e["status"] == status]

    @property
    def errors(self) -> list[dict]:
        return self.of("error")

    @property
    def done(self) -> dict:
        d = self.of("done")
        return d[-1] if d else {}

    def logs(self, level: str = "") -> list[str]:
        return [e.get("msg", "") for e in self.of("log") if not level or e.get("level") == level]

    def text(self) -> str:
        return "\n".join(self.logs())

    @property
    def total(self) -> int:
        t = self.of("total")
        return t[-1]["n"] if t else 0


class World:
    """A fake YouTube (both extractors), a fake googlevideo and runs of the real worker in this process: the solver
    checks pass (``SOLVER_OK``; the real solver chain is test_js_runtime's), waits are recorded in ``waits``."""

    CHANNEL = "https://www.youtube.com/@test"

    def __init__(self, monkeypatch, root: Path):
        from cozone.engines import base, js_runtime
        from cozone.engines import youtube_engine as YE

        self.mp, self.root = monkeypatch, Path(root)
        self.out = self.root / "dl"
        self.gv = GoogleVideo()
        self.fake = FakeYouTube(monkeypatch)
        self.waits: list[float] = []
        monkeypatch.setattr(js_runtime, "runtime_status", lambda: dict(SOLVER_OK))
        monkeypatch.setattr(YE.YouTubeEngine, "_solver_runs", lambda self: None)
        monkeypatch.setattr(YE, "_sleep", lambda s: self.waits.append(float(s)))
        monkeypatch.setattr(base, "DRY_RUN", False)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")

    def close(self) -> None:
        self.gv.close()

    def fake_clock(self, t0: float = 1_800_000_000.0) -> FakeClock:
        """The engine's clock becomes a :class:`FakeClock` that its waits (still recorded in ``waits``) move on;
        every video extraction is stamped with it (``fake.stamps``)."""
        from cozone.engines import youtube_engine as YE

        clock = FakeClock(t0)

        def sleep(s):
            self.waits.append(float(s))
            clock.sleep(s)

        self.mp.setattr(YE, "_now", clock)
        self.mp.setattr(YE, "_sleep", sleep)
        self.fake.clock = clock
        return clock

    # -- the fake site
    def video(self, vid: str, *, codecs=("avc1", "vp9"), heights=(1080, 720), audio=("mp4a", "opus"),
              portrait: bool = False, tok: str = "", available_at: Optional[int] = None, **info) -> dict:
        fm = ladder(self.gv, vid, heights=heights, codecs=codecs, audio=audio, portrait=portrait, tok=tok,
                    available_at=available_at)
        self.fake.videos[vid] = video_info(vid, fm, **info)
        return self.fake.videos[vid]

    def videos(self, vids, **kw) -> None:
        for i, vid in enumerate(vids):
            self.video(vid, **{"timestamp": 1717000000 - i * 86400, **kw})

    def channel(self, tabs: dict, url: str = CHANNEL, page: int = 30) -> None:
        """``tabs``: tab name -> video ids (newest first), or a ready :class:`Listed`; one listing per tab link, and
        the channel's own link listing them all (videos, streams, shorts - yt-dlp's order)."""
        base = FakeYouTube.key(url)
        listed = []
        for name in ("videos", "streams", "shorts"):
            if name not in tabs:
                continue
            item = tabs[name]
            if not isinstance(item, Listed):
                item = Listed(chunk([entry(v, shorts=name == "shorts") for v in item], page),
                              title=f"测试频道 - {name.title()}")
            item.webpage_url = item.webpage_url or f"{url.rstrip('/')}/{name}"
            self.fake.listings[f"{base}/{name}"] = item
            listed.append((name, item))
        self.fake.listings[base] = listed if len(listed) > 1 else listed[0][1]

    # -- runs
    def spec(self, url: str, **opts):
        from cozone.core.models import TaskOptions, TaskSpec
        from cozone.core.router import classify

        o = {"sleep": 0.0, "timeout": 10.0, "file_workers": 4, "chunks": 4, **opts}
        r = classify(url)
        return TaskSpec(url=url, platform="youtube", kind=r.kind.value, out_dir=str(self.out),
                        options=TaskOptions(**o), ffmpeg=ffmpeg_exe(), id=f"t{random.randrange(10 ** 9)}")

    def run(self, url_or_spec, **opts) -> Result:
        import io

        from cozone.core import worker
        from cozone.core.events import Emitter
        from cozone.engines import base

        spec = self.spec(url_or_spec, **opts) if isinstance(url_or_spec, str) else url_or_spec
        buf = io.StringIO()
        try:
            worker.run_worker(spec, Emitter(buf))
        finally:
            base.set_dry_run(False)
        return Result(buf.getvalue())

    def folder(self, name: str = "测试频道") -> Path:
        return self.out / "youtube" / name

    def engine(self, url: str, listing: bool = False, **opts):
        """A YouTubeEngine set up for ``url`` with its YtdlRunner, not run (close ``eng.yr`` afterwards)."""
        import io

        from cozone.core.events import Emitter
        from cozone.engines import youtube_engine as YE

        eng = YE.YouTubeEngine()
        eng._setup(self.spec(url, **opts), Emitter(io.StringIO()), listing)
        eng.yr = eng._runner(listing)
        return eng

    def itags(self, key_suffix: str = "") -> set:
        return {r[6] for r in self.gv.gets() if r[1].endswith(key_suffix)}


class _InProcess:
    """A worker "process" that ran the real ``run_worker`` in this process (``inprocess_workers``)."""

    returncode = 0
    pid = 0

    def __init__(self):
        self.lines: list[str] = []

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


def inprocess_workers(monkeypatch, scheduler_module) -> list:
    """Make the real Scheduler run its YouTube tasks through the real ``worker.run_worker`` in this process (a copy
    of the spec it feeds, as a real worker reads it), with this test's fakes; returns the list of specs run."""
    import io

    from cozone.core import worker
    from cozone.core.events import Emitter, parse_line
    from cozone.core.models import TaskSpec
    from cozone.engines import base

    ran: list = []

    def feed(proc, spec):
        copy_ = TaskSpec.from_json(spec.to_json())
        ran.append(copy_)
        buf = io.StringIO()
        try:
            worker.run_worker(copy_, Emitter(buf))
        finally:
            base.set_dry_run(False)
        proc.lines = buf.getvalue().splitlines()

    def events(proc):
        for ln in proc.lines:
            ev = parse_line(ln)
            if ev:
                yield ev

    S = scheduler_module
    monkeypatch.setattr(S, "spawn_worker", lambda job=None: _InProcess())
    monkeypatch.setattr(S, "feed_spec", feed)
    monkeypatch.setattr(S, "iter_events", events)
    monkeypatch.setattr(S, "_kill_tree", lambda proc: None)
    monkeypatch.setattr(S, "net_reachable", lambda target: True)
    return ran


def wait_until(cond: Callable[[], bool], timeout: float = 10.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def _child_main(argv: list[str]) -> None:
    """``python tests/yt_local.py child <config.json>``: one YouTube task through the real worker in this process,
    YoutubeIE faked with one muxed format (itag 18) of a blob on another process's fake googlevideo.  Config: port,
    blob, size, vid, out, chunks."""
    import json

    import pytest

    cfg = json.loads(Path(argv[0]).read_text("utf-8"))

    class Remote:
        port = int(cfg["port"])
        sizes = {cfg["blob"]: int(cfg["size"])}

        def size(self, key):
            return self.sizes[key]

        def url(self, key, itag, client="TVHTML5", **query):
            q = {"id": key, "itag": str(itag), "c": client, "n": "solved", **{k: str(v) for k, v in query.items()}}
            return f"http://127.0.0.1:{self.port}/videoplayback?" + urllib.parse.urlencode(q)

    mp = pytest.MonkeyPatch()
    from cozone.core import worker
    from cozone.core.events import Emitter
    from cozone.core.models import TaskOptions, TaskSpec
    from cozone.engines import js_runtime
    from cozone.engines import youtube_engine as YE

    fake = FakeYouTube(mp)
    f = fmt(Remote(), cfg["blob"], 18, vcodec="avc1.42001E", acodec="mp4a.40.2", width=640, height=360)
    fake.videos[cfg["vid"]] = video_info(cfg["vid"], [f])
    mp.setattr(js_runtime, "runtime_status", lambda: dict(SOLVER_OK))
    mp.setattr(YE.YouTubeEngine, "_solver_runs", lambda self: None)
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    spec = TaskSpec(url=WATCH.format(id=cfg["vid"]), platform="youtube", kind="single", out_dir=cfg["out"],
                    options=TaskOptions(sleep=0.0, timeout=10.0, chunks=int(cfg.get("chunks", 4))))
    worker.run_worker(spec, Emitter())
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "serve":
    _serve_main(sys.argv[2:])
elif __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "child":
    _child_main(sys.argv[2:])
