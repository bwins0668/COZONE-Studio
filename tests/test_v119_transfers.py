"""Regression coverage for the transfer queue, batch cleanup and recovery."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QItemSelectionModel, QObject, QPersistentModelIndex, Qt, Signal

from cozone.core.bulk_queue import BulkQueue
from cozone.core.models import TaskSpec
from cozone.core.task_state import DONE, PAUSED, QUEUED, TaskState
from cozone.gui.studio.page_transfers import TransfersPage
from cozone.gui.studio.queue_persistence import merge_base_and_delta
from tests import qt_helpers


class _Host(QObject):
    tasks_updated = Signal()
    status_changed = Signal()
    bulk_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self, root):
        super().__init__()
        self.s = SimpleNamespace(out_dir=str(root))
        self.sched = SimpleNamespace(tasks={}, paused=False, paused_platforms=dict)
        self._bulk_store = None
        self.bulk_batches = list
        self.mark_tasks_dirty = Mock()


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def page(app, tmp_path):
    host = _Host(tmp_path)
    widget = TransfersPage(host)
    try:
        yield widget
    finally:
        widget.shutdown()
        widget.close()
        widget.deleteLater()
        qt_helpers.flush_deferred_deletes()


def _populate(page, count):
    tasks = {}
    for i in range(count):
        tid = f"item{i:02d}"
        spec = TaskSpec(id=tid, platform="youtube", kind="video", url=f"https://example.org/{tid}",
                        out_dir=page._host.s.out_dir)
        tasks[tid] = TaskState(spec, status=QUEUED, order=i, cur_name=("even" if i % 2 == 0 else "odd") + tid)
    page._host.sched.tasks = tasks
    page.refresh()
    return list(tasks.values())


def test_clear_finished_preserves_paused_batches_with_pending_downloads(page, tmp_path):
    with BulkQueue(tmp_path / "batches.sqlite3") as store:
        paused = store.import_text("https://x.com/demo/status/123456789")["id"]
        store.pause_batch(paused)
        canceled = store.import_text("https://x.com/demo/status/123456790")["id"]
        store.cancel_batch(canceled)
        assert store.get_batch(paused)["pending"] == 1
        page._host.bulk_batches = store.list_batches
        page._host.delete_bulk_batches = lambda ids: (sum(store.delete_batch(bid) for bid in ids), 0)
        page._clear_finished_bulk()
        assert store.get_batch(canceled) is None
        assert store.get_batch(paused)["status"] == "paused"
        store.resume_batch(paused)
        assert store.get_batch(paused)["pending"] == 1


def _record(tid, status=QUEUED, url="https://example.org/a"):
    return {"status": status, "spec": {"id": tid, "platform": "youtube", "kind": "video", "url": url}}


@pytest.mark.parametrize("reverse", [False, True])
def test_delta_replaces_old_status_before_deduplicating_new_tasks(reverse):
    old = _record("previous", PAUSED)
    finished = _record("previous", DONE)
    next_task = _record("new")
    delta = [finished, next_task]
    rows, added = merge_base_and_delta([old], delta[::-1] if reverse else delta)
    assert rows == [finished, next_task]
    assert added == 1


def test_delta_rebound_url_dedupes_against_latest_active_task():
    original = _record("previous")
    rebound = _record("previous", url="https://example.org/b")
    old_url = _record("new-a")
    duplicate = _record("new-b", url="https://example.org/b")
    rows, added = merge_base_and_delta([original], [old_url, duplicate, rebound])
    assert rows == [rebound, old_url]
    assert added == 1


def test_delta_does_not_collapse_a_transfer_with_saved_progress():
    original = _record("one")
    interrupted = dict(_record("two"), bytes_done=75000, interrupted=True)
    rows, added = merge_base_and_delta([original], [interrupted])
    assert rows == [original, interrupted]
    assert added == 1


def test_selection_toolbar_follows_filters_and_subpages(page):
    _populate(page, 4)
    page._select_all_tasks()
    assert not page.bulk_bar.isHidden()
    page.switch_sub("bulk")
    assert page.bulk_bar.isHidden()
    page.switch_sub("queue")
    assert not page.bulk_bar.isHidden()
    page.search_box.setText("missing")
    assert page.model.rowCount() == 0
    assert page._selected_tasks() == []
    assert page.bulk_bar.isHidden()
    assert page.select_all_btn.text() == "全选"


def test_filter_reset_preserves_only_visible_selection_and_current_task(page):
    tasks = _populate(page, 40)
    selection = page.list_view.selectionModel()
    selection.select(page.model.index(1, 0), QItemSelectionModel.Select)
    selection.setCurrentIndex(page.model.index(2, 0), QItemSelectionModel.Select)
    page.search_box.setText("even")
    assert page.model.rowCount() == 20
    assert page._selected_tasks() == [tasks[2]]
    assert page.list_view.currentIndex().data(Qt.UserRole) is tasks[2]
    assert page.sel_count_lbl.text() == "已选中 1 个任务"
    page.search_box.clear()
    assert page._selected_tasks() == [tasks[2]]


def test_model_reorder_does_not_swap_persistent_task_identity(page):
    tasks = _populate(page, 4)
    refs = [QPersistentModelIndex(page.model.index(i, 0)) for i in range(4)]
    selection = page.list_view.selectionModel()
    selection.select(page.model.index(1, 0), QItemSelectionModel.Select)
    selection.setCurrentIndex(page.model.index(3, 0), QItemSelectionModel.Select)
    for i, task in enumerate(tasks):
        task.order = (i + 1) % 4
    page.refresh()
    assert [ref.data(Qt.UserRole).id for ref in refs] == [task.id for task in tasks]
    assert {task.id for task in page._selected_tasks()} == {tasks[1].id, tasks[3].id}
    assert page.list_view.currentIndex().data(Qt.UserRole) is tasks[3]


@pytest.mark.parametrize("front", [True, False])
def test_priority_changes_in_one_call_in_visible_order_and_skips_paused(page, front):
    tasks = _populate(page, 5)
    tasks[2].status = PAUSED
    page.refresh()
    ids = [tasks[1].id, tasks[3].id]
    move = Mock(return_value=ids)
    page._host.sched.move_to_front = page._host.sched.move_to_back = move
    toasts = []
    page._host.toast_requested.connect(toasts.append)
    for i in (3, 2, 1):
        page._toggle_index_selection(page.model.index(i, 0))
    page.refresh = Mock(wraps=page.refresh)
    (page._prioritize_selected_front if front else page._prioritize_selected_back)()
    move.assert_called_once_with(ids)
    page._host.mark_tasks_dirty.assert_called_once_with()
    page.refresh.assert_called_once_with()
    assert len(toasts) == 1 and "2 项" in toasts[0]
