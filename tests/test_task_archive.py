"""Task archiving (v0.7): finished tasks older than ``archive_days`` or beyond the newest ``archive_keep``
entries leave tasks.json for %APPDATA%\\OmniGrab\\tasks_archive.jsonl (append-only) on save; the table only
ever loads tasks.json; 更多 → 查看归档… lists the archive read-only with a search box.

Offscreen MainWindow (tests/qt_helpers.py); every test has its own %APPDATA% (``fresh_appdata``).
"""
from __future__ import annotations

import json
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.settings import Settings, tasks_file
from cozone.gui import main_window as mw
from cozone.gui import task_archive as ta        # archive_split reads MAX_SAVED_TASKS here
from cozone.gui.main_window import ArchiveDialog, MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

DAY = 86400.0


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def make_window(fresh_appdata, og_tmp, monkeypatch):
    monkeypatch.setattr(MainWindow, "_tray_available", staticmethod(lambda: True))
    made: list[MainWindow] = []

    def make(restore: bool = False, **kw) -> MainWindow:
        s = Settings.load()
        s.out_dir = str(og_tmp / "dl")
        s.restore_tasks = restore
        s.check_updates = False
        s.max_tasks = 0                        # nothing may start
        for k, v in kw.items():
            setattr(s, k, v)
        w = MainWindow(s)
        w._set_paused(True)
        made.append(w)
        return w

    yield make
    for w in made:
        w.sched.shutdown()
        if w._indexer is not None:
            w._indexer.stop()


def _task(w, i: int, status: str, ended: float | None = None, platform: str = "x") -> S.TaskState:
    url = f"https://x.com/u/status/{i}" if platform == "x" else f"https://www.instagram.com/user{i}/"
    st = w.sched.add(TaskSpec(url=url, platform=platform, kind="single", out_dir=w.s.out_dir))
    st.status = status
    if ended is not None:
        st.ended = ended
        st.started = ended - 10
    st.ok = i
    return st


def _saved() -> list[dict]:
    return json.loads(tasks_file().read_text("utf-8"))


def _archived() -> list[dict]:
    f = mw.archive_file()
    return [json.loads(ln) for ln in f.read_text("utf-8").splitlines() if ln.strip()] if f.exists() else []


# ====================================================================== archiving on save
def test_defaults_and_archive_file_location(make_window):
    w = make_window()
    assert w._archive_limits() == (mw.ARCHIVE_DAYS_DEFAULT, mw.ARCHIVE_KEEP_DEFAULT) == (30, 2000)
    assert mw.archive_file() == tasks_file().with_name("tasks_archive.jsonl")
    assert str(mw.archive_file()).startswith(str(tasks_file().parent))
    # Settings fields (when the settings owner adds them) are honoured through getattr
    w.s.archive_days, w.s.archive_keep = 7, 50
    assert w._archive_limits() == (7, 50)
    w.s.archive_days, w.s.archive_keep = "junk", None
    assert w._archive_limits() == (0, 0)


def test_old_finished_tasks_are_archived_on_save_and_leave_the_table(make_window):
    w = make_window()
    now = time.time()
    old_done = _task(w, 1, S.DONE, now - 40 * DAY)
    old_fail = _task(w, 2, S.FAILED, now - 31 * DAY)               # v0.16: needs a look - kept by the age rule
    old_cancel = _task(w, 3, S.CANCELED, now - 100 * DAY)
    old_login = _task(w, 4, S.NEED_LOGIN, now - 60 * DAY)        # actionable: never archived by age
    fresh = _task(w, 5, S.DONE, now - 29 * DAY)
    queued = _task(w, 6, S.QUEUED)
    paused = _task(w, 7, S.PAUSED, now - 90 * DAY)               # unfinished: never archived
    running = _task(w, 8, S.RUNNING)
    QApplication.processEvents()
    assert w.model.rowCount() == 8
    assert mw.archive_file().exists() is False
    w._save_tasks(force=True)
    saved = {d["spec"]["id"]: d for d in _saved()}
    assert set(saved) == {old_login.id, old_fail.id, fresh.id, queued.id, paused.id, running.id}
    assert saved[paused.id]["status"] == S.PAUSED
    arch = _archived()
    assert [d["spec"]["id"] for d in arch] == [old_done.id, old_cancel.id], "newest first within one save"
    assert all(abs(d["archived_at"] - now) < 60 for d in arch)
    assert arch[0]["ok"] == 1 and arch[0]["status"] == S.DONE and arch[1]["status"] == S.CANCELED
    # the live list dropped them too (the table only shows tasks.json)
    assert set(w.sched.tasks) == set(saved) and w.model.rowCount() == 6
    assert old_done.id not in w.model._index
    # a second save archives nothing new and does not duplicate lines
    w._save_tasks(force=True)
    assert len(_archived()) == 2 and len(_saved()) == 6
    assert not w._tasks_dirty


