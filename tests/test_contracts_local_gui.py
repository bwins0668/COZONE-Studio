"""v0.12 contract step, the GUI side (offscreen, in-process Qt like test_sub_run_options.py).

C6  ``MainWindow`` wires ``Scheduler.on_local`` to the new ``Bridge.local`` signal (emitted from the scheduler thread,
    delivered on the GUI thread) and that to ``_on_local_problem`` (mw_tasks: logs it and shows the notice, G3);
    ``Scheduler.get_reserve_gb`` reads ``Settings.min_free_gb``; ``_refresh_spec`` fills ``TaskOptions.min_free_mb``.
C7  ``notify(..., key=...)``: one history entry and one balloon a day per key (G4); ``important_key`` (local: /
    verify: / update:).
C3  the batch notice counts a subscription that failed because of this machine as 「本机问题」 (``fail_group``),
    apart from the failures (integration: 「N 个订阅因本机问题没有完成」).
"""
from __future__ import annotations

import logging
import threading
import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import scheduler as S
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.settings import Settings
from cozone.core.task_state import TaskState
from cozone.gui import main_window as mw
from cozone.gui import mw_subscriptions as MS
from cozone.gui import mw_tray
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

WEIBO = "https://weibo.com/u/2803301701"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def win(app, fresh_appdata, og_tmp, monkeypatch):
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    s.health_probe = False
    w = MainWindow(s)
    w._set_paused(True)
    monkeypatch.setattr(w, "_tray_message", lambda title, text, force=False: None)
    yield w
    w._health_timer.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


class _Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.items: list[tuple[str, str]] = []          # (message, thread name)

    def emit(self, record):
        self.items.append((record.getMessage(), threading.current_thread().name))


@pytest.fixture()
def gui_log():
    h = _Records()
    lg = logging.getLogger("cozone.gui")
    old = lg.level
    lg.addHandler(h)
    lg.setLevel(logging.DEBUG)
    yield h
    lg.removeHandler(h)
    lg.setLevel(old)


def _pump(pred, timeout: float = 5.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def _local_lines(h: _Records) -> list[tuple[str, str]]:
    return [(m, t) for m, t in h.items if m.startswith("本机问题")]


# ====================================================================== C6: on_local -> Bridge -> _on_local_problem
def test_on_local_from_the_scheduler_thread_reaches_the_stub_on_the_gui_thread(win, gui_log):
    assert hasattr(mw._Bridge, "local")
    t = threading.Thread(target=lambda: win.sched.on_local("disk", "OSError: [Errno 28] No space left on device"),
                         name="fake-scheduler")
    t.start()
    t.join(5)
    assert _pump(lambda: _local_lines(gui_log)), gui_log.items
    msg, thread = _local_lines(gui_log)[0]
    assert msg == "本机问题（磁盘空间不足）：OSError: [Errno 28] No space left on device"
    assert thread == threading.main_thread().name, "queued onto the GUI thread"
    win._on_local_problem("weird", "x" * 500)                     # an unknown cause / a long text: logged, cut
    assert _local_lines(gui_log)[-1][0] == "本机问题（weird）：" + "x" * 300


def test_a_local_failure_of_a_task_goes_scheduler_bridge_stub(win, gui_log):
    """(G3: the task waits at the network gate; the announcement reaches ``_on_local_problem``, which shows it.)"""
    st = win.sched.add(TaskSpec(url=WEIBO, platform="weibo", kind="profile", out_dir=win.s.out_dir))
    st.status = S.RUNNING
    win.sched._finish(st, ["ConnectionError: [Errno 11001] getaddrinfo failed"], False)   # (scheduler side)
    assert st.status == S.QUEUED and st.local_wait == "net" and st.message == S.NET_WAIT, st.message
    assert _pump(lambda: _local_lines(gui_log)), gui_log.items
    assert _local_lines(gui_log)[0][0] == "本机问题（网络不可用）：" + S.NET_NOTICE.format(what="微博的域名解析失败")
    assert any(S.NET_NOTICE.format(what="微博的域名解析失败") in str(h) for h in win.notices.history)


def test_reserve_setting_reaches_the_scheduler_and_the_task_options(win):
    assert win.s.min_free_gb == 2.0 and win.sched.get_reserve_gb() == 2.0
    spec = TaskSpec(url=WEIBO, platform="weibo", kind="profile", out_dir="old", options=TaskOptions())
    win._refresh_spec(spec)
    assert spec.options.min_free_mb == 2048 and spec.out_dir == win.s.out_dir
    win.s.min_free_gb = 3.5                                        # (the settings dialog edits it in place)
    assert win.sched.get_reserve_gb() == 3.5
    win._refresh_spec(spec)
    assert spec.options.min_free_mb == 3584
    win.s.min_free_gb = 0                                          # 0 = no check
    win._refresh_spec(spec)
    assert spec.options.min_free_mb == 0 and win.sched.get_reserve_gb() == 0.0
    win.s.min_free_gb = -1                                         # junk set in code: no check, never an error
    win._refresh_spec(spec)
    assert spec.options.min_free_mb == 0 and win.sched.get_reserve_gb() == 0.0


def test_a_task_started_by_the_scheduler_gets_the_reserve(win, monkeypatch):
    """``refresh_spec`` runs right before every start: the worker gets the current 保留空间."""
    seen = []
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: seen.append(st.spec.options.min_free_mb))
    win.s.min_free_gb = 1.5
    win.sched.add(TaskSpec(url=WEIBO, platform="weibo", kind="profile", out_dir=win.s.out_dir))
    win._set_paused(False)
    assert _pump(lambda: seen), "the scheduler started the task"
    assert seen == [1536]


