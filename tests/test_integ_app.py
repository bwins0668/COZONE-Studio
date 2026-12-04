"""v0.11 integration fixes on the app side (task list, tray, subscriptions, exit safety), offline and offscreen.

* A1 右键「加入订阅」 judges a share short link by its resolved target (the worker's 「→ url」 log line / the input
  preview): a single video or a 音频 tab offers no entry, an already subscribed target says 「已在订阅中」, a
  mixed selection subscribes only what can be; an unknown target keeps the background resolution on click
* A2 the 需要登录 / 需要验证 status filters show the DONE tasks whose login stopped working half-way - exactly
  what the status bar counts; A4: those still get 「登录 … 后重试」, a plain finished task does not
* A3 idle automatic updates (新下载 0, nothing failed) are archived without 「已把 N 条历史任务移入归档」; a pass
  that also archives the user's own tasks keeps the notice
* A5 the scheduler's 「需要人工验证」 notice: once per new hold, in the notice bar and as a balloon (window
  hidden), with 「处理验证」 for the held platform on the notice and on the balloon click; the button leaves a
  maximized window maximized, and a handled verification ends the (persistent) notice
* A6 a hung share-link lookup (input preview, 加入订阅, the 订阅 window's hand-over at close) never holds up the
  exit: ``qthreads._at_exit`` cancels the released workers and the abandonable lookups end at once - also in a
  real interpreter teardown (child process: Qt aborts with 0xC0000409 when it destroys a running QThread)

``router.resolve_short`` is always faked (no network); every test has its own %APPDATA% (``fresh_appdata``).
"""
from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import router
from cozone.core import scheduler as S
from cozone.core.errors import ErrorKind
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.settings import Settings
from cozone.gui import main_window as mw
from cozone.gui import mw_tasks as mwt
from cozone.gui import qthreads as QT
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

