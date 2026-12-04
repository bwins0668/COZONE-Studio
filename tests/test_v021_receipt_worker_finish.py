"""Actual QThread barriers: an open receipt view is idle only after result delivery and thread exit."""
import threading
import sys

import pytest

from cozone.core.bulk_queue import BulkQueue
from cozone.gui import receipt_details as RD
from cozone.gui.qthreads import FnWorker, wait_orphans
from tests import qt_helpers
from test_v019_receipt_gui import pump


@pytest.fixture(scope='module', autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def setup_dialog(monkeypatch, og_tmp, *, no_done=False, finish_first=False):
    proceed, entered, delivered = threading.Event(), threading.Event(), threading.Event()
    original_done, original_release = RD.ReceiptDetailsDialog._done, RD.release
    releases, workers = [], []

    class ControlledWorker(FnWorker):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.first = not workers
            workers.append(self)

        def run(self):
            if not self.first:
                return super().run()
            if finish_first or no_done:
                self.test_result = self._fn(lambda: self.cancelled)
                entered.set()
                if no_done:
                    assert proceed.wait(5)
                return
            super().run()  # The real SQLite read and real done signal have completed, but run has not returned.
            entered.set()
            assert proceed.wait(5)

    def seen_done(self, *args, **kwargs):
        try:
            return original_done(self, *args, **kwargs)
        finally:
            delivered.set()

    def tracked_release(worker):
        releases.append(id(worker))
        return original_release(worker)

    monkeypatch.setattr(RD, 'FnWorker', ControlledWorker)
    monkeypatch.setattr(RD.ReceiptDetailsDialog, '_done', seen_done)
    monkeypatch.setattr(RD, 'release', tracked_release)
    bulk = BulkQueue(og_tmp / 'receipt-finish.db')
    batch = bulk.import_text('https://x.com/alice/likes?value=' + 'x' * 3000, receipt=True)
    dialog = RD.ReceiptDetailsDialog(bulk, batch['id'])
    dialog.show()
    return dialog, bulk, workers, releases, entered, delivered, proceed


def test_done_before_finished_does_not_advertise_idle_or_reject_the_next_read(monkeypatch, og_tmp):
    dialog, bulk, workers, releases, entered, delivered, proceed = setup_dialog(monkeypatch, og_tmp)
    try:
        assert pump(lambda: entered.is_set() and delivered.is_set())
        assert workers[0].isRunning()
        assert dialog._worker is workers[0] and bulk._receipt_ui_worker is workers[0], 'view advertised idle before exit'
        proceed.set()
        assert pump(lambda: dialog._worker is None and bulk._receipt_ui_worker is None)
        assert dialog.table.rowCount() == 1
        dialog.table.selectRow(0)
        dialog._read()
        assert pump(lambda: dialog._worker is None and bulk._receipt_ui_worker is None)
        assert dialog.editor.toPlainText() == '' and '完整' in dialog.summary.text()
        assert all(releases.count(id(worker)) == 1 for worker in workers)
    finally:
        proceed.set()
        dialog.reject()
        assert wait_orphans()


def test_finished_before_result_delivery_keeps_the_operation_reserved(monkeypatch, og_tmp):
    dialog, bulk, workers, releases, entered, _delivered, proceed = setup_dialog(
        monkeypatch, og_tmp, finish_first=True)
    try:
        assert pump(lambda: entered.is_set() and workers[0].isFinished())
        assert dialog._worker is workers[0] and bulk._receipt_ui_worker is workers[0]
        workers[0].done.emit(workers[0].test_result, None)  # Deliberately deliver this completed operation's result late.
        assert pump(lambda: dialog._worker is None and bulk._receipt_ui_worker is None)
        assert dialog.table.rowCount() == 1 and releases == [id(workers[0])]
    finally:
        proceed.set()
        dialog.reject()
        assert wait_orphans()


@pytest.mark.parametrize('no_done', [False, True])
def test_close_releases_once_but_keeps_shared_slot_until_actual_thread_exit(monkeypatch, og_tmp, no_done):
    dialog, bulk, workers, releases, entered, delivered, proceed = setup_dialog(
        monkeypatch, og_tmp, no_done=no_done)
    try:
        assert pump(lambda: entered.is_set() and (no_done or delivered.is_set()))
        worker_id = id(workers[0])
        dialog.reject()
        assert dialog._worker is None and bulk._receipt_ui_worker is workers[0]
        assert releases.count(worker_id) == 1
        proceed.set()
        assert pump(lambda: bulk._receipt_ui_worker is None)
        assert wait_orphans() and releases.count(worker_id) == 1
    finally:
        proceed.set()
        dialog.reject()
        assert wait_orphans()


@pytest.mark.parametrize('action', ['close', 'raise'])
def test_result_callback_close_or_exception_cannot_strand_or_double_release_the_worker(monkeypatch, og_tmp, action):
    dialog, bulk, workers, releases, _entered, _delivered, proceed = setup_dialog(monkeypatch, og_tmp)
    errors, completed = [], []
    monkeypatch.setattr(sys, 'excepthook', lambda kind, error, tb: errors.append((kind.__name__, str(error))))
    try:
        proceed.set()
        assert pump(lambda: dialog._worker is None and bulk._receipt_ui_worker is None)
        def callback(result):
            assert result == 'real-worker-result'
            completed.append(result)
            if action == 'close':
                dialog.reject()
            else:
                raise ValueError('owned callback exception')
        assert dialog._job(lambda stop: 'real-worker-result', callback)
        assert pump(lambda: completed and dialog._worker is None and bulk._receipt_ui_worker is None)
        if action == 'raise':
            assert errors == [('ValueError', 'owned callback exception')]
            retried = []
            assert dialog._job(lambda stop: 'retry-after-callback', retried.append)
            assert pump(lambda: retried and dialog._worker is None and bulk._receipt_ui_worker is None)
        else:
            assert dialog._closed and not errors
        assert all(releases.count(id(worker)) == 1 for worker in workers)
    finally:
        proceed.set()
        dialog.reject()
        assert wait_orphans()
