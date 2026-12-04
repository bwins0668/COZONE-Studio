"""Regression tests for the second GUI audit (docs/audit2/gui.md), package G1: the main-window side.

A1 (dialog disposal while worker threads run), A4 (probe thread outliving _shutdown), B1 (log pane refresh
without mapping the whole selection), B2 (search debounce + classify cache), B3 (login hint once), B4 (byte
progress does not rewrite tasks.json every 3 s), C1 (archiving keeps selection / current index / log pane),
C2 (--quit never asks), C4 (cancelled-while-queued tasks get an end time), C5 (persistent notice returns),
C7 (context menu counts / 重试 enabled only when it does something), D1 (menu tooltips visible), D2 (keyboard
access), plus the 识别到 preview eliding.  Offscreen MainWindow in-process (tests/qt_helpers.py); the two
exit-path cases run in a child interpreter (tests/gui_scripts/exit_paths.py) because a QThread destroyed while
running aborts the *process*, which the in-process hard exit would hide.
"""
from __future__ import annotations

import json
import time

import pytest
import shiboken6
from PySide6.QtCore import QEvent, QItemSelectionModel, QThread, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.settings import Settings, tasks_file
from cozone.gui import main_window as mw
from cozone.gui import mw_dialogs, mw_health, mw_layout
from cozone.gui import mw_tasks as mwt
from cozone.gui import mw_tray
from cozone.gui import task_model as TM
from cozone.gui.main_window import MainWindow
from cozone.gui.notice_bar import NoticeBar
from cozone.gui.task_archive import archive_split
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

IG = "https://www.instagram.com/nasa/"
TH = "https://www.threads.com/@zuck"
XP = "https://x.com/nasa/status/123"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def win(app, fresh_appdata, og_tmp, monkeypatch):
    monkeypatch.setattr(MainWindow, "_tray_available", staticmethod(lambda: True))
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    s.max_tasks = 0                                   # nothing may start
    s.minimize_to_tray = False
    w = MainWindow(s)
    w._set_paused(True)
    yield w
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def pump(seconds: float = 0.0, pred=lambda: False) -> bool:
    t0 = time.monotonic()
    while True:
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        if pred() or time.monotonic() - t0 >= seconds:
            return pred()
        time.sleep(0.01)


def _add(w, *urls):
    w.input.setPlainText("\n".join(urls))
    w._add_tasks()
    QApplication.processEvents()
    return list(w.sched.tasks.values())


def _spec(i: int, platform: str = "x") -> TaskSpec:
    return TaskSpec(url=f"https://x.com/u/status/{i}", platform=platform, kind="single", out_dir="x")


def _select(w, *tasks, current: bool = True):
    sm = w.table.selectionModel()
    sm.clearSelection()
    for k, t in enumerate(tasks):
        idx = w.proxy.mapFromSource(w.model.index(w.model._index[t.id], 0))
        sm.select(idx, QItemSelectionModel.Select | QItemSelectionModel.Rows)
        if current and k == 0:
            sm.setCurrentIndex(idx, QItemSelectionModel.NoUpdate)
    QApplication.processEvents()


class _Menu(mw.QMenu):
    last = None

    def exec(self, *a, **k):
        _Menu.last = self
        return None


def _menu(w, monkeypatch):
    monkeypatch.setattr(mwt, "QMenu", _Menu)
    _Menu.last = None
    w._context_menu(w.table.viewport().rect().center())
    QApplication.processEvents()
    return {a.text(): a for a in _Menu.last.actions() if not a.isSeparator()}


