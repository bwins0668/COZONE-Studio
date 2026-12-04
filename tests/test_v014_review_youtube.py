"""v0.14 pre-release review, YouTube fixes, offline (tests/yt_local.py: fake extractors, fake googlevideo on 127.0.0.1,
the real worker in this process).

* youtube-1: the folder is yt-dlp's ``paths['home']``, never part of the name template (``trim_file_name`` cut the
  whole path to 120 characters: names without date / id / title, videos reported 「已存在」 but never saved, every
  update extracting them again); the title is cut so that a video's longest temp file fits 259 characters; a name that
  is still wrong is never saved nor counted as there.
* youtube-2: streams googlevideo still refuses after the video's re-extraction fail that video; the second such video
  in a row stops the listing like a rate limit (YouTube's hour, what was saved and the depth kept) without being
  extracted again.
* youtube-3: videos skipped for a lasting reason (over the size cap, blocked in this region) are recorded with their
  condition and count toward the 「连续已有」 streak; a changed cap / quality / proxy (or 30 days) asks again.
* youtube-4: a cut in a later tab of a whole channel reports its depth after the tabs walked to their end before it.
* youtube-5: a run of one tab never clears the marker a cut in another tab left; channels with the same display name
  get folders of their own.
* youtube-6: a finished stream is kept when its sibling fails (and taken again by the next run / 继续); per-format
  temp files are neither indexed nor kept from 清理.
* youtube-8: members-only / private records are asked again after 7 days, then every 30 days.
* known (b): the wait between a listing's videos is an info line (the task row shows it).
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

import yt_local as YT
from cozone.core.errors import PermanentError
from cozone.engines import base, common
from cozone.engines import youtube_engine as YE
from cozone.engines import yt_listing as YL

CH = YT.World.CHANNEL
# The report's default download folder (the real %USERPROFILE%\Downloads\OmniGrab was 33 characters).
# A fixed same-length root keeps the 117-character album folder machine-independent; nothing is written here.
DEFAULT = r"C:\Users\alice\Downloads\OmniGrab"


@pytest.fixture
def world(monkeypatch, og_tmp, fresh_appdata):
    w = YT.World(monkeypatch, og_tmp)
    yield w
    w.close()


def tok(vid: str) -> str:
    return common.og_id(vid)


def oks(r: YT.Result) -> list[str]:
    return [YL.Ledger.token_of(Path(p).name) for _, p, _ in r.files("ok")]


def marker(folder: Path) -> dict:
    return common.IncompleteMarker(folder).read()


def _playlist(world, owner: str, title: str, vids: list, lid: str = "PL" + "k" * 32) -> str:
    world.fake.listings[f"/playlist?list={lid}"] = YT.Listed(
        [[YT.entry(v) for v in vids]], title=title,
        meta={"channel": owner, "channel_id": YT.UC, "uploader": owner, "id": lid})
    return f"https://www.youtube.com/playlist?list={lid}"


# ====================================================================== youtube-1: file names
def _name_in(world, folder: Path, vid: str, title: str, day: str = "20180101", ext: str = "mp4") -> Path:
    eng = world.engine(CH + "/videos", listing=True)
    try:
        eng._set_folder(folder)
        return Path(eng.yr.ydl.prepare_filename({"id": vid, "og_id": tok(vid), "og_date": day, "title": title,
                                                 "ext": ext}))
    finally:
        eng.yr.close()


def test_a_long_album_folder_keeps_date_id_and_title(world):
    """yt-dlp's own test album (a 117-character folder with the default 下载目录): every track was named
    「…\\20.mp4」 - one file kept, 49 reported 「已存在」.  Nothing is written here."""
    folder = Path(DEFAULT, "youtube", "Royalty Free Music - Topic", "Album - Royalty Free Music Library V2 (50 Songs)")
    assert len(str(folder)) == 117
    names = [_name_in(world, folder, vid, f"Song {i} of the album") for i, vid in enumerate(YT.ids(3, "a"))]
    assert [p.parent for p in names] == [folder] * 3
    assert [p.name for p in names] == [f"20180101_{tok(v)}_Song {i} of the album.mp4"
                                       for i, v in enumerate(YT.ids(3, "a"))]
    assert [YL.Ledger.token_of(p.name) for p in names] == [tok(v) for v in YT.ids(3, "a")]


def test_maximum_names_keep_the_longest_temp_path_within_259_characters(world):
    folder = Path(DEFAULT, "youtube", "O" * 60, "L" * 60)
    for title in ("T" * 90, "中" * 40, "😀" * 30, "a.b.c " * 20):
        final = _name_in(world, folder, "abc-efghij1", title)
        longest = final.with_name(final.stem + YE.TEMP_TAIL)
        assert final.parent == folder and YL.Ledger.token_of(final.name) == "abc-efghij1", final
        assert len(str(longest)) <= 259, (len(str(longest)), longest)
    short = _name_in(world, Path(DEFAULT, "youtube", "Linus Tech Tips"), "abc-efghij1", "T" * 90)
    assert short.name == f"20180101_abc-efghij1_{'T' * 60}.mp4"          # (a short folder: the usual 60 bytes)


def test_names_that_were_never_cut_stay_byte_identical(world):
    """The paths['home'] form gives the very names the folder-in-the-template form gave whenever nothing was cut (a
    short folder: the whole path under 120 characters).  Nothing is written."""
    import yt_dlp

    folder = Path("C:\\dl\\youtube\\测试频道")
    cases = [("abcdefghij_", "普通标题 ｜ 第 1 集", "mp4"), ("Zz_-Zz_-Zz0", "Title: with / odd ? chars *", "webm"),
             ("q00uvwxyzAB", "a" * 80, "jpg"), ("-a_b-c_d-e_", "末尾的点.", "mp4")]
    old = yt_dlp.YoutubeDL({"quiet": True, "windowsfilenames": True, "trim_file_name": 120,
                            "outtmpl": {"default": str(folder / common.YT_OUTNAME)}})
    for vid, title, ext in cases:
        info = {"id": vid, "og_id": tok(vid), "og_date": "20240530", "title": title, "ext": ext}
        assert str(_name_in(world, folder, vid, title, "20240530", ext)) == old.prepare_filename(dict(info))


def test_a_folder_too_long_for_any_title_ends_the_task(world):
    eng = world.engine(CH + "/videos", listing=True)
    try:
        with pytest.raises(PermanentError) as e:
            eng._set_folder(Path("C:\\" + "d" * 120, "youtube", "O" * 60, "L" * 60))
        assert "路径太长" in str(e.value) and "下载目录" in str(e.value)
    finally:
        eng.yr.close()


def test_a_wrong_name_is_never_saved_nor_counted_as_there(world, monkeypatch):
    vids = YT.ids(2, "w")
    world.videos(vids, codecs=("avc1",), heights=(720,), audio=("mp4a",))
    world.channel({"videos": vids})
    world.folder().mkdir(parents=True)
    (world.folder() / "20240530_x.mp4").write_bytes(b"x")
    monkeypatch.setattr(YE, "outname", lambda n: "20240530_x.%(ext)s")       # (what the cut template gave)
    r = world.run(CH + "/videos")
    assert not r.files("ok") and not r.files("skip"), r.files()
    assert [p for _, p, _ in r.files("fail")] == [tok(v) for v in vids]
    assert all("文件名不完整" in m for _, _, m in r.files("fail"))
    assert not (world.folder() / YL.DONE_FILE).exists() and world.gv.gets() == []


def test_a_playlist_in_a_long_folder_saves_every_video_and_the_next_run_extracts_none(world):
    """s8: L + owner + title >= 110 cut every name to one in the owner's folder; 3 distinct files in the playlist
    folder now, and the next run makes no extraction."""
    owner, title = "Kurzgesagt – In a Nutshell", "Kurzgesagt Videos in Chronological Order"
    pad = max(0, 112 - len(owner) - len(title) - len(str(world.out)))
    world.out = world.out.parent / ("d" * max(1, pad) + "_dl")
    assert len(str(world.out)) + len(owner) + len(title) >= 110 and len(str(world.out)) < 120
    vids = ["aaaaaaaaaa1", "bbbbbbbbbb2", "ccccccccc_3"]
    for i, v in enumerate(vids):
        world.video(v, title=f"Video number {i}", channel=owner, timestamp=1717000000 - i * 86400 * 30,
                    codecs=("avc1",), heights=(720,), audio=("mp4a",))
    url = _playlist(world, owner, title, vids)
    r = world.run(url)
    assert sorted(oks(r)) == sorted(tok(v) for v in vids) and not r.files("skip"), r.files()
    folder = world.out / "youtube" / base.safe_name(owner, 60) / base.safe_name(title, 60)
    assert {Path(p).parent for _, p, _ in r.files("ok")} == {folder}
    assert len({p for _, p, _ in r.files("ok")}) == 3 and all(len(p) < 240 for _, p, _ in r.files("ok"))
    world.fake.calls.clear()
    again = world.run(url)
    assert world.fake.calls == [] and len(again.files("skip")) == 3 and not again.files("ok")


# ====================================================================== youtube-2: refused streams
def _refuse_all(world, vids) -> None:
    for v in vids:
        for c in ("avc1", "vp9", "mp4a", "opus"):
            key = f"{v}-{c}"
            if key in world.gv.sizes:
                world.gv.deny(key, 403, times=10_000)


def test_streams_refused_for_every_video_stop_the_listing_like_a_rate_limit(world):
    """s1: 8 new videos whose every stream googlevideo refuses made 16 extractions (2 per video) on every update."""
    world.fake_clock()
    vids = YT.ids(8, "v")
    world.videos(vids)
    world.channel({"videos": vids})
    _refuse_all(world, vids)
    r = world.run(CH, stop_on_existing=10)
    assert len(world.fake.calls) <= 3 and world.fake.calls == [vids[0], vids[0], vids[1]], world.fake.calls
    assert [(e["wait"], e.get("cut")) for e in r.of("rate_limited")] == [(3600.0, True)]
    assert [e["kind"] for e in r.errors] == ["rate_limited"] and not r.files("ok")
    assert [(p, m) for _, p, m in r.files("fail")] == [(tok(vids[0]), YE.STREAM_REFUSED.format(status=403))]
    assert any("连续两个视频都这样" in m for m in r.logs("warn")), r.logs("warn")


def test_refused_streams_after_saved_videos_keep_them_and_the_depth(world):
    world.fake_clock()
    vids = YT.ids(8, "v")
    world.videos(vids)
    world.channel({"videos": vids})
    _refuse_all(world, vids[2:])
    r = world.run(CH + "/videos", stop_on_existing=10)
    assert oks(r) == [tok(v) for v in vids[:2]] and not r.errors
    assert world.fake.calls == vids[:2] + [vids[2], vids[2], vids[3]]
    assert [(e["wait"], e.get("cut")) for e in r.of("rate_limited")] == [(3600.0, True)] and r.done["incomplete"]
    m = marker(world.folder())
    assert m["kind"] == common.INTERRUPTED and "视频流被拒绝" in m["reason"], m
    # googlevideo serves again: the next run fills the gap (a forced full scan)
    world.gv.denials.clear()
    world.fake.calls.clear()
    nxt = world.run(CH + "/videos", stop_on_existing=10)
    assert sorted(oks(nxt)) == sorted(tok(v) for v in vids[2:]) and not marker(world.folder())


def test_a_pasted_video_whose_streams_are_refused_fails_with_the_text(world):
    vid = "pasted00001"
    world.video(vid, codecs=("avc1",), heights=(720,), audio=("mp4a",))
    _refuse_all(world, [vid])
    r = world.run(YT.WATCH.format(id=vid))
    assert [(e["kind"], e["msg"]) for e in r.errors] == [("transient", YE.STREAM_REFUSED.format(status=403))]
    assert world.fake.calls == [vid, vid] and not r.of("rate_limited")


def test_one_video_with_refused_streams_fails_alone(world):
    """Between good videos a refused one fails by itself (re-extracted once) and the listing goes on."""
    vids = YT.ids(3, "o")
    world.videos(vids, codecs=("avc1",), heights=(720,), audio=("mp4a",))
    world.channel({"videos": vids})
    _refuse_all(world, vids[1:2])
    r = world.run(CH + "/videos")
    assert oks(r) == [tok(vids[0]), tok(vids[2])] and not r.of("rate_limited") and not r.errors
    assert world.fake.calls == [vids[0], vids[1], vids[1], vids[2]]
    assert [p for _, p, _ in r.files("fail")] == [tok(vids[1])]


# ====================================================================== youtube-3: lasting skips count as there
MB = 1024 * 1024


def _capped_channel(world, n: int = 16) -> tuple[list, set]:
    vids = YT.ids(n, "v")
    big = set(vids[::4])
    for i, v in enumerate(vids):
        fm = YT.ladder(world.gv, v, heights=(720,), codecs=("avc1",), audio=("mp4a",))
        if v in big:
            for f in fm:
                f["filesize"] = 3000 * MB                  # a long 4K video: over a 2000 MB cap
        world.fake.videos[v] = YT.video_info(v, fm, timestamp=1717000000 - i * 86400)
    world.channel({"videos": vids}, page=30)
    return vids, big


def test_videos_over_the_size_cap_are_not_extracted_again(world):
    """s9: the capped videos broke the 「连续已有」 streak and were extracted again by every update."""
    world.fake_clock()
    vids, big = _capped_channel(world)
    first = world.run(CH + "/videos", stop_on_existing=3, max_file_mb=2000)
    assert len(first.files("ok")) == 12 and sum("大小上限" in m for _, _, m in first.files("skip")) == 4
    skips = (world.folder() / YL.SKIP_FILE).read_text("utf-8").splitlines()
    assert sorted(skips) == sorted(f"{v} capped 2000/0/compat" for v in big)
    for _ in range(2):
        world.fake.calls.clear()
        world.fake.pages = 0
        r = world.run(CH + "/videos", stop_on_existing=3, max_file_mb=2000)
        assert world.fake.calls == [] and world.fake.pages <= 2 and not r.files("ok"), (world.fake.calls, r.files())
        assert any("增量更新：「视频」连续 3 个都已下载过" in m for m in r.logs()), r.logs()
        assert any("1 个视频超过大小上限（之前已记下" in m for m in r.logs()), r.logs()
    # a larger cap asks for them again, once (video + audio: 6000 MB)
    world.fake.calls.clear()
    r = world.run(CH + "/videos", stop_on_existing=0, max_file_mb=8000)
    assert sorted(world.fake.calls) == sorted(big) and len(r.files("ok")) == 4
    world.fake.calls.clear()
    world.run(CH + "/videos", stop_on_existing=0, max_file_mb=8000)
    assert world.fake.calls == []


def test_another_quality_cap_asks_a_capped_video_again(world):
    vids, big = _capped_channel(world, 4)
    world.run(CH + "/videos", max_file_mb=2000)
    world.fake.calls.clear()
    world.run(CH + "/videos", max_file_mb=2000, max_height=480)
    assert world.fake.calls == sorted(big)


def _geo_channel(world, n: int = 16) -> tuple[list, list]:
    from yt_dlp.utils import GeoRestrictedError

    vids = YT.ids(n, "v")
    world.videos(vids)
    world.channel({"videos": vids}, page=30)
    blocked = vids[::4]
    for v in blocked:
        world.fake.videos[v] = GeoRestrictedError("The uploader has not made this video available in your country",
                                                  countries=["US"])
    return vids, blocked


def test_videos_blocked_in_this_region_are_not_extracted_on_every_update(world):
    """s6: 1 video in 4 blocked here was extracted again by every update, and the whole channel walked."""
    clock = world.fake_clock()
    vids, blocked = _geo_channel(world)
    first = world.run(CH + "/videos", stop_on_existing=3)
    assert len(first.files("ok")) == 12 and [m for _, _, m in first.files("fail")] == [YE.GEO_TEXT] * 4
    for n in range(2):
        world.fake.calls.clear()
        r = world.run(CH + "/videos", stop_on_existing=3)
        assert world.fake.calls == [] and not r.files("fail") and not r.files("ok"), (n, world.fake.calls)
    assert any("增量更新：「视频」连续 3 个都已下载过" in m for m in r.logs()), r.logs()
    assert any("在当前网络所在的地区不能播放（之前已记下" in m for m in r.logs()), r.logs()
    assert not marker(world.folder())
    # another proxy for YouTube: asked again once (and recorded with it)
    spec = world.spec(CH + "/videos", stop_on_existing=0)
    spec.proxy = "socks5://127.0.0.1:9"
    world.fake.calls.clear()
    world.run(spec)
    assert sorted(world.fake.calls) == sorted(blocked)
    spec = world.spec(CH + "/videos", stop_on_existing=0)
    spec.proxy = "socks5://127.0.0.1:9"
    world.fake.calls.clear()
    world.run(spec)
    assert world.fake.calls == []
    # ... and after 30 days without a proxy change
    clock.sleep(31 * 86400)
    spec = world.spec(CH + "/videos", stop_on_existing=0)
    spec.proxy = "socks5://127.0.0.1:9"
    world.fake.calls.clear()
    world.run(spec)
    assert sorted(world.fake.calls) == sorted(blocked)


def test_a_pasted_video_over_the_cap_or_blocked_is_not_recorded(world):
    vids, big = _capped_channel(world, 1)
    r = world.run(YT.WATCH.format(id=vids[0]), max_file_mb=2000)
    assert [m for _, _, m in r.files("skip")] == ["超过大小上限 2000 MB"]
    _, blocked = _geo_channel(world, 1)
    r = world.run(YT.WATCH.format(id=blocked[0]))
    assert r.errors[0]["msg"].startswith(YE.GEO_TEXT)
    assert not (world.folder() / YL.SKIP_FILE).exists()


# ====================================================================== youtube-8: members-only can end
def test_a_members_only_record_is_asked_again_after_7_days_then_every_30(world):
    from yt_dlp.utils import ExtractorError

    clock = world.fake_clock()
    vids = YT.ids(3, "m")
    world.videos(vids)
    world.channel({"videos": vids})
    world.fake.videos[vids[1]] = ExtractorError("Join this channel to get access to members-only content like this "
                                                "video, and other exclusive perks.", expected=True, video_id=vids[1])
    world.run(CH + "/videos")

    def again(days: float) -> list:
        clock.sleep(days * 86400)
        world.fake.calls.clear()
        world.run(CH + "/videos")
        return list(world.fake.calls)

    assert again(3) == []                       # a fresh record is not asked
    assert again(5) == [vids[1]]                # 8 days: asked once, still members-only: recorded again
    assert again(1) == [] and again(20) == []   # then it waits 30 days
    assert again(10) == [vids[1]]
    lines = (world.folder() / YL.SKIP_FILE).read_text("utf-8").splitlines()
    assert [ln.split()[1:2] + ln.split()[3:] for ln in lines] == [["members"], ["members", "1"], ["members", "2"]]
    # it went public: downloaded at its next re-check
    world.video(vids[1])
    assert again(31) == [vids[1]]
    assert YL.Ledger(world.folder()).known(vids[1])


def test_age_premium_drm_and_gone_stay_permanent(world):
    world.folder().mkdir(parents=True)
    (world.folder() / YL.SKIP_FILE).write_text("a" * 11 + " age\n" + "b" * 11 + " premium\n" + "c" * 11 + " drm\n"
                                               + "d" * 11 + " gone\n" + "e" * 11 + " members\n"
                                               + "f" * 11 + " junk 1\n",
                                               "utf-8")
    led = YL.Ledger(world.folder(), now=time.time() + 400 * 86400)
    assert [led.skipped(c * 11) for c in "abcdef"] == ["age", "premium", "drm", "gone", "", "gone"]

# ====================================================================== youtube-4: one marker depth for three tabs
BOT = "Sign in to confirm you’re not a bot. Use --cookies-from-browser or --cookies for the authentication."


def _bot(vid: str):
    from yt_dlp.utils import ExtractorError

    return ExtractorError(BOT, expected=True, video_id=vid)


def test_a_shorts_cut_after_the_complete_videos_tab_is_progress(world, monkeypatch):
    """s5: a Shorts cut was compared with the depth the 视频 tab reached - a listing that got deeper into its Shorts
    was put to rest for 7 days, and 4 Shorts waited for the re-check."""
    now = {"t": time.time()}
    monkeypatch.setattr(common, "clock", lambda: now["t"])
    t0 = now["t"]
    vids, shorts = YT.ids(12, "v"), YT.ids(12, "h")
    world.videos(vids + shorts)
    world.channel({"videos": vids, "shorts": shorts}, page=3)
    good = {v: world.fake.videos[v] for v in vids + shorts}

    def run(at_h: float, blocked=None):
        world.fake.videos.update(good)
        if blocked:
            world.fake.videos[blocked] = _bot(blocked)
        now["t"] = t0 + at_h * 3600
        return world.run(CH, stop_on_existing=3)

    run(0, vids[6])
    run(2, vids[11])
    assert (marker(world.folder())["depth"], marker(world.folder())["stuck"]) == (12, 1)
    run(9, shorts[4])                                   # (the Shorts tab cut before any Short that was there: neutral)
    r4 = run(11, shorts[8])
    m = marker(world.folder())
    assert m["stuck"] < 2 and not m["recheck"] and m["depth"] == 21, m
    assert not any("连续 2 轮停在约第 12 个作品" in x for x in r4.logs("warn") + r4.logs()), r4.logs()
    world.fake.calls.clear()
    r5 = run(13)
    assert sorted(oks(r5)) == sorted(tok(s) for s in shorts[8:]) and not marker(world.folder())


def test_a_cut_in_the_first_tab_keeps_its_own_depth(world, monkeypatch):
    now = {"t": time.time()}
    monkeypatch.setattr(common, "clock", lambda: now["t"])
    vids, shorts = YT.ids(9, "v"), YT.ids(3, "h")
    world.videos(vids + shorts)
    world.channel({"videos": vids, "shorts": shorts}, page=3)
    good = {v: world.fake.videos[v] for v in vids + shorts}
    world.fake.videos[vids[5]] = _bot(vids[5])
    world.run(CH, stop_on_existing=0)                   # (all new above the cut: no depth yet)
    world.fake.videos.update(good)
    world.fake.videos[vids[7]] = _bot(vids[7])
    now["t"] += 7 * 3600
    world.run(CH, stop_on_existing=0)
    m = marker(world.folder())
    assert (m["depth"], m["stuck"]) == (8, 1), m


# ====================================================================== youtube-5: one folder, one marker
def test_a_shorts_run_keeps_the_gap_a_videos_cut_left(world):
    """v11: the 视频 tab link cut by the bot check, then the Shorts tab link of the same channel (one folder by the UC
    id) completed and cleared the marker: 11 videos were never downloaded."""
    vids, shorts = YT.ids(25, "v"), YT.ids(4, "h")
    world.videos(vids + shorts)
    world.channel({"videos": vids, "shorts": shorts}, page=5)
    good = world.fake.videos[vids[14]]
    world.fake.videos[vids[14]] = _bot(vids[14])
    r1 = world.run(CH + "/videos", stop_on_existing=10)
    assert len(r1.files("ok")) == 14 and marker(world.folder())["kind"] == common.INTERRUPTED
    world.fake.videos[vids[14]] = good
    r2 = world.run(CH + "/shorts", stop_on_existing=10)
    assert sorted(oks(r2)) == sorted(tok(s) for s in shorts)
    m = marker(world.folder())
    assert m["kind"] == common.INTERRUPTED and "（视频 约第 15 个" in m["reason"], m
    world.fake.calls.clear()
    r3 = world.run(CH + "/videos", stop_on_existing=10)
    assert sorted(oks(r3)) == sorted(tok(v) for v in vids[14:]) and not marker(world.folder())


@pytest.mark.parametrize("other_tab", ["shorts", "streams"])
def test_another_tabs_gap_does_not_force_every_subscription_update(world, monkeypatch, other_tab):
    """A one-off Shorts/replay cut must survive without making the videos subscription scan its whole history."""
    now = {"t": time.time()}
    monkeypatch.setattr(common, "clock", lambda: now["t"])
    vids, others = YT.ids(25, "v"), YT.ids(10, "h")
    world.videos(vids + others)
    world.channel({"videos": vids, other_tab: others}, page=5)
    world.run(CH + "/videos", stop_on_existing=10)
    good = world.fake.videos[others[6]]
    world.fake.videos[others[6]] = _bot(others[6])
    world.run(CH + "/" + other_tab, stop_on_existing=0)
    world.fake.videos[others[6]] = good
    before = common.IncompleteMarker(world.folder()).text()
    for hours in (1, 2, 3, 24, 192, 960):
        now["t"] += hours * 3600
        pages = world.fake.pages
        world.fake.calls.clear()
        r = world.run(CH + "/videos", stop_on_existing=10)
        assert world.fake.pages - pages == 2
        assert not world.fake.calls and not r.files("ok")
        assert not any("完整扫描" in s for s in r.logs())
        assert common.IncompleteMarker(world.folder()).text() == before
    # Visiting the cut tab still forces the scan that fills its missing older videos.
    r = world.run(CH + "/" + other_tab, stop_on_existing=3)
    assert sorted(oks(r)) == sorted(tok(v) for v in others[6:])
    assert not marker(world.folder())


@pytest.mark.parametrize("reason,kind,failed", [
    (common.CUT_SHORT_REASON, "", ()),
    (common.LOCAL_CUT_REASON, "", ()),
    (common.ALLOWED_REASON, common.ALLOWED, ()),
    (YL.CUT_NOTE.format(label="视频", depth=8, why="中断"), "", ()),
    (YL.CUT_NOTE.format(label="Shorts", depth=8, why="中断") + "；未知缺口", "", ()),
    (YL.CUT_NOTE.format(label="Shorts", depth=8, why="中断"), "", ("missing.mp4",)),
])
def test_global_or_this_tabs_gaps_still_force_a_full_scan(world, reason, kind, failed):
    vids = YT.ids(25, "v")
    world.videos(vids)
    world.channel({"videos": vids}, page=5)
    world.run(CH + "/videos", stop_on_existing=10)
    common.IncompleteMarker(world.folder()).set(reason, kind=kind, failed=failed)
    pages = world.fake.pages
    r = world.run(CH + "/videos", stop_on_existing=10)
    assert world.fake.pages - pages == 5
    assert any("完整扫描" in s for s in r.logs())


@pytest.mark.parametrize("outside", ["allowed", "local"])
def test_a_new_global_marker_during_an_unrelated_tab_scan_is_not_overwritten(world, monkeypatch, outside):
    vids = YT.ids(15, "v")
    world.videos(vids)
    world.channel({"videos": vids}, page=5)
    world.run(CH + "/videos", stop_on_existing=10)
    folder = world.folder()
    common.IncompleteMarker(folder).set(YL.CUT_NOTE.format(label="Shorts", depth=8, why="中断"))
    walk = YE.YouTubeEngine._walk

    def change_marker(self, *args):
        if outside == "allowed":
            common.mark_allowed(folder)
        else:
            common.mark_cut_short(folder, common.LOCAL_CUT_REASON)
        return walk(self, *args)

    monkeypatch.setattr(YE.YouTubeEngine, "_walk", change_marker)
    world.run(CH + "/videos", stop_on_existing=10)
    m = marker(folder)
    assert m["kind"] == (common.ALLOWED if outside == "allowed" else common.INTERRUPTED)
    assert m["reason"] == (common.ALLOWED_REASON if outside == "allowed" else common.LOCAL_CUT_REASON)
    monkeypatch.setattr(YE.YouTubeEngine, "_walk", walk)
    r = world.run(CH + "/videos", stop_on_existing=10)
    assert any("完整扫描" in s for s in r.logs()) and not marker(folder)


def test_an_unrelated_tab_does_not_cover_the_other_tabs_limited_range(world):
    vids, shorts = YT.ids(15, "v"), YT.ids(15, "h")
    world.videos(vids + shorts)
    world.channel({"videos": vids, "shorts": shorts}, page=5)
    world.run(CH + "/videos", stop_on_existing=10)
    common.IncompleteMarker(world.folder()).set(YL.CUT_NOTE.format(label="Shorts", depth=8, why="中断"))
    before = common.IncompleteMarker(world.folder()).text()
    world.run(CH + "/videos", stop_on_existing=0, max_items=3)
    assert common.IncompleteMarker(world.folder()).text() == before
    r = world.run(CH + "/shorts", stop_on_existing=2, max_items=3)
    assert len(r.files("ok")) == 3 and any("只完整检查这个范围" in s for s in r.logs()), r.logs()


def test_a_cut_of_the_other_tab_keeps_both_notes_and_counts_no_round(world, monkeypatch):
    now = {"t": time.time()}
    monkeypatch.setattr(common, "clock", lambda: now["t"])
    vids, shorts = YT.ids(10, "v"), YT.ids(10, "h")
    world.videos(vids + shorts)
    world.channel({"videos": vids, "shorts": shorts}, page=5)
    good = {v: world.fake.videos[v] for v in vids + shorts}
    world.fake.videos[vids[6]] = _bot(vids[6])
    world.run(CH + "/videos", stop_on_existing=3)
    world.fake.videos.update(good)
    world.fake.videos[shorts[5]] = _bot(shorts[5])
    now["t"] += 7 * 3600
    world.run(CH + "/shorts", stop_on_existing=3)
    m = marker(world.folder())
    assert "（视频 约第 7 个" in m["reason"] and "（Shorts 约第 6 个" in m["reason"], m
    assert not m["stuck"] and m["depth"] is None, m
    world.fake.videos.update(good)
    world.run(CH + "/videos", stop_on_existing=3)
    m = marker(world.folder())
    assert "（Shorts 约第 6 个" in m["reason"] and "视频 约第" not in m["reason"], m       # (the 视频 gap filled)
    world.run(CH + "/shorts", stop_on_existing=3)
    assert not marker(world.folder())
    have = {YL.Ledger.token_of(p.name) for p in world.folder().glob("*.mp4")}
    assert have == {tok(v) for v in vids + shorts}


def test_two_channels_of_the_same_name_get_folders_of_their_own(world):
    """s10: two channels named 'Music' shared one folder and its marker: B's complete run cleared the gap A's cut left
    and 11 of A's videos were never downloaded."""
    name, ua, ub = "Music", "UC" + "A" * 22, "UC" + "B" * 22
    a_vids, b_vids = YT.ids(25, "a"), YT.ids(5, "b")
    world.videos(a_vids, channel=name, channel_id=ua)
    world.videos(b_vids, channel=name, channel_id=ub)
    for handle, vids, uc in (("@musicA", a_vids, ua), ("@musicB", b_vids, ub)):
        world.fake.listings[f"/{handle}/videos"] = YT.Listed(
            YT.chunk([YT.entry(v) for v in vids], 5), title=f"{name} - Videos",
            webpage_url=f"https://www.youtube.com/{handle}/videos",
            meta={"channel": name, "channel_id": uc, "uploader": name})
    good = world.fake.videos[a_vids[14]]
    world.fake.videos[a_vids[14]] = _bot(a_vids[14])
    ra = world.run("https://www.youtube.com/@musicA/videos", stop_on_existing=10)
    assert len(ra.files("ok")) == 14 and {Path(p).parent for _, p, _ in ra.files("ok")} == {world.folder(name)}
    world.fake.videos[a_vids[14]] = good
    rb = world.run("https://www.youtube.com/@musicB/videos", stop_on_existing=10)
    assert {Path(p).parent for _, p, _ in rb.files("ok")} == {world.folder(f"{name} (2)")} and len(rb.files("ok")) == 5
    assert "已有另一个同名频道的文件夹「Music」" in rb.text()
    assert marker(world.folder(name))["kind"] == common.INTERRUPTED
    ra2 = world.run("https://www.youtube.com/@musicA/videos", stop_on_existing=10)
    assert sorted(oks(ra2)) == sorted(tok(v) for v in a_vids[14:])
    # each channel keeps its folder (step 2 finds the numbered one by its id)
    rb2 = world.run("https://www.youtube.com/@musicB/videos", stop_on_existing=10)
    assert not rb2.files("ok") and {Path(p).parent for _, p, _ in rb2.files("skip")} == {world.folder(f"{name} (2)")}

