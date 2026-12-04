"""v0.14 G1: what YouTube's errors mean to OmniGrab, text by text, offline.

The texts are built the way yt-dlp 2026.10.26 builds them (``_video.py`` 4070-4082: a reason that says 「sign in」
gets the extractor's own --cookies hint appended; 「try again later」 gets the session-rate-limit tail; a geo block
is a ``GeoRestrictedError`` with yt-dlp's VPN / proxy lines).  For each: the kind (``classify_text``), what a pasted
video ends with (the worker's error event - never need_login / need_verify), and what a listing does with it (a
recorded skip that is not asked again, a skip until a later update, a failed video with the proxy hint, or the
listing cut with YouTube cooled down for an hour).  The real Scheduler shows the hour: 「平台限流：列表被截断，1 小时内
不再启动 YouTube 的新任务」 for a cut listing, and no YouTube task starts meanwhile; a pasted video (or a listing that
never opened) ends RATE_LIMITED without any wait inside the worker, and the scheduler says 「平台限流：1 小时内不再启动
YouTube 的新任务」 / 「平台限流，1 小时后自动重试（n/N）：…」 and retries after the hour (``RATE_MIN_COOLDOWN``) - every
other platform keeps its 2-minute back-off and texts.
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

import yt_local as YT
from cozone.core import scheduler as S
from cozone.core import worker as WK
from cozone.engines import base
from cozone.engines import youtube_engine as YE

WATCH = "https://www.youtube.com/watch?v={id}"
CH = YT.World.CHANNEL


@pytest.fixture
def world(monkeypatch, og_tmp, fresh_appdata):
    w = YT.World(monkeypatch, og_tmp)
    yield w
    w.close()


def _hint() -> str:
    import yt_dlp

    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        return ydl.get_info_extractor("Youtube")._youtube_login_hint


def _signin(reason: str) -> str:
    reason = reason.removesuffix("This helps protect our community. Learn more").strip()
    return f"{reason.removesuffix('.')}. {_hint()}"


def _later(reason: str) -> str:
    return (f"{reason.strip().removesuffix('.')}. The current session has been rate-limited by YouTube for up to an "
            "hour. It is recommended to use `-t sleep` to add a delay between video requests to avoid exceeding the "
            "rate limit. For more information, refer to  "
            "https://github.com/yt-dlp/yt-dlp/wiki/Extractors#this-content-isnt-available-try-again-later")


# name -> (the reason YouTube / yt-dlp gives, kind, why)
CASES = {
    "bot": (lambda: _signin("Sign in to confirm you’re not a bot. This helps protect our community. Learn more"),
            YE.RATE, "bot"),
    "try-later": (lambda: _later("This content isn't available, try again later"), YE.RATE, "later"),
    "429": (lambda: "Unable to download API page: HTTP Error 429: Too Many Requests (caused by <HTTPError 429: "
                    "Too Many Requests>)", YE.RATE, "429"),
    "ip-blocked": (lambda: "All player responses are invalid. Your IP is likely being blocked by Youtube", YE.RATE,
                   "ip"),
    "captcha": (lambda: "Video unavailable. YouTube is requiring a captcha challenge before playback", YE.RATE, "bot"),
    "members": (lambda: "Join this channel to get access to members-only content like this video, and other "
                        "exclusive perks.", YE.ANON, "members"),
    "members-level": (lambda: "This video is available to this channel's members on level: Tier 1 (or any higher "
                              "level). Join this channel to get access to members-only content and other exclusive "
                              "perks.", YE.ANON, "members"),
    "age": (lambda: _signin("Sign in to confirm your age. This video may be inappropriate for some users."), YE.ANON,
            "age"),
    "private": (lambda: _signin("Private video. Sign in if you've been granted access to this video"), YE.ANON,
                "private"),
    "premium": (lambda: "This video is only available to Music Premium members", YE.ANON, "premium"),
    "paid": (lambda: "This video requires payment to watch.", YE.ANON, "premium"),
    "drm": (lambda: "This video is DRM protected", YE.ANON, "drm"),
    "upcoming": (lambda: "This live event will begin in 3 hours.", YE.LATER, "upcoming"),
    "premiere": (lambda: "Premieres in 2 hours", YE.LATER, "upcoming"),
    "removed": (lambda: "Video unavailable. This video has been removed by the uploader", YE.GONE, "gone"),
    "terminated": (lambda: "Video unavailable. This video is no longer available because the YouTube account "
                           "associated with this video has been terminated.", YE.GONE, "gone"),
    "unavailable": (lambda: "Video unavailable", YE.GONE, "gone"),
}
SINGLE_KIND = {YE.RATE: "rate_limited", YE.ANON: "permanent", YE.LATER: "permanent", YE.GEO: "permanent",
               YE.GONE: "permanent"}


def _raise(vid: str, reason: str):
    from yt_dlp.utils import ExtractorError

    return ExtractorError(reason, expected=True, video_id=vid)


def _geo(vid: str):
    from yt_dlp.utils import GeoRestrictedError

    return GeoRestrictedError("The uploader has not made this video available in your country", countries=["US"])


# ====================================================================== the table itself
@pytest.mark.parametrize("name", list(CASES))
def test_the_table(name):
    reason, kind, why = CASES[name]
    text = f"[youtube] abcdefghijk: {reason()}"
    p = YE.classify_text(text)
    assert (p.kind, p.why) == (kind, why), (name, p)
    assert "登录" not in p.msg


def test_the_geo_text_and_the_change_texts():
    geo = ("The uploader has not made this video available in your country\nThis video is available in United States."
           "\nYou might want to use a VPN or a proxy server (with --proxy) to workaround.")
    assert YE.classify_text(geo).kind == YE.GEO and "代理" in YE.classify_text(geo).msg
    assert YE.classify_text("[youtube] abcdefghijk: Video unavailable. This video contains content from SME, who has "
                            "blocked it in your country on copyright grounds").kind == YE.GEO
    for t in ("Requested format is not available. Use --list-formats for a list of available formats",
              "Only images are available for download. use --list-formats to see them",
              "Failed to extract any player response", "Unable to extract yt initial data",
              "n challenge solving failed: Some formats may be missing.", "No video formats found!"):
        assert YE.classify_text(f"[youtube] abcdefghijk: {t}").kind == YE.CHANGE, t
    # every client's player request refused: a block, not a change
    blocked = YE.classify_text("Failed to extract any player response",
                               ["[youtube] [youtube] abcdefghijk: Unable to download API page: HTTP Error 403: "
                                "Forbidden"])
    assert blocked.kind == YE.RATE
    assert YE.classify_text("[Errno 28] No space left on device").kind == YE.LOCAL
    assert YE.classify_text("Connection reset by peer").kind == YE.NET
    assert YE.classify_text("Something odd").kind == YE.OTHER


# ====================================================================== a pasted video
@pytest.mark.parametrize("name", list(CASES) + ["geo"])
def test_a_pasted_video_ends_without_need_login(world, name):
    vid = "errs0000001"
    if name == "geo":
        world.fake.videos[vid] = _geo(vid)
        kind = YE.GEO
    else:
        reason, kind, _ = CASES[name]
        world.fake.videos[vid] = _raise(vid, reason())
    r = world.run(WATCH.format(id=vid))
    assert len(r.errors) == 1, r.errors
    e = r.errors[0]
    assert e["kind"] == SINGLE_KIND[kind] and not e["need_login"] and not e["need_verify"], e
    assert not r.files() and world.gv.gets() == []
    # nothing waits in the worker: a rate-limited task gets the scheduler's hour (RATE_MIN_COOLDOWN)
    assert r.of("rate_limited") == []
    if kind == YE.RATE:
        assert "1 小时内不再启动 YouTube 的新任务" in e["msg"]
    if kind == YE.GEO:
        assert e["msg"].startswith(YE.GEO_TEXT)
    if kind == YE.ANON:
        assert e["msg"].startswith("匿名无法下载（")


def test_a_live_video_pasted_now_waits_for_its_end(world):
    vid = "liveNow0001"
    world.video(vid, live_status="is_live")
    r = world.run(WATCH.format(id=vid))
    assert [e["msg"] for e in r.errors] == [YE.SINGLE_LATER["live"]] and r.errors[0]["kind"] == "permanent"
    assert world.gv.gets() == []


def test_a_live_stream_that_just_ended_waits_for_its_replay(world):
    """A replay YouTube is still processing (post_live: no downloadable formats yet) is no YouTube change: a pasted one
    ends permanent with the 「稍后再粘贴」 text, a listed one waits for a later update - not recorded, not failed."""
    vid = "postLive001"
    world.video(vid, live_status="post_live")
    r = world.run(WATCH.format(id=vid))
    assert [(e["kind"], e["msg"]) for e in r.errors] == [("permanent", YE.SINGLE_LATER["post_live"])]
    v = YT.ids(2, "p")
    world.videos(v)
    world.fake.videos[v[0]]["live_status"] = "post_live"
    world.channel({"videos": v})
    r = world.run(CH + "/videos")
    assert len(r.files("ok")) == 1 and not r.files("fail") and not r.errors and world.gv.gets(f"{v[0]}-avc1") == []
    assert not (world.folder() / ".og_ytskip.txt").exists() and YE.LATER_TEXTS["post_live"] in r.text()


def test_a_leftover_need_login_is_permanent(world, monkeypatch):
    monkeypatch.setattr(YE.YouTubeEngine, "_single", lambda self, route: (_ for _ in ()).throw(
        base.NeedLogin("需要登录才能下载")))
    r = world.run(WATCH.format(id="leftover001"))
    assert [(e["kind"], e["need_login"], e["need_verify"]) for e in r.errors] == [("permanent", False, False)]
    ev = WK.error_event_for(base.NeedLogin("x"), "youtube")
    assert ev["kind"] == "permanent" and not ev["need_login"]


# ====================================================================== in a listing
@pytest.mark.parametrize("name", list(CASES) + ["geo"])
def test_in_a_listing(world, name):
    v = YT.ids(3, "e")
    world.videos(v)
    if name == "geo":
        world.fake.videos[v[1]] = _geo(v[1])
        kind, why = YE.GEO, "geo"
    else:
        reason, kind, why = CASES[name]
        world.fake.videos[v[1]] = _raise(v[1], reason())
    world.channel({"videos": v})
    r = world.run(CH + "/videos")
    skips = world.folder() / ".og_ytskip.txt"
    if kind == YE.RATE:
        # the listing stops at it: what was saved stays, YouTube cools down for an hour
        assert len(r.files("ok")) == 1 and not r.errors and r.done["incomplete"]
        assert [(w["wait"], w.get("cut")) for w in r.of("rate_limited")] == [(3600.0, True)]
        assert world.fake.calls == v[:2]
        return
    assert len(r.files("ok")) == 2 and not r.errors and world.fake.calls == v
    day = time.strftime("%Y%m%d")
    if kind in (YE.ANON, YE.GONE):
        # (v0.14 review youtube-8: members-only / private are dated - asked again after 7 days, then every 30)
        dated = f" {day}" if why in ("members", "private") else ""
        assert skips.read_text("utf-8") == f"{v[1]} {why}{dated}\n"
        world.fake.calls.clear()
        again = world.run(CH + "/videos")
        assert world.fake.calls == [] and not again.files("ok") and not again.files("fail")     # never asked again
    elif kind == YE.LATER:
        assert not skips.exists() and not r.files("fail")
    else:                                                   # geo: a failed video, with the proxy hint
        assert r.files("fail") == [("fail", v[1].replace("_", "~"), YE.GEO_TEXT)]
        # (v0.14 review youtube-3: recorded with the proxy setting - asked again with another one or after 30 days)
        assert skips.read_text("utf-8") == f"{v[1]} geo - {day}\n"
        world.fake.calls.clear()
        again = world.run(CH + "/videos")
        assert world.fake.calls == [] and not again.files("ok") and not again.files("fail")


def test_a_refused_stream_fails_its_video_only(world):
    """googlevideo refusing a stream (yt-dlp's own download: 「unable to download video data: HTTP Error 403 / 404 /
    410」) is no rate limit and no deleted video - a refused page or API request is: that video fails (tried again on
    the next run), the listing goes on, nothing is recorded."""
    for status in ("403: Forbidden", "404: Not Found", "410: Gone"):
        assert YE.classify_text(f"unable to download video data: HTTP Error {status}").kind == YE.OTHER, status
    assert YE.classify_text("[youtube] abcdefghijk: Unable to download API page: HTTP Error 403: Forbidden (caused "
                            "by <HTTPError 403: Forbidden>)").kind == YE.RATE
    assert YE.classify_text("Unable to download webpage: HTTP Error 404: Not Found").kind == YE.GONE
    v = YT.ids(3, "r")
    world.videos(v, codecs=("avc1",), heights=(720,), audio=("mp4a",))
    world.gv.deny(f"{v[1]}-avc1", status=500, times=3)         # MediaDownloader's attempts, before any byte
    world.gv.deny(f"{v[1]}-avc1", status=403, times=20)        # then yt-dlp's own download is refused
    world.channel({"videos": v})
    r = world.run(CH + "/videos")
    assert len(r.files("ok")) == 2 and not r.errors and not r.of("rate_limited"), (r.files(), r.errors)
    assert [p for _, p, _ in r.files("fail")] == [v[1].replace("_", "~")] and world.fake.calls == [v[0], v[1], v[1],
                                                                                                    v[2]]
    assert not (world.folder() / ".og_ytskip.txt").exists()


def test_a_rate_limit_while_resolving_a_refused_link_again_stops_the_listing(world):
    """A stream link refused halfway (403) is resolved once more (``fetch(refresh=)``) and that request meets the bot
    check: the listing stops there with YouTube's hour, the video is neither saved nor recorded, what came before
    stays."""
    import itertools

    from yt_dlp.utils import ExtractorError

    from cozone.engines import yt_listing as YL

    v = YT.ids(3, "z")
    world.videos([v[0], v[2]])
    size = 3 * base.MB
    world.gv.add_size(f"{v[1]}-mux", size)
    n = itertools.count()

    def info(ie, url):
        if next(n):
            raise ExtractorError(CASES["bot"][0](), expected=True, video_id=v[1])
        return YT.video_info(v[1], [YT.fmt(world.gv, f"{v[1]}-mux", 18, vcodec="avc1.42001E", acodec="mp4a.40.2",
                                           width=640, height=360, tok="t1")])

    world.fake.videos[v[1]] = info
    world.gv.cut(f"{v[1]}-mux", at=size // 2)                  # the link stops working halfway
    world.channel({"videos": v})
    r = world.run(CH + "/videos", chunks=1)
    assert [YL.Ledger.token_of(Path(p).name) for _, p, _ in r.files("ok")] == [v[0].replace("_", "~")], r.files()
    assert not r.errors and not r.files("fail"), r.errors
    assert [(w["wait"], w.get("cut")) for w in r.of("rate_limited")] == [(3600.0, True)]
    assert world.fake.calls == [v[0], v[1], v[1]] and r.done["incomplete"]
    assert not (world.folder() / ".og_ytskip.txt").exists() and v[1] not in (world.folder() / ".og_done.txt").read_text(
        "utf-8")
    # (resolved again through MediaDownloader's refresh, not yt-dlp's own download: the half that arrived stays)
    assert "下载地址失效，重新解析一次后接着下载" in r.text() and "改用 yt-dlp 下载" not in r.text(), r.text()
    assert [p.name for p in world.folder().glob(f"*{v[1].replace('_', '~')}*.part")], list(world.folder().iterdir())


# ====================================================================== the real scheduler
@pytest.fixture
def sched(monkeypatch, world):
    YT.inprocess_workers(monkeypatch, S)
    monkeypatch.setattr(S, "RETRY_DELAY", 0.05)
    made = []

    def make(auto_retry=0):
        s = S.Scheduler(lambda: (4, {"youtube": 1}), lambda st: None, auto_retry=lambda: auto_retry)
        s.last_update_time = lambda: 0.0
        made.append(s)
        return s

    yield make
    for s in made:
        s.shutdown()


def test_a_cut_listing_cools_youtube_down_for_an_hour(world, sched):
    v = YT.ids(3, "c")
    world.videos(v)
    world.fake.videos[v[1]] = _raise(v[1], CASES["bot"][0]())
    world.channel({"videos": v})
    s = sched()
    st = s.add(world.spec(CH + "/videos"))
    assert YT.wait_until(lambda: st.status in (S.DONE, S.FAILED) and not st.active, 30), (st.status, st.message)
    texts = [m for _, _, m in st.logs]
    assert "平台限流：列表被截断，1 小时内不再启动 YouTube 的新任务" in texts, texts
    assert s.cooldown_until["youtube"] == pytest.approx(s.clock() + 3600, abs=60)
    assert st.status == S.DONE and st.incomplete
    later = s.add(world.spec(WATCH.format(id=v[2])))
    time.sleep(0.6)
    assert later.status == S.QUEUED and "限流" in later.message, later.message       # nothing starts meanwhile


def test_a_pasted_video_hit_by_the_bot_check_cools_down_too(world, sched):
    vid = "botcheck001"
    world.fake.videos[vid] = _raise(vid, CASES["bot"][0]())
    s = sched()
    st = s.add(world.spec(WATCH.format(id=vid)))
    assert YT.wait_until(lambda: st.status == S.FAILED and not st.active, 30), (st.status, st.message)
    assert st.error_kind == "rate_limited" and st.status != S.NEED_LOGIN
    assert s.cooldown_until["youtube"] >= s.clock() + 3500
    assert Path(world.out).exists() is False or not any(Path(world.out).rglob("*.mp4"))


NOT_SAID = ("下载进程等待", "限流等待至", "120 秒", "列表被截断")


@pytest.mark.parametrize("how", ["single", "listing"])
def test_what_the_scheduler_says_after_a_rate_limit_is_what_happens(world, sched, how):
    """A pasted video hit by the bot check, or a channel whose first page gets 429 (nothing listed): the task line and
    the log say the hour YouTube really cools down and that the retry comes after it - never a wait inside the worker,
    the 2-minute back-off or a cut listing; the retry starts no earlier and a queued YouTube task waits meanwhile."""
    vid = "botcheck002"
    if how == "single":
        world.fake.videos[vid] = _raise(vid, CASES["bot"][0]())
        url, why = WATCH.format(id=vid), "要求验证不是机器人"
    else:
        world.fake.listings["/@test/videos"] = YT.http_error(429)
        url, why = CH + "/videos", "请求过多"
    s = sched(auto_retry=2)
    st = s.add(world.spec(url))
    assert YT.wait_until(lambda: st.retries == 1 and st.status == S.QUEUED and st.proc is None, 30), (
        st.status, st.message)
    texts = [m for _, _, m in st.logs]
    assert "平台限流：1 小时内不再启动 YouTube 的新任务" in texts, texts
    assert not [m for m in texts if any(w in m for w in NOT_SAID)], texts
    assert st.message.startswith(f"平台限流，1 小时后自动重试（1/2）：YouTube 限流（{why}）：1 小时内不再启动 YouTube "
                                 "的新任务"), st.message
    now = s.clock()
    assert st.not_before == pytest.approx(now + 3600, abs=30)
    assert s.cooldown_until == {"youtube": pytest.approx(now + 3600, abs=30)}
    other = s.add(world.spec(WATCH.format(id="queued00001")))
    assert YT.wait_until(lambda: other.message.startswith("平台限流，等待 "), 5), other.message
    time.sleep(0.6)
    assert other.status == S.QUEUED and st.status == S.QUEUED and world.fake.calls.count(vid) <= 1


def _finish_one(og_tmp, platform: str, url: str, err: str, auto_retry: int = 1):
    """One attempt that ended RATE_LIMITED straight into the real ``Scheduler._finish`` (no worker, a fixed clock)."""
    from cozone.core.errors import ErrorKind
    from cozone.core.models import TaskSpec

    s = S.Scheduler(lambda: (4, {}), lambda st: None, auto_retry=lambda: auto_retry)
    s.set_paused(True)
    s.clock = lambda: 1_800_000_000.0
    s.last_update_time = lambda: 0.0
    st = s.add(TaskSpec(url=url, platform=platform, kind="single", out_dir=str(og_tmp)))
    st.status = S.RUNNING
    s._finish(st, [err], False, kind=ErrorKind.RATE_LIMITED)
    s.shutdown()
    return st, s


def test_only_youtube_has_a_shortest_cooldown(og_tmp, fresh_appdata, monkeypatch):
    monkeypatch.setattr(S, "RETRY_DELAY", 20.0)
    assert S.RATE_MIN_COOLDOWN == {"youtube": YE.RATE_WAIT} == {"youtube": 3600.0}
    st, s = _finish_one(og_tmp, "bilibili", "https://www.bilibili.com/video/BV1wP4y1P72h", "HTTP 412 风控")
    assert "平台限流：120 秒内不再启动 哔哩哔哩 的新任务" in [m for _, _, m in st.logs]
    assert st.message == "平台限流，120 秒后自动重试（1/1）：HTTP 412 风控" and st.not_before == 1_800_000_120.0
    assert s.cooldown_until == {"bilibili": 1_800_000_120.0}
    st, s = _finish_one(og_tmp, "youtube", WATCH.format(id="ratelimit01"), "YouTube 限流（请求过多）：x\n429")
    assert "平台限流：1 小时内不再启动 YouTube 的新任务" in [m for _, _, m in st.logs]
    assert st.message == "平台限流，1 小时后自动重试（1/1）：YouTube 限流（请求过多）：x"
    assert st.not_before == 1_800_003_600.0
    assert s.cooldown_until == {"youtube": 1_800_003_600.0}
    st, s = _finish_one(og_tmp, "youtube", WATCH.format(id="ratelimit02"), "YouTube 限流（请求过多）", auto_retry=0)
    assert st.status == S.FAILED and s.cooldown_until == {"youtube": 1_800_003_600.0}
