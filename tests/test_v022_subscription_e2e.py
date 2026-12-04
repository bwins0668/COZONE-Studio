"""Real Qt -> subscription intent -> gallery-dl child -> loopback bytes -> durable receipt -> restart."""
import hashlib
import json
import os
from pathlib import Path
import threading

import pytest
from PySide6.QtWidgets import QApplication

from cozone import __version__
from cozone.core import durable, scheduler as S
from cozone.core.settings import tasks_file
from cozone.core.subscriptions import SubscriptionStore
from tests import qt_helpers
from tests.test_v018_e2e import world as _world, pump, describe
from tests.test_v021_result_e2e import two_boards
from tests.test_pinterest_engine import PIN, response
from tests.tools.fault_inject import hold_open

world = _world


@pytest.fixture(scope='module', autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def evidence(world, name, value):
    root = Path(os.environ.get('OG_V020_E2E_EVIDENCE_DIR', str(world.tmp))) / name
    root.mkdir(parents=True, exist_ok=False)
    (root / 'result.json').write_text(json.dumps(dict(version=__version__, **value),
                                                ensure_ascii=False, indent=2) + '\n', 'utf8')


def test_actual_subscription_preview_download_failed_save_retry_and_restart_keep_one_run(world, monkeypatch):
    image = two_boards(world.server)
    monkeypatch.setattr(durable, '_sleep', lambda _seconds: None)
    window = world.start()
    window._set_paused(True)
    window.show()
    sub, created = window.subs.add('https://www.pinterest.com/alice/', '固定订阅名称')
    assert created
    assert window.subs.set_override([sub.key], True, False, 0, max_items=9, captions=False) == 1
    original = window.subs.path.read_bytes()
    calls = []
    original_record = window.subs.record_run

    def observe_record(*args, **kwargs):
        calls.append((args, kwargs))
        return original_record(*args, **kwargs)

    monkeypatch.setattr(window.subs, 'record_run', observe_record)
    subscriptions = window._open_subscriptions()
    subscriptions.table.selectRow(0)
    subscriptions.btn_check_update.click()
    controller = window._sub_update_controller()
    receipt_dialog = controller.dialog
    assert receipt_dialog is not None and receipt_dialog.submit_button.isEnabled()
    assert not world.server.hits and not window.sched.tasks and not calls
    # Main-window selection is unrelated to the already checked subscription's immutable content.
    window.cb_img.setChecked(False)
    window.cb_vid.setChecked(True)
    receipt_dialog.submit_button.click()
    task, = window.sched.tasks.values()
    assert (task.spec.options.images, task.spec.options.videos,
            task.spec.options.max_items, task.spec.options.captions) == (True, False, 9, False)
    assert task.status == S.QUEUED
    with hold_open(window.subs.path):
        window._set_paused(False)
        assert pump(lambda: not task.unfinished and task.proc is None and task.id in window._sub_done, 40), describe([task])
        assert task.status == S.DONE and task.ok == 2, describe([task])
        assert len(calls) == 1 and sub.last_new == 2 and sub.last_run == task.ended
        assert window.subs.path.read_bytes() == original
        assert SubscriptionStore.load(window.subs.path).find(sub.url).last_run == 0
        assert controller.persistence_status()['pending'] == 1
        assert '未保存' in subscriptions.write_status.text()
        assert '未保存' in receipt_dialog.write_status.text() and receipt_dialog.retry_button.isEnabled()
    expected = {Path(window.s.out_dir) / 'pinterest/alice/画板/20260103_123_1.jpg',
                Path(window.s.out_dir) / 'pinterest/alice/新画板/20260103_124_1.jpg'}
    assert all(path.read_bytes() == image for path in expected)
    serial = window.subs.save_serial
    receipt_dialog.retry_button.click()
    assert window.subs.save_serial == serial + 1 and len(calls) == 1
    assert controller.persistence_status()['pending'] == 0
    saved = SubscriptionStore.load(window.subs.path).find(sub.url)
    assert (saved.last_run, saved.last_new, saved.fail_streak) == (task.ended, 2, 0)
    window._save_tasks(force=True)
    persisted = json.loads(tasks_file().read_text('utf8'))
    assert all(not any(key.startswith('_sub_update') for key in row) for row in persisted)
    task_id, history = task.id, task.result_history
    hashes = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in expected}
    window._shutdown()
    window.hide()
    hits = len(world.server.hits)
    restored_window = world.start(restore_tasks=True)
    restored_window.show()
    QApplication.processEvents()
    restored = restored_window.sched.tasks[task_id]
    restored_sub = restored_window.subs.find(sub.url)
    assert restored.status == S.DONE and restored.result_history == history
    assert (restored_sub.last_run, restored_sub.last_new, restored_sub.fail_streak) == (task.ended, 2, 0)
    assert len(world.server.hits) == hits
    assert hashes == {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in expected}
    evidence(world, 'v022-subscription-save-retry-restart', dict(
        task_id=task_id, task_status=restored.status, run_applications=len(calls), files=hashes,
        result_count=restored_sub.last_new, last_run=restored_sub.last_run,
        pending_after_save=controller.persistence_status()['pending'],
        requests_before_restart=hits, requests_after_restart=len(world.server.hits),
        actual_account_access=False, actual_external_transport=False))