# ====================================================================== youtube-6: finished streams stay
def test_a_finished_stream_stays_when_its_sibling_fails_and_is_not_fetched_again(world):
    """s3 / s4: the finished video stream was deleted when the audio stream failed, and fetched again on 继续."""
    vid = "streams0001"
    world.video(vid, codecs=("avc1",), heights=(720,), audio=("mp4a",))
    world.gv.deny(f"{vid}-mp4a", 403, times=10_000)
    r = world.run(YT.WATCH.format(id=vid))
    assert r.errors and not r.files("ok")
    kept = sorted(p.name for p in world.folder().iterdir() if not p.name.startswith("."))
    assert kept == [f"20240530_{tok(vid)}_视频 {vid}.f136.mp4.ogstream"], kept
    assert (world.folder() / kept[0]).stat().st_size == world.gv.size(f"{vid}-avc1")
    world.gv.denials.clear()
    n = len(world.gv.gets(f"{vid}-avc1"))
    again = world.run(YT.WATCH.format(id=vid))
    assert len(again.files("ok")) == 1 and not again.errors, again.errors
    assert len(world.gv.gets(f"{vid}-avc1")) == n, "the finished stream was not fetched again"
    assert YT.probe_streams(again.files("ok")[0][1]) == ["video:h264", "audio:aac"]
    assert not [p for p in world.folder().iterdir() if ".f1" in p.name]


