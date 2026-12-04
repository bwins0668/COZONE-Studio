"""v0.14 G1: YouTube channels and playlists, offline - yt-dlp's real lazy listing (``extract_info(process=False)``)
with ``YoutubeTabIE._real_extract`` replaced by a ``playlist_result`` of lazy pages (tests/yt_local.py), the real
worker, the real listing markers (common.finish_listing / ListDepth).

Covered:
* the three tabs of a channel, each with its own 「连续已有」 streak and 「最多 N 条」;
* a run that finds nothing new asks for one page per tab and extracts no video;
* a 429 on page k cuts the listing (depth on the marker, YouTube cools down an hour, what was saved stays) and the
  next run fills the gap; a page without continuation data (``youtube:raise_incomplete_data``) is a cut too;
* a paging loop is a cut the first time, and the end when the next run loops at the same place after the same video;
* live / upcoming videos wait for a later update; members-only ones are recorded and never asked again;
* retitled and deleted videos are known by their id;
* a date range skips what is surely outside it without a request (yt-dlp's approximate dates), the video's own date
  decides the rest;
* playlists live in their owner's folder by their list id (an album by its own id);
* a failed video goes into the marker as its og_id; the wait between the videos of a listing run.
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

import yt_local as YT
from cozone.core.models import TaskOptions
from cozone.engines import common
from cozone.engines import youtube_engine as YE
from cozone.engines import yt_listing as YL

CH = YT.World.CHANNEL


@pytest.fixture
def world(monkeypatch, og_tmp, fresh_appdata):
    w = YT.World(monkeypatch, og_tmp)
    yield w
    w.close()


def marker(folder: Path) -> dict:
    return common.IncompleteMarker(folder).read()


def oks(r: YT.Result) -> list[str]:
    return [YL.Ledger.token_of(Path(p).name) for _, p, _ in r.files("ok")]


def tok(vid: str) -> str:
    return common.og_id(vid)


# ====================================================================== tabs, streaks, the request count
def test_a_channel_lists_its_three_tabs_each_with_its_own_limit(world):
    vids, streams, shorts = YT.ids(5, "v"), YT.ids(3, "s"), YT.ids(4, "h")
    world.videos(vids + streams + shorts)
    world.channel({"videos": vids, "streams": streams, "shorts": shorts}, page=2)
    r = world.run(CH, max_items=2)
    assert oks(r) == [tok(v) for v in (vids[:2] + streams[:2] + shorts[:2])], r.files()
    assert world.fake.calls == vids[:2] + streams[:2] + shorts[:2] and not r.errors
    assert {Path(p).parent for _, p, _ in r.files("ok")} == {world.folder()}
    assert len(world.waits) == 5 and all(10.0 <= w <= 20.0 for w in world.waits), world.waits
    assert world.fake.listing_args and all(a == ["true"] for a in world.fake.listing_args)
    assert r.done["incomplete"] is False


def test_no_new_videos_costs_one_page_per_tab_and_no_extraction(world):
    vids, streams, shorts = YT.ids(12, "v"), YT.ids(4, "s"), YT.ids(6, "h")
    world.videos(vids + streams + shorts)
    world.channel({"videos": vids, "streams": streams, "shorts": shorts}, page=5)
    first = world.run(CH)
    assert len(first.files("ok")) == 22 and not first.errors
    world.fake.calls.clear()
    world.fake.pages = 0
    world.waits.clear()
    again = world.run(CH, stop_on_existing=3)
    assert world.fake.pages <= 3 and world.fake.calls == [], (world.fake.pages, world.fake.page_log)
    assert len(again.files("skip")) == 9 and not again.files("ok") and not again.errors      # 3 per tab
    assert world.waits == [] and not marker(world.folder())
    assert any("增量更新：「视频」连续 3 个都已下载过，停止获取更早的" in m for m in again.logs()), again.logs()
    assert any("增量更新：「Shorts」连续 3 个都已下载过" in m for m in again.logs()), again.logs()


def test_a_tab_link_lists_that_tab_only(world):
    shorts = YT.ids(3, "h")
    world.videos(shorts + YT.ids(2, "v"))
    world.channel({"videos": YT.ids(2, "v"), "shorts": shorts})
    r = world.run(CH + "/shorts")
    assert oks(r) == [tok(v) for v in shorts] and world.fake.calls == shorts


def test_a_channel_without_that_tab(world):
    from yt_dlp.utils import ExtractorError

    world.fake.listings["/@test/shorts"] = ExtractorError("[youtube:tab] @test: This channel does not have a shorts "
                                                          "tab", expected=True)
    r = world.run(CH + "/shorts")
    assert [e["msg"] for e in r.errors] == [YE.NO_TAB.format(label="Shorts")] and r.errors[0]["kind"] == "permanent"


# ====================================================================== cuts
def test_a_429_on_page_k_cuts_and_cools_youtube_down_for_an_hour(world, monkeypatch):
    vids = YT.ids(13, "v")
    world.videos(vids)
    pages = YT.chunk([YT.entry(v) for v in vids[:10]], 5) + [YT.Page(error=YT.http_error(429))]
    world.channel({"videos": YT.Listed(pages)})
    r = world.run(CH + "/videos", stop_on_existing=3)
    assert oks(r) == [tok(v) for v in vids[:10]] and not r.errors and r.done["incomplete"] is True
    cut = r.of("rate_limited")
    assert len(cut) == 1 and cut[0]["wait"] == 3600.0 and cut[0]["cut"] is True
    m = marker(world.folder())
    assert m["kind"] == common.INTERRUPTED, m
    assert m["reason"].startswith("rate_limited: YouTube 列表获取中断（视频 约第 10 个"), m["reason"]
    # the forced full scan of the next run gets as far again: the marker records how deep (a v0.12 round)
    monkeypatch.setattr(common, "clock", lambda: time.time() + 7 * 3600)    # (a round counts after ROUND_GAP)
    again = world.run(CH + "/videos", stop_on_existing=3)
    assert not again.files("ok") and len(again.files("skip")) == 10 and world.fake.calls == vids[:10]
    assert marker(world.folder())["depth"] == 10, marker(world.folder())
    # the run after that goes past the cut
    world.channel({"videos": YT.Listed(YT.chunk([YT.entry(v) for v in vids], 5))})
    world.fake.calls.clear()
    nxt = world.run(CH + "/videos", stop_on_existing=3)
    assert oks(nxt) == [tok(v) for v in vids[10:]] and world.fake.calls == vids[10:]
    assert any("上次扫描未完整" in m for m in nxt.logs("warn")), nxt.logs("warn")
    assert not marker(world.folder()) and nxt.done["incomplete"] is False


def test_a_429_before_anything_was_saved_fails_rate_limited(world):
    world.fake.listings["/@test/videos"] = YT.http_error(429)
    r = world.run(CH + "/videos")
    assert len(r.errors) == 1 and r.errors[0]["kind"] == "rate_limited" and not r.errors[0]["need_login"]
    # (nothing was listed, so nothing was cut: the task fails rate limited and the scheduler cools YouTube down)
    assert r.of("rate_limited") == [] and "1 小时内不再启动 YouTube 的新任务" in r.errors[0]["msg"]


def test_a_page_without_continuation_data_is_a_cut_and_the_next_run_resumes(world):
    vids = YT.ids(9, "v")
    world.videos(vids)
    pages = YT.chunk([YT.entry(v) for v in vids[:4]], 4) + [YT.Page(error=YT.incomplete_error())]
    world.channel({"videos": YT.Listed(pages)})
    r = world.run(CH + "/videos", stop_on_existing=0)
    assert oks(r) == [tok(v) for v in vids[:4]] and not r.of("rate_limited") and r.done["incomplete"]
    m = marker(world.folder())
    assert m["kind"] == common.INTERRUPTED and "YouTube 列表数据不完整（视频 约第 4 个）" in m["reason"], m
    world.channel({"videos": YT.Listed(YT.chunk([YT.entry(v) for v in vids], 4))})
    nxt = world.run(CH + "/videos", stop_on_existing=2)
    assert oks(nxt) == [tok(v) for v in vids[4:]] and not marker(world.folder())


def test_another_tab_still_lists_when_one_is_cut(world):
    vids, shorts = YT.ids(4, "v"), YT.ids(2, "h")
    world.videos(vids + shorts)
    pages = YT.chunk([YT.entry(v) for v in vids[:2]], 2) + [YT.Page(error=YT.incomplete_error())]
    world.channel({"videos": YT.Listed(pages), "shorts": shorts})
    r = world.run(CH)
    assert oks(r) == [tok(v) for v in vids[:2] + shorts] and r.done["incomplete"]


def test_a_paging_loop_is_a_cut_once_and_the_end_when_it_repeats(world):
    vids = YT.ids(6, "v")
    world.videos(vids)
    looping = YT.chunk([YT.entry(v) for v in vids[:5]], 5) + [YT.Page(loop=True)]
    world.channel({"videos": YT.Listed(looping)})
    r = world.run(CH + "/videos", stop_on_existing=3)
    assert len(r.files("ok")) == 5 and r.done["incomplete"]
    note = YL.loop_note("视频", 5, vids[4])
    assert note in marker(world.folder())["reason"]
    # the forced full scan loops at the same depth after the same video: the real end
    again = world.run(CH + "/videos", stop_on_existing=3)
    assert not again.files("ok") and not again.done["incomplete"] and not marker(world.folder())
    assert any("和上次停在同一处，认作已到末尾" in m for m in again.logs()), again.logs()
    assert world.fake.calls == vids[:5]


def test_a_loop_somewhere_else_is_a_cut_again(world):
    vids = YT.ids(8, "v")
    world.videos(vids)
    world.channel({"videos": YT.Listed(YT.chunk([YT.entry(v) for v in vids[:3]], 3) + [YT.Page(loop=True)])})
    world.run(CH + "/videos")
    world.channel({"videos": YT.Listed(YT.chunk([YT.entry(v) for v in vids[:6]], 3) + [YT.Page(loop=True)])})
    r = world.run(CH + "/videos")
    assert oks(r) == [tok(v) for v in vids[3:6]] and r.done["incomplete"]
    assert YL.loop_note("视频", 6, vids[5]) in marker(world.folder())["reason"]


# ====================================================================== what is skipped
def test_live_and_upcoming_wait_for_a_later_update_members_only_is_recorded(world):
    v = YT.ids(5, "v")
    world.videos(v)
    from yt_dlp.utils import ExtractorError

    world.fake.videos[v[4]] = ExtractorError("Join this channel to get access to members-only content like this "
                                             "video, and other exclusive perks.", expected=True, video_id=v[4])
    listed = [YT.entry(v[0], live_status="is_live"), YT.entry(v[1], live_status="is_upcoming"),
              YT.entry(v[2], availability="subscriber_only"), YT.entry(v[3]), YT.entry(v[4])]
    world.channel({"videos": YT.Listed([listed])})
    r = world.run(CH + "/videos")
    assert oks(r) == [tok(v[3])] and world.fake.calls == [v[3], v[4]] and not r.errors
    skips = (world.folder() / ".og_ytskip.txt").read_text("utf-8").splitlines()
    day = time.strftime("%Y%m%d")                       # (v0.14 review youtube-8: dated, asked again after 7 days)
    assert skips == [f"{v[2]} members {day}", f"{v[4]} members {day}"]
    text = r.text()
    assert "跳过：正在直播" in text and "跳过：首映 / 直播还没开始" in text
    assert text.count("跳过：匿名无法下载（会员专享）") == 2
    # the next update: the live one ended, the premiere went public; the members-only ones are not asked again
    world.channel({"videos": YT.Listed([[YT.entry(x) for x in v]])})
    world.fake.calls.clear()
    nxt = world.run(CH + "/videos")
    assert sorted(oks(nxt)) == sorted([tok(v[0]), tok(v[1])]) and sorted(world.fake.calls) == sorted(v[:2])


def test_retitled_and_deleted_videos_are_known_by_their_id(world):
    v = YT.ids(3, "v")
    world.videos(v)
    world.channel({"videos": v})
    first = world.run(CH)
    files = {YL.Ledger.token_of(Path(p).name): Path(p) for _, p, _ in first.files("ok")}
    # one file renamed by hand (a retitled video keeps its old file), one deleted to the recycle bin from the library
    renamed = files[tok(v[0])].with_name(f"20240530_{tok(v[0])}_旧标题.mp4")
    files[tok(v[0])].rename(renamed)
    gone = files[tok(v[1])]
    (gone.parent / ".og_deleted.txt").write_text(f"{gone.name}\t2026-11-06 10:00\n", "utf-8")
    gone.unlink()
    world.fake.calls.clear()
    r = world.run(CH, stop_on_existing=0)
    assert not r.files("ok") and world.fake.calls == [] and len(r.files("skip")) == 3
    assert not (world.folder() / ".og_incomplete").exists()


# ====================================================================== dates
def test_a_date_range_skips_what_is_surely_outside_without_a_request(world):
    now = time.time()
    day = 86400

    def ts(days_ago: float) -> int:
        return int(now - days_ago * day)

    v = YT.ids(9, "d")
    lo, hi = common.day_str(ts(300)), common.day_str(ts(150))              # the range: 300 - 150 days ago
    world.videos(v)
    exact = {v[0]: ts(5), v[1]: ts(200), v[2]: ts(260), v[3]: ts(330)}     # what the videos themselves say
    for vid, t in exact.items():
        world.fake.videos[vid]["timestamp"] = t
    entries = [YT.entry(v[0], timestamp=ts(5)),        # surely newer: no request
               YT.entry(v[1], timestamp=ts(200)),      # inside: downloaded
               YT.entry(v[2], timestamp=ts(255)),      # inside by both
               YT.entry(v[3], timestamp=ts(320)),      # cannot tell (up to half its age newer): the video decides
               YT.entry(v[4], timestamp=ts(800)), YT.entry(v[5], timestamp=ts(900)),
               YT.entry(v[6], timestamp=ts(1000))]     # surely older x 3: stop paging
    pages = [entries, [YT.entry(v[7], timestamp=ts(1100)), YT.entry(v[8], timestamp=ts(1200))]]
    world.channel({"videos": YT.Listed(pages)})
    r = world.run(CH + "/videos", date_from=lo, date_to=hi)
    assert world.fake.calls == [v[1], v[2], v[3]], world.fake.calls
    assert sorted(oks(r)) == sorted([tok(v[1]), tok(v[2])]) and not r.errors
    assert r.total == 2                                    # (the one outside its own date is not counted)
    assert world.fake.page_log == [("", 0)]                # the next page was never asked for
    assert "日期过滤：「视频」已到达起始日期之前，停止获取更早的" in r.logs(), r.logs()


def test_coarse_dates_rule():
    now = 2_000_000_000.0
    day = 86400.0
    o = TaskOptions(date_from=common.day_str(now - 100 * day), date_to=common.day_str(now - 50 * day))
    assert YL.coarse_date(now - 2 * day, o, now) == 1              # surely newer
    assert YL.coarse_date(now - 60 * day, o, now) == 0
    assert YL.coarse_date(now - 120 * day, o, now) == 0            # could be 60 days ago
    assert YL.coarse_date(now - 40 * day, o, now) == 0             # 「1 month ago」 can be almost 2: inside
    assert YL.coarse_date(now - 300 * day, o, now) == -1           # surely older
    assert YL.coarse_date(None, o, now) == 0 and YL.coarse_date("junk", o, now) == 0


# ====================================================================== playlists, failures, pacing
def test_a_playlist_lives_in_its_owners_folder_by_its_list_id(world):
    v = YT.ids(3, "p")
    world.videos(v)
    lid = "PLog_list-0000000000000000000000"
    world.fake.listings[f"/playlist?list={lid}"] = YT.Listed([[YT.entry(x) for x in v]], title="我的列表",
                                                              meta={"id": lid})
    r = world.run(f"https://www.youtube.com/playlist?list={lid}")
    folder = world.folder() / "我的列表"
    assert {Path(p).parent for _, p, _ in r.files("ok")} == {folder}
    assert f"youtube:list:{lid}" in (folder / ".og_account").read_text("utf-8")
    assert world.waits and all(10.0 <= w <= 20.0 for w in world.waits)
    # retitled: the same folder
    world.fake.listings[f"/playlist?list={lid}"] = YT.Listed([[YT.entry(x) for x in v]], title="改名后的列表",
                                                              meta={"id": lid})
    again = world.run(f"https://www.youtube.com/playlist?list={lid}")
    assert {Path(p).parent for _, p, _ in again.files("skip")} == {folder}


def test_a_playlist_update_reaches_videos_added_at_its_end(world):
    """YouTube adds a playlist's new videos at its end: an update with 「只补新内容」 walks the whole list (videos that
    are there cost no request), as B站's 合集 / 列表 - a channel tab, newest first, stops at its streak instead."""
    v = YT.ids(14, "t")
    world.videos(v)
    lid = "PLog_tail-0000000000000000000000"
    url = f"https://www.youtube.com/playlist?list={lid}"
    world.fake.listings[f"/playlist?list={lid}"] = YT.Listed(YT.chunk([YT.entry(x) for x in v[:12]], 5),
                                                              title="追加的列表", meta={"id": lid})
    first = world.run(url, stop_on_existing=3)
    assert oks(first) == [tok(x) for x in v[:12]] and not first.errors
    world.fake.listings[f"/playlist?list={lid}"] = YT.Listed(YT.chunk([YT.entry(x) for x in v], 5),
                                                              title="追加的列表", meta={"id": lid})
    world.fake.calls.clear()
    nxt = world.run(url, stop_on_existing=3)
    assert oks(nxt) == [tok(x) for x in v[12:]] and world.fake.calls == v[12:], nxt.files()
    assert len(nxt.files("skip")) == 12 and not nxt.errors and not nxt.done["incomplete"]
    assert not any("增量更新" in m for m in nxt.logs())


