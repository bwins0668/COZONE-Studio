"""v0.14 G1: 「坏了就停」 - a YouTube change never leaves lower-quality files behind, offline.

yt-dlp warns per video when the JS challenges were not solved (``report_warning(..., video_id=id, only_once=True)``:
the id is in the dedup key, so every video's failure reaches the logger), and some parse failures look the way a
YouTube change fails.  Covered: such a video is neither saved nor recorded (.og_done.txt), whatever the signal - the
n / sig warnings, «Requested format is not available», «Only images are available», «Failed to extract any player
response», «Unable to extract yt initial data», a format list of the visionos client only (with refused player
requests: a block, not a change); a second one in a row, or none left to try, ends the task with the one TRANSIENT
error ``CHANGED`` (one first line: one error class); one odd video only fails itself; the known videos of a
subscription update are held back meanwhile, so such a task ends FAILED; three of them within 10 minutes make the
real Scheduler call ``apply_updates`` (a fake updater); the dry-run probe (core/health.run_probe and the probe link in
core/probe_urls.py) fails the same way.
"""
from __future__ import annotations

import pytest

import yt_local as YT
from cozone.core import health
from cozone.core import probe_urls
from cozone.core import scheduler as S
from cozone.core.task_state import error_class
from cozone.engines import youtube_engine as YE

WATCH = "https://www.youtube.com/watch?v={id}"
CH = YT.World.CHANNEL
HELP = ("Ensure you have a supported JavaScript runtime and challenge solver script distribution installed. Review "
        "any warnings presented before this message. For more details, refer to  https://github.com/yt-dlp/yt-dlp/wiki/"
        "EJS")
N_FAIL = f"n challenge solving failed: Some formats may be missing. {HELP}"
SIG_FAIL = f"Signature solving failed: Some formats may be missing. {HELP}"


@pytest.fixture
def world(monkeypatch, og_tmp, fresh_appdata):
    w = YT.World(monkeypatch, og_tmp)
    yield w
    w.close()


def broken(world, vid: str, how: str) -> None:
    """Make ``vid`` fail the way ``how`` names (the video's formats are fine otherwise)."""
    from yt_dlp.utils import ExtractorError

    if how in ("n", "sig"):
        world.fake.warnings[vid] = [N_FAIL if how == "n" else SIG_FAIL]
    elif how == "no-format":
        world.fake.videos[vid]["formats"] = [f for f in world.fake.videos[vid]["formats"] if f["vcodec"] == "none"]
        for f in world.fake.videos[vid]["formats"]:
            f["acodec"] = "none"                        # (nothing any selector takes)
    elif how == "images":
        world.fake.videos[vid] = ExtractorError("Only images are available for download. use --list-formats to see "
                                                "them", expected=True, video_id=vid)
    elif how == "player":
        world.fake.videos[vid] = ExtractorError("Failed to extract any player response", video_id=vid)
    elif how == "initial":
        world.fake.videos[vid] = ExtractorError("Unable to extract yt initial data", video_id=vid)
    elif how == "visionos":
        for f in world.fake.videos[vid]["formats"]:
            f["url"] = f["url"].replace("c=TVHTML5", "c=VISIONOS")


def done_ids(world) -> str:
    p = world.folder() / ".og_done.txt"
    return p.read_text("utf-8") if p.exists() else ""


HOWS = ["n", "sig", "no-format", "images", "player", "initial", "visionos"]


# ====================================================================== one video, two videos
@pytest.mark.parametrize("how", HOWS)
def test_a_pasted_video_that_looks_changed_ends_with_the_fixed_error(world, how):
    vid = "chg00000001"
    world.video(vid)
    broken(world, vid, how)
    r = world.run(WATCH.format(id=vid))
    assert len(r.errors) == 1, r.errors
    e = r.errors[0]
    assert e["kind"] == "transient" and e["msg"].splitlines()[0] == YE.CHANGED and not e["need_login"]
    assert not r.files("ok") and world.gv.gets() == [] and done_ids(world) == ""


def test_two_in_a_row_stop_the_listing_nothing_is_saved_or_recorded(world):
    v = YT.ids(5, "k")
    world.videos(v)
    broken(world, v[0], "n")
    broken(world, v[1], "sig")
    world.channel({"videos": v})
    r = world.run(CH + "/videos")
    assert [e["msg"].splitlines()[0] for e in r.errors] == [YE.CHANGED] and r.errors[0]["kind"] == "transient"
    assert world.fake.calls == v[:2] and not r.files() and world.gv.gets() == []
    assert done_ids(world) == "" and not (world.folder() / ".og_ytskip.txt").exists()