def test_a_failed_mux_is_tried_once_more(world, monkeypatch):
    vid = "muxagain001"
    world.video(vid, codecs=("avc1",), heights=(720,), audio=("mp4a",))
    real, calls = YE.merge_streams, []

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("ffmpeg 合并失败: (test)")
        return real(*a, **k)

    monkeypatch.setattr(YE, "merge_streams", flaky)
    r = world.run(YT.WATCH.format(id=vid))
    assert len(r.files("ok")) == 1 and len(calls) == 2 and world.fake.calls == [vid]
    assert "合并音视频失败（ffmpeg 合并失败: (test)），再试一次" in r.logs("debug")


def test_streams_before_their_merge_are_temp_files():
    from cozone.core import cleanup, library

    for name in ("20240530_abc-efghij1_T.f137.mp4.ogstream", "20240530_abc-efghij1_T.f251-drc.webm.ogstream",
                 "20240530_abc-efghij1_T.f140.m4a.ogstream"):
        assert cleanup.is_part_file(name) and not library.is_indexable(name), name
    for name in ("20240530_abc-efghij1_T.mp4", "20240530_abc-efghij1_Ford F150.mp4", "20240101_1_v1.f2.mp4",
                 "20240101_123_x.f137.jpg"):
        assert not cleanup.is_part_file(name), name