def test_archive_keep_limits_the_number_of_settled_entries(make_window):
    w = make_window(archive_keep=2)
    now = time.time()
    done = [_task(w, i, S.DONE, now - i * 60) for i in range(1, 6)]     # 1 is the newest, 5 the oldest
    login = _task(w, 9, S.NEED_LOGIN, now - 10 * 60)                    # settled too: counts toward the cap
    live = _task(w, 10, S.QUEUED)
    w._save_tasks(force=True)
    saved = [d["spec"]["id"] for d in _saved()]
    assert set(saved) == {done[0].id, done[1].id, live.id}, "the two newest settled + every unfinished one"
    assert [d["spec"]["id"] for d in _archived()] == [done[2].id, done[3].id, done[4].id, login.id]
    # archive_keep = 0 disables the count rule (only the hard MAX_SAVED_TASKS cap remains)
    w.s.archive_keep = 0
    more = [_task(w, 20 + i, S.DONE, now - i) for i in range(3)]
    w._save_tasks(force=True)
    assert {d["spec"]["id"] for d in _saved()} == {done[0].id, done[1].id, live.id} | {t.id for t in more}


def test_archive_days_zero_disables_the_age_rule(make_window):
    w = make_window(archive_days=0)
    ancient = _task(w, 1, S.DONE, time.time() - 400 * DAY)
    w._save_tasks(force=True)
    assert [d["spec"]["id"] for d in _saved()] == [ancient.id] and not mw.archive_file().exists()
    w.s.archive_days = 365
    w._save_tasks(force=True)
    assert _saved() == [] and [d["spec"]["id"] for d in _archived()] == [ancient.id]


def test_hard_cap_entries_are_archived_not_lost(make_window, monkeypatch):
    monkeypatch.setattr(ta, "MAX_SAVED_TASKS", 3)
    w = make_window()
    live = _task(w, 0, S.QUEUED)
    done = [_task(w, i, S.DONE) for i in range(1, 5)]                  # ended unknown: list order decides
    w._save_tasks(force=True)
    assert [d["spec"]["id"] for d in _saved()] == [live.id, done[2].id, done[3].id]
    assert sorted(d["spec"]["id"] for d in _archived()) == sorted([done[0].id, done[1].id])


def test_restore_after_archive_only_loads_tasks_json(make_window):
    w = make_window(restore=True)
    now = time.time()
    old = _task(w, 1, S.DONE, now - 45 * DAY)
    keep = _task(w, 2, S.DONE, now - 5 * DAY)
    paused = _task(w, 3, S.PAUSED)
    w._shutdown()                                   # saves (and archives) like a real exit
    assert [d["spec"]["id"] for d in _archived()] == [old.id]
    w2 = make_window(restore=True)
    QApplication.processEvents()
    ids = set(w2.sched.tasks)
    assert ids == {keep.id, paused.id} and w2.model.rowCount() == 2
    assert w2.sched.tasks[paused.id].status == S.PAUSED
    assert len(_archived()) == 1, "restoring does not touch the archive"
    # the archive survives a corrupt / missing tasks.json
    tasks_file().unlink()
    w3 = make_window(restore=True)
    assert len(w3.sched.tasks) == 0 and len(_archived()) == 1


