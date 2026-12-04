"""抖音 (v0.9): the requests client keeps its anonymous visitor identity (ttwid ...) between tasks, offline.

``DyClient(visitor_identity=True)`` (what the engine uses for anonymous tasks) starts with the stored
ttwid / s_v_web_id / msToken instead of registering a new ttwid, saves its own at exit, and forgets a kept
ttwid that stops getting data.  The hidden browser is not involved (its cookie profile key stays empty).
"""
from __future__ import annotations

import json

import pytest

from cozone.core import visitor
from cozone.engines import douyin_engine as DYE
from cozone.engines import dy_sign
from cozone.engines.dy_service import _cookie_list


@pytest.fixture
def store(og_tmp, monkeypatch):
    monkeypatch.setenv("APPDATA", str(og_tmp / "appdata"))
    monkeypatch.setenv("OG_VISITOR", "1")
    visitor._reset_for_tests()
    yield og_tmp / "appdata" / "COZONE" / "visitor"
    visitor._reset_for_tests()


@pytest.fixture
def registered(monkeypatch):
    """Replace the ttwid registration (a POST to ttwid.bytedance.com) with a counter."""
    made: list[str] = []

    def register(session, ua=None, timeout=15):
        made.append(f"TT{len(made) + 1}")
        return made[-1]

    monkeypatch.setattr(dy_sign.ab, "register_ttwid", register)
    return made


def keep(**cookies) -> None:
    import requests

    s = requests.Session()
    for name, value in cookies.items():
        s.cookies.set(name, value, domain=".douyin.com", path="/")
    assert visitor.remember(s, "douyin") == len(cookies)


def saved(store) -> dict:
    data = json.loads((store / "douyin.json").read_text(encoding="utf-8"))
    return {c["name"]: c["value"] for c in data["cookies"] if c["domain"] == ".douyin.com"}


def test_kept_ttwid_is_used_instead_of_a_new_registration(store, registered):
    keep(ttwid="KEPT", s_v_web_id="verify_kept", msToken="MS_KEPT")
    cl = dy_sign.DyClient(visitor_identity=True)
    cl.open("https://www.douyin.com/user/x")                   # _ensure_tokens
    assert registered == [], "no new ttwid while the kept one works"
    assert (cl.ttwid, cl.verify_fp, cl.ms_token) == ("KEPT", "verify_kept", "MS_KEPT")
    assert cl.signed_url("/aweme/v1/web/x/", {"a": "1"}).count("verifyFp=verify_kept") == 1
    assert visitor.flush() >= 3
    assert saved(store) == {"ttwid": "KEPT", "s_v_web_id": "verify_kept", "msToken": "MS_KEPT"}
    # the hidden browser never gets the visitor cookies (its warm profile is keyed by the user's cookies only)
    assert cl.cookiejar is None and _cookie_list(cl.cookiejar) == []


def test_fresh_identity_is_saved_for_the_next_task(store, registered):
    cl = dy_sign.DyClient(visitor_identity=True)
    cl.open("https://www.douyin.com/video/1")
    assert registered == ["TT1"] and cl.ttwid == "TT1"
    visitor.flush()
    first = saved(store)
    assert first["ttwid"] == "TT1" and first["s_v_web_id"].startswith("verify_") and first["msToken"]
    cl2 = dy_sign.DyClient(visitor_identity=True)            # the next task
    cl2.open("https://www.douyin.com/video/2")
    assert registered == ["TT1"] and cl2.ttwid == "TT1" and cl2.verify_fp == first["s_v_web_id"]


def test_kept_ttwid_that_fails_is_forgotten(store, registered):
    keep(ttwid="BAD", s_v_web_id="verify_kept", msToken="MS_KEPT")
    cl = dy_sign.DyClient(visitor_identity=True)
    cl.open("https://www.douyin.com/video/1")
    cl._ensure_tokens(force_ttwid=True)                       # what share_detail / get_json do on a refusal
    assert registered == ["TT1"] and cl.ttwid == "TT1"
    assert not (store / "douyin.json").exists(), "the refused identity left the store"
    assert {c.value for c in cl.s.cookies if c.name == "ttwid"} == {"TT1"}, "no stale ttwid left in the jar"
    visitor.flush()
    assert saved(store)["ttwid"] == "TT1"
    cl._ensure_tokens(force_ttwid=True)                       # a fresh one failing too: just renewed again
    assert registered == ["TT1", "TT2"]


def test_user_cookies_or_opt_out_never_touch_the_store(store, registered):
    keep(ttwid="KEPT")
    jar = [type("C", (), {"name": "sessionid", "value": "login", "domain": ".douyin.com", "path": "/",
                          "secure": True, "expires": None})()]
    cl = dy_sign.DyClient(cookiejar=jar, visitor_identity=True)
    assert cl.ttwid == "" and not cl.visitor and cl.has_login_cookie
    cl2 = dy_sign.DyClient()                                  # default: no visitor identity
    assert cl2.ttwid == "" and not cl2.visitor
    assert visitor.flush() == 0 and saved(store) == {"ttwid": "KEPT"}


def test_engine_asks_for_the_visitor_identity(monkeypatch, og_tmp):
    seen = {}

    class Stop(Exception):
        pass

    def factory(proxy=None, cookiejar=None, log=None, **kw):
        seen.update(kw, cookiejar=cookiejar)
        raise Stop

    monkeypatch.setattr(DYE, "DyClient", factory)
    monkeypatch.setattr(DYE, "load_cookiejar", lambda spec: None)
    from test_engine_parsers import FakeEm, FakeSession, spec_for

    monkeypatch.setattr(DYE, "make_session", lambda spec, headers=None: FakeSession())
    with pytest.raises(Stop):
        DYE.DouyinEngine().run(spec_for("douyin", "https://www.douyin.com/video/7", og_tmp, kind="single"), FakeEm())
    assert seen == {"visitor_identity": True, "cookiejar": None}
