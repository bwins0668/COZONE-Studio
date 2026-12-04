"""Real isolated Qt + SQLite receipt path, never starting a download."""
import json
import threading
import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core.bulk_queue import BulkQueue
from cozone.core.receipt_store import ReceiptStore
from cozone.core.settings import Settings
from cozone.gui.bulk_dialog import BulkDialog
from cozone.gui.receipt_details import ReceiptDetailsDialog
from cozone.gui.qthreads import wait_orphans
from cozone.gui.main_window import MainWindow
from tests import qt_helpers


@pytest.fixture(scope='module', autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def pump(predicate, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(.005)
    return bool(predicate())


def test_file_receives_paused_then_details_repair_export_and_reopen(og_tmp, monkeypatch):
    source = og_tmp / 'links.txt'
    source.write_text('https://x.com/alice/status/1 https://x.com/alice/likes\ncomment', 'utf-8')
    bulk = BulkQueue(og_tmp / 'bulk.db')
    gui_thread = threading.get_ident()
    calls = []
    original = ReceiptStore.read_problem
    def read(self, *args, **kwargs):
        calls.append(threading.get_ident())
        return original(self, *args, **kwargs)
    monkeypatch.setattr(ReceiptStore, 'read_problem', read)
    window = BulkDialog(bulk, task_defaults={'out_dir': str(og_tmp / 'out')})
    receipts = []
    window.receipt_ready.connect(receipts.append)
    window.show()
    try:
        assert window.import_file(source, intent_id='drop-1')
        assert pump(lambda: receipts and window._import_worker is None)
        receipt = receipts[-1]
        assert receipt['state'] == 'complete' and receipt['batch_state'] == 'paused'
        assert not receipt['start_requested'] and receipt['accepted'] == receipt['rejected'] == 1
        assert bulk.claim(200) == []
        window._batch_id = receipt['receipt_id']
        details = window._open_receipt()
        assert pump(lambda: details.table.rowCount() == 2 and details._worker is None)
        details.table.selectRow(0)
        details._read()
        assert pump(lambda: details._worker is None and 'alice/likes' in details.original.toPlainText())
        assert calls and all(t != gui_thread for t in calls)
        details.editor.setPlainText('https://x.com/bob/status/2')
        corrected = []
        details.correction_received.connect(corrected.append)
        details._submit()
        assert pump(lambda: corrected and details._worker is None)
        assert corrected[-1]['accepted'] == 1 and corrected[-1]['state'] == 'paused'
        assert bulk.claim(200) == []
        target = og_tmp / 'issues.jsonl'
        assert details.export_to(target)
        assert pump(lambda: details._worker is None and target.exists())
        assert json.loads(target.read_text('utf-8').splitlines()[0])['reason_code'] == 'unsupported_page'
        details.reject()
        assert pump(lambda: getattr(bulk, '_receipt_ui_worker', None) is None)
        reopened = ReceiptDetailsDialog(BulkQueue(bulk.path), receipt['receipt_id'])
        reopened.show()
        try:
            assert pump(lambda: reopened.table.rowCount() == 2 and reopened._worker is None)
        finally:
            reopened.reject()
    finally:
        window.shutdown()
        window.close()
        assert wait_orphans()


def test_closing_slow_source_details_is_nonblocking_and_refuses_another_reader(og_tmp, monkeypatch):
    bulk = BulkQueue(og_tmp / 'bulk.db')
    batch = bulk.import_text('comment', receipt=True)
    entered, unblock = threading.Event(), threading.Event()
    original = ReceiptStore.read_problem
    def blocked(self, *args, **kwargs):
        entered.set()
        unblock.wait(3)
        return original(self, *args, **kwargs)
    monkeypatch.setattr(ReceiptStore, 'read_problem', blocked)
    details = ReceiptDetailsDialog(bulk, batch['id'])
    details.show()
    assert pump(lambda: details.table.rowCount() == 1 and details._worker is None
                and getattr(bulk, '_receipt_ui_worker', None) is None)
    details.table.selectRow(0)
    details._read()
    assert pump(entered.is_set)
    started = time.monotonic()
    details.reject()
    assert time.monotonic() - started < .2
    again = ReceiptDetailsDialog(bulk, batch['id'])
    try:
        assert again._worker is None and '正在处理' in again.summary.text()
    finally:
        unblock.set()
        again.reject()
        assert wait_orphans()


def test_multiple_file_receipt_lists_real_source_names_and_switches_issue_pages(og_tmp):
    paths = [og_tmp / '照片清单.txt', og_tmp / '视频清单.csv']
    paths[0].write_text('comment\nhttps://x.com/alice/status/1', 'utf-8')
    paths[1].write_text('https://x.com/bob/likes', 'utf-8')
    bulk = BulkQueue(og_tmp / 'bulk.db')
    window = BulkDialog(bulk)
    receipts = []
    window.receipt_ready.connect(receipts.append)
    window.show()
    try:
        assert window.import_files(paths, intent_id='drop-two')
        assert pump(lambda: receipts and window._import_worker is None)
        receipt = receipts[-1]
        assert len(receipt['batch_ids']) == 2 and receipt['accepted'] == receipt['rejected'] == 1
        assert receipt['state'] == 'complete' and not receipt['start_requested']
        details = window.open_receipts(receipt['batch_ids'])
        assert pump(lambda: details.files.count() == 2 and details._worker is None)
        assert [details.files.itemText(i) for i in range(2)] == [path.name for path in paths]
        assert details.table.rowCount() == 1 and details.table.item(0, 3).text().startswith('这条记录没有')
        details.files.setCurrentIndex(1)
        assert pump(lambda: details._worker is None and details.table.item(0, 2).text() == '拒绝')
        assert bulk.claim(20) == []
    finally:
        window.shutdown()
        window.close()
        assert wait_orphans()


@pytest.mark.parametrize('late_change', ['none', 'aba', 'options'])
def test_real_large_start_receipt_honors_current_intent_before_clear_preferences_and_start(
        og_tmp, fresh_appdata, monkeypatch, late_change):
    settings = Settings(out_dir=str(og_tmp / 'downloads'), restore_tasks=False, check_updates=False,
                        auto_update_kernel=False, health_probe=False, health_probe_scope='off',
                        use_system_proxy=False, watch_clipboard=False, max_tasks=0)
    window = MainWindow(settings)
    window.sched.set_paused(True)
    text = '\n'.join(f'https://x.com/receipt_fixture/status/{i + 1}' for i in range(210))
    entered, unblock = threading.Event(), threading.Event()
    saved, approved = [], []
    original = window._bulk_store._flush
    def blocked(*args, **kwargs):
        entered.set()
        unblock.wait(3)
        return original(*args, **kwargs)
    monkeypatch.setattr(window._bulk_store, '_flush', blocked)
    monkeypatch.setattr(window, '_save_input_choices', lambda: saved.append(True))
    monkeypatch.setattr(window, '_bulk_approve', lambda batch: approved.append(batch['id']) or True)
    window.show()
    try:
        window.input.setPlainText(text)
        window._preview_links()
        window._add_tasks()
        assert pump(entered.is_set)
        if late_change == 'aba':
            window.input.setPlainText('changed')
            window.input.setPlainText(text)
        elif late_change == 'options':
            window.cb_vid.setChecked(not window.cb_vid.isChecked())
        unblock.set()
        assert pump(lambda: window._bulk_dialog._import_worker is None)
        if late_change == 'none':
            assert pump(lambda: approved and getattr(window, '_bulk_approval_worker', None) is None)
            assert window.input.toPlainText() == '' and saved == [True]
            assert pump(lambda: window._bulk_store.list_batches()[0]['status'] == 'ready')
        else:
            assert window.input.toPlainText() == text and saved == [] and approved == []
            assert window._bulk_store.list_batches()[0]['status'] == 'paused'
        assert not any(state.status == 'running' for state in window.sched.tasks.values())
    finally:
        unblock.set()
        window._shutdown()
        window.hide()
        assert wait_orphans()


def test_receipt_pages_are_keyset_bounded_and_previous_page_is_stable(og_tmp):
    bulk = BulkQueue(og_tmp / 'bulk.db')
    batch = bulk.import_text('\n'.join(f'comment {i}' for i in range(205)), receipt=True)
    details = ReceiptDetailsDialog(bulk, batch['id'])
    details.show()
    try:
        assert pump(lambda: details.table.rowCount() == 100 and details._worker is None)
        assert details.table.item(0, 0).text() == '1' and details.next.isEnabled()
        details._next_page()
        assert pump(lambda: details._worker is None and details.table.item(0, 0).text() == '101')
        details._next_page()
        assert pump(lambda: details._worker is None and details.table.rowCount() == 5)
        assert not details.next.isEnabled() and details.table.item(4, 0).text() == '205'
        details._previous_page()
        assert pump(lambda: details._worker is None and details.table.rowCount() == 100)
        assert details.table.item(0, 0).text() == '101'
    finally:
        details.reject()
        assert wait_orphans()


def test_missing_single_file_emits_failed_receipt_with_reason_instead_of_leaving_old_result(og_tmp):
    bulk = BulkQueue(og_tmp / 'bulk.db')
    window = BulkDialog(bulk)
    receipts = []
    window.receipt_ready.connect(receipts.append)
    window.show()
    try:
        assert window.import_file(og_tmp / 'missing.txt', intent_id='missing-file')
        assert pump(lambda: receipts and window._import_worker is None)
        assert receipts[-1]['state'] == 'failed' and receipts[-1]['accepted'] == 0
        assert receipts[-1]['batch_ids'] == ()
        assert receipts[-1]['file_results'][0]['source_name'] == 'missing.txt'
        assert receipts[-1]['file_results'][0]['reason']
        assert bulk.list_batches() == []
    finally:
        window.shutdown()
        window.close()
        assert wait_orphans()


def test_input2_real_multi_file_drop_reports_urls_and_problem_records_without_polluting_editor(
        og_tmp, fresh_appdata):
    from PySide6.QtCore import QMimeData, QUrl
    from test_v017_input import _drop

    csv = og_tmp / 'subscriptions.csv'
    csv.write_text('url,name\n' + '\n'.join(f'https://x.com/csv_fixture/status/{i + 1},姓名{i}' for i in range(120)), 'utf-8')
    txt = og_tmp / 'mixed.txt'
    txt.write_text('\n'.join([f'https://x.com/txt_fixture/status/{i + 10001}' for i in range(150)] + ['# 备注'] * 100), 'utf-8')
    originals = {p: p.read_bytes() for p in (csv, txt)}
    settings = Settings(out_dir=str(og_tmp / 'downloads'), restore_tasks=False, check_updates=False,
                        auto_update_kernel=False, health_probe=False, health_probe_scope='off',
                        use_system_proxy=False, watch_clipboard=False, max_tasks=0)
    window = MainWindow(settings)
    window.sched.set_paused(True)
    window.show()
    receipts = []
    window._input_controller_obj().receipt_ready.connect(receipts.append)
    try:
        window.input.setPlainText('existing editor notes')
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(p)) for p in (csv, txt)])
        _drop(window, mime)
        assert pump(lambda: receipts and window._bulk_dialog._import_worker is None)
        assert window.input.toPlainText() == 'existing editor notes'
        assert len(receipts[-1].batch_ids) == 2
        store = ReceiptStore(window._bulk_store)
        summaries = [store.summary(batch_id) for batch_id in receipts[-1].batch_ids]
        assert [s['accepted'] for s in summaries] == [120, 150]
        assert [s['invalid_records'] for s in summaries] == [1, 100]
        assert all(s['state'] == 'paused' for s in summaries)
        assert not window._bulk_dispatcher.task_ids and not window.sched.tasks
        assert all(path.read_bytes() == raw for path, raw in originals.items())
        original_ids = receipts[-1].batch_ids
        count = len(receipts)
        _drop(window, mime)
        assert pump(lambda: len(receipts) > count and window._bulk_dialog._import_worker is None)
        repeated = [store.summary(batch_id) for batch_id in receipts[-1].batch_ids]
        assert [row['accepted'] for row in repeated] == [0, 0]
        assert [row['duplicates'] for row in repeated] == [120, 150]
        assert all(store.page_problems(row['batch_id'])['rows'] for row in repeated)
        assert [window._bulk_store.get_batch(batch_id)['pending'] for batch_id in original_ids] == [120, 150]
        assert window.input.toPlainText() == 'existing editor notes'
    finally:
        window._shutdown()
        window.hide()
        assert wait_orphans()


