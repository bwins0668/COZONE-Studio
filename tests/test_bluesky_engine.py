"""v0.17 Bluesky (engines/bluesky_engine.py): the real gallery-dl Bluesky extractor against a fake XRPC server on
127.0.0.1 (``tests/fixtures/bluesky/*.json``: hand-written answers of resolveHandle, getProfile, two getAuthorFeed
pages with a cursor, getPostThread).  ``BlueskyEngine.API_SERVER`` points the extractor at it and
``BlueskyAPI.service_endpoint`` is stubbed (plc.directory is never asked); the blobs come from the same server.

The posts: two images, a video, a repost of another account (skipped), a reply and a quote (the quoted post is not
followed).
"""
from __future__ import annotations

import io
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from cozone.core import platforms as P
from cozone.core import router
from cozone.core import subscriptions as SUBS
from cozone.core import worker
from cozone.core.errors import PermanentError
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskSpec
from cozone.engines import base
from tests.test_gdl_media import make_em, spec_for

pytestmark = pytest.mark.skipif(not P.BLUESKY_BUILTIN, reason="Bluesky switched off (OG_V017_NO_BLUESKY=1)")

FIX = Path(__file__).resolve().parent / "fixtures" / "bluesky"
ALICE = "did:plc:alice0000000000000000"
PROFILE = "https://bsky.app/profile/alice.test"
POST = PROFILE + "/post/3kaaa1"
BLOBS = {"bafyimg1": b"1" * 1500, "bafyimg2": b"2" * 1600, "bafyimg3": b"3" * 1700, "bafyimg4": b"4" * 1800,
         "bafyvid1": b"V" * 9000, "bafyimgbob1": b"B" * 100, "bafyimgbob2": b"Q" * 100}


def _load(name: str):
    return json.loads((FIX / name).read_text("utf-8"))