ROOT = Path(__file__).resolve().parents[1]
DY_SHARE = "https://www.iesdouyin.com/share/user/MS4wLjABAAAAshare?sec_uid=MS4wLjABAAAAshare&from_ssr=1"
DY_VIDEO = "https://www.iesdouyin.com/share/video/7300000000000000001/?region=CN"
BL = "https://space.bilibili.com/12345"
BL_TAB = "https://space.bilibili.com/12345/audio"             # (v0.13: /dynamic is the UP主 itself)
TT = "https://www.tiktok.com/@scout2015"
XHS = "https://www.xiaohongshu.com/user/profile/5f3c1a2b0000000001001234"
XHS2 = "https://www.xiaohongshu.com/user/profile/5f3c1a2b0000000001005678"
VERIFY_MSG = "小红书要求人工验证（461）"
SUB, ALREADY = "🔔 加入订阅", "已在订阅中（打开订阅更新）"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def win(app, fresh_appdata, og_tmp, monkeypatch):
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    s.max_tasks = 0                              # nothing may start
    w = MainWindow(s)
    w._set_paused(True)
    balloons: list = []

    def balloon(title, text, force=False):      # like _tray_message: a new balloon forgets the old route
        w._tray_route = None
        balloons.append((title, text))

    monkeypatch.setattr(w, "_tray_message", balloon)
    w.balloons = balloons
    yield w
    w.hide()
    w._health_timer.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def pump(pred, timeout: float = 5.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    return pred()


class _Menu(mw.QMenu):
    """A QMenu whose exec() returns at once and remembers the last built menu."""
    last = None

    def exec(self, *a, **k):
        _Menu.last = self
        return None


def _menu(w, monkeypatch, tasks, trigger: str = "") -> list[str]:
    """Select ``tasks``, right-click: the context menu's entries (``trigger``: click that one right away)."""
    monkeypatch.setattr(mwt, "QMenu", _Menu)
    QApplication.processEvents()
    w._reselect([t.id for t in tasks])
    assert {t.id for t in w._selected()} == {t.id for t in tasks}
    w._context_menu(w.table.viewport().rect().center())
    acts = {a.text().split("\t")[0]: a for a in _Menu.last.actions() if not a.isSeparator()}
    if trigger:
        acts[trigger].trigger()
    return list(acts)


def _short_task(w, url: str, platform: str, target: str = "") -> S.TaskState:
    st = w.sched.add(TaskSpec(url=url, platform=platform, kind="short", out_dir=w.s.out_dir))
    if target:                                   # what the worker logs after 「解析短链接」
        st.logs += [("12:00:00", "info", f"解析短链接: {url}"), ("12:00:01", "info", f"→ {target}")]
    return st


# ====================================================================== A1
def test_subscribe_entry_judges_short_links_by_their_target(win, monkeypatch):
    w = win
    calls: list = []

    def resolve(url, proxy=None, timeout=15):
        calls.append(url)
        return {"https://v.douyin.com/New1/": DY_SHARE}[url]

    monkeypatch.setattr(router, "resolve_short", resolve)
    video = _short_task(w, "https://v.douyin.com/Video1/", "douyin", DY_VIDEO)
    tab = _short_task(w, "https://b23.tv/likes1", "bilibili", BL_TAB)
    preview = _short_task(w, "https://v.douyin.com/Prev1/", "douyin")
    w._short_cache_dict()["https://v.douyin.com/Prev1/"] = DY_VIDEO          # the input preview resolved it
    up = _short_task(w, "https://b23.tv/up1", "bilibili", BL)
    known = _short_task(w, "https://v.douyin.com/AbCdE/", "douyin", DY_SHARE)
    unknown = _short_task(w, "https://v.douyin.com/New1/", "douyin")
    profile = w.sched.add(TaskSpec(url=TT, platform="tiktok", kind="profile", out_dir=w.s.out_dir))
    # a single video / a 音频 tab as the known target: nothing to subscribe
    for t in (video, tab, preview):
        acts = _menu(w, monkeypatch, [t])
        assert SUB not in acts and ALREADY not in acts, (t.spec.url, acts)
    # a known profile: 加入订阅 - and 已在订阅中 once its target (not the short link) is subscribed
    assert SUB in _menu(w, monkeypatch, [up])
    w.subs.add(BL)
    acts = _menu(w, monkeypatch, [up])
    assert ALREADY in acts and SUB not in acts
    # a single video next to a profile: the entry acts on the profile only
    got: list = []
    w._subscribe_tasks = lambda sel: got.append([t.id for t in sel])
    try:
        assert SUB in _menu(w, monkeypatch, [video, profile], trigger=SUB)
    finally:
        del w._subscribe_tasks                               # the real method again
    assert got == [[profile.id]]
    # a profile not subscribed yet, and an unknown target: offered; the unknown one is resolved in the background on
    # click, after which both are known as subscribed (the same profile)
    assert SUB in _menu(w, monkeypatch, [known])
    assert SUB in _menu(w, monkeypatch, [unknown], trigger=SUB)
    assert pump(lambda: w.notices.current.startswith("分享短链接："))
    assert calls == ["https://v.douyin.com/New1/"] and w.subs.find(DY_SHARE) is not None
    for t in (unknown, known):
        acts = _menu(w, monkeypatch, [t])
        assert ALREADY in acts and SUB not in acts, t.spec.url
    assert calls == ["https://v.douyin.com/New1/"], "building the menu never makes a request"


# ====================================================================== A2 / A4
def test_login_filters_show_what_the_status_bar_counts(win, monkeypatch):
    w = win

    def task(i: int, status: str, kind: str = "") -> S.TaskState:
        st = w.sched.add(TaskSpec(url=f"https://www.douyin.com/user/MS4wLjABAAAA{i}", platform="douyin",
                                  kind="profile", out_dir=w.s.out_dir))
        st.status, st.error_kind, st.ok = status, kind, 3 if status == S.DONE else 0
        w.bridge.changed.emit(st)
        return st

    need = task(1, S.NEED_LOGIN, "need_login")
    half_login = task(2, S.DONE, "need_login")              # saved files, then the login expired
    verify = task(3, S.NEED_VERIFY, "need_verify")
    half_verify = task(4, S.DONE, "need_verify")
    plain = task(5, S.DONE)
    QApplication.processEvents()
    w._update_status()
    assert "2 个任务需要登录" in w.status_text and "2 个任务需要验证" in w.status_text
    labels = [w.filter_status.itemText(k) for k in range(w.filter_status.count())]

    def shown(label: str) -> set:
        w.filter_status.setCurrentIndex(labels.index(label))
        return {w.proxy.task_at(r).id for r in range(w.proxy.rowCount())}

    assert shown("需要登录") == {need.id, half_login.id}
    assert shown("需要验证") == {verify.id, half_verify.id}
    assert shown("已完成") == {half_login.id, half_verify.id, plain.id}, "still 已完成 as well"
    # a retried half-way task leaves the filter and the count together
    assert shown("需要登录") == {need.id, half_login.id}
    w.sched.retry(half_login.id)
    QApplication.processEvents()
    assert {w.proxy.task_at(r).id for r in range(w.proxy.rowCount())} == {need.id}
    w._update_status()
    assert "1 个任务需要登录" in w.status_text
    w.filter_clear.click()
    # A4: 「登录 … 后重试」 for a task with a login problem (also a DONE one), never for a plain finished task;
    # v0.16: a task that needs a login gets it once, as the first entry 「登录 抖音 并重试」
    assert "登录 抖音 后重试" in _menu(w, monkeypatch, [half_verify])
    entries = _menu(w, monkeypatch, [need])
    assert entries[0] == "登录 抖音 并重试" and "登录 抖音 后重试" not in entries, entries
    assert not {"登录 抖音 后重试", "登录 抖音 并重试"} & set(_menu(w, monkeypatch, [plain]))


# ====================================================================== A3
def test_idle_automatic_updates_are_archived_without_a_notice(win):
    w = win
    now = time.time()

    def done(name: str, auto: bool, ok: int = 0, ended: float = now - 2 * 3600) -> S.TaskState:
        st = w.sched.add(TaskSpec(url=f"https://www.tiktok.com/@{name}", platform="tiktok", kind="profile",
                                  out_dir=w.s.out_dir), priority=S.PRIORITY_AUTO if auto else S.PRIORITY_NORMAL)
        st.status, st.ok, st.started, st.ended = S.DONE, ok, ended - 5, ended
        return st

    idle = [done(f"idle{i}", auto=True) for i in range(3)]
    w._tasks_dirty = True
    w._save_tasks()
    assert not any(t.id in w.sched.tasks for t in idle), "archived an hour after they ended"
    assert not any("移入归档" in x for x in w.notices.texts()), w.notices.texts()
    # the count limit takes one of the user's own tasks (with an idle automatic one): that is worth saying
    w.s.archive_keep = 1
    mine = [done(f"mine{i}", auto=False, ok=2, ended=now - 60 * i) for i in (1, 2)]
    done("idle9", auto=True)
    w._tasks_dirty = True
    w._save_tasks()
    assert mine[0].id in w.sched.tasks and mine[1].id not in w.sched.tasks
    assert w.notices.current == mwt.ARCHIVED_NOTICE.format(n=2)


# ====================================================================== A5
def test_verification_hold_notice_offers_handle_verify(win, monkeypatch):
    w = win
    assert w.s.tray_notify and not w.isVisible()
    handled: list = []
    monkeypatch.setattr(w, "_handle_verify", lambda p, sel: handled.append((p, [t.id for t in sel])) or 1)

    def verify_fail(url: str) -> S.TaskState:
        st = w.sched.add(TaskSpec(url=url, platform="xiaohongshu", kind="profile", out_dir=w.s.out_dir,
                                  options=TaskOptions()))
        st.status = S.RUNNING
        w.sched._finish(st, [VERIFY_MSG], False, kind=ErrorKind.NEED_VERIFY)
        QApplication.processEvents()
        assert st.status == S.NEED_VERIFY
        return st

    def holds() -> list:
        return [x for x in w.notices.texts() if x.startswith("需要人工验证：小红书 要求人工验证")]

    a = verify_fail(XHS)
    assert "xiaohongshu" in w.sched.held_platforms()
    assert len(holds()) == 1 and w.notices.current == holds()[0] and w.notices.level == "warn"
    assert w.notices.action_labels == ["处理验证"]
    assert w.balloons == [("需要人工验证", holds()[0].split("：", 1)[1])]
    assert w._tray_route == "verify:xiaohongshu"
    # the platform is held already: a second verification is no new notice / balloon (v0.12: the history merges a
    # key's notices and dedupes its balloon, so count the notices behind the verify:<platform> entry)
    b = verify_fail(XHS2)
    assert len(holds()) == 1 and len(w.balloons) == 1 and w.notices.count_of("verify:xiaohongshu") == 1
    # the notice's 「处理验证」: window up, the platform's waiting tasks selected and handed to 处理验证
    assert w.notices.trigger_action(0)
    assert handled == [("xiaohongshu", [a.id, b.id])] and w.isVisible()
    assert {t.id for t in w._selected()} == {a.id, b.id}
    # a click on the balloon does the same
    w.hide()
    w._balloon_clicked()
    assert handled[1:] == [("xiaohongshu", [a.id, b.id])] and w.isVisible() and w._tray_route is None
    # handled in the meantime (hold lifted, tasks retried): a late click only says so
    w.sched.release_verify("xiaohongshu")
    for t in (a, b):
        w.sched.retry(t.id)
    QApplication.processEvents()
    assert w._verify_from_notice("xiaohongshu") == 0 and len(handled) == 2
    assert w.notices.current == "小红书 的验证已经处理过了"
    assert w.notices.sticky == "", "the stale hold notice must not come back with 「处理验证」"
    # any other scheduler notice stays as it was: no action, no balloon route
    w._on_sched_notice("平台多次失败", "抖音 的多个任务连续失败")
    assert w.notices.action_labels == [] and w._tray_route is None and len(w.balloons) == 2


def test_handle_verify_from_the_notice_bar_keeps_the_window_and_ends_the_notice(win, monkeypatch):
    """「处理验证」 on the notice bar of a maximized window: the window stays maximized (no showNormal()), and once
    the verification is done the hold's persistent notice does not come back when the 「验证已处理」 notice expires."""
    w = win
    opened: list = []

    class _Dlg:                                  # the login window in verify mode (faked): the user solved it
        def __init__(self, platform, parent=None, settings=None, url=None, verify=False):
            opened.append((platform, url, verify))

        def exec(self):
            return 1

        def deleteLater(self):
            pass

    monkeypatch.setattr(mwt, "LoginBrowser", _Dlg)
    monkeypatch.setattr(mwt, "webengine_available", lambda: True)
    w.showMaximized()
    QApplication.processEvents()
    assert w.isMaximized()
    st = w.sched.add(TaskSpec(url=XHS, platform="xiaohongshu", kind="profile", out_dir=w.s.out_dir,
                              options=TaskOptions()))
    st.status = S.RUNNING
    w.sched._finish(st, [VERIFY_MSG], False, kind=ErrorKind.NEED_VERIFY)
    QApplication.processEvents()
    hold = w.notices.current
    assert hold.startswith("需要人工验证：小红书 ") and w.notices.sticky == hold
    assert w.notices.trigger_action(0)
    QApplication.processEvents()
    assert opened == [("xiaohongshu", XHS, True)]
    assert w.isMaximized(), "the notice's button must not un-maximize the window"
    assert "xiaohongshu" not in w.sched.held_platforms() and st.status == S.QUEUED
    assert w.notices.current.startswith("小红书 的验证已处理")
    assert w.notices.sticky == "", "the handled hold's notice would come back with 「处理验证」"
    w.notices._expire()                          # the short notice times out: the bar goes away
    assert w.notices.current == "" and hold in w.notices.texts()


def _pump(pred=lambda: False, timeout: float = 2.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    QApplication.processEvents()
    return pred()


def _hold(w, platform: str, url: str) -> S.TaskState:
    """An attempt of ``platform`` ends need_verify: the real chain _finish -> login_guard -> on_notice -> the bar."""
    st = w.sched.add(TaskSpec(url=url, platform=platform, kind="profile", out_dir=w.s.out_dir, options=TaskOptions()))
    st.status = S.RUNNING
    w.sched._finish(st, [f"{platform} 要求人工验证"], False, kind=ErrorKind.NEED_VERIFY)
    assert _pump(lambda: f"verify:{platform}" in [w.notices._sticky_key] + w.notices.held_keys)
    return st


def _expire(w) -> None:
    """The short notice on top runs out (what its single-shot timer does)."""
    if w.notices._timer.isActive():
        w.notices._timer.stop()
        w.notices._expire()


def _stale(w) -> bool:
    return w.notices.current.startswith("需要人工验证") or w.notices.sticky.startswith("需要人工验证") or any(
        k.startswith("verify:") for k in w.notices.held_keys)


@pytest.mark.parametrize("on_top", ["net_down", "update", "routine"])
def test_a_handled_verification_never_comes_back_from_under_another_notice(win, monkeypatch, on_top):
    """(final review scheduler-1) The 「需要人工验证」 notice under another one - the network notice, the daily
    「下载内核有新版本」 (both important: it waits underneath) or a routine persistent one (it covers it 15 s) - and the
    verification handled from the task's right-click: once the one on top is over, ✕'d or ran out, the handled notice
    came back with its 「处理验证」 button.  It ends by its key now."""
    w = win
    monkeypatch.setattr(mwt, "webengine_available", lambda: False)       # (精简版: the question box says 是)
    st = _hold(w, "xiaohongshu", XHS)
    if on_top == "net_down":
        w._on_local_problem("net", S.NET_NOTICE.format(what="小红书的域名解析失败"))
    elif on_top == "update":
        w._on_update_info({"gallery_dl": {"current": "1.29.0", "latest": "1.30.1", "update_available": True}})
    else:
        w.notify("订阅自动更新：已加入 2 个任务", key="auto:queued")
    assert not w.notices.current.startswith("需要人工验证")
    assert w._handle_verify("xiaohongshu", [st]) == 1 and "xiaohongshu" not in w.sched.held_platforms()
    _expire(w)                                        # 「小红书 的验证已处理…」 runs out
    if on_top == "net_down":
        w._on_local_over("net", "back")
        _expire(w)
    elif on_top == "update":
        w.notices.clear()                             # ✕ on the update notice
    assert not _stale(w), (w.notices.current, w.notices.sticky, w.notices.held_keys)


def test_a_handled_verification_under_another_one_stays_away(win, monkeypatch):
    """(final review scheduler-1) Two platforms held: the one underneath handled first, then the one on top - the
    first one's notice does not come back; a hold lifted in 登录管理 ends its notice too."""
    w = win
    monkeypatch.setattr(mwt, "webengine_available", lambda: False)
    a = _hold(w, "xiaohongshu", XHS)
    b = _hold(w, "douyin", "https://www.douyin.com/user/MS4wLjABAAAAverify1")
    assert w.notices.current.startswith("需要人工验证：抖音") and w.notices.held_keys == ["verify:xiaohongshu"]
    assert w._handle_verify("xiaohongshu", [a]) == 1
    _expire(w)
    assert w.notices.current.startswith("需要人工验证：抖音") and w.notices.held_keys == []
    assert w._handle_verify("douyin", [b]) == 1
    _expire(w)
    assert not _stale(w), (w.notices.current, w.notices.held_keys)
    # 登录管理: a fresh login there releases the guard itself - the notice goes when the window closes
    _hold(w, "xiaohongshu", XHS2)
    from cozone.core import login_guard
    from cozone.gui import mw_dialogs

    class _Manager:
        def __init__(self, *a, **k):
            pass

        def exec(self):
            login_guard.release("xiaohongshu")
            return 0

        def deleteLater(self):  # noqa: N802
            pass
    monkeypatch.setattr(mw_dialogs, "LoginManager", _Manager)
    w._open_login_manager()
    _expire(w)
    assert not _stale(w), (w.notices.current, w.notices.held_keys)


# ====================================================================== A6
def test_abandonable_worker_reports_and_ends_at_cancel():
    got: list = []
    w = QT.FnWorker(lambda stop: ("ok", stop()), abandon=True)
    w.done.connect(lambda r, e: got.append((r, e)))
    w.start()
    assert pump(lambda: bool(got)) and got == [(("ok", False), None)] and w.wait(5000)
    got.clear()
    bad = QT.FnWorker(lambda stop: 1 / 0, abandon=True)
    bad.done.connect(lambda r, e: got.append((r, e)))
    bad.start()
    assert pump(lambda: bool(got)) and got[0][0] is None and got[0][1].startswith("ZeroDivisionError")
    assert bad.wait(5000)
    # cancelled while the call hangs: the QThread ends at once, without a result; the call sees stop() later
    got.clear()
    gate, seen = threading.Event(), []

    def hang(stop):
        gate.wait(20)
        seen.append(stop())
        return "late"

    c = QT.FnWorker(hang, abandon=True)
    c.done.connect(lambda r, e: got.append((r, e)))
    c.start()
    time.sleep(0.1)
    t0 = time.monotonic()
    c.cancel()
    assert c.wait(3000) and time.monotonic() - t0 < 2.0
    gate.set()
    assert pump(lambda: seen == [True])
    QApplication.processEvents()
    assert got == [], "an abandoned call reports nothing"
    for t in (w, bad, c):
        t.deleteLater()
    QApplication.processEvents()


def test_short_link_lookups_never_hold_up_the_exit(win, monkeypatch):
    w = win
    slow = ("https://v.douyin.com/Hang1/", "https://b23.tv/Hang2", "https://xhslink.com/o/Hang3")
    gate = threading.Event()
    calls: list = []

    def hung(url, proxy=None, timeout=15, **kwargs):
        calls.append(url)
        gate.wait(20)                              # stuck in DNS / redirects (bounded: never leaks past the test)
        raise ConnectionError("offline")

    monkeypatch.setattr(router, "resolve_short", hung)
    monkeypatch.setattr(QT, "EXIT_WAIT_MS", 5000)
    try:
        w.input.setPlainText(slow[0])
        w._resolve_preview_shorts()                # explicit resolve-only in v019, not a preview timer
        t = w.sched.add(TaskSpec(url=slow[1], platform="bilibili", kind="short", out_dir=w.s.out_dir))
        w._subscribe_tasks([t])                    # 右键 加入订阅, target unknown
        dlg = w._open_subscriptions()
        dlg.add_box.setPlainText(slow[2])
        dlg._add_from_box()
        assert pump(lambda: slow[2] in calls)
        dlg.close()                                # still resolving: the link goes to the main window
        QApplication.processEvents()
        assert pump(lambda: sorted(calls) == sorted(slow + slow[2:])), calls
        running = [x for x in list(QT._ORPHANS) if QT._alive(x)]
        assert len(running) >= 3, "preview, 加入订阅 and the hand-over are blocked"
        t0 = time.monotonic()
        QT._at_exit()                              # what the interpreter runs before Qt's teardown
        assert time.monotonic() - t0 < 2.5, "the exit waited for a hung lookup"
        assert not any(QT._alive(x) for x in running)
    finally:
        gate.set()
    QApplication.processEvents()
    assert len(w.subs) == 0 and not w.notices.current.startswith("分享短链接："), "abandoned lookups report nothing"


def test_tray_restore_keeps_a_maximized_window_maximized(win):
    """Tray double-click / 「显示主窗口」 / any balloon click (``_show_from_tray``): a window that was maximized
    when it went to the tray comes back maximized; a minimized one comes back as it was before."""
    w = win
    w.showMaximized()
    QApplication.processEvents()
    assert w.isMaximized()
    w.hide()                                     # 「最小化到托盘」: closeEvent hides the window
    QApplication.processEvents()
    w._show_from_tray()
    QApplication.processEvents()
    assert w.isVisible() and w.isMaximized(), "showNormal() un-maximized the window"
    w.showMinimized()
    QApplication.processEvents()
    w._show_from_tray()
    QApplication.processEvents()
    assert w.isVisible() and not w.isMinimized() and w.isMaximized()
    w.showNormal()
    w.hide()
    w._balloon_clicked()                         # a plain balloon: just the window, as it was
    QApplication.processEvents()
    assert w.isVisible() and not w.isMaximized() and not w.isMinimized()


def test_login_check_never_holds_up_the_exit(app, fresh_appdata, monkeypatch):
    """「检查登录」 in 登录管理 can hang in DNS / 20-30 s timeouts and never polls stop(): closing the window and then
    quitting must not wait for it (an abandonable FnWorker, like the short-link lookups)."""
    from cozone.core import cookies as CK
    from cozone.gui import login_dialog as ld

    gate, calls = threading.Event(), []

    def hung(platform, settings=None, profile_url="", record=True, runner=None):
        calls.append(platform)
        gate.wait(20)
        raise ConnectionError("offline")

    monkeypatch.setattr(CK, "check_login", hung)
    monkeypatch.setattr(QT, "EXIT_WAIT_MS", 5000)
    lm = ld.LoginManager(None, Settings.load())
    try:
        lm._check("bilibili")
        assert pump(lambda: calls == ["bilibili"])
        worker = lm._workers[0]
        lm.shutdown()                              # what closing the window does: cancel + release
        t0 = time.monotonic()
        QT._at_exit()
        assert time.monotonic() - t0 < 2.5, "the exit waited for a hung login check"
        assert not QT._alive(worker)
    finally:
        gate.set()
        lm.deleteLater()
    QApplication.processEvents()


def test_login_and_retry_also_ends_the_hold_notice(win, monkeypatch):
    """「登录 … 后重试」 lifts a 「需要人工验证」 hold too: its persistent notice (with 「处理验证」) goes with it."""
    w = win

    class _Dlg:                                  # the login window (faked): the user logged in again
        def __init__(self, platform, parent=None, settings=None, url=None, verify=False):
            pass

        def exec(self):
            return 1

        def deleteLater(self):
            pass

    monkeypatch.setattr(mwt, "LoginBrowser", _Dlg)
    st = w.sched.add(TaskSpec(url=XHS, platform="xiaohongshu", kind="profile", out_dir=w.s.out_dir,
                              options=TaskOptions()))
    st.status = S.RUNNING
    w.sched._finish(st, [VERIFY_MSG], False, kind=ErrorKind.NEED_VERIFY)
    QApplication.processEvents()
    assert w.notices.sticky.startswith("需要人工验证：小红书 ")
    w._login_and_retry("xiaohongshu", [st])
    QApplication.processEvents()
    assert "xiaohongshu" not in w.sched.held_platforms() and st.status == S.QUEUED
    assert w.notices.sticky == "", "the hold's notice would come back with 「处理验证」 after a fresh login"


EXIT_SCRIPT = """
import sys, threading, time
from PySide6.QtCore import QCoreApplication
from cozone.gui import qthreads as QT
QT.EXIT_WAIT_MS = 1000
app = QCoreApplication(sys.argv)
gate = threading.Event()
w = QT.FnWorker(lambda stop: gate.wait(30), abandon=True)   # a share-link lookup stuck in DNS
w.start()
QT.release(w)
time.sleep(0.2)
print("LOOKUP RUNNING", w.isRunning(), flush=True)
sys.exit(0)                                                 # real teardown: atexit, then Qt deletes its objects
"""


def test_interpreter_exit_with_a_hung_lookup_does_not_abort(child_env, og_tmp):
    env = child_env(og_tmp / "appdata")
    t0 = time.monotonic()
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", EXIT_SCRIPT], cwd=str(ROOT), env=env,
                       capture_output=True, timeout=120)
    out = p.stdout.decode("utf-8", "replace") + p.stderr.decode("utf-8", "replace")
    assert "LOOKUP RUNNING True" in out, out
    assert p.returncode == 0, f"exit code {p.returncode & 0xFFFFFFFF:#x}\n{out}"
    assert time.monotonic() - t0 < 60


# ====================================================================== A7: final review (lifecycle)
IG = "https://www.instagram.com/nasa/"


def _cookie_export(platform: str) -> None:
    """A dummy login export (``login_cookie_file``): the 「自动」 cookie mode sends it, so the tasks carry a login."""
    from cozone.core.settings import login_cookie_file

    f = login_cookie_file(platform)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("# Netscape HTTP Cookie File\n.xiaohongshu.com\tTRUE\t/\tTRUE\t0\tweb_session\tdummy\n", "utf-8")


def _batch(w, urls) -> dict:
    for u in urls:
        w.subs.add(u)
    added, _ = w.update_subscriptions([w.subs.find(u) for u in urls], auto=True)
    assert added == len(urls)
    return {w.sched.tasks[i].spec.url: w.sched.tasks[i] for i in w._auto_batch}


def _end(w, st, status, ok=0, kind="", message=""):
    st.status, st.ok, st.error_kind, st.message, st.ended = status, ok, kind, message, time.time()
    w.bridge.changed.emit(st)
    QApplication.processEvents()


def _batch_notices(w) -> list:
    return [x for x in w.notices.texts() if "订阅自动更新完成" in x]


def test_the_running_batch_and_a_held_verification_survive_the_count_limit(win):
    """Once the user's own finished tasks fill 「最多保留 N 条」, automatic tasks are archived first -- but never the
    batch that is still running (its notice counts them) nor a 需要验证 task of a held platform (the way to
    「处理验证」); and archiving automatic tasks alone raises no 「已把 N 条历史任务移入归档」 (lifecycle-3)."""
    from cozone.core import login_guard

    w = win
    w.s.archive_keep = 100
    now = time.time()
    for i in range(100):
        st = S.TaskState(TaskSpec(url=f"https://x.com/u/status/{i + 1}", platform="x", kind="single",
                                  out_dir=w.s.out_dir), status=S.DONE, ok=1)
        st.ended = st.started = now - 3600 - i * 600
        w.sched.restore(st)
        w._sub_skip.add(st.id)
    QApplication.processEvents()
    w._save_tasks(force=True)
    tasks = _batch(w, [IG, XHS, TT])
    ig, xhs, tt = tasks[IG], tasks[XHS], tasks[TT]
    try:
        _end(w, ig, S.DONE, ok=5, message="完成：新下载 5")
        w._save_tasks(force=True)
        login_guard.hold("xiaohongshu", "滑块验证", url=XHS)
        _end(w, xhs, S.NEED_VERIFY, kind="need_verify", message="需要验证")
        w._save_tasks(force=True)
        assert ig.id in w.sched.tasks and xhs.id in w.sched.tasks, "the running batch stays"
        _end(w, tt, S.DONE, ok=1, message="完成：新下载 1")
        assert _batch_notices(w) == ["订阅自动更新完成：3 个订阅，新增 6 个文件；1 个订阅失败（需要验证 1）"]
        w._tasks_dirty = True
        w._save_tasks()
        assert ig.id not in w.sched.tasks and tt.id not in w.sched.tasks, "the batch is over: automatic first"
        assert xhs.id in w.sched.tasks, "a 需要验证 task of a held platform stays"
        assert sum(t.priority == S.PRIORITY_NORMAL for t in w.sched.tasks.values()) == 100
        assert not any("移入归档" in x for x in w.notices.texts()), w.notices.texts()
    finally:
        login_guard.release("xiaohongshu")


def test_deleting_the_last_pending_task_of_a_batch_still_announces_it(win):
    """The removed task's own change never reaches the batch check (lifecycle-9): its 新增 files were lost."""
    w = win
    tasks = _batch(w, [IG, TT])
    _end(w, tasks[IG], S.DONE, ok=3, message="完成：新下载 3")
    assert _batch_notices(w) == []
    w._remove([tasks[TT]])                                  # 删除 (toolbar / Delete key) of the queued one
    QApplication.processEvents()
    assert _batch_notices(w) == ["订阅自动更新完成：2 个订阅，新增 3 个文件"] and not w._auto_batch


def test_notices_naming_a_held_platform_offer_handle_verify(win, monkeypatch):
    """The hold's own notice is replaced by the next persistent one (lifecycle-6): every notice that names the held
    platform offers 「处理验证」; the tray's 立即更新全部订阅 says why nothing was added (lifecycle-7)."""
    from cozone.core import login_guard

    w = win
    calls: list = []
    monkeypatch.setattr(w, "_verify_from_notice", lambda p: calls.append(p) or 1)
    _cookie_export("xiaohongshu")
    login_guard.hold("xiaohongshu", "滑块验证", url=XHS)
    try:
        w.subs.add(IG)
        w.subs.add(XHS)
        w.update_subscriptions(list(w.subs.items), auto=True)
        assert w.notices.current.startswith("订阅自动更新：已加入 1 个任务，"
                                            "1 个带登录的订阅因 小红书 需要人工验证而跳过")
        assert w.notices.action_labels == ["处理验证"]
        assert w.notices.trigger_action(0) and calls == ["xiaohongshu"]
        # the batch ends: its notice names the held platform too
        _end(w, next(iter(w.sched.tasks.values())), S.DONE, ok=2, message="完成：新下载 2")
        assert "需要人工验证而跳过" in w.notices.current and "处理验证" in w.notices.action_labels
        # tray, every subscription held: the balloon says so (it used to claim 「0 个订阅都已在队列中」)
        w.subs.remove([w.subs.find(IG).key])
        w.balloons.clear()
        w._update_all_from_tray()
        QApplication.processEvents()
        assert w.balloons == [("订阅更新",
                               "没有新任务：1 个带登录的订阅因 小红书 需要人工验证而跳过（处理验证后恢复）。")]
        assert w._tray_route == "verify:xiaohongshu"
    finally:
        login_guard.release("xiaohongshu")


def test_switching_a_held_platform_login_off_releases_its_waiting_tasks(win, monkeypatch):
    """A queued task keeps the login it had when it was added; the hold gate is decided from it.  Turning the
    platform's login off in 设置 (not 退出登录) refreshes the waiting tasks at once (lifecycle-4): the task is no
    longer gated and an automatic batch is not blocked by it."""
    from cozone.core import login_guard
    from cozone.gui import mw_dialogs

    w = win
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: None)       # a start is only a status change
    w.s.max_tasks = 2
    _cookie_export("xiaohongshu")
    w.subs.add(XHS)
    w.update_subscriptions(list(w.subs.items))                    # manual 更新: carries the login
    st = next(iter(w.sched.tasks.values()))
    login_guard.hold("xiaohongshu", "滑块验证", url=XHS)
    try:
        w.sched._tick()
        assert st.message == S.VERIFY_GATE and st.status == S.QUEUED
        w.s.cookies["xiaohongshu"] = {"mode": "none", "browser": "", "file": ""}

        class _Sig:
            def connect(self, *_a, **_k):
                return None

        class _Dlg:                                                 # 设置 → 登录 / Cookie: 不使用, then OK
            motion_preferences_changed = _Sig()

            def __init__(self, *a, **k):
                pass

            def exec(self):
                return 1

            def deleteLater(self):
                pass
        monkeypatch.setattr(mw_dialogs, "SettingsDialog", _Dlg)
        w._open_settings()
        assert st.spec.cookies is None
        w.sched._tick()
        assert st.status == S.RUNNING and st.message != S.VERIFY_GATE, "no longer gated: it starts"
    finally:
        login_guard.release("xiaohongshu")


