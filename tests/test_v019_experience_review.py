"""Independent GUI cross-review: actual FnWorker protocol and receipt ownership."""
import threading
import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core.input_analysis import AdmissionItem, AdmissionReceipt, SourceRef
from cozone.core.models import TaskSpec
from cozone.core.settings import Settings
from cozone.core import scheduler as S
from cozone.gui import input_experience as IE
from cozone.gui.main_window import MainWindow
from cozone.gui.qthreads import FnWorker, release
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def pump(condition, seconds=3):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        QApplication.processEvents()
        if condition():
            return True
        time.sleep(.005)
    return bool(condition())


@pytest.fixture
def window(fresh_appdata, og_tmp):
    settings = Settings.load()
    settings.out_dir = str(og_tmp / "downloads")
    settings.restore_tasks = settings.check_updates = settings.auto_update_kernel = False
    settings.health_probe = settings.autostart = False
    settings.sub_auto_hours = 0
    made = MainWindow(settings)
    made.sched.set_paused(True)
    yield made
    made._experience_cancel_worker = None
    made._shutdown()
    made.hide()
    made.deleteLater()
    qt_helpers.flush_deferred_deletes()


def admit(window, intent="first", suffix="123"):
    spec = TaskSpec(f"https://x.com/example/status/{suffix}", "x", "single", window.s.out_dir)
    state = window.sched.try_add(spec, intent_id=intent)
    receipt = AdmissionReceipt(intent, (AdmissionItem("one", SourceRef("input"), spec.url,
                              "added", task_id=state.id),), (state.id,))
    window._input_controller_obj().receipt = receipt
    window._input_receipt_received(receipt)
    return state, receipt


def test_real_receipt_cancel_button_uses_callable_stop_protocol(window, monkeypatch):
    state, receipt = admit(window)
    outcomes = []
    def make(fn):
        worker = FnWorker(fn)
        worker.done.connect(lambda result, error: outcomes.append((result, error)))
        return worker
    monkeypatch.setattr(IE, "FnWorker", make)
    window.input_experience.cancel_tasks.click()
    assert pump(lambda: bool(outcomes) and window._experience_cancel_worker is None)
    assert outcomes[-1][1] is None, outcomes
    assert state.status == S.CANCELED and state.canceled
    assert "1" in window._experience_action_note


def test_close_with_real_pending_worker_is_nonblocking_and_ignores_late_result(window):
    state, receipt = admit(window)
    entered, unblock = threading.Event(), threading.Event()
    def pending(stop):
        entered.set()
        unblock.wait(3)
        return receipt.intent_id, (state.id,)
    worker = FnWorker(pending)
    worker.done.connect(window._input_receipt_cancelled)
    window._experience_cancel_worker = worker
    worker.start()
    release(worker)
    assert entered.wait(1)
    before_note = window._experience_action_note
    try:
        started = time.perf_counter()
        window._close_input_experience()
        assert time.perf_counter() - started < .2
        assert worker.cancelled
    finally:
        unblock.set()
        assert pump(lambda: window._experience_cancel_worker is None)
    assert window._experience_action_note == before_note
    assert window._experience_closed


def test_late_cancel_result_from_previous_receipt_never_changes_new_receipt(window):
    previous, old_receipt = admit(window)
    current, new_receipt = admit(window, "second", "456")
    window._input_receipt_cancelled((old_receipt.intent_id, (previous.id,)), None)
    assert window._experience_receipt is new_receipt
    assert window._experience_action_note == ""
    assert current.status == S.QUEUED and not current.canceled


def test_real_saved_file_signal_refuses_same_id_replacement_before_delivery(window, og_tmp, monkeypatch):
    state, receipt = admit(window)
    saved = og_tmp / "actual-synthetic-result.jpg"
    saved.write_bytes(b"\xff\xd8synthetic image bytes")
    # Use the actual background-hook entry. The indexer is irrelevant to receipt delivery.
    with monkeypatch.context() as patch:
        patch.setattr(window, "_indexer", None)
        window._on_file_saved(state, "ok", str(saved))
    replacement = S.TaskState(state.spec)
    replacement._input_intent_id = "replacement-intent"
    with window.sched._lock:
        window.sched.tasks[state.id] = replacement
    QApplication.processEvents()
    assert window._experience_receipt is receipt
    assert window._experience_saved_path == ""
    assert not window.input_experience.open_result.isEnabled()


