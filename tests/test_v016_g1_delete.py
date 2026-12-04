"""v0.16 G1: 从列表移除 (Delete) asks first with the counts (default 取消), writes the archive, offers 10 s
「撤销」 for the rows that were not downloading (queue order kept, Scheduler.try_restore), stops a downloading one
for good, sends bulk rows back to the bulk queue (never 「已取消」, never the archive); tasks.json is not rewritten
for bulk rows or with the same bytes; 清除完成 never archives bulk rows."""
from __future__ import annotations

import json
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cozone.core.models import TaskSpec
from cozone.core.scheduler import CANCELED, DONE, PAUSED, QUEUED, RUNNING
from cozone.core.settings import Settings, tasks_file
from cozone.gui import main_window as mw
from cozone.gui import mw_tasks as MT
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def win(app, fresh_appdata, og_tmp):
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), False, False
    w = mw.MainWindow(s)
    w._set_paused(True)
    yield w
    w.sched.shutdown()
    w._save_tasks(force=True)
    if w._indexer is not None:
        w._indexer.stop()


def _add(w, i: int, status: str = QUEUED, platform: str = "x", **fields):
    url = f"https://x.com/u/status/{i}" if platform == "x" else f"https://www.instagram.com/user{i}/"
    st = w.sched.add(TaskSpec(url=url, platform=platform, kind="single" if platform == "x" else "profile",
                              out_dir=w.s.out_dir))
    st.status = status
    for k, v in fields.items():
        setattr(st, k, v)
    if status in (DONE, CANCELED):
        st.ended = time.time()
    w.bridge.changed.emit(st)
    return st


def _archived() -> list[dict]:
    f = mw.archive_file()
    return [json.loads(ln) for ln in f.read_text("utf-8").splitlines()] if f.exists() else []


def _answer(monkeypatch, w, yes: bool) -> list:
    asked: list = []
    monkeypatch.setattr(type(w), "_confirm",
                        lambda self, title, text, ok, danger=False: asked.append((title, text, ok, danger)) or yes)
    return asked


def test_ctrl_a_delete_asks_and_cancel_changes_nothing(win, monkeypatch):
    w = win
    tasks = [_add(w, i) for i in range(3)] + [_add(w, 9, DONE, total=1, ok=1)]
    QApplication.processEvents()
    asked = _answer(monkeypatch, w, False)
    w.show()
    w.set_workspace("downloads", focus=True)  # Delete belongs to the focused task table.
    w.table.setFocus()
    QApplication.processEvents()
    QTest.keyClick(w.table, Qt.Key_A, Qt.ControlModifier)
    QApplication.processEvents()
    assert len(w._selected()) == 4
    QTest.keyClick(w.table, Qt.Key_Delete)
    QApplication.processEvents()
    assert len(asked) == 1
    title, text, ok, danger = asked[0]
    assert title == "从列表移除" and "从列表移除这 4 个任务吗？已下载的文件保留。" in text and "3 个在排队" in text
    assert ok == "移除 4 个" and not danger
    assert len(w.sched.tasks) == 4 and w.model.rowCount() == 4 and all(t.status in (QUEUED, DONE) for t in tasks)
    assert not _archived()
    w.hide()


def test_a_few_finished_rows_go_without_a_question(win, monkeypatch):
    w = win
    done = [_add(w, i, DONE, total=1, ok=1) for i in range(3)]
    QApplication.processEvents()
    asked = _answer(monkeypatch, w, False)
    assert w._delete_tasks(done) == 3 and not asked and not w.sched.tasks
    twenty = [_add(w, 10 + i, DONE, total=1, ok=1) for i in range(MT.DELETE_ASK_ROWS)]
    QApplication.processEvents()
    assert w._delete_tasks(twenty) == MT.DELETE_ASK_ROWS and not asked, "20 finished rows: no question"
    many = [_add(w, 40 + i, DONE, total=1, ok=1) for i in range(MT.DELETE_ASK_ROWS + 1)]
    QApplication.processEvents()
    assert w._delete_tasks(many) == 0 and len(asked) == 1, "more than 20 rows: asked"