def test_images_only_in_a_date_range_goes_by_the_videos_own_date(world):
    v = YT.ids(2, "c")
    world.videos(v)                                             # one a day older than the other
    world.gv.add("cover-jpg", b"\xff\xd8 cover")
    for x in v:
        world.fake.videos[x]["thumbnail"] = world.gv.url("cover-jpg", 0)
    world.channel({"videos": v})                                # (flat entries without a date: cannot tell)
    day = common.day_str(1717000000)
    r = world.run(CH + "/videos", videos=False, images=True, date_from=day, date_to=day)
    assert oks(r) == [tok(v[0])] and world.fake.calls == v, r.files()


def test_an_album_link_keeps_its_own_id(world):
    v = YT.ids(2, "m")
    world.videos(v)
    olak = "OLAK5uy_og00000000000000000000000000000"
    world.fake.listings[f"/playlist?list={olak}"] = YT.Listed([[YT.entry(x) for x in v]], title="专辑",
                                                               meta={"id": olak})
    world.fake.listings["/browse/MPREb_og0000000"] = lambda ie, url: ie.url_result(
        f"https://www.youtube.com/playlist?list={olak}", "YoutubeTab")
    r = world.run("https://music.youtube.com/browse/MPREb_og0000000")
    folder = Path(r.files("ok")[0][1]).parent
    assert "youtube:list:MPREb_og0000000" in (folder / ".og_account").read_text("utf-8")
    assert olak not in (folder / ".og_account").read_text("utf-8")