def test_file_explicit_start_accepts_unavailable_root_and_waits_without_gui_probe_or_worker(
        og_tmp, fresh_appdata, monkeypatch):
    from cozone.core import scheduler as S
    from cozone.core.local_wait_view import project

    source = og_tmp / 'links.txt'
    source.write_text('https://x.com/root_fixture/status/123', 'utf-8')
    settings = Settings(out_dir=str(og_tmp / 'unavailable'), restore_tasks=False, check_updates=False,
                        auto_update_kernel=False, health_probe=False, health_probe_scope='off',
                        use_system_proxy=False, watch_clipboard=False, max_tasks=1)
    main_thread, probes = threading.get_ident(), []
    def unavailable(path):
        probes.append(threading.get_ident())
        assert threading.get_ident() != main_thread
        return False
    monkeypatch.setattr(S, 'root_available', unavailable)
    monkeypatch.setattr(S, 'net_reachable', lambda *args, **kwargs: True)
    monkeypatch.setattr(S, 'free_space', lambda *args, **kwargs: 10**12)
    window = MainWindow(settings)
    window.sched.set_paused(True)
    window.show()
    try:
        assert window._bulk_import_file(source)
        assert pump(lambda: window._bulk_dialog._import_worker is None)
        batch = window._bulk_store.list_batches()[0]
        assert batch['status'] == 'paused' and batch['accepted'] == 1 and not probes
        window._bulk_action(batch['id'], 'resume')
        assert pump(lambda: bool(window._bulk_dispatcher.task_ids_for_batches((batch['id'],))))
        ids = window._bulk_dispatcher.task_ids_for_batches((batch['id'],))
        window._set_paused(False)
        assert pump(lambda: all(window.sched.tasks[task_id].local_wait == 'root' for task_id in ids))
        reasons = project(window.sched.peek_wait_snapshot(ids), ids)
        assert {reason.code for reason in reasons} == {'root'}
        assert probes and all(thread != main_thread for thread in probes)
        assert all(window.sched.tasks[task_id].proc is None and window.sched.tasks[task_id].status == S.QUEUED for task_id in ids)
    finally:
        window._shutdown()
        window.hide()
        assert wait_orphans()