# ====================================================================== A8: final review (texts)
def test_qt_standard_buttons_read_chinese(app):
    """No translator was installed, so every QMessageBox.question showed Yes / No while the texts say 点「是」
    (the lite 处理验证 question, the takeover question)."""
    import inspect

    from PySide6.QtWidgets import QMessageBox

    from cozone.gui import app as gui_app

    assert "install_qt_translations(app)" in inspect.getsource(gui_app.run_gui)
    t = gui_app.install_qt_translations(QApplication.instance())
    try:
        assert t is not None
        box = QMessageBox(QMessageBox.Question, "", "", QMessageBox.Yes | QMessageBox.No)
        assert box.button(QMessageBox.Yes).text().startswith("是")
        assert box.button(QMessageBox.No).text().startswith("否")
        box.deleteLater()
    finally:
        if t is not None:
            QApplication.instance().removeTranslator(t)


def test_retry_failed_says_what_it_retries(win):
    """「重试失败」 re-queues FAILED / NEED_LOGIN / NEED_VERIFY tasks; a DONE task whose login stopped half-way also
    counts as 需要登录, but retrying it without a new login cannot help: the tooltips say where that one goes."""
    from PySide6.QtGui import QAction

    from cozone.gui import mw_layout

    w = win
    tips = [a.toolTip() for a in w.findChildren(QAction) if a.text() in ("重试失败", "重试全部失败")]
    tips += [a.toolTip() for a in w.more_menu.actions() if a.text() == "重试全部失败"]
    assert tips and all(t == mw_layout.RETRY_FAILED_TIP for t in tips), tips
    assert "右键「登录 … 并重试」" in mw_layout.RETRY_FAILED_TIP     # (v0.16: the first entry of the menu)


