"""Task control (v0.7): single-task 暂停 / 继续, priority + ordering (置顶 / 移到队尾), batch operations.

Scheduler level: the fake-worker patterns of test_scheduler_reliability.py (scripted ``Popen``) and
test_scheduler_policy.py (``_run`` short-circuited) plus one real child process that writes a ``.part``
file, to prove a pause keeps the resume point.  GUI level: an offscreen MainWindow (tests/qt_helpers.py).
Everything is offline and every test gets its own %APPDATA% (``fresh_appdata``).
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time

import pytest
from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtGui import QColor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.settings import Settings, logs_dir, tasks_file
from cozone.gui import main_window as mw
from cozone.gui import mw_tasks as mwt          # _context_menu builds its QMenu here
from cozone.gui import task_model as TM
from cozone.gui.main_window import MainWindow
from tests import qt_helpers
from tests.test_scheduler_reliability import FakeProc, ev

qt_helpers.silence_message_boxes(mw)

IG = "https://www.instagram.com/nasa/"
TH = "https://www.threads.com/@zuck"
XP = "https://x.com/nasa/status/123"
BL = "https://www.bilibili.com/video/BV1GJ411x7h7"
TT = "https://www.tiktok.com/@scout2015"


def wait_for(pred, timeout: float = 10.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def spec(url: str, platform: str = "x", out_dir: str = "x") -> TaskSpec:
    return TaskSpec(url=url, platform=platform, kind="single", out_dir=out_dir)


def _log_files():
    return [p for d in logs_dir().iterdir() if d.is_dir() for p in d.iterdir()]


@pytest.fixture(autouse=True)
def _fast(monkeypatch, fresh_appdata):
    monkeypatch.setattr(S, "RETRY_DELAY", 1.0)


@pytest.fixture
def sched_factory():
    made = []

    def make(limits=(4, {}), auto_retry=1, paused=False):
        changes: list = []
        s = S.Scheduler(lambda: limits, changes.append, auto_retry=lambda: auto_retry)
        s.changes = changes
        s.last_update_time = lambda: 0.0
        if paused:
            s.set_paused(True)
        made.append(s)
        return s

    yield make
    for s in made:
        s.shutdown()


@pytest.fixture
def fake_popen(monkeypatch):
    cfg = {"lines": [], "delay": 0.0}
    made: list[FakeProc] = []
    kills: list[FakeProc] = []

    def popen(cmd, **kw):
        p = FakeProc(cfg["lines"], cfg["delay"])
        made.append(p)
        return p

    monkeypatch.setattr(S.subprocess, "Popen", popen)
    monkeypatch.setattr(S, "_kill_tree", lambda p: (kills.append(p), p.kill()))
    return cfg, made, kills


class Gate:
    """``Scheduler._run`` replacement: records the start order, blocks each task until ``release`` and
    finishes it as DONE (or whatever ``_finish`` makes of it)."""

    def __init__(self):
        self.started: list[str] = []
        self.events: dict[str, threading.Event] = {}
        self.lock = threading.Lock()

    def __call__(self, sched: S.Scheduler, st: S.TaskState) -> None:
        with self.lock:
            self.started.append(st.id)
            e = self.events.setdefault(st.id, threading.Event())
        e.wait(15)
        st.total = st.ok = 1
        sched._finish(st, [], False)

    def release(self, task_id: str) -> None:
        with self.lock:
            self.events.setdefault(task_id, threading.Event()).set()


@pytest.fixture
def gate(monkeypatch):
    g = Gate()
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: g(self, st))
    return g


# ====================================================================== pause / resume (scheduler)
def test_pause_queued_task_parks_it_and_resume_requeues(sched_factory):
    s = sched_factory(limits=(0, {}))             # nothing may start
    st = s.add(spec(XP))
    st.retries = 1
    st.logs.append(("00:00:00", "info", "old"))
    assert s.pause(st.id) is True
    assert st.status == S.PAUSED and st.message == S.PAUSED_QUEUED_NOTE and st.canceled is False
    assert S.STATUS_LABELS[S.PAUSED] == "已暂停"
    assert st.unfinished and not st.active
    assert s.queue_order() == [], "a paused task is not a candidate"
    assert s.find_active(XP) is st, "a paused task still blocks a duplicate of the same link"
    assert s.snapshot()[0]["status"] == S.PAUSED
    assert s.pause(st.id) is False, "pausing a paused task is a no-op"
    # 继续: back to QUEUED, retries and logs kept, a separator logged
    assert s.resume(st.id) is True
    assert st.status == S.QUEUED and st.message == "" and st.retries == 1
    assert [m for _, _, m in st.logs] == ["old", "---------- 继续 ----------"]
    assert s.resume(st.id) is False
    assert s.changes.count(st) >= 3, "add / pause / resume each reported the task through on_change"


def test_resume_refreshes_spec_like_a_retry(sched_factory):
    s = sched_factory(limits=(0, {}))
    seen = []
    s.refresh_spec = lambda sp: (seen.append(sp.url), setattr(sp, "out_dir", "NEW"))
    st = s.add(spec(XP))
    s.pause(st.id)
    assert seen == []
    s.resume(st.id)
    assert seen == [XP] and st.spec.out_dir == "NEW"


def test_pause_running_task_kills_worker_keeps_logs_and_resume_restarts(fake_popen, sched_factory):
    cfg, made, kills = fake_popen
    cfg["lines"] = [ev(t="log", level="info", msg="listing"), ev(t="total", n=3),
                    ev(t="bytes", name="a.mp4", done=5000, total=10000)]
    s = sched_factory()
    st = s.add(spec(XP, out_dir="x"))
    assert wait_for(lambda: st.status == S.RUNNING and st.proc is not None and st.bytes_done == 5000)
    assert s.pause(st.id) is True
    assert wait_for(lambda: st.status == S.PAUSED, 10), (st.status, st.message)
    assert kills == [made[0]], "the worker tree was killed exactly once"
    assert st.message == S.PAUSED_NOTE == "已暂停（续传点已保留）"
    assert st.canceled is False and st.pausing is False and st.retries == 0
    assert [m for _, _, m in st.logs][:1] == ["listing"] and S.PAUSED_NOTE in [m for _, _, m in st.logs]
    assert st.cur_name == "" and st.speed == 0.0
    assert _log_files() == [], "a pause is not an outcome: no per-task log file"
    assert s.running_count() == 0 and s.running_platforms() == set()
    assert s.snapshot()[0]["status"] == S.PAUSED
    # 继续 -> a new worker; the old one is not reused
    assert s.resume(st.id) is True
    assert wait_for(lambda: st.status == S.RUNNING and len(made) == 2, 10), st.status
    assert st.proc is made[1]
    assert "---------- 继续 ----------" in [m for _, _, m in st.logs]
    s.cancel(st.id)
    assert wait_for(lambda: st.status == S.CANCELED, 10)


def test_pause_during_popen_still_kills_worker(fake_popen, sched_factory):
    cfg, made, kills = fake_popen
    cfg["lines"] = [ev(t="total", n=1)]
    cfg["delay"] = 0.6                              # Popen takes a while (frozen cold start)
    s = sched_factory()
    st = s.add(spec(XP))
    assert wait_for(lambda: st.status == S.RUNNING, 5)
    time.sleep(0.1)                                 # inside Popen now, st.proc still None
    assert st.proc is None
    s.pause(st.id)
    assert st.message == "暂停中…"
    assert wait_for(lambda: st.status == S.PAUSED, 10), st.status
    assert len(made) == 1 and kills == made


PART_WORKER = r"""
import json, os, sys, time
spec = json.loads(sys.stdin.read())
out = os.path.join(spec["out_dir"], "x", "nasa")
os.makedirs(out, exist_ok=True)
part = os.path.join(out, "big.mp4.part")
with open(part, "ab") as f:
    f.write(b"x" * 1000)
