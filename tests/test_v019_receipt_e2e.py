"""File reception through real Qt, durable repair, dispatcher and isolated loopback worker.

Only the old world fixture is reused, never an existing test function.
"""
from __future__ import annotations

import copy
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest
from PySide6.QtCore import QMimeData, Qt, QUrl

from cozone.core import scheduler as S
from cozone.core.local_wait_view import project
from tests import qt_helpers
from test_v017_input import _drop
from test_v018_e2e import world as _world, pump
from test_pinterest_engine import PIN, response as pin_response

world = _world


@pytest.fixture(scope='module', autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@contextmanager
def deny_gui_database(monkeypatch, store):
    """Startup's existing DB initialization is outside this UI receipt observation."""
    main_thread = threading.get_ident()
    original = store._connection
    with monkeypatch.context() as patch:
        @contextmanager
        def checked():
            assert threading.get_ident() != main_thread, 'receipt UI queried SQLite on the GUI thread'
            with original() as connection:
                yield connection
        patch.setattr(store, '_connection', checked)
        yield


def drop_source(window, path):
    receipts = []
    window._input_controller_obj().receipt_ready.connect(receipts.append)
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path))])
    _drop(window, mime)
    assert pump(lambda: receipts and window._bulk_dialog._import_worker is None)
    receipt = receipts[-1]
    assert not receipt.task_ids and len(receipt.batch_ids) == 1
    return receipt


def start_selected(window, manager, batch_id):
    manager._batch_id = batch_id
    manager.refresh()
    assert pump(lambda: manager._query_worker is None and manager.resume_btn.isEnabled())
    manager.resume_btn.click()  # actual signal -> background approval -> production dispatcher action
    window._set_paused(False)


def test_file_problem_reopens_repairs_only_unreceived_item_and_real_workers_write_exact_bytes(world, monkeypatch):
    server = world.server
    expected = {'123': b'\xff\xd8' + b'A' * 1536, '124': b'\xff\xd8' + b'B' * 2048}
    def pin(hit):
        ident = json.loads(hit.query['data'])['options']['id']
        assert ident in expected
        value = copy.deepcopy(PIN)
        value['id'] = ident
        value['images']['orig']['url'] = f'https://cdn.example.test/{ident}.jpg'
        return 200, {'Content-Type': 'application/json'}, json.dumps(pin_response(value))
    server.add('www.pinterest.com', '/resource/PinResource/get/', pin)
    for ident, raw in expected.items():
        server.add('cdn.example.test', f'/{ident}.jpg', raw)
    first_url = 'https://www.pinterest.com/pin/123/'
    next_url = 'https://www.pinterest.com/pin/124/'
    source = world.tmp / 'mixed-source.csv'
    original = f'"mixed","{first_url} https://x.com/fixture/likes"\r\n'.encode('utf-16')
    source.write_bytes(original)
    window = world.start(use_system_proxy=False, watch_clipboard=False, autostart=False)
    window.sched.set_paused(True)
    window.show()
    with deny_gui_database(monkeypatch, window._bulk_store), ThreadPoolExecutor(max_workers=1) as reads:
        receipt = drop_source(window, source)
        parent_id = receipt.batch_ids[0]
        def get_batch(batch_id):
            return reads.submit(window._bulk_store.get_batch, batch_id).result(5)
        assert get_batch(parent_id)['status'] == 'paused' and not server.hits
        manager = window._bulk_dialog
        details = manager.open_receipt(parent_id)
        assert pump(lambda: details.table.rowCount() == 1 and details._worker is None)
        details.table.selectRow(0)
        record = details.table.item(0, 0).data(Qt.UserRole)
        details.read.click()
        assert pump(lambda: details._worker is None and first_url in details.original.toPlainText())
        assert (record['physical_start'], record['physical_end'], record['byte_start'], record['byte_end']) == (1, 1, 0, len(original))
        details.reject()
        assert pump(lambda: getattr(window._bulk_store, '_receipt_ui_worker', None) is None)
        reopened = manager.open_receipt(parent_id)
        assert pump(lambda: reopened.table.rowCount() == 1 and reopened._worker is None)
        reopened.table.selectRow(0)
        assert reopened.table.item(0, 0).data(Qt.UserRole)['raw_sha256'] == record['raw_sha256']
        reopened.read.click()
        assert pump(lambda: reopened._worker is None and first_url in reopened.original.toPlainText())
        # Complete the accepted parent first: correction must exclude a terminal
        # old page, not just benefit from the active-key unique index.
        start_selected(window, manager, parent_id)
        assert pump(lambda: get_batch(parent_id)['status'] == 'complete', 45)
        folder = Path(window.s.out_dir) / 'pinterest/alice'
        assert (folder / '20260103_123_1.jpg').read_bytes() == expected['123']
        window._set_paused(True)
        corrected = []
        reopened.correction_received.connect(corrected.append)
        reopened.editor.setPlainText(first_url + ' ' + next_url)
        reopened.submit.click()
        assert pump(lambda: corrected and reopened._worker is None)
        child = corrected[-1]
        assert child['state'] == 'paused' and (child['accepted'], child['duplicates']) == (1, 1)
        child_id = child['receipt_id']
        start_selected(window, manager, child_id)
        assert pump(lambda: get_batch(child_id)['status'] == 'complete', 45)
        assert (folder / '20260103_124_1.jpg').read_bytes() == expected['124']
        assert (folder / '20260103_123_1.jpg').read_bytes() == expected['123']
        pin_requests = [json.loads(hit.query['data'])['options']['id'] for hit in server.hits
                        if hit.host == 'www.pinterest.com' and hit.path == '/resource/PinResource/get/']
        assert pin_requests == ['123', '124']
        assert all(server.count('cdn.example.test', f'/{ident}.jpg') == 1 for ident in expected)
        assert source.read_bytes() == original
        reopened.reject()