def test_one_odd_video_fails_by_itself(world):
    v = YT.ids(3, "o")
    world.videos(v)
    broken(world, v[0], "n")
    world.channel({"videos": v})
    r = world.run(CH + "/videos")
    assert not r.errors and len(r.files("ok")) == 2
    fails = r.files("fail")
    assert [p for _, p, _ in fails] == [v[0].replace("_", "~")] and YE.CHANGED_ONE in fails[0][2]
    assert v[0] not in done_ids(world) and v[1] in done_ids(world)


def test_a_change_with_no_video_left_to_try_ends_the_task(world):
    v = YT.ids(3, "l")
    world.videos(v)
    broken(world, v[2], "player")
    world.channel({"videos": v})
    r = world.run(CH + "/videos")
    assert len(r.files("ok")) == 2 and [e["msg"].splitlines()[0] for e in r.errors] == [YE.CHANGED]


def test_known_videos_are_held_back_so_an_update_ends_failed(world):
    v = YT.ids(6, "s")
    world.videos(v)
    world.channel({"videos": v[2:]})
    world.run(CH + "/videos")                                   # an earlier update downloaded v[2:]
    world.channel({"videos": v})                                # two new videos on top
    for x in v[:2]:
        broken(world, x, "n")
    r = world.run(CH + "/videos", stop_on_existing=3)
    assert [e["msg"].splitlines()[0] for e in r.errors] == [YE.CHANGED]
    assert r.files() == [] and r.done["ok"] == r.done["skip"] == 0              # (the scheduler: FAILED)
    # one new video that comes through: the held skips are told after all
    world.fake.warnings.clear()
    broken(world, v[0], "n")
    ok = world.run(CH + "/videos", stop_on_existing=3)
    assert not ok.errors and len(ok.files("ok")) == 1 and len(ok.files("skip")) == 3 and len(ok.files("fail")) == 1


def test_a_change_on_top_of_known_videos_reports_nothing_else(world):
    """One new video that looks changed, then videos that are there (the update's streak): no video came through, so
    the known ones' skips are held back and dropped - the update has no success and ends FAILED."""
    v = YT.ids(5, "h")
    world.videos(v)
    world.channel({"videos": v[1:]})
    world.run(CH + "/videos")                                   # an earlier update downloaded v[1:]
    world.channel({"videos": v})
    broken(world, v[0], "sig")
    world.fake.calls.clear()
    r = world.run(CH + "/videos", stop_on_existing=3)
    assert [e["msg"].splitlines()[0] for e in r.errors] == [YE.CHANGED] and world.fake.calls == [v[0]]
    assert r.files() == [] and r.done["ok"] == r.done["skip"] == 0, r.files()