def test_a_real_title_ending_in_a_format_number_is_known_on_the_next_update(world):
    vids = YT.ids(3, "f")
    for vid, title in zip(vids, ("Canon.f137", "Camera.f251-drc", "draft.temp")):
        world.video(vid, title=title)
    world.channel({"videos": vids})
    first = world.run(CH + "/videos", stop_on_existing=2)
    assert len(first.files("ok")) == 3
    assert {Path(p).stem.rsplit("_", 1)[-1] for _, p, _ in first.files("ok")} == {"Canon.f137", "Camera.f251-drc", "draft.temp"}
    world.fake.calls.clear()
    gets = len(world.gv.gets())
    again = world.run(CH + "/videos", stop_on_existing=3)
    assert not again.errors and not again.files("ok")
    assert not world.fake.calls and len(world.gv.gets()) == gets
    assert len(again.files("skip")) == 3


@pytest.mark.parametrize("merge_fails", [False, True])
def test_fallback_streams_stay_hidden_until_the_completed_video_moves_home(world, monkeypatch, merge_fails):
    from yt_dlp.postprocessor.ffmpeg import FFmpegMergerPP
    from yt_dlp.utils import PostProcessingError

    vid = "fallback001"
    world.video(vid, codecs=("avc1",), heights=(720,), audio=("mp4a",))
    world.channel({"videos": [vid]})
    fetch, merge = YE.YouTubeEngine._fetch, FFmpegMergerPP.run
    fallback, restored = YE.YouTubeEngine._fallback, []

    def check_restored(self, *args, **kwargs):
        before = self.yr.ydl.params["ignoreerrors"]
        try:
            return fallback(self, *args, **kwargs)
        finally:
            restored.append((before, self.yr.ydl.params["ignoreerrors"]))

    def use_fallback(*args, **kwargs):
        raise RuntimeError("use yt-dlp in this test")

    def broken_merge(*args, **kwargs):
        raise PostProcessingError("merge interrupted in this test")

    monkeypatch.setattr(YE.YouTubeEngine, "_fetch", use_fallback)
    monkeypatch.setattr(YE.YouTubeEngine, "_fallback", check_restored)
    if merge_fails:
        monkeypatch.setattr(FFmpegMergerPP, "run", broken_merge)
    first = world.run(CH + "/videos", stop_on_existing=2)
    folder = world.folder()
    if merge_fails:
        assert first.files("fail") and not first.files("ok"), first.text()
        assert list((folder / YE.FALLBACK_TEMP).glob("*.f*.mp4"))
        assert not list(folder.glob("*.mp4")) and not YL.Ledger(folder).known(vid)
        monkeypatch.setattr(FFmpegMergerPP, "run", merge)
        again = world.run(CH + "/videos", stop_on_existing=2)
        assert len(again.files("ok")) == 1 and not again.errors, again.text()
        completed = Path(again.files("ok")[0][1])
    else:
        assert len(first.files("ok")) == 1 and not first.errors, first.text()
        completed = Path(first.files("ok")[0][1])
    assert completed.parent == folder and YL.Ledger(folder).known(vid)
    assert restored and all(before is True and after is True for before, after in restored)
    assert YT.probe_streams(completed) == ["video:h264", "audio:aac"]
    monkeypatch.setattr(YE.YouTubeEngine, "_fetch", fetch)
    world.fake.calls.clear()
    assert not world.run(CH + "/videos", stop_on_existing=2).files("ok") and not world.fake.calls


