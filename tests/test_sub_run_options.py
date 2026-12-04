"""v0.11 G2: a subscription update has its own options (offscreen, in-process Qt like test_subscriptions.py).

* the input box's 最多 N 条 / 日期范围 / 保存文案 never reach a subscription task: every post, no date range,
  captions as saved in the settings (``Settings.captions``) - also for automatic batches; the input box's own
  tasks keep using them
* 此订阅的下载内容… gained 最多 N 条 / 保存文案 (store, file, dialog, task options); a v0.8-style 3-argument
  ``set_override`` leaves them alone
* the 订阅 window's 下载内容 column shows what an update would really download (override text + tooltip, the
  effective options painted into an empty cell)
* 「全部更新」 in the window marks 「新」 like the tray but queues at manual priority; 更新选中 does not mark
"""
from __future__ import annotations

import json

import pytest
from PySide6.QtCore import QDate
from PySide6.QtWidgets import QApplication, QDialog, QLabel

from cozone.core import scheduler as S
from cozone.core.settings import Settings
from cozone.core.subscriptions import Subscription, SubscriptionStore
from cozone.gui import main_window as mw
from cozone.gui import mw_subscriptions as MS
from cozone.gui import subscriptions_dialog as sd
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

IG = "https://www.instagram.com/nasa/"
TT = "https://www.tiktok.com/@scout2015"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def win(app, fresh_appdata, og_tmp, monkeypatch):
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    w = MainWindow(s)
    w._set_paused(True)
    monkeypatch.setattr(w, "_tray_message", lambda title, text, force=False: None)
    yield w
    if w._subs_dlg is not None:
        w._subs_dlg.close()
    w._health_timer.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def _by_url(w) -> dict:
    return {t.spec.url: t for t in w.sched.tasks.values()}


def _one_off_options(w) -> None:
    """What the user set for one sampling download: 最多 20 条, a date range, no captions."""
    w.max_items.setValue(20)
    w.cb_date.setChecked(True)
    w.date_from.setDate(QDate(2025, 1, 1))
    w.date_to.setDate(QDate(2025, 1, 31))
    w.cb_captions.setChecked(False)


def test_subscription_tasks_ignore_the_input_box_options(win):
    w = win
    w.s.captions = True                          # the global value (saved by the last 开始下载)
    _one_off_options(w)
    o = w._task_options("x", 0)                  # the input box itself still uses them
    assert (o.max_items, o.date_from, o.date_to, o.captions) == (20, "20250101", "20250131", False)
    w.subs.add(IG)
    w.subs.add(TT)
    assert w.update_subscriptions(list(w.subs.items)) == (2, 0)
    for t in w.sched.tasks.values():
        o = t.spec.options
        assert (o.max_items, o.date_from, o.date_to) == (None, None, None), o
        assert o.captions is True, "captions follow Settings.captions, not the unchecked box"
        assert o.stop_on_existing == w.s.stop_on_existing and o.images and o.videos
    # automatic batches too (the timer and the tray)
    for t in list(w.sched.tasks.values()):
        w.sched.cancel(t.id)
    w.s.captions = False
    assert w.update_subscriptions(list(w.subs.items), auto=True)[0] == 2
    auto = [t for t in w.sched.tasks.values() if t.priority == S.PRIORITY_AUTO]
    assert len(auto) == 2
    assert all((t.spec.options.max_items, t.spec.options.date_from, t.spec.options.captions) == (None, None, False)
               for t in auto)
    # a link pasted into the input box keeps the one-off choice
    w.input.setPlainText("https://x.com/nasa/status/123")
    w._add_tasks()
    QApplication.processEvents()
    pasted = next(t for t in w.sched.tasks.values() if t.spec.platform == "x")
    assert (pasted.spec.options.max_items, pasted.spec.options.date_from) == (20, "20250101")


def test_override_max_items_and_captions(win):
    w = win
    w.s.captions = False
    ig, _ = w.subs.add(IG, "NASA")
    w.subs.add(TT, "scout")
    assert w.subs.set_override([ig.key], None, None, None, max_items=50, captions=True) == 1
    sub = w.subs.find(IG)
    assert sub.has_override and sub.override_text() == "最多 50 条 · 保存文案"
    w.subs.set_override([ig.key], True, False, 720)            # v0.8 callers: the new fields stay
    assert (sub.max_items, sub.captions) == (50, True)
    assert sub.override_text() == "仅图片 · 720p · 最多 50 条 · 保存文案"
    saved = json.loads(w.subs.path.read_text("utf-8"))
    assert (saved[0]["max_items"], saved[0]["captions"]) == (50, True)
    back = SubscriptionStore.load(w.subs.path).find(IG)
    assert (back.max_items, back.captions) == (50, True)
    junk = Subscription.from_dict({"url": IG, "platform": "instagram", "ident": "nasa", "max_items": "x",
                                   "captions": "yes", "last_outcome": 7, "name_auto": "1"})
    assert (junk.max_items, junk.captions, junk.last_outcome, junk.name_auto) == (None, None, "", False)
    assert Subscription.from_dict({"url": IG, "platform": "instagram", "ident": "n", "max_items": 0}).max_items is None
    _one_off_options(w)
    w.update_subscriptions(list(w.subs.items))
    by = _by_url(w)
    o_ig, o_tt = by[IG].spec.options, by[TT].spec.options
    assert (o_ig.max_items, o_ig.captions, o_ig.images, o_ig.videos, o_ig.max_height) == (50, True, True, False, 720)
    assert (o_tt.max_items, o_tt.captions, o_tt.date_from) == (None, False, None)
    # back to "follow"
    w.subs.set_override([ig.key], None, None, None, max_items=None, captions=None)
    assert not w.subs.find(IG).has_override


