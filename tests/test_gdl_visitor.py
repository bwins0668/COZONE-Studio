"""TikTok visitor identity through gallery-dl (v0.9, engines/gdl_runner + core/visitor.py).

An anonymous TikTok task starts every gallery-dl extractor session (avatar + posts) with the stored visitor
cookies and saves the allow-listed cookies the sessions end up with; a task with the user's own cookies
never loads or saves one; an identity that gets nothing but errors is forgotten.  Same fake tiktok.com as
test_incremental_tiktok (no network)."""
from __future__ import annotations

import json

import pytest
import requests

from cozone.core import visitor
from cozone.engines import gdl_runner as GDL
from cozone.core.models import TaskSpec

from test_incremental_tiktok import FakeTikTok, run  # noqa: E402  (tests/ is on sys.path)


@pytest.fixture
def site(monkeypatch):
    from gallery_dl.extractor import common as gcommon
    from gallery_dl.extractor import tiktok as gtt

    from cozone.engines import base

    s = FakeTikTok(n_posts=12)
    monkeypatch.setattr(gcommon.Extractor, "request", lambda self, url, *a, **kw: s.request(self, url, *a, **kw))
    monkeypatch.setattr(gtt.TiktokExtractor, "rehydration_data_cache", {})
    monkeypatch.setattr(gtt.TiktokExtractor, "rehydration_data_app_context_cache", {})
    monkeypatch.setattr(base, "DRY_RUN", False)
    return s


@pytest.fixture
def store(fresh_appdata, monkeypatch):
    monkeypatch.setenv("OG_VISITOR", "1")
    visitor._reset_for_tests()
    yield fresh_appdata / "visitor"
    visitor._reset_for_tests()


def _remember(**cookies) -> float:
    s = requests.Session()
    for name, value in cookies.items():
        s.cookies.set(name, value, domain=".tiktok.com", path="/")
    assert visitor.remember(s, "tiktok") == len(cookies)
    return visitor._read("tiktok")["created"]


def _stored(store) -> dict[str, str]:
    data = json.loads((store / "tiktok.json").read_text(encoding="utf-8"))
    return {c["name"]: c["value"] for c in data["cookies"]}


def test_stored_identity_goes_to_every_session_and_is_kept(site, store, og_tmp):
    created = _remember(ttwid="stored-ttwid", tt_chain_token="stored-chain")
    em, rec = run(og_tmp, incremental=0)
    assert em.ok > 0
    kinds = {k for k, _, _ in site.requests}
    assert {"profile", "list", "post"} <= kinds
    assert all(c.get("ttwid") == "stored-ttwid" for _, _, c in site.requests), "avatar and posts sessions alike"
    saved = _stored(store)
    assert saved["ttwid"] == "stored-ttwid"                     # same visitor: merged, age kept
    assert saved["tt_chain_token"] == "server-chain" and saved["msToken"] == "server-ms"
    assert visitor._read("tiktok")["created"] == created
    assert set(saved) <= visitor.VISITOR_COOKIES["tiktok"]
    assert "使用已保存的访客身份（2 个 Cookie）" in rec.logs()


def test_fresh_identity_is_saved_and_reused(site, store, og_tmp):
    run(og_tmp, incremental=0)
    assert site.requests[0][2].get("ttwid") is None             # nothing stored yet
    assert _stored(store)["ttwid"] == "server-ttwid"
    site.requests.clear()
    site.give_ttwid = "another-ttwid"                            # would only be handed to a new visitor
    run(og_tmp, incremental=0)
    assert all(c.get("ttwid") == "server-ttwid" for _, _, c in site.requests)
    assert _stored(store)["ttwid"] == "server-ttwid"


def test_user_cookies_never_mix_with_a_visitor_identity(site, store, og_tmp):
    _remember(ttwid="stored-ttwid")
    before = (store / "tiktok.json").read_text(encoding="utf-8")
    jar = og_tmp / "cookies.txt"
    jar.write_text("# Netscape HTTP Cookie File\n"
                   ".tiktok.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\tuser-login\n", encoding="utf-8")
    run(og_tmp, incremental=0, cookies={"file": str(jar)})
    sent = [c for _, _, c in site.requests]
    assert all(c.get("sessionid") == "user-login" for c in sent)
    assert not any(c.get("ttwid") == "stored-ttwid" for c in sent)
    assert (store / "tiktok.json").read_text(encoding="utf-8") == before, "nothing saved from a login session"


def test_identity_that_gets_nothing_but_errors_is_forgotten(site, store, og_tmp):
    _remember(ttwid="stored-ttwid")
    site.list_broken = True
    em, rec = run(og_tmp, incremental=0, timeout=0.01)
    assert em.ok + em.skip == 0
    assert not (store / "tiktok.json").exists()
    assert "访客身份未能获取到内容" in rec.logs()
    # the next task starts as a new visitor and keeps that one
    site.list_broken = False
    site.requests.clear()
    run(og_tmp, incremental=0)
    assert site.requests[0][2].get("ttwid") is None
    assert _stored(store)["ttwid"] == "server-ttwid"


def test_switched_off_means_nothing_loaded_or_saved(site, store, og_tmp, monkeypatch):
    _remember(ttwid="stored-ttwid")
    monkeypatch.setenv("OG_VISITOR", "0")
    run(og_tmp, incremental=0)
    assert not any(c.get("ttwid") == "stored-ttwid" for _, _, c in site.requests)
    monkeypatch.setenv("OG_VISITOR", "1")
    assert _stored(store) == {"ttwid": "stored-ttwid"}


def test_anonymous_rule_matches_make_session(og_tmp):
    def spec(cookies):
        return TaskSpec(url="https://www.tiktok.com/@x", platform="tiktok", kind="profile", out_dir=str(og_tmp),
                        cookies=cookies)

    jar = og_tmp / "c.txt"
    jar.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    assert GDL._anonymous(spec(None)) and GDL._anonymous(spec({}))
    assert GDL._anonymous(spec({"file": str(og_tmp / "missing.txt")}))     # make_session: no jar either
    assert not GDL._anonymous(spec({"file": str(jar)}))
    assert not GDL._anonymous(spec({"browser": "firefox"}))
    assert GDL._visitor_cookies(spec({"browser": "firefox"})) is None
