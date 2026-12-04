"""v0.16 G2, the scheduler side of the Instagram account's safety - offline, the worker faked at the module seams (as in
test_need_verify.py: the real ``_run`` / ``_finish`` see scripted events), a fake clock, no network:

* a challenge (Instagram NEED_VERIFY): 需要验证 with error_reason 'challenge', never retried, no cooldown, no platform
  failure, no extractor update; the login_guard hold keeps the platform's logged-in tasks back until 「处理验证」
* a soft block (the worker's 'soft_block' reason event): the cooldown ladder 30 min / 1 h / 2 h (then up to 4 h), the
  third in a row pauses Instagram (reason soft_block), never retried, no update; the cooldown, the ladder and the pause
  survive a restart (scheduler_state.json, paused_platforms)
* 「匿名访问受限」 (anon_refused) only for a task without a login; a login problem of a logged-in task is login_expired
* the automatic extractor update only for gallery-dl / yt-dlp platforms, its cooldown per kernel; 「平台多次失败」 at
  most once per platform per day
* a worker that went away without done (0xC0000005): a retried failure, interrupted, never DONE, never a platform
  failure - not after the user's own 取消 / 暂停
* pacing (ig_pacing through pacing_for): rests between listings, the 3-hour session rest, single links never rest,
  'after_block' only within its hours after a soft block, 'off' never
"""
from __future__ import annotations

import pytest

import time

from cozone.core import login_guard
from cozone.core import scheduler as S
from cozone.core.errors import ErrorKind, NeedVerifyError, SoftBlockError
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.worker import error_event_for

T0 = 1_800_000_000.0
IG = "https://www.instagram.com/{}/"
DONE_EV = {"t": "done", "ok": 0, "skip": 0, "fail": 0, "incomplete": False}
PACING = {"mode": "on", "rest_s": [30, 90], "session_h": 3, "session_rest_min": 20, "after_block_h": 24}


