"""v0.16 G4: login in one step and the platform notices (gui/mw_safety.py, contract C11), offscreen.

* the first context-menu entries: 「登录 Instagram 并重试」 for 需要登录 / 匿名访问受限 / 登录已失效 rows,
  「在登录管理里完成验证」 for a verification (TaskState fixtures with ``error_reason``; no browser, no network);
* 3 Instagram tasks that need a login: one notice with 「登录 Instagram 并重试」; results restored from the last run get
  none; a saved login turns it into 「重试 3 个」, which re-queues exactly those 3;
* 「登录 … 并重试」 with a fake login window retries by itself (no second notice);
* an automatic pause (soft_block) gets a persistent notice with 「继续本平台」 that resumes the platform - also a pause
  taken over from the last run; a cooldown has one until it ends;
* the one-time 「我使用的平台」 hint after an upgrade (``last_seen_version``).
"""
from __future__ import annotations

import time

import pytest
from PySide6.QtWidgets import QApplication, QMenu

from cozone import __version__
from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.probe_urls import PLATFORMS as PROBE_PLATFORMS
from cozone.core.settings import Settings
from cozone.core.task_state import TaskState
from cozone.gui import main_window as mw
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

IG = "https://www.instagram.com/{}/"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _settings(og_tmp, **kw) -> Settings:
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    s.last_seen_version = __version__            # (the upgrade hint has a test of its own)
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def _close(w) -> None:
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def _spin(cond, timeout=3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


@pytest.fixture()
def win(fresh_appdata, og_tmp):
    w = mw.MainWindow(_settings(og_tmp))
    w._set_paused(True)
    _spin(lambda: False, 0.1)
    yield w
    _close(w)


def finished(w, name: str, status: str, *, reason: str = "", platform: str = "instagram", ended=None,
             kind: str = "") -> TaskState:
    """A finished task in the window (restored like a saved one: the change reaches ``_safety_watch``)."""
    url = IG.format(name) if platform == "instagram" else f"https://www.douyin.com/user/{name}"
    st = TaskState(spec=TaskSpec(url=url, platform=platform, kind="profile", out_dir=w.s.out_dir))
    st.status, st.error_reason, st.error_kind = status, reason, kind
    st.ended = time.time() if ended is None else ended
    st.message = "测试"
    return w.sched.restore(st)


def login_entries(w, sel) -> list[str]:
    return [a.text() for a in w._login_actions(sel)]


# ====================================================================== the context menu
def test_the_first_menu_entry_logs_in_or_verifies(win):
    w = win
    need = finished(w, "a", S.NEED_LOGIN)
    anon = finished(w, "b", S.FAILED, reason="anon_refused", kind="rate_limited")
    stale = finished(w, "c", S.FAILED, reason="login_expired", kind="need_login")
    verify = finished(w, "d", S.NEED_VERIFY, reason="challenge")
    plain = finished(w, "e", S.FAILED, kind="transient")
    for st in (need, anon, stale):
        assert login_entries(w, [st]) == ["登录 Instagram 并重试"], st.error_reason
    from cozone.core import login_guard

    login_guard.hold("instagram", "测试", IG.format("d"))         # (the challenge's hold)
    try:
        _check_held_entries(w, verify, anon, plain)
    finally:
        login_guard.release("instagram")


def _check_held_entries(w, verify, anon, plain) -> None:
    assert login_entries(w, [verify]) == ["在登录管理里完成验证"]
    assert login_entries(w, [plain]) == [], "an ordinary failure offers no login"
    assert login_entries(w, [verify, anon]) == ["在登录管理里完成验证", "登录 Instagram 并重试"], \
        "the kind of the first selected row comes first"
    queued = w.sched.add(TaskSpec(url=IG.format("q"), platform="instagram", kind="profile", out_dir=w.s.out_dir))
    assert login_entries(w, [queued]) == [], "an unfinished task waits for nothing"
    yt = TaskState(spec=TaskSpec(url="https://www.youtube.com/@x", platform="youtube", kind="channel",
                                 out_dir=w.s.out_dir))
    yt.status = S.NEED_LOGIN
    assert login_entries(w, [yt]) == [], "YouTube has no login"
    acts = w._login_actions([anon])
    assert all(a.parent() is None for a in acts), "parentless: the menu takes them"
    assert "保存登录后" in acts[0].toolTip()


def test_the_login_entries_come_first_in_the_task_menu(win, monkeypatch):
    from cozone.gui import mw_tasks

    w = win
    st = finished(w, "a", S.FAILED, reason="anon_refused")
    seen: list = []

    class Recorded(QMenu):                      # (a patched QMenu.exec is never called: a subclass's is)
        def exec(self, *a, **k):
            seen.append([x.text() for x in self.actions()])

    monkeypatch.setattr(mw_tasks, "QMenu", Recorded)
    monkeypatch.setattr(w, "_selected", lambda: [st])
    w._context_menu(w.table.viewport().rect().center())
    assert seen and seen[0][0] == "登录 Instagram 并重试" and seen[0][1] == "", seen   # (then a separator)


# ====================================================================== one notice per platform, 「重试 N 个」
def test_three_tasks_one_notice_and_restored_ones_none(win):
    w = win
    old = finished(w, "old", S.NEED_LOGIN, ended=time.time() - 86400)     # (last run's result: tracked, no notice)
    assert _spin(lambda: False, 0.3) is False
    assert not any(getattr(e, "key", "") == "login:instagram" for e in w.notices.history)
    assert login_entries(w, [old]) == ["登录 Instagram 并重试"], "the menu still offers it"
    finished(w, "a", S.NEED_LOGIN)
    finished(w, "b", S.FAILED, reason="login_expired")
    assert _spin(lambda: w.notices.current.startswith("3 个 Instagram 任务需要"))
    finished(w, "c", S.FAILED, reason="anon_refused")
    assert _spin(lambda: w.notices.current.startswith("4 个 Instagram"))
    assert w.notices.current == "4 个 Instagram 任务需要登录：Instagram 在你的网络上不登录就下不了"
    assert w.notices.action_labels == ["登录 Instagram 并重试"]
    entries = [e for e in w.notices.history if getattr(e, "key", "") == "login:instagram"]
    assert len(entries) == 1, "one notice for the platform, updated in place"
    # a douyin task gets its own
    finished(w, "dy", S.NEED_LOGIN, platform="douyin")
    assert _spin(lambda: any(getattr(e, "key", "") == "login:douyin" for e in w.notices.history))


def test_a_saved_login_offers_retry_n_and_retries_only_those(win):
    w = win
    waiting = [finished(w, n, S.NEED_LOGIN) for n in ("a", "b")] + [finished(w, "c", S.FAILED, reason="anon_refused")]
    other = finished(w, "x", S.FAILED, kind="transient")          # (failed for another reason: never retried here)
    assert _spin(lambda: w.notices.current.startswith("3 个 Instagram"))
    w._login_saved("instagram")
    assert w.notices.current == "Instagram 已登录 · 重试 3 个等待登录的任务"
    assert w.notices.action_labels == ["重试 3 个"]
    assert w.notices.trigger_action(0)
    assert all(t.status == S.QUEUED for t in waiting), [t.status for t in waiting]
    assert other.status == S.FAILED
    assert w.notices.current == "已重试 3 个 Instagram 任务（带上新的登录）"
    _spin(lambda: False, 0.3)
    assert not w._login_waiting("instagram")


def test_login_and_retry_from_the_menu_retries_by_itself(win, monkeypatch):
    from cozone.gui import login_dialog as ld

    w = win
    waiting = [finished(w, n, S.NEED_LOGIN) for n in ("a", "b", "c")]
    assert _spin(lambda: w.notices.current.startswith("3 个 Instagram"))

    class FakeLogin:
        def __init__(self, platform, parent=None, settings=None, **_k):
            self.platform, self.parent_ = platform, parent

        def exec(self):
            ld.login_saved(self.parent_, self.platform)       # (what the real window does after saving)
            return 1

        def deleteLater(self):
            pass

    monkeypatch.setattr(ld, "LoginBrowser", FakeLogin)
    action = w._login_actions([waiting[0]])[0]
    action.trigger()
    assert all(t.status == S.QUEUED for t in waiting)
    assert w.notices.current == "已重试 3 个 Instagram 任务（带上新的登录）", "no 「重试 N 个」 in between"
    # closed without saving: nothing is retried
    more = finished(w, "d", S.NEED_LOGIN)

    class NoLogin(FakeLogin):
        def exec(self):
            return 0

    monkeypatch.setattr(ld, "LoginBrowser", NoLogin)
    assert w._login_retry("instagram") == -1 and more.status == S.NEED_LOGIN


# ====================================================================== platform pause / cooldown
def test_an_automatic_pause_has_a_notice_that_resumes_the_platform(win):
    w = win
    q = w.sched.add(TaskSpec(url=IG.format("q"), platform="instagram", kind="profile", out_dir=w.s.out_dir))
    w.sched.pause_platform("instagram", reason="soft_block")
    assert _spin(lambda: "把请求跳回了首页" in w.notices.current)
    assert w.notices.current == ("Instagram 把请求跳回了首页（通常是请求太频繁）。已暂停 Instagram，"
                                 "排队的 1 个任务不会开始")
    assert w.notices.action_labels == ["继续本平台"]
    assert w.notices.trigger_action(0)
    assert w.sched.paused_platforms() == {} and q.status == S.QUEUED
    # (the fixture's queue is paused: the task waits for 继续队列, and the notice says so)
    assert w.notices.current == "已继续 Instagram，1 个任务重新排队（队列处于暂停状态，点「继续队列」才会开始）"
    _spin(lambda: False, 0.3)
    assert "把请求跳回了首页" not in w.notices.sticky
    # a pause by the user has no such notice (the menu / filter chips show it)
    w.notices.clear()
    w.sched.pause_platform("douyin")
    _spin(lambda: False, 0.3)
    assert not any(getattr(e, "key", "") == "platform:douyin" for e in w.notices.history)


def test_a_cooldown_has_a_notice_until_it_ends(win):
    w = win
    w.sched.add(TaskSpec(url=IG.format("q"), platform="instagram", kind="profile", out_dir=w.s.out_dir))
    assert w.sched.cool_down("instagram", 600, "测试")
    assert _spin(lambda: w.notices.current.startswith("Instagram 暂时限流，冷却到"))
    # (the fixture's queue is paused: the task starts only after 继续队列)
    assert w.notices.current.endswith("；队列处于暂停状态：点「继续队列」后，排队的 1 个任务到时自动开始")
    with w.sched._lock:
        w.sched.cooldown_until["instagram"] = time.time() - 1
    w._on_platform_state("instagram")                 # (what the timer does at the cooldown's end)
    assert "冷却到" not in w.notices.sticky


def test_a_cooldown_notice_follows_the_queue_pause(win, monkeypatch):
    """With 暂停队列 on (a restored queue waits for 继续队列 too) the cooldown's notice never says that its queued tasks
    start by themselves when it ends; 继续队列 and 暂停队列 tell it again, and so does 「继续本平台」."""
    import sys

    monkeypatch.setattr(S, "worker_command", lambda: ([sys.executable, "-c", "pass"], None))   # (nothing real)
    w = win
    w.sched.add(TaskSpec(url=IG.format("q"), platform="instagram", kind="profile", out_dir=w.s.out_dir))
    assert w.sched.cool_down("instagram", 600, "测试")
    paused = "；队列处于暂停状态：点「继续队列」后，排队的 1 个任务到时自动开始"
    assert _spin(lambda: w.notices.sticky.endswith(paused)), w.notices.sticky
    w._set_paused(False)                              # (the cooldown still holds the task: nothing starts)
    assert w.notices.sticky.endswith("；排队的 1 个任务到时自动开始") and "暂停" not in w.notices.sticky
    assert sum(getattr(e, "key", "") == "cool:instagram" for e in w.notices.history) == 1, "one notice, told anew"
    w._set_paused(True)
    assert w.notices.sticky.endswith(paused)
    # 「继续本平台」 of an automatic pause while the cooldown runs and the queue waits
    w.sched.pause_platform("instagram", reason="soft_block")
    assert _spin(lambda: "已暂停 Instagram" in w.notices.sticky)
    assert w._resume_platform_now("instagram") == 1
    assert w.notices.sticky.startswith("已继续 Instagram，1 个任务重新排队；还在冷却到 ")
    assert w.notices.sticky.endswith("，队列处于暂停状态：点「继续队列」后到时自动开始")
    _spin(lambda: False, 0.3)                         # (the queued platform state does not replace it)
    assert w.notices.sticky.startswith("已继续 Instagram")
    w._set_paused(False)                              # 继续队列: now they do start by themselves when it ends
    assert w.notices.sticky.startswith("Instagram 暂时限流，冷却到 ")
    assert w.notices.sticky.endswith("；排队的 1 个任务到时自动开始")
    w._set_paused(True)
    assert all(t.status == S.QUEUED for t in w.sched.tasks.values())


def test_a_restored_automatic_pause_is_told_at_start(fresh_appdata, og_tmp):
    s = _settings(og_tmp, paused_platforms={"instagram": {"reason": "soft_block", "since": time.time() - 60}})
    w = mw.MainWindow(s)
    try:
        assert _spin(lambda: "已暂停 Instagram" in w.notices.current)
        assert w.notices.action_labels == ["继续本平台"]
    finally:
        _close(w)


# ====================================================================== 我使用的平台
def test_the_upgrade_hint_once(fresh_appdata, og_tmp):
    s = _settings(og_tmp, last_seen_version="")
    w = mw.MainWindow(s)
    try:
        finished(w, "a", S.DONE)                        # (an Instagram task: the lists show Instagram only)
        w.notices.clear()
        assert w._my_platforms_hint() is True
        assert w.notices.current.startswith("「我使用的平台」：设置、登录管理、Cookie 状态和平台状态里只显示 Instagram")
        from cozone.core.platforms import ADDED     # (v0.17: the platforms added since are hidden until used)

        assert f"其余 {8 + len(ADDED)} 个平台" in w.notices.current and w.notices.action_labels == ["去设置"]
        assert Settings.load().last_seen_version == __version__
        assert w._my_platforms_hint() is False, "once"
    finally:
        _close(w)


def test_used_and_always_shown_platforms(win, og_tmp, monkeypatch):
    from cozone.core.settings import login_cookie_file

    w = win
    if w.library is not None:                                         # downloaded files count too (the index)
        monkeypatch.setattr(w.library, "platforms", lambda: ["weibo"])
        assert "weibo" in w._used_platforms()
        monkeypatch.setattr(w.library, "platforms", lambda: [])
    finished(w, "a", S.DONE)                                          # instagram: a task
    w.subs.add("https://www.youtube.com/@SomeChannel")                # youtube: a subscription
    login_cookie_file("douyin").write_text("# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tFALSE\t0\tx\ty\n",
                                           "utf-8")                    # douyin: a login file (only stat'ed)
    visible, used, always = w._platform_scope()
    assert visible == ("instagram", "douyin", "youtube") and "instagram" in always
    assert w._probe_platforms() == ["douyin", "youtube"], "never Instagram"
    assert w._probe_platforms("all") == [p for p in PROBE_PLATFORMS if p != "instagram"]
    w.sched.cool_down("x", 600, "测试")                                # a cooling platform is never hidden
    assert "x" in w._platform_scope()[0]
    w.s.my_platforms = ["bilibili"]
    assert w._platform_scope()[0] == ("instagram", "x", "bilibili")
    assert w._probe_platforms() == ["bilibili", "x"], "ticked + always, in probe order, no Instagram"
    w.s.health_probe_scope = "off"
    assert w._probe_platforms() == []


def test_the_session_end_saves_without_asking(win):
    import json

    from cozone.core.settings import scheduler_state_file, tasks_file

    w = win
    finished(w, "a", S.DONE)
    w.sched.cool_down("instagram", 900, "测试")
    _spin(lambda: False, 0.3)
    tasks_file().unlink(missing_ok=True)
    scheduler_state_file().unlink(missing_ok=True)
    with w.sched._lock:                                       # (a pause whose signal has not arrived yet)
        w.sched._platform_pauses["douyin"] = {"reason": "user", "since": time.time()}
    w._session_end()
    assert tasks_file().exists() and any("instagram.com/a" in json.dumps(d) for d in json.loads(
        tasks_file().read_text("utf-8")))
    assert json.loads(scheduler_state_file().read_text("utf-8"))["cooldown_until"]["instagram"] > time.time()
    assert "douyin" in Settings.load().paused_platforms
    assert not w.sched.stopped, "nothing stops: the shutdown may still be cancelled"


def test_an_uncaught_error_is_one_notice(win):
    w = win
    trace = "Traceback (most recent call last):\n  File \"C:/Users/me/x.py\"\nTypeError: boom"
    w._internal_error("TypeError: boom", trace)
    assert w.notices.current == "程序内部出错了，刚才这一步可能没有完成（已记入日志：TypeError）"
    assert w.notices.action_labels == ["复制错误信息", "打开日志文件夹"]
    assert w.notices.trigger_action(0)
    assert "TypeError: boom" in QApplication.clipboard().text()


# ====================================================================== review additions
def test_login_and_retry_counts_the_tasks_when_the_window_closes(win, monkeypatch):
    """A task that ended needing a login while the login window was open is retried with the others, and no
    「已登录 · 重试 N 个」 notice comes up in between (the menu entry retries by itself)."""
    from cozone.gui import login_dialog as ld

    w = win
    first = finished(w, "a", S.NEED_LOGIN)
    assert _spin(lambda: w.notices.current.startswith("1 个 Instagram"))
    texts: list = []
    orig = w.notify
    monkeypatch.setattr(w, "notify", lambda text, *a, **k: (texts.append(text), orig(text, *a, **k))[1])
    late: list = []

    class FakeLogin:
        def __init__(self, platform, parent=None, settings=None, **_k):
            self.platform, self.parent_ = platform, parent

        def exec(self):
            late.append(finished(w, "late", S.FAILED, reason="login_expired"))    # (ends while the window is open)
            _spin(lambda: False, 0.3)
            ld.login_saved(self.parent_, self.platform)
            return 1

        def deleteLater(self):
            pass

    monkeypatch.setattr(ld, "LoginBrowser", FakeLogin)
    assert w._login_retry("instagram", [first]) == 2
    assert first.status == S.QUEUED and late[0].status == S.QUEUED, (first.status, late[0].status)
    assert not any("已登录 · 重试" in t for t in texts), texts
    assert w.notices.current == "已重试 2 个 Instagram 任务（带上新的登录）"


def test_the_upgrade_hint_names_only_platforms_the_lists_show(win, monkeypatch):
    """BT has no row in the platform lists: the hint neither names it nor counts it (「显示全部平台（N）」 agrees)."""
    w = win
    w.s.last_seen_version = ""
    monkeypatch.setattr(w, "_platform_scope", lambda choice=None: (("instagram", "bt"), frozenset(), frozenset()))
    w.notices.clear()
    assert w._my_platforms_hint() is True
    assert "只显示 Instagram（" in w.notices.current and "BT" not in w.notices.current
    from cozone.core.platforms import ADDED         # (v0.17: plus the platforms added since)

    assert f"其余 {8 + len(ADDED)} 个平台" in w.notices.current


def test_every_automatic_pause_pops_its_balloon(win, monkeypatch):
    """With the window hidden: a second automatic pause the same day is a new problem - its balloon pops again."""
    w = win
    balloons: list = []
    monkeypatch.setattr(w, "_tray_message", lambda title, text, force=False: balloons.append(text))
    w.sched.pause_platform("instagram", reason="soft_block")
    assert _spin(lambda: len(balloons) == 1, 3), balloons
    w.sched.resume_platform("instagram")
    _spin(lambda: False, 0.3)
    time.sleep(0.02)
    w.sched.pause_platform("instagram", reason="soft_block")
    assert _spin(lambda: len(balloons) == 2, 3), balloons
    assert all("已暂停 Instagram" in b for b in balloons)


# ====================================================================== second review additions
def test_a_cooldown_notice_goes_by_itself_when_it_ends(win):
    """Nobody calls back at the cooldown's end: the window's own timer takes the notice away."""
    w = win
    assert w.sched.cool_down("instagram", 1.0, "测试")
    assert _spin(lambda: "冷却到" in w.notices.current, 3)
    assert _spin(lambda: "冷却到" not in w.notices.sticky and "冷却到" not in w.notices.current, 5), \
        "the cooldown notice stays after the cooldown ended"


def test_a_login_chosen_in_settings_counts_as_used(win, og_tmp):
    """A browser login or a cookies.txt with data picked in 设置 makes a platform 「used」; a missing file does not."""
    w = win
    w.s.cookies["weibo"] = {"mode": "browser", "browser": "firefox", "file": ""}
    assert "weibo" in w._used_platforms()
    w.s.cookies["weibo"] = {"mode": "file", "browser": "firefox", "file": str(og_tmp / "missing.txt")}
    assert "weibo" not in w._used_platforms()
    f = og_tmp / "weibo.txt"
    f.write_text("# Netscape HTTP Cookie File\n.weibo.com\tTRUE\t/\tFALSE\t0\tSUB\tx\n", "utf-8")
    w.s.cookies["weibo"] = {"mode": "file", "browser": "firefox", "file": str(f)}
    assert "weibo" in w._used_platforms()


def test_the_session_end_also_saves_the_bulk_checkpoint(win, monkeypatch):
    w = win
    calls: list = []
    monkeypatch.setattr(w, "_checkpoint_bulk", lambda: calls.append("bulk"))
    w._session_end()
    assert calls == ["bulk"]


def test_a_saved_login_ends_the_hold(win):
    """A login saved for a platform held for a verification lifts the hold (the waiting tasks go on)."""
    from cozone.core import login_guard

    w = win
    login_guard.hold("instagram", "测试", IG.format("v"))
    try:
        assert "instagram" in w.sched.held_platforms()
        w._login_saved("instagram")
        assert "instagram" not in w.sched.held_platforms()
    finally:
        login_guard.release("instagram")


# ====================================================================== integration (safety track)
def test_a_lifted_hold_offers_to_retry_instead_of_login_manager(win):
    """需要验证 after the hold was lifted (处理验证 of another task, a new login): 登录管理 has nothing left to do
    there - the first entry is 「验证已完成，重试」, which queues the selected verification tasks again."""
    w = win
    verify = finished(w, "v", S.NEED_VERIFY, reason="challenge")
    other = finished(w, "o", S.FAILED, kind="transient")
    assert "instagram" not in w.sched.held_platforms()
    acts = w._login_actions([verify, other])
    assert [a.text() for a in acts] == ["验证已完成，重试"] and "已经处理过了" in acts[0].toolTip()
    acts[0].trigger()
    assert verify.status == S.QUEUED and other.status == S.FAILED, "only the verification task"
    assert w.notices.current == "已重试 1 个 Instagram 任务（验证已完成）"


def test_the_soft_block_cooldown_is_worded_from_the_scheduler_record(win):
    """The soft block's cooldown is told mid-run, before its task ended: the notice reads the scheduler's record
    (where, which ladder step) and counts only the queued tasks, not the running one."""
    w = win
    running = TaskState(spec=TaskSpec(url=IG.format("r"), platform="instagram", kind="profile", out_dir=w.s.out_dir))
    running.status = S.RUNNING
    w.sched.restore(running)
    w.sched.add(TaskSpec(url=IG.format("q"), platform="instagram", kind="profile", out_dir=w.s.out_dir))
    assert w.sched._soft_block(running, "Reels") == 1
    until = w.sched.cooldown_until["instagram"]
    from cozone.core.task_display import clock_text

    want = (f"Instagram 把请求跳回了首页（读取 Reels 时；通常是请求太频繁），冷却到 {clock_text(until)}"
            "；队列处于暂停状态：点「继续队列」后，排队的 1 个任务到时自动开始")       # (the fixture's queue is paused)
    assert _spin(lambda: w.notices.current == want), w.notices.current
    # a plain rate limit later in the day is no soft block: 「暂时限流」
    with w.sched._lock:
        w.sched.cooldown_until.pop("instagram")
    assert w.sched.cool_down("instagram", 120, "测试")
    assert _spin(lambda: w.notices.current.startswith("Instagram 暂时限流，冷却到")), w.notices.current


def test_continue_while_the_cooldown_still_runs_says_so_until_it_ends(win):
    w = win
    q = w.sched.add(TaskSpec(url=IG.format("q"), platform="instagram", kind="profile", out_dir=w.s.out_dir))
    w.sched.pause_platform("instagram", reason="soft_block")
    assert w.sched.cool_down("instagram", 3600, "测试")
    assert _spin(lambda: "已暂停 Instagram" in w.notices.current)
    assert w._resume_platform_now("instagram") == 1 and q.status == S.QUEUED
    from cozone.core.task_display import clock_text

    until = w.sched.cooldown_until["instagram"]
    # (the fixture's queue is paused: test_a_cooldown_notice_follows_the_queue_pause has both wordings)
    want = (f"已继续 Instagram，1 个任务重新排队；还在冷却到 {clock_text(until)}，队列处于暂停状态："
            "点「继续队列」后到时自动开始")
    assert w.notices.current == want
    _spin(lambda: False, 0.3)
    assert w.notices.sticky == want, "the queued platform signal does not replace it"
    with w.sched._lock:
        w.sched.cooldown_until["instagram"] = time.time() - 1
    w._on_platform_state("instagram")                 # (the recheck timer at the cooldown's end)
    assert "还在冷却" not in w.notices.sticky


def test_a_saved_login_also_ends_the_bulk_breaker_holds(win, monkeypatch):
    w = win
    told: list = []
    monkeypatch.setattr(w, "_bulk_login_saved", lambda p: told.append(p))
    w._login_saved("instagram")
    assert told == ["instagram"]
    w._login_saved("youtube")                         # (no login platform: nothing)
    assert told == ["instagram"]


def test_the_automatic_pause_counts_no_bulk_rows(win, monkeypatch):
    """The bulk queue's resident rows go back to 批量管理 when the platform pauses: the notice counts the list's own."""
    w = win
    mine = w.sched.add(TaskSpec(url=IG.format("q1"), platform="instagram", kind="profile", out_dir=w.s.out_dir))
    bulk = w.sched.add(TaskSpec(url=IG.format("q2"), platform="instagram", kind="profile", out_dir=w.s.out_dir))
    monkeypatch.setattr(w, "_bulk_owns", lambda tid: tid == bulk.id)
    w.sched.pause_platform("instagram", reason="soft_block")
    assert _spin(lambda: "已暂停 Instagram" in w.notices.current)
    assert w.notices.current.endswith("排队的 1 个任务不会开始") and mine.status == S.PAUSED
    assert w._platform_waiting("instagram", queued_only=True) == 0


def test_the_cooldown_notice_counts_no_bulk_rows(win, monkeypatch):
    """A cooldown sends the bulk queue's waiting rows back to 批量管理 (bulk_dispatch.BLOCKING: they leave the list):
    its notice counts the list's own queued tasks only, as the pause notice does."""
    w = win
    w.sched.add(TaskSpec(url=IG.format("q1"), platform="instagram", kind="profile", out_dir=w.s.out_dir))
    bulk = w.sched.add(TaskSpec(url=IG.format("q2"), platform="instagram", kind="profile", out_dir=w.s.out_dir))
    monkeypatch.setattr(w, "_bulk_owns", lambda tid: tid == bulk.id)
    assert w.sched.cool_down("instagram", 600, "测试")
    assert _spin(lambda: "冷却到" in w.notices.sticky)
    assert w.notices.sticky.endswith("点「继续队列」后，排队的 1 个任务到时自动开始"), w.notices.sticky


def test_a_cooldown_notice_never_keeps_a_later_notice_off_the_bar(win):
    """A cooldown ends by itself: its notice is a routine one (key cool:<p>), so a later persistent notice (the bulk
    queue's 「继续批量下载」 after a restart) takes the bar; only the automatic pause (platform:<p>) is important."""
    from cozone.core.notify_policy import important_key

    w = win
    assert w.sched.cool_down("instagram", 600, "测试")
    assert _spin(lambda: "冷却到" in w.notices.sticky)
    assert [e.key for e in w.notices.history if "冷却到" in e[2]] == ["cool:instagram"]
    w.notify("上次没下完的批量任务已暂停：还有 9 条待处理。", key="bulk:held")
    assert w.notices.sticky == "上次没下完的批量任务已暂停：还有 9 条待处理。"
    assert not important_key("cool:instagram") and important_key("platform:instagram")


def test_a_pause_ended_from_the_chip_menu_while_cooling_leaves_the_cooldown_notice_only(win):
    """The automatic pause ended from the platform chip's menu (not from its notice) while the cooldown still runs:
    the pause notice goes for good - else it came back after the cooldown's routine notice, offering a 「继续本平台」
    for a platform that is no longer paused."""
    w = win
    w.sched.add(TaskSpec(url=IG.format("q"), platform="instagram", kind="profile", out_dir=w.s.out_dir))
    w.sched.pause_platform("instagram", reason="soft_block")
    assert w.sched.cool_down("instagram", 3600, "测试")
    assert _spin(lambda: "已暂停 Instagram" in w.notices.sticky)
    assert w._resume_platform("instagram") == 1                  # (the chip menu's 继续本平台)
    assert _spin(lambda: w.notices.sticky.startswith("Instagram 暂时限流，冷却到")), w.notices.sticky
    assert "platform:instagram" not in (w.notices._sticky_key, *w.notices.held_keys)


def test_only_bt_in_use_lists_every_platform(win):
    """Only a BT task in the list: no platform list has a BT row - as with nothing in use, every row shows (never an
    empty 登录管理), and 设置 says so instead of an empty 「现在是：」."""
    from cozone.core import platforms as PF
    from cozone.core.settings import LOGIN_PLATFORMS
    from cozone.gui import login_dialog as ld
    from cozone.gui.settings_dialog import MY_AUTO_NONE, SettingsDialog

    w = win
    bt = TaskState(spec=TaskSpec(url="magnet:?xt=urn:btih:" + "e" * 40, platform="bt", kind="single",
                                 out_dir=w.s.out_dir))
    bt.status = S.PAUSED
    w.sched.restore(bt)
    visible, used, always = w._platform_scope()
    assert "bt" in used and "bt" in always and not any(PF.info(p).web for p in used | always)
    assert visible == tuple(p.key for p in PF.REGISTRY)
    lm = ld.LoginManager(w, w.s)
    try:
        assert [r for r in range(len(LOGIN_PLATFORMS)) if lm.table.isRowHidden(r)] == []
        assert not lm.show_all_btn.isVisibleTo(lm)
    finally:
        lm.deleteLater()
    sd = SettingsDialog(w.s, w)
    try:
        assert sd.my_now.text() == MY_AUTO_NONE
    finally:
        sd.deleteLater()
    w.s.my_platforms = ["douyin"]                                 # (手动: the ticked ones and BT, as before)
    assert w._platform_scope()[0] == ("douyin", "bt")