# ====================================================================== A1 (main-window side): dialog disposal
class _Loop(QThread):
    """Resident worker with no stop()/cancel(): runs until finish() (like a thumbnail job inside ffmpeg)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._done = False

    def run(self):
        while not self._done:
            time.sleep(0.01)

    def finish(self):
        self._done = True


class _Stoppable(_Loop):
    def stop(self):
        self.finish()


class _BusyDialog(QDialog):
    def __init__(self, parent=None, worker_cls=_Loop):
        super().__init__(parent)
        self.worker = worker_cls(self)
        self.worker.start()
        self.shutdown_calls = 0

    def shutdown(self):
        self.shutdown_calls += 1


def test_release_dialog_waits_for_running_threads_then_deletes(win):
    """Esc / reject() skips closeEvent, so a dialog may still own running QThreads when ``finished`` fires:
    it must be hidden and kept alive until they stop, never deleteLater'd (qFatal in ~QThread)."""
    w = win
    dlg = _BusyDialog(w)
    dlg.show()
    assert pump(2, lambda: dlg.worker.isRunning())
    assert mw_dialogs.release_dialog(dlg) is False
    assert dlg.shutdown_calls == 1, "the dialog's own shutdown() is asked first"
    assert dlg.isHidden() and dlg.parent() is None and mw_dialogs.pending_dialogs() == 1
    pump(0.4)                                            # a poll or two: still running -> still alive
    assert shiboken6.isValid(dlg) and dlg.worker.isRunning()
    dlg.worker.finish()
    assert pump(5, lambda: mw_dialogs.pending_dialogs() == 0), "released once the thread stopped"
    assert pump(2, lambda: not shiboken6.isValid(dlg)), "deleted after the thread ended"


def test_release_dialog_stops_threads_it_can_and_deletes_idle_dialogs_at_once(win):
    w = win
    # threads with a stop() / cancel() are told to stop even when the dialog has no shutdown()
    dlg = QDialog(w)
    t = _Stoppable(dlg)
    t.start()
    assert pump(2, lambda: t.isRunning())
    assert mw_dialogs.release_dialog(dlg) is False
    assert pump(5, lambda: not t.isRunning()) and pump(5, lambda: mw_dialogs.pending_dialogs() == 0)
    assert pump(2, lambda: not shiboken6.isValid(dlg))
    # an idle dialog is deleted right away
    idle = QDialog(w)
    assert mw_dialogs.release_dialog(idle) is True
    assert pump(2, lambda: not shiboken6.isValid(idle))


def test_lib_and_maintenance_closed_go_through_release_dialog(win):
    w = win
    dlg = _BusyDialog(w)
    w._lib_dlg = dlg
    dlg.finished.connect(w._lib_closed)
    dlg.show()
    dlg.reject()                                         # Esc
    QApplication.processEvents()
    assert w._lib_dlg is None and dlg.shutdown_calls == 1 and shiboken6.isValid(dlg)
    assert mw_dialogs.pending_dialogs() == 1 and dlg.worker.isRunning()
    m = _BusyDialog(w)
    w._maint_dlg = m
    w._maintenance_closed()
    assert w._maint_dlg is None and m.shutdown_calls == 1 and mw_dialogs.pending_dialogs() == 2
    dlg.worker.finish()
    m.worker.finish()
    assert pump(5, lambda: mw_dialogs.pending_dialogs() == 0)
    assert mw_dialogs.drain_pending_dialogs(1000) is True


# ====================================================================== A4: probe thread outliving _shutdown
class _SlowProbe:
    def __init__(self, seconds: float):
        self.seconds = seconds
        self.cancelled = 0

    def cancel(self):
        self.cancelled += 1

    def run(self, platforms=None, progress=None):
        time.sleep(self.seconds)
        return {}


