"""v0.14 YouTube: the wait between videos holds across tasks (the shared pace record), offline.

A listing run (channel / playlist / subscription update) waits a random 10-20 s ('safe') or 3 s ('fast') before each
video: after its own previous video, and after the last video any YouTube task extracted - the record every YouTube
worker writes (``%APPDATA%\\OmniGrab\\cache\\yt_pace.json``) when an extraction starts and when it ends.  A pasted video
starts at once and is recorded.  The real Scheduler runs the real worker in this process
(``yt_local.inprocess_workers``) with the engine's clock faked (its waits move it on), except where two tasks run at
once (real time, short waits):

* a batch of three subscription updates with one new video each: 10-20 s between the extractions ('fast': 3 s), the
  wait said in the task line of the 2nd and 3rd update, none in the 1st;
* a pasted video between two updates starts at once; the update after it waits for the pace after the pasted video;
* two YouTube tasks at once (the user raised limits['youtube']) take turns: every extraction comes a pace after the one
  before, whichever task made it;
* a video another task extracts during a wait pushes that wait on; a run that extracts nothing never waits;
* a damaged, unreadable or future-dated record is ignored (and replaced by a good one, atomically); a recent one
  delays a run's first video by what is left of the pace.
"""
from __future__ import annotations

import json
import os
import threading
import time

import pytest

import yt_local as YT
from cozone.core import scheduler as S
from cozone.engines import youtube_engine as YE
from cozone.engines import yt_compat

WATCH = "https://www.youtube.com/watch?v={id}"
CH = YT.World.CHANNEL


@pytest.fixture
def world(monkeypatch, og_tmp, fresh_appdata):
    w = YT.World(monkeypatch, og_tmp)
    yield w
    w.close()


class Lines:
    """Every task line the scheduler reports: (task id, message)."""

    def __init__(self):
        self.seen: list[tuple[str, str]] = []
        self.lock = threading.Lock()

    def __call__(self, st) -> None:
        with self.lock:
            self.seen.append((st.id, st.message))

    def of(self, st) -> list[str]:
        with self.lock:
            return [m for i, m in self.seen if i == st.id]


@pytest.fixture
def sched(monkeypatch, world):
    YT.inprocess_workers(monkeypatch, S)
    monkeypatch.setattr(S, "RETRY_DELAY", 0.05)
    made = []

    def make(limit: int = 1):
        lines = Lines()
        s = S.Scheduler(lambda: (4, {"youtube": limit}), lines, auto_retry=lambda: 0)
        s.last_update_time = lambda: 0.0
        s.lines = lines
        made.append(s)
        return s

    yield make
    for s in made:
        s.shutdown()


def channels(world, n: int, per: int = 1, **video) -> list[tuple[str, list[str]]]:
    """``n`` channels (@pace0, @pace1 ...) with ``per`` videos each, never downloaded: (their /videos link, ids)."""
    out = []
    for k in range(n):
        name, uc = f"节奏频道{k}", ("UC" + f"pace{k}".ljust(22, "x"))
        vids = YT.ids(per, "abcdefgh"[k])
        world.videos(vids, channel=name, channel_id=uc, **video)
        url = f"https://www.youtube.com/@pace{k}/videos"
        listed = YT.Listed([[YT.entry(v) for v in vids]], title=f"{name} - Videos", webpage_url=url,
                           meta={"channel": name, "channel_id": uc, "uploader": name})
        world.fake.listings[f"/@pace{k}/videos"] = listed
        out.append((url, vids))
    return out


def stamps_of(world) -> dict:
    return {v: t for t, v in world.fake.stamps}


def done(tasks, timeout: float = 60.0) -> bool:
    return YT.wait_until(lambda: all(t.status in (S.DONE, S.FAILED) and t.proc is None for t in tasks), timeout)


