"""v0.14 G3: quitting with torrents downloading.

* the question says 「2 个种子在下载：退出前会保存续传点（最多等 8 秒），下次启动接着下」; 否 changes nothing
  (``stop_long('exit')`` cannot be undone, so it is only called once the exit is decided);
* then the window waits for the BT workers (``long_alive()``) in an event loop without user input - the
  window keeps painting and its timers run, a wait cursor and 「正在保存 BT 续传点…」 show - at most
  ``BT_STOP_GRACE`` (8 s, asserted < 8.5 s), and only then ``shutdown()``;
* ``--quit`` / a takeover (``quit_app(force=True)``) waits the same way without asking; no torrent, no wait; a
  second close while it waits is ignored.

The scheduler is the window's real one with ``stop_long`` / ``long_alive`` / ``shutdown`` replaced (a fake whose
workers leave after 3 s, or never); no worker process starts.
"""
from __future__ import annotations

import time

import pytest
from PySide6.QtCore import QEventLoop, QTimer, Qt
from PySide6.QtWidgets import QApplication

from cozone.core.models import TaskSpec
from cozone.core.scheduler import BT_STOP_GRACE, RUNNING
from cozone.gui import mw_tray
from cozone.gui.main_window import MainWindow
from tests import qt_helpers
from tests.test_gui_v014_input import H2, MAGNET, close_window, make_settings
from tests.test_gui_v014_input import no_real_dialogs  # noqa: F401 (autouse here too: a modal window fails, never blocks)

pytestmark = pytest.mark.bt_open


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


class Fake:
    """The scheduler's long-task side: ``alive_for`` seconds after ``stop_long('exit')`` its workers are gone
    (None = never)."""

    def __init__(self, w, monkeypatch, alive_for=3.0, workers=2):
        self.w, self.alive_for, self.workers = w, alive_for, workers
        self.stops: list = []
        self.t0 = None
        self.shut_at = None
        self.during: list = []                       # (cursor, notice, status label) seen while waiting
        real_shutdown = w.sched.shutdown

        def stop_long(why="exit"):
            self.stops.append((why, time.monotonic()))
            self.t0 = time.monotonic()
            return self.workers

        def long_alive():
            if self.t0 is None:
                return 0
            cur = QApplication.overrideCursor()
            if getattr(w, "_exit_waiting", False):
                self.during.append((cur.shape() if cur is not None else None, w.notices.current,
                                    w.status_label.text()))
            if self.alive_for is None or time.monotonic() - self.t0 < self.alive_for:
                return self.workers
            return 0

        def shutdown():
            self.shut_at = time.monotonic()
            real_shutdown()

        monkeypatch.setattr(w.sched, "stop_long", stop_long)
        monkeypatch.setattr(w.sched, "long_alive", long_alive)
        monkeypatch.setattr(w.sched, "shutdown", shutdown)


@pytest.fixture
def win(app, fresh_appdata, og_tmp):
    s = make_settings(og_tmp)
    s.minimize_to_tray = False
    w = MainWindow(s)
    w._set_paused(True)
    yield w
    close_window(w)
    QApplication.instance().setQuitOnLastWindowClosed(True)


def _running(w, url, platform, kind="single"):
    st = w.sched.add(TaskSpec(url=url, platform=platform, kind=kind, out_dir=w.s.out_dir))
    st.status = RUNNING
    return st


@pytest.fixture
def answers(monkeypatch):
    rec = {"asked": [], "answer": mw_tray.QMessageBox.Yes}
    monkeypatch.setattr(mw_tray.QMessageBox, "question",
                        staticmethod(lambda *a, **k: rec["asked"].append(a[2]) or rec["answer"]))
    return rec


@pytest.fixture
def loops(monkeypatch):
    """The flags the exit's event loop runs with."""
    seen: list = []

    class _Loop(QEventLoop):
        def exec(self, flags=QEventLoop.ProcessEventsFlag.AllEvents):
            seen.append(flags)
            return super().exec(flags)

    monkeypatch.setattr(mw_tray, "QEventLoop", _Loop)
    return seen


