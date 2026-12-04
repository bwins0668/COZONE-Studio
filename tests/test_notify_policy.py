"""v0.12 G4: tray balloons only for news (core/notify_policy.py, gui/mw_subscriptions.py, gui/mw_tray.py,
gui/notice_bar.py), offline.

* ``NotifyPolicy``: a balloon per (key, day), at once for a new / changed problem, kept across restarts;
  ``problem_due`` for one subscription's problems
* an offscreen MainWindow with a fake clock runs automatic batches through ``update_subscriptions(auto=True)``
  (``_tray_message`` stubbed), ported from a v0.12 planning probe:
  - 3 subscriptions without news, 6 batches: no balloon (v0.11: 6 「新增 0 个文件」), one merged history line a day
  - a file that keeps failing + an expired login, 6 batches over two days: one balloon per problem per day
    (v0.11: 13)
  - a new failure / new works pop at once; 通知 off pops nothing (history still gets it); a restart repeats nothing
  - the critique's two cases: overlapping batches each report their own works and failures; the tray's
    「立即更新全部订阅」 with nothing new ends with exactly one balloon
* the notice history: merged duplicates (×N), dates on older entries, important notices kept
* this machine's problem (kind local) is no subscription failure; per-subscription intervals; the daily
  engine update check and prune_logs
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import notify_policy as NP
from cozone.core import scheduler as S
from cozone.core import task_state
from cozone.core.scheduler import DONE, FAILED, NEED_LOGIN
from cozone.core.settings import Settings
from cozone.core.subscriptions import SubscriptionStore, sub_backoff_active
from cozone.gui import main_window as mw
from cozone.gui import mw_subscriptions as MS
from cozone.gui import mw_tray
from cozone.gui.main_window import MainWindow
from cozone.gui.notice_bar import HISTORY, NoticeBar
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

IG = "https://www.instagram.com/nasa/"
TT = "https://www.tiktok.com/@scout2015"
TH = "https://www.threads.com/@zuck"
X = "https://x.com/nasa"
BASE = time.mktime((2026, 11, 3, 8, 0, 0, 0, 0, -1))          # a local 08:00
HOUR = 3600.0


class Clock:
    def __init__(self, t: float = BASE):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t


# ====================================================================== core: NotifyPolicy
def test_policy_pops_once_per_key_and_day_and_at_once_when_changed(og_tmp):
    clock = Clock()
    f = og_tmp / "notify_state.json"
    pol = NP.NotifyPolicy.load(f, clock)
    assert pol.should_pop("login:douyin") and not pol.should_pop("login:douyin"), "once"
    assert pol.should_pop("login:bilibili"), "another key is another problem"
    clock.t += 10 * HOUR                                     # 18:00, same day
    assert not pol.due("login:douyin")
    assert pol.should_pop("expiry:douyin", "soon:1") and not pol.should_pop("expiry:douyin", "soon:1")
    assert pol.should_pop("expiry:douyin", "expired:1"), "a changed problem pops at once"
    clock.t += 7 * HOUR                                      # 01:00 the next day
    assert pol.due("login:douyin") and pol.should_pop("login:douyin") and not pol.due("login:douyin")
    pol.forget("login:douyin")
    assert pol.should_pop("login:douyin"), "solved: the next occurrence is new"
    # a restart keeps everything: told today stays quiet, yesterday's expiry is due again today
    again = NP.NotifyPolicy.load(f, clock)
    assert not again.due("login:douyin") and not again.due("login:bilibili", now=BASE + HOUR)
    assert again.due("expiry:douyin", "expired:1") and again.due("expiry:douyin", "soon:1")
    assert not again.due("expiry:douyin", "expired:1", now=BASE + 11 * HOUR), "(as seen on the day it was told)"
    # the per-day counter (quiet batches)
    assert [again.bump("auto:quiet") for _ in range(3)] == [1, 2, 3]
    clock.t += 24 * HOUR
    assert NP.NotifyPolicy.load(f, clock).bump("auto:quiet") == 1, "a new day starts again"
    # entries untouched for KEEP_DAYS are dropped on save; a junk file starts empty
    clock.t += (NP.KEEP_DAYS + 1) * 86400
    pol2 = NP.NotifyPolicy.load(f, clock)
    pol2.mark("x:new")
    assert set(json.loads(f.read_text("utf-8"))) == {"x:new"}
    f.write_text("{broken", "utf-8")
    assert NP.NotifyPolicy.load(f, clock).state == {}
    f.write_text(json.dumps({"k": {"day": 5, "at": "Infinity", "n": float("nan")}, "bad": 3}), "utf-8")
    p3 = NP.NotifyPolicy.load(f, clock)
    assert set(p3.state) == {"k"} and p3.state["k"]["at"] == 0.0 and p3.due("k")


def test_problem_due_and_important_keys():
    t = BASE
    assert NP.problem_due("", 0.0, "other", t), "new"
    assert not NP.problem_due("other", t, "other", t + 5 * HOUR), "same problem, same day"
    assert NP.problem_due("other", t, "rate_limited", t + 1), "changed"
    assert NP.problem_due("other", t, "other", t + 18 * HOUR), "next day"
    assert not NP.problem_due("other", t, "", t)
    for key, important in (("local:disk", True), ("verify:douyin", True), ("update:engines", True),
                           ("platform:instagram", True), ("bulk:held", True), ("bulk:breaker:x", True),
                           ("bulk:error", False), ("login:douyin", False), ("auto:quiet", False), ("", False)):
        assert NP.important_key(key) is important and mw_tray.important_key(key) is important
    assert mw_tray.IMPORTANT_KEY_PREFIXES == NP.IMPORTANT_KEY_PREFIXES == (
        "local:", "verify:", "update:", "platform:", "bulk:held", "bulk:breaker:", "run:")


# ====================================================================== GUI
@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _window(og_tmp, clock: Clock) -> MainWindow:
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    s.health_probe = False
    s.tray_notify = True
    w = MainWindow(s)
    w._set_paused(True)                      # never actually download
    w._clock = clock
    w.notices.clock = clock
    balloons: list = []

    def balloon(title, text, force=False):    # like _tray_message: a new balloon forgets the old route
        w._tray_route = None
        balloons.append((title, text))

    w._tray_message = balloon
    w.balloons = balloons
    return w


def _close(w: MainWindow) -> None:
    w._health_timer.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


@pytest.fixture()
def clock():
    return Clock()


@pytest.fixture()
def win(app, fresh_appdata, og_tmp, clock):
    w = _window(og_tmp, clock)
    yield w
    _close(w)


def _finish(w, st, status, clock, ok=0, fail=0, kind=""):
    st.status, st.ok, st.fail, st.error_kind, st.ended = status, ok, fail, kind, clock.t
    st.message = "需要登录" if status == NEED_LOGIN else (kind or "")
    w.bridge.changed.emit(st)
    QApplication.processEvents()


def _queue(w, subs, **kw) -> dict:
    """One automatic batch; its tasks by url (only the ones this batch added)."""
    before = set(w.sched.tasks)
    w.update_subscriptions(subs, auto=True, **kw)
    return {t.spec.url: t for i, t in w.sched.tasks.items() if i not in before}


def _jpg(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xd8\xff\xe0jpg")
    return str(path)


def _run_batches(w, clock, outcome, n: int = 6, step: float = 6 * HOUR + 60) -> list[list]:
    """``n`` automatic batches of every subscription, ``step`` apart; ``outcome(url) -> (status, ok, fail, kind)``.
    Returns the balloons of each batch."""
    per_batch = []
    for _ in range(n):
        before = len(w.balloons)
        tasks = _queue(w, list(w.subs.items))
        assert tasks, "every subscription is queued again"
        for url, t in tasks.items():
            status, ok, fail, kind = outcome(url)
            _finish(w, t, status, clock, ok=ok, fail=fail, kind=kind)
        per_batch.append(w.balloons[before:])
        for t in tasks.values():
            w.sched.remove(t.id)
        clock.t += step
    return per_batch


def test_batches_without_news_pop_no_balloon(win, clock):
    w = win
    for u in (IG, TT, TH):
        w.subs.add(u)
    per_batch = _run_batches(w, clock, lambda url: (DONE, 0, 0, ""))
    assert per_batch == [[]] * 6, "v0.11: one 「新增 0 个文件」 balloon per batch"
    lines = w.notices.history_lines()                         # newest first
    quiet = [x for x in lines if "均无新内容" in x]
    assert len(quiet) == 2, lines                             # batches 1-3 on the 1st day, 4-6 on the 2nd
    assert quiet[0].endswith("当天自动更新 3 批，均无新内容") and "×" not in quiet[0]
    assert quiet[1].startswith("11-03 ") and quiet[1].endswith("当天自动更新 3 批，均无新内容"), "older day: dated"
    assert w.notices.count_of(MS.QUEUED_KEY) == 6, "「已加入 N 个任务」 is one merged entry"
    assert len(w.notices.history) <= 4, w.notices.texts()
    assert w.notices.current == "当天自动更新 3 批，均无新内容"


def test_unsolved_problems_are_reminded_once_a_day(win, clock):
    """probe_balloons 'noisy': a file that keeps failing (部分失败) and an expired login, 6 batches over two days."""
    w = win
    for u in (IG, TT, TH):
        w.subs.add(u)

    def outcome(url):
        if "tiktok" in url:
            return DONE, 0, 1, ""                             # a file that keeps failing (部分失败, no news)
        if "threads" in url:
            return NEED_LOGIN, 0, 0, "need_login"
        return DONE, 0, 0, ""

    per_batch = _run_batches(w, clock, outcome)
    titles = [[t for t, _ in b] for b in per_batch]
    assert sorted(titles[0]) == sorted(["订阅", MS.AUTO_FAIL_TITLE]), titles
    assert titles[1] == [] and titles[2] == [], "the same problems again on the same day: no balloon"
    assert sorted(titles[3]) == sorted(["订阅", MS.AUTO_FAIL_TITLE]), "the next day: one reminder each"
    assert titles[4] == [] and titles[5] == []
    assert sum(len(b) for b in per_batch) == 4, "v0.11: 13 balloons"
    # the history keeps every batch, merged: the same failures are one entry
    fails = [h for h in w.notices.history if "2 个订阅失败" in h[2]]
    assert len(fails) == 1 and w.notices.count_of(fails[0].key) == 6, w.notices.texts()
    assert any("已连续 3 次失败" in h[2] for h in w.notices.history), "the streak notice is still written"
    th = w.subs.find(TH)
    assert th.fail_streak == 6 and w.subs.find(TT).alert_kind == "other"


def test_new_problems_and_new_works_pop_at_once_and_notify_off_never(win, clock, og_tmp):
    w = win
    for u in (IG, TT, TH):
        w.subs.add(u)
    t = _queue(w, list(w.subs.items))
    _finish(w, t[IG], FAILED, clock, kind="rate_limited")
    _finish(w, t[TT], DONE, clock)
    _finish(w, t[TH], DONE, clock)
    assert [b[0] for b in w.balloons] == [MS.AUTO_FAIL_TITLE]
    for x in t.values():
        w.sched.remove(x.id)
    clock.t += HOUR
    # same day: IG still failing (no balloon), but TT fails anew -> at once
    t = _queue(w, list(w.subs.items))
    _finish(w, t[IG], FAILED, clock, kind="rate_limited")
    _finish(w, t[TT], FAILED, clock, kind="transient")
    _finish(w, t[TH], DONE, clock)
    assert [b[0] for b in w.balloons] == [MS.AUTO_FAIL_TITLE] * 2
    assert "3 个订阅中 2 个失败（限流 1、其它 1）" in w.balloons[-1][1]
    for x in t.values():
        w.sched.remove(x.id)
    clock.t += HOUR
    # IG's problem changes kind -> at once; TH brings new works -> the balloon says so
    t = _queue(w, list(w.subs.items))
    w._on_file_saved(t[TH], "ok", _jpg(Path(w.s.out_dir) / "threads" / "zuck" / "20260101_P1_1.jpg"))
    _finish(w, t[TH], DONE, clock, ok=1)
    _finish(w, t[IG], FAILED, clock, kind="permanent")
    _finish(w, t[TT], FAILED, clock, kind="transient")
    assert len(w.balloons) == 3 and w.balloons[-1][0] == MS.AUTO_FAIL_TITLE and "1 条新作品" in w.balloons[-1][1]
    assert any("已连续 3 次失败" in x for x in w.notices.texts()), "IG's 3rd failure: a notice, no extra balloon"
    for x in t.values():
        w.sched.remove(x.id)
    clock.t += 2 * HOUR                                     # (IG backs off for 80 min after 3 failures)
    # 通知 off: neither its new works nor its new failure pop anything; the history still has the notice
    w.subs.set_notify([w.subs.find(TH).key, w.subs.find(IG).key, w.subs.find(TT).key], False)
    t = _queue(w, list(w.subs.items))
    w._on_file_saved(t[TH], "ok", _jpg(Path(w.s.out_dir) / "threads" / "zuck" / "20260102_P2_1.jpg"))
    _finish(w, t[TH], DONE, clock, ok=1)
    _finish(w, t[IG], FAILED, clock, kind="need_verify")
    _finish(w, t[TT], NEED_LOGIN, clock, kind="need_login")
    assert len(w.balloons) == 3, w.balloons[3:]
    assert "1 条新作品" in w.notices.texts()[-1] and "2 个订阅失败" in w.notices.texts()[-1]
    assert any("TikTok 需要登录" in x for x in w.notices.texts()), "the login alert is in the history"


def test_a_solved_problem_that_comes_back_pops_at_once(win, clock):
    """(review) Same subscription, same failure kind, the same day - but a clean run in between solved it: new again."""
    w = win
    sub, _ = w.subs.add(IG)
    for status, kind, balloons in ((FAILED, "rate_limited", 1), (FAILED, "rate_limited", 1), (DONE, "", 1),
                                   (FAILED, "rate_limited", 2)):
        t = _queue(w, [sub])[IG]
        _finish(w, t, status, clock, kind=kind)
        w.sched.remove(t.id)
        assert len(w.balloons) == balloons, (status, kind, w.balloons)
        clock.t += 2 * HOUR + 60                            # (past the back-off, still the same day)
    assert NP.day_of(clock.t - 60) == NP.day_of(BASE)


def test_a_login_alert_is_not_used_up_by_a_subscription_with_notify_off(win, clock):
    """(review) The first 需要登录 of a batch comes from a subscription with 通知 off: it is only in the history, and
    the next one of a subscription with 通知 on still pops at once (the batch's own notice then pops nothing more)."""
    w = win
    quiet, _ = w.subs.add("https://www.threads.com/@quiet")
    loud, _ = w.subs.add(TH)
    w.subs.set_notify([quiet.key], False)
    t = _queue(w, [quiet, loud])
    _finish(w, t[quiet.url], NEED_LOGIN, clock, kind="need_login")
    assert w.balloons == [] and w.notices.count_of("login:threads") == 1
    _finish(w, t[TH], NEED_LOGIN, clock, kind="need_login")
    assert [b[0] for b in w.balloons] == ["订阅"] and "Threads 需要登录" in w.balloons[0][1]
    assert w.notices.count_of("login:threads") == 2 and "2 个订阅失败（需要登录 2）" in w.notices.texts()[-1]


def test_a_restart_repeats_no_reminder(app, fresh_appdata, og_tmp, clock):
    w = _window(og_tmp, clock)
    try:
        for u in (IG, TT, TH):
            w.subs.add(u)
        t = _queue(w, list(w.subs.items))
        _finish(w, t[TH], NEED_LOGIN, clock, kind="need_login")
        _finish(w, t[TT], DONE, clock, fail=1)
        _finish(w, t[IG], DONE, clock)
        assert len(w.balloons) == 2
        w._shutdown()
    finally:
        _close(w)
    clock.t += 3 * HOUR
    w2 = _window(og_tmp, clock)                                # the same %APPDATA%: a restart
    try:
        assert {s.url for s in w2.subs.items} == {IG, TT, TH}
        t = _queue(w2, list(w2.subs.items))
        _finish(w2, t[TH], NEED_LOGIN, clock, kind="need_login")
        _finish(w2, t[TT], DONE, clock, fail=1)
        _finish(w2, t[IG], DONE, clock)
        assert w2.balloons == [], w2.balloons
        clock.t += 24 * HOUR                                   # the next day they are reminded again
        for x in t.values():
            w2.sched.remove(x.id)
        t = _queue(w2, list(w2.subs.items))
        _finish(w2, t[TH], NEED_LOGIN, clock, kind="need_login")
        _finish(w2, t[TT], DONE, clock, fail=1)
        _finish(w2, t[IG], DONE, clock)
        assert sorted(b[0] for b in w2.balloons) == sorted(["订阅", MS.AUTO_FAIL_TITLE])
    finally:
        _close(w2)


# ====================================================================== the critique's two cases
@pytest.mark.parametrize("first_ends_first", [False, True])
def test_overlapping_batches_each_report_their_own(win, clock, first_ends_first):
    """A batch still running when the next subscription is due: both batches report their new works and failures
    (v0.11 replaced the earlier batch and cleared its new-work count: no notice for it at all)."""
    w = win
    a_sub, _ = w.subs.add(IG)
    b_sub, _ = w.subs.add(TT)
    a = _queue(w, [a_sub])[IG]
    clock.t += 180
    b = _queue(w, [b_sub])[TT]
    assert w._auto_batch == {a.id, b.id} and len(w._batches) == 2
    for k in ("A1", "A2"):
        w._on_file_saved(a, "ok", _jpg(Path(w.s.out_dir) / "instagram" / "nasa" / f"20260101_{k}_1.jpg"))
    w.balloons.clear()

    def end_a():
        _finish(w, a, DONE, clock, ok=2)

    def end_b():
        _finish(w, b, FAILED, clock, kind="rate_limited")

    news = MS.AUTO_DONE_NEW.format(subs=1, files=2, works=2)
    fail = MS.AUTO_DONE.format(subs=1, files=0) + "；1 个订阅失败（限流 1）"
    first, second = (end_a, end_b) if first_ends_first else (end_b, end_a)
    first()
    # (review) the batch that ended is told now, while the other one still runs - not once both are done
    assert w.notices.texts()[-1] == (news if first_ends_first else fail) and len(w.balloons) == 1
    assert len(w._batches) == 1 and w._auto_batch == ({b.id} if first_ends_first else {a.id})
    second()
    texts = w.notices.texts()
    assert news in texts and fail in texts, texts
    assert sorted(t for t, _ in w.balloons) == sorted([MS.AUTO_NEW_TITLE, MS.AUTO_FAIL_TITLE]), w.balloons
    assert w._auto_batch == set() and w._batches == [] and w._new_works == {}


def test_tray_update_all_ends_with_exactly_one_balloon(win, clock):
    w = win
    for u in (IG, TT, TH):
        w.subs.add(u)
    w.subs.set_paused([w.subs.find(TH).key], True)
    w.balloons.clear()
    w._update_all_from_tray()
    tasks = {t.spec.url: t for t in w.sched.tasks.values()}
    assert set(tasks) == {IG, TT}, "a paused subscription stays out of the tray's update"
    for t in tasks.values():
        _finish(w, t, DONE, clock)
    assert w.balloons == [(MS.TRAY_DONE_TITLE, MS.TRAY_QUIET_BALLOON.format(subs=2))]
    assert w.notices.current == MS.TRAY_QUIET.format(subs=2)
    # an old problem that was reminded today already: the tray's batch still ends with exactly one balloon
    for t in tasks.values():
        w.sched.remove(t.id)
    t = _queue(w, [w.subs.find(IG)])                       # (an automatic batch first: reminds IG's problem)
    _finish(w, t[IG], FAILED, clock, kind="rate_limited")
    assert len(w.balloons) == 2
    w.sched.remove(t[IG].id)
    w._update_all_from_tray()
    tasks = {t.spec.url: t for t in w.sched.tasks.values()}
    _finish(w, tasks[IG], FAILED, clock, kind="rate_limited")
    _finish(w, tasks[TT], DONE, clock)
    assert len(w.balloons) == 3 and w.balloons[-1][0] == MS.AUTO_FAIL_TITLE
    # every subscription paused: the tray says so (and nothing is queued)
    for t in tasks.values():
        w.sched.remove(t.id)
    w.subs.set_paused([s.key for s in w.subs.items], True)
    w._update_all_from_tray()
    assert w.balloons[-1] == ("订阅更新", mw_tray.TRAY_PAUSED_ALL) and not w.sched.tasks


def test_the_tray_balloon_counts_the_subscriptions_it_checked(win, clock):
    """(review) The tray's update while an automatic batch still runs one of the subscriptions (skipped as already
    queued): its one balloon counts what it checked itself; the automatic batch stays quiet."""
    w = win
    a, _ = w.subs.add(IG)
    w.subs.add(TT)
    auto = _queue(w, [a])[IG]
    w.balloons.clear()
    w._update_all_from_tray()
    tray = next(t for t in w.sched.tasks.values() if t.spec.url == TT)
    _finish(w, tray, DONE, clock)
    assert w.balloons == [(MS.TRAY_DONE_TITLE, MS.TRAY_QUIET_BALLOON.format(subs=1))]
    _finish(w, auto, DONE, clock)
    assert len(w.balloons) == 1 and w.notices.current == MS.AUTO_QUIET.format(n=1)


def test_the_timer_and_the_tray_skip_paused_but_manual_update_works(win, clock):
    w = win
    for u in (IG, TT):
        w.subs.add(u)
    w.subs.set_paused([w.subs.find(TT).key], True)
    w.s.sub_auto_hours = 6
    w.s.sub_last_auto_run = 0.0
    assert w._auto_update_tick(clock.t)
    assert {t.spec.url for t in w.sched.tasks.values()} == {IG}
    assert w.update_subscriptions([w.subs.find(TT)]) == (1, 0), "a manual 更新 still works"
    assert {t.spec.url for t in w.sched.tasks.values()} == {IG, TT}
    # 「全部更新」 of the 订阅 window leaves paused ones out too
    for t in list(w.sched.tasks.values()):
        w.sched.remove(t.id)
    dlg = w._open_subscriptions()
    dlg.btn_update_all.click()
    assert {t.spec.url for t in w.sched.tasks.values()} == {IG}
    assert "1 个已暂停的订阅没有更新" in dlg.status.text()
    dlg.close()
    QApplication.processEvents()
    w.s.sub_auto_hours = 0


# ====================================================================== the notice history
def test_history_merges_duplicates_dates_old_entries_and_keeps_important_ones(app, clock):
    bar = NoticeBar()
    bar.clock = clock
    bar.push("下载内核有新版本（gallery-dl 1.30.1）", level="warn", key="update:engines")
    clock.t += HOUR
    bar.push("需要人工验证：小红书 要求人工验证", level="warn", key="verify:xiaohongshu")
    bar.push("磁盘空间不足：剩余 1.2 GB", title="本机问题", level="warn", key="local:disk")
    clock.t += 24 * HOUR                                     # the next day
    bar.push("磁盘空间不足：剩余 0.8 GB", title="本机问题", level="warn", key="local:disk")
    assert bar.count_of("local:disk") == 2 and len(bar.history) == 3
    lines = bar.history_lines()
    assert lines[0] == time.strftime("%H:%M", time.localtime(clock.t)) + "  本机问题：磁盘空间不足：剩余 0.8 GB ×2"
    assert lines[1].startswith("11-03 09:00  需要人工验证") and lines[2].startswith("11-03 08:00  下载内核有新版本")
    for i in range(HISTORY + 5):                             # a flood of routine notices
        clock.t += 60
        bar.push(f"订阅更新：已加入 {i} 个任务", timeout_ms=8000)
    texts = bar.texts()
    assert len(bar.history) == HISTORY
    assert "需要人工验证：小红书 要求人工验证" in texts and "本机问题：磁盘空间不足：剩余 0.8 GB" in texts
    assert "下载内核有新版本（gallery-dl 1.30.1）" in texts
    assert texts[-1] == f"订阅更新：已加入 {HISTORY + 4} 个任务"
    # the bar itself: a routine persistent notice covers an important one only for a while
    bar.clear()
    bar.push("磁盘空间不足：剩余 0.7 GB", title="本机问题", level="warn", key="local:disk")
    bar.push("今天自动更新 2 批，均无新内容", key="auto:quiet:2026-11-04", counted=False)
    assert bar.current == "今天自动更新 2 批，均无新内容" and bar.sticky == "本机问题：磁盘空间不足：剩余 0.7 GB"
    bar._expire()
    assert bar.current == "本机问题：磁盘空间不足：剩余 0.7 GB"
    # the same key again (resolved, shown for a while): the old warning does not come back after it - the unsolved
    # important ones it replaced do, one per ✕ (final review lifecycle-4: they used to be gone for good)
    bar.push("磁盘空间已恢复，继续下载", title="本机问题", key="local:disk", timeout_ms=5000)
    assert bar.sticky == "需要人工验证：小红书 要求人工验证" and bar.count_of("local:disk") == 4
    bar._expire()
    assert bar.current == "需要人工验证：小红书 要求人工验证"
    bar.clear()
    assert bar.current == "下载内核有新版本（gallery-dl 1.30.1）"
    bar.clear()
    assert bar.current == "" and bar.isHidden() and bar.held_keys == []
    bar.deleteLater()


def test_window_notices_keep_important_keys_and_dedupe_balloons(win, clock):
    w = win
    w.sched.on_notice(S.VERIFY_NOTICE_TITLE, "小红书 要求人工验证（滑块 / 验证码）：带登录的 小红书 任务已暂停")
    QApplication.processEvents()
    w.notify("磁盘空间不足：剩余 1.2 GB（保留 2 GB）", title="本机问题", level="warn", tray=True, key="local:disk")
    assert len(w.balloons) == 2
    for i in range(30):
        w.notify(f"例行通知 {i}")
    texts = w.notices.texts()
    assert len(texts) == HISTORY and texts[-1] == "例行通知 29"
    assert any(x.startswith("需要人工验证：小红书 ") for x in texts) and any("磁盘空间不足" in x for x in texts)
    # the same problem again the same day: merged, no second balloon; the next day one balloon again
    w.notify("磁盘空间不足：剩余 1.0 GB（保留 2 GB）", title="本机问题", level="warn", tray=True, key="local:disk")
    assert len(w.balloons) == 2 and w.notices.count_of("local:disk") == 2
    clock.t += 24 * HOUR
    w.notify("磁盘空间不足：剩余 1.0 GB（保留 2 GB）", title="本机问题", level="warn", tray=True, key="local:disk")
    assert len(w.balloons) == 3
    # the engine update notice (mw_dialogs passes no key) counts as update:engines
    w.bridge.update_info.emit({"gallery_dl": {"current": "1.29.0", "latest": "1.30.1", "update_available": True}})
    QApplication.processEvents()
    assert w.notices.count_of(mw_tray.UPDATE_KEY) == 1


def test_a_new_hold_is_a_new_problem(win, clock, monkeypatch):
    """The 「需要人工验证」 notice: key verify:<platform>, a new hold (another start time) pops at once."""
    w = win
    since = {"t": 100.0}
    monkeypatch.setattr(w.sched, "held_platforms", lambda: {"xiaohongshu": {"since": since["t"]}})
    text = "小红书 要求人工验证（滑块）：带登录的 小红书 任务已暂停"
    w._on_sched_notice(S.VERIFY_NOTICE_TITLE, text)
    assert len(w.balloons) == 1 and w._tray_route == "verify:xiaohongshu"
    w._on_sched_notice(S.VERIFY_NOTICE_TITLE, text)
    assert len(w.balloons) == 1, "the same hold again: no second balloon"
    since["t"] = 200.0                                       # handled, then held again the same day
    w._on_sched_notice(S.VERIFY_NOTICE_TITLE, text)
    assert len(w.balloons) == 2 and w.notices.count_of("verify:xiaohongshu") == 3


# ====================================================================== this machine's problem (kind local)
def test_a_local_failure_is_no_subscription_failure(win, clock):
    w = win
    sub, _ = w.subs.add(IG)
    other, _ = w.subs.add(TT)
    t = _queue(w, [sub, other])
    _finish(w, t[IG], FAILED, clock, kind="local")
    _finish(w, t[TT], DONE, clock)
    assert (sub.fail_streak, sub.last_ok, sub.last_run, sub.outcome) == (0, True, 0.0, "never")
    assert sub.local_pending and not sub_backoff_active(sub, clock.t)
    # (integration) no failure: a clause of its own, no 「查看失败的订阅」 (只看失败 does not list it either)
    text = MS.AUTO_DONE.format(subs=2, files=0) + "；1 个订阅因本机问题没有完成"
    assert w.notices.texts()[-1] == text and w.balloons == [], "its own local: notices tell it"
    assert w.notices.current == text and w.notices.level == "warn" and w.notices.action_labels == []
    # a subscription already failing keeps its streak and its back-off as they were
    for x in t.values():
        w.sched.remove(x.id)
    for i in range(2):
        w.subs.record_run(TT, 0, clock.t + i, ok=False, error_kind="transient", error="timeout")
    last = other.last_run
    assert other.fail_streak == 2 and sub_backoff_active(other, clock.t + 60)
    t = _queue(w, [other])
    assert not t, "an automatic update leaves it alone (backed off)"
    st = w.update_subscriptions([other])                         # a manual update does run it
    assert st == (1, 0)
    task = next(x for x in w.sched.tasks.values() if x.spec.url == TT)
    clock.t += 120
    _finish(w, task, FAILED, clock, kind="local")
    assert (other.fail_streak, other.last_run) == (2, last) and other.local_pending
    assert not any("已连续 3 次失败" in x for x in w.notices.texts())
    # the 订阅 window says 本机问题, not 失败
    from cozone.gui import subscriptions_dialog as SD

    dlg = w._open_subscriptions()
    assert dlg.table.item(dlg.row_of(sub), SD.COL_NEW).text() == SD.LOCAL_OUTCOME
    assert dlg.table.item(dlg.row_of(sub), SD.COL_ERROR).text().startswith(SD.LOCAL_OUTCOME)
    dlg.cb_failed.setChecked(True)
    assert sub not in dlg.visible_subscriptions(), "not a failed subscription"
    dlg.close()
    QApplication.processEvents()
    # a real run afterwards ends the local note
    w.subs.record_run(IG, 3, clock.t + 100)
    assert not sub.local_pending and sub.local_error == ""
    saved = {d["url"]: d for d in json.loads(SubscriptionStore().path.read_text("utf-8"))}
    assert saved[TT]["local_at"] > 0 and saved[TT]["fail_streak"] == 2


# ====================================================================== intervals and daily jobs
def test_only_due_subscriptions_are_queued(win, clock, monkeypatch):
    """A fake clock ticks every minute for two days: a 1-hour, a daily, a global (6 h) and a paused subscription."""
    w = win
    hourly, _ = w.subs.add(IG)
    daily, _ = w.subs.add(TT)
    glob, _ = w.subs.add(TH)
    paused, _ = w.subs.add(X)
    w.subs.set_interval([hourly.key, paused.key], 1)
    w.subs.set_interval([daily.key], 24)
    w.subs.set_paused([paused.key], True)
    w.s.sub_auto_hours = 6
    w.s.sub_last_auto_run = 0.0
    calls: list = []
    monkeypatch.setattr(w, "update_subscriptions", lambda subs, auto=False, tray=False: calls.append(
        (clock.t, [s.url for s in subs], auto)) or (len(subs), 0))
    monkeypatch.setattr(w, "_update_status", lambda: None)
    start = clock.t
    for m in range(48 * 60):
        clock.t = start + m * 60
        w._auto_update_tick()
    count = {u: sum(u in urls for _, urls, _ in calls) for u in (IG, TT, TH, X)}
    assert count == {IG: 48, TT: 2, TH: 8, X: 0}, count
    assert all(auto for _, _, auto in calls)
    assert calls[0][1] == [IG, TT, TH], "the first tick: everything due at once"
    assert [round((t - start) / HOUR, 2) for t, urls, _ in calls if TT in urls] == [0.0, 24.0]
    # the 订阅 window's 下次检查 and the status bar's next run
    clock.t = start + 48 * HOUR - 30 * 60
    text, tip = w._sub_schedule(daily)
    assert text == "08:00" and "检查周期：每天" in tip and "通知：开" in tip
    assert w._sub_schedule(paused)[0] == "已暂停"
    assert w._sub_schedule(glob)[1].startswith("检查周期：跟随全局（每 6 小时）")
    assert w._auto_run_text() == "下次订阅自动更新 " + time.strftime("%H:%M", time.localtime(start + 48 * HOUR))
    w.s.sub_auto_hours = 0
    assert w._sub_schedule(glob)[0] == "不自动更新" and w._auto_run_text() == ""


def test_engine_update_check_and_prune_logs_once_a_day(win, clock, monkeypatch):
    w = win
    checks, prunes = [], []
    monkeypatch.setattr(w, "_start_update_check", lambda: checks.append(clock.t))
    monkeypatch.setattr(task_state, "prune_logs", lambda days=14: prunes.append(clock.t))
    assert w._daily_timer.isActive() and w._daily_timer.interval() == 60_000
    w._daily_at = clock.t                                    # (start-up ran both)
    start = clock.t
    ran = 0
    for m in range(1, 49 * 60):                              # every minute for two days
        clock.t = start + m * 60
        if w._daily_tick():
            ran += 1
            w._prune_thread.join(10)                         # (v0.17: prune_logs runs on a thread of its own)
    assert ran == 2 and len(checks) == 2 and len(prunes) == 2
    assert [round((t - start) / HOUR) for t in checks] == [24, 48] == [round((t - start) / HOUR) for t in prunes]
    # the clock set back: counting starts again, nothing runs
    assert not w._daily_tick(start) and w._daily_at == start