class Clock:
    def __init__(self, t: float = T0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def spec(out: str, user: str = "acct_a", kind: str = "profile", platform: str = "instagram", login=True,
         url: str = "") -> TaskSpec:
    return TaskSpec(url=url or IG.format(user), platform=platform, kind=kind, out_dir=out,
                    options=TaskOptions(stop_on_existing=3), cookies={"file": "ig.txt"} if login else None)


def wait_for(pred, timeout: float = 10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def err_ev(exc) -> dict:
    return {"t": "error", **error_event_for(exc)}


def soft_ev(section: str = "Reels") -> dict:
    return {"t": "reason", "code": "soft_block", "section": section}


def file_ev(folder, n: int) -> dict:
    return {"t": "file", "status": "ok", "path": str(folder / f"20260101_P{n:04d}_1.jpg"), "msg": ""}


@pytest.fixture
def sched(monkeypatch, og_tmp, fresh_appdata):
    """A Scheduler whose ``run(st, events, rc=0)`` drives one attempt through the real ``_run`` / ``_finish`` (the
    worker's events scripted, its exit code ``rc``).  The queue is paused; automatic retries 2; updates counted."""
    box = {"events": [], "rc": 0}

    class _Proc:
        def poll(self):
            return box["rc"]

        def wait(self, timeout=None):
            return box["rc"]

    monkeypatch.setattr(S, "spawn_worker", lambda job=None: _Proc())
    monkeypatch.setattr(S, "feed_spec", lambda proc, spec: None)
    monkeypatch.setattr(S, "iter_events", lambda proc: iter(list(box["events"])))
    s = S.Scheduler(lambda: (4, {"instagram": 1}), lambda st: None, auto_retry=lambda: 2)
    s.set_paused(True)
    s.clock = Clock()
    s.updates, s.notices, s.states = [], [], []
    s.check_updates = lambda: True
    s.last_update_time = lambda: 0.0
    s.apply_updates = lambda: s.updates.append(s.clock()) or {}
    s.on_notice = lambda title, text: s.notices.append((title, text))
    s.on_platform_state = s.states.append

    def run(st, events, rc=0):
        box["events"], box["rc"] = events, rc
        st.status = S.RUNNING
        s._run(st)

    s.run = run
    try:
        yield s
    finally:
        s.shutdown()


# ====================================================================== challenge
def test_a_challenge_is_need_verify_never_retried_and_holds_the_logged_in_tasks(sched, og_tmp):
    s = sched
    st = s.add(spec(str(og_tmp)))
    s.run(st, [err_ev(NeedVerifyError("Instagram 要求验证这个账号")), DONE_EV])
    assert (st.status, st.error_kind, st.error_reason, st.retries) == (S.NEED_VERIFY, "need_verify", "challenge", 0)
    assert s.cooldown_until == {} and s._failures == {} and s.updates == [], "no cooldown, no platform change"
    assert S.TaskState.from_dict(st.to_dict()).error_reason == "challenge", "tasks.json keeps the reason"
    assert login_guard.held("instagram"), "the platform's logged-in tasks are held"
    assert s.notices and s.notices[0][1] == S.IG_VERIFY_NOTICE
    held = s.add(spec(str(og_tmp), "acct_b"))
    anon = s.add(spec(str(og_tmp), "acct_c", login=False))
    started = []
    s._start_task_thread = lambda ids, target, args=(), name=None: started.extend(ids)   # (one pass, nothing runs)
    s._tick()
    assert held.status == S.QUEUED and held.message == S.VERIFY_GATE, "a logged-in task waits for the verification"
    assert anon.id in started and held.id not in started, "an anonymous one is not held"
    assert s.release_verify("instagram") and not login_guard.held("instagram")      # 「处理验证」
    assert held.message != S.VERIFY_GATE


def test_a_challenge_after_saving_files_keeps_them_and_still_holds(sched, og_tmp):
    s = sched
    st = s.add(spec(str(og_tmp)))
    s.run(st, [file_ev(og_tmp, 1), err_ev(NeedVerifyError("Instagram 要求验证这个账号")),
               {**DONE_EV, "ok": 1, "incomplete": True}])
    assert (st.status, st.error_kind, st.error_reason) == (S.DONE, "need_verify", "challenge")
    assert st.incomplete and login_guard.held("instagram") and s.updates == []


# ====================================================================== soft block
def test_the_soft_block_ladder_and_the_pause_on_the_third(sched, og_tmp):
    s = sched
    waits = []
    for n in range(1, 4):
        st = s.add(spec(str(og_tmp), f"u{n}"))
        s.run(st, [soft_ev("帖子"), err_ev(SoftBlockError("Instagram 把请求跳回了首页")), DONE_EV])
        waits.append(round(s.cooldown_until["instagram"] - s.clock()))
        assert (st.status, st.error_reason, st.retries, st.not_before) == (S.FAILED, "soft_block", 0, 0.0), st.message
        assert st.message.startswith("Instagram 把请求跳回了首页（读取帖子时；通常是请求太频繁）：不自动重试，")
        assert s.soft_blocks()["instagram"]["n"] == n
        s.clock.t = s.cooldown_until["instagram"] + 60                      # the cooldown runs out
    assert waits == [1800, 3600, 7200]
    assert st.message.endswith("；连续第 3 次，已自动暂停 Instagram（点「继续本平台」恢复）"), st.message
    assert s.paused_platforms()["instagram"]["reason"] == "soft_block"
    assert s._failures == {} and s.updates == [] and s.throttle.get("instagram", 0) >= 1
    assert s.states.count("instagram") >= 4, "every cooldown and the pause told on_platform_state"
    # the fourth in a row: 4 hours (the cap) and paused again
    s.resume_platform("instagram")
    st = s.add(spec(str(og_tmp), "u4"))
    s.run(st, [soft_ev("Reels"), err_ev(SoftBlockError("x")), DONE_EV])
    assert round(s.cooldown_until["instagram"] - s.clock()) == 4 * 3600 and "instagram" in s.paused_platforms()
    assert [S.soft_block_wait(n) for n in range(1, 7)] == [1800, 3600, 7200, 14400, 14400, 14400]


def test_a_soft_block_with_saved_files_is_done_incomplete_and_cools_down(sched, og_tmp):
    s = sched
    st = s.add(spec(str(og_tmp)))
    s.run(st, [file_ev(og_tmp, 1), file_ev(og_tmp, 2), soft_ev("Reels"), {**DONE_EV, "ok": 2, "incomplete": True}])
    assert (st.status, st.incomplete, st.error_reason) == (S.DONE, True, "soft_block")
    assert st.message == "不完整：完成：新下载 2，已存在 0（读取 Reels 时被跳回首页，之后的部分没有读取）"
    assert round(s.cooldown_until["instagram"] - s.clock()) == 1800
    logs = [m for _, _, m in st.logs]
    assert "Instagram 把请求跳回了首页（读取 Reels 时，第 1 次）：30 分钟内不再启动 Instagram 的新任务" in logs, logs
    # no Instagram task starts during the cooldown (a single link neither: the whole platform cools down)
    other = s.add(spec(str(og_tmp), "acct_b"))
    one = s.add(spec(str(og_tmp), kind="single", url="https://www.instagram.com/p/ABCDEFGHIJK/"))
    s.set_paused(False)
    s._tick()
    assert other.status == one.status == S.QUEUED and other.message.startswith("平台限流，等待")


def test_the_ladder_forgets_after_a_day_and_survives_a_restart(sched, og_tmp, monkeypatch):
    s = sched
    st = s.add(spec(str(og_tmp)))
    s.run(st, [soft_ev("帖子"), err_ev(SoftBlockError("x")), DONE_EV])
    st = s.add(spec(str(og_tmp), "b"))
    s.clock.t += 3600
    s.run(st, [soft_ev("帖子"), err_ev(SoftBlockError("x")), DONE_EV])
    assert s.soft_blocks()["instagram"]["n"] == 2
    saved = s.export_waits()
    assert saved["soft_block"]["instagram"]["n"] == 2 and saved["cooldown_until"]["instagram"] > s.clock()
    # a restart (scheduler_state.json and paused_platforms): the cooldown and the ladder go on
    fresh = S.Scheduler(lambda: (4, {}), lambda st: None)
    try:
        fresh.clock = Clock(s.clock.t + 60)
        fresh.import_waits(saved)
        assert fresh.cooldown_until["instagram"] == saved["cooldown_until"]["instagram"]
        assert fresh.soft_blocks()["instagram"]["n"] == 2
        fresh.restore_platform_pauses({"instagram": {"reason": "soft_block", "since": T0}})
        assert fresh.platform_block("instagram") == "paused"
    finally:
        fresh.shutdown()
    # a day without one: the next soft block starts the ladder again
    s.clock.t += S.SOFT_BLOCK_MEMORY + 1
    st = s.add(spec(str(og_tmp), "c"))
    s.run(st, [soft_ev("帖子"), err_ev(SoftBlockError("x")), DONE_EV])
    assert s.soft_blocks()["instagram"]["n"] == 1 and round(s.cooldown_until["instagram"] - s.clock()) == 1800


# ====================================================================== the reasons of login problems
def test_anon_refused_only_without_a_login_and_login_expired_with_one(sched, og_tmp):
    s = sched
    from cozone.core.errors import NeedLoginError

    anon = s.add(spec(str(og_tmp), login=False))
    s.run(anon, [{"t": "reason", "code": "anon_refused"}, err_ev(NeedLoginError("拒绝匿名读取")), DONE_EV])
    assert (anon.status, anon.error_reason, anon.retries) == (S.NEED_LOGIN, "anon_refused", 0)
    assert s.cooldown_until == {} and s.updates == [] and s._failures == {}
    logged = s.add(spec(str(og_tmp), "b"))
    s.run(logged, [{"t": "reason", "code": "anon_refused"}, err_ev(NeedLoginError("登录已失效")), DONE_EV])
    assert (logged.status, logged.error_reason) == (S.NEED_LOGIN, "login_expired"), "never 匿名访问受限 with a login"
    other = s.add(spec(str(og_tmp), platform="x", url="https://x.com/someone", login=False))
    s.run(other, [{"t": "reason", "code": "anon_refused"}, err_ev(NeedLoginError("需要登录")), DONE_EV])
    assert other.error_reason == "", "the Instagram reasons stay Instagram's"


# ====================================================================== kernel scope and the notice
def _fail_three(s, og_tmp, platform: str, url: str, msg: str = "JSONDecodeError: Expecting value"):
    tasks = []
    for i in range(3):
        st = s.add(spec(str(og_tmp), platform=platform, kind="single", url=url.format(i), login=False))
        st.retries = 2                                       # (its automatic retries are used up)
        s.run(st, [{"t": "error", "msg": msg, "kind": "transient"}, DONE_EV])
        tasks.append(st)
        s.clock.t += 5
    return tasks


@pytest.mark.parametrize("platform, url, updated", [
    ("douyin", "https://www.douyin.com/video/7{}", False),
    ("xiaohongshu", "https://www.xiaohongshu.com/explore/6{}", False),
    ("weibo", "https://weibo.com/1234567890/ABC{}", False),
    ("threads", "https://www.threads.com/@u/post/C{}", False),
    ("bilibili", "https://www.bilibili.com/video/BV1{}", True),
    ("x", "https://x.com/u/status/1{}", True),
])
def test_the_automatic_update_only_for_gallery_dl_and_yt_dlp_platforms(sched, og_tmp, platform, url, updated):
    s = sched
    tasks = _fail_three(s, og_tmp, platform, url)
    # (the update runs on its own thread)
    assert wait_for(lambda: len(s.updates) == int(updated) and not s._updating, 3 if updated else 0.5) \
        or len(s.updates) == int(updated), (platform, s.updates)
    assert len(s.updates) == int(updated), (platform, s.updates)
    assert all(t.auto_updated is updated for t in tasks)
    if not updated:
        assert all(S.PLATFORM_FAIL_NOTE in t.message for t in tasks)
        assert [t for t, _ in s.notices] == ["平台多次失败"], "said once instead"
        assert not any("正在更新内核" in t.message for t in tasks)


def test_the_update_cooldown_is_per_kernel(sched, og_tmp):
    s = sched
    _fail_three(s, og_tmp, "x", "https://x.com/u/status/1{}")
    assert wait_for(lambda: len(s.updates) == 1 and not s._updating)        # gallery-dl
    _fail_three(s, og_tmp, "tiktok", "https://www.tiktok.com/@u/video/7{}")
    time.sleep(0.3)
    assert len(s.updates) == 1, "gallery-dl's cooldown"
    _fail_three(s, og_tmp, "bilibili", "https://www.bilibili.com/video/BV1{}")
    assert wait_for(lambda: len(s.updates) == 2), "yt-dlp has its own"


def test_the_platform_failure_notice_at_most_once_a_day(sched, og_tmp):
    s = sched
    s.check_updates = lambda: False
    for round_ in range(5):                                  # failures with successes in between, within a day
        _fail_three(s, og_tmp, "weibo", "https://weibo.com/1234567890/R" + str(round_) + "{}")
        ok = s.add(spec(str(og_tmp), platform="weibo", kind="single", url=f"https://weibo.com/1/OK{round_}",
                        login=False))
        s.run(ok, [file_ev(og_tmp, round_), {**DONE_EV, "ok": 1}])
        assert ok.status == S.DONE
        s.clock.t += 600
    assert len(s.notices) == 1, s.notices
    s.clock.t += S.NOTICE_EVERY
    _fail_three(s, og_tmp, "weibo", "https://weibo.com/1234567890/N{}")
    assert len(s.notices) == 2 and s.notices[1][1] == s.notices[0][1], "the text is unchanged"


# ====================================================================== a worker that went away
def test_a_worker_that_dies_after_saving_files_is_a_retried_interrupted_failure(sched, og_tmp, monkeypatch):
    s = sched
    marked = []
    monkeypatch.setattr(S.Scheduler, "_mark_cut_short", lambda self, st, folders: marked.append(list(folders)))
    st = s.add(spec(str(og_tmp), platform="bilibili", url="https://space.bilibili.com/42", login=False))
    events = [{"t": "total", "n": 50}] + [file_ev(og_tmp, k) for k in range(3)]       # no done: it crashed
    s.run(st, events, rc=0xC0000005)
    assert st.status == S.QUEUED and st.retries == 1 and st.not_before > s.clock(), st.message
    assert st.message.endswith("：下载进程意外退出（退出码 0xC0000005）") and st.message.startswith("失败，")
    assert (st.error_reason, st.interrupted) == ("process_lost", True), "(error_kind: _requeue clears it)"
    assert marked == [[str(og_tmp)]], "its author folder is marked too"
    # after the last retry: a failure with that text, never 完成, never a platform failure
    st.retries = 2
    st.status = S.RUNNING
    s.run(st, events, rc=-1073741819)
    assert (st.status, st.message, st.error_reason) == (S.FAILED, "下载进程意外退出（退出码 0xC0000005）",
                                                        "process_lost")
    assert s._failures == {} and s.updates == []
    assert any(S.PROCESS_LOST_NOTE == m for _, _, m in st.logs)
    assert S.exit_code_text(1) == "1" and S.exit_code_text(None) == "未知"


def test_a_worker_that_dies_before_any_file_is_retried_too(sched, og_tmp):
    s = sched
    st = s.add(spec(str(og_tmp), platform="douyin", kind="single", url="https://www.douyin.com/video/71",
                    login=False))
    s.run(st, [], rc=3)
    assert st.status == S.QUEUED and st.retries == 1 and st.message.endswith("下载进程意外退出（退出码 3）")


@pytest.mark.parametrize("how", ["cancel", "pause"])
def test_the_users_own_kill_is_no_lost_worker(sched, og_tmp, how):
    s = sched
    st = s.add(spec(str(og_tmp), platform="bilibili", url="https://space.bilibili.com/42", login=False))
    if how == "cancel":
        st.canceled = True
    else:
        st.pausing = True
    s.run(st, [file_ev(og_tmp, 1)], rc=1)
    assert st.status == (S.CANCELED if how == "cancel" else S.PAUSED) and st.error_reason == ""
    assert "下载进程意外退出" not in st.message


# ====================================================================== pacing
def _paced(s, cfg=PACING):
    s.get_pacing = lambda p: dict(cfg) if p == "instagram" else None


def test_ten_profiles_rest_between_them_and_single_links_never_do(sched, og_tmp):
    s = sched
    _paced(s)
    rests = []
    for n in range(10):
        st = s.add(spec(str(og_tmp), f"p{n}"))
        before = s.rest_until.get("instagram", 0.0)
        s.run(st, [file_ev(og_tmp, n), {**DONE_EV, "ok": 1}])
        until = s.rest_until.get("instagram", 0.0)
        assert until > before
        rests.append(until - s.clock())
        s.clock.t = until + 1                               # the next profile starts once the rest is over
    assert len(rests) == 10 and all(30 <= r <= 90 for r in rests), rests
    assert any("Instagram 节奏：休息" in m for _, _, m in st.logs)
    # a pasted post neither rests the platform nor waits for a rest
    s.rest_until.clear()
    one = s.add(spec(str(og_tmp), kind="single", url="https://www.instagram.com/p/ABCDEFGHIJK/"))
    s.run(one, [file_ev(og_tmp, 99), {**DONE_EV, "ok": 1}])
    assert s.rest_until == {}
    s.rest("instagram", 60, "test")
    queued_one = s.add(spec(str(og_tmp), kind="single", url="https://www.instagram.com/p/BBCDEFGHIJK/"))
    queued_profile = s.add(spec(str(og_tmp), "later"))
    started = []
    s._start_task_thread = lambda ids, target, args=(), name=None: started.extend(ids)
    s.set_paused(False)
    s._tick()
    assert queued_one.id in started and queued_profile.id not in started
    assert s.platform_block("instagram") == "rest" and queued_profile.message == ""


def test_three_hours_of_instagram_rest_twenty_minutes(sched, og_tmp):
    s = sched
    _paced(s)
    rests = []
    for n in range(40):                                     # ~5 min per profile: 3 hours after ~36 of them
        st = s.add(spec(str(og_tmp), f"s{n}"))
        s.run(st, [{**DONE_EV}])
        rests.append(round(s.rest_until["instagram"] - s.clock()))
        s.clock.t = s.rest_until["instagram"] + 240
    assert rests.count(1200) == 1 and all(30 <= r <= 90 for r in rests if r != 1200), rests
    first = next(i for i, r in enumerate(rests) if r == 1200)
    assert 25 <= first <= 40


def test_long_profiles_in_a_row_still_rest_twenty_minutes_after_three_hours(sched, og_tmp, monkeypatch):
    """Each profile runs 30 minutes itself: the session counts from the first one's start, so the sixth (3 h after
    it) rests 20 minutes - a long listing never starts a new session by itself."""
    s = sched
    _paced(s)

    def events(proc):
        s.clock.t += 1800                                    # the profile runs 30 minutes
        yield {**DONE_EV}

    monkeypatch.setattr(S, "iter_events", events)
    rests = []
    for n in range(10):
        st = s.add(spec(str(og_tmp), f"long{n}"))
        st.status = S.RUNNING
        s._run(st)
        rests.append(round(s.rest_until["instagram"] - s.clock()))
        s.clock.t = s.rest_until["instagram"] + 1           # the next profile starts once the rest is over
    assert rests.count(1200) == 1 and rests.index(1200) == 5, rests
    assert all(30 <= r <= 90 for r in rests if r != 1200), rests
    # a real break (longer than the session rest) between two listings starts a new session
    s.clock.t += 3600
    st = s.add(spec(str(og_tmp), "after_a_break"))
    st.status = S.RUNNING
    s._run(st)
    assert s._pace_session["instagram"]["since"] == s.clock() - 1800, "the new session starts with this listing"


def test_after_block_mode_paces_only_within_its_hours_and_off_never(sched, og_tmp):
    s = sched
    _paced(s, {**PACING, "mode": "after_block"})
    st = s.add(spec(str(og_tmp), "a"))
    s.run(st, [{**DONE_EV}])
    assert s.rest_until == {}, "no soft block yet: no pacing"
    b = s.add(spec(str(og_tmp), "b"))
    s.run(b, [file_ev(og_tmp, 1), soft_ev("Reels"), {**DONE_EV, "ok": 1, "incomplete": True}])
    s.clock.t = s.cooldown_until["instagram"] + 1
    c = s.add(spec(str(og_tmp), "c"))
    s.run(c, [{**DONE_EV}])
    assert s.rest_until.get("instagram", 0) > s.clock(), "within 24 h of the soft block: paced"
    s.rest_until.clear()
    s.clock.t += 25 * 3600
    d = s.add(spec(str(og_tmp), "d"))
    s.run(d, [{**DONE_EV}])
    assert s.rest_until == {}, "a day later: off again"
    _paced(s, {**PACING, "mode": "off"})
    e = s.add(spec(str(og_tmp), "e"))
    s.run(e, [{**DONE_EV}])
    assert s.rest_until == {}


def test_the_hooks_stay_off_by_default(sched, og_tmp):
    s = sched
    st = s.add(spec(str(og_tmp)))
    s.run(st, [{**DONE_EV}])
    assert s.rest_until == {} and s.soft_blocks() == {} and st.error_reason == ""
    assert "soft_block" in s.export_waits() and s.export_waits()["soft_block"] == {}
    assert S.ErrorKind.RATE_LIMITED == ErrorKind.RATE_LIMITED


def test_tell_reason_goes_through_the_emitters_own_method():
    """errors.tell_reason: an emitter with ``reason`` (core.events.Emitter) gets that call; a test double with only
    ``_send`` gets the same event as before; one with neither gets nothing.  The line is the same either way."""
    import io

    from cozone.core.errors import tell_reason
    from cozone.core.events import Emitter, parse_line

    class Both:
        def __init__(self):
            self.got = []

        def reason(self, code, section=""):
            self.got.append(("reason", code, section))

        def _send(self, ev):
            self.got.append(("send", ev))

    class Old:
        def __init__(self):
            self.got = []

        def _send(self, ev):
            self.got.append(ev)

    both, old = Both(), Old()
    assert tell_reason(both, "soft_block", "Reels") and both.got == [("reason", "soft_block", "Reels")]
    assert tell_reason(old, "soft_block", "Reels") and old.got == [{"t": "reason", "code": "soft_block",
                                                                     "section": "Reels"}]
    assert tell_reason(object(), "soft_block") is False and tell_reason(old, "") is False
    out = io.StringIO()
    assert tell_reason(Emitter(out), "private")
    assert [parse_line(x) for x in out.getvalue().splitlines()] == [{"t": "reason", "code": "private"}]