def test_shutdown_orphans_a_probe_thread_that_does_not_stop_in_time(win, monkeypatch):
    w = win
    monkeypatch.setattr(mw_health, "SHUTDOWN_PROBE_WAIT_MS", 100)
    probe = _SlowProbe(0.8)
    monkeypatch.setattr(w, "_make_health_probe", lambda busy_wait=0: probe)
    assert w._start_health_probe() is True
    t = w._health_thread
    assert t.parent() is None, "HealthWorker must not be a child of the window (it dies with it)"
    t0 = time.monotonic()
    w._shutdown()
    assert time.monotonic() - t0 < 0.7, "_shutdown waits SHUTDOWN_PROBE_WAIT_MS, not for the probe"
    assert probe.cancelled == 1
    assert t.isRunning() and w._health_thread is None and t in mw_health._ORPHANS and t.parent() is None
    assert not w._health_running()
    assert mw_health.drain_orphans(5000) is True and t not in mw_health._ORPHANS
    assert pump(2, lambda: not shiboken6.isValid(t)), "deleted once finished (finished -> deleteLater)"


def test_shutdown_keeps_a_fast_probe_in_the_normal_path(win, monkeypatch):
    w = win
    probe = _SlowProbe(0.05)
    monkeypatch.setattr(w, "_make_health_probe", lambda busy_wait=0: probe)
    assert w._start_health_probe() is True
    t = w._health_thread
    w._shutdown()
    assert not t.isRunning() and t not in mw_health._ORPHANS


# ====================================================================== B1: progress events and the log pane
def test_task_change_does_not_map_the_selection_on_every_event(win, monkeypatch):
    w = win
    for i in range(2000):
        w.sched.add(_spec(i))
    QApplication.processEvents()
    assert w.model.rowCount() == 2000
    tasks = list(w.sched.tasks.values())
    w.table.selectAll()
    QApplication.processEvents()
    calls: list = []
    orig = w._selected

    def counting():
        calls.append(1)
        return orig()

    monkeypatch.setattr(w, "_selected", counting)
    st = tasks[-1]                                        # not the task shown in the log pane
    t0 = time.perf_counter()
    for _ in range(20):
        w._on_task_changed(st)
    dt = (time.perf_counter() - t0) / 20
    assert calls == [], "_on_task_changed must not map 2000 selected rows through the proxy"
    assert dt < 0.02, f"{dt * 1000:.1f} ms per progress event with 2000 selected rows"
    # the pane follows the first selected task, and only its events refresh it
    shown = tasks[0]
    assert w._log_task_id == shown.id and shown.spec.url in w.log.toPlainText()
    w._set_log_open(True, save=False)                      # (v0.17: a closed drawer draws nothing until it opens)
    shown.logs.append(("00:00:01", "info", "hello-from-b1"))
    w._on_task_changed(st)
    assert "hello-from-b1" not in w.log.toPlainText()
    w._on_task_changed(shown)
    assert "hello-from-b1" in w.log.toPlainText()
    w.table.clearSelection()
    QApplication.processEvents()
    assert w._log_task_id is None and w.log.toPlainText() == ""


# ====================================================================== B2: search debounce + classify cache
def test_search_is_debounced_and_classify_runs_once_per_task(win, monkeypatch):
    w = win
    tasks = _add(w, IG, TH, XP)
    assert w._search_timer.interval() == mw_layout.SEARCH_DELAY_MS == 200 and w._search_timer.isSingleShot()
    w.search.setText("nasa")
    assert w._search_timer.isActive() and w.proxy.text == "" and w.proxy.rowCount() == 3, "not applied yet"
    assert pump(3, lambda: not w._search_timer.isActive())
    assert w.proxy.text == "nasa" and w.proxy.rowCount() == 2 and w.filter_count.text() == "显示 2 / 3"
    # the 目标 column is classified once per task, however often the filter runs
    n = {"calls": 0}
    real = TM.classify

    def counting(url):
        n["calls"] += 1
        return real(url)

    monkeypatch.setattr(TM, "classify", counting)
    for t in tasks:
        del t._target_cache
    w.search.setText("zuck")
    w._apply_search()
    assert n["calls"] == 3 and w.proxy.rowCount() == 1
    w.search.setText("nasa")
    w._apply_search()
    w.search.setText("x.com")
    w._apply_search()
    assert n["calls"] == 3, "cached per task"
    assert TM._target(tasks[0]) == "nasa" and n["calls"] == 3
    # 清除 stops a pending debounce so the cleared text is not re-applied later
    w.search.setText("zzz")
    assert w._search_timer.isActive()
    w.filter_clear.click()
    assert not w._search_timer.isActive() and w.proxy.text == "" and w.proxy.rowCount() == 3
    pump(0.3)
    assert w.proxy.rowCount() == 3 and w.filter_count.text() == ""


