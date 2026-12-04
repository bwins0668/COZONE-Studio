"""Damage acknowledgement never acknowledges an actual account challenge, including one arriving at click time."""
import json
from types import SimpleNamespace

import pytest

from cozone.core import login_guard as LG
from cozone.gui import mw_selfcheck as SC


@pytest.fixture(autouse=True)
def isolate(fresh_appdata):
    LG._state = LG._sig = None
    yield
    LG._state = LG._sig = None


class Window(SC.SelfCheckMixin):
    def __init__(self):
        self.events, self.dropped = [], []
        self.notices = SimpleNamespace(drop=self.dropped.append)
        self.sched = SimpleNamespace(release_verify=LG.release, refresh_verify_gates=lambda: None)

    def notify(self, text, **kwargs):
        self.events.append((text, kwargs))


def confirm(w):
    actions = w.events[-1][1].get("actions") or []
    if actions:
        actions[0][1]()


def test_backup_real_holds_and_recognisable_original_only_keys_survive_confirmation():
    path = LG.guard_file()
    backup = {"douyin": {"since": 1, "reason": "真实滑块", "url": "https://www.douyin.com/user/a"}}
    path.with_name(path.name + ".bak").write_text(json.dumps(backup), "utf-8")
    path.write_text('{"x": {"since": 2, "reason": "real"}, broken', "utf-8")
    w = Window()
    w._selfcheck_guard()
    confirm(w)
    assert LG.held("douyin") == backup["douyin"]
    assert LG.held("x") is not None and LG.held("instagram") is None


def test_no_confirmation_action_is_offered_when_every_restored_hold_is_real():
    LG.hold("instagram", "真实 checkpoint", "https://www.instagram.com/p/ABC/")
    LG.hold("douyin", "真实滑块")
    LG.guard_file().write_bytes(b"\0" * 30)
    LG._state = LG._sig = None
    w = Window()
    w._selfcheck_guard()
    assert w.events and not w.events[-1][1].get("actions")
    assert LG.held("instagram")["reason"] == "真实 checkpoint"


def test_a_real_challenge_replacing_the_damage_hold_before_click_is_not_released():
    LG.guard_file().write_bytes(b"\0" * 30)
    w = Window()
    w._selfcheck_guard()
    assert LG.held("instagram")["reason"] == LG.DAMAGED_REASON
    LG.hold("instagram", "新的真实 checkpoint", "https://www.instagram.com/p/NEW/")
    confirm(w)
    assert LG.held("instagram")["reason"] == "新的真实 checkpoint"


def test_scheduler_refresh_cannot_release_a_new_challenge_after_conditional_release():
    LG.guard_file().write_bytes(b"\0" * 30)
    w = Window()
    w._selfcheck_guard()
    calls = []

    def new_challenge():
        calls.append("refresh")
        LG.hold("instagram", "刚到的真实 checkpoint")

    def unsafe_release(platform):
        calls.append("unconditional")
        new_challenge()
        LG.release(platform)

    w.sched = SimpleNamespace(release_verify=unsafe_release, refresh_verify_gates=new_challenge)
    confirm(w)
    assert calls == ["refresh"] and LG.held("instagram")["reason"] == "刚到的真实 checkpoint"


def test_conditional_release_does_not_delegate_to_an_unconditional_release(monkeypatch):
    LG.hold("instagram", LG.DAMAGED_REASON)
    expected = LG.held("instagram")
    monkeypatch.setattr(LG, "release", lambda *args: pytest.fail("check-then-unconditional-release is racy"))
    assert LG.release_damage("instagram", expected) and LG.held("instagram") is None


def test_another_damage_generation_does_not_match_an_old_confirmation():
    LG.hold("instagram", LG.DAMAGED_REASON, now=1)
    expected = LG.held("instagram")
    replacement = {"instagram": {**expected, "since": 2}}
    LG.guard_file().write_text(json.dumps(replacement), "utf-8")
    LG._sig = None
    assert not LG.release_damage("instagram", expected)
    assert LG.held("instagram")["since"] == 2
