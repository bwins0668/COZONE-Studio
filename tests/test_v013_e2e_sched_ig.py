"""v0.13 end to end through the real scheduler, S2: an Instagram profile cut by a 429 inside automatic subscription
batches.  An offscreen MainWindow (subscriptions, batches, notices) -> the real Scheduler (its loop thread, cooldowns,
throttle) -> the real worker (``core.worker.run_worker``, in this process through the scheduler's spawn / feed /
events seams: test_v012_e2e_local.InProcWorkers) -> the real ``InstagramEngine._profile`` against G2's fake Instagram
(test_meta_depth._IgClient, one per account) -> the real MediaDownloader (the images from the 127.0.0.1 site of
test_v012_e2e_local) -> the markers (G2's ListDepth, the v0.12 rounds) -> G4's cut wording and the batch notice.  One
fake clock drives the markers' rounds (``common.clock``) and the scheduler (cooldowns): a batch every 8 hours.

@author (60 posts, the grid refused with a 429 from post 40 on) and @other (5 posts) in one batch each time,
Instagram one task at a time (its default limit), 「只补新内容」 3:

* batch 1, the first download: @author is cut after 40 posts - DONE 「不完整」, his marker interrupted (all posts were
  new: no depth yet, the next run is a full scan); the cut cools Instagram down for 2 minutes
  (「平台限流：列表被截断，2 分钟内不再启动 Instagram 的新任务」 on the task line and in its log); @other waits queued
  with the cooldown text, never starts during it, and runs once it is over; nothing counts as a failure
* batches 2 and 3, 8 hours apart: forced full scans cut at the same place - the depth (40) is recorded, then a second
  round without getting deeper: the listing rests (a forced full scan every 7 days only); each cut cools Instagram again
  and @other waits again
* batch 4: the resting listing looks at the newest 3 posts only - no cut, no cooldown, @other runs at once
* 7 days later: the periodic full scan, cut at the same place again: resting again
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

import test_meta_depth as TMD
from cozone.core import scheduler as S
from cozone.core import worker
from cozone.core.scheduler import DONE, QUEUED
from cozone.core.settings import PLATFORMS, Settings
from cozone.engines import accounts, base, common
from cozone.engines import instagram_engine as ie
from cozone.engines.ig_api import RateLimited
from cozone.gui import main_window as mw
from cozone.gui import mw_subscriptions as MS
from cozone.gui.main_window import MainWindow
from test_v012_e2e_local import InProcWorkers, site  # noqa: F401  (site: the module's 127.0.0.1 media site fixture)
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

T0 = 1_800_000_000.0
HOURS = 3600
WALL, N_AUTHOR, N_OTHER = 40, 60, 5
CUT_TEXT = "平台限流：列表被截断，2 分钟内不再启动 Instagram 的新任务"
WAIT_TEXT = "平台限流，等待 120 秒"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def pump(pred, timeout: float = 60.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    QApplication.processEvents()
    return pred()


def log_text(st) -> str:
    return "\n".join(str(m) for _ts, _lv, m in st.logs)


class Account(TMD._IgClient):
    """G2's fake Instagram account (test_meta_depth._IgClient) for one user name: ``n`` posts newest first, one image
    each, the grid refused with a 429 from post ``wall`` on (None: never).  ``runs``: the posts each listing got."""

    def __init__(self, username: str, uid: str, n: int, wall: int | None = None):
        super().__init__(n + 1 if wall is None else wall, 0)
        self.username, self.uid, self.n = username, uid, n
        self.runs: list[int] = []

    def user_info(self, username):
        return {"username": self.username, "id": self.uid, "is_private": False}

    def code(self, k: int) -> str:
        return f"{self.username[:2].upper()}{k:04d}"

    def timeline(self, uid, url):
        listed = 0
        try:
            for k in range(self.n):
                if k >= self.wall:
                    raise RateLimited("HTTP 429")
                listed += 1
                self.asked += 1
                code = self.code(k)
                yield {"code": code, "taken_at": int(T0 - HOURS * k), "media_type": 1,
                       "image_versions2": {"candidates": [{"url": f"https://ig.invalid/{code}.jpg", "width": 9,
                                                           "height": 9}]}}
        finally:
            self.runs.append(listed)


class FakeInstagram:
    """What ``instagram_engine.IGClient(...)`` makes here: a client that answers for the accounts by name / id."""

    def __init__(self, *accounts: Account):
        self.by_name = {a.username: a for a in accounts}
        self.by_uid = {a.uid: a for a in accounts}

    def client(self, session, log=None, sleep=0.0, timeout=30.0):
        ig = self

        class Client:
            def user_info(self, username):
                a = ig.by_name.get(username)
                if a is None:
                    raise LookupError(username)
                return a.user_info(username)

            def timeline(self, uid, url):
                return ig.by_uid[uid].timeline(uid, url)

        return Client()


class Lines:
    """Every task line the scheduler reports (``on_change``, from any thread): (task id, status, message)."""

    def __init__(self, sched):
        self.seen: list[tuple[str, str, str]] = []
        self._lock = threading.Lock()
        real = sched.on_change

        def spy(st):
            with self._lock:
                self.seen.append((st.id, st.status, st.message))
            real(st)

        sched.on_change = spy

    def of(self, st) -> list[tuple[str, str]]:
        with self._lock:
            return [(s, m) for i, s, m in self.seen if i == st.id]


@pytest.fixture
def env(app, fresh_appdata, og_tmp, monkeypatch, site):  # noqa: F811 - (the imported media site fixture)
    """An offscreen MainWindow whose queue runs the real worker in this process; Instagram is ``FakeInstagram``, its
    images come from the 127.0.0.1 site; one fake clock (``env.clock["t"]``) for the markers and the scheduler."""
    accounts._reset_for_tests()
    monkeypatch.setattr(base, "DRY_RUN", False)
    base.set_ignore_deleted(False)
    workers = InProcWorkers()
    monkeypatch.setattr(S, "spawn_worker", workers.spawn)
    monkeypatch.setattr(S, "feed_spec", workers.feed)
    monkeypatch.setattr(S, "iter_events", workers.events)
    monkeypatch.setattr(S, "_kill_tree", workers.kill)
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    monkeypatch.setattr(S, "RETRY_DELAY", 0.05)                      # (the throttle's gap between two starts)
    clock = {"t": T0}
    monkeypatch.setattr(common, "clock", lambda: clock["t"])
    author = Account("author", "101", N_AUTHOR, wall=WALL)
    other = Account("other", "202", N_OTHER)
    ig = FakeInstagram(author, other)
    monkeypatch.setattr(ie, "IGClient", ig.client)
    monkeypatch.setattr(ie, "make_session", lambda spec, headers=None: site.session())
    site.hits.clear()
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = s.check_updates = s.health_probe = False
    s.sub_auto_hours = 0                     # (the batches are started by the test)
    s.stop_on_existing = 3
    s.captions = False
    s.auto_retry = 0
    s.min_free_gb = 0.0
    s.sleep = {p: 0.0 for p in PLATFORMS}
    s.tray_notify = True
    s.ig_pacing = {**s.ig_pacing, "mode": "off"}     # (v0.16 pacing has its own tests: test_v016_g2_scheduler.py)
    w = MainWindow(s)
    w.sched.clock = lambda: clock["t"]
    balloons: list = []
    w._tray_message = lambda title, text, force=False: balloons.append((title, text))
    lines = Lines(w.sched)
    yield SimpleNamespace(w=w, clock=clock, author=author, other=other, workers=workers, balloons=balloons,
                          lines=lines, out=Path(s.out_dir))
    w.hide()
    w._shutdown()
    for t in (w._save_timer, w._status_timer):
        t.stop()
    if w.library is not None:
        w.library.close()
    workers.join()
    accounts._reset_for_tests()


def settle(w, tasks, timeout: float = 60.0) -> None:
    ids = {t.id for t in tasks}

    def done() -> bool:
        return (all(not t.unfinished for t in tasks) and ids <= w._sub_done
                and not any(b.ids & ids for b in w._batch_list()))
    assert pump(done, timeout), [(t.spec.url, t.status, t.message) for t in tasks]
    idx = w._indexer
    if idx is not None:
        stable = [0]

        def quiet() -> bool:
            stable[0] = stable[0] + 1 if idx.idle() else 0
            return stable[0] >= 5
        pump(quiet, 20)


def marker(env) -> dict:
    return common.IncompleteMarker(env.out / "instagram" / "author").read()


def batch(env, subs, cut: bool) -> tuple:
    """One automatic batch of both subscriptions at ``env.clock``: @author runs first.  ``cut``: his listing is cut, so
    @other waits for the 2-minute cooldown - watched, then the clock jumps past it."""
    w = env.w
    before = set(w.sched.tasks)
    assert w.update_subscriptions(subs, auto=True) == (2, 0)
    ta, tb = [t for i, t in list(w.sched.tasks.items()) if i not in before]
    assert (ta.spec.url, tb.spec.url) == (subs[0].url, subs[1].url)
    assert pump(lambda: not ta.unfinished, 60), (ta.status, ta.message)
    if cut:
        now = env.clock["t"]
        assert w.sched.cooldown_until.get("instagram") == now + 120, (w.sched.cooldown_until, now)
        assert (S.RUNNING, CUT_TEXT) in env.lines.of(ta), "the task line says the listing was cut"
        assert ("warn", CUT_TEXT) in [(lv, m) for _, lv, m in ta.logs], log_text(ta)
        texts = [m for _, _, m in ta.logs] + [m for _, m in env.lines.of(ta)]
        assert not any("下载进程等待" in m or "限流等待至" in m for m in texts), "a cut is no wait in the worker"
        assert not pump(lambda: tb.status != QUEUED, 1.5), "the second Instagram task must not start during it"
        assert tb.message == WAIT_TEXT and env.workers.count(tb.id) == 0, tb.message
        assert "Instagram 限流中，120 秒后恢复" in w.sched.gate_text()
        env.clock["t"] = now + 121                    # the cooldown is over
        w.sched.poke()
    settle(w, [ta, tb])
    assert tb.status == DONE and not tb.incomplete and env.workers.count(tb.id) == 1, (tb.status, tb.message)
    if not cut:
        assert (QUEUED, WAIT_TEXT) not in env.lines.of(tb) and CUT_TEXT not in log_text(ta)
    return ta, tb


def no_failure(env, subs) -> None:
    for sub in subs:
        # (v0.16: a run whose listing was cut short is 「部分成功」 / incomplete - never a failure)
        outcome = (sub.last_outcome, sub.last_error_kind)
        assert sub.fail_streak == 0 and outcome in (("ok", ""), ("partial", "incomplete")), sub
    texts = [x for x in env.w.notices.texts() if x.startswith("订阅自动更新完成：")]
    assert texts and not any("失败" in x for x in texts), env.w.notices.texts()
    assert not any(t == MS.AUTO_FAIL_TITLE for t, _ in env.balloons), env.balloons


def test_s2_an_instagram_profile_cut_by_a_429_cools_the_batch_and_rests_after_two_rounds(env):
    w, author, other = env.w, env.author, env.other
    subs = [w.subs.add(f"https://www.instagram.com/{name}/")[0] for name in ("author", "other")]
    assert w.s.limits["instagram"] == 1, "Instagram one task at a time (the default)"
    folder = env.out / "instagram" / "author"

    # ---- batch 1: the first download, cut after 40 posts
    ta, tb = batch(env, subs, cut=True)
    assert ta.status == DONE and ta.incomplete and ta.message.startswith("不完整：完成：新下载 40"), ta.message
    assert author.runs == [WALL] and len([p for p in folder.iterdir() if p.suffix == ".jpg"]) == WALL
    assert "@author获取中断" in log_text(ta)
    st = marker(env)
    assert st["kind"] == common.INTERRUPTED and st["depth"] is None and st["stuck"] == 0, st
    assert common.IncompleteMarker(folder).forces_full_scan(False), "all posts were new: the next run scans everything"
    assert w.sched.throttle.get("instagram") == 1
    assert tb.message.startswith("完成：新下载 5") and other.runs == [N_OTHER]
    no_failure(env, subs)

    # ---- batch 2 (8 h later): a forced full scan cut at the same place - the depth is recorded
    env.clock["t"] = T0 + 8 * HOURS
    ta, tb = batch(env, subs, cut=True)
    assert ta.incomplete and author.runs[-1] == WALL, (ta.message, author.runs)
    assert "列表在约第 40 个作品处被截断：记下这个深度" in log_text(ta), log_text(ta)
    st = marker(env)
    assert (st["depth"], st["listed"], st["stuck"], st["recheck"]) == (WALL, WALL, 1, 0), st
    assert other.runs[-1] == 3, "@other: 「只补新内容」 stops at the third post it has"

    # ---- batch 3 (8 h later): the second round without getting deeper - the listing rests
    env.clock["t"] = T0 + 16 * HOURS
    ta, tb = batch(env, subs, cut=True)
    assert author.runs[-1] == WALL
    st = marker(env)
    assert st["stuck"] == common.STUCK_ROUNDS and st["recheck"] >= T0 + 16 * HOURS + 7 * 86400, st
    assert common._resting(st, env.clock["t"])
    # (「这个列表已连续 2 轮停在约第 40 个作品，下次完整扫描：<date>，其间的更新只补新内容」)
    assert common.REST_TAIL.format(**common._rest_args(st)) in log_text(ta), log_text(ta)
    recheck = st["recheck"]

    # ---- batch 4: resting - the newest posts only, no cut, no cooldown, @other right after it
    env.clock["t"] = T0 + 24 * HOURS
    ta, tb = batch(env, subs, cut=False)
    assert author.runs[-1] == 3 and "本次只补新内容" in log_text(ta), (author.runs, log_text(ta))
    assert ta.status == DONE and not ta.incomplete, ta.message
    assert marker(env)["recheck"] == recheck and common._resting(marker(env), env.clock["t"])

    # ---- 7 days later: the periodic full scan, cut at the same place again - resting again
    env.clock["t"] = recheck + 60
    ta, tb = batch(env, subs, cut=True)
    assert author.runs[-1] == WALL and "本次是定期的完整扫描" in log_text(ta), log_text(ta)
    st = marker(env)
    assert common._resting(st, env.clock["t"]) and st["recheck"] > recheck and st["depth"] == WALL, st
    assert author.runs == [WALL, WALL, WALL, 3, WALL], "full scans only on the first three batches and after 7 days"
    no_failure(env, subs)
    assert w.library.new_counts() == {subs[0].key: WALL, subs[1].key: N_OTHER}, "the first batch's posts are 「新」"