def test_batch_only_receipt_projects_real_root_wait_and_recheck_keeps_pause_cooldown_and_guard(world, monkeypatch):
    source = world.tmp / 'root-wait.txt'
    source.write_text('https://www.pinterest.com/pin/123/', 'utf-8')
    available, probes = [False], []
    main_thread = threading.get_ident()
    def root_available(path):
        probes.append(threading.get_ident())
        assert threading.get_ident() != main_thread
        return available[0]
    monkeypatch.setattr(S, 'root_available', root_available)
    window = world.start(use_system_proxy=False, watch_clipboard=False, autostart=False)
    window.sched.set_paused(True)
    window.show()
    assert S._guard.hold('instagram', 'synthetic receipt verification hold')
    window.sched._holding.add('instagram')
    with deny_gui_database(monkeypatch, window._bulk_store):
        receipt = drop_source(window, source)
        manager = window._bulk_dialog
        start_selected(window, manager, receipt.batch_ids[0])
        assert pump(lambda: bool(window._bulk_dispatcher.task_ids_for_batches(receipt.batch_ids)))
        ids = window._bulk_dispatcher.task_ids_for_batches(receipt.batch_ids)
        assert pump(lambda: all(window.sched.tasks[task_id].local_wait == 'root' for task_id in ids))
        assert set(window._receipt_task_ids(receipt)) == ids and not receipt.task_ids
        window._refresh_receipt_waits()
        assert '等待保存位置' in window.input_experience.waits.text()
        assert {reason.code for reason in project(window.sched.peek_wait_snapshot(ids), ids)} == {'root'}
        assert probes and not world.server.hits
        window._set_paused(True)
        until = time.time() + 600
        window.sched.cooldown_until['pinterest'] = until
        available[0] = True
        window.input_experience.path_check.click()  # real scoped UI -> local cache expiry, no protection release
        window._refresh_receipt_waits()
        assert '队列已暂停' in window.input_experience.waits.text()
        assert '等待平台冷却' in window.input_experience.waits.text()
        assert window.sched.paused and window.sched.cooldown_until['pinterest'] == until
        assert S._guard.held('instagram') and 'instagram' in window.sched._holding
        assert all(window.sched.tasks[task_id].proc is None and window.sched.tasks[task_id].status == S.QUEUED for task_id in ids)
        assert not world.server.hits
