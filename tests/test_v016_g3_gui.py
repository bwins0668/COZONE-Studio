"""v0.16 G3: the bulk queue in the real main window and the bulk manager (offscreen): the start-up hold and its
persistent notice, 继续队列, the C10 release, pasting a link a paused batch holds, the breaker's notice, closing the
bulk manager during an import, the exit during an import, the platform column / chips / menu and the cancel check."""
from __future__ import annotations

import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core.bulk_dispatch import resident_cap
from cozone.core.bulk_queue import BulkQueue
from cozone.core.settings import Settings, app_dir
from cozone.core.task_state import DONE, QUEUED
from cozone.gui import bulk_dialog as UI
from cozone.gui import mw_bulk as MB
from cozone.gui.bulk_dialog import BulkDialog
from cozone.gui.main_window import MainWindow
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def pump(pred, timeout=8.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


def x_links(n, start=0):
    return [f"https://x.com/g3gui/status/{3000 + i}" for i in range(start, start + n)]


@pytest.fixture
def make_window(app, fresh_appdata, og_tmp, monkeypatch):
    made = []

    def build(**kw):
        s = Settings(out_dir=str(og_tmp / "downloads"), check_updates=False, restore_tasks=False,
                     minimize_to_tray=False)
        for k, v in kw.items():
            setattr(s, k, v)
        w = MainWindow(s)
        w.sched.paused = True                                  # (no worker ever starts)
        # (no pacing here: with nothing ever starting, a paced platform would admit one row at a time)
        w._bulk_dispatcher.pacing = lambda platform: None
        monkeypatch.setattr(w, "_bulk_approve", lambda batch: True)
        made.append(w)
        QApplication.processEvents()                           # (_startup_hooks)
        return w

    yield build
    for w in made:
        w._shutdown()
        w.hide()


def test_a_normal_start_holds_the_batches_with_a_notice_that_stays_and_continue_queue_resumes_them(make_window):
    store = BulkQueue(app_dir() / "bulk_queue.db")
    batch = store.import_text("\n".join(x_links(7)))
    assert batch["status"] == "ready"
    w = make_window()
    assert store.batch_status(batch["id"]) == "paused"
    assert pump(lambda: "上次没下完的批量任务已暂停" in w.notices.sticky)
    assert w.notices.action_labels[0] == "继续批量下载（7 条待处理）"
    assert pump(lambda: w._bulk_summary().held == 7)
    assert not w._bulk_dispatcher.task_ids
    w._set_paused(False)                                       # 继续队列 also resumes the held batch
    w.sched.paused = True
    cap = resident_cap(w.s.limits.get("x", 2))                # (X: at most max(4, 2 x its limit) resident rows)
    assert pump(lambda: len(w._bulk_dispatcher.task_ids) == min(7, cap))
    assert store.batch_status(batch["id"]) == "ready" and not w.notices.sticky
    assert w._bulk_resume_held() == 0


def test_with_resume_on_start_the_batches_go_on_without_a_notice(make_window):
    store = BulkQueue(app_dir() / "bulk_queue.db")
    batch = store.import_text("\n".join(x_links(3)))
    # (v0.17: the rows may be in the list before the start-up hooks run - then the once-per-upgrade 「我使用的平台」
    # hint would be the notice; it is no bulk notice, so this start counts as one after the hint was shown)
    from cozone import __version__
    w = make_window(bulk_resume_on_start=True, last_seen_version=__version__)
    assert pump(lambda: len(w._bulk_dispatcher.task_ids) == 3)
    assert store.batch_status(batch["id"]) == "ready" and not w.notices.sticky


def test_deleted_bulk_rows_wait_held_and_finished_ones_keep_their_outcome(make_window):
    w = make_window()
    store = w._bulk_store
    b = store.import_text("\n".join(x_links(4, 100)))["id"]
    w._bulk_action(b, "resume")
    assert pump(lambda: len(w._bulk_dispatcher.task_ids) == 4)
    rows = [w.sched.tasks[t] for t in sorted(w._bulk_dispatcher.task_ids)]
    rows[0].status, rows[0].ok = DONE, 1
    assert w._bulk_release({st.id for st in rows}) == 4
    assert w.model.rowCount() == 0                             # they leave the main list at once
    assert pump(lambda: not w._bulk_dispatcher.task_ids)
    assert store.get_item_by_task_id(rows[0].id).status == "done"
    held = {r["task_id"] for r in store.page_items(b, status="held")}
    assert held == {st.id for st in rows[1:]}
    time.sleep(0.6)
    QApplication.processEvents()
    assert not w._bulk_dispatcher.task_ids                     # never claimed again on their own
    w._bulk_action(b, "release")                               # 「继续这些」
    assert pump(lambda: len(w._bulk_dispatcher.task_ids) == 3)


def test_a_link_a_paused_batch_holds_starts_at_once_when_pasted(make_window):
    w = make_window()
    links = x_links(3, 200)
    b = w._bulk_store.import_text("\n".join(links), {"_start_paused": True})
    assert b["status"] == "paused"
    w.input.setPlainText(links[1])
    w._add_tasks()
    assert any(st.spec.url == links[1] and st.status == QUEUED for st in w.sched.tasks.values())
    assert not w._bulk_has_active(links[1]) and not w._bulk_has_active("http://[x")


def test_the_breaker_notice_offers_login_skip_and_go_on(make_window, monkeypatch):
    w = make_window()
    calls = []
    monkeypatch.setattr(w._bulk_dispatcher, "action", lambda *a, **k: calls.append((a, k)))
    info = {"batch_id": "b1", "name": "links.txt", "platform": "instagram", "reason": "need_login", "pending": 2984}
    w.bridge.bulk_update.emit({"breaker": info})
    assert pump(lambda: "Instagram 需要登录：这批（links.txt）的后续链接已暂停" in w.notices.sticky)
    assert w.notices.action_labels == ["登录 Instagram", "跳过 Instagram", "仍然继续"]
    w.bridge.bulk_update.emit({"breaker": dict(info, batch_id="b2", name="second.txt", pending=10)})
    assert pump(lambda: "这批（second.txt）的后续链接已暂停" in w.notices.sticky)
    assert {getattr(e, "key", "") for e in w.notices.history if getattr(e, "key", "").startswith(MB.BREAKER_KEY)} == \
        {MB.breaker_key("b1", "instagram"), MB.breaker_key("b2", "instagram")}
    assert w.notices.trigger_action(2)                                 # 仍然继续
    assert calls and calls[0][0][:2] == ("b2", "release") and calls[0][1]["platform"] == "instagram"
    assert "这批（links.txt）的后续链接已暂停" in w.notices.sticky, "continuing b2 keeps b1's separate hold visible"
    w.bridge.bulk_update.emit({"breaker": info})
    assert pump(lambda: bool(w.notices.sticky))
    assert w.notices.trigger_action(1)                                 # 跳过: the hold stays
    assert not w.notices.sticky and len(calls) == 1


def test_the_bulk_notices_wait_for_the_user_under_later_notices(make_window, monkeypatch):
    """The start-up hold's 「继续批量下载」 and the breaker's notice wait for the user (important notices): a later
    routine notice covers them for a while only, and one waits under the other until it is over."""
    BulkQueue(app_dir() / "bulk_queue.db").import_text("\n".join(x_links(5, 400)))
    w = make_window()
    monkeypatch.setattr(w._bulk_dispatcher, "action", lambda *a, **k: None)
    assert pump(lambda: "上次没下完的批量任务已暂停" in w.notices.sticky)
    w.notify("3 个 Instagram 任务需要登录", key="login:instagram")          # (a routine persistent notice)
    assert w.notices.current == "3 个 Instagram 任务需要登录"
    assert "上次没下完的批量任务已暂停" in w.notices.sticky, "it comes back after a while, with its button"
    w.notices._expire()                                                     # (the 15 s are over)
    assert w.notices.action_labels[0] == "继续批量下载（5 条待处理）"
    info = {"batch_id": "b1", "name": "links.txt", "platform": "instagram", "reason": "need_login", "pending": 40}
    w.bridge.bulk_update.emit({"breaker": info})
    assert pump(lambda: "这批（links.txt）的后续链接已暂停" in w.notices.sticky)
    assert w.notices.held_keys == [MB.HELD_KEY]
    assert w.notices.trigger_action(1)                                     # 跳过 Instagram: that notice is over
    assert "上次没下完的批量任务已暂停" in w.notices.sticky
    w.notices._expire()                                                     # (the short 「保持暂停」 note is over)
    assert w.notices.action_labels == ["继续批量下载（5 条待处理）", "批量管理"]


def test_closing_the_bulk_manager_during_an_import_lets_it_finish(make_window):
    w = make_window()
    dialog = w._open_bulk()
    assert dialog.wait_idle()
    text = "\n".join(f"https://www.douyin.com/video/7{i:018d}" for i in range(6000))
    assert dialog.import_text(text)
    dialog.reject()                                                    # Esc / ✕ while it runs
    assert not dialog.isVisible()
    assert pump(lambda: dialog._import_worker is None, 60)
    assert pump(lambda: w._bulk_store.list_batches()[0]["status"] == "paused")     # .19 receive waits for explicit Start
    assert not w._bulk_dispatcher.task_ids
    assert w._bulk_store.list_batches()[0]["accepted"] == 6000


def test_the_exit_during_an_import_stops_it_resumable(app, og_tmp, fresh_appdata):
    store = BulkQueue(og_tmp / "q.sqlite3")
    dialog = BulkDialog(store, task_defaults={"platforms": {}})
    try:
        assert dialog.wait_idle()
        flush = store._flush
        entered = []

        def slow(*args, **kwargs):
            entered.append(1)
            flush(*args, **kwargs)
            time.sleep(0.05)

        store._flush = slow
        assert dialog.import_text("\n".join(f"https://x.com/exit/status/{i}" for i in range(20000)))
        assert pump(lambda: len(entered) >= 2, 20)
        dialog.shutdown(halt=True)                                     # (MainWindow._stop_bulk at the exit)
        from cozone.gui.qthreads import wait_orphans
        assert wait_orphans()                                         # .19 shutdown itself never waits on source I/O
        batch = store.list_batches()[0]
        assert batch["status"] == "importing" and 0 < batch["accepted"] < 20000
        store._flush = flush
        again = BulkQueue(store.path)
        again.recover_claims()
        row = again.get_batch(batch["id"])
        assert row["status"] == "interrupted" and UI.BATCH_LABELS["interrupted"] == "整理中断，可恢复"
        assert again.resume_import(batch["id"])["accepted"] == 20000
    finally:
        dialog.shutdown()
        dialog.deleteLater()
        qt_helpers.flush_deferred_deletes()


@pytest.fixture
def manager(app, og_tmp, fresh_appdata):
    store = BulkQueue(og_tmp / "m.sqlite3")
    store.ensure_v016_schema()
    text = "\n".join([f"https://www.instagram.com/p/G3m{i:04d}/" for i in range(30)] + x_links(20, 500)
                     + [f"https://www.douyin.com/video/7{i:018d}" for i in range(10)])
    batch = store.import_text(text, name="混合清单")
    items = store.claim(12)
    store.settle(items[0].id, "failed", "需要登录")
    store.settle(items[1].id, "done")
    store.hold_platform(batch["id"], "instagram", "need_login")
    states = {"x": ("paused", None)}
    dialog = BulkDialog(store, task_defaults={"platforms": {}}, platform_states=lambda: states)
    dialog.resize(1120, 700)
    dialog.show()
    assert dialog.wait_idle()
    yield dialog, store, batch["id"]
    dialog.shutdown()
    dialog.close()
    dialog.deleteLater()
    qt_helpers.flush_deferred_deletes()


def test_the_bulk_manager_shows_platforms_with_counts_states_and_a_platform_column(manager):
    dialog, store, b = manager
    facets = {f.key: f for f in dialog.platform_model.facets()}
    assert [k for k in facets] == ["instagram", "x", "douyin"]
    assert (facets["instagram"].count, facets["x"].count, facets["douyin"].count) == (30, 20, 10)
    assert facets["instagram"].badge == "需登录" and facets["x"].badge == "⏸"
    assert dialog.platform_bar.title == "平台" and dialog.platform_model.total() == 60
    assert UI.ITEM_COLUMNS[0] == "平台" and dialog.item_table.item(0, 0).text() == "Instagram"
    dialog.platform_model.pick("x")
    assert dialog.wait_idle()
    assert dialog.item_table.rowCount() == 20
    assert {dialog.item_table.item(r, 0).text() for r in range(20)} == {"X / Twitter"}
    dialog.status_filter.setCurrentIndex(dialog.status_filter.findData("failed"))
    assert dialog.wait_idle()
    assert {f.key: f.count for f in dialog.platform_model.facets()} == {"instagram": 1, "x": 0, "douyin": 0}


def test_the_platform_menu_asks_the_owner_and_cancel_asks_with_the_count(manager, monkeypatch):
    dialog, store, b = manager
    asked = []
    dialog.platform_action.connect(lambda *a: asked.append(a))
    shown = []

    class Menu(UI.QMenu):
        def exec(self, *a, **k):
            shown.append([act.text() for act in self.actions()])
            self.actions()[0].trigger()

    monkeypatch.setattr(UI, "QMenu", Menu)
    dialog._platform_menu("instagram", dialog.mapToGlobal(dialog.rect().center()))
    assert shown[0][0] == "暂停 Instagram" and shown[0][1].startswith("继续这批的 Instagram")
    assert shown[0][2] == "重试 Instagram 的失败（1 条）"
    dialog._platform_menu("x", dialog.mapToGlobal(dialog.rect().center()))
    assert shown[1][0] == "继续 X / Twitter"
    assert asked == [(b, "instagram", "pause"), (b, "x", "resume")]
    prompts = []
    monkeypatch.setattr(UI.QMessageBox, "question", lambda *a: prompts.append(a[2:5]) or UI.QMessageBox.No)
    actions = []
    dialog.batch_action.connect(lambda *a: actions.append(a))
    dialog.cancel_btn.click()
    assert [p[0] for p in prompts] == ["取消这批剩下的 58 条链接吗？已下载的文件会保留。"] and actions == []
    assert prompts[0][2] == UI.QMessageBox.No                         # (「否」 is the default answer)


def test_enter_presses_nothing_and_ten_rows_show_at_1280x800(manager):
    dialog, store, b = manager
    from PySide6.QtWidgets import QPushButton
    assert not any(btn.isDefault() or btn.autoDefault() for btn in dialog.findChildren(QPushButton))
    QApplication.processEvents()
    table = dialog.item_table
    rows = table.viewport().height() // table.verticalHeader().defaultSectionSize()
    assert dialog.height() <= 760 and rows >= 10, (dialog.height(), rows)
    assert not dialog.details.isVisible()
    dialog.details_btn.click()
    assert dialog.details.isVisible()


def test_a_finished_batch_is_told_once_with_its_outcome(make_window):
    w = make_window()
    b = w._bulk_store.import_text("\n".join(x_links(3, 300)))["id"]
    w._bulk_action(b, "resume")
    assert pump(lambda: len(w._bulk_dispatcher.task_ids) == 3)
    rows = [w.sched.tasks[t] for t in w._bulk_dispatcher.task_ids]
    rows[0].status = "failed"
    for st in rows[1:]:
        st.status = DONE
    assert pump(lambda: "批量下载完成：完成 2 · 失败 1" in w.notices.current)
    assert w.notices.action_labels == ["查看失败"]
    assert w.notices.trigger_action(0) and w._bulk_dialog.status_filter.currentData() == "failed"


def test_the_bulk_manager_remembers_its_platform_filter_but_not_one_the_batch_lacks(manager, og_tmp):
    dialog, store, b = manager
    dialog.platform_model.pick("douyin")
    assert dialog.wait_idle()
    dialog.hide()                                           # (bulk/geometry and bulk/platforms are saved)
    again = BulkDialog(store, task_defaults={"platforms": {}})
    try:
        assert again.wait_idle() and again.platform_model.selection() == {"douyin"}
        assert again.item_table.rowCount() == 10
    finally:
        again.shutdown()
        again.deleteLater()
    other = BulkQueue(og_tmp / "other.sqlite3")
    other.import_text("\n".join(x_links(3, 900)))
    third = BulkDialog(other, task_defaults={"platforms": {}})
    try:
        assert third.wait_idle() and pump(lambda: not third.platform_model.selection())
        assert third.wait_idle() and third.item_table.rowCount() == 3
    finally:
        third.shutdown()
        third.deleteLater()
        qt_helpers.flush_deferred_deletes()


# ---------------------------------------------------------------- added by the independent review of G3
def test_the_bulk_manager_refreshes_by_itself_at_most_once_a_second_and_never_while_hidden(manager, monkeypatch):
    dialog, store, b = manager
    reads = []
    real = store.list_batches
    monkeypatch.setattr(store, "list_batches", lambda *a, **k: reads.append(time.monotonic()) or real(*a, **k))
    for _ in range(5):                                       # (the dispatcher's events come in bursts)
        dialog.refresh(auto=True)
    assert dialog.wait_idle()
    assert 1 <= len(reads) <= 2 and all(b - a >= 0.8 for a, b in zip(reads, reads[1:], strict=False)), reads
    dialog.hide()
    reads.clear()
    for _ in range(3):
        dialog.refresh(auto=True)
    assert dialog.wait_idle() and reads == []


def test_the_tables_line_cells_up_with_their_headers_clear_of_the_selection_bar(manager):
    from PySide6.QtCore import Qt

    from cozone.gui import theme
    dialog, store, b = manager
    head = dialog.batch_table.horizontalHeaderItem
    assert all(head(c).textAlignment() & Qt.AlignRight for c in UI.NUMBER_COLUMNS) and UI.NUMBER_COLUMNS[0] == 2
    css = theme.stylesheet(theme.current())
    assert "QTableWidget#bulkBatches::item" in css and "QTableWidget#bulkItems QHeaderView::section" in css
    assert "1–" in dialog.item_page_label.text() and "60 条" in dialog.item_page_label.text()


def test_the_main_window_side_of_the_platform_menu_the_login_and_the_platform_state(make_window, monkeypatch):
    w = make_window()
    calls, wakes = [], []
    monkeypatch.setattr(w._bulk_dispatcher, "action", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(w._bulk_dispatcher, "login_saved", lambda p: calls.append((("login", p), {})))
    monkeypatch.setattr(w._bulk_dispatcher, "wake", lambda: wakes.append(1))
    w._bulk_platform_action("b1", "instagram", "pause")
    assert w.sched.platform_block("instagram") == "paused"
    assert pump(lambda: bool(wakes))                                   # (a platform state wakes the bulk queue)
    w._bulk_platform_action("b1", "instagram", "resume")              # 继续 X also goes on with X in this batch
    assert w.sched.platform_block("instagram") != "paused"
    assert calls[-1][0][:2] == ("b1", "release") and calls[-1][1]["platform"] == "instagram"
    info = {"batch_id": "b1", "name": "links.txt", "platform": "instagram", "reason": "need_login", "pending": 9}
    w.bridge.bulk_update.emit({"breaker": info})
    assert pump(lambda: bool(w.notices.sticky))
    w._bulk_login_saved("instagram")                                  # (a login saved in 登录管理, through G4)
    assert calls[-1][0] == ("login", "instagram") and not w.notices.sticky
