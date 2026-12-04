"""core/visitor.py: the anonymous visitor identity kept between tasks (v0.9)."""
from __future__ import annotations

import json
import time

import pytest
import requests

from cozone.core import visitor
from cozone.core.models import TaskSpec
from cozone.engines.base import make_session


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("OG_VISITOR", "1")
    visitor._reset_for_tests()
    yield tmp_path / "COZONE" / "visitor"
    visitor._reset_for_tests()


def _session(**cookies) -> requests.Session:
    s = requests.Session()
    for name, value in cookies.items():
        s.cookies.set(name, value, domain=".bilibili.com", path="/")
    return s


def test_roundtrip_keeps_only_allow_listed_cookies(store):
    s = _session(buvid3="B3", buvid4="B4", SESSDATA="login!", bili_jct="csrf", b_nut="123")
    assert visitor.remember(s, "bilibili") == 3
    data = json.loads((store / "bilibili.json").read_text(encoding="utf-8"))
    names = {c["name"] for c in data["cookies"]}
    assert names == {"buvid3", "buvid4", "b_nut"}          # never a login cookie
    fresh = requests.Session()
    assert visitor.apply(fresh, "bilibili") == 3
    assert fresh.cookies.get("buvid3", domain=".bilibili.com") == "B3"
    assert fresh.cookies.get("SESSDATA") is None


def test_disabled_switch_and_unsupported_platform(store, monkeypatch):
    s = _session(buvid3="B3")
    assert visitor.remember(s, "instagram") == 0             # not a visitor platform
    monkeypatch.setenv("OG_VISITOR", "0")
    assert visitor.remember(s, "bilibili") == 0
    assert not (store / "bilibili.json").exists()
    monkeypatch.setenv("OG_VISITOR", "1")
    visitor.remember(s, "bilibili")
    monkeypatch.setenv("OG_VISITOR", "0")
    assert visitor.load("bilibili") == []


def test_expired_cookie_and_old_identity_are_dropped(store):
    now = time.time()
    s = requests.Session()
    s.cookies.set("buvid3", "B3", domain=".bilibili.com", expires=int(now + 3600))
    s.cookies.set("bili_ticket", "T", domain=".bilibili.com", expires=int(now + 60))
    visitor.remember(s, "bilibili")
    assert {c["name"] for c in visitor.load("bilibili", now=now + 120)} == {"buvid3"}
    # identity older than the max age: nothing is loaded
    assert visitor.load("bilibili", now=now + visitor.DEFAULT_MAX_AGE + 1) == []


def test_same_identity_keeps_age_new_identity_replaces(store):
    t0 = 1_800_000_000.0
    visitor.remember_cookies("bilibili", list(_session(buvid3="A", buvid4="A4").cookies), now=t0)
    visitor.remember_cookies("bilibili", list(_session(buvid3="A", bili_ticket="T").cookies), now=t0 + 100)
    data = json.loads((store / "bilibili.json").read_text(encoding="utf-8"))
    assert data["created"] == t0
    assert {c["name"] for c in data["cookies"]} == {"buvid3", "buvid4", "bili_ticket"}     # merged
    visitor.remember_cookies("bilibili", list(_session(buvid3="B").cookies), now=t0 + 200)
    data = json.loads((store / "bilibili.json").read_text(encoding="utf-8"))
    assert data["created"] == t0 + 200
    assert [(c["name"], c["value"]) for c in data["cookies"]] == [("buvid3", "B")]          # never mixed


def test_session_without_primary_cookie_does_not_overwrite(store):
    visitor.remember(_session(buvid3="A"), "bilibili")
    assert visitor.remember(_session(bili_ticket="T"), "bilibili") == 0
    assert [c["value"] for c in visitor.load("bilibili")] == ["A"]