# ====================================================================== B3: login hint once per NEED_LOGIN spell
def test_login_hint_is_looked_up_once_per_need_login_spell(win, monkeypatch):
    w = win
    (st,) = _add(w, IG)
    calls: list = []
    monkeypatch.setattr(mwt, "need_login_hint", lambda p, s: calls.append(p) or "（Cookie 可能已过期）")
    st.status, st.message = S.NEED_LOGIN, "需要登录"
    for _ in range(3):
        w._on_task_changed(st)
    assert calls == ["instagram"] and st.message == "需要登录（Cookie 可能已过期）"
    st.status = S.QUEUED
    w._on_task_changed(st)
    st.status, st.message = S.NEED_LOGIN, "需要登录"
    w._on_task_changed(st)
    assert calls == ["instagram", "instagram"], "a new NEED_LOGIN spell looks the hint up again"


# ====================================================================== B4: progress does not rewrite tasks.json
def test_byte_progress_alone_uses_the_slow_save_tier(win, monkeypatch):
    w = win
    (st,) = _add(w, XP)
    w._save_tasks()                                       # the add made it dirty: first write
    f = tasks_file()
    assert f.exists()
    before = f.read_bytes()
    assert not w._tasks_dirty
    st.bytes_done += 5000                                 # a 'bytes' event: nothing tasks.json needs right now
    w._on_task_changed(st)
    assert not w._tasks_dirty and w._progress_dirty
    w._save_tasks()
    assert f.read_bytes() == before, "progress-only changes do not rewrite the file on the 3 s tick"
    monkeypatch.setattr(mwt, "PROGRESS_SAVE_S", 0.0)
    w._save_tasks()
    assert f.read_bytes() != before and not w._progress_dirty, "... but within PROGRESS_SAVE_S they are saved"
    st.status = S.DONE
    w._on_task_changed(st)
    assert w._tasks_dirty, "a status change saves on the next tick"
    st.message = "x"
    w._tasks_dirty = False
    w._on_task_changed(st)
    assert w._tasks_dirty, "so does a message change"


# ====================================================================== C1: archiving keeps the user's place
def test_archiving_keeps_selection_current_index_and_log_pane(win):
    w = win
    w.s.archive_keep = 100
    w.s.archive_days = 0
    for i in range(150):
        st = w.sched.add(_spec(i))
        st.status, st.ended, st.ok = S.DONE, time.time() - 100 + i * 0.01, 1
    queued = [w.sched.add(_spec(1000 + i)) for i in range(10)]
    QApplication.processEvents()
    assert w.model.rowCount() == 160
    target = queued[3]
    _select(w, target)
    assert w._selected() == [target] and target.spec.url in w.log.toPlainText()
    resets: list = []
    removed: list = []
    w.model.modelReset.connect(lambda: resets.append(1))
    w.model.rowsRemoved.connect(lambda p, a, b: removed.append((a, b)))
    w._tasks_dirty = True
    w._save_tasks()
    assert w.model.rowCount() == 110 and len(w.sched.tasks) == 110
    assert resets == [] and removed == [(0, 49)], "rows leave as a row removal, not a model reset"
    assert w._selected() == [target], "the selected (unarchived) task stays selected"
    cur = w.table.currentIndex()
    assert cur.isValid() and w._task_at(cur) is target
    assert target.spec.url in w.log.toPlainText() and w._log_task_id == target.id
    assert "已把 50 条历史任务移入归档" in w.notices.current
    saved = json.loads(tasks_file().read_text("utf-8"))
    assert len(saved) == 110


