"""Actual owned Store writes at member/replacement/latest-fact boundaries; no platform workers."""
import sys

import pytest

from cozone.core import durable, scheduler as S
from cozone.core.subscriptions import SubscriptionStore
from tests.test_subscriptions import _finish
from tests.test_v020_queue_ui import app, window as _window  # noqa: F401
from tests.tools.fault_inject import hold_open

window = _window
pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='actual owned Windows replacement-denying handle')


@pytest.fixture
def failed_write(window, monkeypatch):
    monkeypatch.setattr(durable, '_sleep', lambda _seconds: None)
    store = window.subs
    sub, added = store.add('https://x.com/PendingWriteBoundary', '固定原成员名称')
    assert added and store.save()
    assert window.update_subscriptions([sub]) == (1, 0)
    task = next(iter(window.sched.tasks.values()))
    before = store.path.read_bytes()
    with hold_open(store.path):
        _finish(window, task, S.FAILED, kind='transient', message='owned original failed completion')
        receipt = store.last_run_write
        assert receipt.sub is sub and receipt.applied and not receipt.saved
        assert store.path.read_bytes() == before and sub.fail_streak == 1
    controller = window._sub_update_controller()
    assert controller.persistence_status()['pending'] == 1
    assert controller.persistence_status()['can_retry']
    return window, store, sub, task, controller, before, receipt


@pytest.mark.parametrize('readd', [False, True])
def test_failed_completion_then_removal_or_same_url_readd_never_replays_into_replacement(failed_write, readd):
    window, store, sub, task, controller, _before, receipt = failed_write
    assert store.remove([sub.key]) == 1
    if readd:
        replacement, added = store.add(sub.url, '相同链接的新成员')
        assert added and replacement is not sub
        assert store.set_override([replacement.key], False, True, 720) == 1
    after_edit, serial = store.path.read_bytes(), store.save_serial
    status = controller.persistence_status()
    assert not status['can_retry'] and '原成员' in status['message']
    assert controller.retry_save() is False
    _finish(window, task, S.FAILED, kind='transient', message='duplicate old terminal notification')
    assert store.path.read_bytes() == after_edit and store.save_serial == serial
    assert len(window.sched.tasks) == 1 and store.last_run_write is receipt
    restored = SubscriptionStore.load(store.path)
    if readd:
        actual = restored.find(sub.url)
        assert actual is not None and (actual.last_run, actual.fail_streak, actual.last_new) == (0.0, 0, 0)
        assert (actual.images, actual.videos, actual.max_height) == (False, True, 720)
    else:
        assert restored.find(sub.url) is None


def test_failed_completion_store_switch_does_not_save_old_fact_into_new_store(failed_write, og_tmp, monkeypatch):
    window, original, sub, task, controller, original_bytes, _receipt = failed_write
    replacement = SubscriptionStore(og_tmp / 'different-subscriptions.json')
    member, added = replacement.add(sub.url, '另一份列表的成员')
    assert added and replacement.save()
    new_bytes, serial = replacement.path.read_bytes(), replacement.save_serial
    monkeypatch.setattr(window, 'subs', replacement)
    status = controller.persistence_status()
    assert not status['can_retry'] and '原成员' in status['message']
    assert controller.retry_save() is False
    _finish(window, task, S.FAILED, kind='transient', message='old store terminal notification')
    assert original.path.read_bytes() == original_bytes
    assert replacement.path.read_bytes() == new_bytes and replacement.save_serial == serial
    assert (member.last_run, member.last_new, member.fail_streak) == (0.0, 0, 0)
    assert SubscriptionStore.load(replacement.path).find(sub.url).last_run == 0.0


@pytest.mark.parametrize('new_status', [S.DONE, S.FAILED])
def test_new_completed_run_replaces_old_pending_fact_and_retry_only_flushes_latest(failed_write, new_status):
    window, store, sub, original_task, controller, _before, original_receipt = failed_write
    existing = set(window.sched.tasks)
    assert window.update_subscriptions([sub]) == (1, 0)
    made = [task for task_id, task in window.sched.tasks.items() if task_id not in existing]
    assert len(made) == 1 and made[0] is not original_task
    latest = made[0]
    with hold_open(store.path):
        _finish(window, latest, new_status, ok=3 if new_status == S.DONE else 0,
                kind='' if new_status == S.DONE else 'transient', message='owned latest completion')
        newest_receipt = store.last_run_write
        assert newest_receipt is not original_receipt and newest_receipt.sub is sub
        assert newest_receipt.applied and not newest_receipt.saved
        assert controller.persistence_status()['pending'] == 1
    expected = (latest.ended, 3, 0, 'ok') if new_status == S.DONE else (latest.ended, 0, 2, 'failed')
    assert (sub.last_run, sub.last_new, sub.fail_streak, sub.last_outcome) == expected
    serial = store.save_serial
    assert controller.retry_save() and store.save_serial == serial + 1
    assert controller.persistence_status()['pending'] == 0 and not controller.persistence_status()['can_retry']
    assert store.last_run_write is newest_receipt and not newest_receipt.saved
    restored = SubscriptionStore.load(store.path).find(sub.url)
    assert (restored.last_run, restored.last_new, restored.fail_streak, restored.last_outcome) == expected
    assert len(window.sched.tasks) == 2


def test_unrelated_successful_member_rename_save_already_includes_the_pending_run(failed_write):
    _window, store, sub, _task, controller, _before, receipt = failed_write
    ended, serial = sub.last_run, store.save_serial
    store.rename(sub.key, '普通改名保存也包含当前运行事实')
    assert store.save_serial == serial + 1 and store.last_run_write is receipt and not receipt.saved
    status = controller.persistence_status()
    assert status['pending'] == 0 and not status['can_retry']
    after = store.path.read_bytes()
    assert controller.retry_save() is False
    assert store.path.read_bytes() == after and store.save_serial == serial + 1
    restored = SubscriptionStore.load(store.path).find(sub.url)
    assert (restored.last_run, restored.fail_streak, restored.name) == (ended, 1, sub.name)


def test_late_retry_callback_after_controller_shutdown_cannot_write_a_pending_fact(failed_write):
    _window, store, _sub, _task, controller, before, _receipt = failed_write
    serial = store.save_serial
    delayed_retry = controller.retry_save  # A callback can already have been captured before close.
    controller.close()
    result = delayed_retry()
    after, after_serial = store.path.read_bytes(), store.save_serial
    assert result is False and after == before and after_serial == serial