def test_the_question_names_the_torrents_and_no_changes_nothing(win, monkeypatch, answers):
    w = win
    fake = Fake(w, monkeypatch)
    _running(w, MAGNET, "bt")
    _running(w, f"magnet:?xt=urn:btih:{H2}", "bt")
    w.show()
    answers["answer"] = mw_tray.QMessageBox.No
    w.close()
    QApplication.processEvents()
    assert answers["asked"] == ["2 个种子在下载：退出前会保存续传点（最多等 8 秒），下次启动接着下。\n确定退出吗？"]
    assert fake.stops == [] and fake.shut_at is None and w.isVisible(), "否: the torrents go on, nothing stops"
    _running(w, "https://x.com/nasa/status/1", "x")
    w.close()
    assert answers["asked"][-1] == ("2 个种子在下载：退出前会保存续传点（最多等 8 秒），下次启动接着下。"
                                    "其他 1 个任务下次启动会重新排队。\n确定退出吗？")
    assert w._quit_text().count("种子") == 1


def test_the_exit_waits_for_the_workers_then_shuts_down(win, monkeypatch, answers, loops):
    w = win
    fake = Fake(w, monkeypatch, alive_for=3.0)
    _running(w, MAGNET, "bt")
    ticks: list = []
    QTimer.singleShot(500, lambda: ticks.append(time.monotonic()))     # (the window keeps running its events)
    w.show()
    t0 = time.monotonic()
    w.close()
    took = time.monotonic() - t0
    assert [why for why, _t in fake.stops] == ["exit"] and len(answers["asked"]) == 1
    # (it ends soon after the last worker left, not at the 8 s limit)
    assert 2.9 <= took < 4.5 and fake.shut_at is not None and fake.shut_at >= fake.t0 + 2.9, took
    assert ticks and ticks[0] < fake.shut_at, "events were processed while it waited"
    assert loops == [QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents], "no user input meanwhile"
    shapes = {c for c, _n, _s in fake.during}
    assert shapes == {Qt.WaitCursor} and QApplication.overrideCursor() is None
    assert any(s == mw_tray.EXIT_SAVING_TEXT == "正在保存 BT 续传点…" for _c, _n, s in fake.during)
    assert all(n != mw_tray.EXIT_SAVING_TEXT for _c, n, _s in fake.during), "exit progress is not persistent notice history"
    assert not w.isVisible() and w.sched.stopped


def test_the_exit_gives_up_after_the_grace(win, monkeypatch, answers):
    w = win
    fake = Fake(w, monkeypatch, alive_for=None)             # a worker that never leaves
    _running(w, MAGNET, "bt")
    w.show()
    t0 = time.monotonic()
    w.close()
    took = time.monotonic() - t0
    assert mw_tray.EXIT_WAIT_S == BT_STOP_GRACE == 8.0
    assert BT_STOP_GRACE - 0.1 <= took < 8.5, took
    assert fake.shut_at is not None and fake.shut_at - fake.t0 < 8.5


def test_quit_force_waits_without_asking_and_a_second_close_is_ignored(win, monkeypatch, answers):
    w = win
    fake = Fake(w, monkeypatch, alive_for=1.5)
    _running(w, MAGNET, "bt")
    seconds: list = []
    real_alive = w.sched.long_alive

    def alive():
        n = real_alive()
        if n and not seconds:
            seconds.append(1)
            w.close()                                        # (another --quit while it waits)
        return n

    monkeypatch.setattr(w.sched, "long_alive", alive)
    shutdowns: list = []
    real = w._shutdown
    monkeypatch.setattr(w, "_shutdown", lambda: shutdowns.append(1) or real())
    w.show()
    w.quit_app(force=True)
    QApplication.processEvents()
    assert answers["asked"] == [] and [why for why, _t in fake.stops] == ["exit"]
    assert seconds == [1] and shutdowns == [1], "the second close waited for the first"


def test_no_torrent_no_wait(win, monkeypatch, answers):
    w = win
    fake = Fake(w, monkeypatch)
    _running(w, "https://x.com/nasa/status/1", "x")
    w.show()
    t0 = time.monotonic()
    w.close()
    assert time.monotonic() - t0 < 2.0 and fake.stops == [] and fake.shut_at is not None
    assert answers["asked"] == [mw_tray.QUIT_TEXT] == ["还有任务在下载，确定退出吗？下次启动会重新排队。"]
