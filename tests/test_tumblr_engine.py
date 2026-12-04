"""Real Tumblr posts and quota responses on loopback; reblogs, outside links and OAuth cache are excluded."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

import site_server as SS
from cozone.core import platforms
from cozone.core.errors import PermanentError, RateLimitedError
from cozone.core.task_state import parse_rate_limit_wait
from cozone.engines.tumblr_engine import TumblrEngine
from test_contracts_v018_engines import make_em, spec_of

HOST, CDN = "api.tumblr.com", "cdn.example.test"
PATH = "/v2/blog/alice.tumblr.com/posts"
POST = json.loads((Path(__file__).parent / "fixtures/tumblr/post.json").read_text("utf-8"))
pytestmark = pytest.mark.skipif(not platforms.builtin("tumblr"), reason="Tumblr 已通过平台开关关闭")


def response(posts, next_page=False):
    body = {"posts": posts, "total_posts": 2, "blog": {"name": "alice", "title": "Alice"}}
    if next_page:
        body["_links"] = {"next": {"href": PATH + "?page=2"}}
    return {"meta": {"status": 200}, "response": body}


@pytest.fixture
def site(monkeypatch):
    from gallery_dl.extractor.common import Extractor
    from gallery_dl.extractor.tumblr import TumblrAPI

    with SS.SiteServer() as server:
        SS.rewrite_transport(monkeypatch, server, [HOST, CDN])
        monkeypatch.setattr(TumblrAPI, "BLOG_CACHE", {})
        monkeypatch.setattr(Extractor, "sleep", lambda *a, **kw: None)
        monkeypatch.setattr(Extractor, "wait", lambda *a, **kw: pytest.fail("quota waits belong to scheduler"))
        server.add(CDN, "/photo.jpg", b"\xff\xd8" + b"J" * 300)
        yield server


def run(site, out, path="/alice", **opts):
    em, rec = make_em()
    with SS.local_only(site):
        TumblrEngine().run(spec_of("https://www.tumblr.com" + path, out, "tumblr", **opts), em)
    return em, rec


def test_real_two_page_blog_skips_reblogs_and_external_links(site, og_tmp):
    second, reblog = copy.deepcopy(POST), copy.deepcopy(POST)
    second["permalink_url"] = "https://blocked.invalid/external-video"
    second["id"] = 124
    reblog["id"], reblog["reblogged_from_id"] = 125, 999
    site.add_json(HOST, PATH, response([POST, reblog], next_page=True))
    site.add_json(HOST, PATH, response([second]), query={"page": "2"})
    em, _ = run(site, og_tmp, stop_on_existing=0)
    assert em.ok == 2 and site.count(HOST, PATH) == 2
    folder = og_tmp / "tumblr/alice"
    assert (folder / "20260103_123_1.jpg").is_file()
    assert (folder / "20260103_124_1.jpg").is_file() and not list(folder.glob("*125*"))
    assert "手写 Tumblr" in (folder / "20260103_123.txt").read_text("utf-8")


def test_single_post_and_dry_run(site, og_tmp):
    site.add_json(HOST, PATH, response([POST]))
    em, rec = run(site, og_tmp / "dry", "/alice/123", dry_run=True)
    assert em.ok == 1 and rec.files("ok")[0]["dry_run"] and not (og_tmp / "dry").exists()
    assert TumblrEngine().opts(None)["access-token"] is False


@pytest.mark.parametrize("headers,seconds", [({"x-ratelimit-perhour-reset": "3600"}, 3600),
                                             ({"x-ratelimit-perday-remaining": "0",
                                               "x-ratelimit-perday-reset": "7200"}, 7200),
                                             ({"x-ratelimit-perday-remaining": "0",
                                               "x-ratelimit-perday-reset": "43200"}, 43200)])
def test_quota_stops_after_one_request_and_announces_scheduler_wait(site, og_tmp, headers, seconds):
    site.add_json(HOST, PATH, {"meta": {"status": 429}}, status=429, headers=headers)
    em, rec = make_em()
    with SS.local_only(site), pytest.raises(RateLimitedError):
        TumblrEngine().run(spec_of("https://www.tumblr.com/alice", og_tmp, "tumblr"), em)
    waits = [parse_rate_limit_wait(s, platform="tumblr") for s in rec.logs()]
    assert seconds in waits and site.count(HOST, PATH) == 1 and em.fail == 0


def test_missing_blog_is_permanent(site, og_tmp):
    site.add_json(HOST, PATH, {"meta": {"status": 404}, "response": {}}, status=404)
    with pytest.raises(PermanentError):
        run(site, og_tmp)


def test_quota_after_a_saved_post_keeps_it_and_marks_the_listing_incomplete(site, og_tmp):
    site.add_json(HOST, PATH, response([POST], next_page=True))
    site.add_json(HOST, PATH, {"meta": {"status": 429}}, status=429, query={"page": "2"},
                  headers={"x-ratelimit-perday-remaining": "0", "x-ratelimit-perday-reset": "43200"})
    em, rec = run(site, og_tmp, stop_on_existing=0)
    assert em.ok == 1 and em.incomplete and (og_tmp / "tumblr/alice/20260103_123_1.jpg").is_file()
    assert site.count(HOST, PATH) == 2
    assert any(parse_rate_limit_wait(s, platform="tumblr") == 43200 for s in rec.logs())
