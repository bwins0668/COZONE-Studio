"""A successful removal does not prove a later failed undo persisted the original member's run."""
import sys

import pytest

from cozone.core.subscriptions import SubscriptionStore
from tests.test_v020_queue_ui import app, window as _window  # noqa: F401
from tests.test_v022_pending_write_edges import failed_write as _failed_write
from tests.tools.fault_inject import hold_open

window = _window
failed_write = _failed_write
pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='owned replacement-denying Windows handle')


def forbid_record(*_args, **_kwargs):
    raise AssertionError('undo/save-only retry must never apply the completed run twice')


@pytest.mark.parametrize('observe_removed', [False, True], ids=['no-intermediate-refresh', 'refresh-after-removal'])
def test_failed_undo_reactivates_original_unsaved_fact_even_after_a_successful_removal_save(
        failed_write, monkeypatch, observe_removed):
    window, store, sub, _task, controller, _before, receipt = failed_write
    controller.timer.stop()  # Make the two legitimate state-observation paths deterministic.
    expected = (sub.last_run, sub.last_new, sub.fail_streak, sub.last_outcome)
    assert store.remove([sub.key]) == 1
    removed_bytes, serial = store.path.read_bytes(), store.save_serial
    assert SubscriptionStore.load(store.path).find(sub.url) is None
    if observe_removed:
        state = controller.persistence_status()
        assert state['pending'] == 1 and not state['can_retry']
    monkeypatch.setattr(store, 'record_run', forbid_record)
    with hold_open(store.path):
        assert store.undo_remove() == 1
        assert store.find(sub.url) is sub and store.save_failed
        assert store.save_serial == serial and store.path.read_bytes() == removed_bytes
        assert SubscriptionStore.load(store.path).find(sub.url) is None
        state = controller.persistence_status()
        assert state['pending'] == 1 and state['can_retry'], 'a removal save never included the restored original run'
    assert controller.retry_save()
    assert store.save_serial == serial + 1 and store.last_run_write is receipt and not receipt.saved
    loaded = SubscriptionStore.load(store.path).find(sub.url)
    assert (loaded.last_run, loaded.last_new, loaded.fail_streak, loaded.last_outcome) == expected
    assert len(window.sched.tasks) == 1
    assert controller.persistence_status() == dict(pending=0, message='', can_retry=False)


@pytest.mark.parametrize('observe_removed', [False, True], ids=['no-intermediate-refresh', 'refresh-after-removal'])
def test_successful_undo_clears_obsolete_abandoned_warning_after_the_original_fact_is_really_saved(
        failed_write, monkeypatch, observe_removed):
    _window, store, sub, _task, controller, _before, receipt = failed_write
    controller.timer.stop()
    expected = (sub.last_run, sub.last_new, sub.fail_streak, sub.last_outcome)
    assert store.remove([sub.key]) == 1
    if observe_removed:
        assert controller.persistence_status()['pending'] == 1
    monkeypatch.setattr(store, 'record_run', forbid_record)
    serial = store.save_serial
    assert store.undo_remove() == 1 and store.find(sub.url) is sub
    assert store.save_serial == serial + 1 and store.last_run_write is receipt and not receipt.saved
    restored = SubscriptionStore.load(store.path).find(sub.url)
    assert (restored.last_run, restored.last_new, restored.fail_streak, restored.last_outcome) == expected
    before = store.path.read_bytes()
    assert controller.persistence_status() == dict(pending=0, message='', can_retry=False)
    assert not controller.retry_save() and store.path.read_bytes() == before and store.save_serial == serial + 1
