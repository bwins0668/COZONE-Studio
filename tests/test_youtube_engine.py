"""v0.14 G1: the YouTube download chain, offline - the real worker, yt-dlp's real ``process_ie_result`` (YoutubeIE's
extraction replaced by synthetic info dicts, tests/yt_local.py), ``YtdlRunner``, ``MediaDownloader`` against a fake
googlevideo on 127.0.0.1 and the bundled FFmpeg's mux.

Covered: the file name (Beijing date, the id with '~' for '_' in every position, the title), the channel folder by its
UC id (also after the channel was renamed), the id ledger, 「保存文案」 and 「仅图片」, 兼容优先 / 画质优先 (H.264 / VP9
by resolution, H.264 first at the same height, AV1 only alone; VP9 + Opus and AV1 muxed into .mp4), 1080x1920 Shorts
and the quality cap, the size cap before any request, dry runs that write nothing, the pre-roll wait
(``available_at``), a retitled video not fetched again, ``&list=`` links that download the one video, links of no
video / channel / playlist refused, the ``fetch(refresh=)`` callable (one re-extraction per video, the same format's
new URL) and - with G4's hook - the resume from the .part after a 403, yt-dlp's own download for streams that are
no plain HTTPS file (one fragment connection under a speed limit).
"""
from __future__ import annotations

import itertools
import json
import time
from pathlib import Path

import pytest

import yt_local as YT
from cozone.core.library import parse_stem
from cozone.engines import base, common
from cozone.engines import youtube_engine as YE

WATCH = "https://www.youtube.com/watch?v={id}"
DAY = "20240530"                            # 1717000000 = 2024-05-29 16:26 UTC = 2024-05-30 00:26 in Beijing


@pytest.fixture
def world(monkeypatch, og_tmp, fresh_appdata):
    w = YT.World(monkeypatch, og_tmp)
    yield w
    w.close()


def one_ok(r: YT.Result) -> Path:
    ok = r.files("ok")
    assert len(ok) == 1 and not r.errors, (r.files(), r.errors, r.logs("warn"))
    return Path(ok[0][1])


# ====================================================================== names, folders, ledger, captions
def test_a_video_end_to_end(world):
    vid = "a_bcdEFghij"
    world.video(vid, title="我的视频：标题", heights=(1080, 720), codecs=("avc1", "vp9"))
    r = world.run(WATCH.format(id=vid), captions=True)
    p = one_ok(r)
    assert p.parent == world.folder() and p.name == f"{DAY}_a~bcdEFghij_我的视频：标题.mp4", p.name
    assert YT.probe_streams(p) == ["video:h264", "audio:aac"]
    assert parse_stem(p.stem) == (DAY, "a~bcdEFghij") and common.real_id("a~bcdEFghij") == vid
    assert (p.parent / ".og_done.txt").read_text("utf-8") == f"{vid} 1\n"           # (the real id)
    cap = p.with_suffix(".txt").read_text("utf-8")
    for line in ("平台: youtube", "作者: 测试频道", "发布时间: 2024-05-30", f"链接: https://www.youtube.com/watch?v={vid}",
                 "标题: 我的视频：标题", "标签: tag1, 标签二", "时长: 0:02", "简介第一行\n第二行"):
        assert line in cap, cap
    got = {k for _, k, *_ in world.gv.gets()}
    assert got == {f"{vid}-avc1", f"{vid}-mp4a"}                  # 137 + 140: nothing else was fetched
    assert r.done == {"t": "done", "ok": 1, "skip": 0, "fail": 0, "incomplete": False}
    assert world.fake.calls == [vid] and world.waits == []        # (a pasted video starts at once)


@pytest.mark.parametrize("vid", YT.odd_ids())
def test_ids_with_underscores_and_dashes_anywhere_stay_one_work(world, vid):
    world.video(vid)
    p = one_ok(world.run(WATCH.format(id=vid)))
    tok = common.og_id(vid)
    assert f"_{tok}_" in p.name and "_" not in tok and parse_stem(p.stem)[1] == tok
    assert base.deleted_work_key(p.name) == f"{DAY}_{tok}".casefold()
    assert common._post_token(tok) == tok


