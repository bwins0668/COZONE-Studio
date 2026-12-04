"""Actual local input presentation, first-use recovery boundaries and receipt actions."""
from dataclasses import replace
import json
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from cozone.core.input_analysis import (AdmissionItem, AdmissionReceipt, InputAnalysis, InputCandidate,
                                         InputRow, SourceRef)
from cozone.core.onboarding import should_offer_help
from cozone.core.settings import Settings
from cozone.gui.input_details import InputDetailsPanel
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def candidate(key="one", url="https://x.com/example/status/123"):
    return InputCandidate(key, SourceRef("input", revision=1), url, url, "x", "single")


def test_analysis_details_use_supplied_rows_and_emit_scoped_actions(monkeypatch):
    from cozone.core import router
    monkeypatch.setattr(router, "classify", lambda *_a, **_k: pytest.fail("view classified a URL"))
    monkeypatch.setattr(Settings, "cookie_spec", lambda *_a, **_k: pytest.fail("view read Cookie configuration"))
    panel = InputDetailsPanel()
    seen = []
    panel.resolve_requested.connect(lambda ids: seen.append(("resolve", ids)))
    panel.remove_requested.connect(lambda key: seen.append(("remove", key)))
    panel.copy_requested.connect(lambda text: seen.append(("copy", text)))
    rows = (InputRow(candidate(), "ready", action_codes=("edit", "remove", "copy")),
            InputRow(candidate("two", "https://x.com/example/likes"), "refused", reason="喜欢列表暂不支持",
                     action_codes=("edit", "remove", "copy")),
            InputRow(candidate("three", "https://t.cn/short"), "needs_resolution", reason="目标尚未解析",
                     action_codes=("resolve", "remove", "copy")))
    try:
        panel.set_analysis(InputAnalysis(1, "source-a", rows))
        assert "可加入 1" in panel.summary.text() and panel.rows.rowCount() == 3
        assert panel.toggle.isChecked()
        panel.table.selectRow(2)
        assert panel.resolve.isEnabled()
        panel.resolve.click()
        panel.copy.click()
        panel.table.selectRow(1)
        assert not panel.resolve.isEnabled()
        panel.remove.click()
        assert seen == [("resolve", ("three",)), ("copy", "https://t.cn/short"), ("remove", "two")]
        full = panel.rows.data(panel.rows.index(1, 2), Qt.AccessibleTextRole)
        assert "https://x.com/example/likes" in full and "喜欢列表暂不支持" in full
    finally:
        panel.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_unknown_bulk_quantity_is_not_zero_downloadable_or_physical_line_count():
    panel = InputDetailsPanel()
    try:
        analysis = InputAnalysis(1, "bulk", (), bulk=True, source_count=None, physical_lines=1000000)
        panel.set_analysis(analysis)
        assert "批量输入" in panel.summary.text() and "接收结果" in panel.summary.text()
        assert "0" not in panel.summary.text() and "1,000,000" not in panel.summary.text()
        panel.set_analysis(replace(analysis, source_count=145))
        assert "145" in panel.summary.text() and panel.rows.rowCount() == 0
    finally:
        panel.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_hidden_direction_characters_are_marked_in_view_but_copy_preserves_original():
    panel = InputDetailsPanel()
    raw = "magnet:?xt=bad&dn=movie\u202e4pm.exe\u200b\u2060"
    copied = []
    panel.copy_requested.connect(copied.append)
    try:
        receipt = AdmissionReceipt("unsafe-display", (AdmissionItem("one", SourceRef("input"), raw,
                                                                    "refused", reason="坏链接"),))
        panel.set_receipt(receipt)
        for role in (Qt.DisplayRole, Qt.ToolTipRole, Qt.AccessibleTextRole):
            text = panel.rows.data(panel.rows.index(0, 0), role)
            assert "dn=movie�4pm.exe��" in text
            assert not any(mark in text for mark in ("\u202e", "\u200b", "\u2060"))
        panel.copy.click()
        assert copied == [raw]
    finally:
        panel.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_mode_switch_keeps_summary_and_destructive_actions_with_their_receipt():
    panel = InputDetailsPanel()
    try:
        receipt = AdmissionReceipt("old", (AdmissionItem("one", SourceRef("input"), "https://x.com/old",
                                                          "added", task_id="old-task"),), ("old-task",))
        panel.set_receipt(receipt)
        panel.set_wait_text("旧任务等待保存位置")
        panel.set_analysis(InputAnalysis(2, "new", (InputRow(candidate("new"), "refused", reason="新输入不可用"),)))
        assert "本地识别" in panel.summary.text()
        assert panel.receipt_actions.isHidden() and panel.waits.isHidden()
        panel.receipt_button.click()
        assert "已接收 1 个链接" in panel.summary.text()
        assert not panel.receipt_actions.isHidden() and not panel.waits.isHidden()
        panel.set_pending(True, "正在准备新输入")
        panel.analysis_button.click()
        assert panel.summary.text() == "正在准备新输入"
        panel.set_pending(False)
        assert "本地识别" in panel.summary.text()
    finally:
        panel.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_partial_file_receipt_keeps_url_and_record_units_separate():
    panel = InputDetailsPanel()
    receipt = AdmissionReceipt("file-operation", items=(AdmissionItem("bad", SourceRef("file", "csv", record_index=2),
                                "https://x.com/example/likes", "refused", reason="喜欢列表不支持"),),
                               batch_ids=("batch",), source_id="file", state="partial",
                               totals=(("accepted_urls", 2), ("invalid_records", 1), ("rejected_urls", 1)))
    try:
        panel.set_receipt(receipt)
        assert "已接收 2 个链接" in panel.summary.text()
        assert "问题记录 1 条" in panel.summary.text() and "暂不能接收 1 个链接" in panel.summary.text()
        assert "部分接收" in panel.summary.text() and "加入队列不等于已经保存文件" in panel.summary.text()
        assert not panel.undo.isEnabled() and not panel.open_result.isEnabled()
        assert panel.rows.rowCount() == 1 and panel.rows.receipt
    finally:
        panel.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_details_bound_rows_and_keyboard_buttons_remain_in_scroll_area():
    panel = InputDetailsPanel()
    try:
        rows = tuple(InputRow(candidate(str(i)), "refused", action_codes=("copy",)) for i in range(1000))
        panel.set_analysis(InputAnalysis(1, "large", rows))
        panel.resize(980, 240)
        panel.show()
        panel.activateWindow()
        QTest.qWait(20)
        panel.more_scroll.ensureWidgetVisible(panel.copy)
        qt_helpers.flush_deferred_deletes()
        assert panel.rows.rowCount() == 200
        assert panel.more_scroll.maximumHeight() == 190
        assert panel.copy.focusPolicy() != Qt.NoFocus
        panel.copy.setFocus()
        QTest.qWait(1)
        assert panel.copy.hasFocus()
    finally:
        panel.hide()
        panel.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_real_missing_settings_offer_help_and_saved_dismissal_survives_restart(fresh_appdata):
    settings = Settings.load()
    assert settings.load_origin == "missing" and settings.onboarding_state == "pending"
    assert should_offer_help(settings)
    settings.onboarding_state = "done"
    settings.save()
    reopened = Settings.load()
    assert reopened.load_origin == "main" and not should_offer_help(reopened)


