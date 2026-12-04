"""Runtime run-write receipts with actual owned files; no GUI, worker, account or network operation."""
from dataclasses import FrozenInstanceError, asdict, fields
import json
import sys

import pytest

from cozone.core import durable
from cozone.core.subscriptions import Subscription, SubscriptionRunWrite, SubscriptionStore
from tests.tools.fault_inject import hold_open


# Literal pre-v0.22 saved format: runtime receipts/serials must never add a persistent key.
LEGACY_ROW = {
    'url': 'https://www.instagram.com/run_fixture/', 'platform': 'instagram', 'ident': 'run_fixture',
    'name': 'owned fixture', 'kind': 'profile', 'added': 11.0, 'last_run': 0.0, 'last_new': 0,
    'last_ok': True, 'fail_streak': 0, 'last_error_kind': '', 'last_error': '',
    'images': None, 'videos': None, 'max_height': None, 'max_items': None, 'captions': None,
    'last_outcome': '', 'name_auto': False, 'paused': False, 'interval_hours': 0, 'last_check': 0.0,
    'notify': True, 'alert_kind': '', 'alert_at': 0.0, 'local_at': 0.0, 'local_error': '', 'key_version': 2,
}


@pytest.fixture(autouse=True)
def fast_owned_file_retries(monkeypatch):
    monkeypatch.setattr(durable, '_sleep', lambda _seconds: None)


def seeded(root):
    store = SubscriptionStore(root / 'subscriptions.json')
    sub = Subscription.from_dict(dict(LEGACY_ROW))
    store.items.append(sub)
    assert store.save() and store.save_serial == 1 and store.last_run_write is None
    return store, sub


def test_serial_starts_at_zero_is_read_only_and_neither_initialization_nor_missing_writes(og_tmp, monkeypatch):
    store = SubscriptionStore(og_tmp / 'never-created.json')
    assert store.save_serial == 0 and store.last_run_write is None and not store.path.exists()
    with pytest.raises(AttributeError):
        store.save_serial = 90
    monkeypatch.setattr(store, 'save', lambda: pytest.fail('missing member attempted a write'))
    assert store.record_run(LEGACY_ROW['url'], 1, 20.0) is None
    assert store.last_run_write == SubscriptionRunWrite(None, False, False, 0, 'missing')
    assert not store.path.exists()


@pytest.mark.parametrize('readonly', [False, True])
def test_readonly_and_missing_each_replace_last_receipt_without_memory_or_disk_changes(og_tmp, monkeypatch, readonly):
    store, sub = seeded(og_tmp)
    assert store.record_run(sub.url, 2, 20.0) is sub
    earlier = store.last_run_write
    raw, before, serial = store.path.read_bytes(), asdict(sub), store.save_serial
    store.read_only = readonly
    monkeypatch.setattr(store, 'save', lambda: pytest.fail('rejected record_run attempted a write'))
    target = sub.url if readonly else 'https://www.instagram.com/missing_owned_fixture/'
    assert store.record_run(target, 99, 30.0, ok=False, error_kind='transient', error='unused') is None
    receipt = store.last_run_write
    assert receipt is not earlier and receipt.sub is None and not receipt.applied and not receipt.saved
    assert receipt.reason == ('readonly' if readonly else 'missing') and receipt.save_serial == serial
    assert store.save_serial == serial and asdict(sub) == before and store.path.read_bytes() == raw


def test_success_receipt_is_frozen_and_ordinary_successful_save_only_advances_serial(og_tmp):
    store, sub = seeded(og_tmp)
    assert store.record_run(sub.url, 4, 20.0) is sub
    receipt = store.last_run_write
    assert receipt.sub is sub and receipt == SubscriptionRunWrite(sub, True, True, 2, 'saved')
    with pytest.raises(FrozenInstanceError):
        receipt.saved = False
    assert store.save() and store.save_serial == 3
    assert store.last_run_write is receipt and receipt.save_serial == 2 and receipt.saved is True
    restored = SubscriptionStore.load(store.path)
    assert restored.save_serial == 0 and restored.last_run_write is None
    assert (restored.find(sub.url).last_run, restored.find(sub.url).last_new) == (20.0, 4)


def test_backup_success_does_not_advance_main_serial_and_removal_counts_one_main_write(og_tmp):
    store, sub = seeded(og_tmp)
    original = store.path.read_bytes()
    assert store._write_backup()
    assert store.backup_path.read_bytes() == original and store.save_serial == 1
    assert store.last_run_write is None
    assert store.remove([sub.key]) == 1 and store.save_serial == 2
    assert store.backup_path.read_bytes() == original and json.loads(store.path.read_bytes()) == []


def test_false_save_result_without_error_text_is_still_a_failed_write(og_tmp, monkeypatch):
    store, sub = seeded(og_tmp)
    before = store.path.read_bytes()
    assert not store.save_failed and not store.damaged
    monkeypatch.setattr(store, 'save', lambda: False)
    assert store.record_run(sub.url, 0, 20.0, ok=False, error_kind='transient', error='owned error') is sub
    assert store.last_run_write == SubscriptionRunWrite(sub, True, False, 1, 'write_failed')
    assert not store.save_failed and sub.fail_streak == 1 and store.path.read_bytes() == before


