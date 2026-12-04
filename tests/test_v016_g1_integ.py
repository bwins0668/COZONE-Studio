"""v0.16 integration fixes of the main window (offscreen): the login entry listed once in the task menu, the status
bar counting logins as the login notices do, the platform pause notice counting the bulk rows apart, the plain file
count of a listing still being read, the scoped buttons saying when there is nothing to do, the 补齐 question naming
how Instagram runs, the 下载选项 caption following 设置, and a removal still undoable when the program is killed
(child process): its rows reach the archive at the next start."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import task_display as TD
from cozone.core.models import TaskSpec
from cozone.core.scheduler import DONE, FAILED, NEED_LOGIN, NEED_VERIFY, QUEUED, RUNNING
from cozone.core.settings import Settings, tasks_file
from cozone.gui import main_window as mw
from cozone.gui import mw_tasks as MT
from cozone.gui import task_model as TM
from cozone.gui.task_archive import read_archive
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _window(og_tmp, restore: bool = False) -> mw.MainWindow:
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), restore, False
    w = mw.MainWindow(s)
    w._set_paused(True)
    return w


@pytest.fixture()
def win(app, fresh_appdata, og_tmp):
    w = _window(og_tmp)
    yield w
    w.sched.shutdown()
    w._save_tasks(force=True)
    if w._indexer is not None:
        w._indexer.stop()


URL = {"instagram": "https://www.instagram.com/u{i}/", "douyin": "https://www.douyin.com/user/MS4wLjABAAAA{i}",
       "x": "https://x.com/u{i}/status/{i}"}


def _add(w, platform: str, i: int, status: str = QUEUED, **fields):
    kind = "single" if platform == "x" else "profile"
    st = w.sched.add(TaskSpec(url=URL[platform].format(i=i), platform=platform, kind=kind, out_dir=w.s.out_dir))
    st.status = status
    for k, v in fields.items():
        setattr(st, k, v)
    if status not in (QUEUED, RUNNING):
        st.ended = time.time()
    w.bridge.changed.emit(st)
    return st


class _Menu(mw.QMenu):
    last = None

    def exec(self, *a, **k):
        _Menu.last = self


def _menu(w, monkeypatch, tasks) -> list[str]:
    monkeypatch.setattr(MT, "QMenu", _Menu)
    QApplication.processEvents()
    w._reselect([t.id for t in tasks])
    w._context_menu(w.table.viewport().rect().center())
    return [a.text().split("\t")[0] for a in _Menu.last.actions() if not a.isSeparator()]


def test_a_task_that_needs_a_login_offers_the_login_once(win, monkeypatch):
    w = win
    need = _add(w, "douyin", 1, NEED_LOGIN, error_kind="need_login")
    verify = _add(w, "douyin", 2, NEED_VERIFY, error_kind="need_verify")
    entries = _menu(w, monkeypatch, [need])
    assert entries[0] == "登录 抖音 并重试", entries
    assert [e for e in entries if e.startswith("登录 抖音")] == ["登录 抖音 并重试"], entries
    # a verification: mw_safety's verification entry first, 处理验证, and the plain login retry (another way on) once
    entries = _menu(w, monkeypatch, [verify])
    assert "处理验证（抖音）" in entries and not entries[0].startswith("登录 "), entries
    assert [e for e in entries if e.startswith("登录 抖音")] == ["登录 抖音 后重试"], entries
    entries = _menu(w, monkeypatch, [verify, need])
    assert [e for e in entries if e.startswith("登录 抖音")] == ["登录 抖音 并重试"], entries


def test_the_status_bar_counts_logins_as_the_login_notice_does(win):
    w = win
    _add(w, "instagram", 1, NEED_LOGIN, error_kind="need_login")
    _add(w, "instagram", 2, FAILED, error_reason="anon_refused")
    _add(w, "instagram", 3, FAILED, error_reason="login_expired")
    _add(w, "instagram", 4, FAILED, error_reason="challenge")
    _add(w, "x", 5, FAILED)                               # (a plain failure counts nowhere)
    QApplication.processEvents()
    w._update_status()
    assert "3 个任务需要登录" in w.status_text and "1 个任务需要验证" in w.status_text, w.status_text
    assert MT.need_counts(list(w.sched.tasks.values())) == (3, 1)
    assert len(w._login_waiting("instagram")) == 3               # (the one notice of mw_safety counts the same)


def test_pausing_a_platform_counts_its_bulk_rows_apart(win, monkeypatch):
    w = win
    mine = _add(w, "instagram", 1)
    bulk = {_add(w, "instagram", i).id for i in (2, 3)}
    monkeypatch.setattr(w, "_bulk_owns", lambda tid: tid in bulk)
    said = []
    monkeypatch.setattr(w, "notify", lambda text, **k: said.append(text))
    assert w._pause_platform("instagram") == 3
    assert said[-1] == ("已暂停 Instagram：停下了 1 个任务，另有 2 条批量任务回到批量管理等待；"
                        "之后加入的 Instagram 任务也会等着，直到「继续本平台」")
    w._resume_platform("instagram")
    bulk.add(mine.id)
    assert w._pause_platform("instagram") == 3
    assert said[-1] == ("已暂停 Instagram：3 条批量任务回到批量管理等待；"
                        "之后加入的 Instagram 任务也会等着，直到「继续本平台」")
    w._resume_platform("instagram")
    bulk.clear()
    assert w._pause_platform("instagram") == 3 and said[-1].startswith("已暂停 Instagram：停下了 3 个任务；")


def test_a_listing_still_being_read_shows_a_plain_file_count(win):
    w = win
    st = _add(w, "instagram", 1, RUNNING, total=1830, ok=1702, skip=118)
    single = _add(w, "x", 2, RUNNING, total=4, ok=1)
    QApplication.processEvents()

    def files(t):
        return w.model.data(w.model.index(w.model._index[t.id], TM.COL_FILES))

    assert TD.progress_mode(st) == "count" and files(st) == "1,820"
    assert files(single) == "1/4"                         # (a single work: the share is real)
    st.listing_settled = True
    w.bridge.changed.emit(st)
    QApplication.processEvents()
    assert TD.progress_mode(st) == "ratio" and files(st) == "1820/1830"


def test_the_scoped_buttons_say_when_there_is_nothing_to_do(win, monkeypatch):
    w = win
    _add(w, "instagram", 1)
    QApplication.processEvents()
    said = []
    monkeypatch.setattr(w, "notify", lambda text, **k: said.append(text))
    assert w._clear_finished_scoped() == 0 and said[-1] == "没有可清除的已完成任务"
    assert w._retry_failed_scoped() == 0 and said[-1] == "没有失败的任务"
    w.platform_facets.pick("instagram")
    QApplication.processEvents()
    w._recount_chips()
    assert w.clear_act.text() == "清除完成（Instagram 0）"
    assert w._clear_finished_scoped() == 0 and said[-1] == "没有可清除的已完成任务"


def test_complete_incomplete_says_how_instagram_will_run(win, monkeypatch):
    w = win
    _add(w, "instagram", 1, DONE, total=3, ok=2, incomplete=True)
    QApplication.processEvents()
    asked = []
    monkeypatch.setattr(w, "_confirm", lambda title, text, ok, danger=False: asked.append(text) or False)
    w.s.limits = dict(w.s.limits, instagram=1)
    w.s.ig_pacing = {"mode": "on"}
    assert w._complete_incomplete() == 0
    assert "其中 1 个是 Instagram：同时只下 1 个，一个一个来（主页之间会休息一会儿）。" in asked[-1], asked[-1]
    w.s.limits["instagram"] = 2
    w.s.ig_pacing = {"mode": "off"}
    w._complete_incomplete()
    assert "其中 1 个是 Instagram：同时最多下 2 个。" in asked[-1] and "休息" not in asked[-1], asked[-1]
    w.s.ig_pacing = {"mode": "after_block"}
    w._complete_incomplete()
    assert "同时最多下 2 个（被跳回首页后的一段时间里，主页之间会休息一会儿）。" in asked[-1], asked[-1]


def test_the_options_card_names_the_stop_number_set_now(win):
    w = win
    assert w.incr_caption.text() == f"连续遇到 {w.s.stop_on_existing} 个已下载的作品就停止翻页"
    w.s.stop_on_existing = 25                             # (changed in 设置 after the start)
    w._toggle_options()
    try:
        assert w.incr_caption.text() == "连续遇到 25 个已下载的作品就停止翻页"
    finally:
        w.options_flyout.dismiss()


# ---------------------------------------------------------------- a kill inside the undo window (child process)
CRASH_CHILD = r'''
import sys, time
from PySide6.QtWidgets import QApplication
app = QApplication(sys.argv)
from cozone.core.models import TaskSpec
from cozone.core.scheduler import DONE
from cozone.core.settings import Settings
from cozone.gui.main_window import MainWindow
s = Settings.load()
s.out_dir, s.restore_tasks, s.check_updates = sys.argv[1], True, False
w = MainWindow(s)
w._set_paused(True)
rows = []
for i in range(3):
    st = w.sched.add(TaskSpec(url=f"https://x.com/undo{i}/status/{i + 1}", platform="x", kind="single",
                              out_dir=s.out_dir))
    st.status, st.ok, st.ended = DONE, 1, time.time()
    w.bridge.changed.emit(st)
    rows.append(st)
app.processEvents()
w._tasks_dirty = True
w._save_tasks()                       # (tasks.json with the three rows)
assert w._delete_tasks(rows, ask=False) == 3
w._save_tasks()                       # (the 3 s save: tasks.json without them; 撤销 is still offered)
print("REMOVED " + ",".join(st.id for st in rows), flush=True)
end = time.monotonic() + 8.0          # (inside the 10 s undo window: the test kills the process now)
while time.monotonic() < end:
    app.processEvents()
    time.sleep(0.02)
print("NOT KILLED", flush=True)
'''


def test_a_kill_inside_the_undo_window_keeps_the_removed_rows_for_the_archive(app, fresh_appdata, og_tmp,
                                                                               child_env):
    out = og_tmp / "dl"
    out.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen([sys.executable, "-X", "utf8", "-c", CRASH_CHILD, str(out)], cwd=str(ROOT),
                            env=child_env(appdata=fresh_appdata.parent), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    ids, lines = [], []
    try:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            lines.append(line)
            if line.startswith("REMOVED "):
                ids = line.split()[1].split(",")
                proc.kill()                               # (TerminateProcess: no exit save, no undo timer)
                break
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(30)
    assert len(ids) == 3, "".join(lines)[-2000:]
    saved = {d["spec"]["id"] for d in json.loads(tasks_file().read_text("utf-8"))}
    assert not saved & set(ids) and not {d["spec"]["id"] for d in read_archive()} & set(ids)
    assert tasks_file().with_name(MT.REMOVED_FILE).exists()
    w = _window(og_tmp, restore=True)                     # the next start on the same %APPDATA%
    try:
        archived = {d["spec"]["id"]: d for d in read_archive()}
        assert set(ids) <= set(archived) and all(archived[i]["status"] == DONE for i in ids)
        assert not set(ids) & set(w.sched.tasks) and not tasks_file().with_name(MT.REMOVED_FILE).exists()
    finally:
        w.sched.shutdown()
        if w._indexer is not None:
            w._indexer.stop()


def test_undo_and_the_end_of_the_window_drop_the_kept_removal(win):
    w = win
    rows = [_add(w, "x", i, DONE, ok=1) for i in (1, 2)]
    QApplication.processEvents()
    kept = tasks_file().with_name(MT.REMOVED_FILE)
    assert w._delete_tasks(rows, ask=False) == 2
    assert {d["spec"]["id"] for d in json.loads(kept.read_text("utf-8"))} == {st.id for st in rows}
    assert w._undo_delete(w._pending_delete["token"]) == 2 and not kept.exists()
    assert w._delete_tasks(list(w.sched.tasks.values()), ask=False) == 2 and kept.exists()
    assert w._commit_delete() == 2 and not kept.exists()


def test_a_removal_whose_archive_write_failed_is_kept_with_the_next_one(win, monkeypatch):
    """The archive cannot be written when a removal's undo window ends (a full drive, a locked file): its rows stay in
    the kept copy, and a later removal - or a failed 撤销 - keeps them with its own instead of overwriting them."""
    w = win
    kept = tasks_file().with_name(MT.REMOVED_FILE)
    real = MT.append_archive
    fail = {"on": True}
    monkeypatch.setattr(MT, "append_archive", lambda rows, *a, **k: 0 if fail["on"] else real(rows, *a, **k))
    first = [_add(w, "x", i, DONE, ok=1) for i in (11, 12)]
    later = [_add(w, "x", i, DONE, ok=1) for i in (13, 14)]
    QApplication.processEvents()

    def kept_ids() -> set:
        return {d["spec"]["id"] for d in json.loads(kept.read_text("utf-8"))}

    assert w._delete_tasks(first, ask=False) == 2
    assert w._commit_delete() == 0 and kept_ids() == {st.id for st in first}        # (the end of the undo window)
    assert w._delete_tasks(later[:1], ask=False) == 1
    assert kept_ids() == {st.id for st in first + later[:1]}, "the failed removal is still kept"
    assert w._undo_delete(w._pending_delete["token"]) == 1                           # 撤销: the archive still fails
    assert w._delete_tasks(later[1:], ask=False) == 1
    assert kept_ids() == {st.id for st in first + later[1:]}, "neither is lost; the row back in the list is not kept"
    fail["on"] = False
    assert w._commit_delete() == 3 and not kept.exists()
    assert {st.id for st in first + later[1:]} <= {d["spec"]["id"] for d in read_archive()}
    assert later[0].id in w.sched.tasks


def _saved_ids() -> set:
    return {d["spec"]["id"] for d in json.loads(tasks_file().read_text("utf-8"))}


def test_rows_brought_back_by_undo_are_in_the_task_list_before_their_kept_copy_goes(win):
    """撤销 after the 3 s save that dropped them: tasks.json lists them again at once, so a crash right after 撤销
    (before the next 3 s save) loses none of them although their kept copy is gone."""
    w = win
    rows = [_add(w, "x", i, DONE, ok=1) for i in (1, 2)]
    QApplication.processEvents()
    ids = {st.id for st in rows}
    assert w._delete_tasks(rows, ask=False) == 2
    w._save_tasks()                                       # (the 3 s save: tasks.json without them)
    assert not _saved_ids() & ids
    assert w._undo_delete(w._pending_delete["token"]) == 2
    assert ids <= _saved_ids() and not tasks_file().with_name(MT.REMOVED_FILE).exists()


def test_a_removal_cut_off_before_the_list_was_saved_brings_its_rows_back_unarchived(app, fresh_appdata, og_tmp):
    """Cut off before the 3 s save that drops them: tasks.json still lists the rows, so the next start shows them again
    and leaves them out of the archive (no row in both places); the kept copy goes."""
    w = _window(og_tmp)
    try:
        rows = [_add(w, "x", i, DONE, ok=1) for i in (7, 8)]
        QApplication.processEvents()
        w._tasks_dirty = True
        w._save_tasks()                                   # (tasks.json with both rows)
        ids = {st.id for st in rows}
        assert ids <= _saved_ids()
        assert w._delete_tasks(rows, ask=False) == 2 and tasks_file().with_name(MT.REMOVED_FILE).exists()
        w._pending_delete, w._exit_saved = None, True     # (cut off here: no more saves, no end of the undo window)
    finally:
        w.sched.shutdown()
        if w._indexer is not None:
            w._indexer.stop()
    w2 = _window(og_tmp, restore=True)                    # the next start on the same %APPDATA%
    try:
        assert ids <= set(w2.sched.tasks)
        assert not ids & {d["spec"]["id"] for d in read_archive()}
        assert not tasks_file().with_name(MT.REMOVED_FILE).exists()
    finally:
        w2.sched.shutdown()
        w2._save_tasks(force=True)
        if w2._indexer is not None:
            w2._indexer.stop()


def test_the_log_drawer_draws_one_frame(win):
    from PySide6.QtWidgets import QFrame

    from cozone.gui import theme

    w = win
    assert w.log.isReadOnly() and w.log.frameShape() == QFrame.NoFrame
    assert "QPlainTextEdit#drawerLog { border: none; background: transparent; }" in theme.stylesheet(theme.current())
