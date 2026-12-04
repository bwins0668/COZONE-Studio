"""A queue pause during lock-free preparation must still gate the actual start commit."""
import threading

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from tests.test_v020_scheduler_control_progress import sched as _sched

sched = _sched


def test_queue_pause_during_spec_preparation_prevents_a_later_start_commit(sched, monkeypatch, og_tmp):
    sched.get_limits = lambda: (1, {})
    sched.paused = False
    monkeypatch.setattr(sched, '_local_gates', lambda now: ({}, [], []))
    monkeypatch.setattr(sched, 'held_platforms', lambda: {})
    entered, release = threading.Event(), threading.Event()
    started = []
    def refresh(spec):
        entered.set()
        assert release.wait(3)
    sched.refresh_spec = refresh
    monkeypatch.setattr(sched, '_run', lambda state: started.append(state.id))
    state = sched.add(TaskSpec('https://example.test/queue-pause', 'sites', 'single', str(og_tmp)))
    tick = threading.Thread(target=lambda: sched._tick(respect_queue_pause=True))
    tick.start()
    try:
        assert entered.wait(2)
        sched.set_paused(True)
    finally:
        release.set()
        tick.join(3)
    assert not tick.is_alive()
    assert state.status == S.QUEUED and state.started == 0 and not started
    assert sched.paused and not sched._worker_threads


def test_legacy_direct_tick_still_drives_a_paused_scheduler_explicitly(sched, monkeypatch, og_tmp):
    sched.get_limits = lambda: (1, {})
    sched.paused = True
    monkeypatch.setattr(sched, '_local_gates', lambda now: ({}, [], []))
    monkeypatch.setattr(sched, 'held_platforms', lambda: {})
    started = threading.Event()
    monkeypatch.setattr(sched, '_run', lambda state: started.set())
    state = sched.add(TaskSpec('https://example.test/manual-driver', 'sites', 'single', str(og_tmp)))
    sched._tick()
    assert started.wait(2) and state.status == S.RUNNING and sched.paused