def test_login_check_line_keeps_details_in_the_tooltip(win):
    """The 检查登录 result line: endpoint names and the like go to the tooltip, 直连 / 代理 only when a request was
    really sent."""
    from cozone.core import cookies as CK
    from cozone.gui.login_dialog import LoginManager

    w = win
    lm = LoginManager(w, w.s)
    try:
        res = CK.LoginCheck(platform="douyin", state="guest", detail="没有抖音登录 Cookie（sessionid）",
                            egress="代理 http://127.0.0.1:7890")
        lm._check_done("douyin", None, res, None)
        assert lm.check_status.text() == "抖音：未登录 / 游客 · 代理 http://127.0.0.1:7890"
        assert lm.check_status.toolTip() == "没有抖音登录 Cookie（sessionid）"
        local = CK.LoginCheck(platform="instagram", state="local", detail="只核对了本地 Cookie（未联网）：无 · 未配置")
        assert local.text() == "只核对了本地 Cookie"
    finally:
        lm.close()


def test_login_manager_shows_a_hold_with_handle_verify(win, monkeypatch):
    """登录管理 is the place that always leads to 「处理验证」 for a held platform (lifecycle-6: the hold's notice may
    be gone and its 需要验证 task archived or deleted); the lite build's 「重新登录」 is 「重新设置 Cookie」 (ux-7)."""
    from PySide6.QtWidgets import QPushButton

    from cozone.core import login_guard
    from cozone.core.settings import PLATFORMS
    from cozone.gui import login_dialog as LDG

    w = win
    calls: list = []
    monkeypatch.setattr(w, "_verify_from_notice", lambda p: calls.append(p) or 0)
    login_guard.hold("xiaohongshu", "滑块验证", url=XHS)
    lm = None
    try:
        lm = LDG.LoginManager(w, w.s)
        row = PLATFORMS.index("xiaohongshu")
        assert lm.table.item(row, 1).text().endswith("⚠️ 需要人工验证")
        buttons = {b.text(): b for b in lm.table.cellWidget(row, lm.COL_ACTIONS).findChildren(QPushButton)}
        assert "处理验证" in buttons
        other = PLATFORMS.index("douyin")
        assert "处理验证" not in [b.text() for b in lm.table.cellWidget(other, lm.COL_ACTIONS)
                                 .findChildren(QPushButton)]
        buttons["处理验证"].click()
        QApplication.processEvents()
        assert calls == ["xiaohongshu"]
        lm.close()
        monkeypatch.setattr(LDG, "webengine_available", lambda: False)
        lm = LDG.LoginManager(w, w.s)
        texts = [b.text() for b in lm.table.cellWidget(row, lm.COL_ACTIONS).findChildren(QPushButton)]
        assert "重新设置 Cookie" in texts and "重新登录" not in texts
    finally:
        if lm is not None:
            lm.close()
        login_guard.release("xiaohongshu")


def test_tray_update_all_says_when_every_subscription_is_backed_off(win):
    """lifecycle-7: subscriptions in the automatic back-off are no 「已在队列中」 either."""
    w = win
    w.subs.add(IG)
    t0 = time.time()
    for i in range(3):
        w.subs.record_run(IG, 0, t0 - 60 + i, ok=False, error_kind="transient", error="HTTP 412")
    w._update_all_from_tray()
    QApplication.processEvents()
    assert w.balloons[-1] == ("订阅更新", "没有新任务：1 个连续失败的订阅暂缓重试。")
