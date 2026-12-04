"""Regressions for the second core audit (docs/audit2/core.md), package A -- offline, no GUI.

A1  暂停→继续 / 取消→重试 / 暂停本平台 of a task that already saved new files set ``interrupted`` (next attempt
    is a full scan, exactly like the exit / crash path); counters stay visible while PAUSED and are zeroed by 继续.
A2  ``pause()`` racing ``_finish`` can neither leave ``pausing`` behind nor turn a worker that finished on its own
    into "已暂停".
A3  the PAUSED branch of ``_finish`` releases the Popen.
A4  ``refresh_spec`` runs outside the scheduler lock (a slow cookie stat never blocks ``snapshot()``).
S1  ``Settings.load`` rebuilds ``cookies.<p>`` from the known fields; ``cookie_spec`` / ``cookie_status`` never raise.
SE1 ``normalize_proxy_url`` rejects port 0, ``#``, ``user@host`` and junk hosts.
SE2 ``proxy_for`` logs when a custom proxy falls back to the global one.
SB1 ``Subscription.from_dict`` normalises the numeric fields; ``sub_backoff_active`` never raises.
H1  busy platforms never delay the free ones; ``skipped`` is written to health.json; shorter BUSY_WAIT.
H2  (see test_health.py::test_cancel_stops_waiting_and_kills_workers) a cancelled probe is no failure.
H3  ``due()`` with ``last_run`` in the future.
F7  a gallery-dl "Waiting for N minutes (rate limit)" log line / a ``rate_limited`` event cools the platform down.
F10 the omnigrab logger receives the meaningful INFO events (start / stop, outcomes, probe results, load errors).
"""
from __future__ import annotations

import json
import logging
import threading
import time

import pytest

from cozone.core import health as H
from cozone.core import scheduler as SM
from cozone.core import settings as SET
from cozone.core import subscriptions as SB
from cozone.core import task_state as TS
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.scheduler import CANCELED, DONE, PAUSED, QUEUED, RUNNING, TaskState

PROFILE = "https://weibo.com/u/2803301701"


def _spec(url: str = PROFILE, platform: str = "weibo", out_dir: str = "C:/", stop: int = 10) -> TaskSpec:
    return TaskSpec(url=url, platform=platform, kind="profile", out_dir=out_dir, options=TaskOptions(stop_on_existing=stop))