def test_existing_configuration_is_not_a_new_installation(fresh_appdata):
    (fresh_appdata / "settings.json").write_text(json.dumps({"check_updates": False}), encoding="utf-8")
    settings = Settings.load()
    assert settings.load_origin == "main" and settings.onboarding_state == ""
    assert not should_offer_help(settings)


@pytest.mark.parametrize("with_backup", (False, True))
def test_damaged_or_backup_configuration_is_never_first_use(fresh_appdata, with_backup):
    (fresh_appdata / "settings.json").write_text("{ bad settings", encoding="utf-8")
    if with_backup:
        (fresh_appdata / "settings.json.bak").write_text(json.dumps({"onboarding_state": "pending"}), encoding="utf-8")
    settings = Settings.load()
    assert settings.load_origin in ("none", "bak") and not should_offer_help(settings)


def test_restored_work_and_readonly_settings_suppress_help_without_changing_guard(fresh_appdata):
    settings = Settings.load()
    settings.read_only = True
    assert not should_offer_help(settings)
    settings.read_only = False
    assert not should_offer_help(settings, recovery_pending=True)
    assert not should_offer_help(settings, task_count=1)
    assert not should_offer_help(settings, subscription_count=1)
    assert not should_offer_help(settings, bulk_pending=1)
    assert settings.onboarding_state == "pending" and not settings._reset_pending