def test_delete_archives_and_undo_brings_back_what_was_not_running(win, monkeypatch):
    w = win
    a = _add(w, 1)
    b = _add(w, 2, PAUSED)
    c = _add(w, 3, DONE, total=2, ok=2)
    run = _add(w, 4, RUNNING, total=3, ok=1)
    d = _add(w, 5)
    QApplication.processEvents()
    order_before = [t.id for t in w.sched.queue_order()]
    rows_before = [st.id for st in w.model.rows]
    asked = _answer(monkeypatch, w, True)
    assert w._delete_tasks([a, b, c, run]) == 4
    _title, text, _ok, danger = asked[0]
    assert "1 个正在下载：会被停止，不能撤销" in text and "1 个在排队" in text and danger
    assert set(w.sched.tasks) == {d.id} and w.model.rowCount() == 1
    assert "已从列表移除 4 个任务（文件保留）" in w.notices.current and w.notices.action_labels == ["撤销"]
    assert not _archived(), "the archive gets them once 撤销 is no longer possible"
    w.notices.trigger_action(0)                                   # 撤销
    QApplication.processEvents()
    back = {t.spec.url: t for t in w.sched.tasks.values()}
    assert set(back) == {a.spec.url, b.spec.url, c.spec.url, d.spec.url}, "the downloading one is not restored"
    assert back[a.spec.url].status == QUEUED and back[b.spec.url].status == PAUSED and back[c.spec.url].status == DONE
    assert back[a.spec.url].id == a.id and back[a.spec.url].order == a.order
    assert [t.id for t in w.sched.queue_order()] == [x for x in order_before if x != run.id], "queue order kept"
    assert [st.id for st in w.model.rows] == [x for x in rows_before if x != run.id], "rows where they were"
    assert "已撤销：3 个任务回到列表" in w.notices.current
    arch = _archived()
    assert [x["spec"]["id"] for x in arch] == [run.id], "the stopped download stays removed: it goes to the archive"
    assert arch[0]["status"] == CANCELED and arch[0]["message"] == "已从列表移除"
    # a second 撤销 is too late
    assert w._undo_delete(1) == 0 and w.notices.current == MT.UNDO_EXPIRED


def test_the_removal_reaches_the_archive_when_undo_ends(win, monkeypatch):
    w = win
    a = _add(w, 1)
    c = _add(w, 2, DONE, total=1, ok=1)
    QApplication.processEvents()
    _answer(monkeypatch, w, True)
    monkeypatch.setattr(MT, "UNDO_MS", 50)
    assert w._delete_tasks([a, c]) == 2
    t0 = time.time()
    while not _archived() and time.time() - t0 < 3:
        QApplication.processEvents()
        time.sleep(0.02)
    arch = {d["spec"]["id"]: d for d in _archived()}
    assert set(arch) == {a.id, c.id}, "確认后归档多出 N 行"
    assert arch[a.id]["status"] == CANCELED and arch[a.id]["message"] == "已从列表移除" and arch[c.id]["status"] == DONE
    assert w._undo_delete(1) == 0, "撤销 ends with the archive write"
    # a removal still undoable at exit reaches the archive with the exit's save
    e = _add(w, 3, DONE, total=1, ok=1)
    QApplication.processEvents()
    monkeypatch.setattr(MT, "UNDO_MS", 60_000)
    w._delete_tasks([e])
    w._save_tasks(force=True)
    assert e.id in {d["spec"]["id"] for d in _archived()}


def test_bulk_rows_go_back_to_the_bulk_queue(win, monkeypatch):
    w = win
    mine = _add(w, 1, DONE, total=1, ok=1)
    bulk = _add(w, 2)
    bulk_done = _add(w, 3, DONE, total=1, ok=1)
    QApplication.processEvents()
    released: list = []
    monkeypatch.setattr(type(w), "_bulk_owns", lambda self, tid: tid in (bulk.id, bulk_done.id))
    monkeypatch.setattr(type(w), "_bulk_release", lambda self, ids: released.append(set(ids)) or len(ids))
    asked = _answer(monkeypatch, w, True)
    assert w._delete_tasks([mine, bulk]) == 2
    assert released == [{bulk.id}] and "1 个是批量导入的" in asked[0][1]
    assert bulk.status == QUEUED, "a bulk row is not cancelled: the bulk queue takes it back"
    assert "1 个批量导入的任务回到批量管理里暂停" in w.notices.current
    w._commit_delete()
    assert {d["spec"]["id"] for d in _archived()} == {mine.id}, "bulk rows never go to the main archive"
    # 清除完成: the finished bulk row goes back too, not into the archive
    assert w._clear_finished() == 1
    assert released[-1] == {bulk_done.id} and bulk_done.id not in {d["spec"]["id"] for d in _archived()}