def wait_for(pred, timeout: float = 10.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


@pytest.fixture
def idle_sched(fresh_appdata):
    """A scheduler that never starts anything (max_tasks 0): the tests drive ``_finish`` by hand."""
    changes: list = []
    s = SM.Scheduler(lambda: (0, {}), changes.append)
    s.changes = changes
    try:
        yield s
    finally:
        s.shutdown()


@pytest.fixture
def fake_scheduler(monkeypatch, og_tmp, fresh_appdata):
    """Worker faked at the module seams (spawn_worker / feed_spec / iter_events); ``run_once`` drives one attempt
    through the real ``_run`` / ``_finish``.  Same pattern as test_soak_findings.py."""
    fed: list[TaskSpec] = []
    box = {"events": []}

    class _Proc:
        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(SM, "spawn_worker", lambda job=None: _Proc())
    monkeypatch.setattr(SM, "feed_spec", lambda proc, spec: fed.append(spec))
    monkeypatch.setattr(SM, "iter_events", lambda proc: iter(list(box["events"])))
    sched = SM.Scheduler(lambda: (1, {}), lambda st: None)
    sched.set_paused(True)

    def run_once(st: TaskState, events: list[dict]) -> None:
        box["events"] = events
        st.status = RUNNING
        sched._run(st)

    sched.run_once = run_once
    sched.out_dir = str(og_tmp)
    try:
        yield sched, fed
    finally:
        sched.shutdown()


def _msgs(st: TaskState) -> list[str]:
    return [m for _, _, m in st.logs]


# ====================================================================== A1: user interruptions set `interrupted`
def test_pause_of_a_task_that_saved_files_marks_it_interrupted_and_resume_runs_a_full_scan(fake_scheduler):
    sched, fed = fake_scheduler
    st = sched.add(_spec(out_dir=sched.out_dir))
    st.status, st.ok, st.skip, st.total = RUNNING, 3191, 2, 150_000
    assert sched.pause(st.id) and st.pausing
    sched._finish(st, [], False)                        # what _run does after the killed worker's EOF
    assert st.status == PAUSED and st.message == SM.PAUSED_NOTE
    assert st.interrupted is True, "A1: the cut-short first run must be followed by a full scan"
    assert (st.ok, st.skip, st.total) == (3191, 2, 150_000), "counters stay visible while paused"
    assert st.proc is None, "A3: the PAUSED branch releases the Popen too"
    assert any("本次运行被中断" in m for m in _msgs(st))
    # the flag survives tasks.json and 继续 keeps it; the next attempt scans everything, then clears it
    assert TaskState.from_dict(st.to_dict()).interrupted is True
    assert sched.resume(st.id) and st.status == QUEUED and st.interrupted is True
    assert (st.ok, st.skip, st.total) == (0, 0, 0), "继续 starts the counters of the new attempt from zero"
    sched.run_once(st, [{"t": "file", "status": "ok", "path": sched.out_dir + "/weibo/u/a.jpg"},
                        {"t": "done", "incomplete": False}])
    assert fed[-1].options.stop_on_existing == 0, "the attempt after a pause ignores 只补新内容 once"
    assert st.spec.options.stop_on_existing == 10, "the saved spec keeps the user's setting"
    assert "上次运行被中断：本次忽略「只补新内容」做一次完整扫描" in _msgs(st)
    assert st.status == DONE and st.interrupted is False


def test_pause_before_any_file_was_saved_keeps_incremental_mode(idle_sched):
    s = idle_sched
    st = s.add(_spec())
    st.status, st.skip, st.total = RUNNING, 9, 100          # only skips: nothing new on disk, no gap
    s.pause(st.id)
    s._finish(st, [], False)
    assert st.status == PAUSED and st.interrupted is False
    st2 = s.add(_spec("https://weibo.com/u/2"))
    s.pause(st2.id)                                        # QUEUED -> PAUSED: no worker ever ran
    assert st2.status == PAUSED and st2.interrupted is False


def test_cancel_then_retry_of_a_cut_short_task_runs_a_full_scan(fake_scheduler):
    sched, fed = fake_scheduler
    st = sched.add(_spec(out_dir=sched.out_dir))
    st.status, st.ok = RUNNING, 500
    sched.cancel(st.id)
    sched._finish(st, [], False)
    assert st.status == CANCELED and st.interrupted is True
    sched.retry(st.id)
    assert st.status == QUEUED and st.interrupted is True and st.logs == [], "重试 keeps the flag, drops the logs"
    sched.run_once(st, [{"t": "file", "status": "ok", "path": sched.out_dir + "/weibo/u/a.jpg"},
                        {"t": "done", "incomplete": False}])
    assert fed[-1].options.stop_on_existing == 0
    assert st.status == DONE and st.interrupted is False
    # a cancel of a task that saved nothing is not an interruption
    st2 = sched.add(_spec("https://weibo.com/u/2", out_dir=sched.out_dir))
    st2.status = RUNNING
    sched.cancel(st2.id)
    sched._finish(st2, [], False)
    assert st2.status == CANCELED and st2.interrupted is False


def test_pause_platform_and_shutdown_mark_cut_short_tasks(fresh_appdata):
    s = SM.Scheduler(lambda: (0, {}), lambda st: None)
    try:
        a = s.add(_spec("https://weibo.com/u/1"))
        b = s.add(_spec("https://weibo.com/u/2"))
        a.status, a.ok = RUNNING, 7
        b.status, b.ok = RUNNING, 3
        assert s.pause_platform("weibo") == 2 and a.pausing and b.pausing
        s._finish(a, [], False)
        assert a.status == PAUSED and a.interrupted is True
        # b is still "pausing" when the app quits: parked PAUSED, flagged, counters kept (shutdown path)
        c = s.add(_spec("https://weibo.com/u/3"))
        c.status, c.ok, c.canceled = RUNNING, 4, True
        s.shutdown()
        assert b.status == PAUSED and b.interrupted is True and b.ok == 3
        assert c.status == CANCELED and c.interrupted is True
        snap = {d["spec"]["url"]: d for d in s.snapshot()}
        assert snap["https://weibo.com/u/2"]["interrupted"] is True
    finally:
        s.shutdown()


# ====================================================================== A2: pause() racing _finish
def test_pause_landing_inside_finish_is_either_before_or_after(idle_sched):
    """Deterministic replay of the audit's race: pause() runs the moment _finish takes its lock.  With one lock
    hold the pause is seen (task ends PAUSED, as the user asked); nothing is left half-done."""
    s = idle_sched
    st = s.add(_spec("https://x.com/a", "x"))
    st.status, st.ok = RUNNING, 2
    real = s._lock
    hits = {"n": 0}

    class L:
        def __enter__(self):
            real.__enter__()
            hits["n"] += 1
            if hits["n"] == 1:              # inside _finish's lock: the user clicks 暂停 right now
                real.__exit__(None, None, None)
                s.pause(st.id)
                real.__enter__()

        def __exit__(self, *a):
            return real.__exit__(*a)

    s._lock = L()
    s._finish(st, [], False)
    s._lock = real
    assert st.pausing is False, "no pausing flag may be left behind"
    assert st.status == PAUSED and st.message == SM.PAUSED_NOTE and st.interrupted is True
    # ... and a pause that comes after _finish is a no-op on a finished task
    st2 = s.add(_spec("https://x.com/b", "x"))
    st2.status, st2.ok = RUNNING, 1
    s._finish(st2, [], False)
    assert st2.status == DONE
    assert s.pause(st2.id) is False and st2.status == DONE and st2.pausing is False


def test_pause_after_the_worker_finished_on_its_own_keeps_the_real_outcome(idle_sched):
    s = idle_sched
    st = s.add(_spec("https://x.com/a", "x"))
    st.status, st.ok = RUNNING, 7
    assert s.pause(st.id) and st.message == "暂停中…"
    s._finish(st, [], False, completed=True)              # the worker had already sent ``done``
    assert st.status == DONE and st.pausing is False and st.interrupted is False
    assert st.message.startswith("完成：新下载 7")
    assert SM.PAUSED_NOTE not in _msgs(st)


def test_run_passes_completed_to_finish(fake_scheduler):
    sched, fed = fake_scheduler
    st = sched.add(_spec(out_dir=sched.out_dir))
    seen = {}
    orig = sched._finish

    def spy(st, errors, need_login, last_err_log="", kind=None, incomplete=False, completed=False, **kw):
        seen["completed"] = completed           # (**kw: v0.12 local=)
        return orig(st, errors, need_login, last_err_log, kind=kind, incomplete=incomplete, completed=completed, **kw)

    sched._finish = spy
    sched.run_once(st, [{"t": "file", "status": "ok", "path": sched.out_dir + "/weibo/u/a.jpg"}, {"t": "done"}])
    assert seen["completed"] is True and st.status == DONE
    sched.run_once(st, [{"t": "file", "status": "ok", "path": sched.out_dir + "/weibo/u/b.jpg"}])   # killed: no done
    assert seen["completed"] is False


# ====================================================================== A4: refresh_spec outside the lock
def test_refresh_spec_does_not_hold_the_scheduler_lock(monkeypatch, fresh_appdata):
    monkeypatch.setattr(SM.Scheduler, "_run", lambda self, st: None)      # started tasks just sit there
    s = SM.Scheduler(lambda: (4, {}), lambda st: None)
    try:
        entered, release = threading.Event(), threading.Event()

        def slow_refresh(spec):             # a cookie file on a sleepy network share
            entered.set()
            release.wait(5)

        s.refresh_spec = slow_refresh
        st = s.add(_spec())
        assert entered.wait(5), "the scheduler picked the task up"
        t0 = time.monotonic()
        snap = s.snapshot()
        plats = s.running_platforms()
        assert time.monotonic() - t0 < 1.0, "snapshot() / running_platforms() must not wait for the slow refresh"
        assert snap[0]["status"] == QUEUED and plats == set(), "the task is not RUNNING before its spec is refreshed"
        # the user pauses it while the refresh is still running: it must not start afterwards
        assert s.pause(st.id) and st.status == PAUSED
        release.set()
        time.sleep(0.8)
        assert st.status == PAUSED and s.running_count() == 0
        # retry / resume refresh outside the lock as well
        seen = []
        s.refresh_spec = lambda sp: seen.append(s._lock.acquire(blocking=False) and s._lock.release() or True)
        s.resume(st.id)
        assert seen == [True], "the lock was free while refresh_spec ran"
    finally:
        s.shutdown()


# ====================================================================== F7: rate limit waited out inside the worker
@pytest.mark.parametrize("msg, want", [
    ("[twitter] Waiting for 5 minutes until 21:10:08 (rate limit)", 300.0),
    ("[twitter] Waiting for 30 seconds until 21:10:08 (rate limit)", 30.0),
    ("[instagram] Waiting for 1.5 hours (rate limit)", 5400.0),
    ("Waiting for 2 minutes (rate-limit)", 120.0),
    ("[twitter] Waiting for 5 minutes until 21:10:08 (quota)", None),   # not a rate limit
    ("Waiting for file lock", None),
    ("rate limit exceeded", None),
    ("", None),
])
def test_parse_rate_limit_wait(msg, want):
    assert TS.parse_rate_limit_wait(msg) == want


def test_parse_rate_limit_wait_clock_form_and_cap():
    now = time.mktime((2026, 3, 1, 21, 5, 8, 0, 0, -1))
    assert TS.parse_rate_limit_wait("[twitter] Waiting until 21:10:08 (rate limit)", now) == 300.0
    assert TS.parse_rate_limit_wait("[twitter] Waiting until 00:05:08 (rate limit)", now) == 3 * 3600.0, "tomorrow"
    assert TS.parse_rate_limit_wait("Waiting for 99 hours (rate limit)") == TS.RATE_WAIT_MAX
    assert TS.parse_rate_limit_wait("Waiting for 0 seconds (rate limit)") == 1.0


def test_gallery_dl_wait_line_cools_the_platform_down_without_failing_the_task(fake_scheduler, caplog):
    sched, fed = fake_scheduler
    sched.clock = lambda: 1_000.0
    st = sched.add(_spec("https://x.com/nasa", "x", out_dir=sched.out_dir))
    other = sched.add(_spec("https://x.com/esa", "x", out_dir=sched.out_dir))
    with caplog.at_level(logging.INFO, logger="cozone"):
        sched.run_once(st, [{"t": "log", "level": "info", "msg": "[twitter] Waiting for 5 minutes until 21:10:08 (rate limit)"},
                            {"t": "file", "status": "ok", "path": sched.out_dir + "/x/nasa/a.jpg"},
                            {"t": "done", "incomplete": False}])
    assert st.status == DONE and st.ok == 1 and st.error_kind == "", "the wait is not a failure"
    assert sched.cooldown_until["x"] == 1_300.0, "the platform cools down for exactly the announced wait"
    assert sched.cooldown_text("x", 1_100.0) == "平台限流，等待 200 秒"
    assert "X / Twitter 限流中" in sched.gate_text()
    assert any(m.startswith("平台限流：下载进程等待 300 秒") for m in _msgs(st)), _msgs(st)
    assert any("限流" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)
    # the other X task is gated by the cooldown exactly like after a RATE_LIMITED failure
    sched.set_paused(False)
    assert wait_for(lambda: other.message.startswith("平台限流，等待"), 5), other.message
    assert other.status == QUEUED
    # a longer wait extends the cooldown, a shorter one never shortens it
    sched.set_paused(True)
    sched.run_once(st, [{"t": "log", "level": "warn", "msg": "Waiting for 1 minute (rate limit)"}, {"t": "done"}])
    assert sched.cooldown_until["x"] == 1_300.0


def test_rate_limited_event_from_an_engine_cools_the_platform_down(fake_scheduler):
    sched, fed = fake_scheduler
    sched.clock = lambda: 5_000.0
    st = sched.add(_spec("https://weibo.com/u/1", out_dir=sched.out_dir))
    sched.run_once(st, [{"t": "rate_limited", "wait": 90, "msg": "HTTP 429"},
                        {"t": "file", "status": "ok", "path": sched.out_dir + "/weibo/u/a.jpg"}, {"t": "done"}])
    assert st.status == DONE and sched.cooldown_until["weibo"] == 5_090.0
    assert any("限流等待至" in m or "平台限流" in m for m in _msgs(st))
    # junk / missing wait -> the minimum, never an exception
    sched.run_once(st, [{"t": "rate_limited", "wait": "soon"}, {"t": "done"}])
    assert st.status == DONE and sched.cooldown_until["weibo"] == 5_090.0


# ====================================================================== F10: app.log gets the meaningful events
def test_scheduler_logs_start_outcomes_and_stop(fake_scheduler, caplog):
    sched, fed = fake_scheduler
    st = sched.add(_spec(out_dir=sched.out_dir))
    with caplog.at_level(logging.INFO, logger="cozone"):
        sched.run_once(st, [{"t": "file", "status": "ok", "path": sched.out_dir + "/weibo/u/a.jpg"}, {"t": "done"}])
        sched.shutdown()
    text = "\n".join(r.getMessage() for r in caplog.records if r.name == "cozone.scheduler")
    assert f"任务 {st.id} 完成：完成：新下载 1" in text
    assert "调度器已停止" in text


def test_scheduler_logs_a_task_start(monkeypatch, fresh_appdata, caplog):
    monkeypatch.setattr(SM.Scheduler, "_run", lambda self, st: None)
    with caplog.at_level(logging.INFO, logger="cozone"):
        s = SM.Scheduler(lambda: (4, {}), lambda st: None)
        try:
            st = s.add(_spec())
            assert wait_for(lambda: st.status == RUNNING, 5)
        finally:
            s.shutdown()
    text = "\n".join(r.getMessage() for r in caplog.records if r.name == "cozone.scheduler")
    assert "调度器已启动" in text and f"开始任务 {st.id} 微博" in text


def test_app_log_file_receives_scheduler_lines(og_tmp, fresh_appdata, caplog):
    from cozone.core import logsetup

    logsetup.teardown_logging()
    path = logsetup.setup_logging(folder=og_tmp / "logs")
    try:
        s = SM.Scheduler(lambda: (0, {}), lambda st: None)
        s.shutdown()
        for h in logging.getLogger("cozone").handlers:
            h.flush()
        text = path.read_text("utf-8")
        assert "cozone.scheduler: 调度器已启动" in text and "调度器已停止" in text
    finally:
        logsetup.teardown_logging()


def test_settings_load_logs_corrections_and_health_logs_runs(fresh_appdata, og_tmp, caplog):
    (fresh_appdata / "settings.json").write_text(json.dumps({"max_tasks": "lots"}), "utf-8")
    with caplog.at_level(logging.INFO, logger="cozone"):
        SET.Settings.load()
        store = H.HealthStore(og_tmp / "health.json")
        store.add_run({"bilibili": H.ProbeResult(True, None, "ok", 1.0), "x": H.ProbeResult(False, "rate_limited", "429", 1.0)},
                      now=1.0, skipped=["weibo"])
    msgs = [r.getMessage() for r in caplog.records]
    assert any("settings.json：max_tasks = 'lots'" in m for m in msgs)
    assert any(m.startswith("设置已加载") for m in msgs)
    assert any("平台探测：哔哩哔哩 正常，X / Twitter 失败（限流）；因忙跳过 微博" == m for m in msgs), msgs
    assert any("X / Twitter 探针失败（限流）" in m for m in msgs)


# ====================================================================== S1: cookies.<p> with extra / bad fields
def test_settings_load_rebuilds_cookie_entries(fresh_appdata):
    (fresh_appdata / "settings.json").write_text(json.dumps({
        "cookies": {"instagram": {"mode": "auto", "modes": "x"},            # misspelt extra key
                    "x": {"mode": 5, "file": 3},                            # wrong types
                    "weibo": {"mode": "file", "file": "C:/nope.txt", "browser": "edge", "note": 1},
                    "threads": {"mode": "magic"}}}), "utf-8")
    s = SET.Settings.load()
    assert s.cookies["instagram"] == {"mode": "auto", "file": "", "browser": "firefox"}
    assert s.cookies["x"] == {"mode": "auto", "file": "", "browser": "firefox"}
    assert s.cookies["weibo"] == {"mode": "file", "file": "C:/nope.txt", "browser": "edge"}
    assert s.cookies["threads"]["mode"] == "auto"
    errs = "\n".join(s.load_errors)
    assert "cookies.instagram 含未知字段 modes" in errs and "cookies.x.mode = 5" in errs and "cookies.x.file = 3" in errs
    assert "cookies.weibo 含未知字段 note" in errs and "cookies.threads.mode = 'magic'" in errs
    for p in SET.PLATFORMS:
        SET.CookieChoice(**s.cookies[p])                                    # what core.cookies does: must not raise
        assert s.cookie_spec(p) is None or isinstance(s.cookie_spec(p), dict)
    from cozone.core.cookies import cookie_status

    assert cookie_status("instagram", s).state in ("none", "ok", "missing", "expired", "expiring", "malformed", "unknown")
    # cookie_choice() / cookie_spec() stay safe even when the dict is mangled at run time
    s.cookies["x"] = {"mode": "browser", "browser": "edge", "zzz": object()}
    assert s.cookie_choice("x").browser == "edge" and s.cookie_spec("x") == {"browser": "edge"}
    s.cookies["x"] = "junk"
    assert s.cookie_spec("x") is None


# ====================================================================== SE1 / SE2: proxy URL validation + fallback log
@pytest.mark.parametrize("url", [
    "http://host:0", "http://host:1080#", "http://host#frag", "http://user@host", "http://-", "http://.",
    "http://-host", "http://host-", "http://a b:1", "http://host:65536", "http://ho$t:1080",
])
def test_normalize_proxy_url_rejects_unusable_addresses(url):
    assert SET.normalize_proxy_url(url) is None


@pytest.mark.parametrize("url", [
    "http://host:1", "http://host:65535", "http://my-proxy.local:8080", "http://10.0.0.2:3128/",
    "socks5://user:pw@host:1080", "http://user:@host:1", "http://[::1]:1080", "https://h",
])
def test_normalize_proxy_url_accepts_real_addresses(url):
    assert SET.normalize_proxy_url(url) == url


def test_proxy_for_logs_the_fallback_from_an_invalid_custom_proxy_once(monkeypatch, caplog):
    monkeypatch.setattr(SET, "system_proxy", lambda: "http://sys:1")
    SET._custom_warned.clear()
    s = SET.Settings()
    s.proxy_policy["x"] = "custom"
    s.proxy_custom["x"] = "http://host:0"
    with caplog.at_level(logging.WARNING, logger="cozone"):
        assert s.proxy_for("x") == "http://sys:1" and s.proxy_for("x") == "http://sys:1"
    warns = [r.getMessage() for r in caplog.records if r.name == "cozone.settings"]
    assert warns == ["x 的自定义代理地址无效（'http://host:0'），已改为跟随全局代理"], "logged once, not per call"
    caplog.clear()
    s.proxy_custom["x"] = "http://good:1"
    with caplog.at_level(logging.WARNING, logger="cozone"):
        assert s.proxy_for("x") == "http://good:1"
    assert not [r for r in caplog.records if r.name == "cozone.settings"]


# ====================================================================== SB1: hand-edited subscriptions.json
def test_subscription_from_dict_normalises_numbers_and_backoff_never_raises():
    base = {"url": "https://x.com/NASA", "platform": "x", "ident": "NASA"}
    sub = SB.Subscription.from_dict(dict(base, last_run="abc", added=None, last_new="7", fail_streak=3, last_ok=False))
    assert (sub.last_run, sub.added, sub.last_new, sub.fail_streak) == (0.0, 0.0, 7, 3)
    assert SB.sub_backoff_active(sub, now=1_800_000_000.0) is False, "last_run unknown -> treated as long ago"
    sub2 = SB.Subscription.from_dict(dict(base, last_run="1000", fail_streak="2", last_ok=0))
    assert sub2.last_run == 1000.0 and SB.sub_backoff_active(sub2, now=1_100.0) is True
    odd = SB.Subscription.from_dict(dict(base, last_run=True, added=-5, last_new=float("nan"), name=None, kind=None))
    assert (odd.last_run, odd.added, odd.last_new, odd.name, odd.kind) == (0.0, 0.0, 0, "", "profile")
    # an object with a junk attribute at run time is tolerated as well
    sub.last_run = "later"
    sub.fail_streak, sub.last_ok = 4, False
    assert SB.sub_backoff_active(sub) is False


def test_store_load_keeps_other_subscriptions_when_one_entry_is_junk(og_tmp):
    f = og_tmp / "subs.json"
    f.write_text(json.dumps([{"url": "https://x.com/NASA", "platform": "x", "ident": "NASA", "last_run": "abc"},
                             "junk", {"url": "https://www.instagram.com/nasa/", "platform": "instagram", "ident": "nasa"}]),
                 "utf-8")
    store = SB.SubscriptionStore.load(f)
    assert [s.ident for s in store.items] == ["NASA", "nasa"]
    assert all(not SB.sub_backoff_active(s) for s in store.items)


# ====================================================================== H1 / H3: health probe scheduling
def test_busy_platforms_never_delay_the_free_ones_and_are_recorded_as_skipped(og_tmp, monkeypatch):
    monkeypatch.setattr(H, "BUSY_POLL", 0.05)
    order: list[tuple[str, float]] = []
    t0 = time.monotonic()
    free_at = t0 + 0.4

    def can_start(p: str) -> bool:
        if p == "x":
            return False                              # a long X task runs all day
        if p == "weibo":
            return time.monotonic() >= free_at       # busy for a moment
        return True

    def runner(spec, timeout, job=None, on_proc=None):
        order.append((spec.platform, time.monotonic() - t0))
        time.sleep(0.1)
        return H.ProbeResult(True, None, "ok", time.time(), 0.1)

    probe = H.HealthProbe(can_start=can_start, runner=runner, parallel=2, busy_wait=1.0, out_dir=str(og_tmp / "pt"))
    seen: list = []
    res = probe.run(["x", "weibo", "bilibili", "douyin", "threads"], progress=lambda p, r: seen.append((p, r is None)))
    total = time.monotonic() - t0
    assert set(res) == {"weibo", "bilibili", "douyin", "threads"} and probe.skipped == ["x"]
    started = dict(order)
    assert started["bilibili"] < 0.3 and started["douyin"] < 0.3, "free platforms start at once, no busy wait first"
    assert 0.35 <= started["weibo"] < 0.9, "the busy one follows as soon as it is free"
    assert total < 1.8, f"the whole run ends shortly after the busy budget (1 s), took {total:.2f}s"
    assert ("x", True) in seen and ("weibo", False) in seen
    # skipped platforms are persisted with the run and readable afterwards
    store = H.HealthStore(og_tmp / "health.json")
    store.add_run(res, now=10.0, skipped=probe.skipped)
    assert store.last_skipped() == ["x"]
    data = json.loads((og_tmp / "health.json").read_text("utf-8"))
    assert data["runs"][-1]["skipped"] == ["x"]
    back = H.HealthStore.load(og_tmp / "health.json")
    assert back.last_skipped() == ["x"] and back.latest()["weibo"].ok
    assert store.add_run({}, now=11.0, skipped=["x"]) == [] and len(store.runs) == 1, "nothing probed: not recorded"


def test_busy_wait_default_is_short_and_old_health_json_loads_without_skipped(og_tmp):
    assert H.BUSY_WAIT <= 120.0
    f = og_tmp / "health.json"
    f.write_text(json.dumps({"runs": [{"at": 5.0, "results": {"x": {"ok": True, "kind": None, "msg": "", "at": 5.0,
                                                                     "elapsed": 1.0}}}], "notified": {}}), "utf-8")
    store = H.HealthStore.load(f)
    assert store.last_skipped() == [] and store.latest()["x"].ok


def test_cancel_during_the_busy_wait_reports_nothing(og_tmp, monkeypatch):
    monkeypatch.setattr(H, "BUSY_POLL", 0.05)
    probe = H.HealthProbe(can_start=lambda p: False, runner=lambda *a, **k: H.ProbeResult(True), busy_wait=30,
                          out_dir=str(og_tmp / "pt"))
    out: dict = {}
    t = threading.Thread(target=lambda: out.setdefault("res", probe.run(["x", "weibo"])), daemon=True)
    t.start()
    time.sleep(0.2)
    probe.cancel()
    t.join(5)
    assert not t.is_alive() and out["res"] == {} and probe.skipped == []


def test_each_probe_run_uses_its_own_sub_directory_and_cleans_only_that(og_tmp):
    """C5 hand-off: probes write into probe_tmp/<run-id>/; finishing one run never removes another run's
    directory, and the root is dropped only once it is empty."""
    root = og_tmp / "probe_tmp"
    seen: dict[str, str] = {}
    gate = threading.Event()

    def slow_runner(spec, timeout, job=None, on_proc=None):
        seen[spec.platform] = spec.out_dir
        gate.wait(5)
        return H.ProbeResult(True, None, "ok", time.time(), 0.1)

    a = H.HealthProbe(runner=slow_runner, out_dir=str(root))
    t = threading.Thread(target=lambda: a.run(["x"]), daemon=True)
    t.start()
    assert wait_for(lambda: "x" in seen, 5)
    run_a = root / a._run_dir.name
    assert run_a.is_dir() and run_a.parent == root and run_a.name.startswith("run-")
    # a second run while the first one is still probing: a different sub-directory
    b = H.HealthProbe(runner=lambda spec, timeout, job=None, on_proc=None: (seen.__setitem__("b", spec.out_dir),
                                                                           H.ProbeResult(True))[1], out_dir=str(root))
    (run_a / "leftover.jpg").write_bytes(b"x")                     # what an engine ignoring dry_run would leave
    b.run(["weibo"])
    run_b = root / seen["b"].rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
    assert run_b != run_a and not run_b.exists(), "b cleaned its own directory ..."
    assert run_a.is_dir() and (run_a / "leftover.jpg").exists(), "... and left a's alone; the root stays"
    gate.set()
    t.join(5)
    assert not run_a.exists() and not root.exists(), "the last run also removes the then empty root"
    assert len({H.new_run_id() for _ in range(50)}) == 50
    # the start-up form (no argument) still clears the whole root; probe_spec's default is the root itself
    root.mkdir()
    (root / "run-old").mkdir()
    H.cleanup_probe_dir(root)
    assert not root.exists()


def test_due_treats_a_future_last_run_as_never():
    now = 1_800_000_000.0
    assert H.due(now, now + 86400, now - 1000) is True, "clock set back / foreign health.json: probe now"
    assert H.due(now, now + 1, now - 1000) is True
    assert H.due(now, now - 3600, now - 1000) is False
    assert H.due(now, "junk", now - 1000) is True