def test_a_change_seen_while_resolving_a_refused_link_again_saves_nothing(world):
    """The link of a stream is refused halfway and the video is resolved once more (``fetch(refresh=)``); that
    extraction's JS challenges fail: nothing of that degraded result is used - the video is not saved, the task ends
    with the fixed error."""
    import itertools

    vid = "refchg00001"
    size = 3 * 1024 * 1024
    world.gv.add_size(f"{vid}-mux", size)
    n = itertools.count()

    def info(ie, url):
        k = next(n)
        if k:
            ie.report_warning(N_FAIL, video_id=vid, only_once=True)
        return YT.video_info(vid, [YT.fmt(world.gv, f"{vid}-mux", 18, vcodec="avc1.42001E", acodec="mp4a.40.2",
                                          width=640, height=360, tok=f"t{k + 1}")])

    world.fake.videos[vid] = info
    world.gv.cut(f"{vid}-mux", at=size // 2)                  # the first link stops working halfway
    r = world.run(WATCH.format(id=vid), chunks=1)
    assert [e["msg"].splitlines()[0] for e in r.errors] == [YE.CHANGED] and world.fake.calls == [vid, vid], r.errors
    assert not r.files("ok") and done_ids(world) == "" and not [g for g in world.gv.gets() if g[5] == "t2"]
    # (resolved again through MediaDownloader's refresh, not yt-dlp's own download)
    assert "下载地址失效，重新解析一次后接着下载" in r.text() and "改用 yt-dlp 下载" not in r.text(), r.text()


@pytest.mark.parametrize("how", ["n", "visionos"])
def test_images_only_saves_the_covers_when_the_formats_look_changed(world, how):
    """「仅图片」 takes no format, so formats that were not solved (or only the visionos client's) change nothing for
    it: the covers are saved and the run is no YouTube change; a refused player request still is a rate limit."""
    v = YT.ids(2, "i")
    world.videos(v)
    world.gv.add("cover-jpg", b"\xff\xd8 cover")
    for x in v:
        world.fake.videos[x]["thumbnail"] = world.gv.url("cover-jpg", 0)
        broken(world, x, how)
    world.channel({"videos": v})
    r = world.run(CH + "/videos", videos=False, images=True)
    assert not r.errors and len(r.files("ok")) == 2 and not r.files("fail"), (r.errors, r.files())
    assert all(p.endswith(".jpg") for _, p, _ in r.files("ok"))
    world.fake.warnings[v[0]] = ["Unable to download API page: HTTP Error 403: Forbidden (caused by <HTTPError 403>)"]
    for x in v:
        broken(world, x, "visionos")
    blocked = world.run(WATCH.format(id=v[0]), videos=False, images=True)
    assert [e["kind"] for e in blocked.errors] == ["rate_limited"]


def test_the_error_class_is_one_for_every_video():
    a = YE._Watch(None)
    a.pending = [("aaaaaaaaaaa", "n challenge solving failed", False)]
    b = YE._Watch(None)
    b.pending = [("bbbbbbbbbbb", "Requested format is not available", True), ("ccccccccccc", "x", False)]
    ea, eb = str(a.error()), str(b.error())
    assert ea.splitlines()[0] == eb.splitlines()[0] == YE.CHANGED and error_class(ea) == error_class(eb)
    assert a.error().kind.value == "transient"


def test_visionos_only_with_refused_player_requests_is_a_block(world):
    vid = "vision00001"
    world.video(vid)
    broken(world, vid, "visionos")
    world.fake.warnings[vid] = ["Unable to download API page: HTTP Error 403: Forbidden (caused by <HTTPError 403>)"]
    r = world.run(WATCH.format(id=vid))
    assert [e["kind"] for e in r.errors] == ["rate_limited"] and r.of("rate_limited") == []     # (the scheduler's hour)


def test_visionos_only_rule():
    assert YE.visionos_only([{"url": "https://r1.googlevideo.com/videoplayback?c=VISIONOS&itag=137"}])
    assert not YE.visionos_only([{"url": "https://x/videoplayback?c=VISIONOS"}, {"url": "https://x/v?c=TVHTML5"}])
    assert not YE.visionos_only([{"url": "http://127.0.0.1/v?itag=1"}]) and not YE.visionos_only([])


# ====================================================================== the automatic kernel update
def test_three_changed_tasks_within_ten_minutes_update_the_kernel(world, monkeypatch):
    YT.inprocess_workers(monkeypatch, S)
    v = ["upd00000001", "upd00000002", "upd00000003"]
    world.videos(v)
    for x in v:
        broken(world, x, "n")
    calls: list = []
    s = S.Scheduler(lambda: (4, {"youtube": 1}), lambda st: None, auto_retry=lambda: 0)
    s.last_update_time = lambda: 0.0
    s.check_updates = lambda: True
    s.apply_updates = lambda: calls.append(1) or {"yt_dlp": {"status": "updated", "version": "2026.11.1"},
                                                  "error": None}
    try:
        tasks = [s.add(world.spec(WATCH.format(id=x))) for x in v]
        assert YT.wait_until(lambda: calls and all(t.status == S.FAILED and t.auto_updated and not t.active
                                                   for t in tasks), 60), \
            [(t.status, t.auto_updated, t.message) for t in tasks]
        assert calls == [1]
        assert all(S.PLATFORM_FAIL_NOTE in t.message for t in tasks), [t.message for t in tasks]
        assert len({error_class(t.message.split("；")[0]) for t in tasks}) == 1
    finally:
        s.shutdown()


# ====================================================================== the daily probe
def test_the_probe_link_and_the_dry_run_probe(world, monkeypatch, og_tmp):
    assert probe_urls.PROBE_SINGLE["youtube"] == "https://www.youtube.com/watch?v=jNQXAC9IVRw"
    assert "youtube" in probe_urls.PLATFORMS and "youtube" not in probe_urls.PROBE_PROFILE
    YT.inprocess_workers(monkeypatch, S)
    vid = "jNQXAC9IVRw"
    world.video(vid, title="Me at the zoo", duration=19)
    spec = health.probe_spec("youtube", out_dir=str(og_tmp / "probe"))
    res = health.run_probe(spec, timeout=60)
    assert res.ok and res.kind is None, res
    assert world.gv.gets() == [] and not (og_tmp / "probe").exists()            # (dry run: nothing fetched)
    for how in ("n", "visionos"):
        world.video(vid)
        broken(world, vid, how)
        bad = health.run_probe(health.probe_spec("youtube", out_dir=str(og_tmp / "probe")), timeout=60)
        assert not bad.ok and bad.kind == "transient" and bad.msg == YE.CHANGED, (how, bad)
        world.fake.warnings.clear()