def test_actual_running_subscription_after_remove_readd_finishes_without_recording_on_the_replacement(world):
    entered, proceed = threading.Event(), threading.Event()
    server = world.server
    server.add_json('www.pinterest.com', '/resource/BoardsResource/get/', response([PIN['board']]))
    server.add_json('www.pinterest.com', '/resource/BoardResource/get/', response(PIN['board']))

    def blocked_feed(_hit):
        entered.set()
        assert proceed.wait(20), 'owned blocked HTTP resource was not released'
        return 200, {'Content-Type': 'application/json'}, json.dumps(response([PIN]))

    server.add('www.pinterest.com', '/resource/BoardFeedResource/get/', blocked_feed)
    image = b'\xff\xd8' + b'owned-subscription-removal' * 23
    server.add('cdn.example.test', '/pin.jpg', image)
    window = world.start()
    window.show()
    original, created = window.subs.add('https://www.pinterest.com/alice/', '原来的固定名称')
    assert created
    assert window.update_subscriptions([original]) == (1, 0)
    task, = window.sched.tasks.values()
    try:
        assert pump(entered.is_set, 20), describe([task])
        assert task.unfinished and task.proc is not None
        assert window.subs.remove([original.key]) == 1
        replacement, created = window.subs.add(original.url, '相同链接的新订阅')
        assert created and replacement is not original
        before = window.subs.path.read_bytes()
        proceed.set()
        assert pump(lambda: not task.unfinished and task.proc is None, 30), describe([task])
        assert task.status == S.DONE and task.ok == 1, describe([task])
        assert pump(lambda: task.id in window._sub_done)
        assert window.subs.path.read_bytes() == before
        assert (replacement.last_run, replacement.last_new, replacement.fail_streak) == (0, 0, 0)
        loaded = SubscriptionStore.load(window.subs.path).find(original.url)
        assert loaded.name == '相同链接的新订阅' and loaded.last_run == 0 and loaded.last_new == 0
        target = Path(window.s.out_dir) / 'pinterest/alice/画板/20260103_123_1.jpg'
        assert target.read_bytes() == image
        evidence(world, 'v022-running-original-member-removed', dict(
            old_task_finished=task.status, new_member_last_run=loaded.last_run, new_member_last_new=loaded.last_new,
            saved_list_unchanged=window.subs.path.read_bytes() == before,
            original_download_sha256=hashlib.sha256(target.read_bytes()).hexdigest(),
            actual_account_access=False, actual_external_transport=False))
    finally:
        proceed.set()