def _pump_for(seconds: float) -> None:
    t0 = time.monotonic()
    while time.monotonic() - t0 < seconds:
        QApplication.processEvents()
        time.sleep(0.02)


def test_a_closed_window_never_writes_the_task_list_again(make_window):
    """(integration) After the exit's save a late change event of the closed window -- a queued signal, then its 300 ms
    debounce / 3 s save timer -- writes neither tasks.json nor the archive again: the next instance (an upgrade taking
    over) has read them by then.  Whole-suite runs saw the archive grow behind the second window's back.  A window
    whose scheduler was stopped without that (the test fixtures) writes only through a forced save."""
    w = make_window(restore=True)
    now = time.time()
    _task(w, 1, S.DONE, now - 45 * DAY)
    keep = _task(w, 2, S.DONE, now - 5 * DAY)
    w._shutdown()
    saved, archived = tasks_file().read_bytes(), mw.archive_file().read_bytes()
    assert not w._save_timer.isActive()
    late = w.sched.add(TaskSpec(url="https://x.com/u/status/3", platform="x", kind="single", out_dir=w.s.out_dir))
    late.status, late.ended = S.DONE, now - 50 * DAY            # would be archived at once
    keep.message = "changed after the exit"
    for st in (late, keep):
        w._on_task_changed(st)                                  # (a change event that arrives after the exit save)
    w._save_tasks()
    w._save_tasks(force=True)
    _pump_for(0.5)                                              # (the 300 ms debounce)
    assert tasks_file().read_bytes() == saved and mw.archive_file().read_bytes() == archived
    w2 = make_window(restore=True)
    assert set(w2.sched.tasks) == {keep.id} and w2.sched.tasks[keep.id].message != keep.message
    # the test fixtures stop only the scheduler: a timer's save writes nothing, the forced (exit) save still does
    w3 = make_window()
    old = _task(w3, 4, S.DONE, now - 60 * DAY)
    QApplication.processEvents()
    w3.sched.shutdown()
    w3._save_tasks()
    assert [d["spec"]["id"] for d in _archived()] == [d["spec"]["id"] for d in map(json.loads, archived.splitlines())]
    w3._save_tasks(force=True)
    assert old.id in [d["spec"]["id"] for d in _archived()]


def test_append_archive_and_tail_lines(fresh_appdata):
    f = mw.archive_file()
    assert mw.append_archive([]) == 0 and not f.exists()
    recs = [{"spec": {"id": f"t{i}", "url": f"https://x.com/u/status/{i}"}, "status": "done", "ended": float(i)}
            for i in range(20)]
    assert mw.append_archive(recs[:10], now=1000.0) == 10
    assert mw.append_archive(recs[10:], now=2000.0) == 10
    lines = f.read_text("utf-8").splitlines()
    assert len(lines) == 20 and all(json.loads(ln)["archived_at"] in (1000.0, 2000.0) for ln in lines)
    assert [json.loads(ln)["spec"]["id"] for ln in mw.tail_lines(f, 5)] == ["t15", "t16", "t17", "t18", "t19"]
    assert len(mw.tail_lines(f, 100)) == 20 and mw.tail_lines(f.with_name("missing.jsonl"), 5) == []
    # read_archive: newest first, bad lines skipped, limit honoured
    with f.open("a", encoding="utf-8") as fh:
        fh.write("{broken\n")
        fh.write(json.dumps({"no": "spec"}) + "\n")
    out = mw.read_archive(100)
    assert [d["spec"]["id"] for d in out[:3]] == ["t19", "t18", "t17"] and len(out) == 20
    assert [d["spec"]["id"] for d in mw.read_archive(4)] == ["t19", "t18"], "the limit counts lines, bad ones included"
    # a big file is read from its end only (blocks of 64 KiB): the tail is still right
    with f.open("a", encoding="utf-8") as fh:
        for i in range(3000):
            fh.write(json.dumps({"spec": {"id": f"big{i}", "url": "u" * 200}, "status": "done"}) + "\n")
    assert f.stat().st_size > 65536 * 3
    assert [d["spec"]["id"] for d in mw.read_archive(3)] == ["big2999", "big2998", "big2997"]


