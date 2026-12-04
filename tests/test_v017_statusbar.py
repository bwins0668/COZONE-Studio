"""v0.17 the status bar (gui/status_strip.py): why nothing downloads right after the counts (rest, platform pause - also
one taken over from the last run -, cooldown, download window, 暂停队列), 「需要处理 N ›」 as a click on the 需要处理
chip, and v0.16's status_label / status_text unchanged."""
from __future__ import annotations

import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import task_display as TD
from cozone.core.models import TaskSpec
from cozone.core.scheduler import FAILED, QUEUED, RUNNING
from cozone.core.settings import Settings
from cozone.core.task_state import TaskState
from cozone.gui import main_window as mw
from cozone.gui import status_strip as SS
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

NOW = 1_800_000_000.0
IG = "https://www.instagram.com/u{i}/"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _st(platform="instagram", kind="profile", status=QUEUED, i=1, **fields) -> TaskState:
    url = IG.format(i=i) if platform == "instagram" else f"https://x.com/u{i}/status/{i}"
    st = TaskState(TaskSpec(url=url, platform=platform, kind=kind, out_dir="."))
    st.status = status
    for k, v in fields.items():
        setattr(st, k, v)
    return st


def test_the_reasons():
    until = NOW + 2 * 3600
    clock = TD.clock_text(until, NOW)
    q = [_st(i=i) for i in range(3)]
    assert SS.idle_reason(q, {}, queue_paused=True, now=NOW) == "队列已暂停"
    assert SS.idle_reason(q, {"instagram": ("rest", until)}, now=NOW) == f"Instagram 休息至 {clock}（节奏保护）"
    assert SS.idle_reason(q, {"instagram": ("paused", None)}, now=NOW) == "Instagram 已暂停（右键平台芯片继续）"
    assert SS.idle_reason(q, {"instagram": ("cooldown", until)}, now=NOW) == f"Instagram 冷却至 {clock}"
    assert SS.idle_reason(q, {"instagram": ("window", until)}, window=("02:00", "07:00"), now=NOW) == \
        "等待下载时段 02:00–07:00"
    # a running task, or no queued one: nothing to explain
    assert SS.idle_reason(q + [_st(status=RUNNING, i=9)], {"instagram": ("rest", until)}, now=NOW) == ""
    assert SS.idle_reason([_st(status=FAILED)], {}, queue_paused=True, now=NOW) == ""
    # a rest holds listings only; the most common reason first, at most two, then 「等」
    single = _st(platform="x", kind="single", i=4, not_before=NOW + 600)
    mixed = q + [single]
    assert SS.idle_reason(mixed, {"instagram": ("cooldown", until)}, now=NOW) == \
        f"Instagram 冷却至 {clock}；自动重试于 {TD.clock_text(NOW + 600, NOW)}"
    third = _st(platform="x", kind="single", i=5, local_wait="disk")
    assert SS.idle_reason(mixed + [third], {"instagram": ("cooldown", until)}, now=NOW).endswith("等")


@pytest.fixture()
def win(app, fresh_appdata, og_tmp, monkeypatch):
    from cozone.core import scheduler as S

    class _Proc:                            # (never a real worker, whatever starts)
        returncode = 0

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(S, "spawn_worker", lambda job=None: _Proc())
    monkeypatch.setattr(S, "feed_spec", lambda proc, spec: None)
    monkeypatch.setattr(S, "iter_events", lambda proc: iter([{"t": "done"}]))
    made = []

    def make(**over):
        s = Settings.load()
        s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), False, False
        for k, v in over.items():
            setattr(s, k, v)
        w = mw.MainWindow(s)
        made.append(w)
        return w
    yield make
    for w in made:
        w.sched.shutdown()
        if w._indexer is not None:
            w._indexer.stop()


def _add(w, i, status=QUEUED, platform="instagram"):
    url = IG.format(i=i) if platform == "instagram" else f"https://x.com/u{i}/status/{i}"
    st = w.sched.add(TaskSpec(url=url, platform=platform, kind="profile", out_dir=w.s.out_dir))
    st.status = status
    if status == FAILED:
        st.ended = time.time()
    w.bridge.changed.emit(st)
    return st


def test_the_window_says_why_and_keeps_the_old_texts(win):
    w = win()
    w._set_paused(True)
    _add(w, 1)
    _add(w, 2)
    QApplication.processEvents()
    w._update_status()
    assert w.status_label.text() == "运行 0 · 排队 2", "v0.16's left label"
    assert "队列已暂停" in w.status_text and w.state_label.toolTip() == w.status_text
    assert w.reason_label.text() == "队列已暂停" and not w.reason_label.isHidden()
    assert "队列已暂停" not in w._state_full, "told once, on the left"
    # a platform paused (the queue goes on): the reason names it; the right side keeps only what needs the user
    w.sched.pause_platform("instagram")     # (its queued tasks are paused; one added later waits)
    w.sched.paused = False                  # (no task can start: Instagram is paused)
    _add(w, 3)
    QApplication.processEvents()
    w._update_status()
    assert w.reason_label.text() == "Instagram 已暂停 · 3 个任务等「继续本平台」"
    assert w.status_label.text().startswith("运行 0 · 排队")


def test_a_platform_pause_taken_over_from_the_last_run(win):
    w = win(paused_platforms={"instagram": {"reason": "soft_block", "since": time.time() - 60}})
    w.sched.paused = False
    _add(w, 1)
    QApplication.processEvents()
    w._update_status()
    assert w.reason_label.text() == "Instagram 已暂停 · 1 个任务等「继续本平台」"