def test_the_channel_folder_follows_its_uc_id(world):
    world.video("chanA00000a", channel="旧名字")
    first = one_ok(world.run(WATCH.format(id="chanA00000a")))
    assert first.parent.name == "旧名字"
    assert f"youtube:{YT.UC}" in (first.parent / ".og_account").read_text("utf-8")
    world.video("chanB00000b", channel="新名字", timestamp=1717100000)
    r = world.run(WATCH.format(id="chanB00000b"))
    assert one_ok(r).parent == first.parent
    assert any("作者已改名为 新名字，继续使用原文件夹 旧名字" in m for m in r.logs()), r.logs()


def test_a_retitled_video_is_not_fetched_again(world):
    vid = "retitle0001"
    world.video(vid, title="旧标题")
    first = one_ok(world.run(WATCH.format(id=vid)))
    n_gets = len(world.gv.gets())
    world.video(vid, title="新标题")
    r = world.run(WATCH.format(id=vid))
    assert r.files() == [("skip", str(first), "已下载过")] and not r.errors
    assert len(world.gv.gets()) == n_gets                          # no stream request for it
    assert sorted(p.name for p in first.parent.glob("*.mp4")) == [first.name]


def test_images_only_saves_the_thumbnail_named_like_the_video(world):
    vid = "thumb_00001"
    world.gv.add("thumb-jpg", b"\xff\xd8\xff\xe0 fake jpeg")
    world.video(vid, title="封面", thumbnail=world.gv.url("thumb-jpg", 0) + "&x=.jpg")
    r = world.run(WATCH.format(id=vid), videos=False, images=True, captions=True)
    p = one_ok(r)
    assert p.name == f"{DAY}_thumb~00001_封面.jpg" and p.read_bytes() == b"\xff\xd8\xff\xe0 fake jpeg"
    assert "标题: 封面" in p.with_suffix(".txt").read_text("utf-8")
    assert {k for _, k, *_ in world.gv.gets()} == {"thumb-jpg"} and not (p.parent / ".og_done.txt").exists()
    again = world.run(WATCH.format(id=vid), videos=False, images=True)
    assert again.files() == [("skip", str(p), "已下载过")]


# ====================================================================== formats
@pytest.mark.parametrize("codec, codecs, heights, audio, want, streams", [
    ("compat", ("avc1", "vp9", "av01"), (2160, 1440, 1080, 720), ("mp4a", "opus"), {"vp9", "mp4a"},
     ["video:vp9", "audio:aac"]),
    ("compat", ("avc1", "vp9"), (1080, 720), ("mp4a", "opus"), {"avc1", "mp4a"}, ["video:h264", "audio:aac"]),
    ("compat", ("avc1", "av01"), (4320, 2160, 1080), ("mp4a",), {"avc1", "mp4a"}, ["video:h264", "audio:aac"]),
    ("compat", ("av01",), (1080, 720), ("mp4a", "opus"), {"av01", "mp4a"}, ["video:av1", "audio:aac"]),
    ("compat", ("vp9",), (1080,), ("opus",), {"vp9", "opus"}, ["video:vp9", "audio:opus"]),
    ("best", ("avc1", "vp9", "av01"), (2160, 1080), ("mp4a", "opus"), {"av01", "opus"}, ["video:av1", "audio:opus"]),
])
def test_compat_and_best_formats_muxed_into_mp4(world, codec, codecs, heights, audio, want, streams):
    vid = "formats0001"
    world.video(vid, codecs=codecs, heights=heights, audio=audio)
    p = one_ok(world.run(WATCH.format(id=vid), yt={"codec": codec, "pace": "safe"}))
    assert p.suffix == ".mp4" and YT.probe_streams(p) == streams
    assert {k.split("-", 1)[1] for _, k, *_ in world.gv.gets()} == want


def test_highest_resolution_wins_and_h264_only_at_the_same_height(world):
    """Selection only (real yt-dlp format selection on the engine's own params)."""
    fm = YT.ladder(world.gv, "sel00000001", heights=(1440, 1080, 720), codecs=("avc1", "vp9", "av01"))
    eng = world.engine(WATCH.format(id="sel00000001"))
    try:
        info, problem = eng._select(YT.video_info("sel00000001", fm))
        assert problem is None
        got = [(f["vcodec"], f.get("height"), f["format_id"]) for f in info["requested_formats"]]
        assert got == [("vp9", 1440, "271"), ("none", None, "140")], got
        no_vp9 = [f for f in fm if not f["vcodec"].startswith("vp9")]
        info, _ = eng._select(YT.video_info("sel00000001", no_vp9))
        assert info["requested_formats"][0]["format_id"] == "137"           # AV1 1440 loses to H.264 1080
        same = [f for f in fm if f.get("height") in (1080, None)]
        info, _ = eng._select(YT.video_info("sel00000001", same))
        assert info["requested_formats"][0]["format_id"] == "137"           # 1080: H.264 before VP9 (248)
    finally:
        eng.yr.close()