def test_clear_finished_moves_rows_into_the_archive(make_window):
    w = make_window()
    done, cancel, fail, queued = (_task(w, 1, S.DONE, time.time()), _task(w, 2, S.CANCELED, time.time()),
                                  _task(w, 3, S.FAILED, time.time()), _task(w, 4, S.QUEUED))
    QApplication.processEvents()
    assert w.model.rowCount() == 4
    assert w._clear_finished() == 2
    assert set(w.sched.tasks) == {fail.id, queued.id} and w.model.rowCount() == 2
    assert sorted(d["spec"]["id"] for d in _archived()) == sorted([done.id, cancel.id])
    assert "可在「更多 → 查看归档…」" in w.notices.current
    w._save_tasks(force=True)
    assert len(_archived()) == 2, "the save after a clear does not archive them twice"


# ====================================================================== 查看归档 dialog
def test_archive_dialog_lists_searches_and_refreshes(make_window):
    w = make_window()
    now = time.time()
    recs = []
    for i, (p, url, status) in enumerate([("instagram", "https://www.instagram.com/nasa/", S.DONE),
                                           ("x", "https://x.com/nasa/status/1", S.FAILED),
                                           ("bilibili", "https://www.bilibili.com/video/BV1GJ411x7h7", S.CANCELED)]):
        st = S.TaskState(TaskSpec(url=url, platform=p, kind="single", out_dir="x"), status=status, ok=i, skip=1,
                         fail=i % 2, message=f"msg{i}")
        st.ended = now - (3 - i) * DAY
        st.folder = str(tasks_file().parent)
        recs.append(st.to_dict())
    mw.append_archive(recs, now=now)
    dlg = w._open_archive()
    try:
        assert isinstance(dlg, ArchiveDialog) and dlg.isVisible() and not dlg.isModal()
        assert w._open_archive() is dlg, "re-open raises the same window"
        assert [dlg.table.horizontalHeaderItem(c).text() for c in range(dlg.table.columnCount())] == \
            ["日期", "平台", "链接", "状态", "文件"]
        assert dlg.table.rowCount() == 3
        # newest first
        assert [dlg.table.item(r, 2).text() for r in range(3)] == [recs[2]["spec"]["url"], recs[1]["spec"]["url"],
                                                                   recs[0]["spec"]["url"]]
        assert [dlg.table.item(r, 1).text() for r in range(3)] == ["B站", "X / Twitter", "Instagram"] or \
            dlg.table.item(0, 1).text() and dlg.table.item(2, 1).text() == "Instagram"
        assert [dlg.table.item(r, 3).text() for r in range(3)] == ["已取消", "失败", "完成"]
        assert dlg.table.item(0, 4).text() == "新 2 / 已存在 1" and dlg.table.item(1, 4).text() == "新 1 / 已存在 1 / 失败 1"
        assert dlg.table.item(0, 0).text() == time.strftime("%Y-%m-%d %H:%M", time.localtime(now - DAY))
        assert dlg.table.item(1, 4).toolTip() == "msg1"
        assert dlg.count.text() == "共 3 条归档任务"
        assert all(not dlg.table.isRowHidden(r) for r in range(3))
        # search: link / platform / status / message, case-insensitive
        dlg.search.setText("NASA")
        assert dlg.visible_rows() == [1, 2] and dlg.count.text() == "显示 2 / 3 条"
        dlg.search.setText("失败")
        assert dlg.visible_rows() == [1]
        dlg.search.setText("msg2")
        assert dlg.visible_rows() == [0]
        dlg.search.setText("zzz")
        assert dlg.visible_rows() == [] and dlg.count.text() == "显示 0 / 3 条"
        dlg.search.clear()
        assert len(dlg.visible_rows()) == 3
        # read-only
        assert dlg.table.editTriggers() == mw.QAbstractItemView.NoEditTriggers
        # 刷新 picks up new lines; the limit shows a hint
        mw.append_archive([dict(recs[0], status=S.DONE, spec=dict(recs[0]["spec"], id="new1", url="https://x.com/z/status/9"))])
        dlg.refresh_btn.click()
        assert dlg.table.rowCount() == 4 and dlg.table.item(0, 2).text() == "https://x.com/z/status/9"
        dlg.limit = 2
        dlg.refresh()
        assert dlg.table.rowCount() == 2 and "只显示最近 2 条" in dlg.count.text()
    finally:
        dlg.close()
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, 52)          # QEvent.DeferredDelete
    assert w._archive_dlg is None, "closing releases the dialog"
    # an empty / missing archive opens an empty dialog without errors
    mw.archive_file().unlink()
    dlg2 = w._open_archive()
    assert dlg2.table.rowCount() == 0 and dlg2.count.text() == "共 0 条归档任务"
    dlg2.close()


