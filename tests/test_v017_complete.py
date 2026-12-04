"""v0.17 「补齐不完整」 goes through ``Scheduler.retry(id, full_scan=True)``: the task's own 「只补新内容」 stays as the
user saved it (v0.16 wrote stop_on_existing = 0 into the task for good), the next attempt logs that it ignores it once
and runs a full scan, a complete run clears ``interrupted`` and a later retry is incremental again.  Real ``_run`` /
``_finish``, the worker faked at the scheduler's module seams."""
from __future__ import annotations

import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import scheduler as S
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.settings import Settings
from cozone.gui import main_window as mw
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

URL = "https://x.com/someone"
DONE_EV = {"t": "done", "ok": 0, "skip": 1, "fail": 0, "incomplete": False}


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def fed(monkeypatch):
    """The specs the fake worker was given, in order."""
    got: list = []

    class _Proc:
        returncode = 0

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(S, "spawn_worker", lambda job=None: _Proc())
    monkeypatch.setattr(S, "feed_spec", lambda proc, spec: got.append(spec))
    monkeypatch.setattr(S, "iter_events", lambda proc: iter([{"t": "file", "status": "skip", "path": "a.jpg"},
                                                             dict(DONE_EV)]))
    return got


@pytest.fixture()
def win(app, fresh_appdata, og_tmp, fed):
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), False, False
    w = mw.MainWindow(s)
    w._set_paused(True)
    yield w
    w.sched.shutdown()
    w._save_tasks(force=True)
    if w._indexer is not None:
        w._indexer.stop()


def _wait(cond, timeout=15.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return bool(cond())


def test_complete_keeps_the_options_and_scans_in_full_once(win, fed, monkeypatch):
    w = win
    monkeypatch.setattr(type(w), "_confirm", lambda self, title, text, ok, danger=False: True)
    st = w.sched.add(TaskSpec(url=URL, platform="x", kind="profile", out_dir=w.s.out_dir,
                              options=TaskOptions(stop_on_existing=10)))
    st.status, st.incomplete, st.total, st.ok, st.ended = S.DONE, True, 3, 3, time.time()
    w.bridge.changed.emit(st)
    QApplication.processEvents()
    assert w._complete_incomplete() == 1
    assert st.status == S.QUEUED and st.interrupted
    assert st.spec.options.stop_on_existing == 10, "the saved 「只补新内容」 is never changed"
    w._set_paused(False)
    assert _wait(lambda: st.status == S.DONE and len(fed) == 1), (st.status, st.message)
    assert int(fed[0].options.stop_on_existing) == 0, "the attempt itself is a full scan"
    assert any(m == "补齐：本次忽略「只补新内容」做一次完整扫描" for _t, _l, m in st.logs), st.logs
    assert not any("上次运行被中断" in m for _t, _l, m in st.logs), "a 补齐 is not an interrupted run"
    assert not st.interrupted, "a complete run makes it incremental again"
    assert st.spec.options.stop_on_existing == 10
    # a later retry is incremental
    w.sched.retry(st.id)
    assert _wait(lambda: st.status == S.DONE and len(fed) == 2)
    assert int(fed[1].options.stop_on_existing) == 10
    assert not any("完整扫描" in m for _t, _l, m in st.logs)