def test_actual_bulk_dto_rejection_count_is_shown_with_its_url_unit(window):
    # This is the actual mw_input adapter shape, not a hand-normalized rejected_urls DTO.
    window._input_bulk_receipt(dict(intent_id="file-operation", receipt_id="batch-test", state="partial", file_results=(),
                                    accepted=2, duplicates=0, rejected=1, invalid_records=1, undecided=0))
    text = window.input_experience.summary.text()
    assert "已接收 2 个链接" in text and "问题记录 1 条" in text
    assert "暂不能接收 1 个链接" in text


@pytest.mark.parametrize("state,phrase", [("timeout", "超时"), ("error", "无法")])
def test_path_failure_ui_distinguishes_unknown_and_offers_repair(window, state, phrase):
    from cozone.core.path_preview import ProbeResult, describe_path
    generation = window._experience_path_generation
    result = ProbeResult("fake", generation, describe_path(window.s.out_dir), state=state)
    window._input_path_result(result)
    text = window.input_experience.path_note.text()
    assert phrase in text and "未知" in text
    assert "重新检查" in text and "修改位置" in text


def test_failed_settings_dialog_does_not_commit_path_to_panel_or_queued_running_specs(window, og_tmp, monkeypatch):
    from cozone.gui import mw_dialogs, settings_dialog
    queued, receipt = admit(window)
    running, _ = admit(window, "running", "456")
    running.status, running.started = S.RUNNING, 123
    before = (window.s.out_dir, queued.spec.out_dir, running.spec.out_dir, window.input_experience.path.text())
    hooks, warnings = [], []
    real_hook = window._input_settings_committed
    def hook(*args, **kwargs):
        hooks.append(1)
        return real_hook(*args, **kwargs)
    monkeypatch.setattr(window, "_input_settings_committed", hook)
    monkeypatch.setattr(settings_dialog.QMessageBox, "warning", lambda *a, **k: warnings.append(a[2]))
    attempted = []
    class Dialog(settings_dialog.SettingsDialog):
        def exec(self):
            self.out.setText(str(og_tmp / "new-location"))
            self._save()
            attempted.append(self.out.text())
            return self.result()
    monkeypatch.setattr(mw_dialogs, "SettingsDialog", Dialog)
    def denied():
        raise OSError(13, "synthetic settings denied")
    monkeypatch.setattr(window.s, "save", denied)
    assert window._open_settings_tab("general") is False
    assert warnings and attempted and not hooks
    assert (window.s.out_dir, queued.spec.out_dir, running.spec.out_dir, window.input_experience.path.text()) == before
    running.status = S.QUEUED


def test_existing_held_bulk_suppresses_first_use_before_summary_arrives(fresh_appdata, og_tmp, monkeypatch):
    from cozone.core.bulk_queue import BulkQueue
    from cozone.core.bulk_dispatch import BulkDispatcher
    from cozone.core.settings import app_dir
    settings = Settings.load()
    assert settings.onboarding_state == "pending"
    settings.out_dir = str(og_tmp / "downloads")
    settings.restore_tasks = settings.check_updates = settings.auto_update_kernel = False
    settings.health_probe = settings.autostart = False
    settings.sub_auto_hours = 0
    store = BulkQueue(app_dir() / "bulk_queue.db")
    store.import_text("https://x.com/example/status/789")
    # The initial worker summary can arrive later than the 50ms coach timer.
    monkeypatch.setattr(BulkDispatcher, "_report", lambda self: None)
    made = MainWindow(settings)
    made.sched.set_paused(True)
    try:
        assert made._bulk_held, "The synchronous startup already knows this is restored work"
        made._refresh_input_coach()
        assert made.input_experience.coach.isHidden()
    finally:
        made._shutdown()
        made.hide()
        made.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_receipt_destination_survives_real_background_task_withdrawal(window, monkeypatch):
    state, receipt = admit(window)
    entered, removed = threading.Event(), threading.Event()
    original = type(window.sched.tasks).__contains__
    fired = []
    def contains(mapping, key):
        found = original(mapping, key)
        if mapping is window.sched.tasks and key == state.id and found and not fired:
            fired.append(True)
            entered.set()
            assert removed.wait(2)
        return found
    def withdraw():
        if entered.wait(2):
            window.sched.withdraw_queued({state.id: state}, intent_id=receipt.intent_id)
            removed.set()
    monkeypatch.setattr(type(window.sched.tasks), "__contains__", contains)
    worker = threading.Thread(target=withdraw)
    worker.start()
    try:
        context = window._input_destination_context()
        assert context[0] == window.s.out_dir
    finally:
        # A safe snapshot implementation never enters the membership seam at all.
        entered.set()
        worker.join(3)
        assert not worker.is_alive()