def test_returning_user_can_keep_manual_help_open_when_a_late_summary_arrives(fresh_appdata, og_tmp):
    from cozone.gui.main_window import MainWindow
    settings = Settings.load()
    settings.onboarding_state = "done"
    settings.out_dir = str(og_tmp / "downloads")
    settings.check_updates = settings.auto_update_kernel = settings.health_probe = settings.autostart = False
    settings.restore_tasks = False
    window = MainWindow(settings)
    window.sched.set_paused(True)
    try:
        window.input_experience.help_button.click()
        assert not window.input_experience.coach.isHidden()
        window._refresh_input_coach()
        assert not window.input_experience.coach.isHidden()
    finally:
        window._shutdown()
        window.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_real_mainwindow_dismissal_and_receipt_undo_preserve_the_original_task(fresh_appdata, og_tmp):
    from cozone.core.models import TaskSpec
    from cozone.gui.main_window import MainWindow
    settings = Settings.load()
    settings.out_dir = str(og_tmp / "downloads")
    settings.check_updates = settings.auto_update_kernel = settings.health_probe = settings.autostart = False
    settings.restore_tasks = False
    window = MainWindow(settings)
    window.sched.set_paused(True)
    try:
        from PySide6.QtWidgets import QApplication
        until = time.monotonic() + 5
        while not window._bulk_initial_summary_received and time.monotonic() < until:
            QApplication.processEvents()
            time.sleep(.015)  # Allow the real Python dispatcher thread to publish its first snapshot.
        assert window._bulk_initial_summary_received
        window._refresh_input_coach()
        assert not window.input_experience.coach.isHidden()
        window._dismiss_input_coach()
        assert settings.onboarding_state == "done" and Settings.load().onboarding_state == "done"
        assert window.input_experience.isHidden()
        window._fill_more_menu()
        next(action for action in window.more_menu.actions() if action.text() == "使用提示").trigger()
        assert not window.input_experience.isHidden()
        assert not window.input_experience.coach.isHidden()
        window._refresh_input_coach()
        assert not window.input_experience.coach.isHidden(), "a late summary must not close explicitly opened help"
        window.input_experience.help_button.click()
        spec = TaskSpec(url="https://x.com/example/status/987", platform="x", kind="single", out_dir=settings.out_dir)
        state = window.sched.try_add(spec, intent_id="receipt-test")
        item = AdmissionItem("one", SourceRef("input"), spec.url, "added", task_id=state.id)
        receipt = AdmissionReceipt("receipt-test", (item,), (state.id,))
        controller = window._input_controller_obj()
        controller.receipt = receipt
        window._input_receipt_received(receipt)
        window._undo_input_receipt()
        assert state.id not in window.sched.tasks and window.model.rowCount() == 0
        assert window._experience_receipt.counts.get("cancelled") == 1
        assert not window.input_experience.open_result.isEnabled()
        previous = window.sched.try_add(spec, intent_id="existing-requeue")
        controller.receipt = replace(receipt, intent_id="existing-requeue",
                                     items=(replace(item, status="requeued"),))
        window._input_receipt_received(controller.receipt)
        window._undo_input_receipt()
        assert window.sched.tasks[previous.id] is previous
        assert not window.input_experience.undo.isEnabled()
    finally:
        window._shutdown()
        window.hide()
        window.deleteLater()
        qt_helpers.flush_deferred_deletes()