def test_a_failed_video_goes_into_the_marker_as_its_token(world):
    from yt_dlp.utils import ExtractorError

    v = YT.ids(3, "f")
    world.videos(v)
    keep = world.fake.videos[v[1]]
    world.fake.videos[v[1]] = ExtractorError("Something odd happened", expected=True, video_id=v[1])
    world.channel({"videos": v})
    r = world.run(CH + "/videos")
    assert ("fail", tok(v[1])) in [(s, p) for s, p, _ in r.files("fail")]
    assert marker(world.folder())["failed"] == [tok(v[1])]
    world.fake.videos[v[1]] = keep
    nxt = world.run(CH + "/videos", stop_on_existing=3)
    assert oks(nxt) == [tok(v[1])] and not marker(world.folder())


@pytest.mark.parametrize("pace, sleep, lo, hi", [("safe", 0, 10.0, 20.0), ("fast", 0, 3.0, 3.0),
                                                 ("fast", 25.0, 25.0, 25.0)])
def test_the_wait_between_the_videos_of_a_listing(world, pace, sleep, lo, hi):
    v = YT.ids(4, "w")
    world.videos(v)
    world.channel({"videos": v})
    world.run(CH, yt={"codec": "compat", "pace": pace}, sleep=sleep)
    assert len(world.waits) == 3 and all(lo <= w <= hi for w in world.waits), world.waits