def test_shorts_and_the_quality_cap(world):
    vid = "short_00001"
    info = world.video(vid, portrait=True, heights=(1080, 720), codecs=("avc1", "vp9"))
    assert (info["formats"][0]["width"], info["formats"][0]["height"]) == (1080, 1920)
    r = world.run(WATCH.format(id=vid), max_height=720)
    one_ok(r)
    assert any("画质上限 720p：选择 720p（原画 1080p）" in m for m in r.logs()), r.logs()
    assert world.itags() == {"136", "140"}                                    # 720x1280 H.264 + AAC
    world2 = world.run(WATCH.format(id=vid))
    assert world2.files()[0][0] == "skip"                                     # (already there)


def test_the_size_cap_skips_before_any_stream_request(world):
    vid = "toobig00001"
    info = world.video(vid)
    for f in info["formats"]:
        f["filesize"] = 3 * base.MB
    r = world.run(WATCH.format(id=vid), max_file_mb=4)
    assert r.files("skip") and r.files("skip")[0][2] == "超过大小上限 4 MB" and not r.files("ok")
    assert world.gv.gets() == [] and not (world.folder() / ".og_done.txt").exists()


def test_a_dry_run_writes_nothing(world):
    vid = "dry_run0001"
    world.video(vid)
    r = world.run(WATCH.format(id=vid), dry_run=True, captions=True)
    ok = r.files("ok")
    assert len(ok) == 1 and ok[0][2] == "dry-run" and not r.errors
    assert world.gv.gets() == [] and not world.out.exists()


def test_a_dry_run_decides_the_size_cap_like_a_real_run(world):
    """Sizes the formats do not tell are probed (HEAD, no content) so a dry run skips what a real run would."""
    vid = "drycap00001"
    world.gv.add_size(f"{vid}-avc1", 3 * base.MB)
    info = world.video(vid, codecs=("avc1",), heights=(720,), audio=("mp4a",))
    for f in info["formats"]:
        f["filesize"] = None
    r = world.run(WATCH.format(id=vid), dry_run=True, max_file_mb=2)
    assert [(s, m) for s, _, m in r.files()] == [("skip", "超过大小上限 2 MB")] and not r.errors, r.files()
    assert world.gv.gets() == [] and any(q[0] == "HEAD" for q in world.gv.requests) and not world.out.exists()
    under = world.run(WATCH.format(id=vid), dry_run=True, max_file_mb=20)
    assert [(s, m) for s, _, m in under.files()] == [("ok", "dry-run")] and world.gv.gets() == []


def test_the_pre_roll_wait_is_honoured(world):
    vid = "preroll0001"
    world.video(vid, available_at=int(time.time()) + 6)
    r = world.run(WATCH.format(id=vid))
    one_ok(r)
    assert len(world.waits) == 1 and 4.0 < world.waits[0] <= 6.5, world.waits
    assert any("片头广告" in m for m in r.logs())


def test_a_watch_link_with_a_list_downloads_that_video_only(world):
    vid = "inlist00001"
    world.video(vid)
    world.fake.listings["/playlist?list=PLog000000000000000000000000000000"] = YT.Listed([[YT.entry("other000001")]])
    r = world.run(f"https://www.youtube.com/watch?v={vid}&list=PLog000000000000000000000000000000&index=3")
    one_ok(r)
    assert world.fake.calls == [vid] and world.fake.pages == 0


@pytest.mark.parametrize("url", ["https://www.youtube.com/watch?x=1", "https://www.youtube.com/premium",
                                 "https://www.youtube.com/shorts", "https://www.youtube.com/playlist?list=%%%",
                                 "https://youtu.be/"])
def test_links_of_no_video_channel_or_playlist_are_refused(world, url):
    r = world.run(url)
    assert len(r.errors) == 1, r.errors
    e = r.errors[0]
    assert e["kind"] == "permanent" and e["msg"] == YE.NOT_A_LINK and not e["need_login"] and not e["need_verify"]
    assert world.fake.calls == [] and world.fake.pages == 0