def test_tasks_json_is_not_rewritten_for_bulk_rows_or_the_same_bytes(win, monkeypatch):
    """A bulk row's changes set no dirty flag, and a save with the same text writes nothing (v0.15: 32 identical
    rewrites in 15 s of a bulk run)."""
    w = win
    _add(w, 1, DONE, total=1, ok=1)
    rows = [_add(w, 10 + i, RUNNING, total=5, ok=0) for i in range(4)]
    QApplication.processEvents()
    w._save_tasks(force=True)
    writes: list = []
    real = MT.durable.atomic_write_text                      # (v0.17: tasks.json is written through core.durable)
    monkeypatch.setattr(MT.durable, "atomic_write_text", lambda path, text, **kw: (
        writes.append(text) if str(path).endswith("tasks.json") else None) or real(path, text, **kw))
    ids = frozenset(r.id for r in rows)
    monkeypatch.setattr(type(w), "_bulk_owns", lambda self, tid: tid in ids)

    class _Dispatcher:                                       # the bulk queue's side of tasks.json
        task_ids = ids

        @staticmethod
        def regular_snapshot():
            return [d for d in w.sched.snapshot() if d["spec"]["id"] not in ids]

    monkeypatch.setattr(w, "_bulk_dispatcher", _Dispatcher())
    w._save_tasks(force=True)
    writes.clear()
    w._tasks_dirty = False
    for tick in range(150):                                  # about 15 s of a bulk run, events and save timer ticks
        for r in rows:
            r.ok = min(r.total, r.ok + (tick % 7 == 0))
            r.message = f"file {tick}"
            w.bridge.changed.emit(r)
        QApplication.processEvents()
        assert not (w._tasks_dirty or w._progress_dirty), f"a bulk row's change asked for a save ({tick})"
        w._save_tasks()
    assert writes == [], f"{len(writes)} rewrites of tasks.json"
    w._tasks_dirty = True                                    # something else asks for a save: same bytes, no write
    w._save_tasks()
    assert writes == []
    tasks_file().unlink()
    w._save_tasks(force=True)
    assert len(writes) == 1 and tasks_file().exists(), "the exit's save writes a missing file"


def test_the_archive_dialog_has_no_default_button(app, fresh_appdata):
    """Enter in the archive's search box pressed 刷新 (the first button): no button is the default any more."""
    from PySide6.QtWidgets import QPushButton

    from cozone.gui.task_archive import ArchiveDialog

    dlg = ArchiveDialog(None)
    try:
        dlg.show()
        QApplication.processEvents()
        QApplication.processEvents()
        buttons = dlg.findChildren(QPushButton)
        assert buttons and not any(b.isDefault() or b.autoDefault() for b in buttons)
    finally:
        dlg.close()
        dlg.deleteLater()


# ====================================================================== review additions
def test_undo_leaves_out_a_link_queued_again_and_archives_it(win, monkeypatch):
    """撤销 never makes a second unfinished task of one link (Scheduler.try_restore): the removed one stays removed and
    goes to the archive."""
    w = win
    a = _add(w, 1)
    b = _add(w, 2)
    QApplication.processEvents()
    _answer(monkeypatch, w, True)
    assert w._delete_tasks([a, b]) == 2
    again = w.sched.add(TaskSpec(url=a.spec.url, platform="x", kind="single", out_dir=w.s.out_dir))
    QApplication.processEvents()
    w.notices.trigger_action(0)                                   # 撤销
    QApplication.processEvents()
    assert set(w.sched.tasks) == {again.id, b.id}, "the link queued again keeps its one task"
    assert "已撤销：1 个任务回到列表；1 个没有恢复（同一链接已经在队列里）" in w.notices.current
    assert [x["spec"]["id"] for x in _archived()] == [a.id]


def test_an_older_undo_timer_never_ends_a_newer_removal(win, monkeypatch):
    """Each removal has its own 10 s: the timer of an earlier removal (already archived by the next one) must not end
    the undo window of the later one."""
    w = win
    a = _add(w, 1, DONE, total=1, ok=1)
    b = _add(w, 2, DONE, total=1, ok=1)
    QApplication.processEvents()
    _answer(monkeypatch, w, True)
    monkeypatch.setattr(MT, "UNDO_MS", 80)
    w._delete_tasks([a])
    monkeypatch.setattr(MT, "UNDO_MS", 60_000)
    w._delete_tasks([b])                               # (a reaches the archive now: one removal can be undone)
    assert [x["spec"]["id"] for x in _archived()] == [a.id]
    t0 = time.time()
    while time.time() - t0 < 0.4:                      # the first removal's timer fires meanwhile
        QApplication.processEvents()
        time.sleep(0.02)
    assert [x["spec"]["id"] for x in _archived()] == [a.id], "the later removal is still undoable"
    w.notices.trigger_action(0)                        # 撤销 (of b)
    QApplication.processEvents()
    assert b.id in w.sched.tasks and a.id not in w.sched.tasks