# ====================================================================== C7: notify(key=)
@pytest.mark.parametrize("key, important", [
    ("local:disk", True), ("local:root", True), ("local:net", True), ("verify:douyin", True),
    ("update:gallery-dl", True), ("", False), (None, False), ("sub:bilibili:profile:1", False),
    ("Local:disk", False), ("notlocal:disk", False), ("platform:instagram", True), ("platforms:x", False),
    ("bulk:held", True), ("bulk:breaker:instagram", True), ("bulk:done:b1", False), ("cool:instagram", False),
])
def test_important_key(key, important):
    assert mw_tray.important_key(key) is important
    # (v0.16: + platform:, bulk:held, bulk:breaker:; v0.17: + run:)
    assert mw_tray.IMPORTANT_KEY_PREFIXES == ("local:", "verify:", "update:", "platform:", "bulk:held", "bulk:breaker:",
                                              "run:")


def test_notify_accepts_a_key_and_behaves_as_before(win, monkeypatch):
    """v0.12 (G4): the same key is one history entry (×2, the latest text) and one balloon a day; '' as before."""
    balloons = []
    monkeypatch.setattr(win, "_tray_message", lambda title, text, force=False: balloons.append((title, text)))
    n = len(win.notices.history)
    win.notify("磁盘空间不足：剩余 1.2 GB（保留 2 GB）", title="本机问题", level="warn", tray=True, key="local:disk")
    win.notify("磁盘空间不足：剩余 0.9 GB（保留 2 GB）", title="本机问题", level="warn", tray=True, key="local:disk")
    win.notify("普通通知")
    win.notify("普通通知", tray=True)
    win.notify("普通通知", tray=True)
    assert [h[1:] for h in win.notices.history[n:]] == [
        ("本机问题", "磁盘空间不足：剩余 0.9 GB（保留 2 GB）", "warn"),
        ("", "普通通知", "info"), ("", "普通通知", "info"), ("", "普通通知", "info")]
    assert win.notices.count_of("local:disk") == 2
    line = next(x for x in win.notices.history_lines() if "磁盘空间不足" in x)
    assert line.endswith("本机问题：磁盘空间不足：剩余 0.9 GB（保留 2 GB） ×2"), line
    assert balloons == [("本机问题", "磁盘空间不足：剩余 1.2 GB（保留 2 GB）"), ("COZONE", "普通通知"),
                        ("COZONE", "普通通知")], "a key: once a day; no key: every time, as before"


# ====================================================================== C3: the batch notice's 本机问题 group
def _task(status: str, error_kind: str = "", ok: int = 0, fail: int = 0) -> TaskState:
    st = TaskState(TaskSpec(url=WEIBO, platform="weibo", kind="profile", out_dir="x"), status=status)
    st.error_kind, st.ok, st.fail = error_kind, ok, fail
    return st


def test_fail_group_of_a_local_failure():
    assert MS.fail_group(_task(S.FAILED, "local")) == "local"
    assert MS.fail_group(_task(S.DONE, "local", ok=3)) == "", "files saved, then the disk was full: no failure"
    assert MS.fail_group(_task(S.FAILED, "transient")) == "other"
    assert MS.fail_group(_task(S.FAILED, "rate_limited")) == "rate_limited"
    assert ("local", "本机问题") in MS.FAIL_GROUPS and MS.FAIL_GROUPS[-1] == ("other", "其它")


def test_the_batch_notice_counts_local_failures_apart(win, monkeypatch):
    """(integration: the local one is no failure - its own clause, never counted as 其它 or as a failure)"""
    texts = []
    monkeypatch.setattr(win, "notify", lambda text, **kw: texts.append(text))
    a, b, c = _task(S.FAILED, "local"), _task(S.FAILED, "transient"), _task(S.DONE, ok=2)
    for t in (a, b, c):
        win.sched.restore(t)
    win._auto_batch, win._auto_batch_subs = {a.id, b.id, c.id}, 3
    win._finish_auto_batch()
    assert texts and "3 个订阅" in texts[-1], texts
    assert "；1 个订阅失败（其它 1）；1 个订阅因本机问题没有完成" in texts[-1], texts