def test_the_deno_environment_is_set_for_the_run_only(world, monkeypatch, fresh_appdata):
    """DENO_DIR (the app's cache) and DENO_NO_UPDATE_CHECK=1 while the engine runs - yt-dlp's deno provider passes
    os.environ on - and the worker's own values afterwards."""
    import os

    vid = "denoenv0001"
    info = world.video(vid)
    seen = []

    def extract(ie, url):
        seen.append((os.environ.get("DENO_DIR"), os.environ.get("DENO_NO_UPDATE_CHECK")))
        return info

    world.fake.videos[vid] = extract
    monkeypatch.delenv("DENO_DIR", raising=False)
    monkeypatch.setenv("DENO_NO_UPDATE_CHECK", "0")
    one_ok(world.run(WATCH.format(id=vid)))
    assert [(Path(d), n) for d, n in seen] == [(fresh_appdata / "cache" / "deno", "1")], seen
    assert "DENO_DIR" not in os.environ and os.environ["DENO_NO_UPDATE_CHECK"] == "0"


def test_runner_params(world, fresh_appdata):
    from cozone.engines import js_runtime as JR

    for limit, conc, codec in ((0, 4, "compat"), (500, 1, "best")):
        eng = world.engine(WATCH.format(id="params00001"), listing=True, speed_limit_kb=limit,
                           yt={"codec": codec, "pace": "fast"}, date_from="20240101")
        try:
            p = eng.yr.ydl.params
            assert p["concurrent_fragment_downloads"] == conc and p["noplaylist"] is True
            assert p["extractor_args"]["youtube"] == {"raise_incomplete_data": ["true"], "skip": ["hls", "dash"]}
            assert p["extractor_args"]["youtubetab"] == {"approximate_date": ["true"]}       # (a dated listing)
            assert "no-youtube-unavailable-videos" in p["compat_opts"]                       # (one page request)
            assert p["remote_components"] == set() and p["js_runtimes"] == {"deno": {"path": JR.deno_path()}}
            assert Path(p["cachedir"]) == fresh_appdata / "cache" / "yt-dlp"
            if codec == "compat":
                assert p["format"] == YE.FORMAT_COMPAT and p["format_sort"] == list(YE.SORT_COMPAT)
            else:
                assert "format" not in p and "format_sort" not in p
            assert eng.yt == {"codec": codec, "pace": "fast"}
        finally:
            eng.yr.close()
    eng = world.engine(WATCH.format(id="params00001"), yt=None)
    try:
        assert eng.yt == {"codec": "compat", "pace": "safe"}                                 # (--cli, the probe)
        assert "youtubetab" not in eng.yr.ydl.params["extractor_args"]
    finally:
        eng.yr.close()


# ====================================================================== real format lists (recorded 2026-11-06)
FIX = Path(__file__).resolve().parent / "fixtures" / "youtube"


def real_info(world, vid: str) -> dict:
    rec = json.loads((FIX / f"formats_{vid}.json").read_text("utf-8"))
    fmts = []
    for i, f in enumerate(rec["formats"]):
        key = f"fx-{vid}-{i}"
        world.gv.add_size(key, f.get("filesize") or 1000)
        g = {k: v for k, v in f.items() if k not in ("client", "has_n") and v is not None}
        g["url"] = world.gv.url(key, f["format_id"], f["client"] or "")
        g.setdefault("protocol", "https")
        fmts.append(g)
    info = YT.video_info(vid, fmts, duration=rec["duration"])
    return {**info, "_rec": rec}