class FakeXrpc:
    """The XRPC endpoints the extractor calls.  Handles: alice.test (the fixture), gone.test (cannot be resolved),
    private.test (its feed wants an account), busy.test (one 429, then alice's answers)."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.busy_left = 1
        srv = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, body, ctype="application/json", headers=None):
                data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                u = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                name = u.path.rsplit("/", 1)[-1]
                srv.calls.append((name, q))
                code, body, *more = srv.answer(name, q)
                self._send(code, body, *more)

            def do_POST(self):                          # (a login: never)
                srv.calls.append(("POST " + self.path, {}))
                self._send(403, {"error": "Forbidden", "message": "no login in tests"})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.root = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def answer(self, name, q):
        if name == "com.atproto.identity.resolveHandle":
            h = q.get("handle")
            if h == "busy.test" and self.busy_left:
                self.busy_left -= 1
                return 429, {"error": "RateLimitExceeded", "message": "Rate Limit Exceeded"}, "application/json", \
                    {"RateLimit-Reset": str(int(time.time()))}
            if h in ("alice.test", "busy.test"):
                return 200, _load("resolveHandle.json")
            if h == "private.test":
                return 200, {"did": "did:plc:private000000000000000"}
            return 400, {"error": "InvalidRequest", "message": "Unable to resolve handle"}
        if name == "app.bsky.actor.getProfile":
            return 200, _load("getProfile.json")
        if name == "app.bsky.feed.getAuthorFeed":
            if q.get("actor") != ALICE:
                return 401, {"error": "AuthMissing", "message": "Authentication Required"}
            return 200, _load("getAuthorFeed_2.json" if q.get("cursor") == "page2" else "getAuthorFeed_1.json")
        if name == "app.bsky.feed.getPostThread":
            if q.get("uri", "").endswith("/3kaaa1"):
                return 200, _load("getPostThread.json")
            return 400, {"error": "NotFound", "message": "Post not found: " + q.get("uri", "")}
        if name == "com.atproto.sync.getBlob":
            data = BLOBS.get(q.get("cid", ""))
            if data is None:
                return 404, {"error": "BlobNotFound", "message": "Blob not found"}
            return 200, data, "application/octet-stream"
        return 404, {"error": "MethodNotImplemented", "message": name}

    def names(self, name):
        return [q for n, q in self.calls if n == name]

    def close(self):
        self.srv.shutdown()


@pytest.fixture
def xrpc(monkeypatch):
    from gallery_dl.extractor import bluesky

    from cozone.engines import bluesky_engine as BE

    from gallery_dl.extractor import common as gcommon

    srv = FakeXrpc()
    gcommon.CACHE_MEMORY.clear()                     # (gallery-dl keeps handles / servers for the process)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(base, "DRY_RUN", False)
    monkeypatch.setattr(BE.BlueskyEngine, "API_SERVER", srv.root)
    monkeypatch.setattr(bluesky.BlueskyAPI, "service_endpoint", lambda self, did: srv.root)
    # (gallery-dl skips the session only for its default server; the fake one is public too)
    monkeypatch.setattr(bluesky.BlueskyAPI, "authenticate", lambda self: None)
    yield srv
    srv.close()
    gcommon.CACHE_MEMORY.clear()
    assert not [c for c in srv.calls if c[0].startswith("POST")], "never a login"


def _run(url, out, **opts):
    from cozone.engines import bluesky_engine as BE

    em, rec = make_em()
    BE.BlueskyEngine().run(spec_for("bluesky", url, out, **opts), em)
    return em, rec


def test_a_profile_downloads_the_authors_own_media_posts(xrpc, og_tmp):
    em, rec = _run(PROFILE, og_tmp)
    folder = og_tmp / "bluesky" / "alice.test"
    media = sorted(p.name for p in folder.iterdir() if p.suffix != ".txt")
    assert media == ["20261027_3kaaa4_1.jpg", "20261028_3kaaa3_1.jpg", "20261031_3kaaa2_1.mp4",
                     "20261101_3kaaa1_1.jpg", "20261101_3kaaa1_2.jpg"]
    assert (folder / "20261101_3kaaa1_2.jpg").read_bytes() == BLOBS["bafyimg2"]
    assert (folder / "20261031_3kaaa2_1.mp4").read_bytes() == BLOBS["bafyvid1"]
    assert em.ok == 5 and em.fail == 0
    cids = [q["cid"] for q in xrpc.names("com.atproto.sync.getBlob")]
    assert "bafyimgbob1" not in cids and "bafyimgbob2" not in cids, "no repost, no quoted post"
    feeds = xrpc.names("app.bsky.feed.getAuthorFeed")
    assert [q.get("cursor") for q in feeds] == [None, "page2"] and feeds[0]["filter"] == "posts_with_media"
    assert all(q["actor"] == ALICE for q in feeds)
    txt = (folder / "20261101_3kaaa1.txt").read_text("utf-8")
    assert "两张图" in txt and "Alice (@alice.test)" in txt and "https://bsky.app/profile/alice.test/post/3kaaa1" in txt
    assert len(list(folder.glob("*.txt"))) == 4
    assert "Bluesky: https://bsky.app/profile/alice.test" in rec.text()


def test_a_post_link_downloads_that_post(xrpc, og_tmp):
    em, _rec = _run(POST, og_tmp, captions=False)
    folder = og_tmp / "bluesky" / "alice.test"
    assert sorted(p.name for p in folder.iterdir()) == ["20261101_3kaaa1_1.jpg", "20261101_3kaaa1_2.jpg"]
    assert em.ok == 2 and not xrpc.names("app.bsky.feed.getAuthorFeed")


def test_videos_off_leaves_the_video_out(xrpc, og_tmp):
    em, _rec = _run(PROFILE, og_tmp, captions=False, videos=False)
    assert em.ok == 4 and not list(og_tmp.rglob("*.mp4"))


def test_a_dry_run_writes_nothing(xrpc, og_tmp):
    em, rec = _run(PROFILE, og_tmp, dry_run=True)
    assert em.ok == 5 and all(f.get("dry_run") for f in rec.files("ok"))
    assert not (og_tmp / "bluesky").exists() and not xrpc.names("com.atproto.sync.getBlob")


def test_an_update_stops_after_the_existing_posts(xrpc, og_tmp):
    _run(PROFILE, og_tmp, captions=False)
    blobs = len(xrpc.names("com.atproto.sync.getBlob"))
    em, rec = _run(PROFILE, og_tmp, captions=False, stop_on_existing=2)
    assert em.ok == 0 and em.skip >= 3 and len(xrpc.names("com.atproto.sync.getBlob")) == blobs
    assert "增量更新：连续 2 个作品的文件都已存在，停止继续翻页" in rec.text()


@pytest.mark.parametrize("url,want", [
    ("https://bsky.app/profile/gone.test",
     "Bluesky 账号或帖子不存在或已删除。（InvalidRequest: Unable to resolve handle）"),
    ("https://bsky.app/profile/private.test", "此 Bluesky 内容需要登录，仅支持匿名下载公开内容。"),
    ("https://bsky.app/profile/alice.test/post/3kgone", "Bluesky 账号或帖子不存在或已删除。"),
])
def test_what_the_api_refuses(xrpc, og_tmp, url, want):
    with pytest.raises(PermanentError) as err:
        _run(url, og_tmp)
    assert str(err.value).startswith(want)
    assert not list(og_tmp.rglob("*.jpg"))


def test_a_rate_limit_is_waited_out(xrpc, og_tmp):
    em, rec = _run("https://bsky.app/profile/busy.test", og_tmp, captions=False)
    assert em.ok == 5 and "(rate limit)" in rec.text()


def test_a_page_that_is_not_downloaded_never_reaches_the_api(xrpc, og_tmp):
    from cozone.engines import bluesky_engine as BE

    for url in ("https://bsky.app/profile/alice.test/likes", "https://bsky.app/search?q=x"):
        with pytest.raises(PermanentError) as err:
            _run(url, og_tmp)
        assert str(err.value) == BE.NOT_A_PAGE
    assert xrpc.calls == []


def test_the_worker_runs_the_bluesky_engine(xrpc, og_tmp, monkeypatch):
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    buf = io.StringIO()
    worker.run_worker(spec_for("bluesky", "https://fxbsky.app/profile/alice.test", og_tmp, captions=False),
                      Emitter(buf))
    evs = [parse_line(x) for x in buf.getvalue().splitlines()]
    assert any(e["t"] == "log" and e["msg"] == "识别为 Bluesky · 主页 · alice.test" for e in evs)
    assert not [e for e in evs if e["t"] == "error"]
    assert len(list((og_tmp / "bluesky" / "alice.test").iterdir())) == 5


# ---------------------------------------------------------------- routes and subscriptions
@pytest.mark.parametrize("link,kind,ident,url,tab", [
    ("https://bsky.app/profile/Alice.test", "profile", "alice.test", "https://bsky.app/profile/Alice.test", ""),
    ("bsky.app/profile/alice.test/", "profile", "alice.test", "https://bsky.app/profile/alice.test", ""),
    ("https://fxbsky.app/profile/alice.test/post/3kaaa1", "single", "3kaaa1", POST, ""),
    ("https://vxbsky.app/profile/alice.test/post/3kaaa1", "single", "3kaaa1", POST, ""),
    ("https://main.bsky.dev/profile/alice.test", "profile", "alice.test", PROFILE, ""),
    ("https://bsky.app/profile/did:plc:alice0000000000000000", "profile", ALICE, "https://bsky.app/profile/" + ALICE,
     ""),
    ("https://bsky.app/profile/alice.test/likes", "profile", "alice.test", PROFILE + "/likes", "喜欢"),
    ("https://bsky.app/profile/alice.test/lists/3kl", "profile", "alice.test", PROFILE + "/lists/3kl", "列表"),
    ("https://bsky.app/profile/alice.test/followers", "profile", "alice.test", PROFILE + "/followers", "粉丝"),
    ("https://bsky.app/search?q=cats", "unknown", "", "https://bsky.app/search?q=cats", "搜索"),
    ("https://bsky.app/hashtag/cats", "unknown", "", "https://bsky.app/hashtag/cats", "话题"),
])
def test_bluesky_links_route(link, kind, ident, url, tab):
    r = router.classify(link)
    assert (r.platform.value, r.kind.value, r.ident, r.url, r.tab) == ("bluesky", kind, ident, url, tab)


def test_a_bluesky_profile_can_be_subscribed_by_its_handle():
    assert SUBS.subscribe_problem(PROFILE) == ""
    assert SUBS.sub_key(PROFILE) == SUBS.sub_key("https://fxbsky.app/profile/Alice.test") == \
        "bluesky:profile:alice.test"
    assert SUBS.subscribe_problem(POST) == SUBS.WHY_SINGLE
    assert SUBS.subscribe_problem(PROFILE + "/likes") == SUBS.WHY_TAB.format(tab="喜欢")


def test_a_bluesky_task_is_spec_shaped():
    spec = TaskSpec(url=PROFILE, platform="bluesky", kind="profile", out_dir=".")
    assert P.info(spec.platform).limit == 1 and P.info("bluesky").sleep == 1.0 and not P.info("bluesky").login
