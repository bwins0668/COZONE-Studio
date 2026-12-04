"""Offscreen GUI tests: task-list filter proxy, system tray, minimize-to-tray close, automatic subscription updates.

Runs Qt inside the pytest process (see tests/qt_helpers.py for why and for the hard exit at the end of the
session).  Isolation comes from conftest.py: %APPDATA% is redirected session-wide and every test here gets
a brand-new one through ``fresh_appdata`` (downloads go to ``og_tmp``), so nothing leaks into %TEMP%.
No modal dialog is ever opened.
"""
from __future__ import annotations

import os
import time

import pytest
from PySide6.QtCore import QItemSelectionModel
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from cozone.core.scheduler import DONE, FAILED, QUEUED, RUNNING
from cozone.core.settings import Settings
from cozone.gui import main_window as mw
from cozone.gui import mw_tasks as mwt          # _context_menu builds its QMenu here
from cozone.gui.main_window import MainWindow
from cozone.gui.settings_dialog import SettingsDialog
from cozone.gui.task_model import TaskFilterProxy
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

URLS = {
    "ig_nasa": "https://www.instagram.com/nasa/",
    "th_zuck": "https://www.threads.com/@zuck",
    "x_post": "https://x.com/nasa/status/123",
    "bili": "https://www.bilibili.com/video/BV1GJ411x7h7",
    "tt": "https://www.tiktok.com/@scout2015",
}


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def win(app, fresh_appdata, og_tmp):
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    w = MainWindow(s)
    w._set_paused(True)                      # never actually download
    # the search box is debounced (200 ms): tests apply the text at once instead of waiting
    w.search.textChanged.connect(w._apply_search)
    yield w
    w.sched.shutdown()
    w._save_tasks(force=True)
    if w._indexer is not None:
        w._indexer.stop()


def _add(w, *urls):
    w.input.setPlainText("\n".join(urls))
    w._add_tasks()
    QApplication.processEvents()
    return list(w.sched.tasks.values())


def _set_status(w, st, status, ok=0):
    st.status, st.ok = status, ok
    if status == DONE:
        st.ended = time.time()
    w.bridge.changed.emit(st)
    QApplication.processEvents()


def _visible_urls(w):
    return [w.proxy.task_at(r).spec.url for r in range(w.proxy.rowCount())]


# ====================================================================== filter proxy
def test_filter_text_status_platform_and_count(win):
    w = win
    tasks = _add(w, URLS["ig_nasa"], URLS["th_zuck"], URLS["x_post"], URLS["bili"], URLS["tt"])
    assert len(tasks) == 5
    assert isinstance(w.proxy, TaskFilterProxy) and w.table.model() is w.proxy
    assert w.proxy.rowCount() == 5 and w.filter_count.text() == ""

    # text: matches the target (user id) column, case-insensitive
    w.search.setText("NASA")
    assert _visible_urls(w) == [URLS["ig_nasa"], URLS["x_post"]]
    assert w.filter_count.text() == "显示 2 / 5"
    # text: matches the raw link too
    w.search.setText("bilibili.com")
    assert _visible_urls(w) == [URLS["bili"]]
    # text: matches the status label
    w.search.setText("排队")
    assert w.proxy.rowCount() == 5
    w.search.clear()
    assert w.proxy.rowCount() == 5 and w.filter_count.text() == ""

    # platform combo
    i = w.filter_platform.findData("threads")
    w.filter_platform.setCurrentIndex(i)
    assert _visible_urls(w) == [URLS["th_zuck"]]
    assert w.filter_count.text() == "显示 1 / 5"

    # status combo, combined with the platform
    w.filter_platform.setCurrentIndex(0)
    _set_status(w, tasks[0], DONE, ok=3)        # ig nasa done
    _set_status(w, tasks[3], FAILED)            # bili failed
    labels = [w.filter_status.itemText(k) for k in range(w.filter_status.count())]
    assert labels[:4] == ["全部", "排队中", "下载中", "已完成"] and "失败" in labels and "已暂停/取消" in labels
    w.filter_status.setCurrentIndex(labels.index("已完成"))
    assert _visible_urls(w) == [URLS["ig_nasa"]]
    w.filter_status.setCurrentIndex(labels.index("失败"))
    assert _visible_urls(w) == [URLS["bili"]]
    w.filter_status.setCurrentIndex(labels.index("排队中"))
    assert w.proxy.rowCount() == 3 and w.filter_count.text() == "显示 3 / 5"
    # a task changing status drops out of / into the filtered view on its own (dynamic filter)
    _set_status(w, tasks[1], RUNNING)
    assert w.proxy.rowCount() == 2 and w.filter_count.text() == "显示 2 / 5"
    _set_status(w, tasks[1], QUEUED)
    assert w.proxy.rowCount() == 3

    # 清除 resets everything
    w.search.setText("zzz")
    assert w.proxy.rowCount() == 0 and w.filter_count.text() == "显示 0 / 5"
    w.filter_clear.click()
    assert w.search.text() == "" and w.filter_status.currentIndex() == 0 and w.filter_platform.currentIndex() == 0
    assert w.proxy.rowCount() == 5 and w.filter_count.text() == "" and not w.proxy.active