def test_remove_ids_handles_scattered_rows_and_set_order_keeps_current(win):
    w = win
    tasks = [w.sched.add(_spec(i)) for i in range(6)]
    QApplication.processEvents()
    removed: list = []
    w.model.rowsRemoved.connect(lambda p, a, b: removed.append((a, b)))
    _select(w, tasks[4])
    w._remove([tasks[0], tasks[1], tasks[3], tasks[5]])
    assert sorted(removed) == [(0, 1), (3, 3), (5, 5)] and [w.model.task_at(r) for r in range(2)] == [tasks[2], tasks[4]]
    assert w._selected() == [tasks[4]] and w._task_at(w.table.currentIndex()) is tasks[4]
    assert list(w.model._index.values()) == [0, 1]
    # 置顶 is a layout change: the current index follows the moved row
    _select(w, tasks[4])
    assert w._move_front([tasks[4]]) == [tasks[4].id]
    assert [w.model.task_at(r) for r in range(2)] == [tasks[4], tasks[2]]
    cur = w.table.currentIndex()
    assert cur.isValid() and cur.row() == 0 and w._selected() == [tasks[4]]
    # removing the task shown in the log pane clears / re-targets the pane
    w._remove([tasks[4]])
    assert w._log_task_id is None and w.log.toPlainText() == ""


# ====================================================================== C2: --quit never asks, never stacks
def test_force_quit_skips_the_confirmation_and_second_quit_does_not_nest(win, monkeypatch):
    w = win
    app = QApplication.instance()
    (st,) = _add(w, XP)
    st.status = S.RUNNING
    assert w.sched.running_count() == 1
    asked: list = []
    shutdowns: list = []
    monkeypatch.setattr(w, "_shutdown", lambda: shutdowns.append(1))

    def question(*a, **k):
        asked.append(1)
        w.quit_app()                                      # a second --quit while the box is up: must be ignored
        w.quit_app(force=True)
        return mw_tray.QMessageBox.No

    monkeypatch.setattr(mw_tray.QMessageBox, "question", staticmethod(question))
    w.show()
    w.quit_app()                                          # the tray 退出 still asks
    QApplication.processEvents()
    assert asked == [1] and shutdowns == [] and w.isVisible()
    assert not w._quit_box_open and not w._quitting
    w.quit_app(force=True)                                # OmniGrab.exe --quit
    QApplication.processEvents()
    assert asked == [1] and shutdowns == [1], "no question for a programmatic quit; shut down once"
    app.setQuitOnLastWindowClosed(True)


# ====================================================================== C4: cancelled-while-queued gets an end time
def test_cancel_from_the_menu_stamps_ended_so_the_age_rule_sees_it(win):
    w = win
    (st,) = _add(w, XP)
    assert st.status == S.QUEUED and st.ended == 0
    assert w._cancel_tasks([st]) == 1
    assert st.status == S.CANCELED and st.ended > 0
    later = time.time() + 400 * 86400
    keep, archive = archive_split([st.to_dict()], days=30, keep_n=0, now=later)
    assert len(archive) == 1 and keep == []


# ====================================================================== C5: persistent notice returns
def test_notice_bar_restores_the_persistent_notice_after_a_transient_one(app):
    bar = NoticeBar()
    bar.push("平台探测失败", title="平台探测", level="warn")
    assert bar.current == "平台探测：平台探测失败" and bar.sticky == bar.current
    bar.push("已添加 1 个链接", timeout_ms=30)
    assert bar.current == "已添加 1 个链接" and bar.level == "info"
    assert pump(3, lambda: bar.current != "已添加 1 个链接")
    assert bar.current == "平台探测：平台探测失败" and bar.level == "warn" and not bar.isHidden()
    assert bar.icon.text() == "⚠"
    bar.clear()
    assert bar.sticky == "" and bar.current == ""
    bar.push("tmp", timeout_ms=30)
    assert pump(3, lambda: bar.current == "")
    assert bar.isHidden()
    bar.deleteLater()


