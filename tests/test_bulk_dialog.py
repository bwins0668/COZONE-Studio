"""Bulk management keeps bounded pages and runs imports/queries off the GUI thread, with safe cancellation."""
from __future__ import annotations

import copy
import threading
import time

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from cozone.gui import qthreads
from cozone.gui import bulk_dialog as UI
from cozone.gui.bulk_dialog import BulkDialog, PAGE_SIZE
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def pump(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


class Store:
    """A million logical rows, generated only when the dialog asks for one bounded page."""

    def __init__(self):
        self.batches = [{"id": "one", "name": "大批链接", "status": "ready", "accepted": 1_000_000,
                         "counts": {"pending": 999_995, "claimed": 2, "done": 0, "failed": 3, "canceled": 0}}]
        self.queries = []
        self.thread_ids = []
        self.imports = []
        self.import_status = "ready"
        self.import_error = False
        self.import_gate = None
        self.query_gate = None
        self.entered = threading.Event()
        self.canceled = False

    def list_batches(self, limit=100, offset=0):
        self.thread_ids.append(threading.get_ident())
        if self.query_gate is not None:
            self.entered.set()
            self.query_gate.wait(3)
        return copy.deepcopy(self.batches[offset:offset + limit])

    def get_batch(self, batch_id):
        return next((copy.deepcopy(b) for b in self.batches if b["id"] == batch_id), None)

    def counts(self, batch_id=None):
        return self.get_batch(batch_id)["counts"]

    def page_items(self, batch_id, *, status=None, limit=100, offset=0, platform=None):
        self.thread_ids.append(threading.get_ident())
        self.queries.append((batch_id, status, limit, offset))
        assert limit == PAGE_SIZE and platform in (None, "x")
        counts = self.counts(batch_id)
        total = counts.get(status, 0) if status else sum(counts.values())
        return [{"id": i + 1, "url": f"https://x.com/{batch_id}/status/{i + 1}", "status": status or "pending",
                 "platform": "x", "error": "需要登录：请更新 Instagram 登录" if status == "failed" else ""}
                for i in range(offset, min(total, offset + limit))]

    def platform_counts(self, batch_id):
        return {"x": {k: v for k, v in self.counts(batch_id).items() if v}}

    def platform_holds(self, batch_id=None):
        return {}

    def import_text(self, text, template=None, *, name="", cancel=None, progress=None, halt=None):
        return self._import("text", text, template, name, cancel, progress)

    def import_file(self, path, template=None, *, name="", cancel=None, progress=None, halt=None):
        return self._import("file", path, template, name, cancel, progress)

    def _import(self, kind, source, template, name, cancel, progress):
        self.thread_ids.append(threading.get_ident())
        self.imports.append((kind, source, template, name))
        self.entered.set()
        progress({"status": "importing", "scanned": 4, "accepted": 2, "duplicates": 1, "invalid": 1, "total": 2})
        if self.import_gate is not None:
            while not self.import_gate.wait(0.005):
                if cancel():
                    self.canceled = True
                    break
        if self.import_error:
            raise OSError("无法读取链接文件")
        batch = {"id": "new", "name": name, "status": "canceled" if self.canceled else self.import_status,
                 "scanned": 4, "accepted": 2, "duplicates": 1, "invalid": 1,
                 "counts": {"pending": 2, "claimed": 0, "done": 0, "failed": 0, "canceled": 0}}
        if batch["status"] == "failed":
            batch["error"] = "文件超过允许的行数"
        self.batches.insert(0, batch)
        return batch


@pytest.fixture
def make_dialog(fresh_appdata):                     # (v0.16: the window keeps bulk/* in ui_state.ini)
    dialogs = []
    stores = []

    def make(store=None, **kwargs):
        store = store or Store()
        dialog = BulkDialog(store, **kwargs)
        dialogs.append(dialog)
        stores.append(store)
        return dialog, store

    yield make
    for store in stores:
        for name in ("query_gate", "import_gate"):
            gate = getattr(store, name, None)
            if gate is not None:
                gate.set()
    for dialog in dialogs:
        dialog.shutdown()
        dialog.close()
        dialog.deleteLater()
    pump(lambda: qthreads.orphans() == 0)
    qt_helpers.flush_deferred_deletes()


def test_a_million_stored_tasks_only_load_one_hundred_rows_and_queries_run_off_thread(make_dialog):
    dialog, store = make_dialog()
    assert dialog.wait_idle()
    assert dialog.item_table.rowCount() == PAGE_SIZE and len(dialog._items) == PAGE_SIZE
    assert store.queries == [("one", None, PAGE_SIZE, 0)]
    assert set(store.thread_ids) != {threading.get_ident()} and threading.get_ident() not in store.thread_ids
    assert "1,000,000" in dialog.item_page_label.text()
    dialog.item_next.click()
    assert dialog.wait_idle()
    assert store.queries[-1] == ("one", None, PAGE_SIZE, PAGE_SIZE)
    assert dialog.item_table.item(0, 1).text().endswith("/101")
    assert dialog.item_table.item(0, 0).text() == "X / Twitter"
    assert dialog.item_table.rowCount() == PAGE_SIZE
    dialog.item_prev.click()
    assert dialog.wait_idle() and store.queries[-1][-1] == 0


def test_filtering_resets_the_page_and_keeps_login_failure_reasons_visible(make_dialog):
    dialog, store = make_dialog()
    assert dialog.wait_idle()
    dialog.item_next.click()
    assert dialog.wait_idle()
    dialog.status_filter.setCurrentIndex(dialog.status_filter.findData("failed"))
    assert dialog.wait_idle()
    assert store.queries[-1] == ("one", "failed", PAGE_SIZE, 0)
    assert dialog.item_table.rowCount() == 3 and not dialog.item_next.isEnabled()
    assert dialog.item_table.item(0, 2).text() == "失败"
    assert "需要登录" in dialog.item_table.item(0, 3).text()
    assert dialog.item_table.item(0, 3).toolTip() == dialog.item_table.item(0, 3).text()


def test_batch_controls_only_request_the_owner_to_update_the_shared_queue(make_dialog, monkeypatch):
    dialog, store = make_dialog()
    monkeypatch.setattr(UI.QMessageBox, "question", lambda *args: UI.QMessageBox.Yes)   # (取消这批 asks first)
    assert dialog.wait_idle()
    actions = []
    dialog.batch_action.connect(lambda batch_id, action: actions.append((batch_id, action)))
    assert dialog.pause_btn.isEnabled() and dialog.cancel_btn.isEnabled() and dialog.retry_btn.isEnabled()
    assert not dialog.resume_btn.isEnabled()
    dialog.pause_btn.click()
    store.batches[0]["status"] = "paused"
    dialog.refresh()
    assert dialog.wait_idle() and dialog.resume_btn.isEnabled() and not dialog.pause_btn.isEnabled()
    dialog.resume_btn.click()
    dialog.cancel_btn.click()
    dialog.retry_btn.click()
    assert actions == [("one", "pause"), ("one", "resume"), ("one", "cancel"), ("one", "retry")]


@pytest.mark.parametrize("status", ["ready", "paused"])
def test_completed_import_passes_a_settings_snapshot_and_notifies_the_dispatcher(make_dialog, status):
    template = {"platforms": {"x": {"out_dir": "isolated", "options": {"captions": True}}}}
    dialog, store = make_dialog(task_defaults=lambda: template)
    assert dialog.wait_idle()
    store.import_status = status
    imported, changed = [], []
    dialog.import_finished.connect(imported.append)
    dialog.changed.connect(lambda: changed.append(True))
    assert dialog.import_text("https://x.com/u/status/1", label="我的链接")
    template["platforms"]["x"]["out_dir"] = "changed after the click"
    assert dialog.wait_idle()
    assert imported == ["new"] and changed == [True]
    assert store.imports[0][2]["platforms"]["x"]["out_dir"] == "isolated"
    assert store.imports[0][3] == "我的链接" and dialog._batch_id == "new"
    assert "整理完成" in dialog.progress_label.text() and "重复 1" in dialog.progress_label.text()


@pytest.mark.parametrize("suffix", [".txt", ".csv"])
def test_file_import_uses_the_file_backend_and_displays_its_name(make_dialog, og_tmp, suffix):
    dialog, store = make_dialog()
    assert dialog.wait_idle()
    path = og_tmp / ("链接" + suffix)
    path.write_text("https://x.com/u/status/1\n", encoding="utf-8")
    assert dialog.import_file(path) and dialog.wait_idle()
    assert store.imports[0][0:2] == ("file", str(path)) and store.imports[0][3] == path.name


def test_import_is_cancelable_without_freezing_the_ui_or_dispatching_partial_results(make_dialog):
    dialog, store = make_dialog()
    assert dialog.wait_idle()
    store.import_gate = threading.Event()
    store.entered.clear()
    dispatched = []
    dialog.changed.connect(lambda: dispatched.append(True))
    assert dialog.import_text("many links")
    assert pump(store.entered.is_set)
    responsive = []
    QTimer.singleShot(0, lambda: responsive.append(True))
    assert pump(lambda: bool(responsive) and "已读取 4 行" in dialog.progress_label.text())
    assert dialog.progress_bar.minimum() == dialog.progress_bar.maximum() == 0
    assert not dialog.import_text("another import")
    dialog.cancel_import_btn.click()
    assert dialog.wait_idle() and store.canceled
    assert not dispatched and "未开始下载" in dialog.progress_label.text()
    assert dialog.import_btn.isEnabled() and not dialog.cancel_import_btn.isEnabled()


@pytest.mark.parametrize("raises", [False, True])
def test_import_failure_does_not_dispatch_and_preserves_the_reason(make_dialog, raises):
    dialog, store = make_dialog()
    assert dialog.wait_idle()
    store.import_status, store.import_error = "failed", raises
    dispatched = []
    dialog.changed.connect(lambda: dispatched.append(True))
    assert dialog.import_text("links") and dialog.wait_idle()
    assert not dispatched and "整理失败" in dialog.progress_label.text()
    assert ("无法读取链接文件" if raises else "文件超过允许的行数") in dialog.progress_label.text()


def test_esc_only_hides_the_window_and_an_import_goes_on(make_dialog):
    store = Store()
    store.import_gate = threading.Event()
    dialog, _ = make_dialog(store)
    assert dialog.wait_idle()
    dialog.show()
    finished = []
    dialog.import_finished.connect(finished.append)
    assert dialog.import_text("many links")
    assert pump(store.entered.is_set)
    dialog.reject()                                   # Esc / ✕ / 关闭 (v0.16: the import is not canceled)
    assert not dialog.isVisible() and not dialog._closed and dialog._import_worker is not None
    store.import_gate.set()
    assert dialog.wait_idle() and finished == ["new"] and not store.canceled


def test_shutdown_while_a_query_is_busy_detaches_the_worker_without_a_qthread_lifetime_error(make_dialog):
    store = Store()
    store.query_gate = threading.Event()
    dialog, _ = make_dialog(store)
    assert pump(store.entered.is_set)
    dialog.shutdown()
    assert dialog._query_worker is None and dialog._closed
    assert qthreads.orphans() >= 1
    store.query_gate.set()
    assert pump(lambda: qthreads.orphans() == 0)


def test_a_selection_changed_during_a_slow_query_cannot_show_the_old_batch(make_dialog):
    store = Store()
    other = copy.deepcopy(store.batches[0])
    other.update(id="two", name="另一个批次")
    store.batches.append(other)
    store.query_gate = threading.Event()
    dialog, _ = make_dialog(store)
    assert pump(store.entered.is_set)
    dialog.select_batch("two")
    store.query_gate.set()
    assert dialog.wait_idle() and dialog._batch_id == "two"
    assert dialog.item_table.item(0, 1).text().startswith("https://x.com/two/")
    assert dialog.item_table.rowCount() == PAGE_SIZE


def test_the_batch_list_is_paged_and_does_not_offer_an_empty_page_at_an_exact_boundary(make_dialog):
    store = Store()
    seed = store.batches[0]
    store.batches = [{**copy.deepcopy(seed), "id": f"b{i}", "name": f"批次 {i}"} for i in range(101)]
    dialog, _ = make_dialog(store)
    assert dialog.wait_idle() and dialog.batch_table.rowCount() == PAGE_SIZE
    assert dialog.batch_next.isEnabled()
    dialog.batch_next.click()
    assert dialog.wait_idle() and dialog.batch_table.rowCount() == 1 and dialog._batch_id == "b100"
    assert not dialog.batch_next.isEnabled() and dialog.batch_prev.isEnabled()
    store.batches.pop()
    dialog.batch_prev.click()
    assert dialog.wait_idle() and dialog.batch_table.rowCount() == PAGE_SIZE
    assert not dialog.batch_next.isEnabled()


@pytest.mark.parametrize("source_kind", ["text", "csv"])
def test_the_real_queue_imports_a_small_batch_with_approval_pause_and_bounded_pages(make_dialog, og_tmp, source_kind):
    from cozone.core.bulk_queue import BulkQueue

    store = BulkQueue(og_tmp / "bulk.sqlite3")
    dialog, _ = make_dialog(store, task_defaults={"_start_paused": True, "platforms": {"x": {"out_dir": "unused"}}})
    assert dialog.wait_idle()
    imported = []
    dialog.import_finished.connect(imported.append)
    if source_kind == "text":
        assert dialog.import_text("https://x.com/u/status/1\nhttps://x.com/u/status/2\nhttps://x.com/u/status/1")
    else:
        path = og_tmp / "links.csv"
        path.write_text('url,note\nhttps://x.com/u/status/1,"带逗号,的说明"\nhttps://x.com/u/status/2,另一条\n',
                        encoding="utf-8-sig")
        assert dialog.import_file(path)
    assert dialog.wait_idle() and len(imported) == 1
    batch = store.get_batch(imported[0])
    assert batch["status"] == "paused" and batch["accepted"] == 2 and not store.claim(10)
    assert dialog.item_table.rowCount() == 2 and dialog.resume_btn.isEnabled()
    assert "等待确认" in dialog.progress_label.text()


def test_crashed_import_resumes_its_source_and_original_settings(make_dialog, og_tmp, monkeypatch):
    from cozone.core import bulk_queue as BQ

    store = BQ.BulkQueue(og_tmp / "bulk.sqlite3")
    monkeypatch.setattr(BQ, "CHUNK_SIZE", 2)
    flush = store._flush

    def crash(*args):
        flush(*args)
        raise SystemExit("simulate a killed importer after its first checkpoint")

    monkeypatch.setattr(store, "_flush", crash)
    with pytest.raises(SystemExit):
        store.import_text("\n".join(f"https://x.com/u/status/{n}" for n in range(1, 5)),
                          {"_start_paused": True}, name="尚未整理完的链接")
    monkeypatch.setattr(store, "_flush", flush)
    store.recover_claims()
    batch = store.list_batches()[0]
    assert batch["status"] == "interrupted" and batch["accepted"] == 2
    dialog, _ = make_dialog(store, task_defaults=lambda: pytest.fail("resuming must use the saved template"))
    assert dialog.wait_idle() and dialog.resume_import_btn.isEnabled() and dialog.cancel_btn.isEnabled()
    imported = []
    dialog.import_finished.connect(imported.append)
    dialog.resume_import_btn.click()
    assert dialog.wait_idle()
    done = store.get_batch(batch["id"])
    assert done["accepted"] == 4 and done["status"] == "paused"
    assert imported == [batch["id"]] and dialog.item_table.rowCount() == 4


def test_resumed_preparation_cancels_without_dispatch_and_uses_only_resume_arguments(make_dialog, monkeypatch):
    store = Store()
    store.batches[0]["status"] = "interrupted"
    store.import_gate = threading.Event()
    calls = []

    def resume(batch_id, **kwargs):
        calls.append((batch_id, set(kwargs)))
        return store._import("resume", batch_id, None, "中断的批次", kwargs["cancel"], kwargs["progress"])

    monkeypatch.setattr(store, "resume_import", resume, raising=False)
    dialog, _ = make_dialog(store)
    assert dialog.wait_idle()
    dispatched = []
    dialog.changed.connect(lambda: dispatched.append(True))
    dialog.resume_import_btn.click()
    assert pump(store.entered.is_set)
    dialog.cancel_import_btn.click()
    assert dialog.wait_idle() and store.canceled and not dispatched
    assert calls == [("one", {"cancel", "progress", "halt"})]


def test_removing_an_ended_batch_requires_no_claimed_tasks_and_an_explicit_confirmation(make_dialog, monkeypatch):
    dialog, store = make_dialog()
    assert dialog.wait_idle() and not dialog.delete_btn.isEnabled()
    store.batches[0]["status"] = "canceled"
    dialog.refresh()
    assert dialog.wait_idle() and not dialog.delete_btn.isEnabled()
    store.batches[0]["counts"]["claimed"] = 0
    dialog.refresh()
    assert dialog.wait_idle() and dialog.delete_btn.isEnabled()
    actions, prompts = [], []
    dialog.batch_action.connect(lambda batch_id, action: actions.append((batch_id, action)))

    def refuse(*args):
        prompts.append(args[2])
        return UI.QMessageBox.No

    monkeypatch.setattr(UI.QMessageBox, "question", refuse)
    dialog.delete_btn.click()
    assert not actions and "已下载文件和原 TXT / CSV 文件不受影响" in prompts[0]
    monkeypatch.setattr(UI.QMessageBox, "question", lambda *args: UI.QMessageBox.Yes)
    dialog.delete_btn.click()
    assert actions == [("one", "delete")]


def test_a_result_that_arrives_after_the_window_was_deleted_is_dropped(fresh_appdata):
    """v0.16: no slot on ``destroyed``: a window deleted with its owner, without ``shutdown``, drops the query and
    import results that come in afterwards instead of touching its deleted widgets."""
    import shiboken6

    dialog = BulkDialog(Store())
    assert dialog.wait_idle()
    query = qthreads.FnWorker(lambda stop: None)
    imp = UI._ImportWorker(lambda stop, report: None)
    dialog._query_worker, dialog._import_worker = query, imp
    shiboken6.delete(dialog)                          # (deleted with its owner: shutdown never ran)
    assert not shiboken6.isValid(dialog)
    dialog._query_done(query, None, "数据库被占用")
    dialog._import_progress(imp, {"status": "importing", "scanned": 5, "accepted": 4})
    dialog._import_done(imp, {"status": "ready", "id": "one", "accepted": 4}, None)
    assert dialog._query_worker is None and dialog._import_worker is None
    qt_helpers.flush_deferred_deletes()