def ev(d): print('@@OG ' + json.dumps(d), flush=True)
ev({'t': 'log', 'level': 'info', 'msg': 'PART ' + part})
ev({'t': 'total', 'n': 1})
for i in range(600):
    ev({'t': 'bytes', 'name': 'big.mp4', 'done': 1000 + i * 100, 'total': 10_000_000})
    time.sleep(0.1)
"""


def test_pause_real_worker_leaves_part_file_and_resume_appends(monkeypatch, sched_factory, og_tmp):
    """The one real child process: pause kills it, the .part it wrote stays; the resumed run appends."""
    monkeypatch.setattr(S, "worker_command", lambda: ([sys.executable, "-X", "utf8", "-c", PART_WORKER], None))
    s = sched_factory()
    st = s.add(spec(XP, out_dir=str(og_tmp / "dl")))
    assert wait_for(lambda: any(m.startswith("PART ") for _, _, m in st.logs), 30), st.logs
    part = next(m for _, _, m in st.logs if m.startswith("PART ")).split(" ", 1)[1]
    assert wait_for(lambda: st.bytes_done > 1000, 10)
    proc = st.proc
    s.pause(st.id)
    assert wait_for(lambda: st.status == S.PAUSED, 30), (st.status, st.message)
    assert wait_for(lambda: proc.poll() is not None, 10), "worker still alive after pause"
    assert os.path.exists(part) and os.path.getsize(part) == 1000, "pause must keep the .part file"
    assert st.message == S.PAUSED_NOTE
    s.resume(st.id)
    assert wait_for(lambda: st.status == S.RUNNING and st.proc is not None and st.proc is not proc, 30)
    assert wait_for(lambda: os.path.exists(part) and os.path.getsize(part) == 2000, 30), \
        "the resumed worker appends to the kept .part"
    s.pause(st.id)
    assert wait_for(lambda: st.status == S.PAUSED, 30)
    assert os.path.getsize(part) == 2000


def test_paused_tasks_never_start_and_do_not_count_against_limits(gate, sched_factory):
    s = sched_factory(limits=(1, {"x": 1}), paused=True)
    a, b, c = (s.add(spec(f"https://x.com/u/status/{i}")) for i in range(3))
    s.pause(b.id)
    s.set_paused(False)                             # the global 继续队列 ...
    assert wait_for(lambda: gate.started == [a.id])
    assert b.status == S.PAUSED, "... must not resume an individually paused task"
    gate.release(a.id)
    assert wait_for(lambda: a.status == S.DONE and gate.started == [a.id, c.id]), gate.started
    assert b.status == S.PAUSED, "with max_tasks = 1 the paused task did not occupy the slot"
    gate.release(c.id)
    assert wait_for(lambda: c.status == S.DONE)
    time.sleep(0.7)                                 # a few scheduler ticks
    assert b.status == S.PAUSED and gate.started == [a.id, c.id]
    s.resume(b.id)
    assert wait_for(lambda: gate.started == [a.id, c.id, b.id])
    gate.release(b.id)
    assert wait_for(lambda: b.status == S.DONE)


def test_pause_allowed_while_window_closed_or_platform_cooling_down(gate, sched_factory):
    s = sched_factory()
    noon = time.mktime(time.localtime()[:3] + (12, 0, 0, 0, 0, -1))
    s.clock = lambda: noon
    s.get_window = lambda: ("02:00", "07:00")
    st = s.add(spec(XP))
    assert wait_for(lambda: st.message.startswith("等待下载时段"), 5)
    assert s.pause(st.id) and st.status == S.PAUSED
    assert s.resume(st.id) and st.status == S.QUEUED
    assert wait_for(lambda: st.message.startswith("等待下载时段"), 5), "gated again after 继续"
    assert gate.started == []
    # platform cooldown
    s.get_window = lambda: None
    s.cooldown_until["x"] = noon + 300
    st2 = s.add(spec("https://x.com/u/status/9"))
    assert wait_for(lambda: st2.message.startswith("平台限流"), 5)
    assert s.pause(st2.id) and st2.status == S.PAUSED and st2.message == S.PAUSED_QUEUED_NOTE
    assert gate.started == []


def test_paused_survives_shutdown_and_restore(sched_factory, fake_popen):
    cfg, made, kills = fake_popen
    cfg["lines"] = [ev(t="total", n=1)]
    s = sched_factory()
    s.set_paused(True)
    parked = s.add(spec(XP))
    s.pause(parked.id)
    s.set_paused(False)
    running = s.add(spec("https://x.com/u/status/2"))
    assert wait_for(lambda: running.status == S.RUNNING and running.proc is not None)
    with s._lock:
        running.pausing = True                      # pause() asked but the worker has not died yet
    s.shutdown()
    snap = {d["spec"]["url"]: d for d in s.snapshot()}
    assert snap[XP]["status"] == S.PAUSED, "shutdown must not re-queue a paused task"
    assert snap[running.spec.url]["status"] == S.PAUSED and snap[running.spec.url]["message"] == S.PAUSED_NOTE
    # ... and tasks.json -> TaskState keeps it PAUSED (only RUNNING is re-queued)
    back = S.TaskState.from_dict(snap[XP])
    assert back.status == S.PAUSED and back.message == S.PAUSED_QUEUED_NOTE
    assert S.TaskState.from_dict(dict(snap[XP], status=S.RUNNING)).status == S.QUEUED


def test_cancel_and_retry_of_paused_task(sched_factory):
    s = sched_factory(limits=(0, {}))
    a, b = s.add(spec(XP)), s.add(spec("https://x.com/u/status/2"))
    s.pause(a.id)
    s.pause(b.id)
    s.cancel(a.id)
    assert a.status == S.CANCELED and a.message == "已取消"
    b.logs.append(("t", "info", "x"))
    s.retry(b.id)                                   # 重试 on a paused task: a fresh start
    assert b.status == S.QUEUED and b.logs == [] and b.pausing is False
    # remove() of a paused task cancels it first (nothing to kill), of a finished one just forgets it
    s.pause(b.id)
    s.remove(b.id)
    assert b.status == S.CANCELED and b.id not in s.tasks
    s.remove(a.id)
    assert a.id not in s.tasks


def test_pause_and_resume_platform(sched_factory):
    s = sched_factory(limits=(0, {}))
    x1, x2 = s.add(spec(XP)), s.add(spec("https://x.com/u/status/2"))
    ig = s.add(spec(IG, "instagram"))
    done = s.add(spec("https://x.com/u/status/3"))
    done.status = S.DONE
    assert s.pause_platform("x") == 2
    assert x1.status == x2.status == S.PAUSED and ig.status == S.QUEUED and done.status == S.DONE
    assert s.pause_platform("x") == 0
    assert s.resume_platform("instagram") == 0
    assert s.resume_platform("x") == 2 and x1.status == x2.status == S.QUEUED


# ====================================================================== priority + ordering (scheduler)
def test_manual_tasks_start_before_automatic_ones_then_fifo(gate, sched_factory):
    s = sched_factory(limits=(1, {}), paused=True)
    auto1 = s.add(spec("https://x.com/u/status/1"), priority=S.PRIORITY_AUTO)
    auto2 = s.add(spec("https://x.com/u/status/2"), priority=S.PRIORITY_AUTO)
    man1 = s.add(spec("https://x.com/u/status/3"))
    man2 = s.add(spec("https://x.com/u/status/4"), priority=S.PRIORITY_NORMAL)
    assert [t.id for t in s.queue_order()] == [man1.id, man2.id, auto1.id, auto2.id]
    assert (auto1.priority, man1.priority) == (10, 0)
    assert [t.order for t in (auto1, auto2, man1, man2)] == [1, 2, 3, 4], "FIFO numbers follow insertion"
    s.set_paused(False)
    for t in (man1, man2, auto1, auto2):
        assert wait_for(lambda t=t: gate.started[-1:] == [t.id]), gate.started
        gate.release(t.id)
        assert wait_for(lambda t=t: t.status == S.DONE)
    assert gate.started == [man1.id, man2.id, auto1.id, auto2.id]


def test_move_to_front_and_back_reorder_queue_and_display(sched_factory):
    s = sched_factory(limits=(0, {}))
    done = s.add(spec("https://x.com/u/status/0"))
    done.status = S.DONE
    a, b, c = (s.add(spec(f"https://x.com/u/status/{i}")) for i in (1, 2, 3))
    auto = s.add(spec("https://x.com/u/status/4"), priority=S.PRIORITY_AUTO)
    assert [t.id for t in s.queue_order()] == [a.id, b.id, c.id, auto.id]
    # 置顶 the automatic task: next to start, becomes a normal-priority task, shown before the first queued row
    assert s.move_to_front([auto.id]) == [auto.id]
    assert auto.priority == S.PRIORITY_NORMAL
    assert [t.id for t in s.queue_order()] == [auto.id, a.id, b.id, c.id]
    assert s.order == [done.id, auto.id, a.id, b.id, c.id], "finished rows stay above; moved right before the queue"
    # 置顶 two at once keeps their relative order
    assert s.move_to_front([c.id, b.id]) == [c.id, b.id]
    assert [t.id for t in s.queue_order()] == [c.id, b.id, auto.id, a.id]
    assert s.order == [done.id, c.id, b.id, auto.id, a.id]
    # 移到队尾
    assert s.move_to_back([c.id]) == [c.id]
    assert [t.id for t in s.queue_order()] == [b.id, auto.id, a.id, c.id]
    assert s.order[-1] == c.id
    # only QUEUED tasks move; unknown ids are ignored
    assert s.move_to_front([done.id, "nope"]) == [] and s.move_to_back([done.id]) == []
    s.pause(a.id)
    assert s.move_to_front([a.id]) == []
    # the moved order survives a snapshot / restore round trip
    snap = s.snapshot()
    assert [d["spec"]["id"] for d in snap] == s.order
    s2 = S.Scheduler(lambda: (0, {}), lambda st: None)
    try:
        for d in snap:
            s2.restore(S.TaskState.from_dict(d))
        assert [t.id for t in s2.queue_order()] == [b.id, auto.id, c.id]
        assert s2.tasks[auto.id].priority == 0 and s2.tasks[b.id].order == b.order
    finally:
        s2.shutdown()


def test_priority_and_order_persist_and_default_for_old_files():
    st = S.TaskState(spec(XP), priority=S.PRIORITY_AUTO)
    d = st.to_dict()
    assert d["priority"] == 10 and d["order"] is None
    st.order = 7
    back = S.TaskState.from_dict(st.to_dict())
    assert (back.priority, back.order) == (10, 7)
    old = {k: v for k, v in d.items() if k not in ("priority", "order")}
    back = S.TaskState.from_dict(old)
    assert (back.priority, back.order) == (0, None)
    s = S.Scheduler(lambda: (0, {}), lambda st: None)
    try:
        s.restore(back)
        assert back.order == 1, "a task without a FIFO number gets the next one"
        nxt = s.add(spec("https://x.com/u/status/2"))
        assert nxt.order == 2
        s.restore(S.TaskState.from_dict(dict(d, order=40)))
        assert s.add(spec("https://x.com/u/status/3")).order == 41
    finally:
        s.shutdown()


# ====================================================================== GUI (offscreen MainWindow)
@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def win(app, fresh_appdata, og_tmp):
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    s.max_tasks = 0                              # nothing may start
    w = MainWindow(s)
    w._set_paused(True)
    yield w
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


class _Menu(mw.QMenu):
    """A QMenu whose exec() returns at once and remembers the last built menu."""
    last = None

    def exec(self, *a, **k):
        _Menu.last = self
        return None


def _add(w, *urls):
    w.input.setPlainText("\n".join(urls))
    w._add_tasks()
    QApplication.processEvents()
    return list(w.sched.tasks.values())


def _select(w, *tasks):
    sm = w.table.selectionModel()
    sm.clearSelection()
    for t in tasks:
        row = w.model._index[t.id]
        sm.select(w.proxy.mapFromSource(w.model.index(row, 0)), QItemSelectionModel.Select | QItemSelectionModel.Rows)
    QApplication.processEvents()


def _base(text: str) -> str:
    """Menu text without its shortcut column ("\\tSpace") and the mixed-selection count ("（2 个排队中）")."""
    return re.sub(r"（\d+ 个[^）]*）$", "", text.split("\t")[0])


def _menu_texts(w, monkeypatch):
    monkeypatch.setattr(mwt, "QMenu", _Menu)
    _Menu.last = None
    w._context_menu(w.table.viewport().rect().center())
    QApplication.processEvents()
    acts = {_base(a.text()): a for a in _Menu.last.actions() if not a.isSeparator()}
    return acts


def test_context_menu_pause_resume_and_reorder(win, monkeypatch):
    w = win
    a, b, c = _add(w, IG, TH, XP)
    _select(w, a, b)
    acts = _menu_texts(w, monkeypatch)
    assert "⏸ 暂停" in acts and "▶ 继续" not in acts and "置顶" in acts and "移到队尾" in acts
    assert "暂停本平台（Instagram）" in acts and "继续本平台（Instagram）" in acts, list(acts)
    acts["⏸ 暂停"].trigger()
    QApplication.processEvents()
    assert a.status == b.status == S.PAUSED and c.status == S.QUEUED
    assert "已暂停 2 个任务" in w.notices.current
    # table: 已暂停 label in a distinct colour; the 已暂停/取消 filter shows them
    row = w.model._index[a.id]
    assert w.model.data(w.model.index(row, TM.COL_STATUS)) == "已暂停"
    col = w.model.data(w.model.index(row, TM.COL_STATUS), Qt.ForegroundRole)
    assert isinstance(col, QColor) and col.isValid()
    assert col != TM.status_color(S.DONE) and col != TM.status_color(S.FAILED) and col != TM.status_color(S.RUNNING)
    assert TM.paused_color().isValid()
    labels = [w.filter_status.itemText(k) for k in range(w.filter_status.count())]
    w.filter_status.setCurrentIndex(labels.index("已暂停/取消"))
    assert w.proxy.rowCount() == 2
    w.filter_clear.click()
    w._update_status()
    assert "已暂停 2" in w.status_text
    # the global 继续队列 leaves them paused; the context menu now offers 继续
    w._set_paused(False)
    assert a.status == b.status == S.PAUSED
    _select(w, a, b, c)
    acts = _menu_texts(w, monkeypatch)
    assert "▶ 继续" in acts and "⏸ 暂停" in acts, "mixed selection: both entries"
    acts["▶ 继续"].trigger()
    QApplication.processEvents()
    assert a.status == b.status == c.status == S.QUEUED
    assert "已继续 2 个任务" in w.notices.current
    w._set_paused(True)
    # 置顶 / 移到队尾 reorder the table and keep the moved rows selected
    _select(w, c)
    acts = _menu_texts(w, monkeypatch)
    acts["置顶"].trigger()
    QApplication.processEvents()
    assert [w.model.task_at(r) for r in range(3)] == [c, a, b]
    assert [t.id for t in w.sched.queue_order()] == [c.id, a.id, b.id]
    assert w._selected() == [c]
    _select(w, c)
    acts = _menu_texts(w, monkeypatch)
    acts["移到队尾"].trigger()
    QApplication.processEvents()
    assert [w.model.task_at(r) for r in range(3)] == [a, b, c] and w._selected() == [c]
    assert w._tasks_dirty


def test_more_menu_batch_operations(win, monkeypatch):
    w = win
    ig, th, xp, bl, tt = _add(w, IG, TH, XP, BL, TT)
    # 重试全部失败: FAILED + NEED_LOGIN re-queued, others untouched
    ig.status, th.status, xp.status, bl.status = S.FAILED, S.NEED_LOGIN, S.DONE, S.CANCELED
    w._fill_more_menu()
    acts = {a.text(): a for a in w.more_menu.actions() if not a.isSeparator()}
    assert list(acts) == ["重试全部失败", "清除完成", "清除已完成", "暂停本平台", "继续本平台", "全选",
                          "查看归档…", "批量导入…", "Cookie 状态…", "日志", "状态", "内核", "维护…", "使用提示"]
    assert not acts["暂停本平台"].isEnabled() and not acts["继续本平台"].isEnabled(), "no selection: no platform"
    acts["重试全部失败"].trigger()
    # (v0.17: a 需要登录 of a platform without a login waits for 「仍然全部重试」)
    assert ig.status == S.QUEUED and th.status == S.NEED_LOGIN and "仍然全部重试" in w.notices.action_labels
    w.notices.trigger_action(w.notices.action_labels.index("仍然全部重试"))
    assert ig.status == th.status == S.QUEUED and xp.status == S.DONE and bl.status == S.CANCELED
    # 清除已完成: DONE + CANCELED leave the list and land in the archive; the rest stays
    assert w._clear_finished() == 2
    assert set(w.sched.tasks) == {ig.id, th.id, tt.id} and w.model.rowCount() == 3
    archived = [json.loads(ln) for ln in mw.archive_file().read_text("utf-8").splitlines()]
    assert sorted(d["spec"]["url"] for d in archived) == sorted([XP, BL])
    assert all("archived_at" in d for d in archived)
    assert w._clear_finished() == 0
    # 暂停本平台 / 继续本平台 follow the selected task's platform
    _select(w, ig)
    w._fill_more_menu()
    acts = {a.text(): a for a in w.more_menu.actions() if not a.isSeparator()}
    assert "暂停本平台（Instagram）" in acts and acts["暂停本平台（Instagram）"].isEnabled()
    acts["暂停本平台（Instagram）"].trigger()
    assert ig.status == S.PAUSED and th.status == S.QUEUED and tt.status == S.QUEUED
    # (v0.16: the pause holds back the platform's later tasks too, and the notice says so)
    assert "已暂停 Instagram：停下了 1 个任务" in w.notices.current
    assert "之后加入的 Instagram 任务也会等着" in w.notices.current
    acts["继续本平台（Instagram）"].trigger()
    assert ig.status == S.QUEUED and "已继续 Instagram：1 个任务重新排队" in w.notices.current
    assert w._pause_platform("tiktok") == 1 and tt.status == S.PAUSED
    assert w._resume_platform("tiktok") == 1 and tt.status == S.QUEUED
    assert w._resume_platform("tiktok") == 0 and w.notices.current == "TikTok 没有暂停，也没有已暂停的任务"
    assert w._pause_platform("weibo") == 0 and "已暂停 微博：现在没有它的任务在排队或下载" in w.notices.current
    assert w._resume_platform("weibo") == 0 and w.notices.current == "已继续 微博（没有暂停中的任务）"
    # 全选: the menu entry and Ctrl+A in the table
    w.table.selectionModel().clearSelection()
    acts["全选"].trigger()
    QApplication.processEvents()
    assert len(w._selected()) == 3
    w.table.selectionModel().clearSelection()
    assert w._selected() == []
    w.show()
    w.table.setFocus()
    QApplication.processEvents()
    QTest.keyClick(w.table, Qt.Key_A, Qt.ControlModifier)
    QApplication.processEvents()
    assert len(w._selected()) == 3, "Ctrl+A in the table selects every row"
    w.hide()


def test_automatic_subscription_tasks_get_low_priority(win):
    w = win
    w.subs.add(IG)
    w.subs.add(TT)
    added, _ = w.update_subscriptions(list(w.subs.items), auto=True)
    assert added == 2
    autos = list(w.sched.tasks.values())
    assert all(t.priority == S.PRIORITY_AUTO == 10 for t in autos)
    manual = _add(w, XP)[-1]
    assert manual.priority == S.PRIORITY_NORMAL == 0
    assert [t.id for t in w.sched.queue_order()] == [manual.id] + [t.id for t in autos]
    # the status cell of an automatic task explains the ordering
    row = w.model._index[autos[0].id]
    assert w.model.data(w.model.index(row, TM.COL_STATUS), Qt.ToolTipRole) == TM.PRIORITY_TIP
    assert w.model.data(w.model.index(w.model._index[manual.id], TM.COL_STATUS), Qt.ToolTipRole) is None
    # the 订阅 dialog's manual update keeps normal priority
    w.subs.add(TH)
    w.update_subscriptions([w.subs.find(TH)], auto=False)
    th = next(t for t in w.sched.tasks.values() if t.spec.url.startswith("https://www.threads.com"))
    assert th.priority == 0 and w.sched.queue_order()[1] is th
    # a paused automatic task counts as unfinished for the batch notice (no premature "完成")
    shown: list = []
    w._tray_message = lambda title, text, force=False: shown.append(text)
    w.sched.pause(autos[0].id)
    autos[1].status = S.DONE
    w.bridge.changed.emit(autos[1])
    QApplication.processEvents()
    assert shown == [] and w._auto_batch == {autos[0].id, autos[1].id}
    w.subs.remove([s.key for s in w.subs.items])


def test_paused_tasks_are_restored_paused(app, fresh_appdata, og_tmp, monkeypatch):
    monkeypatch.setattr(MainWindow, "_tray_available", staticmethod(lambda: True))
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates, s.max_tasks = str(og_tmp / "dl"), True, False, 0
    paused = S.TaskState(TaskSpec(url=IG, platform="instagram", kind="profile", out_dir="E:\\old"), status=S.PAUSED,
                         message=S.PAUSED_NOTE, ok=2, priority=S.PRIORITY_AUTO)
    paused.order = 5
    done = S.TaskState(TaskSpec(url=XP, platform="x", kind="single", out_dir="E:\\old"), status=S.DONE)
    tasks_file().write_text(json.dumps([paused.to_dict(), done.to_dict()], ensure_ascii=False), "utf-8")
    w = MainWindow(s)
    try:
        t = {x.spec.url: x for x in w.sched.tasks.values()}
        assert t[IG].status == S.PAUSED and t[IG].message == S.PAUSED_NOTE and t[IG].ok == 2
        assert (t[IG].priority, t[IG].order) == (10, 5)
        assert t[IG].spec.out_dir == s.out_dir, "a paused task gets the current download dir on restore"
        assert t[IG].id not in w._sub_skip, "resuming it later must count as a subscription run"
        assert not w.sched.paused, "only QUEUED tasks make a visible start pause the queue"
        assert w.statusBar().currentMessage() == ""
        w._update_status()
        assert "已暂停 1" in w.status_text
        # restart with the task still paused keeps it paused; a resume puts it in the queue
        w._shutdown()
        data = {d["spec"]["url"]: d for d in json.loads(tasks_file().read_text("utf-8"))}
        assert data[IG]["status"] == S.PAUSED
    finally:
        if w._indexer is not None:
            w._indexer.stop()