def test_old_selected_issue_cannot_read_a_new_batch_when_sqlite_reuses_its_integer_id(og_tmp):
    bulk = BulkQueue(og_tmp / 'bulk.db')
    first = bulk.import_text('original problem', receipt=True)
    store = ReceiptStore(bulk)
    old_id = store.page_problems(first['id'])['rows'][0]['id']
    details = ReceiptDetailsDialog(bulk, first['id'])
    details.show()
    try:
        assert pump(lambda: details.table.rowCount() == 1 and details._worker is None)
        details.table.selectRow(0)
        assert bulk.delete_batch(first['id'])
        second = bulk.import_text('newer private source', receipt=True)
        assert store.page_problems(second['id'])['rows'][0]['id'] == old_id
        details._read()
        assert pump(lambda: details._worker is None)
        assert 'newer private source' not in details.original.toPlainText()
        assert '问题记录已移除' in details.summary.text()
    finally:
        details.reject()
        assert wait_orphans()


def test_truncated_problem_token_is_not_prefilled_as_a_different_shorter_url(og_tmp):
    bulk = BulkQueue(og_tmp / 'bulk.db')
    batch = bulk.import_text('https://x.com/alice/likes?value=' + 'x' * 3000, receipt=True)
    details = ReceiptDetailsDialog(bulk, batch['id'])
    details.show()
    try:
        assert pump(lambda: details.table.rowCount() == 1 and details._worker is None)
        details.table.selectRow(0)
        details._read()
        assert pump(lambda: details._worker is None)
        assert details.editor.toPlainText() == ''
        assert '完整' in details.summary.text()
    finally:
        details.reject()
        assert wait_orphans()