def test_the_age_rule_keeps_rows_that_need_a_look():
    """archive_split's 30-day rule (v0.16): 不完整 / 部分失败 / a login problem / 失败 stay in the list; a plain
    完成 and 已取消 go (the count limit still applies to all)."""
    from cozone.core.scheduler import FAILED, NEED_LOGIN, TaskState
    from cozone.gui.task_archive import archive_split, needs_action

    now = time.time()
    rows = {}
    for name, status, fields in (("done", DONE, {}), ("cancel", CANCELED, {}), ("failed", FAILED, {}),
                                 ("incomplete", DONE, {"incomplete": True}), ("partial", DONE, {"fail": 1}),
                                 ("login", DONE, {"error_kind": NEED_LOGIN})):
        st = TaskState(spec=TaskSpec(url=f"https://x.com/u/status/{len(rows) + 1}", platform="x", kind="single",
                                     out_dir="x"))
        st.status, st.ended, st.total, st.ok = status, now - 40 * 86400, 2, 1
        for k, v in fields.items():
            setattr(st, k, v)
        rows[name] = st.to_dict()
    assert {k for k, d in rows.items() if needs_action(d)} == {"failed", "incomplete", "partial", "login"}
    keep, gone = archive_split(list(rows.values()), days=30, keep_n=0, now=now)
    names = {id(d): k for k, d in rows.items()}
    assert {names[id(d)] for d in gone} == {"done", "cancel"}
    assert {names[id(d)] for d in keep} == {"failed", "incomplete", "partial", "login"}
    keep, gone = archive_split(list(rows.values()), days=30, keep_n=1, now=now)
    assert len(keep) == 1, "the count limit still archives rows that need a look"


def test_the_clear_question_keeps_the_rows_by_default(win):
    """清除完成's question (_choose): Enter answers the default 「只清除其余 N 个」, Esc is 「取消」."""
    from PySide6.QtCore import QTimer

    w = win
    seen: list = []

    def answer(key):
        box = QApplication.activeModalWidget()
        seen.append((box.defaultButton().text(), box.escapeButton().text()))
        QTest.keyClick(box, key)

    buttons = [("keep", "只清除其余 3 个"), ("all", "全部清除（5 个）")]
    QTimer.singleShot(0, lambda: answer(Qt.Key_Escape))
    assert w._choose("清除完成", "?", buttons, default="keep") == ""
    QTimer.singleShot(0, lambda: answer(Qt.Key_Return))
    assert w._choose("清除完成", "?", buttons, default="keep") == "keep"
    assert seen == [("只清除其余 3 个", "取消")] * 2


def test_a_paused_row_is_asked_about_like_a_queued_one(win, monkeypatch):
    """A paused task is unfinished (it resumes where it stopped): removing it asks first; 取消 keeps it as it was."""
    w = win
    p = _add(w, 1, PAUSED)
    QApplication.processEvents()
    asked = _answer(monkeypatch, w, False)
    assert w._delete_tasks([p]) == 0 and len(asked) == 1
    assert "1 个已暂停：不再继续下载" in asked[0][1] and "排队" not in asked[0][1]
    assert p.id in w.sched.tasks and p.status == PAUSED and w.model.rowCount() == 1


def test_undo_gives_a_queued_task_the_settings_of_now(win, monkeypatch, og_tmp):
    """A task 撤销 brings back starts with the download folder (proxy, cookies) as set now, like a restored one."""
    w = win
    a = _add(w, 1)
    QApplication.processEvents()
    _answer(monkeypatch, w, True)
    assert w._delete_tasks([a]) == 1
    w.s.out_dir = str(og_tmp / "elsewhere")
    w.notices.trigger_action(0)                                   # 撤销
    QApplication.processEvents()
    back = next(t for t in w.sched.tasks.values() if t.spec.url == a.spec.url)
    assert back.status == QUEUED and back.spec.out_dir == w.s.out_dir