# ====================================================================== C7 / D1 / D2: context menu, tooltips, keys
def test_context_menu_counts_mixed_selections_and_disables_useless_retry(win, monkeypatch):
    w = win
    a, b, c = _add(w, IG, TH, XP)
    _select(w, a, b)
    acts = _menu(w, monkeypatch)
    texts = list(acts)
    assert f"置顶\t{mwt.KEY_FRONT}" in texts and f"⏸ 暂停\t{mwt.KEY_PAUSE}" in texts, texts
    retry = next(x for x in texts if x.startswith("重试"))
    assert not acts[retry].isEnabled(), "重试 does nothing for queued tasks"
    assert _Menu.last.toolTipsVisible()
    c.status = S.DONE
    _select(w, a, c)
    acts = _menu(w, monkeypatch)
    texts = list(acts)
    assert f"置顶（1 个排队中）\t{mwt.KEY_FRONT}" in texts and f"⏸ 暂停（1 个可暂停）\t{mwt.KEY_PAUSE}" in texts, texts
    assert "重试（1 个可重试）" in texts and acts["重试（1 个可重试）"].isEnabled()
    acts["重试（1 个可重试）"].trigger()
    assert c.status == S.QUEUED and a.status == S.QUEUED


def test_menus_show_tooltips(win):
    w = win
    assert w.more_menu.toolTipsVisible() and w.tray_menu.toolTipsVisible() and w.notices.history_menu.toolTipsVisible()


def test_keyboard_access_more_menu_table_keys_and_history(win, monkeypatch):
    w = win
    asked: list = []                    # (v0.16: Delete asks first when a task waits or downloads - answered here)
    monkeypatch.setattr(type(w), "_confirm", lambda self, title, text, ok, danger=False: asked.append(text) or True)
    assert w.more_act.shortcut().toString() == mw_layout.MORE_SHORTCUT == "Alt+M"
    assert set(w.table_actions) == {mwt.KEY_PAUSE, mwt.KEY_REMOVE, mwt.KEY_FRONT, mwt.KEY_BACK}
    assert all(a.shortcutContext() == Qt.WidgetShortcut for a in w.table_actions.values())
    a, b, c = _add(w, IG, TH, XP)
    w.show()
    w.table.setFocus()
    QApplication.processEvents()
    _select(w, c)
    QTest.keyClick(w.table, Qt.Key_Up, Qt.ControlModifier)
    QApplication.processEvents()
    assert [w.model.task_at(r) for r in range(3)] == [c, a, b], "Ctrl+Up = 置顶"
    QTest.keyClick(w.table, Qt.Key_Down, Qt.ControlModifier)
    QApplication.processEvents()
    assert [w.model.task_at(r) for r in range(3)] == [a, b, c], "Ctrl+Down = 移到队尾"
    _select(w, a)
    QTest.keyClick(w.table, Qt.Key_Space)
    QApplication.processEvents()
    assert a.status == S.PAUSED, "Space = 暂停"
    QTest.keyClick(w.table, Qt.Key_Space)
    QApplication.processEvents()
    assert a.status == S.QUEUED, "Space on a paused selection = 继续"
    _select(w, b)
    QTest.keyClick(w.table, Qt.Key_Delete)
    QApplication.processEvents()
    assert b.id not in w.sched.tasks and w.model.rowCount() == 2, "Delete = 从列表移除"
    assert len(asked) == 1 and "1 个在排队" in asked[0]
    # notice history entries are enabled (readable by screen readers) and a click copies the text
    w.notify("first")
    w.notify("second one")
    acts = [x for x in w.notices.history_menu.actions() if not x.isSeparator()]
    assert len(acts) >= 2 and all(x.isEnabled() for x in acts)
    acts[0].trigger()
    assert "second one" in QGuiApplication.clipboard().text()
    w.hide()