# ====================================================================== v0.11: subscriptions do not flood the list
def _snap(i: int, status: str, ended: float, auto: bool, ok: int = 0, fail: int = 0, url: str = "", **kw) -> dict:
    url = url or f"https://www.tiktok.com/@user{i}"
    d = {"spec": {"id": f"t{i}", "url": url, "platform": "tiktok", "kind": "profile"}, "status": status,
         "ok": ok, "skip": 3, "fail": fail, "started": ended - 5 if ended else 0.0, "ended": ended,
         "priority": S.PRIORITY_AUTO if auto else S.PRIORITY_NORMAL, "incomplete": False, "error_kind": ""}
    d.update(kw)
    return d


def _ids(lst: list[dict]) -> list[str]:
    return [d["spec"]["id"] for d in lst]


def test_archive_split_lets_idle_automatic_updates_go():
    now = 1_800_000_000.0
    grace = ta.AUTO_IDLE_KEEP_S
    snap = [
        _snap(1, S.DONE, now - grace - 60, auto=True),                   # nothing new, long enough ago: goes
        _snap(2, S.DONE, now - 60, auto=True),                           # nothing new, just now: stays (for now)
        _snap(3, S.DONE, now - grace - 60, auto=True, ok=4),             # found something: stays
        _snap(4, S.DONE, now - grace - 60, auto=True, fail=1),           # failures: stays
        _snap(5, S.DONE, now - grace - 60, auto=True, incomplete=True),  # cut short: stays
        _snap(6, S.DONE, now - grace - 60, auto=True, error_kind="need_login"),
        _snap(7, S.DONE, now - grace - 60, auto=False),                  # manual: never this rule
        _snap(8, S.FAILED, now - grace - 60, auto=True),
    ]
    keep, arch = ta.archive_split(snap, days=30, keep_n=2000, now=now)
    assert _ids(arch) == ["t1"] and _ids(keep) == ["t2", "t3", "t4", "t5", "t6", "t7", "t8"]
    assert ta.is_idle_auto(snap[0]) and not ta.is_idle_auto(snap[6]) and ta.is_auto(snap[7])
    # while an automatic batch still runs, idle rows wait (no archive notice in the middle of a batch) ...
    running = _snap(9, S.RUNNING, 0.0, auto=True, url="https://www.tiktok.com/@other")
    keep, arch = ta.archive_split(snap + [running], days=30, keep_n=2000, now=now)
    assert arch == []
    # ... unless the same link has a newer task (the next batch): the old idle row goes at once
    nxt = _snap(10, S.QUEUED, 0.0, auto=True, url=snap[1]["spec"]["url"])
    keep, arch = ta.archive_split(snap + [running, nxt], days=30, keep_n=2000, now=now)
    assert _ids(arch) == ["t2"] and "t10" in _ids(keep)
    newer_done = _snap(11, S.DONE, now - 10, auto=True, ok=1, url=snap[1]["spec"]["url"])
    keep, arch = ta.archive_split(snap + [newer_done], days=30, keep_n=2000, now=now)
    assert sorted(_ids(arch)) == ["t1", "t2"], "a newer finished run of the same link supersedes it too"
    # a task without a known end never goes by this rule
    keep, arch = ta.archive_split([_snap(12, S.DONE, 0.0, auto=True)], days=30, keep_n=2000, now=now)
    assert arch == []


