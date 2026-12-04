"""T: actual owned Popen/threads and real Qt status, no network or account IO."""
from __future__ import annotations

import threading

import pytest

from cozone.core import scheduler as S
from tests import bandwidth_evidence as BE
from tests import test_v025_download_policy_behavior as behavior
from tests.test_settings_unattended import app, no_registry, win  # noqa: F401

VALIDATION_PHASE = "timing"


@pytest.fixture
def owned_scheduler(og_tmp, fresh_appdata, monkeypatch):
    yield from behavior.policy_scheduler.__wrapped__(og_tmp, fresh_appdata, monkeypatch)


@pytest.mark.parametrize("control", ["fixed-scope", "legacy-pause"])
def test_control_signal_in_flight_and_broken_pipe_keep_one_original_kill_and_lease(
    owned_scheduler, monkeypatch, control
):
    sched, config, own = owned_scheduler
    config["global_download_kb"] = 1
    state = behavior.add(sched, "bilibili", 92, own)
    entered, break_pipe = threading.Event(), threading.Event()
    killing, release_kill = threading.Event(), threading.Event()
    originals, kills, result, errors = [], [], [], []
    original_kill = S._kill_tree

    def event_pipe(proc):
        behavior.until(lambda: (own / (state.id + ".ready")).exists())
        originals.append(proc)
        entered.set()
        assert break_pipe.wait(8)
        raise OSError("owned pipe broke while original stop signal is in flight")
        yield  # use the production event-iterator calling convention

    def blocked_kill(proc):
        assert originals == [proc] and not sched._lock._is_owned()
        kills.append(proc)
        killing.set()
        assert release_kill.wait(8)
        original_kill(proc)

    monkeypatch.setattr(S, "iter_events", event_pipe)
    monkeypatch.setattr(S, "_kill_tree", blocked_kill)
    sched._tick()
    thread = None
    try:
        assert entered.wait(8)
        proc = originals[0]
        run = state._control_run_record
        assert proc is state.proc and proc.poll() is None
        plan = sched.prepare_control("pause", sched.capture_control_refs([state.id]))

        def request_stop():
            try:
                result.append(sched.apply_control(plan) if control == "fixed-scope" else sched.pause(state.id))
            except Exception as error:
                errors.append(repr(error))

        thread = threading.Thread(target=request_stop, name="owned-control-kill")
        thread.start()
        assert killing.wait(8)
        break_pipe.set()
        behavior.until(lambda: run["finished"])
        assert proc.poll() is None and run["proc"] is proc and run["exited"] is False
        assert kills == [proc], "pipe-fault cleanup must not signal an already claimed original process again"
        assert sched.budget_state()["leased_slots"] == 1, "an accepted force request is not an observed process exit"
        BE.emit("control-recovery-pending-" + control, dict(
            original_pid=proc.pid, kill_calls=len(kills), process_alive=True,
            lease_retained=sched.budget_state()["leased_slots"], run_exited=run["exited"],
        ))
        release_kill.set()
        thread.join(8)
        assert not thread.is_alive() and not errors
        proc.wait(timeout=5)  # wait/reap only the original Popen retained above
        sched._tick()  # prune observes that original process, then releases its original lease
        assert kills == [proc] and sched.budget_state()["leased_slots"] == 0
        assert run["exited"] is True and run["proc"] is None
        assert result[0].items[0].outcome == "requested" if control == "fixed-scope" else result[0] is True
        BE.emit("control-recovery-complete-" + control, dict(
            original_pid=proc.pid, original_returncode=proc.returncode, kill_calls=len(kills),
            lease_released=sched.budget_state()["leased_slots"] == 0,
        ))
    finally:
        break_pipe.set()
        release_kill.set()
        if thread is not None:
            thread.join(8)
            assert not thread.is_alive()
        # policy_scheduler finally joins scheduler workers, waits/reaps this original
        # Popen and closes its original handle/pipes with recorded BE receipts.


@pytest.mark.parametrize("cap", [0, 8])
def test_status_uses_legacy_limit_when_off_and_distinguishes_actual_global_cap(win, cap):  # noqa: F811
    win.s.speed_limit_kb = 400
    win.s.global_download_kb = cap
    win.s.save()  # the legacy save API returns None; verify real persisted facts instead
    saved = type(win.s).load()
    assert saved.speed_limit_kb == 400 and saved.global_download_kb == cap
    assert win.s.download_policy()["global_download_kb"] == cap
    win.sched._tick()
    win._update_status()
    text = win.status_text
    assert "限速 400 KB/s" in text and "限速 400 KB/s" in win.state_label.toolTip()
    if cap:
        assert "单任务限速 400 KB/s" in text
        assert "全局媒体上限" in text and win.sched.budget_state()["effective_bps"] == cap * 1024
    else:
        assert "单任务" not in text and "全局媒体上限" not in text and "媒体数据平均速率" not in text