def test_receipt_readonly_surfaces_mark_hidden_characters_while_copy_and_editor_preserve_raw(og_tmp):
    from PySide6.QtCore import Qt

    marks = '\u202e\u200b\u2060'
    raw = 'https://x.com/alice/likes?name=movie' + marks + '4pm.exe\r\n'
    source = og_tmp / ('movie' + marks + '4pm.exe.txt')
    source.write_bytes(raw.encode('utf-8'))
    bulk = BulkQueue(og_tmp / 'bulk.db')
    batch = bulk.import_file(source, receipt=True)
    store = ReceiptStore(bulk)
    problem = store.page_problems(batch['id'])['rows'][0]
    with bulk._connection() as connection:
        connection.execute('UPDATE bulk_receipt_problems SET reason=?,token=? WHERE id=?',
                           ('bad ' + marks + 'filename', raw.rstrip('\r\n'), problem['id']))
    details = ReceiptDetailsDialog(bulk, batch['id'])
    details.show()
    try:
        assert pump(lambda: details.table.rowCount() == 1 and details._worker is None)
        assert not any(mark in details.files.itemText(0) for mark in marks)
        for role in (Qt.DisplayRole, Qt.ToolTipRole, Qt.AccessibleTextRole):
            assert not any(mark in str(details.table.item(0, 3).data(role)) for mark in marks)
        details.table.selectRow(0)
        details._read()
        assert pump(lambda: details._worker is None)
        assert not any(mark in details.original.toPlainText() for mark in marks)
        details.copy.click()
        assert QApplication.clipboard().text() == raw
        assert details.editor.toPlainText() == raw.rstrip('\r\n')
        assert source.read_bytes() == raw.encode('utf-8')
    finally:
        details.reject()
        assert wait_orphans()