def test_forget_rejects_that_identity_but_saves_a_fresh_one(store):
    visitor.remember(_session(buvid3="A"), "bilibili")
    s = requests.Session()
    visitor.apply(s, "bilibili")
    visitor.track(s, "bilibili")                             # a task that loaded identity A ...
    visitor.forget("bilibili", s)                            # ... which the platform rejects
    assert not (store / "bilibili.json").exists()
    # (assertions look at this test's file, not at flush()'s count: OG_VISITOR=1 is process-wide while the test
    # runs, so a background thread left by another test module may have tracked a session of its own)
    visitor.flush()                                          # the rejected identity is not saved again
    assert not (store / "bilibili.json").exists()
    s2 = requests.Session()
    visitor.track(s2, "bilibili")
    s2.cookies.set("buvid3", "A", domain=".bilibili.com", path="/")     # the rejected one again: still not saved
    visitor.flush()
    assert not (store / "bilibili.json").exists()
    s3 = requests.Session()
    visitor.track(s3, "bilibili")
    s3.cookies.set("buvid3", "B", domain=".bilibili.com", path="/")     # the engine got a fresh one
    visitor.flush()
    assert [c["value"] for c in visitor.load("bilibili")] == ["B"]


def test_a_session_that_changed_nothing_never_overwrites_newer_values(store):
    """G1's finding: a session created later that only *loaded* the identity (e.g. a CDN download session)
    must not overwrite what another session of the same task renewed (here bili_ticket)."""
    visitor.remember(_session(buvid3="A", bili_ticket="T1"), "bilibili")
    api = requests.Session()
    visitor.apply(api, "bilibili")
    visitor.track(api, "bilibili")
    cdn = requests.Session()
    visitor.apply(cdn, "bilibili")
    visitor.track(cdn, "bilibili")                           # tracked last, still holds T1
    api.cookies.set("bili_ticket", "T2", domain=".bilibili.com", path="/")
    visitor.flush()
    assert {c["name"]: c["value"] for c in visitor.load("bilibili")} == {"buvid3": "A", "bili_ticket": "T2"}


def test_flush_merges_only_changes_into_the_same_identity_and_keeps_its_age(store):
    t0 = time.time() - 3600
    visitor.remember_cookies("bilibili", list(_session(buvid3="A", buvid4="A4").cookies), now=t0)
    s = requests.Session()
    visitor.apply(s, "bilibili")
    visitor.track(s, "bilibili")
    s.cookies.set("_uuid", "U", domain=".bilibili.com", path="/")
    visitor.flush()
    data = json.loads((store / "bilibili.json").read_text(encoding="utf-8"))
    assert data["created"] == t0
    assert {c["name"] for c in data["cookies"]} == {"buvid3", "buvid4", "_uuid"}


def test_corrupt_or_foreign_file_means_no_identity(store):
    store.mkdir(parents=True)
    (store / "bilibili.json").write_text("{not json", encoding="utf-8")
    assert visitor.load("bilibili") == []
    (store / "bilibili.json").write_text(json.dumps({"platform": "weibo", "created": time.time(),
                                                     "cookies": []}), encoding="utf-8")
    assert visitor.load("bilibili") == []
    assert visitor.apply(requests.Session(), "bilibili") == 0


def test_cookie_without_domain_is_scoped_to_the_platform(store):
    s = requests.Session()
    s.cookies.set("ttwid", "TT")                              # no domain
    visitor.remember(s, "douyin")
    assert [c["domain"] for c in visitor.load("douyin")] == [".douyin.com"]
    jar = visitor.to_cookiejar("douyin")
    assert [(c.name, c.domain) for c in jar] == [("ttwid", ".douyin.com")]


def test_make_session_uses_visitor_only_for_anonymous_tasks(store, tmp_path):
    visitor.remember(_session(buvid3="A"), "bilibili")
    out = str(tmp_path / "dl")
    anon = make_session(TaskSpec(url="https://space.bilibili.com/1", platform="bilibili", kind="profile",
                                 out_dir=out))
    assert anon.cookies.get("buvid3", domain=".bilibili.com") == "A"
    # a task with the user's own cookies file never gets the visitor identity
    ck = tmp_path / "cookies.txt"
    ck.write_text("# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tx\n", encoding="utf-8")
    logged = make_session(TaskSpec(url="https://space.bilibili.com/1", platform="bilibili", kind="profile",
                                   out_dir=out, cookies={"file": str(ck)}))
    assert logged.cookies.get("buvid3") is None
    # the anonymous session is tracked: what it collects is saved at exit (flush)
    anon.cookies.set("buvid4", "A4", domain=".bilibili.com", path="/")
    visitor.flush()
    assert {c["name"] for c in visitor.load("bilibili")} == {"buvid3", "buvid4"}
