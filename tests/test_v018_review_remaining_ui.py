"""Independent original-audit reproductions: notices, subscription feedback and lite settings."""
import sys
import time

import pytest
from PySide6.QtWidgets import QDialog
from PySide6.QtTest import QTest

from cozone.core import settings as CFG, scheduler as S
from cozone.core.subscriptions import SubscriptionStore
from cozone.gui import bulk_input, login_dialog as LD, settings_dialog as SD
from cozone.gui.notice_bar import NoticeBar
from cozone.gui.subscriptions_dialog import SubscriptionsDialog
from test_task_archive import make_window as archive_window, _task  # noqa: F401
from tests import qt_helpers
from tests.tools.fault_inject import hold_open


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def make_window(request):
    return request.getfixturevalue("archive_window")


def test_data8_failed_notice_write_stays_dirty_and_next_flush_retries(og_tmp, monkeypatch):
    bar = NoticeBar()
    path = og_tmp / "notices.json"
    bar.attach_store(path)
    bar.push("independent unsaved notice")
    original = CFG.atomic_write_text
    try:
        monkeypatch.setattr(CFG, "atomic_write_text", lambda *a, **k: (_ for _ in ()).throw(PermissionError("fixture")))
        assert bar.flush() is False
        assert bar._store_dirty
        monkeypatch.setattr(CFG, "atomic_write_text", original)
        assert bar.flush() is True and not bar._store_dirty
        assert "independent unsaved notice" in path.read_text("utf-8")
    finally:
        bar._store_timer.stop()
        bar.deleteLater()


@pytest.mark.skipif(sys.platform != "win32", reason="real Windows exclusive replacement lock")
def test_data8_notice_retries_automatically_after_real_file_lock_is_released(og_tmp, monkeypatch):
    from cozone.core import notify_policy

    monkeypatch.setattr(notify_policy, "NOTICES_WRITE_GAP_S", .01)
    bar = NoticeBar()
    path = og_tmp / "notices.json"
    bar.attach_store(path)
    bar.push("before lock")
    assert bar.flush()
    try:
        with hold_open(path):
            bar.push("after lock fixture")
            assert not bar.flush() and bar._store_dirty and bar._store_timer.isActive()
        deadline = time.monotonic() + 3
        while bar._store_dirty and time.monotonic() < deadline:
            QTest.qWait(20)
        assert not bar._store_dirty and "after lock fixture" in path.read_text("utf-8")
    finally:
        bar._store_timer.stop()
        bar.deleteLater()


def test_dialogs8_duplicate_paste_has_visible_feedback(og_tmp):
    dialog = SubscriptionsDialog(SubscriptionStore(og_tmp / "subs.json"), lambda rows: (0, 0))
    try:
        url = "https://www.instagram.com/alice/"
        dialog.add_box.paste_at_end(url)
        assert dialog.add_box.paste_at_end(url).dup == 1
        assert "重复" in dialog.status.text()
        assert dialog.add_box.toPlainText().count(url) == 1
    finally:
        dialog.close()
        dialog.deleteLater()


def test_dialogs8_overlimit_points_to_existing_subscription_import(og_tmp, monkeypatch):
    dialog = SubscriptionsDialog(SubscriptionStore(og_tmp / "subs.json"), lambda rows: (0, 0))
    monkeypatch.setattr(bulk_input, "MAX_PASTE_CHARS", 40)
    try:
        dialog.add_box.paste_at_end("https://www.instagram.com/alice/" + "x" * 50)
        assert "批量导入" not in dialog.status.text()
        assert "导入 / 导出" in dialog.status.text()
    finally:
        dialog.close()
        dialog.deleteLater()


def test_dialogs8_repeated_file_drop_does_not_repeat_rejected_input(og_tmp):
    dialog = SubscriptionsDialog(SubscriptionStore(og_tmp / "subs.json"), lambda rows: (0, 0))
    url = "https://www.instagram.com/p/ABC123/"
    path = og_tmp / "rejected.txt"
    path.write_text(url + " # 单帖不能订阅\n", encoding="utf-8")
    try:
        dialog._dropped_files([str(path)])
        first = dialog.add_box.toPlainText()
        dialog._dropped_files([str(path)])
        assert dialog.add_box.toPlainText() == first
    finally:
        dialog.close()
        dialog.deleteLater()


def test_dialogs11_lite_settings_refreshes_queued_specs_via_main_window(make_window, monkeypatch):
    window = make_window()
    state = _task(window, 1, S.QUEUED, 0, platform="instagram")
    before = state.spec.options.max_height
    def save(dialog):
        dialog.s.quality_cap["instagram"] = 720
        dialog.s.save()
        return QDialog.Accepted
    monkeypatch.setattr(SD.SettingsDialog, "exec", save)
    dialog = LD.ManualLoginDialog("instagram", window, window.s)
    try:
        dialog.open_settings()
        assert before != 720 and window.s.quality_cap["instagram"] == 720
        assert state.spec.options.max_height == 720
        assert dialog.result() == QDialog.Accepted
    finally:
        dialog.close()
        dialog.deleteLater()


def test_dialogs11_cancel_keeps_manual_login_open_and_specs_unchanged(make_window, monkeypatch):
    window = make_window()
    state = _task(window, 1, S.QUEUED, 0, platform="instagram")
    before = state.spec.options.max_height
    monkeypatch.setattr(SD.SettingsDialog, "exec", lambda dialog: QDialog.Rejected)
    dialog = LD.ManualLoginDialog("instagram", window, window.s)
    try:
        dialog.open_settings()
        assert dialog.result() == QDialog.Rejected and state.spec.options.max_height == before
    finally:
        dialog.close()
        dialog.deleteLater()