def test_cooldown_and_rest_in_the_window(win):
    w = win()
    _add(w, 1)
    w.sched.cooldown_until["instagram"] = w.sched.clock() + 1800
    w.sched.paused = False
    QApplication.processEvents()
    w._update_status()
    assert w.reason_label.text().startswith("Instagram 冷却至 ")
    w.sched.rest("instagram", 600)
    w.sched.cooldown_until.clear()
    w._update_status()
    assert w.reason_label.text().startswith("Instagram 休息至 ") and w.reason_label.text().endswith("（节奏保护）")


def test_the_attention_link_is_the_chip(win):
    w = win()
    w._set_paused(True)
    _add(w, 1, FAILED)
    _add(w, 2, FAILED, platform="x")
    _add(w, 3)
    QApplication.processEvents()
    w._facets_refresh()
    w._update_status()
    assert w.attention_btn.text() == "需要处理 2 ›" and not w.attention_btn.isHidden()
    w.attention_btn.click()
    QApplication.processEvents()
    assert w.status_facets.selection() == frozenset({"action"})
    assert w.proxy.rowCount() == 2
    w.status_facets.clear_selection()
    for t in list(w.sched.tasks.values()):
        if t.status == FAILED:
            w.sched.retry(t.id)
    QApplication.processEvents()
    w._facets_refresh()
    w._update_status()
    assert w.attention_btn.isHidden()


# ====================================================================== P1: table keys, the tray, the window size
def test_table_keys(win, monkeypatch):
    from PySide6.QtCore import Qt

    from cozone.gui import mw_layout as ML

    w = win()
    w._set_paused(True)
    a = _add(w, 1, FAILED)
    _add(w, 2, FAILED, platform="x")
    QApplication.processEvents()
    opened = []
    monkeypatch.setattr(type(w), "_open_task_folder", lambda self, st: opened.append(st))
    assert set(w.table_shortcuts) == {"Return", "Enter", "Ctrl+F", "Esc"}
    w.table.setCurrentIndex(w.proxy.index(0, 0))
    w.table_shortcuts["Return"].activated.emit()
    assert opened == [a], "Enter opens the folder, as a double click"
    focused = []
    monkeypatch.setattr(w.search, "setFocus", lambda *a: focused.append(1))
    w.search.setText("abc")
    w.table_shortcuts["Ctrl+F"].activated.emit()
    assert focused == [1] and w.search.selectedText() == "abc", "Ctrl+F: the search box, its text selected"
    w.search.clear()
    w._apply_search()
    w.platform_facets.pick("x")
    QApplication.processEvents()
    assert w.proxy.active
    w.table_shortcuts["Esc"].activated.emit()
    assert not w.proxy.active and w.platform_facets.selection() == frozenset()
    assert "Ctrl+F" in w.search.toolTip() and "Esc" in w.filter_clear.toolTip() and ML.TABLE_CLEAR_KEY == "Esc"
    assert all(sc.context() == Qt.WidgetWithChildrenShortcut and sc.parent() is w.table
               for sc in w.table_shortcuts.values())


def test_the_tray(win):
    from PySide6.QtWidgets import QSystemTrayIcon

    from cozone.gui import mw_tray as TR

    w = win()
    w._set_paused(True)
    _add(w, 1, FAILED)
    QApplication.processEvents()
    w._facets_refresh()
    shown = []
    w._show_from_tray = lambda *a: shown.append(1)
    w._tray_activated(QSystemTrayIcon.Trigger)
    w._tray_activated(QSystemTrayIcon.DoubleClick)
    assert shown == [1, 1], "a single click opens the window too"
    w._fill_tray_menu()
    assert w.tray_pause_act.text() == "继续队列" and w.tray_attention_act.text() == "需要处理（1）"
    w.tray_pause_act.trigger()
    assert not w.sched.paused and w.pause_act.text() == "暂停队列", "the toolbar's action"
    w._fill_tray_menu()
    assert w.tray_pause_act.text() == "暂停队列"
    w.sched.set_paused(True)
    assert TR.TRAY_RESTORE_HINT.startswith("：单击或双击托盘图标恢复窗口")
    assert "单击或双击托盘图标打开窗口" in TR.TRAY_START_HINT


def test_an_old_default_window_grows_once(app, fresh_appdata, og_tmp, monkeypatch):
    from PySide6.QtCore import QRect, QSettings

    from cozone.core.settings import app_dir
    from cozone.gui import mw_layout as ML

    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), False, False
    w = mw.MainWindow(s)
    try:
        st = QSettings(str(app_dir() / ML.UI_STATE_FILE), QSettings.IniFormat)
        for k in ("table/header_ver", ML.WINDOW_MIGRATED_KEY):
            st.remove(k)
        w.resize(1180, 760)
        big = QRect(0, 0, 2560, 1400)
        assert w._migrate_window_v017(st, big)
        assert (w.width(), w.height()) == (int(2560 * ML.FIRST_SHARE), int(1400 * ML.FIRST_SHARE))
        assert st.value(ML.WINDOW_MIGRATED_KEY) is not None
        w.resize(1180, 760)
        assert not w._migrate_window_v017(st, big), "once"
        st.remove(ML.WINDOW_MIGRATED_KEY)
        assert not w._migrate_window_v017(st, QRect(0, 0, 1400, 900)), "a screen not 25 % larger"
        w.resize(1300, 760)
        assert not w._migrate_window_v017(st, big), "a size the user chose"
        w.resize(1180, 760)
        st.setValue("table/header_ver", 1)
        assert w._migrate_window_v017(st, big), "v0.18 also migrates the untouched v0.16 default size"
        assert not w._migrate_window_v017(st, big), "the migration marker, rather than the table header, makes it once"
    finally:
        w.sched.shutdown()
        if w._indexer is not None:
            w._indexer.stop()
