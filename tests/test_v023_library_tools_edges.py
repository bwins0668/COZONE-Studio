"""Real organize-worker start faults must preserve physical ownership and committed receipts."""
import threading
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QImage

from cozone.core.library import Library
from cozone.gui import library_organize as LO
from cozone.gui.qthreads import wait_orphans
from tests.test_v023_library_query import app as _app, alive, until

app = _app


@pytest.fixture
def organize_world(app, fresh_appdata, og_tmp):
    lib = Library(og_tmp / 'organize.db')
    root = og_tmp / 'downloads'
    path = root / 'instagram/owned/20261113_ORIGINAL_1.png'
    path.parent.mkdir(parents=True)
    image = QImage(2, 2, QImage.Format_RGB32)
    image.fill(Qt.red)
    assert image.save(str(path))
    added = lib.add_file(path, root=root)
    assert added and added['new_item']
    rows = lib.search()
    worker_gate = threading.Event()
    workers = []
    widget = LO.LibraryOrganizeDialog(lib, rows=rows, label='original owned row')
    widget.show()
    try:
        assert until(lambda: not widget.busy and widget.scope is not None), 'real scope capture did not finish'
        assert widget.scope.count == 1
        yield SimpleNamespace(lib=lib, root=root, widget=widget, gate=worker_gate, workers=workers,
                              item_id=rows[0]['id'])
    finally:
        worker_gate.set()
        try:
            widget.shutdown()
            widget.hide()
            assert until(lambda: not any(alive(t) for t in workers)), 'original organize worker did not finish'
            for thread in workers:
                try:
                    assert thread.wait(5000)
                except RuntimeError:
                    pass
            assert wait_orphans(5000), 'owned organize orphan did not finish'
        finally:
            widget.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            lib.close()


@pytest.mark.parametrize('boundary', ['before-start', 'operation-entered', 'thread-finished'])
def test_start_fault_does_not_drop_a_real_organize_worker_or_lose_its_actual_commit(
        organize_world, monkeypatch, boundary):
    env = organize_world
    widget = env.widget
    entered, physically_finished = threading.Event(), threading.Event()
    real_organize, real_start = env.lib.organize_scope, LO.OpWorker.start
    receipts, direct_results, starts, applied = [], [], [], []
    widget.applied.connect(applied.append)

    def organize(*args, **kwargs):
        entered.set()
        if boundary == 'operation-entered' and not env.gate.wait(10):
            raise RuntimeError('test did not release the actual organize operation')
        receipt = real_organize(*args, **kwargs)  # Actual BEGIN/SQL/commit; no fake receipt.
        receipts.append(receipt)
        return receipt

    def start(worker):
        env.workers.append(worker)
        # The capture worker already finished before this method was installed.
        if len(env.workers) > 1:
            return real_start(worker)
        worker.done.connect(lambda result, error: direct_results.append((result, error)), Qt.DirectConnection)
        worker.finished.connect(physically_finished.set, Qt.DirectConnection)
        if boundary == 'before-start':
            raise RuntimeError('injected before start')
        real_start(worker)
        starts.append(worker)
        if boundary == 'operation-entered':
            assert entered.wait(5), 'the original real operation never entered'
        else:
            assert physically_finished.wait(5), 'the original real thread never finished'
            assert worker.wait(5000), 'the finished original QThread did not join'
        # GUI callbacks are still queued: no QApplication.processEvents/loop has run here.
        raise RuntimeError('injected after actual start')

    monkeypatch.setattr(env.lib, 'organize_scope', organize)
    monkeypatch.setattr(LO.OpWorker, 'start', start)
    widget.add_edit.setText('StartOwned')
    before_revision = env.lib.revision
    returned = widget.apply_changes()

    if boundary == 'before-start':
        assert returned is False and not widget.busy and widget._worker is None
        assert starts == [] and receipts == [] and direct_results == [] and not entered.is_set()
        assert env.lib.revision == before_revision and env.lib.tags_of(env.item_id) == []
        assert widget.apply_button.isEnabled() and '未能开始' in widget.status.text()
        return

    original = env.workers[0]
    held = dict(busy=widget.busy, original_owner=widget._worker is original,
                operation_entered=entered.is_set(), physically_finished=physically_finished.is_set())
    second = widget.apply_changes()
    started_workers = len(env.workers)
    env.gate.set()
    assert until(lambda: not widget.busy and not any(alive(t) for t in env.workers)), 'real operations did not settle'
    actual_tags = env.lib.tags_of(env.item_id)
    evidence = dict(held=held, second_return=second, worker_count=started_workers,
                    tags=actual_tags, status=widget.status.text(), receipt_count=len(receipts))
    assert held['busy'] and held['original_owner'] and held['operation_entered'], evidence
    if boundary == 'thread-finished':
        assert held['physically_finished'], evidence
    assert second is False and started_workers == 1, evidence
    assert len(receipts) == 1 and receipts[0].committed and receipts[0].changed == 1, evidence
    assert len(direct_results) == 1 and direct_results[0][1] is None
    assert direct_results[0][0].value is receipts[0], 'the actual worker result contains the actual core receipt'
    assert applied == receipts and actual_tags == ['StartOwned']
    assert env.lib.revision == before_revision + 1
    assert '整理已保存' in widget.status.text() and '未能开始' not in widget.status.text(), evidence