@pytest.mark.parametrize("vid", ["jNQXAC9IVRw", "mN0zPOpADL4"])
def test_the_rules_on_real_format_lists(world, vid):
    info = real_info(world, vid)
    rec = info.pop("_rec")
    assert not YE.visionos_only(info["formats"])
    assert {f["client"] for f in rec["formats"]} >= {"TVHTML5", "VISIONOS"}
    assert all(f["has_n"] for f in rec["formats"] if f["client"] == "TVHTML5")       # (n solved by deno)
    assert all(f["acodec"] != "none" and f["vcodec"] == "none" for f in rec["formats"] if f["client"] == "VISIONOS")
    eng = world.engine(WATCH.format(id=vid))
    try:
        chosen, problem = eng._select(info)
        assert problem is None
        v, a = chosen["requested_formats"]
        pool = [f for f in info["formats"] if str(f.get("vcodec", "none"))[:4] in ("avc1", "vp9", "vp09")]
        top = max(min(f["width"], f["height"]) for f in pool)
        assert min(v["width"], v["height"]) == top and str(v["vcodec"])[:4] in ("avc1", "vp9", "vp09")
        if any(f["vcodec"].startswith("avc1") and min(f["width"], f["height"]) == top for f in pool):
            assert v["vcodec"].startswith("avc1")
        assert a["acodec"].startswith("mp4a")
        if rec["chosen_compat"]:
            assert [v["format_id"], a["format_id"]] == rec["chosen_compat"]          # (what the live run took)
        only_vision = [dict(f, url=f["url"].replace("c=TVHTML5", "c=VISIONOS")) for f in info["formats"]]
        assert YE.visionos_only(only_vision)
    finally:
        eng.yr.close()


def test_the_recorded_channel_listing_shape(world):
    rec = json.loads((FIX / "listing_jawed.json").read_text("utf-8"))["channel_root"]
    meta = rec["meta"]
    vid = rec["tabs"][0]["entries"][0]["id"]
    world.video(vid, channel=meta["channel"], channel_id=meta["channel_id"])
    world.fake.listings["/@jawed"] = YT.Listed([[{**e, "_type": "url", "ie_key": "Youtube"}
                                                 for e in rec["tabs"][0]["entries"]]], title=meta["title"],
                                               webpage_url=meta["webpage_url"],
                                               meta={k: meta[k] for k in ("id", "channel", "channel_id", "uploader",
                                                                          "uploader_id")})
    r = world.run(rec["url"])
    p = one_ok(r)
    assert p.parent == world.out / "youtube" / "jawed" and world.fake.pages == 1
    assert f"youtube:{meta['channel_id']}" in (p.parent / ".og_account").read_text("utf-8")


# ====================================================================== refresh (403 / expired URLs)
def test_the_refresh_callable_resolves_the_video_once(world):
    vid = "refresh0001"
    tokens = itertools.count(1)
    world.fake.videos[vid] = lambda ie, url: YT.video_info(vid, YT.ladder(world.gv, vid, tok=f"t{next(tokens)}"))
    eng = world.engine(WATCH.format(id=vid))
    try:
        ref = YE._Refresher(eng, WATCH.format(id=vid), vid)
        assert not ref.used
        v = ref.hook({"format_id": "137"})()
        a = ref.hook({"format_id": "140"})("old url", reason=403)          # (any arguments)
        assert len(v) == 1 and "itag=137" in v[0] and "tok=t1" in v[0] and "tok=t1" in a[0] and "itag=140" in a[0]
        assert ref.hook({"format_id": "137"})() == []                      # once per format
        assert world.fake.calls == [vid] and ref.used
    finally:
        eng.yr.close()


def test_fetch_gets_the_refresh_callable(world, monkeypatch):
    vid = "refhook0001"
    world.video(vid)
    seen = []
    real = base.MediaDownloader.fetch

    def spy(self, url, path, headers=None, size=None, refresh=None):
        seen.append((Path(path).name, callable(refresh), size))
        return real(self, url, path, headers, size)

    monkeypatch.setattr(base.MediaDownloader, "fetch", spy)
    one_ok(world.run(WATCH.format(id=vid)))
    assert len(seen) == 2 and all(c for _, c, _ in seen) and all(s for _, _, s in seen), seen


