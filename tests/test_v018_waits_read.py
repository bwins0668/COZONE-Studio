from __future__ import annotations

from types import SimpleNamespace

import pytest

from cozone.core import durable, scheduler as S
from cozone.gui import mw_selfcheck as SC


@pytest.fixture
def sched(monkeypatch):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    s = S.Scheduler(lambda: (2, {}), lambda st: None)
    s.clock = lambda: 1_800_000_000.0
    yield s
    s.shutdown()


@pytest.mark.parametrize("source", ["locked", "none"])
def test_unknown_waits_cool_instagram_and_continue_only_lifts_this_hold(sched, source):
    sched.import_waits({}, source=source)
    assert sched.cooldown_until == {"instagram": sched.clock() + 1800}
    sched.release_unread_waits()
    assert not sched.cooldown_until
    sched.import_waits({}, source=source)
    sched.cool_down("instagram", 3600)
    sched.release_unread_waits()
    assert sched.cooldown_until["instagram"] == sched.clock() + 3600


def test_missing_file_needs_no_hold_and_a_later_success_replaces_conservative_wait(sched):
    sched.import_waits({}, source="missing")
    assert not sched.cooldown_until
    sched.import_waits({}, source="locked")
    sched.import_waits({"saved": sched.clock(), "cooldown_until": {"instagram": sched.clock() + 60}}, source="main")
    assert sched.cooldown_until["instagram"] == sched.clock() + 60


class Window(SC.SelfCheckMixin):
    def __init__(self, sched):
        self.sched = sched
        self.events, self.dropped, self.pauses = [], [], []
        self.notices = SimpleNamespace(drop=self.dropped.append)

    def notify(self, text, **kw):
        self.events.append((text, kw))

    def _set_paused(self, paused):
        self.pauses.append(paused)


def test_recovered_state_restores_pause_and_waits_on_gui_thread(sched):
    sched.import_waits({}, source="locked")
    w = Window(sched)
    w._waits_unread("locked")
    assert w.events[-1][1]["actions"][0][0] == "立即继续"
    w._waits_retry["result"] = durable.ReadResult({"paused": True, "saved": sched.clock(),
        "cooldown_until": {"instagram": sched.clock() + 120}}, "main")
    w._selfcheck_waits_retry()
    assert w.pauses == [True] and w._waits_retry is None and SC.WAITS_KEY in w.dropped
    assert sched.cooldown_until["instagram"] == sched.clock() + 120


def test_heartbeat_reports_only_once_and_clears_when_the_loop_recovers(sched, monkeypatch):
    w = Window(sched)
    monkeypatch.setattr(SC.time, "monotonic", lambda: 100.0)
    sched.last_pass_at = 39.0
    w._selfcheck_pulse()
    w._selfcheck_pulse()
    assert len(w.events) == 1 and w.events[0][0] == SC.HEARTBEAT_FAILED
    sched.last_pass_at = 100
    w._selfcheck_pulse()
    assert w.dropped == [SC.HEARTBEAT_KEY]