@pytest.mark.parametrize('change', ['unchanged', 'aba', 'failure'])
def test_filtered_backend_text_consumes_only_its_current_original_source_after_real_receipt(
        og_tmp, fresh_appdata, monkeypatch, change):
    from cozone.gui.input_controller import StartIntent

    settings = Settings(out_dir=str(og_tmp / 'downloads'), restore_tasks=False, check_updates=False,
                        auto_update_kernel=False, health_probe=False, use_system_proxy=False,
                        watch_clipboard=False, autostart=False, max_tasks=0)
    window = MainWindow(settings)
    window.sched.set_paused(True)
    backend = '\n'.join(f'https://x.com/filter_fixture/status/{i + 100}' for i in range(205))
    remaining = 'https://unsupported.fixture/page'
    original_source = backend + '\n' + remaining
    entered, unblock = threading.Event(), threading.Event()
    original = window._bulk_store._check_source
    def blocked(batch):
        entered.set()
        unblock.wait(3)
        if change == 'failure':
            raise ValueError('synthetic filtered source failure')
        return original(batch)
    monkeypatch.setattr(window._bulk_store, '_check_source', blocked)
    window.show()
    try:
        window.input.setPlainText(original_source)
        controller = window._input_controller_obj()
        intent = StartIntent('filtered-intent', window._input_snapshot(), 'start', (), time.monotonic() + 30)
        controller._intent = intent
        assert window._bulk_add_text(backend, force=True, intent_id=intent.id,
                                     source_text=original_source, remaining_text=remaining)
        assert pump(entered.is_set) and window.input.toPlainText() == original_source
        if change == 'aba':
            window.input.setPlainText('edited')
            window.input.setPlainText(original_source)
        unblock.set()
        assert pump(lambda: window._bulk_dialog._import_worker is None)
        batch = window._bulk_store.list_batches()[0]
        assert batch['accepted'] == (0 if change == 'failure' else 205)
        assert batch['status'] == ('failed' if change == 'failure' else 'paused')
        assert window.input.toPlainText() == (remaining if change == 'unchanged' else original_source)
        assert not window._bulk_dispatcher.task_ids
    finally:
        unblock.set()
        window._shutdown()
        window.hide()
        assert wait_orphans()


def test_receipt_keyboard_tab_and_shift_tab_reach_actions_without_mutating_or_submitting(og_tmp):
    import sys

    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    bulk = BulkQueue(og_tmp / 'bulk.db')
    batch = bulk.import_text('https://x.com/alice/likes', receipt=True)
    details = ReceiptDetailsDialog(bulk, batch['id'])
    results = []
    details.correction_received.connect(results.append)
    details.resize(1000, 480)
    details.show()
    try:
        assert pump(lambda: details.table.rowCount() == 1 and details._worker is None)
        details.table.selectRow(0)
        details.read.click()
        assert pump(lambda: details._worker is None and details.original.toPlainText())
        raw_edit = 'https://x.com/keyboard_fixture/status/123?name=a\tb'
        details.editor.setPlainText(raw_edit)
        chain = [details.table, details.read, details.copy, details.export, details.original,
                 details.editor, details.submit, details.cancel, details.close_button]
        assert details.width() == 1000 and details.height() == 480
        for control in chain:
            assert not control.visibleRegion().isEmpty(), (control, control.geometry())
            assert control.visibleRegion().boundingRect() == control.rect(), (control, control.visibleRegion(), control.rect())
        details.table.setFocus()
        assert pump(lambda: QApplication.focusWidget() is details.table)
        for expected in chain[1:]:
            QTest.keyClick(QApplication.focusWidget(), Qt.Key_Tab)
            assert QApplication.focusWidget() is expected, (expected, QApplication.focusWidget())
        for expected in reversed(chain[:-1]):
            QTest.keyClick(QApplication.focusWidget(), Qt.Key_Backtab, Qt.ShiftModifier)
            assert QApplication.focusWidget() is expected, (expected, QApplication.focusWidget())
        assert results == [] and details.editor.toPlainText() == raw_edit
        assert len(bulk.list_batches()) == 1 and bulk.claim(20) == []
    finally:
        body_failed = sys.exc_info()[0] is not None
        try:
            # The widget overload leaves Qt's last Shift modifier behind. Release it on the live window.
            QTest.keyRelease(details.windowHandle(), Qt.Key_Shift, Qt.NoModifier)
            modifiers_after_cleanup = QApplication.keyboardModifiers()
        except Exception:
            if not body_failed:
                raise
        finally:
            details.reject()
            assert wait_orphans()
        if not body_failed:
            assert modifiers_after_cleanup == Qt.NoModifier