def test_archive_keep_limit_takes_automatic_tasks_first():
    now = 1_800_000_000.0
    manual = [_snap(i, S.DONE, now - i * 3600, auto=False, ok=1) for i in range(1, 4)]          # t1 newest
    auto = [_snap(i, S.DONE, now - (i - 10) * 60, auto=True, ok=1) for i in range(10, 15)]      # all newer
    keep, arch = ta.archive_split(manual + auto, days=0, keep_n=5, now=now)
    assert _ids(keep) == ["t1", "t2", "t3", "t10", "t11"], "every manual task + the newest automatic ones"
    assert _ids(arch) == ["t12", "t13", "t14"], "archived newest first"
    keep, arch = ta.archive_split(manual + auto, days=0, keep_n=2, now=now)
    assert _ids(keep) == ["t1", "t2"] and _ids(arch)[:5] == ["t10", "t11", "t12", "t13", "t14"]
    assert _ids(arch)[-1] == "t3", "manual ones go only when the automatic ones alone do not make room"


def test_source_filter_and_author_target(make_window, og_tmp):
    from cozone.gui import task_model as TM

    w = make_window()
    manual = w.sched.add(TaskSpec(url="https://www.douyin.com/user/MS4wLjABAAAAxyz", platform="douyin",
                                  kind="profile", out_dir=w.s.out_dir))
    auto = w.sched.add(TaskSpec(url="https://www.tiktok.com/@nasa", platform="tiktok", kind="profile",
                                out_dir=w.s.out_dir), priority=S.PRIORITY_AUTO)
    post = w.sched.add(TaskSpec(url="https://x.com/u/status/123", platform="x", kind="single",
                                out_dir=w.s.out_dir))
    QApplication.processEvents()
    assert w.model.rowCount() == 3 and w.proxy.rowCount() == 3
    labels = [w.filter_source.itemText(i) for i in range(w.filter_source.count())]
    assert labels == ["全部来源", "手动添加", "订阅自动更新", "批量导入"]     # (v0.16: bulk rows are a source)
    w.filter_source.setCurrentIndex(2)
    assert [w.proxy.task_at(r).id for r in range(w.proxy.rowCount())] == [auto.id]
    assert w.proxy.active and w.filter_count.text() == "显示 1 / 3"
    w.filter_source.setCurrentIndex(1)
    assert sorted(w.proxy.task_at(r).id for r in range(w.proxy.rowCount())) == sorted([manual.id, post.id])
    w._clear_filter()                                    # 清除 (mw_tasks) resets the proxy: the combo follows
    assert w.filter_source.currentIndex() == 0 and w.proxy.rowCount() == 3 and not w.proxy.active
    assert w.filter_count.text() == ""
    # 目标: the author folder once known (not the sec_uid); a single post keeps its id
    col = TM.COLUMNS.index("目标")
    row_of = {w.model.task_at(r).id: r for r in range(w.model.rowCount())}
    cell = lambda st: w.model.index(row_of[st.id], col).data()  # noqa: E731
    assert cell(manual) == "MS4wLjABAAAAxyz" and cell(post) == "123"
    manual.folder = str(og_tmp / "dl" / "douyin" / "某个作者")
    post.folder = str(og_tmp / "dl" / "x" / "u")
    assert cell(manual) == "某个作者" and cell(post) == "123"
    assert "文件夹：" in w.model.index(row_of[manual.id], col).data(Qt.ToolTipRole)
    w.search.setText("MS4wLjABAAAAxyz")                  # the id is still searchable (the link)
    w._apply_search()
    assert [w.proxy.task_at(r).id for r in range(w.proxy.rowCount())] == [manual.id]
    w.search.setText("某个作者")
    w._apply_search()
    assert [w.proxy.task_at(r).id for r in range(w.proxy.rowCount())] == [manual.id]
    assert TM.is_auto_task(auto) and not TM.is_auto_task(manual)