def test_the_fallback_temp_directory_fits_inside_the_native_stream_path_budget(world):
    folder = Path("C:/" + "x" * 170)
    eng = world.engine(CH + "/videos", listing=True)
    try:
        eng._set_folder(folder)
        info = {"id": "fallback001", "og_id": "fallback001", "og_date": "20240530", "title": "T" * 200, "ext": "mp4"}
        path = Path(eng.yr.ydl.prepare_filename(info, "temp"))
        assert path.parent == folder / YE.FALLBACK_TEMP
        assert len(str(path.with_suffix(".f999-drc.webm.part.json"))) <= YE.PATH_MAX
    finally:
        eng.yr.close()


# ====================================================================== known (b): the wait is said
def test_the_wait_between_videos_is_an_info_line(world):
    vids = YT.ids(3, "p")
    world.videos(vids)
    world.channel({"videos": vids})
    r = world.run(CH + "/videos")
    said = [m for m in r.logs("info") if m.startswith("YouTube 防限流：")]
    assert len(world.waits) == 2 and said == [YE.PACE_NEXT.format(wait=w) for w in world.waits], (said, world.waits)


def test_a_wait_under_half_a_second_is_not_said(world, monkeypatch):
    monkeypatch.setitem(YE.YT_PACE_WAIT, "safe", (0.1, 0.2))
    vids = YT.ids(3, "q")
    world.videos(vids)
    world.channel({"videos": vids})
    r = world.run(CH + "/videos")
    assert len(world.waits) == 2 and not [m for m in r.logs() if "防限流" in m]

