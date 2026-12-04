"""v0.17 the log drawer appends only the new lines of the task it shows: with 2,000 rows selected and 5 events a second
the GUI thread spends well under 10 ms a second on it (v0.16 drew the whole log on every event: ~105 ms/s); the scroll
position stays; another task, 显示详细日志 or a log that was cut draws it all again; a closed drawer draws nothing
until it opens."""
from __future__ import annotations

import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core.models import TaskSpec
from cozone.core.scheduler import RUNNING
from cozone.core.settings import Settings
from cozone.gui import main_window as mw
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
    w.resize(1180, 760)
    yield w
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def _fill(w, n=2000, lines=800):
    tasks = []
    for i in range(n):
        st = w.sched.add(TaskSpec(url=f"https://x.com/u/status/{i}", platform="x", kind="single", out_dir=w.s.out_dir))
        tasks.append(st)
        w.model.upsert(st)
    shown = tasks[0]
    shown.status = RUNNING
    shown.logs.extend((f"00:00:{k % 60:02d}", "info", f"第 {k} 行") for k in range(lines))
    w._set_log_open(True, save=False)
    w.table.selectAll()
    QApplication.processEvents()
    assert w._log_task_id == shown.id
    return tasks, shown


def test_events_append_only_their_lines_and_cost_little(win, monkeypatch):
    w = win
    tasks, shown = _fill(w)
    calls = []
    orig = w._selected
    monkeypatch.setattr(w, "_selected", lambda: calls.append(1) or orig())
    renders = []
    real = w._render_log
    monkeypatch.setattr(w, "_render_log", lambda st, same=True: renders.append(st.id) or real(st, same))
    spent = 0.0
    for k in range(50):                                   # 10 s of 5 events a second
        shown.logs.append(("00:01:00", "info", f"新的一行 {k}"))
        t0 = time.perf_counter()
        w._on_task_changed(shown)
        spent += time.perf_counter() - t0
    per_second = spent / 10 * 1000
    assert calls == [] and renders == [], "no selection mapping, no full redraw"
    assert per_second < 10, f"{per_second:.1f} ms of GUI time a second"
    text = w.log.toPlainText()
    assert text.endswith("新的一行 49") and text.count("新的一行") == 50
    assert text.count("第 ") == 800, "the old lines were not drawn again"


def test_the_scroll_position_stays(win):
    w = win
    tasks, shown = _fill(w, n=50)
    bar = w.log.verticalScrollBar()
    QApplication.processEvents()
    assert bar.maximum() > 100
    bar.setValue(bar.maximum() // 2)
    keep = bar.value()
    shown.logs.append(("00:01:00", "info", "读着上面的时候来的一行"))
    w._on_task_changed(shown)
    assert bar.value() == keep, "reading further up: the pane does not move"
    bar.setValue(bar.maximum())
    shown.logs.append(("00:01:01", "info", "最后一行"))
    w._on_task_changed(shown)
    QApplication.processEvents()
    assert bar.value() == bar.maximum(), "at the bottom: it follows"


def test_redraws_when_it_must_and_waits_while_closed(win):
    w = win
    tasks, shown = _fill(w, n=20)
    shown.logs.append(("00:01:00", "debug", "调试行"))
    w._on_task_changed(shown)
    assert "调试行" not in w.log.toPlainText()
    w.cb_verbose.setChecked(True)                       # 显示详细日志: drawn again with the debug lines
    assert "调试行" in w.log.toPlainText()
    del shown.logs[:400]                                 # the scheduler cut the log: drawn again
    shown.logs.append(("00:01:01", "info", "剪过之后"))
    w._on_task_changed(shown)
    assert "第 0 行" not in w.log.toPlainText() and "剪过之后" in w.log.toPlainText()
    w._set_log_open(False, save=False)
    shown.logs.append(("00:01:02", "info", "收起时来的"))
    w._on_task_changed(shown)
    assert "收起时来的" not in w.log.toPlainText(), "a closed drawer draws nothing"
    w._set_log_open(True, save=False)
    assert "收起时来的" in w.log.toPlainText(), "opened: drawn once"