def test_a_403_halfway_resolves_once_and_resumes_from_the_part(world):
    vid = "resume00001"
    size = 3 * base.MB
    world.gv.add_size(f"{vid}-mux", size)
    tokens = itertools.count(1)

    def info(ie, url):
        f = YT.fmt(world.gv, f"{vid}-mux", 18, vcodec="avc1.42001E", acodec="mp4a.40.2", width=640, height=360,
                   tok=f"t{next(tokens)}")
        return YT.video_info(vid, [f])

    world.fake.videos[vid] = info
    world.gv.cut(f"{vid}-mux", at=size // 2)
    p = one_ok(world.run(WATCH.format(id=vid), chunks=1))
    assert p.read_bytes() == YT.pattern_at(0, size)
    gets = world.gv.gets(f"{vid}-mux")
    assert world.fake.calls == [vid, vid]                              # one re-extraction
    fresh = [g for g in gets if g[5] == "t2"]
    assert fresh and fresh[0][2] >= size // 2 - 1 and all(g[2] > 0 for g in fresh), gets


# ====================================================================== yt-dlp's own download
def test_streams_that_are_no_plain_file_go_to_yt_dlps_own_download(world):
    vid = "fragment001"
    data = YT.media("h264")
    world.gv.add(f"{vid}-frag", data)
    half = len(data) // 2
    frags = [{"url": world.gv.url(f"{vid}-frag", 18) + f"&range=0-{half - 1}"},
             {"url": world.gv.url(f"{vid}-frag", 18) + f"&range={half}-{len(data) - 1}"}]
    f = {"format_id": "18", "url": frags[0]["url"], "ext": "mp4", "vcodec": "avc1.42001E", "acodec": "mp4a.40.2",
         "width": 320, "height": 180, "protocol": "http_dash_segments", "fragments": frags, "filesize": len(data)}
    world.fake.videos[vid] = YT.video_info(vid, [f])
    r = world.run(WATCH.format(id=vid), speed_limit_kb=4096)
    p = one_ok(r)
    assert p.read_bytes() == data and (p.parent / ".og_done.txt").read_text("utf-8") == f"{vid} 1\n"
    assert world.fake.calls == [vid, vid]                              # (resolved afresh before yt-dlp downloads)
    got = [(g[2], g[3], g[4]) for g in world.gv.gets(f"{vid}-frag")]
    assert got == [(0, half - 1, 200), (half, len(data) - 1, 200)]     # googlevideo's range= answers 200 + the slice


def test_a_failed_chunked_stream_keeps_its_progress_for_the_next_run(world, monkeypatch):
    """A big stream whose last range keeps failing (5xx): MediaDownloader keeps its .part and chunk table
    (``fetch(refresh=)``).  yt-dlp's own download is not run over it - it writes the same <stem>.f<id>.<ext>.part and
    would resume a chunked one by its size, holes and all -; the next run resumes it and fetches only what is
    missing."""
    import os

    vid = "keeppart001"
    size = 20 * base.MB
    world.gv.add_size(f"{vid}-v", size)
    world.gv.add_size(f"{vid}-a", base.MB)
    v = YT.fmt(world.gv, f"{vid}-v", 137, vcodec="avc1.640028", width=1920, height=1080, tbr=4000.0)
    a = YT.fmt(world.gv, f"{vid}-a", 140, acodec="mp4a.40.2", ext="m4a", abr=128.0, tbr=128.0)
    world.fake.videos[vid] = YT.video_info(vid, [v, a])
    monkeypatch.setattr(YE, "merge_streams", lambda ffmpeg, inputs, final, em=None, timeout=900:
                        os.replace(inputs[0], final))               # (synthetic streams: the video is the file)
    monkeypatch.setattr(base, "_retry_sleep", lambda attempt, retry_after=None: None)
    # 4 ranges of 5 MB, each in requests of at most 4 MB: the last request of the 4th range (from 19 MB) never comes,
    # so at least its first 4 MB are kept whatever the other ranges got meanwhile
    world.gv.deny(f"{vid}-v", status=500, times=1000, after=19 * base.MB)
    r = world.run(WATCH.format(id=vid))
    assert not r.files("ok") and [e["kind"] for e in r.errors] == ["transient"], r.errors
    assert "已保留下载进度" in r.errors[0]["msg"] and not any("改用 yt-dlp 下载" in m for m in r.logs("warn"))
    assert world.fake.calls == [vid] and list(world.folder().glob("*.f137.mp4.ogstream.part"))
    world.gv.denials.clear()
    n = len(world.gv.gets(f"{vid}-v"))
    p = one_ok(world.run(WATCH.format(id=vid)))
    assert p.read_bytes() == YT.pattern_at(0, size)
    resumed = [g for g in world.gv.gets(f"{vid}-v")[n:] if g[4] in (200, 206)]
    assert resumed and sum(g[3] - g[2] + 1 for g in resumed) <= size - 3 * base.MB, resumed     # (it resumed)
    assert not list(world.folder().glob("*.part*"))


def test_images_only_takes_the_best_thumbnail_of_an_unprocessed_result(world, monkeypatch):
    """YoutubeIE's result before processing has no ``thumbnail`` and lists YouTube's guessed names after the player's
    own, the small frame captures (…/3.jpg) last: the cover is the best there is, in yt-dlp's own order - here
    maxresdefault is missing (an older video), so hq720 of the same type."""
    vid = "bestthumb01"
    names = ("maxresdefault", "hq720", "sddefault", "hqdefault", "0", "mqdefault", "default", "sd1", "sd2", "sd3",
             "hq1", "hq2", "hq3", "mq1", "mq2", "mq3", "1", "2", "3")
    base_url = f"http://127.0.0.1:{world.gv.port}"
    thumbs = [{"url": f"{base_url}/vi/{vid}/hqdefault.jpg?sqp=x&id=th-player", "width": 480, "height": 360}]
    thumbs += [{"url": f"{base_url}/vi{'_webp' if ext == 'webp' else ''}/{vid}/{n}.{ext}?id=th-{n}-{ext}"}
               for n in names for ext in ("webp", "jpg")]
    for t in thumbs:                                             # (yt-dlp's preference of each)
        i = next((i for i, n in enumerate(names) if f"/{vid}/{n}." in t["url"]), len(names))
        t["preference"] = (0 if ".webp" in t["url"] else -1) - 2 * i
    for key in ("th-player", "th-hq720-webp", "th-hq720-jpg", "th-hqdefault-webp", "th-3-jpg", "th-3-webp"):
        world.gv.add(key, f"image {key}".encode())
    info = world.video(vid, title="封面")
    info["thumbnails"], info["thumbnail"] = thumbs, None
    monkeypatch.setattr(base, "_retry_sleep", lambda attempt, retry_after=None: None)
    p = one_ok(world.run(WATCH.format(id=vid), videos=False, images=True))
    assert p.name == f"{DAY}_{common.og_id(vid)}_封面.webp" and p.read_bytes() == b"image th-hq720-webp"
    gets = world.gv.gets()
    assert [g[1] for g in gets] == ["th-maxresdefault-webp", "th-hq720-webp"] and gets[0][4] == 404, gets
    assert YE.YouTubeEngine._thumbs({"thumbnails": thumbs})[:2] == [thumbs[1]["url"], thumbs[3]["url"]]


def test_stream_and_merge_temps_are_no_saved_video(og_tmp):
    from cozone.engines import yt_listing as YL

    vid = "tmp_0000001"
    folder = og_tmp / "ch"
    folder.mkdir()
    stem = f"{DAY}_{common.og_id(vid)}_标题"
    for name in (f"{stem}.f137.mp4.ogstream", f"{stem}.f251-drc.webm.ogstream", f"{stem}.mp4.part",
                 f"{stem}.mp4.temp", f"{stem}.f137.mp4.ogstream.part.json"):
        (folder / name).write_bytes(b"x")
    fallback = folder / YE.FALLBACK_TEMP
    fallback.mkdir()
    for name in (f"{stem}.temp.mp4", f"{stem}.f137.mp4", f"{stem}.f251-drc.webm"):
        (fallback / name).write_bytes(b"x")
    assert YL.Ledger(folder).known(vid) == []
    (folder / f"{stem}.mp4").write_bytes(b"x")
    assert YL.Ledger(folder).known(vid) == [folder / f"{stem}.mp4"]


def test_a_failed_direct_download_falls_back_once(world):
    vid = "fallback001"
    world.video(vid, codecs=("avc1",), heights=(720,), audio=("mp4a",))
    world.gv.deny(f"{vid}-avc1", status=500, times=3)                  # MediaDownloader's attempts all fail
    r = world.run(WATCH.format(id=vid))
    p = one_ok(r)
    assert YT.probe_streams(p) == ["video:h264", "audio:aac"]
    assert any("改用 yt-dlp 下载" in m for m in r.logs("warn")), r.logs("warn")
    assert not (p.parent / YE.FALLBACK_TEMP).exists(), "completed fallback leaves no empty temporary directory"


def test_events_carry_no_need_login_ever(world):
    from yt_dlp.utils import ExtractorError

    world.fake.videos["login000001"] = ExtractorError("Please log in or sign in to view this; login required",
                                                      expected=True, video_id="login000001")
    r = world.run(WATCH.format(id="login000001"))
    assert len(r.errors) == 1 and r.errors[0]["kind"] != "need_login" and not r.errors[0]["need_login"]
    assert json.dumps(r.errors[0], ensure_ascii=False).count("need_verify\": true") == 0
