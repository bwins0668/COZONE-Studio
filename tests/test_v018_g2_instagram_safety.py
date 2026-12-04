"""Account refusals are observed before gallery-dl can conceal or retry them; all HTTP is loopback."""
from __future__ import annotations

from dataclasses import replace
import json

import pytest
import requests

import site_server as SS
from cozone.core.errors import ErrorKind, NeedVerifyError, RateLimitedError, TransientError
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.worker import run_worker
from cozone.engines import gdl_runner as GDL
from cozone.engines import ig_api as API
from cozone.engines import instagram_engine as IG
from test_contracts_v018_engines import make_em
from test_v016_g2_instagram import env, profile, wait_for  # noqa: F401
from test_v016_g2_reels import cookie_file

HOST = "www.instagram.com"
STATIC = "static.cdninstagram.com"
PAGE = ('<html><link href="https://static.cdninstagram.com/rsrc.php/v4/yA/r/abc.js" rel="preload"/>'
        '<script type="application/json" id="__eqmc">{"l":"AbC","f":"DtSg"}</script>'
        '<script>{"profile_id":"1234567890","user_id":"1234567890"}</script></html>')
JS = ('__d("PolarisProfilePageContentQuery_instagramRelayOperation",[],(function(a,b,c,d,e,f){'
      'e.exports="28717443601247930"}),null);')
CASES = [(401, {"message": "Please wait a few minutes before you try again.", "require_login": True}, "rate_limited"),
         (429, {"message": "rate limited"}, "rate_limited"),
         (200, {"message": "Please wait a few minutes", "require_login": True}, "rate_limited"),
         (400, {"message": "feedback_required"}, "rate_limited"),
         (400, {"message": "checkpoint_required", "checkpoint_url": "/challenge/test/"}, "need_verify")]


@pytest.fixture
def site(monkeypatch):
    from gallery_dl.extractor import common

    server = SS.SiteServer()
    server.add(HOST, "/", PAGE)
    server.add(HOST, "/acct_a/", PAGE)
    server.add(HOST, "/acct_a", PAGE)
    server.add(STATIC, "/rsrc.php/v4/yA/r/abc.js", JS)
    SS.rewrite_transport(monkeypatch, server, [HOST, STATIC])
    monkeypatch.setattr(common.Extractor, "sleep", lambda *a, **kw: None)
    monkeypatch.setattr(common.Extractor, "wait", lambda *a, **kw: pytest.fail("a refused login must not wait"))
    yield server
    server.close()


@pytest.mark.parametrize("status,body,kind", CASES)
def test_real_gallery_dl_stops_at_the_first_refused_api_answer(site, monkeypatch, og_tmp, status, body, kind):
    site.add_json(HOST, "/api/graphql", body, method="POST", status=status)
    spec = TaskSpec(url=f"https://{HOST}/acct_a/", platform="instagram", kind="profile", out_dir=str(og_tmp / "dl"),
                    cookies={"file": str(cookie_file(og_tmp))}, options=TaskOptions(sleep=3, timeout=3))
    monkeypatch.setattr(IG, "make_session", lambda *a, **kw: pytest.fail("unproved dead login must not fall back"))
    em, rec = make_em()
    with SS.local_only(site):
        run_worker(spec, em)
    assert site.count(HOST, "/api/graphql") == 1, [(h.method, h.host, h.path, h.status) for h in site.hits]
    assert [e["kind"] for e in rec.events if e.get("t") == "error"] == [kind], rec.events
    assert site.count(HOST, "/api/graphql") == 1, "no 429 retry and no later posts/reels/stories/highlights section"
    assert not any("改用匿名模式" in s for s in rec.logs())


@pytest.mark.parametrize("status,body,kind", [CASES[0], CASES[-1]])
def test_refusal_reaches_scheduler_cooldown_or_verification_hold(site, env, status, body, kind):  # noqa: F811
    from cozone.core import login_guard

    site.add_json(HOST, "/api/graphql", body, method="POST", status=status)
    with SS.local_only(site):
        st = env.s.add(profile(env, "acct_a"))
        if kind == "rate_limited":
            assert wait_for(lambda: env.s.cooldown_until.get("instagram", 0) > env.clock["t"]), st.message
            assert env.s.cooldown_until["instagram"] > env.clock["t"]
            assert env.s.throttle["instagram"] >= 1
        else:
            assert wait_for(lambda: login_guard.held("instagram")), (st.status, st.error_kind, st.message)
            assert login_guard.held("instagram")
        assert env.s.updates == [] and env.s._failures == {} and env.anon == []
    assert site.count(HOST, "/api/graphql") == 1


