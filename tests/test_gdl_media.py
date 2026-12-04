"""gallery-dl resolves, MediaDownloader downloads (engines/gdl_runner.py, v0.6).

The recorded extractor messages of a public X tweet and a public TikTok video
(``tests/fixtures/<platform>/gdl_messages.json``, see ``tests/fixtures/x/record_gdl.py``) are
replayed through a fake gallery-dl extractor whose media URLs point at a local HTTP server, so the
whole path runs offline and for real: ``run_gallery_dl`` -> gallery-dl's ``pathfmt`` naming ->
``MediaDownloader.fetch`` (Referer / User-Agent / cookies of the extractor session) -> caption .txt;
plus the ``_fallback`` URL rotation, the 403 -> gallery-dl-own-downloader fallback, ``ytdl:`` URLs
staying with gallery-dl, the speed limit reaching the native downloader and the per-post streak.
v0.12: gallery-dl's own downloader only logs a network that is down (a failed name lookup): that file is a local
failure and the task stops with NetworkDownError -- also in the deferred 403 fallback; another thread's line is not
that file's.  The same for a download drive that vanished (LocalError ``root``: the task waits for the drive).
v0.13: a listing cut by a 429 after some files also cools the platform (``rate_limited`` with ``cut``).
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from cozone.core import worker
from cozone.core.errors import LocalError, NetworkDownError, is_network_down
from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base, common
from cozone.engines import gdl_runner as GDL
from cozone.engines import tiktok_engine as TTE
from cozone.engines import x_engine as XE

FIX = Path(__file__).resolve().parent / "fixtures"
GDL_HEADER = "X-OG-GDL"           # the fake extractor session sends it -> marks gallery-dl's own downloader


# ---------------------------------------------------------------- fixtures: recorded messages
def _restore(obj):
    if isinstance(obj, dict):
        if set(obj) == {"__datetime__"}:
            return datetime.fromisoformat(obj["__datetime__"])
        return {k: _restore(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_restore(v) for v in obj]
    return obj


def load_msgs(platform: str) -> list[dict]:
    d = json.loads((FIX / platform / "gdl_messages.json").read_text("utf-8"))["data"]
    return _restore(d)


def media_msgs(platform: str) -> list[dict]:
    return [m for m in load_msgs(platform) if m["type"] == "Url"]


# ---------------------------------------------------------------- local CDN
class _Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests: list[tuple[str, dict]] = []      # (path, headers)

    def add(self, path, headers):
        with self.lock:
            self.requests.append((path, dict(headers)))

    def for_path(self, name):
        with self.lock:
            return [h for p, h in self.requests if p.endswith(name)]


class LocalCDN:
    """``/media/<name>`` serves ``files[name]`` (Range aware); ``/auth/<name>`` only with the
    GDL_HEADER (403 otherwise); ``/gone/<name>`` is always 404; ``/slow/<name>`` ~ a fixed delay."""

    def __init__(self, files: dict[str, bytes]):
        self.files = files
        self.stats = _Stats()
        cdn = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                kind, _, name = self.path.strip("/").partition("/")
                name = name.split("?")[0]
                cdn.stats.add(self.path, self.headers)
                data = cdn.files.get(name)
                if data is None or kind == "gone" or (kind == "auth" and not self.headers.get(GDL_HEADER)):
                    code = 403 if kind == "auth" and data is not None else 404
                    self.send_response(code)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                start, end = 0, len(data) - 1
                rng = self.headers.get("Range")
                if rng:
                    a, _, b = rng.split("=", 1)[1].partition("-")
                    start = int(a)
                    if b:
                        end = min(int(b), len(data) - 1)
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                else:
                    self.send_response(200)
                body = data[start:end + 1]
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()
                self.wfile.write(body)

        class Quiet(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass                    # a client closing after the headers (size cap, slow node) is expected

        self.srv = Quiet(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]

    def url(self, kind: str, name: str) -> str:
        return f"http://127.0.0.1:{self.port}/{kind}/{name}"

    def close(self):
        self.srv.shutdown()


@pytest.fixture
def cdn():
    c = LocalCDN({"a.jpg": b"J" * 5000, "b.jpg": b"K" * 3000, "v.mp4": b"V" * 70000, "m.mp3": b"M" * 2000})
    yield c
    c.close()


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(base, "DRY_RUN", False)


# ---------------------------------------------------------------- fake extractor
def install_fake_extractor(monkeypatch, messages: list[tuple], root: str, url_prefix: str, session_header=True):
    """``extractor.find(url)`` -> an extractor yielding ``messages`` for any url starting with
    ``url_prefix``.  ``messages`` = [("dir", kwdict) | ("url", url, kwdict) | ("queue", url, kwdict) | ("call", fn)]
    (``fn()`` runs when the listing gets that far, e.g. the request for its next page)."""
    from gallery_dl import extractor
    from gallery_dl.extractor import common as gcommon
    from gallery_dl.extractor.common import Message

    class FakeExtractor(gcommon.Extractor):
        category = "fake"
        subcategory = "posts"
        directory_fmt = ("{category}",)
        filename_fmt = "{filename}.{extension}"
        archive_fmt = "{filename}"
        pattern = re.escape(url_prefix) + ".*"

        def _init(self):
            if session_header:
                self.session.headers[GDL_HEADER] = "1"      # gallery-dl's own downloader uses this session
            self.session.cookies.set("og_fake", "cookie-value", domain="127.0.0.1")

        def items(self):
            for m in messages:
                if m[0] == "dir":
                    yield Message.Directory, "", dict(m[1])
                elif m[0] == "url":
                    yield Message.Url, m[1], dict(m[2])
                elif m[0] == "call":
                    m[1]()
                else:
                    yield Message.Queue, m[1], dict(m[2])

    FakeExtractor.root = root
    orig_find = extractor.find

    def find(url):
        if url.startswith(url_prefix):
            return FakeExtractor(re.match(FakeExtractor.pattern, url))
        return orig_find(url)

    monkeypatch.setattr(extractor, "find", find)
    return FakeExtractor


def spec_for(platform: str, url: str, out: Path, kind="single", **opts) -> TaskSpec:
    o = dict(sleep=0, timeout=5, captions=True, file_workers=2, chunks=1)
    o.update(opts)
    return TaskSpec(url=url, platform=platform, kind=kind, out_dir=str(out), options=TaskOptions(**o))


class Recorder:
    """stdout stand-in for Emitter: keeps every event dict."""

    def __init__(self):
        self.events: list[dict] = []

    def write(self, s):
        for line in s.splitlines():
            from cozone.core.events import parse_line
            self.events.append(parse_line(line))

    def flush(self):
        pass

    def files(self, status=None):
        return [e for e in self.events if e.get("t") == "file" and (status is None or e["status"] == status)]

    def text(self):
        return "\n".join(e.get("msg", "") for e in self.events if e.get("t") == "log")


def make_em():
    rec = Recorder()
    return Emitter(rec), rec


def x_messages(cdn, kind="media", name="a.jpg", fallback=None):
    """The recorded tweet with its media URL pointed at the local CDN."""
    msgs = load_msgs("x")
    out = []
    for m in msgs:
        kw = dict(m["kwdict"])
        if m["type"] == "Directory":
            out.append(("dir", kw))
        elif m["type"] == "Url":
            if fallback is not None:
                kw["_fallback"] = fallback
            out.append(("url", cdn.url(kind, name), kw))
    return out


# ====================================================================== X
def test_x_tweet_is_downloaded_by_media_downloader_with_gdl_headers(cdn, og_tmp, monkeypatch):
    install_fake_extractor(monkeypatch, x_messages(cdn), "https://x.com", "https://x.com/i/status/")
    em, rec = make_em()
    spec = spec_for("x", "https://x.com/NASA/status/2116256206922616862", og_tmp)
    status = GDL.run_gallery_dl(spec, em, "https://x.com/i/status/2116256206922616862",
                                extractor_opts=XE.XEngine._gdl_opts(), directory=["x", "{author[name]}"],
                                filename=XE.GDL_FILENAME, caption=XE.GDL_CAPTION, post_key_fields=("tweet_id", "id"))
    assert status == 0 and em.ok == 1 and em.fail == 0
    kw = media_msgs("x")[0]["kwdict"]
    day = common.day_str(kw["date"])                     # 19:49 UTC -> next day in Shanghai
    assert day == "20261031"
    folder = og_tmp / "x" / "NASA"
    path = folder / f"{day}_{kw['tweet_id']}_1.jpg"
    assert path.read_bytes() == cdn.files["a.jpg"], "MediaDownloader must have written the exact bytes"
    assert rec.files("ok")[0]["path"] == str(path) and "dry_run" not in rec.files("ok")[0]
    assert not list(folder.glob("*.part*")), "no .part / .part.json left behind"
    # the request came from MediaDownloader (no extractor-session marker) with gallery-dl's headers
    reqs = cdn.stats.for_path("a.jpg")
    assert reqs and all(GDL_HEADER not in h for h in reqs)
    assert reqs[0]["Referer"] == "https://x.com/" and "Firefox" in reqs[0]["User-Agent"]
    assert "og_fake=cookie-value" in reqs[0].get("Cookie", ""), "extractor cookies reach the CDN request"
    # one caption per tweet, written next to the media
    txt = (folder / f"{day}_{kw['tweet_id']}.txt").read_text("utf-8")
    assert "作者: NASA (@NASA)" in txt and f"链接: https://x.com/NASA/status/{kw['tweet_id']}" in txt
    assert kw["content"].splitlines()[0][:40] in txt and "发布时间: 2026-10-31" in txt
    assert len(list(folder.iterdir())) == 2


def test_x_engine_single_tweet_via_gallery_dl_path(cdn, og_tmp, monkeypatch):
    """XEngine with cookies tries gallery-dl first: the native download path produces the same
    file name the syndication path would, so re-runs skip across sources."""
    install_fake_extractor(monkeypatch, x_messages(cdn), "https://x.com", "https://x.com/i/status/")
    em, rec = make_em()
    spec = spec_for("x", "https://x.com/NASA/status/2116256206922616862", og_tmp, captions=False)
    spec.cookies = {"file": str(og_tmp / "nonexistent-cookies.txt")}
    XE.XEngine().run(spec, em)
    assert em.ok == 1 and "来源: gallery-dl GraphQL" in rec.text()
    assert (og_tmp / "x" / "NASA" / "20261031_2116256206922616862_1.jpg").exists()
    # second run: skipped as existing, nothing fetched
    n = len(cdn.stats.requests)
    em2, rec2 = make_em()
    XE.XEngine().run(spec, em2)
    assert em2.skip == 1 and em2.ok == 0 and len(cdn.stats.requests) == n


def test_fallback_urls_rotate_inside_media_downloader(cdn, og_tmp, monkeypatch):
    """gallery-dl's ``_fallback`` (smaller image sizes) are handed to MediaDownloader as
    alternatives: a 404 on the first URL moves on to the next one."""
    install_fake_extractor(monkeypatch, x_messages(cdn, kind="gone", fallback=[cdn.url("media", "b.jpg")]),
                           "https://x.com", "https://x.com/i/status/")
    em, rec = make_em()
    spec = spec_for("x", "u", og_tmp, captions=False)
    GDL.run_gallery_dl(spec, em, "https://x.com/i/status/1", directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME)
    assert em.ok == 1 and em.fail == 0
    path = og_tmp / "x" / "NASA" / "20261031_2116256206922616862_1.jpg"
    assert path.read_bytes() == cdn.files["b.jpg"]


def test_403_for_media_downloader_falls_back_to_gallery_dl_downloader(cdn, og_tmp, monkeypatch):
    """The CDN refuses the native request (403) but accepts gallery-dl's own (extractor session
    headers): the file is fetched by gallery-dl afterwards and counted once."""
    install_fake_extractor(monkeypatch, x_messages(cdn, kind="auth"), "https://x.com", "https://x.com/i/status/")
    em, rec = make_em()
    spec = spec_for("x", "u", og_tmp)
    status = GDL.run_gallery_dl(spec, em, "https://x.com/i/status/1", directory=["x", "{author[name]}"],
                                filename=XE.GDL_FILENAME, caption=XE.GDL_CAPTION)
    assert status == 0 and em.ok == 1 and em.fail == 0 and em.skip == 0
    folder = og_tmp / "x" / "NASA"
    assert (folder / "20261031_2116256206922616862_1.jpg").read_bytes() == cdn.files["a.jpg"]
    reqs = cdn.stats.for_path("a.jpg")
    assert any(GDL_HEADER not in h for h in reqs), "MediaDownloader tried first"
    assert any(GDL_HEADER in h for h in reqs), "then gallery-dl's own downloader"
    assert "改用 gallery-dl" in rec.text()
    totals = [e["n"] for e in rec.events if e.get("t") == "total"]
    assert totals[-1] == 1, "the fallback must not count the file twice"
    assert (folder / "20261031_2116256206922616862.txt").exists()


def test_403_everywhere_is_one_failure(cdn, og_tmp, monkeypatch):
    install_fake_extractor(monkeypatch, x_messages(cdn, kind="auth"), "https://x.com", "https://x.com/i/status/",
                           session_header=False)
    em, rec = make_em()
    status = GDL.run_gallery_dl(spec_for("x", "u", og_tmp, captions=False), em, "https://x.com/i/status/1",
                                directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME)
    assert em.fail == 1 and em.ok == 0 and status & 4
    assert not list((og_tmp / "x" / "NASA").glob("*.jpg"))


def test_ytdl_urls_and_files_without_extension_stay_with_gallery_dl(cdn, og_tmp, monkeypatch):
    kw = dict(media_msgs("x")[0]["kwdict"])
    kw_noext = dict(kw, extension="", filename="noext")
    msgs = [("dir", dict(load_msgs("x")[0]["kwdict"])),
            ("url", "ytdl:https://x.com/i/status/1", dict(kw, extension="mp4", num=1)),
            ("url", cdn.url("media", "b.jpg"), kw_noext)]
    install_fake_extractor(monkeypatch, msgs, "https://x.com", "https://x.com/i/status/")
    seen = []
    from gallery_dl import job

    def fake_download(self, url):
        seen.append(url)
        return False                                    # pretend the gallery-dl download failed
    monkeypatch.setattr(job.DownloadJob, "download", fake_download)
    em, rec = make_em()
    GDL.run_gallery_dl(spec_for("x", "u", og_tmp, captions=False), em, "https://x.com/i/status/1",
                       directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME)
    assert seen == ["ytdl:https://x.com/i/status/1", cdn.url("media", "b.jpg")]
    assert em.fail == 2 and em.ok == 0
    assert not cdn.stats.for_path("b.jpg"), "a file without extension is not fetched natively"


def test_speed_limit_reaches_media_downloader(cdn, og_tmp, monkeypatch):
    install_fake_extractor(monkeypatch, x_messages(cdn, name="v.mp4"), "https://x.com", "https://x.com/i/status/")
    created = []
    orig = GDL.MediaDownloader

    class Spy(orig):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            created.append(self)
    monkeypatch.setattr(GDL, "MediaDownloader", Spy)
    em, rec = make_em()
    t0 = time.monotonic()
    GDL.run_gallery_dl(spec_for("x", "u", og_tmp, captions=False, speed_limit_kb=50), em, "https://x.com/i/status/1",
                       directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME)
    el = time.monotonic() - t0
    assert em.ok == 1 and created and created[0].limiter.active and created[0].limiter.rate == 50 * 1024
    assert el >= 0.6, f"70 KB at 50 KB/s should take > 0.6 s, took {el:.2f}"


def test_per_post_streak_through_native_path(cdn, og_tmp, monkeypatch):
    """Two 2-file posts already on disk + a third new one with stop_on_existing=2: the extractor
    stops before the third post queues anything (same per-post unit as before)."""
    base_kw = dict(media_msgs("x")[0]["kwdict"])
    folder = og_tmp / "x" / "NASA"
    folder.mkdir(parents=True)
    msgs = [("dir", dict(load_msgs("x")[0]["kwdict"]))]
    for tid in (300, 200, 100):
        for n in (1, 2):
            kw = dict(base_kw, tweet_id=tid, num=n, count=2)
            msgs.append(("url", cdn.url("media", "a.jpg"), kw))
            if tid != 100:
                (folder / f"20261031_{tid}_{n}.jpg").write_bytes(b"x")
    install_fake_extractor(monkeypatch, msgs, "https://x.com", "https://x.com/NASA/tweets")
    em, rec = make_em()
    GDL.run_gallery_dl(spec_for("x", "u", og_tmp, captions=False, stop_on_existing=2), em, "https://x.com/NASA/tweets",
                       directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME, post_key_fields=("tweet_id", "id"))
    assert em.skip == 4 and em.ok == 0 and em.fail == 0
    assert "增量更新：连续 2 个作品" in rec.text()
    assert not cdn.stats.requests, "nothing was fetched"


def test_gallery_dl_own_download_failure_is_not_hidden_by_a_parallel_native_download(cdn, og_tmp, monkeypatch):
    """gallery-dl's own downloader (a ``ytdl:`` video) fails while the native pool finishes an earlier post's image:
    the failure is still counted (decided from what gallery-dl reported for that very file, not from the counters
    the pool shares) and the folder gets a ``failed`` marker instead of losing the one it had."""
    from gallery_dl import job

    base_kw = dict(media_msgs("x")[0]["kwdict"])
    msgs = [("dir", dict(load_msgs("x")[0]["kwdict"])),
            ("url", cdn.url("media", "a.jpg"), dict(base_kw, tweet_id=300, num=1, count=1, extension="jpg")),
            ("url", "ytdl:https://x.com/i/status/200", dict(base_kw, tweet_id=200, num=1, count=1, extension="mp4",
                                                            filename="video200"))]
    install_fake_extractor(monkeypatch, msgs, "https://x.com", "https://x.com/NASA/media")
    em, rec = make_em()
    orig = job.DownloadJob.download

    def download(self, url):
        if str(url).startswith("ytdl:"):
            t0 = time.time()
            while em.ok < 1 and time.time() - t0 < 10:     # post 300's image is saved meanwhile
                time.sleep(0.02)
            return False                                   # ... and the video fails
        return orig(self, url)
    monkeypatch.setattr(job.DownloadJob, "download", download)
    folder = og_tmp / "x" / "NASA"
    common.IncompleteMarker(folder).set("transient: 上次列表中断")
    GDL.run_gallery_dl(spec_for("x", "u", og_tmp, captions=False, stop_on_existing=10), em,
                       "https://x.com/NASA/media", directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME,
                       post_key_fields=("tweet_id", "id"), incremental_folder=folder)
    assert em.ok == 1 and em.fail == 1, [(e["status"], e["path"]) for e in rec.files()]
    st = common.IncompleteMarker(folder).read()
    assert st["kind"] == common.FAILED and st["failed"] == ["video200"]


# ====================================================================== v0.13: a listing cut by a rate limit
def _cut_listing(cdn, monkeypatch, refuse_after: int = 1):
    """@NASA's timeline: ``refuse_after`` posts, then the next page is refused with a 429."""
    from gallery_dl import exception

    def refuse():
        raise exception.HttpError("429 Too Many Requests")

    kw = dict(media_msgs("x")[0]["kwdict"])
    msgs = []
    for i in range(refuse_after):
        tid = 300 - i
        msgs += [("dir", dict(load_msgs("x")[0]["kwdict"], tweet_id=tid)),
                 ("url", cdn.url("media", "a.jpg"), dict(kw, tweet_id=tid, num=1, count=1, extension="jpg"))]
    msgs.append(("call", refuse))
    install_fake_extractor(monkeypatch, msgs, "https://x.com", "https://x.com/NASA/tweets")