def test_selection_maps_through_proxy(win):
    w = win
    tasks = _add(w, URLS["ig_nasa"], URLS["th_zuck"], URLS["x_post"], URLS["bili"], URLS["tt"])
    w.search.setText("bilibili")
    assert w.proxy.rowCount() == 1
    # select the single visible row (proxy row 0 == source row 3)
    sm = w.table.selectionModel()
    sm.select(w.proxy.index(0, 0), QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
    QApplication.processEvents()
    sel = w._selected()
    assert len(sel) == 1 and sel[0] is tasks[3] and sel[0].spec.platform == "bilibili"
    # the log pane follows the mapped task
    assert URLS["bili"] in w.log.toPlainText()
    # double-click mapping helper resolves the same task
    assert w._task_at(w.proxy.index(0, 0)) is tasks[3]
    # selection survives a task update that keeps the row visible
    _set_status(w, tasks[3], RUNNING)
    assert w._selected() == [tasks[3]]
    # delete via the (mapped) selection removes the right source task and nothing else
    w._remove(w._selected())
    assert tasks[3].id not in w.sched.tasks and len(w.sched.tasks) == 4
    assert w.model.rowCount() == 4 and w.proxy.rowCount() == 0 and w.filter_count.text() == "显示 0 / 4"
    w.filter_clear.click()
    # multi-select across a filter: nasa (ig) + nasa (x status)
    w.search.setText("nasa")
    assert w.proxy.rowCount() == 2
    sm.select(w.proxy.index(0, 0), QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
    sm.select(w.proxy.index(1, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
    urls = sorted(t.spec.url for t in w._selected())
    assert urls == sorted([URLS["ig_nasa"], URLS["x_post"]])
    # 加入订阅 on the mapped selection only subscribes the profile among them
    assert w._subscribe_tasks(w._selected()) == 1 and w.subs.find(URLS["ig_nasa"]) is not None
    assert "已加入 1 个订阅" in w.notices.current
    w.subs.remove([s.key for s in w.subs.items])


# ====================================================================== toolbar / status bar / notices
def test_toolbar_fits_default_width_and_has_tooltips(win):
    w = win
    tb = w.toolbar
    acts = [a for a in tb.actions() if not a.isSeparator()]
    texts = [a.text() for a in acts]
    # (v0.16: Segoe Fluent glyphs instead of the ⏸ / ▶ characters in the label)
    assert texts == ["打开目录", "订阅", "内容", "登录", "设置", "继续队列", "重试失败", "更多"], texts
    # the overflow menu carries the batch operations and the archive entry (filled right before it opens)
    w._fill_more_menu()
    more = [a.text() for a in w.more_menu.actions() if not a.isSeparator()]
    assert more == ["重试全部失败", "清除完成", "清除已完成", "暂停本平台", "继续本平台", "全选", "查看归档…",
                   "批量导入…", "Cookie 状态…", "日志", "状态", "内核", "维护…", "使用提示"], more
    assert isinstance(tb.widgetForAction(w.more_act), mw.QToolButton)
    assert tb.widgetForAction(w.more_act).popupMode() == mw.QToolButton.InstantPopup
    w._set_paused(False)
    assert w.pause_act.text() == "暂停队列"
    w._set_paused(True)
    assert all(a.toolTip() for a in acts), "every toolbar action needs a tooltip (labels are compact)"
    assert "Ctrl+U" in [a for a in acts if a.text() == "订阅"][0].toolTip()
    # the audit measured 1245 px for the old labels (> the 1180 px default window); compact labels must fit
    # with room to spare.  (The offscreen screen is only 800 px wide, so the real window cannot be used here.)
    assert tb.sizeHint().width() < 1180 - 150, tb.sizeHint().width()
    w.show()
    QApplication.processEvents()
    ext = tb.findChild(mw.QWidget, "qt_toolbar_ext_button")
    if w.width() >= 1180:
        assert ext is None or not ext.isVisible(), "toolbar overflows at the default window width"


def test_status_bar_is_compact_and_notices_go_to_notice_bar(win):
    w = win
    _add(w, URLS["ig_nasa"], URLS["x_post"])
    w._update_status()
    assert w.status_label.text() == "运行 0 · 排队 2"
    assert "已下载文件 0" in w.status_text and "并发上限" in w.status_text and "队列已暂停" in w.status_text
    assert w.status_label.toolTip() == w.status_text
    assert w.status_label.sizeHint().width() < 300
    # notices: statusBar().showMessage() (legacy callers) and notify() both land in the notice bar
    # (the bar may already be visible with the "加入订阅" hint, so its initial visibility is not asserted)
    w.statusBar().showMessage("legacy notice", 0)
    assert w.statusBar().currentMessage() == "legacy notice" and w.notices.current == "legacy notice"
    w.notify("second", title="标题", level="warn")
    assert w.notices.current == "标题：second" and w.statusBar().currentMessage() == "标题：second"
    assert w.notices.texts()[-2:] == ["legacy notice", "标题：second"]
    assert not w.notices.isHidden()
    w.notices.close_btn.click()
    assert w.notices.current == "" and w.notices.isHidden() and w.statusBar().currentMessage() == ""
    assert len(w.notices.texts()) >= 2, "history survives dismissing"
    # the history is capped
    for i in range(30):
        w.notify(f"n{i}")
    assert len(w.notices.history) == 20 and w.notices.texts()[-1] == "n29"
    # a transient notice expires on its own ... and the persistent notice it covered ("n29") comes back
    # (audit2 C5: it used to leave the bar blank, so a 4 s "已添加链接" wiped a platform-failure warning)
    w.notify("short", timeout_ms=50)
    assert w.notices.current == "short" and w.notices.sticky == "n29"
    t0 = time.time()
    while w.notices.current == "short" and time.time() - t0 < 3:
        QApplication.processEvents()
        time.sleep(0.02)
    assert w.notices.current == "n29" and not w.notices.isHidden()
    # without a persistent notice behind it the bar hides when the transient one expires
    w.notices.clear()
    w.notify("short2", timeout_ms=50)
    t0 = time.time()
    while w.notices.current == "short2" and time.time() - t0 < 3:
        QApplication.processEvents()
        time.sleep(0.02)
    assert w.notices.current == "" and w.notices.isHidden()


def test_update_badge_and_notice(win):
    w = win
    assert w._update_badge is False and w.update_act.text() == "内核"
    w.bridge.update_info.emit({"gallery_dl": {"current": "1.29.0", "latest": "1.30.1", "update_available": True},
                               "yt_dlp": {"current": "2025.10.22", "latest": "2025.10.22", "update_available": False}})
    QApplication.processEvents()
    assert w._update_badge is True and w.update_act.text() == "内核", "the label must stay short"
    assert "1.30.1" in w.update_act.toolTip() and "有新版本" in w.update_act.toolTip()
    assert w.notices.current.startswith(mw.UPDATE_HINT) and "gallery-dl 1.30.1" in w.notices.current
    assert w.statusBar().currentMessage().startswith(mw.UPDATE_HINT)


PAIR_NOTE = "补装配套的 yt-dlp-ejs（当前的 yt-dlp 需要 0.8.0）"
PAIR_INFO = {"gallery_dl": {"current": "1.30.1", "latest": "1.30.1", "update_available": False},
             "yt_dlp": {"current": "2026.10.26", "latest": "2026.10.26", "update_available": True, "note": PAIR_NOTE},
             "error": None}


def test_update_notice_says_why_the_same_version_is_offered(win):
    """A yt-dlp installed by v0.13 without its yt-dlp-ejs is offered again at the same version (core.updater's
    item['note']): the badge and the notice name the reason, not only 「有新版本」."""
    w = win
    w.bridge.update_info.emit({k: dict(v) if isinstance(v, dict) else v for k, v in PAIR_INFO.items()})
    QApplication.processEvents()
    assert w._update_badge is True and PAIR_NOTE in w.update_act.toolTip()
    assert w.notices.current == mw.UPDATE_HINT + "（yt-dlp 2026.10.26）；" + PAIR_NOTE
    assert w.statusBar().currentMessage() == w.notices.current
    w._on_update_info(PAIR_INFO, installed="已更新 gallery-dl 9.9.9")
    assert w.notices.current == "已更新 gallery-dl 9.9.9；" + mw.UPDATE_HINT + "（yt-dlp 2026.10.26）；" + PAIR_NOTE
    # a note on an item that is not offered is not shown
    w.notices.clear()
    w._on_update_info({"gallery_dl": {"current": "1.29.0", "latest": "1.30.1", "update_available": True},
                       "yt_dlp": {"current": "2026.10.26", "latest": "2026.10.26", "update_available": False,
                                  "note": PAIR_NOTE}})
    assert w.notices.current == mw.UPDATE_HINT + "（gallery-dl 1.30.1）" and PAIR_NOTE not in w.update_act.toolTip()


def test_update_dialog_shows_why_the_same_version_is_offered(app, fresh_appdata, monkeypatch):
    from cozone.gui import update_dialog as ud

    monkeypatch.setattr(ud.UpdateDialog, "check", lambda self: None)       # (no version check: never the network)
    dlg = ud.UpdateDialog(None)
    try:
        dlg._on_checked({k: dict(v) if isinstance(v, dict) else v for k, v in PAIR_INFO.items()})
        st = dlg._rows["yt_dlp"]["status"]
        assert st.text() == PAIR_NOTE and st.toolTip() == PAIR_NOTE and st.wordWrap()
        assert dlg._rows["gallery_dl"]["status"].text() == "已是最新" and dlg._has_update()
        dlg._busy(False)                                                   # (as when the check's thread ends)
        assert dlg.btn_update.isEnabled(), "更新全部 is offered"
        assert f"yt-dlp：{PAIR_NOTE}" in dlg.logbox.toPlainText().splitlines()
        # the pair installed: no note, the cell reads 已是最新 again
        dlg._on_checked({"gallery_dl": dict(PAIR_INFO["gallery_dl"]),
                         "yt_dlp": {"current": "2026.10.26", "latest": "2026.10.26", "update_available": False},
                         "error": None})
        assert st.text() == "已是最新" and st.toolTip() == "" and not st.wordWrap() and not dlg._has_update()
        # a newer version without a note reads 有新版本 as before
        dlg._on_checked({"gallery_dl": dict(PAIR_INFO["gallery_dl"]),
                         "yt_dlp": {"current": "2026.10.26", "latest": "2026.11.1", "update_available": True},
                         "error": None})
        assert st.text() == "有新版本" and st.toolTip() == ""
        assert sum(PAIR_NOTE in ln for ln in dlg.logbox.toPlainText().splitlines()) == 1
    finally:
        dlg.close()
        dlg.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_window_geometry_is_remembered(app, fresh_appdata, og_tmp):
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), False, False
    w = MainWindow(s)
    try:
        w.resize(640, 480)                 # must fit the 800x600 offscreen screen (Qt clamps larger windows)
        w.move(37, 41)
        w.split.setSizes([333, 222])
        w.cb_verbose.setChecked(True)
        w._save_ui_state()
        ini = fresh_appdata / mw.UI_STATE_FILE
        assert ini.exists() and str(ini).startswith(str(fresh_appdata)), ini
    finally:
        w.sched.shutdown()
    s2 = Settings.load()
    s2.check_updates = False               # (else its update check reaches PyPI 2.5 s later, inside a later test)
    w2 = MainWindow(s2)
    try:
        assert (w2.width(), w2.height()) == (640, 480)
        assert w2.cb_verbose.isChecked() is True
        assert w2.split.sizes()[0] > w2.split.sizes()[1]
    finally:
        w2.sched.shutdown()


def test_context_menu_is_released(win, monkeypatch):
    w = win
    _add(w, URLS["ig_nasa"])
    w.table.selectRow(0)
    QApplication.processEvents()
    class _Menu(mw.QMenu):            # a real QMenu.exec() would block in a nested event loop
        def exec(self, *a, **k):
            return None

    monkeypatch.setattr(mwt, "QMenu", _Menu)
    before = len(w.findChildren(mw.QMenu))
    for _ in range(3):
        w._context_menu(w.table.viewport().rect().center())
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, 52)       # QEvent.DeferredDelete
    assert len(w.findChildren(mw.QMenu)) == before, "right-click menus must not accumulate"


# ====================================================================== tray
def test_tray_icon_and_menu(win):
    w = win
    assert isinstance(w.tray, QSystemTrayIcon)
    assert not w.tray.icon().isNull(), "tray icon must not be blank"
    texts = [a.text() for a in w.tray.contextMenu().actions() if not a.isSeparator()]
    # (v0.17: + 暂停队列 / 继续队列 and 需要处理（N）)
    assert texts == ["显示主窗口", "暂停队列", "需要处理（0）", "立即更新全部订阅", "平台状态…", "维护…", "退出"], texts
    assert not w.windowIcon().isNull()
    # 立即更新全部订阅 with no subscriptions: no dialog, just a tray notice (no-op offscreen)
    w.tray_update_act.trigger()
    assert len(w.sched.tasks) == 0
    # with a subscription it adds the task and arms the auto batch
    w.subs.add(URLS["tt"])
    w.tray_update_act.trigger()
    assert len(w.sched.tasks) == 1 and len(w._auto_batch) == 1
    w.subs.remove([s.key for s in w.subs.items])


def test_close_hides_to_tray_when_enabled(win, monkeypatch):
    w = win
    monkeypatch.setattr(MainWindow, "_tray_available", staticmethod(lambda: True))
    shown: list = []
    monkeypatch.setattr(w, "_tray_message", lambda title, text, force=False: shown.append((title, text, force)))
    shutdowns: list = []
    orig_shutdown = w.sched.shutdown
    monkeypatch.setattr(w.sched, "shutdown", lambda: shutdowns.append(1) or orig_shutdown())

    w.show()
    QApplication.processEvents()
    assert w.isVisible()
    w.s.minimize_to_tray = True
    w.close()
    QApplication.processEvents()
    assert not w.isVisible(), "window should be hidden, not closed"
    assert shutdowns == [], "hide-to-tray must not shut the scheduler down"
    assert not w.sched._stop
    assert shown and mw.TRAY_HIDDEN_HINT in shown[0][1] and shown[0][2] is True
    assert QApplication.instance().quitOnLastWindowClosed() is False
    # the window is still alive and usable
    w._show_from_tray()
    QApplication.processEvents()
    assert w.isVisible()
    assert len(_add(w, URLS["ig_nasa"])) == 1
    # a second close shows no second balloon
    w.close()
    QApplication.processEvents()
    assert not w.isVisible() and len(shown) == 1

    # 退出 from the tray really quits: scheduler shutdown + cleanup
    w.quit_app()
    QApplication.processEvents()
    assert shutdowns == [1] and w.sched._stop
    QApplication.instance().setQuitOnLastWindowClosed(True)    # restore for the other tests


def test_close_quits_normally_when_disabled(win, monkeypatch):
    w = win
    monkeypatch.setattr(MainWindow, "_tray_available", staticmethod(lambda: True))
    w.s.minimize_to_tray = False
    w.show()
    QApplication.processEvents()
    w.close()
    QApplication.processEvents()
    assert not w.isVisible() and w.sched._stop, "normal close must shut the scheduler down"


# ====================================================================== automatic subscription updates
def test_auto_update_timer_logic(win, monkeypatch):
    w = win
    calls: list = []
    monkeypatch.setattr(w, "update_subscriptions", lambda subs, auto=False: calls.append((len(subs), auto)) or (1, 0))
    assert w._auto_timer.isActive() and w._auto_timer.interval() == mw.AUTO_SUB_TICK_MS

    now = 1_800_000_000.0
    # off → never
    w.s.sub_auto_hours = 0
    w.s.sub_last_auto_run = 0.0
    assert w._auto_update_tick(now) is False and calls == []
    assert w._auto_run_text(now) == ""
    # on, but no subscriptions → never
    w.s.sub_auto_hours = 6
    assert w._auto_update_tick(now) is False and calls == []
    # on + subscriptions + old last run → runs once, stamps last run and persists it
    w.subs.add(URLS["ig_nasa"])
    w.subs.add(URLS["tt"])
    w.s.sub_last_auto_run = now - 7 * 3600
    assert w._auto_update_tick(now) is True
    assert calls == [(2, True)]
    assert w.s.sub_last_auto_run == now and Settings.load().sub_last_auto_run == now
    # within the interval → nothing
    assert w._auto_update_tick(now + 5 * 3600) is False and len(calls) == 1
    assert w._auto_run_text(now + 5 * 3600).startswith("下次订阅自动更新")
    # interval passed → runs again; the status bar text shows the pending state right before
    assert w._auto_run_text(now + 6 * 3600) == "订阅自动更新：即将开始"
    assert w._auto_update_tick(now + 6 * 3600) is True and len(calls) == 2
    # never run before (0) counts as "old"
    w.s.sub_last_auto_run = 0.0
    assert w._auto_update_tick(now) is True and len(calls) == 3
    # the status bar carries the next-run time (state label / tooltip, not the compact counter)
    w._update_status()
    assert "下次订阅自动更新" in w.status_text and "下次订阅自动更新" in w.state_label.toolTip()
    assert "下次订阅自动更新" not in w.status_label.text()
    w.subs.remove([s.key for s in w.subs.items])


def test_auto_batch_completion_notice(win, monkeypatch):
    w = win
    shown: list = []
    monkeypatch.setattr(w, "_tray_message", lambda title, text, force=False: shown.append(text))
    w.subs.add(URLS["ig_nasa"])
    w.subs.add(URLS["tt"])
    added, skipped = w.update_subscriptions(list(w.subs.items), auto=True)
    assert (added, skipped) == (2, 0) and len(w._auto_batch) == 2
    assert w.notices.current.startswith("订阅自动更新：已加入 2 个任务")
    tasks = list(w.sched.tasks.values())
    _set_status(w, tasks[0], DONE, ok=4)
    assert shown == [], "first task done: batch not complete yet"
    _set_status(w, tasks[1], DONE, ok=3)
    assert shown == ["订阅自动更新完成：2 个订阅，新增 7 个文件"], shown
    assert w.notices.current == "订阅自动更新完成：2 个订阅，新增 7 个文件"
    assert w._auto_batch == set()
    # record_run data was written for both subscriptions
    assert w.subs.find(URLS["ig_nasa"]).last_new == 4 and w.subs.find(URLS["tt"]).last_new == 3
    # tray_notify off → no balloon on the next batch
    w.s.tray_notify = False
    w.subs.remove([s.key for s in w.subs.items])


# ====================================================================== settings + chunks
def test_settings_tab_and_chunks_option(win):
    w = win
    s = w.s
    sd = SettingsDialog(s, w, tab="general")
    assert sd.sub_auto_hours.minimum() == 0 and sd.sub_auto_hours.maximum() == 168
    assert sd.chunks.minimum() == 1 and sd.chunks.maximum() == 16
    sd.sub_auto_hours.setValue(12)
    sd.min_tray.setChecked(True)
    sd.tray_notify.setChecked(False)
    sd.chunks.setValue(8)
    sd._save()
    assert (s.sub_auto_hours, s.minimize_to_tray, s.tray_notify, s.chunks_per_file) == (12, True, False, 8)
    saved = Settings.load()
    assert (saved.sub_auto_hours, saved.minimize_to_tray, saved.tray_notify, saved.chunks_per_file) == (12, True, False, 8)
    assert w._task_options("bilibili", 0).chunks == 8
    assert str(saved.out_dir) == s.out_dir and os.environ["APPDATA"] != os.path.expandvars("%USERPROFILE%")
    s.minimize_to_tray = False
    s.sub_auto_hours = 0
    s.save()