def test_known_dead_login_fallback_receives_no_cookie_and_does_not_mutate_original(monkeypatch, og_tmp):
    spec = TaskSpec(url=f"https://{HOST}/p/ABC/", platform="instagram", kind="single", out_dir=str(og_tmp),
                    cookies={"browser": "firefox"}, options=TaskOptions())
    engine = IG.InstagramEngine()
    def failed_login(*args):
        engine._gdl_login = True
        return False
    monkeypatch.setattr(engine, "_run_gdl", failed_login)
    received = []
    monkeypatch.setattr(IG, "make_session", lambda s: received.append(s) or requests.Session())
    monkeypatch.setattr(engine, "_single", lambda code: None)
    em, _ = make_em()
    engine.run(spec, em)
    assert received[0].cookies is None and spec.cookies == {"browser": "firefox"}
    assert received[0] is not spec and received[0].url == spec.url


@pytest.mark.parametrize("err", [RateLimitedError("限流"), NeedVerifyError("验证")])
def test_fallback_protection_reason_wins_over_expired_cookie(err):
    engine = IG.InstagramEngine()
    engine._gdl_login, engine._gdl_error = True, TransientError("not found")
    assert engine._logged_in_failure(err) is err


def test_instagram_uses_at_least_its_native_jitter_and_respects_a_higher_throttle(monkeypatch, og_tmp):
    from gallery_dl import config, job

    samples = []
    def run(_):
        samples.append(config.get(("extractor",), "sleep-request"))
        return 0
    monkeypatch.setattr(job.DownloadJob, "run", run)
    em, _ = make_em()
    spec = TaskSpec(url=f"https://{HOST}/acct_a/", platform="instagram", kind="profile", out_dir=str(og_tmp),
                    options=TaskOptions(sleep=3))
    with SS.local_only():
        GDL.run_gallery_dl(spec, em, instagram=True)
        GDL.run_gallery_dl(replace(spec, options=replace(spec.options, sleep=24)), em, instagram=True)
    assert samples == ["6-12", "24-48"]


def test_ig_client_with_a_login_never_retries_a_refusal(monkeypatch):
    session = requests.Session()
    session.cookies.set("sessionid", "synthetic-test-cookie", domain=".instagram.com")
    response = requests.Response()
    response.status_code, response._content = 401, b'{"require_login":true}'
    response.url = f"https://{HOST}/api/graphql"
    calls = []
    monkeypatch.setattr(session, "post", lambda *a, **kw: calls.append(True) or response)
    client = API.IGClient(session)
    client.lsd = "test"
    with pytest.raises(API.RateLimited):
        client.graphql(API.Q_POST, {}, f"https://{HOST}/")
    assert calls == [True]
    assert API.refusal_of_response(response) == "rate" and ErrorKind.RATE_LIMITED.value == "rate_limited"


def test_successful_api_media_text_is_not_a_refusal():
    response = requests.Response()
    response.status_code = 200
    body = {"data": {"post": {"caption": "Please wait a few minutes; checkpoint_required", "require_login": True}}}
    response._content = json.dumps(body).encode()
    assert API.refusal_of_response(response) == ""


def test_api_rate_limit_after_saving_a_file_is_not_hidden_as_a_success(monkeypatch, og_tmp):
    def gdl(spec, em, *args, **kwargs):
        em.file("ok", str(og_tmp / "already-saved.jpg"))
        raise RateLimitedError("API 拒绝请求")
    monkeypatch.setattr(GDL, "run_gallery_dl", gdl)
    monkeypatch.setattr(IG, "make_session", lambda *a, **kw: pytest.fail("no anonymous request after a rate limit"))
    em, _ = make_em()
    spec = TaskSpec(url=f"https://{HOST}/acct_a/", platform="instagram", kind="profile", out_dir=str(og_tmp),
                    cookies={"file": "synthetic"}, options=TaskOptions())
    with pytest.raises(RateLimitedError):
        IG.InstagramEngine().run(spec, em)
    assert em.ok == 1