# ====================================================================== 识别到 preview eliding
def test_preview_label_is_elided_to_its_content_rect(win):
    w = win
    w.resize(760, 600)
    w.show()
    QApplication.processEvents()
    w.input.setPlainText("\n".join([IG, TH, XP, "https://www.bilibili.com/video/BV1GJ411x7h7",
                                    "https://www.tiktok.com/@scout2015", "https://weibo.com/u/1234567890",
                                    "https://www.douyin.com/user/MS4wLjABAAAA"]))
    w._preview_links()
    QApplication.processEvents()
    full = w._preview_full
    # (v0.17: seven links are counted; the tooltip starts with the whole line, then lists them)
    assert full.startswith("识别到 7 个链接：") and w.preview.toolTip().startswith(full + "\n\n")
    shown = w.preview.text()
    assert shown.endswith("…") and shown != full
    fm = w.preview.fontMetrics()
    assert fm.horizontalAdvance(shown) <= w.preview.contentsRect().width()
    w.input.clear()
    w._preview_links()
    assert w.preview.text() == "" and w._preview_full == "" and w.preview.toolTip() == ""
    w.hide()


# ====================================================================== FA wiring: skipped platforms, app.log lines
def test_health_done_passes_skipped_platforms_and_notices_are_logged(win, monkeypatch, caplog):
    w = win
    seen: dict = {}

    def add_run(results, now=None, skipped=None):
        seen.update(results=results, skipped=skipped)
        return []

    monkeypatch.setattr(w.health, "add_run", add_run)

    class _T:
        class probe:  # noqa: N801 - attribute stand-in
            skipped = ["weibo", "x"]

    w._health_thread = _T()
    w._on_health_done({"douyin": object()}, now=1.0)
    assert seen["skipped"] == ["weibo", "x"] and list(seen["results"]) == ["douyin"]
    w._health_thread = None
    with caplog.at_level("INFO", logger="cozone.gui"):
        w.notify("hello", title="标题", level="warn")
        w.notify("plain", timeout_ms=10)
    recs = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "cozone.gui"]
    assert ("WARNING", "标题: hello") in recs and ("INFO", "plain") in recs


def test_restore_logs_a_summary_line(app, fresh_appdata, og_tmp, monkeypatch, caplog):
    monkeypatch.setattr(MainWindow, "_tray_available", staticmethod(lambda: True))
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates, s.max_tasks = str(og_tmp / "dl"), True, False, 0
    q = S.TaskState(TaskSpec(url=XP, platform="x", kind="single", out_dir="E:\\old"))
    p = S.TaskState(TaskSpec(url=IG, platform="instagram", kind="profile", out_dir="E:\\old"), status=S.PAUSED)
    tasks_file().write_text(json.dumps([q.to_dict(), p.to_dict()], ensure_ascii=False), "utf-8")
    with caplog.at_level("INFO", logger="cozone.gui"):
        w = MainWindow(s)
    try:
        msgs = [r.getMessage() for r in caplog.records if r.name == "cozone.gui"]
        assert any(m.startswith("restored 2 tasks") and "1 queued" in m and "1 paused" in m for m in msgs), msgs
    finally:
        w.sched.shutdown()
        if w._indexer is not None:
            w._indexer.stop()


# ====================================================================== exit paths (child process: destructors run)
def test_exit_path_slow_probe_thread(run_gui_script):
    run_gui_script("exit_paths.py", "EXIT PATH OK", "health", timeout=120)


def test_exit_path_dialog_closed_by_esc_with_running_worker(run_gui_script):
    run_gui_script("exit_paths.py", "EXIT PATH OK", "dialog_esc", timeout=120)
