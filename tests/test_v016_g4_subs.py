"""v0.16 G4: the 订阅 window's quick fixes (subs-1 / 4 / 5 / 7 / 8, usage-v1, W4), offscreen, no network.

* filtered to YouTube, 「更新显示的 33 个」 queues those 33 - not all 300 (▾ keeps 「更新全部（300 个）」);
* 「移除选中」 asks first (「取消」 removes nothing), writes subscriptions.json.bak, and 「撤销」 brings all 300 back;
* a subscriptions.json full of NUL bytes is copied aside (.damaged), never overwritten, and can be restored from the
  backup or started over;
* 6 selected rows are still 6 after a refresh; a rename is not lost when the table refreshes meanwhile;
* an update whose listing was cut short is a 「部分成功」; a manual update that adds nothing says why.
"""
from __future__ import annotations

import json
from pathlib import Path
import time

import pytest
from PySide6.QtCore import QItemSelection, QItemSelectionModel, Qt
from PySide6.QtWidgets import QAbstractItemView, QApplication, QMessageBox

from cozone.core.models import TaskSpec
from cozone.core.subscriptions import SubscriptionStore, subscriptions_file
from cozone.core.task_state import TaskState
from cozone.gui import subscriptions_dialog as SD
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _close_window(w) -> None:
    w._shutdown()
    w.hide()
    w.deleteLater()
    qt_helpers.flush_deferred_deletes()