def _timeline(og_tmp, em, folder):
    return GDL.run_gallery_dl(spec_for("x", "u", og_tmp, captions=False, stop_on_existing=3), em,
                              "https://x.com/NASA/tweets", directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME,
                              post_key_fields=("tweet_id", "id"), incremental_folder=folder)


def test_a_listing_cut_by_a_rate_limit_cools_the_platform(cdn, og_tmp, monkeypatch):
    """The 429 after a saved file: the folder is marked interrupted as before, and the scheduler hears at once that
    the platform cut the listing (``rate_limited`` + ``cut``: it cools X / TikTok down like a rate-limit wait)."""
    _cut_listing(cdn, monkeypatch)
    folder = og_tmp / "x" / "NASA"
    em, rec = make_em()
    status = _timeline(og_tmp, em, folder)
    assert status & 4 and em.ok == 1
    cuts = [e for e in rec.events if e.get("t") == "rate_limited"]
    assert cuts == [{"t": "rate_limited", "wait": 120.0, "msg": "@NASA被限流截断", "cut": True}]
    st = common.IncompleteMarker(folder).read()
    assert st["kind"] == common.INTERRUPTED and st["reason"].startswith("gallery-dl: 429")
    assert "列表获取中断（请求过于频繁）" in rec.text() and em.incomplete
    # an emitter without rate_cut (test doubles, older code): the same marker, nothing else
    (folder / common.INCOMPLETE_FILE).unlink()
    for p in folder.glob("*.jpg"):
        p.unlink()

    class OldEm(Emitter):
        rate_cut = None

    rec2 = Recorder()
    em2 = OldEm(rec2)
    _timeline(og_tmp, em2, folder)
    assert not [e for e in rec2.events if e.get("t") == "rate_limited"]
    assert common.IncompleteMarker(folder).read()["kind"] == common.INTERRUPTED


