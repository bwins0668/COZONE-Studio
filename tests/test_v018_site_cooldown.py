"""Per-site scheduling with the real policy and deterministic workers; never contacts a site."""
from __future__ import annotations

import json

import pytest

from cozone.core import scheduler as S
from cozone.core.errors import ErrorKind
from cozone.core.models import TaskSpec
from tests.test_contracts_v018_formats import waits_problems_v018


@pytest.fixture
def sched(monkeypatch, og_tmp):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    s = S.Scheduler(lambda: (5, {"sites": 4}), lambda st: None, auto_retry=lambda: 0)
    s.clock = lambda: 1_800_000_000.0
    s._local_gates = lambda now: ({}, [], [])
    s.held_platforms = lambda: {}
    s._start_task_thread = lambda *a, **kw: None
    yield s, og_tmp
    s.shutdown()


def add(s, root, host, path="one"):
    return s.add(TaskSpec(url=f"https://{host}/{path}", platform="sites", kind="profile", out_dir=str(root)))


def test_same_site_has_one_slot_but_other_sites_share_the_platform_limit(sched):
    s, root = sched
    a = add(s, root, "a.example.com")
    a2 = add(s, root, "a.example.com", "two")
    b = add(s, root, "another.test")
    s._tick()
    assert (a.status, a2.status, b.status) == (S.RUNNING, S.QUEUED, S.RUNNING)
    assert s.site_states()["example.com"] == {"state": "running", "until": None, "queued": 1}


def test_rate_limit_cools_and_throttles_only_its_domain_and_roundtrips(sched, monkeypatch):
    s, root = sched
    a = add(s, root, "a.example.com")
    a.status = S.RUNNING
    monkeypatch.setattr(s, "_net_down", lambda *a: False)
    s._finish(a, ["HTTP 429"], False, kind=ErrorKind.RATE_LIMITED)
    assert set(s.site_cooldown) == {"example.com"} and not s.cooldown_until
    assert s.throttle == {"sites:example.com": 1}
    a2 = add(s, root, "example.com", "two")
    b = add(s, root, "another.test")
    s._tick()
    assert a2.status == S.QUEUED and "example.com" in a2.message and b.status == S.RUNNING
    assert s.platform_states().get("sites", ("",))[0] != "cooldown"
    d = json.loads(json.dumps(s.export_waits()))
    assert waits_problems_v018(d, now=s.clock()) == []
    assert d["site_cooldown"] == s.site_cooldown and not d["cooldown_until"]
    s.site_cooldown.clear()
    s.import_waits(d)
    assert s.site_cooldown == d["site_cooldown"]


def test_expired_cooldowns_and_empty_key_are_never_saved(sched):
    s, _ = sched
    s.site_cooldown = {"old.test": s.clock() - 1}
    assert not s._set_cool_until("sites:", s.clock() + 10)
    assert "site_cooldown" not in s.export_waits()


def test_long_wait_yields_the_process_without_using_a_retry(sched, monkeypatch):
    s, root = sched
    a = add(s, root, "a.test")
    a.status, a.ok, a.total = S.RUNNING, 1, 2
    a.proc = object()
    killed = []
    observed = []
    s.on_change = lambda st: observed.append(st.status)
    monkeypatch.setattr(S, "_kill_tree", killed.append)
    monkeypatch.setattr(s, "_net_down", lambda *a: False)
    s._rate_limit_wait(a, 900)
    assert killed and a.pausing
    s._finish_guard(a, [], False)
    assert a.status == S.QUEUED and a.not_before == s.clock() + 900 and a.retries == 0
    assert a.ok == 1 and "a.test" in a.message and a.proc is None
    assert S.PAUSED not in observed, "bulk polling must never mistake yielding for an explicit user pause"
    b = add(s, root, "b.test")
    s._tick()
    assert b.status == S.RUNNING


def test_restored_rate_limited_rows_cool_their_site(sched):
    s, root = sched
    a = add(s, root, "a.test")
    a.message = "平台限流，等待 100 秒"
    s.cool_restored([a])
    assert "a.test" in s.site_cooldown and "sites" not in s.cooldown_until


def test_network_waits_use_the_actual_sites_host_and_keep_a_shared_proxy_target(sched):
    s, root = sched
    a = add(s, root, "a.test")
    b = add(s, root, "b.test")
    assert s._net_target(a.spec) == ("dns", "a.test") and s._net_target(b.spec) == ("dns", "b.test")
    a.spec.proxy = b.spec.proxy = "http://127.0.0.1:8888"
    assert s._net_target(a.spec) == s._net_target(b.spec) == ("proxy", "127.0.0.1", 8888)


def test_tumblr_daily_reset_survives_export_and_import(sched, monkeypatch):
    s, root = sched
    st = s.add(TaskSpec(url="https://www.tumblr.com/staff", platform="tumblr", kind="profile", out_dir=str(root)))
    s._rate_limit_wait(st, 43200)
    d = s.export_waits()
    assert d["cooldown_until"]["tumblr"] == s.clock() + 43200
    s.cooldown_until.clear()
    s.import_waits(d)
    assert s.cooldown_until["tumblr"] == s.clock() + 43200


def test_user_pause_wins_over_automatic_site_yield(sched, monkeypatch):
    s, root = sched
    a = add(s, root, "a.test")
    a.status = S.RUNNING
    a.proc = type("Proc", (), {"poll": lambda self: None})()
    monkeypatch.setattr(S, "_kill_tree", lambda proc: None)
    monkeypatch.setattr(s, "_net_down", lambda *a: False)
    s._rate_limit_wait(a, 900)
    assert s.pause(a.id)
    s._finish_guard(a, [], False)
    assert a.status == S.PAUSED and a.retries == 0


def test_site_capacity_waits_instead_of_evicting_a_live_cooldown(sched):
    s, root = sched
    s.site_cooldown = {f"old{i}.test": s.clock() + 1000 for i in range(500)}
    fresh = add(s, root, "fresh.test")
    s._tick()
    assert fresh.status == S.QUEUED and "500" in fresh.message and len(s.site_cooldown) == 500
    s.site_cooldown["old0.test"] = s.clock() - 1
    s._tick()
    assert fresh.status == S.RUNNING and len(s.site_cooldown) == 499


def test_a_bad_site_entry_never_prevents_old_platform_waits_from_loading(sched):
    s, _ = sched
    s.import_waits({"saved": s.clock(), "site_cooldown": {"bad.test": "broken", "ok.test": s.clock() + 60,
                                                          "::1": s.clock() + 30},
                    "cooldown_until": {"instagram": s.clock() + 900}})
    assert s.site_cooldown == {"ok.test": s.clock() + 60, "::1": s.clock() + 30}
    assert s.cooldown_until == {"instagram": s.clock() + 900}