# ====================================================================== across the tasks of a batch
@pytest.mark.parametrize("pace, lo, hi", [("safe", 10.0, 20.0), ("fast", 3.0, 3.0)])
def test_a_batch_of_updates_keeps_the_pace_across_its_tasks(world, sched, pace, lo, hi):
    world.fake_clock()
    links = channels(world, 3)
    s = sched()
    tasks = [s.add(world.spec(url, stop_on_existing=3, yt={"codec": "compat", "pace": pace}), priority=S.PRIORITY_AUTO)
             for url, _ in links]
    assert done(tasks), [(t.status, t.message) for t in tasks]
    assert all(t.status == S.DONE and t.ok == 1 for t in tasks), [(t.status, t.message) for t in tasks]
    assert [v for _, v in world.fake.stamps] == [vids[0] for _, vids in links]
    t = [ts for ts, _ in world.fake.stamps]
    gaps = [b - a for a, b in zip(t, t[1:], strict=False)]
    assert len(gaps) == 2 and all(lo <= g <= hi + 1e-6 for g in gaps), gaps
    assert not [m for _, _, m in tasks[0].logs if "防限流" in m], "the first update had nothing to wait for"
    for st in tasks[1:]:
        said = [m for m in s.lines.of(st) if m.startswith("YouTube 防限流：距上一个 YouTube 视频的请求不到")]
        assert said and said[0].endswith("秒后开始"), s.lines.of(st)


def test_a_pasted_video_starts_at_once_and_the_next_update_waits_for_it(world, sched):
    world.fake_clock()
    (a, va), (b, vb) = channels(world, 2)
    single = "pasted0001A"
    world.video(single)
    s = sched()
    tasks = [s.add(world.spec(a, stop_on_existing=3)), s.add(world.spec(WATCH.format(id=single))),
             s.add(world.spec(b, stop_on_existing=3))]
    assert done(tasks) and all(t.status == S.DONE for t in tasks), [(t.status, t.message) for t in tasks]
    at = stamps_of(world)
    assert at[single] == at[va[0]], "the pasted video waited for nothing"
    assert 10.0 <= at[vb[0]] - at[single] <= 20.0, (at, world.waits)
    assert not [m for _, _, m in tasks[1].logs if "防限流" in m]


def test_two_youtube_tasks_at_once_take_turns(world, sched, monkeypatch):
    """limits['youtube'] raised to 2: the two listings run at once and every extraction - whichever task makes it -
    comes a pace after the one before (the shared record is read again after each wait).  Real time, short waits:
    task A paces 0.3 s, task B 1.0 s (its request interval); 「仅图片」 so a video takes no download time."""
    monkeypatch.setattr(YE, "YT_PACE_WAIT", {"safe": (0.3, 0.3), "fast": (0.3, 0.3)})
    monkeypatch.setattr(YE, "_sleep", lambda secs: (world.waits.append(float(secs)), time.sleep(secs)))
    world.gv.add("cover-jpg", b"\xff\xd8 cover")
    cover = world.gv.url("cover-jpg", 0)
    (a, va), (b, vb) = channels(world, 2, per=4, thumbnail=cover)
    s = sched(limit=2)
    ta = s.add(world.spec(a, videos=False, images=True))
    assert YT.wait_until(lambda: world.fake.stamps, 20)
    tb = s.add(world.spec(b, videos=False, images=True, sleep=1.0))
    assert done([ta, tb]) and ta.status == tb.status == S.DONE, [(t.status, t.message) for t in (ta, tb)]
    assert tb.started < ta.ended, "the two ran at once"
    t = sorted(ts for ts, _ in world.fake.stamps)
    gaps = [round(y - x, 3) for x, y in zip(t, t[1:], strict=False)]
    assert len(t) == 8 and min(gaps) >= 0.25, (gaps, world.fake.stamps)
    assert any("另一个 YouTube 任务刚请求过视频" in m for _, _, m in tb.logs), [m for _, _, m in tb.logs]


# ====================================================================== the wait itself
def test_a_video_another_task_extracted_during_the_wait_pushes_it_on(world, monkeypatch):
    clock = world.fake_clock()
    monkeypatch.setattr(YE.random, "uniform", lambda lo, hi: 15.0)
    eng = world.engine(CH + "/videos", listing=True)
    try:
        eng.pace.mark()                                  # this run's previous video ended now
        eng._requested = 1

        def sleep(secs):
            world.waits.append(float(secs))
            if len(world.waits) == 1:                    # 7 s into the wait another worker extracts a video
                clock.sleep(7)
                eng.pace.path.write_text(json.dumps({"at": clock(), "pid": 1}), "utf-8")
                clock.sleep(secs - 7)
            else:
                clock.sleep(secs)

        monkeypatch.setattr(YE, "_sleep", sleep)
        t0 = clock()
        eng._pace()
        assert world.waits == [15.0, 7.0] and clock() - t0 == 22.0
    finally:
        eng.yr.close()


