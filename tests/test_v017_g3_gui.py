"""v0.17 G3 in a real window (offscreen): the write-failure notices, the self check's settings notices and the bulk
manager's progress line of a chunked operation."""
from __future__ import annotations

import errno
import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import durable
from cozone.core import login_guard as LG
from cozone.core.bulk_queue import BulkQueue
from cozone.core.settings import SETTINGS_LOCKED, Settings
from cozone.gui import main_window as mw
from cozone.gui import mw_selfcheck as SC
from cozone.gui.bulk_dialog import BulkDialog
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def win(fresh_appdata, og_tmp, monkeypatch):
    monkeypatch.setattr(durable, "_sleep", lambda s: None)
    LG._state = LG._sig = None
    s = Settings.load()
    s.out_dir, s.check_updates, s.max_tasks, s.load_errors = str(og_tmp / "dl"), False, 0, []
    w = MainWindow(s)
    end = time.monotonic() + 0.3
    while time.monotonic() < end:
        QApplication.processEvents()
    yield w
    w.hide()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def _keys(w) -> dict:
    return {e.key: e[2] for e in w.notices.history if getattr(e, "key", "")}


def test_a_settings_save_that_fails_is_told_once_per_run_of_failures(win):
    full = OSError(errno.ENOSPC, "No space left on device")
    win._write_failed("settings", full)
    win._write_failed("settings", full)
    assert win.notices.count_of(SC.SETTINGS_WRITE_KEY) == 1
    assert _keys(win)[SC.SETTINGS_WRITE_KEY] == "设置没能保存（文件被占用或磁盘已满）：磁盘已满"
    win._write_ok("settings")
    win._write_failed("settings", OSError(SETTINGS_LOCKED))
    assert _keys(win)[SC.SETTINGS_LOCKED_KEY] == SETTINGS_LOCKED


def test_the_task_list_notice_stays_from_the_third_failure_and_goes_when_a_save_works(win):
    busy = PermissionError(13, "拒绝访问")
    for _ in range(2):
        win._write_failed("tasks", busy)
    assert SC.TASKS_WRITE_KEY not in _keys(win)
    win._write_failed("tasks", busy)
    assert _keys(win)[SC.TASKS_WRITE_KEY] == "任务列表无法保存：文件被其他程序占用或没有写入权限"
    assert [b.text() for b in win.notices.action_buttons] == [SC.OPEN_FOLDER]
    win._write_ok("tasks")
    assert SC.TASKS_WRITE_KEY not in win.notices.held_keys and win.notices.sticky != _keys(win)[SC.TASKS_WRITE_KEY]


def test_the_self_check_tells_a_settings_backup_with_its_time(win):
    at = time.mktime((2026, 11, 12, 4, 10, 0, 0, 0, -1))
    win.s.load_recovered = {"source": "bak", "at": at, "aside": "settings.json.bad"}
    win._selfcheck_startup()
    assert _keys(win)[SC.SETTINGS_BAK_KEY] == (
        "设置文件损坏，已从 11-12 04:10 的备份恢复（坏文件另存为 settings.json.bad）")
    win.s.load_recovered = {"source": "bak", "at": at, "aside": ""}
    win._selfcheck_startup()
    assert _keys(win)[SC.SETTINGS_BAK_KEY] == "设置文件不见了，已从 11-12 04:10 的备份恢复"


def test_the_loop_notice_comes_and_goes(win):
    win._on_sched_health("loop_error", "RuntimeError: x")
    assert _keys(win)[SC.LOOP_KEY] == "下载队列调度出错，可能已经停止：RuntimeError: x（详情见 logs\\scheduler.log）"
    win._on_sched_health("ok", "")
    assert SC.LOOP_KEY not in win.notices.held_keys


def test_the_bulk_manager_shows_an_operation_in_progress(win, og_tmp):
    dlg = BulkDialog(BulkQueue(og_tmp / "q.db"), win)
    try:
        assert dlg.show_operation({"op": "cancel", "done": 120_000, "total": 1_000_000}) == \
            "正在取消：120,000 / 1,000,000"
        assert dlg.progress_label.text() == "正在取消：120,000 / 1,000,000"
        assert dlg.show_operation({"op": "delete", "done": 5, "total": 5, "finished": True}) == "批次记录已移除"
        assert dlg.show_operation({"op": "retry", "done": 3, "total": 3, "finished": True}) == \
            "已重新排队 3 条失败的链接"
        assert dlg.show_operation({"op": "other"}) == ""
    finally:
        dlg.shutdown()
        dlg.deleteLater()
