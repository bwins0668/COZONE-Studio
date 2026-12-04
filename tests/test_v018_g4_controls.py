"""Paused-platform actions, read-only subscriptions and useful settings scope."""
from types import SimpleNamespace
from pathlib import Path
import builtins

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QStatusBar

from cozone.core.models import TaskSpec
from cozone.core.settings import Settings
from cozone.core.subscriptions import SubscriptionStore
from cozone.core.task_state import PAUSED, QUEUED, RUNNING, TaskState
from cozone.gui.notice_bar import NoticeBar
from cozone.gui.settings_dialog import TABS, SettingsDialog
from cozone.gui.status_strip import StatusStrip, paused_reason
from cozone.gui.subscriptions_dialog import SubscriptionsDialog
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def test_paused_platform_with_zero_queued_is_visible_while_other_platform_runs(og_tmp):
    paused = TaskState(TaskSpec(url="https://x.com/a", platform="x", kind="profile", out_dir=str(og_tmp)), status=PAUSED)
    running = TaskState(TaskSpec(url="https://www.youtube.com/watch?v=abcdefghijk", platform="youtube",
                                 kind="single", out_dir=str(og_tmp)), status=RUNNING)
    key, text = paused_reason([paused, running], {"x": ("paused", None)})
    assert key == "x" and "1 个任务等「继续本平台」" in text
    resumed = []
    bar, notices = QStatusBar(), NoticeBar()
    strip = StatusStrip(SimpleNamespace(_resume_platform=resumed.append), bar, notices)
    strip.set_reason(text, platform=key)
    QTest.mouseClick(strip.reason_label, Qt.LeftButton)
    QTest.keyClick(strip.reason_label, Qt.Key_Return)
    assert resumed == ["x", "x"]
    strip.set_reason("等待网络恢复")
    QTest.mouseClick(strip.reason_label, Qt.LeftButton)
    assert resumed == ["x", "x"]
    bar.deleteLater()
    notices.deleteLater()
    qt_helpers.flush_deferred_deletes()


def test_locked_subscription_window_preserves_input_and_refuses_mutations(og_tmp):
    store = SubscriptionStore(og_tmp / "subscriptions.json")
    store.add("https://www.instagram.com/alice/")
    before = list(store.items)
    store.read_only = True
    calls = []
    dialog = SubscriptionsDialog(store, lambda selected: calls.append(selected) or (0, 0))
    try:
        assert not dialog.btn_add.isEnabled() and dialog.add_box.isReadOnly()
        assert dialog.add_links("https://www.instagram.com/bob/") == (0, 0, 1)
        dialog._update(before)
        assert not calls and list(store.items) == before
        out = og_tmp / "export.txt"
        assert dialog.export_to(out) == 1 and "alice" in out.read_text("utf-8")
    finally:
        dialog.close()
        dialog.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_settings_platform_page_and_nondefault_platform_are_reachable(fresh_appdata):
    settings = Settings()
    settings.my_platforms = ["instagram"]
    settings.quality_cap["youtube"] = 720
    dialog = SettingsDialog(settings, tab="platforms")
    try:
        # (v0.26.2 removed the BT settings tab: 平台 is index 6 since the retirement, not v0.18's 7.)
        assert dialog.tabs.currentIndex() == TABS["platforms"] == 6
        assert "youtube" in dialog.show_all_btn.visible_platforms
        row = next(row for row in dialog.platform_matrix.rows if row.key == "instagram")
        assert row.interval == "6–12 秒"
        dialog.platform_matrix.select_platform("youtube")
        dialog.platform_matrix.modify.click()
        assert dialog.tabs.currentIndex() == TABS["concurrency"]
        assert dialog._slp["youtube"].hasFocus() or dialog.plat.currentRow() >= 0
    finally:
        dialog.close()
        dialog.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_pause_reason_counts_queued_and_paused_tasks(og_tmp):
    tasks = [TaskState(TaskSpec(url=f"https://x.com/u{i}", platform="x", kind="profile", out_dir=str(og_tmp)), status=status)
             for i, status in enumerate((PAUSED, QUEUED, RUNNING))]
    assert "2 个任务" in paused_reason(tasks, {"x": ("paused", None)})[1]


def test_platform_page_never_reads_cookie_content_or_imports_download_kernels(fresh_appdata, og_tmp, monkeypatch):
    cookie = og_tmp / "login.txt"
    cookie.write_text("synthetic cookie, deliberately not parseable", encoding="utf-8")
    settings = Settings()
    settings.cookies["instagram"] = {"mode": "file", "file": str(cookie)}
    original_open, original_import = Path.open, builtins.__import__

    def guarded_open(path, *args, **kwargs):
        assert path != cookie, "the platform page must only stat the login file"
        return original_open(path, *args, **kwargs)

    def guarded_import(name, *args, **kwargs):
        assert name not in ("yt_dlp", "gallery_dl") and not name.startswith(("yt_dlp.", "gallery_dl."))
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    monkeypatch.setattr(builtins, "__import__", guarded_import)
    dialog = SettingsDialog(settings, tab="platforms")
    try:
        row = next(row for row in dialog.platform_matrix.rows if row.key == "instagram")
        assert "已保存" in row.login and row.status == "不自动探测"
    finally:
        dialog.close()
        dialog.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_new_platform_notice_is_once_and_opens_the_platform_overview(fresh_appdata, og_tmp, monkeypatch):
    from cozone.gui import mw_safety
    from cozone.gui.main_window import MainWindow
    from PySide6.QtWidgets import QApplication

    monkeypatch.setattr(mw_safety, "__version__", "0.18.0")
    monkeypatch.setattr(MainWindow, "_startup_hooks", lambda self: None)
    tabs = []
    window = MainWindow(Settings(out_dir=str(og_tmp), check_updates=False, restore_tasks=False))
    window.sched.set_paused(True)
    monkeypatch.setattr(window, "_open_settings_tab", tabs.append)
    try:
        window.show()
        QApplication.processEvents()
        assert mw_safety.SafetyMixin._new_platforms_hint(window)
        assert "Pinterest" in window.notices.current and "niconico" in window.notices.current
        assert window.notices.trigger_action(0)
        assert tabs == ["platforms"] and window._platform_matrix_focus == "niconico"
        assert not mw_safety.SafetyMixin._new_platforms_hint(window)
    finally:
        window._shutdown()
        window.hide()
        window.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_local_cache_is_isolated_for_this_session_and_children():
    import os
    import subprocess
    import sys
    local = Path(os.environ["LOCALAPPDATA"])
    assert local.is_relative_to(Path(os.environ["USERPROFILE"]))
    output = subprocess.check_output([sys.executable, "-c", "import os; print(os.environ['LOCALAPPDATA'])"],
                                     env=dict(os.environ), text=True).strip()
    assert Path(output) == local