def test_a_run_that_extracts_nothing_never_waits(world):
    clock = world.fake_clock()
    v = YT.ids(3, "n")
    world.videos(v)
    world.channel({"videos": v})
    world.run(CH + "/videos")
    world.waits.clear()
    yt_compat.pace_file().write_text(json.dumps({"at": clock(), "pid": 1}), "utf-8")   # (another task: just now)
    r = world.run(CH + "/videos", stop_on_existing=3)
    assert not r.files("ok") and len(r.files("skip")) == 3 and world.waits == [] and world.fake.calls == v


@pytest.mark.parametrize("record", ["junk", "list", "string", "nan", "missing", "future", "empty", "huge", "deep"])
def test_a_damaged_or_future_record_is_ignored(world, record):
    clock = world.fake_clock()
    path = yt_compat.pace_file()
    path.write_text({"junk": "{not json", "list": "[1, 2]", "string": '"x"', "nan": '{"at": NaN}',
                     "missing": '{"pid": 1}', "future": json.dumps({"at": clock() + 3600, "pid": 1}),
                     "empty": "", "huge": '{"at": ' + "9" * 400 + "}", "deep": "[" * 100_000}[record], "utf-8")
    v = YT.ids(2, "j")
    world.videos(v)
    world.channel({"videos": v})
    r = world.run(CH + "/videos")
    assert len(r.files("ok")) == 2 and not r.errors
    assert len(world.waits) == 1 and 10.0 <= world.waits[0] <= 20.0, world.waits   # (only between its own videos)
    assert json.loads(path.read_text("utf-8")) == {"at": clock(), "pid": os.getpid()}, "replaced by a good one"
    assert not list(path.parent.glob("*.tmp")), "replaced atomically, nothing left behind"


def test_a_recent_record_delays_a_runs_first_video_by_what_is_left(world, monkeypatch):
    clock = world.fake_clock()
    monkeypatch.setattr(YE.random, "uniform", lambda lo, hi: 12.0)
    yt_compat.pace_file().write_text(json.dumps({"at": clock() - 4, "pid": 1}), "utf-8")
    v = YT.ids(2, "r")
    world.videos(v)
    world.channel({"videos": v})
    r = world.run(CH + "/videos")
    assert len(r.files("ok")) == 2 and world.waits == [8.0, 12.0], world.waits
    assert "YouTube 防限流：距上一个 YouTube 视频的请求不到 12 秒，等待 8 秒后开始" in r.logs("info"), r.logs()


@pytest.mark.parametrize("refusals", [1, 3])
def test_a_record_another_worker_holds_open_is_tried_again(world, monkeypatch, refusals):
    """Windows refuses to replace a file another process has open at that very moment: the record is tried again
    (three times at most); given up, the record left is the other worker's and no temp file stays behind."""
    clock = world.fake_clock()
    path = yt_compat.pace_file()
    path.write_text(json.dumps({"at": clock() - 9, "pid": 1}), "utf-8")
    eng = world.engine(CH + "/videos", listing=True)
    real, refused = os.replace, []

    def replace(src, dst):
        if str(dst) == str(path) and len(refused) < refusals:
            refused.append(dst)
            raise PermissionError(13, "The process cannot access the file because it is being used by another process")
        return real(src, dst)

    try:
        monkeypatch.setattr(os, "replace", replace)
        eng.pace.mark()
        monkeypatch.setattr(os, "replace", real)
        want = {"at": clock(), "pid": os.getpid()} if refusals < 3 else {"at": clock() - 9, "pid": 1}
        assert len(refused) == refusals and json.loads(path.read_text("utf-8")) == want
        assert not list(path.parent.glob("*.tmp"))
    finally:
        monkeypatch.setattr(os, "replace", real)
        eng.yr.close()


def test_a_pasted_video_never_waits_and_is_recorded(world):
    clock = world.fake_clock()
    yt_compat.pace_file().write_text(json.dumps({"at": clock(), "pid": 1}), "utf-8")
    world.video("pasted0002B")
    clock.sleep(1)
    r = world.run(WATCH.format(id="pasted0002B"))
    assert len(r.files("ok")) == 1 and world.waits == []
    assert json.loads(yt_compat.pace_file().read_text("utf-8")) == {"at": clock(), "pid": os.getpid()}