@pytest.mark.parametrize('local', [False, True])
def test_damaged_save_rejection_is_explicit_even_when_save_failed_text_is_empty(og_tmp, local):
    store, sub = seeded(og_tmp)
    before = store.path.read_bytes()
    store.damaged = str(og_tmp / 'owned-damaged-copy.json')
    assert not store.save_failed
    assert store.record_run(sub.url, 0, 20.0, ok=False, error_kind='local' if local else 'transient',
                            error='owned error') is sub
    receipt = store.last_run_write
    assert receipt == SubscriptionRunWrite(sub, True, False, 1, 'damaged')
    assert not store.save_failed and store.save_serial == 1 and store.path.read_bytes() == before
    store.damaged = ''
    assert store.save() and store.save_serial == 2
    assert store.last_run_write is receipt and receipt.saved is False and receipt.reason == 'damaged'
    restored = SubscriptionStore.load(store.path).find(sub.url)
    assert (restored.local_at, restored.fail_streak) == ((20.0, 0) if local else (0.0, 1))


@pytest.mark.skipif(sys.platform != 'win32', reason='actual Windows replacement-denying file handle')
def test_actual_locked_write_and_save_only_retries_do_not_repeat_a_failure_or_claim_saved(og_tmp):
    store, sub = seeded(og_tmp)
    before = store.path.read_bytes()
    with hold_open(store.path):
        assert store.record_run(sub.url, 0, 77.0, ok=False, error_kind='transient', error='owned locked write') is sub
        receipt = store.last_run_write
        assert receipt == SubscriptionRunWrite(sub, True, False, 1, 'write_failed')
        assert store.save_failed and store.path.read_bytes() == before and store.save_serial == 1
        persisted = SubscriptionStore.load(store.path).find(sub.url)
        assert (persisted.fail_streak, persisted.last_run) == (0, 0.0)
        for _ in range(2):
            assert store.save() is False and store.save_serial == 1 and store.last_run_write is receipt
            assert (sub.fail_streak, sub.last_run, sub.last_new) == (1, 77.0, 0)
    for serial in (2, 3):
        assert store.save() and store.save_serial == serial and store.last_run_write is receipt
        assert receipt.save_serial == 1 and receipt.saved is False
        restored = SubscriptionStore.load(store.path)
        assert restored.last_run_write is None and restored.save_serial == 0
        assert (restored.find(sub.url).fail_streak, restored.find(sub.url).last_run) == (1, 77.0)
    assert not list(og_tmp.glob('*.tmp'))


@pytest.mark.parametrize('kind,kwargs,changes', [
    ('failed', {'ok': False, 'error_kind': 'transient', 'error': 'new error'},
     {'last_run': 20.0, 'last_new': 0, 'last_ok': False, 'last_outcome': 'failed', 'fail_streak': 3,
      'last_error_kind': 'transient', 'last_error': 'new error', 'local_at': 0.0, 'local_error': ''}),
    ('partial', {'partial': True, 'error_kind': 'need_verify', 'error': 'new error'},
     {'last_run': 20.0, 'last_new': 4, 'last_ok': False, 'last_outcome': 'partial',
      'last_error_kind': 'need_verify', 'last_error': 'new error', 'local_at': 0.0, 'local_error': ''}),
    ('ok', {}, {'last_run': 20.0, 'last_new': 4, 'last_ok': True, 'last_outcome': 'ok', 'fail_streak': 0,
      'last_error_kind': '', 'last_error': '', 'local_at': 0.0, 'local_error': '', 'alert_kind': '', 'alert_at': 0.0}),
    ('local', {'ok': False, 'error_kind': 'local', 'error': 'new error'},
     {'local_at': 20.0, 'local_error': 'new error'}),
])
def test_local_partial_success_and_failure_preserve_the_existing_entire_member_policy(og_tmp, kind, kwargs, changes):
    store, sub = seeded(og_tmp)
    sub.last_run, sub.last_new, sub.last_ok, sub.last_outcome = 10.0, 3, False, 'failed'
    sub.fail_streak, sub.last_error_kind, sub.last_error = 2, 'old kind', 'old error'
    sub.local_at, sub.local_error, sub.alert_kind, sub.alert_at = 6.0, 'old local', 'old alert', 5.0
    expected = {**asdict(sub), **changes}
    assert store.record_run(sub.url, 4, 20.0, **kwargs) is sub
    assert asdict(sub) == expected, kind
    assert store.last_run_write == SubscriptionRunWrite(sub, True, True, 2, 'saved')
    restored = SubscriptionStore.load(store.path)
    assert asdict(restored.find(sub.url)) == expected


def test_literal_legacy_json_and_subscription_fields_never_gain_runtime_receipt_fields(og_tmp):
    path = og_tmp / 'subscriptions.json'
    # Match the pre-existing durable text writer's native newline spelling (CRLF on Windows).
    path.write_text(json.dumps([LEGACY_ROW], ensure_ascii=False, indent=2), encoding='utf-8')
    golden = path.read_bytes()
    store = SubscriptionStore.load(path)
    assert store.save_serial == 0 and store.last_run_write is None
    assert {field.name for field in fields(Subscription)} == set(LEGACY_ROW) | {'login_paused'}
    assert store.save() and path.read_bytes() == golden
    sub = store.items[0]
    assert store.record_run(sub.url, 3, 20.0) is sub
    expected = {**LEGACY_ROW, 'last_run': 20.0, 'last_new': 3, 'last_outcome': 'ok'}
    assert json.loads(path.read_bytes()) == [expected]
    expected_path = og_tmp / 'expected-legacy.json'
    expected_path.write_text(json.dumps([expected], ensure_ascii=False, indent=2), encoding='utf-8')
    assert path.read_bytes() == expected_path.read_bytes()
    assert all('serial' not in key and 'write' not in key for key in json.loads(path.read_bytes())[0])