def test_a_rate_limit_before_any_file_is_the_schedulers(cdn, og_tmp, monkeypatch):
    """Nothing saved: RateLimitedError as before (the scheduler cools the platform through the failed task); no
    ``cut`` event, no marker."""
    _cut_listing(cdn, monkeypatch, refuse_after=0)
    folder = og_tmp / "x" / "NASA"
    em, rec = make_em()
    with pytest.raises(common.RateLimitedError):
        _timeline(og_tmp, em, folder)
    assert not [e for e in rec.events if e.get("t") == "rate_limited"]
    assert not (folder / common.INCOMPLETE_FILE).exists()


# ====================================================================== v0.12: network down in gallery-dl's downloader
DEAD_HOST = "media.og-dead.example"
DNS_LINE = "NameResolutionError: Failed to resolve 'pbs.twimg.com' ([Errno 11001] getaddrinfo failed) (1/1)"


@pytest.fixture
def dead_host(monkeypatch):
    """Name lookups of DEAD_HOST fail the way an offline machine's do (nothing else changes); the list holds them."""
    import socket

    real = socket.getaddrinfo
    looked: list = []

    def fake(host, *a, **k):
        if host == DEAD_HOST:
            looked.append(host)
            raise socket.gaierror(11001, "getaddrinfo failed")
        return real(host, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    monkeypatch.setenv("NO_PROXY", "*")         # (no proxy from the environment or the registry for that name)
    return looked


def test_gallery_dl_own_downloader_with_the_network_down_stops_the_task(cdn, og_tmp, monkeypatch, dead_host):
    """gallery-dl's own downloader (native downloads off, as after a gdl_compat mismatch) only logs a failed name
    lookup as warnings and gives up on the file: that file is a local failure (never a failed file of the listing) and
    the task stops with NetworkDownError, as with the native downloader -- the next post is never asked for."""
    kw = dict(media_msgs("x")[0]["kwdict"])
    more: list = []
    msgs = [("dir", dict(load_msgs("x")[0]["kwdict"])),
            ("url", f"http://{DEAD_HOST}/a.jpg", dict(kw, tweet_id=300, num=1, count=1, extension="jpg")),
            ("call", lambda: more.append("next page")),
            ("url", cdn.url("media", "b.jpg"), dict(kw, tweet_id=200, num=1, count=1, extension="jpg"))]
    install_fake_extractor(monkeypatch, msgs, "https://x.com", "https://x.com/NASA/media")
    em, rec = make_em()
    with pytest.raises(NetworkDownError) as ei:
        GDL.run_gallery_dl(spec_for("x", "u", og_tmp, captions=False), em, "https://x.com/NASA/media",
                           extractor_opts={"fake": {"retries": 0}}, directory=["x", "{author[name]}"],
                           filename=XE.GDL_FILENAME, native_download=False)
    assert is_network_down(str(ei.value)) and str(ei.value).startswith("网络不可用：") and dead_host
    assert "地区限制" not in str(ei.value) and "风控" not in str(ei.value)
    fails = rec.files("fail")
    assert len(fails) == 1 and fails[0].get("local") and fails[0]["path"].endswith("_300_1.jpg"), fails
    assert em.failed == [] and isinstance(em.local_error, NetworkDownError) and em.ok == 0
    assert str(og_tmp / "x" / "NASA") in em.local_folders
    assert more == [] and not cdn.stats.for_path("b.jpg"), "the listing stopped at once: nothing more is asked for"
    ev = worker.refined_event(worker.error_event_for(ei.value), ei.value)
    assert (ev["kind"], ev["local"]) == ("local", "net")


@pytest.mark.parametrize("where", ["this file", "another thread"])
def test_the_deferred_fallback_with_the_network_down(cdn, og_tmp, monkeypatch, where):
    """The native downloader got a 403, gallery-dl's own one tries the file afterwards and only logs that the name
    does not resolve: the task stops for this machine.  The same line logged by another thread at that moment (the
    native pool) is not this file's: an ordinary failed file, as before."""
    import logging

    from gallery_dl import job

    install_fake_extractor(monkeypatch, x_messages(cdn, kind="auth"), "https://x.com", "https://x.com/i/status/",
                           session_header=False)

    def download(self, url):
        log = logging.getLogger("downloader.http")
        if where == "this file":
            log.warning(DNS_LINE)
        else:
            t = threading.Thread(target=log.warning, args=(DNS_LINE,))
            t.start()
            t.join()
        return False

    monkeypatch.setattr(job.DownloadJob, "download", download)
    em, rec = make_em()

    def run():
        return GDL.run_gallery_dl(spec_for("x", "u", og_tmp, captions=False), em, "https://x.com/i/status/1",
                                  directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME)

    if where == "this file":
        with pytest.raises(NetworkDownError):
            run()
        fails = rec.files("fail")
        assert len(fails) == 1 and fails[0].get("local") and em.failed == []
    else:
        status = run()
        fails = rec.files("fail")
        assert status & 4 and len(fails) == 1 and not fails[0].get("local") and fails[0]["msg"] == "下载失败"
        assert em.failed and em.local_error is None


@pytest.mark.parametrize("how", ["logged", "raised"])
def test_gallery_dl_own_downloader_on_a_vanished_drive_waits_for_the_drive(cdn, og_tmp, monkeypatch, how):
    """(integration, test_v012_e2e_local L3b) The download drive vanished while gallery-dl's own downloader handled a
    file (native downloads off, as after a gdl_compat mismatch): its write error -- only logged, or raised past it (the
    final rename) -- makes the file a local failure and stops the task with a LocalError ``root`` (it waits for the
    drive), never a failed file of the listing.  With the drive there the same failure stays 「下载失败」."""
    from gallery_dl import job

    kw = dict(media_msgs("x")[0]["kwdict"])
    more: list = []
    msgs = [("dir", dict(load_msgs("x")[0]["kwdict"])),
            ("url", cdn.url("media", "a.jpg"), dict(kw, tweet_id=300, num=1, count=1, extension="jpg")),
            ("call", lambda: more.append("next page")),
            ("url", cdn.url("media", "b.jpg"), dict(kw, tweet_id=200, num=1, count=1, extension="jpg"))]
    install_fake_extractor(monkeypatch, msgs, "https://x.com", "https://x.com/NASA/media")
    gone = {"v": True}
    monkeypatch.setattr(base, "root_available", lambda d: not gone["v"])
    err = FileNotFoundError(3, "系统找不到指定的路径。")

    def download(self, url):
        if how == "raised":
            raise err
        self.log.warning("%s: %s", type(err).__name__, err)       # (what gallery-dl's own download() does)
        return False

    monkeypatch.setattr(job.DownloadJob, "download", download)

    def run(em):
        return GDL.run_gallery_dl(spec_for("x", "u", og_tmp, captions=False), em, "https://x.com/NASA/media",
                                  directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME, native_download=False)

    em, rec = make_em()
    with pytest.raises(LocalError) as ei:
        run(em)
    assert ei.value.local == "root" and str(ei.value).startswith("下载目录不可用：")
    assert "系统找不到指定的路径" in str(ei.value)
    fails = rec.files("fail")
    assert len(fails) == 1 and fails[0].get("local") and em.failed == [] and em.ok == 0, fails
    assert more == [] and not cdn.stats.for_path("b.jpg"), "the listing stopped at once"
    ev = worker.refined_event(worker.error_event_for(ei.value), ei.value)
    assert (ev["kind"], ev["local"]) == ("local", "root")
    if how == "logged":
        gone["v"] = False                                         # the drive is there: an ordinary failed file
        em, rec = make_em()
        status = run(em)
        fails = rec.files("fail")
        assert status & 4 and len(fails) == 2 and not any(f.get("local") for f in fails) and em.local_error is None
        assert all(f["msg"] == "下载失败" for f in fails) and len(em.failed) == 2


# ====================================================================== TikTok
def tiktok_messages(cdn):
    out = []
    for m in load_msgs("tiktok"):
        kw = dict(m["kwdict"])
        if m["type"] == "Directory":
            out.append(("dir", kw))
        elif m["type"] == "Url":
            out.append(("url", cdn.url("media", "v.mp4"), kw))
    return out


def test_tiktok_engine_video_via_native_download(cdn, og_tmp, monkeypatch):
    install_fake_extractor(monkeypatch, tiktok_messages(cdn), "https://www.tiktok.com", "https://www.tiktok.com/@nasa/video/")
    em, rec = make_em()
    spec = spec_for("tiktok", "https://www.tiktok.com/@nasa/video/7702504724049743117", og_tmp)
    TTE.TikTokEngine().run(spec, em)
    assert em.ok == 1 and em.fail == 0
    kw = media_msgs("tiktok")[0]["kwdict"]
    day = common.day_str(kw["date"])
    folder = og_tmp / "tiktok" / "nasa"
    files = sorted(p.name for p in folder.iterdir())
    media = [f for f in files if f.endswith(".mp4")]
    assert len(media) == 1 and media[0].startswith(f"{day}_{kw['id']}_") and day == "20261031"
    assert (folder / media[0]).read_bytes() == cdn.files["v.mp4"]
    txt = [f for f in files if f.endswith(".txt")]
    assert len(txt) == 1 and txt[0].startswith(f"{day}_{kw['id']}_")
    body = (folder / txt[0]).read_text("utf-8")
    assert "作者: NASA (@nasa)" in body and f"链接: https://www.tiktok.com/@nasa/video/{kw['id']}" in body
    assert "音乐: original sound - NASA" in body and kw["desc"][:30] in body
    reqs = cdn.stats.for_path("v.mp4")
    assert reqs and reqs[0]["Referer"] == "https://www.tiktok.com/" and GDL_HEADER not in reqs[0]
    assert rec.files("ok")[0]["path"] == str(folder / media[0])


def test_tiktok_photo_post_files_count_as_one_post(cdn, og_tmp, monkeypatch):
    """A photo post = N images + 1 audio: the streak counts one post, all files land via
    MediaDownloader, and the second run skips everything without a request."""
    post = dict(media_msgs("tiktok")[0]["kwdict"])
    post.update(type="image", extension="jpg", video=None)
    msgs = [("dir", dict(load_msgs("tiktok")[0]["kwdict"]))]
    for n in (1, 2, 3):
        msgs.append(("url", cdn.url("media", "a.jpg"), dict(post, num=n, count=4)))
    msgs.append(("url", cdn.url("media", "m.mp3"), dict(post, type="audio", extension="mp3", num=4, count=4)))
    install_fake_extractor(monkeypatch, msgs, "https://www.tiktok.com", "https://www.tiktok.com/@nasa")
    em, rec = make_em()
    spec = spec_for("tiktok", "https://www.tiktok.com/@nasa", og_tmp, kind="profile", captions=False, stop_on_existing=1)
    TTE.TikTokEngine().run(spec, em)
    assert em.ok == 4 and em.fail == 0
    folder = og_tmp / "tiktok" / "nasa"
    names = sorted(p.name for p in folder.iterdir())
    assert [n[-4:] for n in names] == [".jpg", ".jpg", ".jpg", ".mp3"]
    assert all(re.match(r"20261031_7702504724049743117_0[1-4]_", n) for n in names), names
    n_req = len(cdn.stats.requests)
    em2, rec2 = make_em()
    TTE.TikTokEngine().run(spec, em2)
    assert em2.skip == 4 and em2.ok == 0 and len(cdn.stats.requests) == n_req
    assert not (folder / common.INCOMPLETE_FILE).exists()


def test_native_download_can_be_disabled(cdn, og_tmp, monkeypatch):
    install_fake_extractor(monkeypatch, x_messages(cdn), "https://x.com", "https://x.com/i/status/")
    em, rec = make_em()
    GDL.run_gallery_dl(spec_for("x", "u", og_tmp, captions=False), em, "https://x.com/i/status/1",
                       directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME, native_download=False)
    assert em.ok == 1
    reqs = cdn.stats.for_path("a.jpg")
    assert reqs and all(GDL_HEADER in h for h in reqs), "gallery-dl's own downloader did the work"


def test_http_status_helper():
    import requests

    r = requests.Response()
    r.status_code = 403
    e = requests.HTTPError("403", response=r)
    assert GDL.http_status(e) == 403
    wrapped = OSError("x")
    wrapped.__cause__ = e
    assert GDL.http_status(wrapped) == 403
    assert GDL.http_status(OSError("plain")) is None
    assert GDL.http_status(RuntimeError()) is None


# ====================================================================== v0.8 size cap (max_file_mb)
BIG = b"V" * (1024 * 1024 + 300 * 1024)          # 1.3 MB: over a 1 MB cap


@pytest.fixture
def big_cdn():
    c = LocalCDN({"v.mp4": BIG, "a.jpg": BIG})
    yield c
    c.close()


def _no_partials(folder: Path) -> bool:
    return not folder.exists() or not [p for p in folder.rglob("*") if ".part" in p.name]


def test_tiktok_size_cap_through_native_path(big_cdn, og_tmp, monkeypatch):
    install_fake_extractor(monkeypatch, tiktok_messages(big_cdn), "https://www.tiktok.com", "https://www.tiktok.com/@nasa/video/")
    em, rec = make_em()
    spec = spec_for("tiktok", "https://www.tiktok.com/@nasa/video/7702504724049743117", og_tmp, max_file_mb=1)
    TTE.TikTokEngine().run(spec, em)                        # a capped file is a skip: no "nothing downloaded" error
    skips = rec.files("skip")
    assert len(skips) == 1 and skips[0]["msg"] == "超过大小上限 1 MB" and em.fail == 0 and em.ok == 0
    folder = og_tmp / "tiktok" / "nasa"
    assert not [p for p in folder.glob("*.mp4")] and _no_partials(folder)
    assert len(big_cdn.stats.for_path("v.mp4")) == 1, "only the headers of one response were read"


def test_tiktok_size_cap_dry_run_same_decision(big_cdn, og_tmp, monkeypatch):
    """Dry-run probes the size (the local CDN has no HEAD: Range 0-0 GET) and reports the same skip."""
    install_fake_extractor(monkeypatch, tiktok_messages(big_cdn), "https://www.tiktok.com", "https://www.tiktok.com/@nasa/video/")
    em, rec = make_em()
    spec = spec_for("tiktok", "https://www.tiktok.com/@nasa/video/7702504724049743117", og_tmp / "dry",
                    max_file_mb=1, dry_run=True)
    TTE.TikTokEngine().run(spec, em)
    assert [(f["status"], f["msg"]) for f in rec.files()] == [("skip", "超过大小上限 1 MB")]
    assert not (og_tmp / "dry").exists()
    # a bigger cap: planned as usual
    em, rec = make_em()
    spec = spec_for("tiktok", "https://www.tiktok.com/@nasa/video/7702504724049743117", og_tmp / "dry2",
                    max_file_mb=2, dry_run=True)
    TTE.TikTokEngine().run(spec, em)
    assert [(f["status"], f.get("dry_run")) for f in rec.files()] == [("ok", True)]


def test_size_cap_in_gallery_dl_fallback_downloader(big_cdn, og_tmp, monkeypatch):
    """403 for the native downloader -> gallery-dl's own downloader, whose filesize-max refuses the
    file: reported as the same size-cap skip, never as a failure."""
    install_fake_extractor(monkeypatch, x_messages(big_cdn, kind="auth"), "https://x.com", "https://x.com/i/status/")
    em, rec = make_em()
    status = GDL.run_gallery_dl(spec_for("x", "u", og_tmp, captions=False, max_file_mb=1), em, "https://x.com/i/status/1",
                                directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME)
    assert [(f["status"], f["msg"]) for f in rec.files()] == [("skip", "超过大小上限 1 MB")]
    assert em.fail == 0 and not list((og_tmp / "x" / "NASA").glob("*.jpg")) and _no_partials(og_tmp / "x")
    assert status is not None
