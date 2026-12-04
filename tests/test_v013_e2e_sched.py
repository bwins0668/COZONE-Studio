"""v0.13 end to end through the real scheduler, S1: B站 图文 refused or cancelled inside an automatic subscription
batch.  The app's own chain - an offscreen MainWindow (subscriptions, batches, notices) -> the real Scheduler (its loop
thread, cooldowns, throttle) -> the ``--worker`` subprocesses it starts -> the B站 engine (G1's 图文 phase, G4's cut
wording) -> markers / .og_opus.txt / the shared quota -> the library - on the fake B站 of tests/test_v012_e2e_sites.py
(harness: test_v012_e2e_folders.World; the worker child: tests/test_v013_e2e_sched_sites.py, the same fakes plus a
hold inside the 图文 phase).  The scheduler's clock is a fake one (real time + an offset), so a 2-minute cooldown keeps
its words and ends when the test says so.

* S1a two B站 subscriptions of one batch, B站 one task at a time.  The first UP主's 图文 phase is refused (412) after
  his videos settled: his task ends DONE - not 「不完整」, no error -, his .og_incomplete is what the same batch leaves
  without 图文 (OG_BILI_OPUS=0, run first in a world of its own), B站 cools down for 2 minutes
  (「平台限流：列表被截断，2 分钟内不再启动 哔哩哔哩 的新任务」), the second task waits queued with the cooldown
  text and starts only once the cooldown is over, the day's backfill is stopped (the quota file: the second UP主 asks
  for no older 图文), no subscription records a failure and the batch notice reports none
* S1b a run with a new video, interrupted inside its 图文 phase after the newest new 图文 was saved - 取消 in the window
  (then the next update), 暂停 (then 继续), or the app's exit (then a start that restores tasks.json and 继续队列): the
  folder's marker is what it was, the task is not 「中断」 (no full scan of the videos next time), and the next attempt
  asks for exactly the 图文 the interruption left unfinished
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

import test_v012_e2e_sites as SITES
import test_v013_e2e_sched_sites as CHILD
from cozone.core import scheduler as S
from cozone.core.scheduler import CANCELED, DONE, PAUSED, QUEUED
from cozone.engines import accounts, bili_opus, common
from cozone.engines import bilibili_engine as BLE
from cozone.gui import mw_subscriptions as MS
from test_v012_e2e_folders import World, log_text, media
from tests import qt_helpers

MID_A, UP_A = "528182630", "叨叨冯聊音乐"
MID_B, UP_B = "3001", "第二位UP主"
CUT_TEXT = "平台限流：列表被截断，2 分钟内不再启动 哔哩哔哩 的新任务"     # (G4's wording; 哔哩哔哩 is B站's label)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


class Clock:
    """The scheduler's clock: real time plus ``offset`` (a jump ends a platform's cooldown at once)."""

    def __init__(self):
        self.offset = 0.0

    def __call__(self) -> float:
        return time.time() + self.offset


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


def no_wait_words(st, lines: Lines) -> None:
    """A cut is no rate-limit wait inside the worker: none of 「下载进程等待…」 / 「限流等待至…」 (G4's wording)."""
    texts = [m for _, _, m in st.logs] + [m for _, m in lines.of(st)]
    assert not any("下载进程等待" in m or "限流等待至" in m for m in texts), texts


def make_world(root: Path, appdata: Path, monkeypatch) -> World:
    """A World (offscreen MainWindow, real scheduler, real worker subprocesses) under ``root``; its workers are
    CHILD's (the fake sites + the 图文 hold)."""
    root.mkdir(parents=True, exist_ok=True)
    wd = World(root, appdata, monkeypatch)
    monkeypatch.setattr(S, "worker_command", lambda: (CHILD.worker_command(), None))
    return wd


@pytest.fixture()
def world(app, fresh_appdata, og_tmp, monkeypatch):
    accounts._reset_for_tests()
    wd = make_world(og_tmp / "main", fresh_appdata, monkeypatch)
    yield wd
    wd.stop()
    wd.no_network()
    accounts._reset_for_tests()


def pump(pred, timeout: float = 60.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    QApplication.processEvents()
    return pred()


def stem(post: dict) -> str:
    return f"{common.day_str(post['pubdate'])}_{post['id']}"


def video_name(v: dict) -> str:
    return f"{BLE._date(v['pubdate'])}_{v['bvid']}_{BLE.safe_name(v['title'], 60)}.mp4"


def marker(folder: Path) -> bytes | None:
    """The folder's .og_incomplete as bytes, None when there is none."""
    m = Path(folder) / common.INCOMPLETE_FILE
    return m.read_bytes() if m.exists() else None


def details(log: Path, since: int = 0) -> list[str]:
    """The ids of the 图文 detail requests all worker children sent (the fake site's request log), from line
    ``since`` on."""
    try:
        lines = log.read_text("utf-8").splitlines()[since:]
    except OSError:
        return []
    return [ln.split()[2] for ln in lines if len(ln.split()) >= 3 and ln.split()[1] == "detail"]


def log_lines(log: Path) -> int:
    try:
        return len(log.read_text("utf-8").splitlines())
    except OSError:
        return 0


def batch_site(site: SITES.Site, log: Path) -> tuple[list, list]:
    """UP A: 2 videos and 3 图文; UP B: 1 video and 2 图文; every 图文 request into ``log``."""
    site.bili_up(MID_A, UP_A, SITES.videos("s1a", 2))
    site.bili_up(MID_B, UP_B, SITES.videos("s1b", 1))
    a = site.bili_opus(MID_A, SITES.opus_posts("s1a", 3, pics=1))
    b = site.bili_opus(MID_B, SITES.opus_posts("s1b", 2, pics=1))
    site.data["bilibili"]["reqlog"] = str(log)
    site.save()
    return a, b


def subscribe_both(w) -> list:
    w.s.limits = dict(w.s.limits, bilibili=1)            # (B站 one task at a time: the second waits behind the first)
    return [w.subs.add(f"https://space.bilibili.com/{mid}")[0] for mid in (MID_A, MID_B)]


def batch_notice(w) -> str:
    texts = [x for x in w.notices.texts() if x.startswith("订阅自动更新完成：")]
    assert texts, w.notices.texts()
    return texts[-1]


def test_s1a_a_refused_opus_phase_in_a_batch_cools_bilibili_and_nothing_fails(app, fresh_appdata, og_tmp,
                                                                              monkeypatch):
    monkeypatch.setattr(S, "RETRY_DELAY", 0.05)          # (the throttle's gap between two starts: 25 ms)
    main_appdata = os.environ["APPDATA"]

    # ---- the same batch on the same site without 图文 (v0.12's way): what the video listings leave, and no cooldown
    monkeypatch.setenv("APPDATA", str(og_tmp / "base" / "appdata"))
    monkeypatch.setenv(bili_opus.ENV_SWITCH, "0")
    accounts._reset_for_tests()
    base = make_world(og_tmp / "base", og_tmp / "base" / "appdata" / "OmniGrab", monkeypatch)
    try:
        batch_site(base.site, og_tmp / "base" / "req.txt")
        w = base.start()
        tasks = base.update(subscribe_both(w), timeout=120)
        assert [t.status for t in tasks] == [DONE, DONE] and not any(t.incomplete for t in tasks)
        assert w.sched.cooldown_until == {} and w.sched.throttle == {}, "no 图文, no refusal"
        want = {name: marker(base.out / "bilibili" / name) for name in (UP_A, UP_B)}
        assert log_lines(og_tmp / "base" / "req.txt") == 0, "OG_BILI_OPUS=0: not one 图文 request"
    finally:
        base.stop()
        base.no_network()
        monkeypatch.delenv(bili_opus.ENV_SWITCH)
        monkeypatch.setenv("APPDATA", main_appdata)
        accounts._reset_for_tests()

    # ---- with 图文: the second 图文 detail of all workers (UP A's second) is refused
    world = make_world(og_tmp / "main", fresh_appdata, monkeypatch)
    try:
        log = og_tmp / "main" / "req.txt"
        posts_a, _posts_b = batch_site(world.site, log)
        world.site.data["bilibili"]["opus_refuse_at"] = [2]
        world.site.save()
        w = world.start()
        clock = Clock()
        w.sched.clock = clock
        lines = Lines(w.sched)
        sub_a, sub_b = subscribe_both(w)
        before = set(w.sched.tasks)
        assert w.update_subscriptions([sub_a, sub_b], auto=True) == (2, 0)
        ta, tb = [t for i, t in list(w.sched.tasks.items()) if i not in before]
        assert ta.spec.url == sub_a.url and tb.spec.url == sub_b.url
        assert pump(lambda: not ta.unfinished, 120), (ta.status, ta.message)
        cut_at = clock()

        # UP A: DONE - not 「不完整」, no error - with his videos and the 图文 before the refusal
        assert ta.status == DONE and not ta.incomplete and ta.error_kind == "", (ta.status, ta.message)
        assert ta.message.startswith("完成：新下载 3"), ta.message
        assert not [m for _, lv, m in ta.logs if lv == "error"], log_text(ta)
        assert ("warn", CUT_TEXT) in [(lv, m) for _, lv, m in ta.logs], log_text(ta)
        assert (S.RUNNING, CUT_TEXT) in lines.of(ta), "the task line says it too"
        no_wait_words(ta, lines)
        assert "B站风控拦截了图文请求" in log_text(ta) and "今天不再补更早的图文" in log_text(ta)
        folder_a = world.out / "bilibili" / UP_A
        assert f"{stem(posts_a[0])}_1.jpg" in media(folder_a) and f"{stem(posts_a[1])}_1.jpg" not in media(folder_a)
        # B站 cools down for 2 minutes (the throttle goes up), and the second task waits for it
        until = w.sched.cooldown_until.get("bilibili", 0.0)
        assert cut_at + 100 < until <= cut_at + 120, (until - cut_at)
        assert w.sched.throttle.get("bilibili") == 1
        assert not pump(lambda: tb.status != QUEUED, 3.0), "the second B站 task must not start during the cooldown"
        assert tb.started == 0 and tb.message.startswith("平台限流，等待 ") and tb.message.endswith(" 秒"), tb.message
        assert "哔哩哔哩 限流中" in w.sched.gate_text()
        # the cooldown is over -> it starts
        released = time.time()
        clock.offset += 121
        w.sched.poke()
        world.wait([ta, tb], 120)
        assert tb.status == DONE and not tb.incomplete and tb.started >= released, (tb.status, tb.message)
        assert media(world.out / "bilibili" / UP_B) == [video_name(v) for v in SITES.videos("s1b", 1)]

        # the markers are what the batch without 图文 left
        assert {name: marker(world.out / "bilibili" / name) for name in (UP_A, UP_B)} == want
        # one refusal stopped the day's backfill: the second UP主 asked for no older 图文
        quota = json.loads((world.appdir / bili_opus.QUOTA_FILE).read_text("utf-8"))
        assert quota["stopped"] is True, quota
        assert details(log) == [posts_a[0]["id"], posts_a[1]["id"]], details(log)
        # no subscription failed, and the batch notice says so
        for sub in (sub_a, sub_b):
            assert (sub.last_outcome, sub.fail_streak, sub.last_error_kind, sub.last_error) == ("ok", 0, "", ""), sub
        assert sub_a.last_new == 3 and sub_b.last_new == 1
        assert w.library.new_counts() == {sub_a.key: 3, sub_b.key: 1}, "the 图文 saved before the refusal is 「新」"
        text = batch_notice(w)
        assert text.startswith("订阅自动更新完成：2 个订阅，新增 4 个文件") and "失败" not in text, text
        titles = [t for t, _ in world.balloons]
        assert MS.AUTO_NEW_TITLE in titles and MS.AUTO_FAIL_TITLE not in titles, world.balloons
    finally:
        world.stop()
        world.no_network()
        accounts._reset_for_tests()


FULL_SCAN_NOTE = "上次运行被中断：本次忽略「只补新内容」做一次完整扫描"
MARKED_NOTE = "作者文件夹已记下「未完整」"


@pytest.mark.parametrize("how", ["cancel", "pause", "exit"])
def test_s1b_an_interruption_inside_the_opus_phase_keeps_the_marker_and_the_next_run_asks_only_for_the_rest(
        world, og_tmp, how):
    """``how``: 取消 in the window, then the next subscription update / 暂停, then 继续 of the same task / the app
    exits (tasks.json keeps the task), starts again and 继续队列 runs it."""
    site = world.site
    vids = site.bili_up(MID_A, UP_A, SITES.videos("s1c", 2))["videos"]
    old = site.bili_opus(MID_A, SITES.opus_posts("s1c", 2, pics=1))
    log = og_tmp / "main" / "req.txt"
    site.data["bilibili"]["reqlog"] = str(log)
    site.save()
    w = world.start()
    url = f"https://space.bilibili.com/{MID_A}"
    sub, _ = w.subs.add(url)
    (t1,) = world.update([sub])
    assert t1.status == DONE and not t1.incomplete, t1.message
    folder = world.out / "bilibili" / UP_A
    assert {f"{stem(p)}_1.jpg" for p in old} <= set(media(folder))
    was = marker(folder)

    # a new video and three new 图文; the detail of the second new one waits until the test lets it go
    new_v = SITES.videos("s1c", 1, start=2)
    site.data["bilibili"]["ups"][MID_A]["videos"] = new_v + vids
    new = SITES.opus_posts("s1c", 3, start=2, pics=1)                 # (newest first: new[0] is laid out first)
    site.data["bilibili"]["opus"][MID_A] = new + old
    hold = og_tmp / "main" / "hold"
    site.data["bilibili"]["hold_detail"] = {new[1]["id"]: str(hold)}
    site.save()
    before = set(w.sched.tasks)
    w.update_subscriptions([sub], auto=True)
    (t2,) = [t for i, t in list(w.sched.tasks.items()) if i not in before]
    first = folder / f"{stem(new[0])}_1.jpg"
    try:
        assert pump(lambda: Path(f"{hold}.waiting").exists() and first.exists(), 120), (t2.status, t2.message)
        assert (folder / video_name(new_v[0])).exists(), "the video part ended before the 图文 phase"
        if how == "cancel":
            assert w._cancel_tasks([t2]) == 1                        # 取消 in the window, inside the 图文 phase
            assert pump(lambda: not t2.unfinished and not any(t2.id in b.ids for b in w._batch_list()), 60)
            assert t2.status == CANCELED, (t2.status, t2.message)
        elif how == "pause":
            assert w._pause_tasks([t2]) == 1
            assert pump(lambda: t2.status == PAUSED and t2.proc is None, 60), (t2.status, t2.message)
        else:
            world.stop()                                             # the app exits: workers killed, tasks.json kept
    finally:
        hold.write_text("go", "utf-8")
    assert not t2.interrupted, "nothing of the listing is missing: no full scan next time"
    assert marker(folder) == was, f"{how} inside the 图文 phase marks nothing"
    assert MARKED_NOTE not in log_text(t2) and "将忽略「只补新内容」" not in log_text(t2), log_text(t2)

    # the next attempt: the video part as usual (no full scan), and only the 图文 the interruption left unfinished
    del site.data["bilibili"]["hold_detail"]
    site.save()
    n = log_lines(log)
    if how == "cancel":
        world.settle_index()
        (t3,) = world.update([sub])
    elif how == "pause":
        assert w._resume_tasks([t2]) == 1                            # 继续
        t3 = t2
        world.wait([t3], 120)
    else:
        world._pushed = 0                                            # (World counts the index pushes per window)
        w = world.start(restore_tasks=True)
        (t3,) = [t for t in w.sched.tasks.values() if t.id == t2.id]
        assert t3.status == QUEUED and not t3.interrupted and w.sched.paused, (t3.status, t3.interrupted)
        w._set_paused(False)                                         # 继续队列 (a visible start waits for it)
        world.wait([t3], 120)
    assert t3.status == DONE and not t3.incomplete, t3.message
    assert FULL_SCAN_NOTE not in log_text(t3), log_text(t3)
    assert details(log, n) == [new[1]["id"], new[2]["id"]], details(log, n)
    assert {f"{stem(p)}_1.jpg" for p in new + old} <= set(media(folder))
    assert (folder / video_name(new_v[0])).exists() and marker(folder) == was
    assert w.subs.find(url).last_outcome == "ok"