def test_override_dialog_and_download_column(win, monkeypatch):
    w = win
    ig, _ = w.subs.add(IG, "NASA")
    tt, _ = w.subs.add(TT, "scout")
    dlg = w._open_subscriptions()
    ed = sd.SubscriptionOverrideDialog([tt], dlg)
    assert ed.max_items.value() == 0 and ed.max_items.text() == "全部" and ed.captions.currentIndex() == 0
    assert ed.values() == (None, None, None) and ed.more_values() == (None, None)
    ed.max_items.setValue(30)
    ed.captions.setCurrentIndex(2)
    assert ed.more_values() == (30, False)
    ed.deleteLater()

    def fake_exec(self):
        self.max_items.setValue(12)
        self.captions.setCurrentIndex(1)
        return QDialog.Accepted

    monkeypatch.setattr(sd.SubscriptionOverrideDialog, "exec", fake_exec)
    assert dlg.edit_override([tt])
    assert (tt.max_items, tt.captions) == (12, True) and "最多 12 条 · 保存文案" in dlg.status.text()
    ed2 = sd.SubscriptionOverrideDialog([tt], dlg)                 # prefilled next time
    assert ed2.max_items.value() == 12 and ed2.captions.currentIndex() == 1
    ed2.deleteLater()
    # 下载内容: the override text, the full effective choice in the tooltip
    cell = dlg.table.item(dlg.row_of(tt), sd.COL_MEDIA)
    assert cell.text() == "最多 12 条 · 保存文案"
    assert "实际下载：图片和视频 · 原画 · 最多 12 条 · 存文案" in cell.toolTip()
    # a row that follows the global choice keeps an empty text (and the follow tooltip) but carries the
    # effective options, painted dimmed into the cell
    nasa = dlg.table.item(dlg.row_of(ig), sd.COL_MEDIA)
    # (the tooltip also says what it downloads: the cell may be too narrow for the dimmed text)
    assert nasa.text() == "" and nasa.toolTip() == "实际下载：图片和视频 · 原画 · 全部\n" + sd.MEDIA_FOLLOW_TIP
    assert nasa.data(sd.EFFECTIVE_ROLE) == "图片和视频 · 原画 · 全部"
    assert "不受主窗口「最多 N 条」「日期范围」影响" in sd.MEDIA_FOLLOW_TIP
    # the column holds the longest effective text in the app font (YaHei UI 9.5 pt: about 187 px; offscreen tests
    # have no such font, so the width is pinned here)
    assert sd.COLUMN_WIDTHS[sd.COL_MEDIA] >= 195 and dlg.table.horizontalHeader().sectionSize(sd.COL_MEDIA) >= 195
    # the override editor: 「跟随主窗口」 is what the choice really follows; the hint no longer denies it
    ed3 = sd.SubscriptionOverrideDialog([ig], dlg)
    assert ed3.captions.itemText(0) == "跟随主窗口（上次开始下载时的选择）"
    hints = [lbl.text() for lbl in ed3.findChildren(QLabel)]
    assert any(t.startswith("只影响之后的更新") and "保存文案" not in t for t in hints), hints
    ed3.deleteLater()
    w.cb_vid.setChecked(False)
    w.s.quality_cap["instagram"] = 720
    w.s.captions = True
    w.max_items.setValue(5)                                         # never part of it
    dlg.refresh()
    nasa = dlg.table.item(dlg.row_of(ig), sd.COL_MEDIA)
    assert nasa.data(sd.EFFECTIVE_ROLE) == "仅图片 · 720p · 全部 · 存文案"
    assert MS.effective_text(w._sub_task_options("tiktok", tt, True, True)) == "图片和视频 · 原画 · 最多 12 条 · 存文案"
    dlg.table.viewport().update()
    QApplication.processEvents()                                    # the delegate paints without errors
    dlg.close()
    QApplication.processEvents()


def test_update_all_in_the_window_marks_new_at_manual_priority(win):
    w = win
    w.subs.add(IG)
    w.subs.add(TT)
    dlg = w._open_subscriptions()
    dlg.btn_update_all.click()
    tasks = list(w.sched.tasks.values())
    assert len(tasks) == 2
    for t in tasks:
        assert t.priority == S.PRIORITY_NORMAL, "queued like any manual task"
        assert t.id in w._auto_ids and w._marks_new(t), "but what it downloads is marked 新, like the tray's update"
    assert "新下载的作品会标「新」" in dlg.status.text()
    assert w._auto_batch == set(), "not an automatic batch: no batch notice"
    for t in tasks:
        w.sched.cancel(t.id)
    dlg.table.selectRow(0)
    dlg.btn_update_sel.click()
    fresh = [t for t in w.sched.tasks.values() if t.id not in {x.id for x in tasks}]
    assert len(fresh) == 1 and not w._marks_new(fresh[0]) and fresh[0].priority == S.PRIORITY_NORMAL
    assert "标「新」" not in dlg.status.text()
    dlg.close()
    QApplication.processEvents()