@pytest.fixture(autouse=True)
def no_modal(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("a message box opened in a test")
    monkeypatch.setattr(QMessageBox, "exec", boom)


def _spin(cond=lambda: False, timeout=0.2) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def store_of(n_yt: int = 33, n_other: int = 267) -> SubscriptionStore:
    s = SubscriptionStore.load()
    for i in range(n_yt):
        s.add(f"https://www.youtube.com/@channel{i:03d}", save=False)
    for i in range(n_other):
        s.add(f"https://www.instagram.com/user{i:03d}/" if i % 2 else f"https://x.com/user{i:03d}", save=False)
    s.save()
    return s


def dialog(store, **kw):
    queued: list = []
    kw.setdefault("on_update_all", lambda subs: (queued.append(list(subs)), (len(subs), 0))[1])
    dlg = SD.SubscriptionsDialog(store, lambda subs: (queued.append(list(subs)), (len(subs), 0))[1], None, **kw)
    return dlg, queued


def test_update_shown_only_when_filtered(fresh_appdata):
    store = store_of()
    dlg, queued = dialog(store)
    try:
        assert dlg.btn_update_all.text() == "全部更新" and dlg.btn_update_more.isHidden()
        dlg.platform_filter.setCurrentIndex(dlg.platform_filter.findData("youtube"))
        assert dlg.btn_update_all.text() == "更新显示的 33 个" and not dlg.btn_update_more.isHidden()
        assert dlg.btn_update_more.text() == "更多", "a ▾ with a word, not an empty box"
        dlg.btn_update_all.click()
        assert len(queued[-1]) == 33 and {s.platform for s in queued[-1]} == {"youtube"}, "33, not 300"
        assert dlg._update_every.text() == "更新全部（300 个）"
        dlg._update_every.trigger()
        assert len(queued[-1]) == 300
        dlg.platform_filter.setCurrentIndex(0)
        dlg.search.setText("user01")
        assert dlg.btn_update_all.text().startswith("更新显示的 ")
        dlg.search.clear()
        assert dlg.btn_update_all.text() == "全部更新"
        dlg.btn_update_all.click()
        assert len(queued[-1]) == 300
    finally:
        dlg.close()
        dlg.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_remove_asks_backs_up_and_undoes(fresh_appdata, monkeypatch):
    store = store_of()
    f = subscriptions_file()
    size = f.stat().st_size
    dlg, _q = dialog(store)
    asked: list = []
    answer = {"v": False}
    monkeypatch.setattr(dlg, "_confirm_remove", lambda subs: asked.append(len(subs)) or answer["v"])
    try:
        dlg.table.selectAll()
        assert dlg._remove_selected() == 0 and len(store.items) == 300, "「取消」 removes nothing"
        assert asked == [300] and f.stat().st_size == size
        answer["v"] = True
        assert dlg._remove_selected() == 300
        assert len(store.items) == 0 and json.loads(f.read_text("utf-8")) == []
        bak = store.backup_path
        assert len(json.loads(bak.read_text("utf-8"))) == 300, "the list before the removal"
        assert dlg.status.text().startswith("已移除 300 个订阅") and not dlg.btn_undo.isHidden()
        dlg.btn_undo.click()
        assert len(store.items) == 300 and len(json.loads(f.read_text("utf-8"))) == 300
        assert dlg.status.text() == "已撤销：300 个订阅回到列表" and dlg.btn_undo.isHidden()
        assert SubscriptionStore.load().items[0].url == store.items[0].url, "back at their old places"
    finally:
        dlg.close()
        dlg.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_the_real_question_defaults_to_cancel(fresh_appdata, monkeypatch):
    from cozone.gui import guards

    store = store_of(1, 1)
    dlg, _q = dialog(store)
    shown: list = []

    def fake_exec(box):
        shown.append((box.text(), box.defaultButton().text(), box.escapeButton().text()))
        return 0                                       # (nothing clicked: 取消)

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    try:
        dlg.table.selectAll()
        assert dlg._remove_selected() == 0 and len(store.items) == 2
        assert shown and shown[0][0].startswith("移除 2 个订阅？已下载的文件不会删除")
        assert shown[0][1] == guards.CANCEL_TEXT and shown[0][2] == guards.CANCEL_TEXT
    finally:
        dlg.close()
        dlg.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_a_damaged_file_is_set_aside_and_never_overwritten(fresh_appdata):
    store = store_of(3, 3)
    store._write_backup()
    f = subscriptions_file()
    f.write_bytes(b"\x00" * 4096)
    s = SubscriptionStore.load()
    assert len(s.items) == 6 and not s.damaged and s.load_recovered["source"] == "bak"
    aside = Path(s.load_recovered["aside"])
    assert aside.name == "subscriptions.json.bad" and aside.read_bytes() == b"\x00" * 4096
    s.add("https://x.com/newone")
    assert s.save() and aside.read_bytes() == b"\x00" * 4096, "the damaged version stays intact"
    assert len(json.loads(f.read_text("utf-8"))) == 7
    # starting over instead keeps the damaged copy and saves again
    s.backup_path.unlink()
    f.write_text("{not json", "utf-8")
    s2 = SubscriptionStore.load()
    assert s2.damaged and s2.items == []
    s2.start_over()
    s2.add("https://x.com/again")
    assert json.loads(f.read_text("utf-8"))[0]["url"] == "https://x.com/again"


def test_the_window_tells_a_damaged_list(fresh_appdata, og_tmp):
    from cozone.core.settings import Settings
    from cozone.gui import main_window as mw

    subscriptions_file().write_bytes(b"\x00" * 64)
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates, s.last_seen_version = str(og_tmp / "dl"), False, False, "x"
    w = mw.MainWindow(s)
    try:
        assert _spin(lambda: "订阅列表文件 subscriptions.json 读不出来" in w.notices.current, 3)
        assert w.notices.action_labels == ["重新开始", "打开配置文件夹"]
        assert w.notices.trigger_action(0)
        assert not w.subs.damaged
    finally:
        _close_window(w)


def test_a_multi_selection_survives_refreshes(fresh_appdata):
    store = store_of(4, 6)
    dlg, _q = dialog(store)
    try:
        model, sm = dlg.table.model(), dlg.table.selectionModel()
        sel = QItemSelection()
        for row in (0, 2, 3, 5, 7, 9):
            sel.select(model.index(row, 0), model.index(row, model.columnCount() - 1))
        sm.select(sel, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
        keys = {s.key for s in dlg._selected()}
        assert len(keys) == 6
        dlg.refresh()
        assert {s.key for s in dlg._selected()} == keys, "6 stay 6 (it used to leave 1)"
        subs = dlg._selected()
        dlg.set_paused(subs, True)
        dlg.set_interval(dlg._selected(), 24)
        dlg.set_notify(dlg._selected(), False)
        assert {s.key for s in dlg._selected()} == keys
    finally:
        dlg.close()
        dlg.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_a_rename_waits_for_no_refresh(fresh_appdata):
    store = store_of(2, 2)
    dlg, _q = dialog(store)
    try:
        dlg.show()
        dlg.table.sortItems(SD.COL_NAME, Qt.DescendingOrder)
        row = 0
        it = dlg.table.item(row, SD.COL_NAME)
        key = it.data(Qt.UserRole)
        dlg.table.setCurrentItem(it)
        dlg.table.editItem(it)
        _spin()
        assert dlg.table.state() == QAbstractItemView.EditingState
        dlg.refresh()                                  # (a subscription task finished meanwhile)
        assert dlg.table.state() == QAbstractItemView.EditingState and dlg._refresh_pending
        editor = dlg.table.focusWidget() if dlg.table.focusWidget() is not dlg.table else None
        if editor is None:
            editor = dlg.table.viewport().findChildren(SD.QLineEdit)[0]
        editor.setText("新名字")
        dlg.name_delegate.commitData.emit(editor)           # (what Enter in the editor does)
        dlg.name_delegate.closeEditor.emit(editor, SD.QStyledItemDelegate.NoHint)
        _spin(lambda: not dlg._refresh_pending, 1.0)
        assert store.get(key).name == "新名字", "the typed name goes to the row that was edited"
        assert not dlg._refresh_pending
    finally:
        dlg.close()
        dlg.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_an_incomplete_update_is_a_partial_success():
    from cozone.gui.mw_subscriptions import partial_of

    st = TaskState(spec=TaskSpec(url="https://www.instagram.com/a/", platform="instagram", kind="profile",
                                 out_dir="x"))
    st.status, st.ok, st.incomplete = "done", 12, True
    kind, text = partial_of(st)
    assert kind == "incomplete" and text.startswith("更新不完整：列表在中途被中断（新增 12 个文件）")
    st.incomplete = False
    assert partial_of(st) == ("", "")


def test_a_manual_update_that_adds_nothing_says_so(fresh_appdata, og_tmp):
    from cozone.core.settings import Settings
    from cozone.gui import main_window as mw

    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates, s.last_seen_version = str(og_tmp / "dl"), False, False, "x"
    w = mw.MainWindow(s)
    try:
        w._set_paused(True)
        sub, _new = w.subs.add("https://x.com/someone")
        assert w.update_subscriptions([sub]) == (1, 0)
        w.notices.clear()
        assert w._update_all_from_dialog([sub]) == (0, 1)
        assert w.notices.current == "订阅更新：全部 1 个订阅都已在队列中，没有加入新任务"
    finally:
        _close_window(w)


# ====================================================================== review additions
def test_undo_puts_a_removal_from_the_middle_back_in_place(fresh_appdata):
    store = store_of(3, 5)
    order = [s.key for s in store.items]
    assert store.remove([order[1], order[4], order[6]]) == 3
    assert store.undo_remove() == 3
    assert [s.key for s in store.items] == order
    assert [s.key for s in SubscriptionStore.load().items] == order


def test_a_file_that_is_no_list_is_damaged_too(fresh_appdata):
    f = subscriptions_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    text = '{"url": "https://x.com/a"}'
    f.write_text(text, "utf-8")
    s = SubscriptionStore.load()
    assert s.damaged and s.items == []
    assert Path(s.damaged).read_text("utf-8") == text
    s.add("https://x.com/b")
    assert s.save() is False and not f.exists(), "the bad file is preserved separately, never overwritten"


def test_a_selection_survives_a_refresh_of_a_sorted_table(fresh_appdata):
    store = store_of(4, 6)
    dlg, _q = dialog(store)
    try:
        dlg.table.sortByColumn(SD.COL_NAME, Qt.DescendingOrder)      # rows no longer in the store's order
        model, sm = dlg.table.model(), dlg.table.selectionModel()
        sel = QItemSelection()
        for row in (0, 2, 3, 5, 7, 9):
            sel.select(model.index(row, 0), model.index(row, model.columnCount() - 1))
        sm.select(sel, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
        keys = {s.key for s in dlg._selected()}
        assert len(keys) == 6
        dlg.refresh()
        assert {s.key for s in dlg._selected()} == keys, "the same 6 subscriptions, not the same 6 row numbers"
        sm.setCurrentIndex(model.index(5, 0), QItemSelectionModel.NoUpdate)
        current = dlg._sub_at(dlg.table.currentRow()).key
        store.add("https://x.com/zzzzzz", save=False)               # (sorts first: every row moves down one)
        dlg.refresh()
        assert dlg._sub_at(dlg.table.currentRow()).key == current, "the keyboard cursor stays on its subscription"
    finally:
        dlg.close()
        dlg.deleteLater()
        qt_helpers.flush_deferred_deletes()


# ====================================================================== second review additions
def test_the_delete_key_asks_too(fresh_appdata, monkeypatch):
    from PySide6.QtTest import QTest

    store = store_of(2, 2)
    dlg, _q = dialog(store)
    asked: list = []
    monkeypatch.setattr(dlg, "_confirm_remove", lambda subs: asked.append(len(subs)) or False)
    try:
        dlg.show()
        dlg.activateWindow()
        dlg.table.selectAll()
        dlg.table.setFocus()
        _spin(lambda: dlg.table.hasFocus(), 1.0)
        QTest.keyClick(dlg.table, Qt.Key_Delete)
        _spin()
        assert asked == [4] and len(store.items) == 4, "Delete asks like 「移除选中」 (「取消」: nothing goes)"
    finally:
        dlg.close()
        dlg.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_the_damage_notice_offers_the_backup(fresh_appdata, og_tmp):
    from cozone.core.settings import Settings
    from cozone.gui import main_window as mw

    store_of(1, 1)._write_backup()                     # (subscriptions.json.bak: the list before a removal)
    f = subscriptions_file()
    f.write_bytes(b"\x00" * 64)
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates, s.last_seen_version = str(og_tmp / "dl"), False, False, "x"
    w = mw.MainWindow(s)
    try:
        assert _spin(lambda: "已从 subscriptions.json.bak 恢复 2 个订阅" in w.notices.current, 3)
        assert not w.notices.action_labels
        assert len(w.subs.items) == 2 and not w.subs.damaged
        assert len(json.loads(f.read_text("utf-8"))) == 2, "the backup is written back"
        assert "已从 subscriptions.json.bak 恢复 2 个订阅" in w.notices.current
        assert list(f.parent.glob("subscriptions.json.bad*")), "the damaged copy stays"
    finally:
        _close_window(w)


# ====================================================================== integration (safety track)
def test_the_window_says_when_the_backup_could_not_be_written(fresh_appdata, monkeypatch):
    """「移除选中」 when subscriptions.json.bak cannot be written: the status no longer claims a backup."""
    store = store_of(2, 2)
    dlg, _q = dialog(store)
    monkeypatch.setattr(dlg, "_confirm_remove", lambda subs: True)
    real_write = store._write

    def write(f, items):
        if f == store.backup_path:
            raise OSError(28, "磁盘已满")
        real_write(f, items)
    monkeypatch.setattr(store, "_write", write)
    try:
        dlg.table.selectRow(0)
        assert dlg._remove_selected() == 1 and store.backup_written is False
        assert dlg.status.text() == SD.REMOVE_DONE_NOBAK.format(n=1)
        assert "没能备份" in dlg.status.text() and "已备份" not in dlg.status.text()
        assert not dlg.btn_undo.isHidden(), "撤销 still works from memory"
        dlg.btn_undo.click()
        assert len(store.items) == 4
        monkeypatch.setattr(store, "_write", real_write)
        dlg.table.selectRow(0)
        assert dlg._remove_selected() == 1 and store.backup_written is True
        assert dlg.status.text() == SD.REMOVE_DONE.format(n=1)
    finally:
        dlg.close()
        dlg.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_the_window_names_no_copy_when_the_damaged_file_could_not_be_set_aside(fresh_appdata, monkeypatch):
    from cozone.core import durable

    store_of(1, 1)
    subscriptions_file().write_bytes(b"\x00" * 64)

    monkeypatch.setattr(durable, "set_aside", lambda path: None)
    s = SubscriptionStore.load()
    assert s.damaged == str(s.path), "no copy: the store names the file itself"
    dlg, _q = dialog(s)
    try:
        assert dlg.status.text() == SD.DAMAGED_NOCOPY_TEXT
        assert "subscriptions.json）" not in dlg.status.text() and "另存为" not in dlg.status.text()
    finally:
        dlg.close()
        dlg.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_a_manual_update_with_paused_subscriptions_counts_them_apart(fresh_appdata, og_tmp):
    from cozone.core.settings import Settings
    from cozone.gui import main_window as mw
    from cozone.gui import mw_subscriptions as MSUB

    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates, s.last_seen_version = str(og_tmp / "dl"), False, False, "x"
    w = mw.MainWindow(s)
    try:
        w._set_paused(True)
        sub, _new = w.subs.add("https://x.com/someone")
        held, _new = w.subs.add("https://x.com/someone_else")
        held.paused = True
        assert w.update_subscriptions([sub]) == (1, 0)
        w.notices.clear()
        assert w._update_all_from_dialog([sub, held]) == (0, 1)
        assert w.notices.current == MSUB.ALL_QUEUED_PAUSED.format(n=1, paused=1)
        assert "全部" not in w.notices.current
    finally:
        _close_window(w)
