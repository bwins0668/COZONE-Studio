"""v0.17 the notice history on disk (notices.json, contract C9) and the status bar's 「通知 N」 button: 20 entries
written and read back, 14 days kept, the unread count, 「全部标为已读」, 「清空」, a damaged file set aside, at most one
write per 2 s, the run summary ('run:' prefix) never pushed out by routine notices - also after a restart - and the
file never in a diagnostics bundle."""
from __future__ import annotations

import json
import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import diagnostics
from cozone.core import notify_policy as NP
from cozone.core.settings import Settings
from cozone.gui import main_window as mw
from cozone.gui import status_strip as SS
from cozone.gui.notice_bar import HISTORY, NoticeBar
from tests import qt_helpers
from tests.test_contracts_v017_formats import notices_problems

qt_helpers.silence_message_boxes(mw)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _bar(path, clock=None) -> NoticeBar:
    b = NoticeBar()
    if clock is not None:
        b.clock = clock
    b.attach_store(path)
    return b


def _pump(seconds=0.05):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(0.005)


def test_twenty_entries_are_written_and_read_back(app, og_tmp):
    f = og_tmp / "notices.json"
    a = _bar(f)
    for i in range(25):
        a.push(f"第 {i} 条", key=f"k:{i}", timeout_ms=1000)
    assert a.flush()
    doc = json.loads(f.read_text("utf-8"))
    assert notices_problems(doc, time.time()) == []
    assert len(doc["entries"]) == HISTORY == 20
    b = _bar(f)
    assert b.history == [], "this run's history starts empty"
    assert [e[2] for e in b.restored] == [f"第 {i} 条" for i in range(5, 25)]
    assert b.all_lines()[0].endswith("第 24 条") and len(b.all_lines()) == 20
    assert b.unread() == 20, "nothing was looked at"


def test_old_entries_go_after_fourteen_days(app, og_tmp):
    f = og_tmp / "notices.json"
    now = [1_800_000_000.0]
    a = _bar(f, clock=lambda: now[0])
    a.push("很久以前", key="old")
    now[0] += 3 * 86400
    a.push("三天前", key="mid")
    a.flush()
    now[0] += 12 * 86400
    b = _bar(f, clock=lambda: now[0])
    assert [e[2] for e in b.restored] == ["三天前"]
    b.push("今天", key="new")
    b.flush()
    doc = json.loads(f.read_text("utf-8"))
    assert [e["text"] for e in doc["entries"]] == ["三天前", "今天"]
    assert notices_problems(doc, now[0]) == []


def test_unread_mark_read_and_clear(app, og_tmp):
    f = og_tmp / "notices.json"
    now = [1_800_000_000.0]
    a = _bar(f, clock=lambda: now[0])
    for i in range(3):
        now[0] += 1
        a.push(f"n{i}", key=f"u:{i}")
    assert a.unread() == 3
    a.mark_read()
    assert a.unread() == 0
    now[0] += 1
    a.push("again", key="u:0")              # the same problem told again: new again
    assert a.unread() == 1
    a.flush()
    b = _bar(f, clock=lambda: now[0] + 5)
    assert b.unread() == 1, "the unread count survives a restart"
    b.clear_history()
    assert b.all_lines() == [] and b.unread() == 0
    b.flush()
    assert json.loads(f.read_text("utf-8"))["entries"] == []


def test_a_damaged_file_is_set_aside_and_ignored(app, og_tmp):
    f = og_tmp / "notices.json"
    f.write_text("{not json", "utf-8")
    b = _bar(f)
    assert b.restored == [] and b.unread() == 0
    assert (og_tmp / "notices.json.bad").exists() and not f.exists()
    b.push("新的", key="x")
    assert b.flush() and json.loads(f.read_text("utf-8"))["entries"][0]["text"] == "新的"


def test_fifty_pushes_in_a_second_write_at_most_once(app, og_tmp):
    f = og_tmp / "notices.json"
    b = _bar(f)
    t0 = time.monotonic()
    for i in range(50):
        b.push(f"p{i}", key=f"p:{i % 7}", timeout_ms=500)
        QApplication.processEvents()
        time.sleep(0.01)
    while time.monotonic() - t0 < 0.95:
        _pump(0.02)
    assert b.store_writes <= 1, b.store_writes
    _pump(2.3)
    assert b.store_writes >= 1 and "p49" in f.read_text("utf-8"), "the last state is written after the gap"


def test_the_summary_stays_in_the_history_and_after_a_restart(app, og_tmp):
    f = og_tmp / "notices.json"
    a = _bar(f)
    a.push("本次下载完成：28 个任务，成功 28；新文件 12 个；04:12 结束", key="run:summary", timeout_ms=15000)
    for i in range(30):
        a.push(f"普通 {i}", key=f"r:{i}", timeout_ms=1000)
    assert any(t.startswith("本次下载完成") for t in a.texts()), "the 'run:' prefix is important"
    a.flush()
    b = _bar(f)
    assert any("本次下载完成" in line for line in b.all_lines())
    for i in range(30):
        b.push(f"再一条 {i}", key=f"s:{i}", timeout_ms=1000)
    assert any("本次下载完成" in line for line in b.all_lines()), "nor after a restart"
    assert NP.important_key("run:summary")


def test_never_in_a_diagnostics_bundle(fresh_appdata):
    assert diagnostics.never_bundled(NP.notices_file())


def test_the_status_bar_button(app, fresh_appdata, og_tmp):
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), False, False
    w = mw.MainWindow(s)
    try:
        w._set_paused(True)
        assert w.notice_btn.text() == "通知"
        w.notify("一", key="b:1")
        w.notify("二", key="b:2")
        assert w.notice_btn.text() == "通知 2"
        w.status_strip.fill_menu()
        texts = [a.text() for a in w.status_strip.notice_menu.actions() if not a.isSeparator()]
        assert texts[0].endswith("二") and texts[1].endswith("一")
        assert texts[-2:] == [SS.MARK_READ_TEXT, SS.CLEAR_TEXT]
        w.status_strip.notice_menu.aboutToHide.emit()          # looked at
        assert w.notice_btn.text() == "通知"
        w.notify("三", key="b:3")
        assert w.notice_btn.text() == "通知 1"
        w.status_strip.fill_menu()
        clear = next(a for a in w.status_strip.notice_menu.actions() if a.text() == SS.CLEAR_TEXT)
        clear.trigger()
        assert w.notice_btn.text() == "通知" and w.notices.all_lines() == []
    finally:
        w.sched.shutdown()
        if w._indexer is not None:
            w._indexer.stop()