# ====================================================================== youtube-7: a rate-limited probe cools down
class _HealthHost:
    """What ``HealthMixin._on_health_done`` uses of the main window."""

    def __init__(self, sched):
        from cozone.gui.mw_health import HealthMixin

        self.sched, self._health_thread, self._health_dlg = sched, None, None
        self.health = type("H", (), {"add_run": lambda self, results, now, skipped=(): []})()
        self.notes: list = []
        self.done = lambda results, now=None: HealthMixin._on_health_done(self, results, now)
        self._cool_probed = lambda results: HealthMixin._cool_probed(self, results)

    def notify(self, *a, **k):
        self.notes.append(a)

    def isVisible(self):
        return True


def test_a_youtube_probe_that_was_rate_limited_cools_youtube_down(world, monkeypatch):
    from cozone.core import health as H
    from cozone.core import scheduler as S

    YT.inprocess_workers(monkeypatch, S)
    s = S.Scheduler(lambda: (4, {"youtube": 1}), lambda st: None, auto_retry=lambda: 0)
    s.last_update_time = lambda: 0.0
    try:
        s.set_paused(True)
        host = _HealthHost(s)
        bad = H.ProbeResult(False, "rate_limited", "YouTube 限流（要求验证不是机器人）", time.time(), 3.0)
        host.done({"youtube": bad, "bilibili": H.ProbeResult(False, "rate_limited", "412", time.time(), 1.0),
                   "x": H.ProbeResult(True, None, "", time.time(), 1.0)})
        assert s.cooldown_text("youtube").startswith("平台限流，等待 ") and not s.cooldown_text("bilibili")
        assert s.cooldown_until["youtube"] == pytest.approx(s.clock() + 3600, abs=30)
        world.video("queued00007")
        st = s.add(world.spec(YT.WATCH.format(id="queued00007")))
        s.set_paused(False)
        assert YT.wait_until(lambda: st.message.startswith("平台限流，等待 "), 5), st.message
        time.sleep(0.4)
        assert st.status == S.QUEUED and world.fake.calls == []
        # (a probe that was not rate limited, or of another platform, sets nothing)
        s2 = S.Scheduler(lambda: (4, {}), lambda st: None)
        try:
            _HealthHost(s2).done({"youtube": H.ProbeResult(False, "transient", "x", time.time(), 1.0)})
            assert s2.cooldown_until == {}
        finally:
            s2.shutdown()
    finally:
        s.shutdown()
