"""v0.11 integration of the engine side (offline): deleted works, listing markers, single-work links.

* E1 deleted works and captions: a post deleted from the library (media + caption in ``.og_deleted.txt``) gets no
  orphan caption back (``base.write_caption`` / ``caption_exists``) and the incremental ledgers count its caption as
  present, so the next 微博 / 小红书 update requests no detail / note page for it; a caption that merely went missing
  is still written
* E2 deleted works never come back through gallery-dl's own downloader (``gdl_runner.skip_deleted_works``: same
  「已存在」 skip and per-post streak as a file on disk), yt-dlp's own download (``YtdlRunner`` match filter) or the
  B站 direct path with streams it cannot fetch itself (the target name is checked first); B站's ``.og_done.txt``
  counts a deleted video as downloaded (not extracted again, the incremental stop as usual)
* E3 B站 合集 / 收藏夹 runs clear the marker the worker left after an interrupted run
* E5 a pasted single-work link (also a share link that resolves to one work) downloads a deleted work again and
  drops its record; profile runs keep skipping it; the switch never outlives the task
* E6 抖音: files that fail in an anonymous run cut at the anonymous limit keep the marker (``failed``, then
  ``gaveup``) while the limit itself stays on record for the first logged-in run

(E4, TikTok full scans without post pages, is covered in tests/test_incremental_tiktok.py.)
"""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

import test_engine_parsers as TEP
import test_gdl_media as TGM
import test_weibo_visitor as TWV
import test_xhs_engine as TXE
from cozone.core import trash, worker
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base, common
from cozone.engines import gdl_runner as GDL
from cozone.engines import weibo_engine as WBE
from cozone.engines import xiaohongshu_engine as XE
from cozone.engines.common import IncompleteMarker

# the B站 replay fixture of test_engine_parsers (FakeSession, FakeRunner, no grabbing) and its autouse no-sleep
bl, _no_sleep = TEP.bl, TEP._no_sleep
FIX = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(autouse=True)
def _switches(monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)
    base.set_ignore_deleted(False)
    yield
    base.set_ignore_deleted(False)


# ====================================================================== E1: captions of deleted posts
def test_write_caption_leaves_a_deleted_post_alone(og_tmp):
    folder = og_tmp / "x" / "someone"
    folder.mkdir(parents=True)
    trash.record_deleted([str(folder / "20260101_111_1.jpg"), str(folder / "20260101_111.txt")])
    kw = dict(platform="x", author="a", date="20260101", url="u", text="t")
    assert base.write_caption(folder, "20260101_111", **kw) is False and not (folder / "20260101_111.txt").exists()
    assert base.caption_exists(folder / "20260101_111.txt")
    assert base.write_caption(folder, "20260101_222", **kw) is True, "another post: written as before"
    trash.record_deleted([str(folder / "20260102_333_1.mp4")])          # only the media were recorded
    assert base.write_caption(folder, "20260102_333", **kw) is False, "the same work (day + id) is deleted"
    base.set_ignore_deleted(True)                                       # a pasted single-work link
    assert base.write_caption(folder, "20260101_111", **kw) is True
    assert base.take_revived() == [], "a caption is no download of the work"


def _wb(monkeypatch, out, sess, **opts):
    """The 微博 engine against the fake weibo.com of tests/test_weibo_visitor.py (FakeDownloader: existence through
    ``base.file_exists`` as in a real run, captions really written)."""
    monkeypatch.setattr(WBE.time, "sleep", lambda s: None)
    monkeypatch.setattr(WBE, "make_session", lambda spec, headers=None: sess)
    monkeypatch.setattr(WBE, "MediaDownloader", TEP.FakeDownloader)
    TEP.FakeDownloader.instances.clear()
    em = TEP.FakeEm()
    WBE.WeiboEngine().run(TEP.spec_for("weibo", f"https://weibo.com/u/{TWV.UID}", out, kind="profile", **opts), em)
    return em, TEP.FakeDownloader.instances[-1]


def test_weibo_deleted_post_needs_no_detail_page_and_gets_no_caption(monkeypatch, og_tmp):
    st = TWV.statuses()
    em, dl = _wb(monkeypatch, og_tmp, TWV.session(st))                 # the first, full download (captions on)
    for _, p, _ in dl.files:
        p.write_bytes(b"x")
    folder = og_tmp / "weibo" / "人民日报"
    m0, m2 = TWV.MIDS[0], TWV.MIDS[2]                                   # two image-wall posts
    day = {m: WBE._ymd({"mid": str(m)}) for m in (m0, m2)}
    gone = sorted(folder.glob(f"{day[m0]}_{m0}*"))
    assert len(gone) == 3                                               # 2 pictures + the caption
    for p in gone:
        p.unlink()
    trash.record_deleted([str(p) for p in gone])                        # what 删除到回收站 records
    (folder / f"{day[m2]}_{m2}.txt").unlink()                           # a caption that went missing: not deleted
    sess = TWV.session(st)
    em, dl = _wb(monkeypatch, og_tmp, sess, stop_on_existing=4)
    shows = [c[2]["params"]["id"] for c in sess.calls if "statuses/show" in c[1]]
    assert shows == [str(m2)], "no statuses/show for the deleted post (it used to be asked on every update)"
    assert not (folder / f"{day[m0]}_{m0}.txt").exists(), "no orphan caption of the deleted post"
    assert (folder / f"{day[m2]}_{m2}.txt").exists(), "a missing caption is still written"
    assert em.ok == 0 and "增量更新：连续 4 个作品都已下载过" in em.text()


def _xhs(monkeypatch, out, ps, **opts):
    """The 小红书 engine on a profile with the doubles of tests/test_xhs_engine.py (logged in, no hidden browser)."""
    monkeypatch.setattr(XE, "MIN_SLEEP", 0.0)
    ps.cookies.set("web_session", "040069b0fixture", domain=".xiaohongshu.com", path="/")
    ms = TXE.media()
    monkeypatch.setattr(XE, "make_session", lambda spec, headers=None: ms if headers else ps)
    monkeypatch.setattr(XE, "anonymous_session", lambda spec: TXE.AnonSession(ps.handler))
    o = dict(sleep=0, timeout=5, file_workers=1, chunks=1, captions=True)
    o.update(opts)
    em = TXE.Em()
    XE.XiaohongshuEngine().run(TaskSpec(url=TXE.PROFILE_URL, platform="xiaohongshu", kind="profile",
                                        out_dir=str(out), options=TaskOptions(**o)), em)
    return em


def test_xhs_deleted_note_needs_no_note_page_and_gets_no_caption(monkeypatch, og_tmp):
    st, notes = TXE.open_profile(3)
    _xhs(monkeypatch, og_tmp, TXE.pages(profile=st, notes=notes))      # the first run: 3 notes + captions
    folder = og_tmp / "xiaohongshu" / "呆猫八条"
    n0, n1 = "6ae715930000000025010000", "6ae715930000000025010001"
    gone = sorted(folder.glob(f"*_{n0}*"))
    assert len(gone) == 3                                               # 2 images + the caption
    for p in gone:
        p.unlink()
    trash.record_deleted([str(p) for p in gone])
    cap1 = next(folder.glob(f"*_{n1}.txt"))
    cap1.unlink()                                                       # a caption that went missing: not deleted
    ps = TXE.pages(profile=st, notes=notes)
    em = _xhs(monkeypatch, og_tmp, ps, stop_on_existing=3)
    assert "增量更新：连续 3 个作品都已下载过" in em.text()
    asked = [u for u in ps.urls() if "/user/profile/" not in u]
    assert len(asked) == 1 and n1 in asked[0], "only the note whose caption is missing, no page of the deleted one"
    assert cap1.exists() and not list(folder.glob(f"*_{n0}*")), "no orphan caption of the deleted note"


# ====================================================================== v0.12: full scans reopen no post
# (a v0.12 planning probe: v0.11 asked 0 / 20 / 20 小红书 note pages and 0 / 5 / 5 微博
# statuses/show for the three run kinds)
RUN_KINDS = (("只补新内容", dict(stop_on_existing=10), False),
             ("标记强制的完整扫描", dict(stop_on_existing=10), True),
             ("stop_on_existing=0（重试 / 取消「只补新内容」）", dict(stop_on_existing=0), False))


def _force(folder: Path) -> None:
    IncompleteMarker(folder).set("上次运行被中断（测试）")


def test_full_scans_ask_no_note_page_of_a_downloaded_xhs_note(monkeypatch, og_tmp):
    n = 20
    st, notes = TXE.open_profile(n)
    _xhs(monkeypatch, og_tmp, TXE.pages(profile=st, notes=notes))     # the first run: every note
    folder = og_tmp / "xiaohongshu" / "呆猫八条"
    n0, n1 = "6ae715930000000025010000", "6ae715930000000025010001"
    gone = sorted(folder.glob(f"*_{n0}*"))
    for p in gone:
        p.unlink()
    trash.record_deleted([str(p) for p in gone])                       # deleted from the library
    for label, opts, force in RUN_KINDS:
        if force:
            _force(folder)
        ps = TXE.pages(profile=st, notes=notes)
        em = _xhs(monkeypatch, og_tmp, ps, **opts)
        asked = [u for u in ps.urls() if "/user/profile/" not in u]
        assert asked == [], f"{label}: {len(asked)} note pages asked again"
        assert not em.names() and not list(folder.glob(f"*_{n0}*")), label
        if force:
            assert "做一次完整扫描" in em.text("warn") and not IncompleteMarker(folder).exists()
    # a file that went missing: that note (only) is asked again, its file fetched
    lost = sorted(folder.glob(f"*_{n1}_1.*"))[0]
    lost.unlink()
    ps = TXE.pages(profile=st, notes=notes)
    em = _xhs(monkeypatch, og_tmp, ps, stop_on_existing=0)
    asked = [u for u in ps.urls() if "/user/profile/" not in u]
    assert len(asked) == 1 and n1 in asked[0] and lost.exists()
    # OG_XHS_REFETCH=1 restores v0.11: a full scan asks every page again (not the deleted note's: it is complete)
    monkeypatch.setenv("OG_XHS_REFETCH", "1")
    ps = TXE.pages(profile=st, notes=notes)
    _xhs(monkeypatch, og_tmp, ps, stop_on_existing=0)
    assert len([u for u in ps.urls() if "/user/profile/" not in u]) == n


def test_a_changed_caption_option_asks_the_xhs_notes_again(monkeypatch, og_tmp):
    st, notes = TXE.open_profile(3)
    _xhs(monkeypatch, og_tmp, TXE.pages(profile=st, notes=notes), captions=False)
    ps = TXE.pages(profile=st, notes=notes)
    _xhs(monkeypatch, og_tmp, ps, stop_on_existing=0)                  # captions wanted now
    assert len([u for u in ps.urls() if "/user/profile/" not in u]) == 3
    assert len(list((og_tmp / "xiaohongshu" / "呆猫八条").glob("2026*.txt"))) == 3
    ps = TXE.pages(profile=st, notes=notes)
    _xhs(monkeypatch, og_tmp, ps, stop_on_existing=0)
    assert [u for u in ps.urls() if "/user/profile/" not in u] == []


def test_full_scans_ask_no_statuses_show_of_a_downloaded_weibo_post(monkeypatch, og_tmp):
    st = TWV.statuses()
    em, dl = _wb(monkeypatch, og_tmp, TWV.session(st))                 # the first, full download
    for _, p, _ in dl.files:
        p.write_bytes(b"x")
    folder = og_tmp / "weibo" / "人民日报"
    m0, m2 = TWV.MIDS[0], TWV.MIDS[2]
    gone = sorted(folder.glob(f"*_{m0}*"))
    for p in gone:
        p.unlink()
    trash.record_deleted([str(p) for p in gone])                       # an image-wall post deleted from the library
    for label, opts, force in RUN_KINDS:
        if force:
            _force(folder)
        sess = TWV.session(st)
        em, _ = _wb(monkeypatch, og_tmp, sess, **opts)
        shows = [c for c in sess.calls if "statuses/show" in c[1]]
        assert shows == [], f"{label}: {len(shows)} statuses/show"
        assert em.ok == 0 and not list(folder.glob(f"*_{m0}*")), label
    # a missing file brings its post back through statuses/show, in a full scan as well
    day2 = WBE._ymd({"mid": str(m2)})
    (folder / f"{day2}_{m2}_2.jpg").unlink()
    sess = TWV.session(st)
    em, dl = _wb(monkeypatch, og_tmp, sess, stop_on_existing=0)
    assert [c[2]["params"]["id"] for c in sess.calls if "statuses/show" in c[1]] == [str(m2)]
    assert [p.name for _, p, _ in dl.files if not p.exists()] == [f"{day2}_{m2}_2.jpg"]


def test_newly_wanted_videos_ask_the_weibo_post_again_in_a_full_scan(monkeypatch, og_tmp):
    st = TWV.statuses()
    m0 = TWV.MIDS[0]
    st[m0]["pic_infos"][st[m0]["pic_ids"][1]].update(type="livephoto", video="https://v/live.mov")
    em, dl = _wb(monkeypatch, og_tmp, TWV.session(st), videos=False)   # the live part planned, not fetched
    for _, p, _ in dl.files:
        p.write_bytes(b"x")
    sess = TWV.session(st)
    _wb(monkeypatch, og_tmp, sess, stop_on_existing=0, videos=True)
    assert [c[2]["params"]["id"] for c in sess.calls if "statuses/show" in c[1]] == [str(m0)]


# ====================================================================== E2: gallery-dl's / yt-dlp's own downloads
def test_gallery_dl_own_downloader_skips_deleted_works_like_files_on_disk(monkeypatch, og_tmp):
    """gallery-dl's own download path (here: ``native_download=False``, what the compat fallback uses): a deleted
    work is skipped as 「已存在」 without a request and counts for the per-post streak like a file on disk."""
    from gallery_dl import path as gpath

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    cdn = TGM.LocalCDN({"a.jpg": b"A" * 400, "b.jpg": b"B" * 300, "c.jpg": b"C" * 200})
    try:
        msgs: list = []
        for tid, name in ((103, "c.jpg"), (102, "b.jpg"), (101, "a.jpg")):          # newest first
            msgs += [("dir", {"tweet_id": tid}),
                     ("url", cdn.url("media", name), {"tweet_id": tid, "num": 1, "extension": "jpg"})]
        TGM.install_fake_extractor(monkeypatch, msgs, "https://x.com", "https://x.com/i/status/")
        folder = og_tmp / "x" / "someone"
        folder.mkdir(parents=True)
        (folder / "20260101_103_1.jpg").write_bytes(b"old")                # on disk
        trash.record_deleted([str(folder / "20260101_102_1.jpg")])          # deleted from the library
        exists = gpath.PathFormat.exists

        def go(**opts):
            em, rec = TGM.make_em()
            spec = TGM.spec_for("x", "https://x.com/someone", og_tmp, kind="profile", captions=False, **opts)
            GDL.run_gallery_dl(spec, em, "https://x.com/i/status/1", directory=["x", "someone"],
                               filename="20260101_{tweet_id}_{num}.{extension}", post_key_fields=("tweet_id",),
                               native_download=False)
            return em, rec

        em, rec = go(stop_on_existing=2)
        assert (em.ok, em.skip, em.fail) == (0, 2, 0) and cdn.stats.requests == []
        assert [Path(e["path"]).name for e in rec.files("skip")] == ["20260101_103_1.jpg", "20260101_102_1.jpg"]
        assert all(e["msg"] == "已存在" for e in rec.files("skip"))
        assert "增量更新：连续 2 个作品" in rec.text(), "the deleted post counts for the streak like one on disk"
        assert gpath.PathFormat.exists is exists, "gallery-dl is unpatched after the run"
        # a full run: the missing post comes through gallery-dl's own downloader, the deleted one still does not
        em, rec = go(stop_on_existing=0)
        assert (em.ok, em.skip, em.fail) == (1, 2, 0)
        assert (folder / "20260101_101_1.jpg").read_bytes() == b"A" * 400
        assert not (folder / "20260101_102_1.jpg").exists() and not cdn.stats.for_path("b.jpg")
    finally:
        cdn.close()


def _bili_info() -> dict:
    """The recorded yt-dlp info of a B站 video (formats point at the real CDN: never downloaded here)."""
    d = json.loads((FIX / "bilibili" / "ytdlp_formats.json").read_text("utf-8"))["data"]
    info = {k: v for k, v in d.items() if k != "formats"}
    info["formats"] = [dict(f) for f in d["formats"]]
    info["_type"] = "video"
    return info


def _runner(spec, em, folder, **kw):
    from cozone.engines import bilibili_engine as BLE
    from cozone.engines.ytdl_runner import YtdlRunner

    yr = YtdlRunner(spec, em, str(folder / BLE.OUTNAME), extra_opts={"format": "bv*+ba/b"}, **kw)
    yr.ydl.params["simulate"] = True            # safety net: whatever happens, yt-dlp downloads nothing here
    return yr


def test_ytdl_own_download_skips_a_deleted_video(og_tmp):
    spec = TEP.spec_for("bilibili", "https://www.bilibili.com/video/BV1wP4y1P72h", og_tmp, kind="collection")
    info0 = _bili_info()
    day = common.day_str(info0["timestamp"])
    folder = og_tmp / "bilibili" / "up"
    folder.mkdir(parents=True)
    trash.record_deleted([str(folder / f"{day}_{info0['id']}_旧标题.mp4")])    # deleted under an older title

    def hook(info):                                     # the B站 caption hook's way: next to the media file
        p = Path(info["filepath"])
        base.write_caption(p.parent, p.stem, platform="bilibili", author="a", date=day, url="u", text="t")

    em = TEP.FakeEm()
    with _runner(spec, em, folder, caption_hook=hook) as yr:
        yr.ydl.process_ie_result(_bili_info(), download=True)          # yt-dlp's own download path
    (status, path, msg), = em.files
    assert (status, msg) == ("skip", "已存在") and Path(path).name.startswith(f"{day}_{info0['id']}_")
    assert (yr.ok, yr.skip, yr.fail) == (0, 1, 0) and not list(folder.glob(f"{day}_*"))
    # a video that was not deleted goes on to yt-dlp's own download as before (simulated here: no event)
    em2 = TEP.FakeEm()
    with _runner(spec, em2, og_tmp / "bilibili" / "other") as yr2:
        yr2.ydl.process_ie_result(_bili_info(), download=True)
        assert em2.files == [] and yr2.skip == 0
        info = yr2.ydl.process_ie_result(_bili_info(), download=False)
        planned = Path(yr2.ydl.prepare_filename(info))
        planned.parent.mkdir(parents=True, exist_ok=True)
        planned.write_bytes(b"v")
        assert yr2._deleted(info) == "", "a file on disk is left to yt-dlp's own check"


def test_bilibili_direct_path_checks_the_target_before_the_streams(og_tmp):
    """Streams the direct path cannot fetch (fragments) used to raise before the target name was checked, so a
    deleted video fell back to yt-dlp's own download (another extraction)."""
    from cozone.engines import bilibili_engine as BLE

    spec = TEP.spec_for("bilibili", "https://www.bilibili.com/video/BV1wP4y1P72h", og_tmp, kind="collection")
    em = TEP.FakeEm()
    eng = BLE.BilibiliEngine()
    eng.spec, eng.em = spec, em
    folder = og_tmp / "bilibili" / "up"
    folder.mkdir(parents=True)
    with _runner(spec, em, folder) as yr:
        info = yr.ydl.process_ie_result(_bili_info(), download=False)
        planned = Path(yr.ydl.prepare_filename(info))
        for f in info["requested_formats"]:
            f["fragments"] = [{"url": "https://example.invalid/seg"}]
        trash.record_deleted([str(planned)])
        eng._fetch_video(yr, info)
        assert em.files == [("skip", str(planned), "已存在")] and yr.skip == 1
        trash.forget_deleted(folder, names=[planned.name])
        with pytest.raises(RuntimeError, match="不支持直连"):            # not deleted: the fallback as before
            eng._fetch_video(yr, info)


def test_bilibili_deleted_video_is_done_for_incremental_updates(bl, og_tmp):
    """``.og_done.txt`` (``_Done``) counts a video deleted from the library as downloaded: an update no longer extracts
    it again (yt-dlp's view / playurl requests, on every update) and it no longer breaks the run of known videos that
    stops the listing; a pasted link of it (``IGNORE_DELETED``) still downloads it."""
    from cozone.engines import bilibili_engine as BLE

    arch = TEP.load("bilibili", "space_archives_page1")["archives"]
    url = "https://space.bilibili.com/528182630"
    eng, spec, em, grabs = bl(og_tmp, url, kind="profile")
    eng.run(spec, em)                                                   # the first download (.og_done.txt)
    folder = og_tmp / "bilibili" / "叨叨冯聊音乐"
    names = [f"{BLE._date(a['pubdate'])}_{a['bvid']}_x.mp4" for a in arch]
    for n in names[1:]:
        (folder / n).write_bytes(b"x")
    trash.record_deleted([str(folder / names[0]), str(folder / names[0].replace(".mp4", ".txt"))])  # the newest
    eng, spec, em, grabs = bl(og_tmp, url, kind="profile", stop_on_existing=2)
    eng.run(spec, em)
    assert grabs == [], "the deleted video is not extracted again"
    assert [(s, Path(p).name) for s, p, _ in em.files] == [("skip", n) for n in names[:2]]
    assert "增量更新：连续 2 个视频都已下载过" in em.text()
    # the single video of the view fixture (same UP主), deleted: skipped - unless the worker ignores the records
    v = TEP.load("bilibili", "view")
    BLE._Done(folder).add(v["bvid"], 1)
    trash.record_deleted([str(folder / f"{BLE._date(v['pubdate'])}_{v['bvid']}_x.mp4")])
    eng, spec, em, grabs = bl(og_tmp, f"https://www.bilibili.com/video/{v['bvid']}")
    eng.run(spec, em)
    assert grabs == [] and em.skip == 1
    base.set_ignore_deleted(True)                                       # a pasted link (core/worker)
    eng, spec, em, grabs = bl(og_tmp, f"https://www.bilibili.com/video/{v['bvid']}")
    eng.run(spec, em)
    assert grabs == [f"https://www.bilibili.com/video/{v['bvid']}"] and em.skip == 0
    assert BLE._Done(folder).is_done(arch[0]["bvid"]) == [] and len(BLE._Done(folder).is_done(arch[1]["bvid"])) == 1


# ====================================================================== E3: B站 合集 / 收藏夹 markers
def _bl_lists_session():
    s = TEP.bl_session()
    arcs = TEP.load("bilibili", "space_archives_page1")["archives"][:3]
    s.route("/x/polymer/web-space/seasons_archives_list", TEP.FakeResponse(200, body={"code": 0, "data": {
        "archives": arcs, "page": {"total": len(arcs)}, "meta": {"title": "测试合集"}}}))
    s.route("/x/v3/fav/resource/list", TEP.FakeResponse(200, body={"code": 0, "data": {
        "medias": [{"type": 2, "bvid": a["bvid"], "title": a["title"], "pubtime": a["pubdate"], "cover": a["pic"]}
                   for a in arcs],
        "has_more": False, "info": {"title": "好歌", "upper": {"name": "某UP主"}, "media_count": len(arcs)}}}))
    return s


@pytest.mark.parametrize("url, sub", [
    ("https://space.bilibili.com/528182630/lists/77?type=season", ("叨叨冯聊音乐", "合集_测试合集")),
    ("https://space.bilibili.com/528182630/favlist?fid=88", ("某UP主", "收藏_好歌")),
], ids=["season", "favlist"])
def test_bilibili_collection_runs_clear_the_marker_the_worker_left(bl, og_tmp, url, sub):
    folder = og_tmp / "bilibili" / sub[0] / sub[1]
    IncompleteMarker(folder).set("transient: 下载中途出错")              # what core/worker._listing_cut leaves
    eng, spec, em, grabs = bl(og_tmp, url, sess=_bl_lists_session(), kind="collection", stop_on_existing=5)
    eng.run(spec, em)
    assert len(grabs) == 3
    # the favlist lifts its incremental stop once; a 合集 has none to lift (always checked to its end)
    assert ("上次扫描未完整" in em.text("warn")) == sub[1].startswith("收藏_")
    assert not IncompleteMarker(folder).exists(), "the complete list clears it"
    eng, spec, em, grabs = bl(og_tmp, url, sess=_bl_lists_session(), kind="collection", stop_on_existing=5)
    eng.run(spec, em)
    assert "上次扫描未完整" not in em.text() and not em.incomplete


# ====================================================================== E5: a pasted single-work link
class _OneWork:
    """Fake engine with the downloader's contract: work 20260101_W123's file (skipped when ``file_exists``) and its
    caption; ``seen`` records whether each task ignored the deletion records."""
    seen: list = []

    def __init__(self, fail: Exception | None = None):
        self.fail = fail

    def run(self, spec, em):
        _OneWork.seen.append(base.IGNORE_DELETED)
        folder = base.user_dir(spec, "someone")
        path = folder / "20260101_W123_1.jpg"
        em.add_total(1)
        if base.file_exists(path):
            em.file("skip", str(path), "已存在")
        else:
            if not base.is_dry_run(spec):
                path.write_bytes(b"jpg")
            em.file("ok", str(path), "dry-run" if base.is_dry_run(spec) else "", dry_run=base.is_dry_run(spec))
        base.write_caption(folder, "20260101_W123", platform="x", author="a", date="20260101", url="u", text="t")
        if self.fail is not None:
            raise self.fail


def _worker(monkeypatch, out, url, engine=None, **o) -> list[dict]:
    import cozone.engines as engines

    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    monkeypatch.setattr(engines, "get_engine", lambda p: engine or _OneWork())
    buf = io.StringIO()
    try:
        worker.run_worker(TaskSpec(url=url, platform="x", kind="unknown", out_dir=str(out), options=TaskOptions(**o)),
                          Emitter(buf))
    finally:
        base.set_dry_run(False)
    return [parse_line(line) for line in buf.getvalue().splitlines()]


def _statuses(evs) -> list[str]:
    return [e["status"] for e in evs if e["t"] == "file"]


def test_single_work_link_downloads_a_deleted_work_again_and_drops_its_record(monkeypatch, og_tmp):
    folder = og_tmp / "x" / "someone"
    folder.mkdir(parents=True)
    trash.record_deleted([str(folder / "20260101_W123_1.jpg"), str(folder / "20260101_W123.txt")])
    _OneWork.seen.clear()
    # a profile run (what a subscription does) keeps honouring the record
    evs = _worker(monkeypatch, og_tmp, "https://x.com/someone")
    assert _statuses(evs) == ["skip"] and _OneWork.seen == [False]
    assert not list(folder.glob("20260101_W123*")) and base.is_deleted(folder / "20260101_W123_1.jpg")
    # the pasted post link: downloaded again (caption too), and the work leaves 「已删除的作品」
    evs = _worker(monkeypatch, og_tmp, "https://x.com/someone/status/123")
    assert _statuses(evs) == ["ok"] and _OneWork.seen == [False, True]
    assert (folder / "20260101_W123_1.jpg").read_bytes() == b"jpg" and (folder / "20260101_W123.txt").exists()
    assert trash.deleted_records([str(folder)]) == [] and not (folder / base.DELETED_FILE).exists()
    assert any("已删除的作品" in e.get("msg", "") for e in evs if e["t"] == "log")
    assert base.IGNORE_DELETED is False and base.take_revived() == []


def test_short_link_to_one_work_counts_and_the_switch_never_outlives_the_task(monkeypatch, og_tmp):
    folder = og_tmp / "x" / "someone"
    folder.mkdir(parents=True)
    trash.record_deleted([str(folder / "20260101_W123_1.jpg")])
    _OneWork.seen.clear()
    monkeypatch.setattr(worker, "resolve_short", lambda url, proxy=None: "https://x.com/someone/status/123")
    # a dry run of the share link: planned, nothing written, the record stays
    evs = _worker(monkeypatch, og_tmp, "https://t.co/abc", dry_run=True)
    assert _statuses(evs) == ["ok"] and _OneWork.seen == [True] and base.IGNORE_DELETED is False
    assert base.is_deleted(folder / "20260101_W123_1.jpg") and not (folder / "20260101_W123_1.jpg").exists()
    # the engine fails after the file was saved: the record still goes, the switch is still reset
    evs = _worker(monkeypatch, og_tmp, "https://t.co/abc", engine=_OneWork(fail=RuntimeError("boom")))
    assert any(e["t"] == "error" for e in evs) and _OneWork.seen == [True, True]
    assert base.IGNORE_DELETED is False and not base.is_deleted(folder / "20260101_W123_1.jpg")
    # an in-process caller that left the switch on cannot pass it to the next (profile) task
    base.set_ignore_deleted(True)
    _worker(monkeypatch, og_tmp, "https://x.com/someone")
    assert _OneWork.seen[-1] is False and base.IGNORE_DELETED is False


def test_a_switch_left_on_is_dropped_before_a_task_that_fails_at_once(monkeypatch, og_tmp):
    """The paths an in-process caller remembered while it ignored the records are not the next task's: a task that
    fails before any engine runs drops no record (``run_worker`` resets the switch first)."""
    folder = og_tmp / "x" / "someone"
    folder.mkdir(parents=True)
    f = folder / "20260101_W123_1.jpg"
    f.write_bytes(b"jpg")                                               # restored from the recycle bin by hand
    trash.record_deleted([str(f)])
    base.set_ignore_deleted(True)
    assert base.skip_deleted(f) is False                                # the leftover of an in-process caller
    evs = _worker(monkeypatch, og_tmp, "https://example.com/nothing")   # not a supported link
    assert any(e["t"] == "error" for e in evs) and _statuses(evs) == []
    assert base.is_deleted(f) and base.IGNORE_DELETED is False and base.take_revived() == []


# ====================================================================== E6: 抖音 anonymous limit + failed files
def test_douyin_anonymous_limit_keeps_failed_files_in_the_marker(og_tmp):
    from cozone.engines import douyin_engine as de

    folder = og_tmp / "douyin" / "某作者"
    folder.mkdir(parents=True)
    eng = de.DouyinEngine()
    eng.spec = TaskSpec(url="https://www.douyin.com/user/X", platform="douyin", kind="profile", out_dir=str(og_tmp),
                        options=TaskOptions(stop_on_existing=5))
    eng.logged_in = False
    bad = "20260101_7000001_1.mp4"

    def anonymous_run(fails: bool, capped: bool = True) -> Emitter:
        """``_close_listing`` of an anonymous run (cut at the limit, or stopped by the streak), then a download that
        fails while the pool drains and the worker's ``settle_listings``."""
        em = Emitter(io.StringIO())
        eng.em = em
        ls = de._Listing(0, base.ExistingStreak(5, em))
        ls.capped, ls.stop = capped, "" if capped else "streak"
        eng._close_listing(folder, ls, de._capped(folder))
        if fails:
            em.file("fail", str(folder / bad), "HTTP 403")
        common.settle_listings(em)
        return em

    em = anonymous_run(fails=True)
    st = IncompleteMarker(folder).read()
    assert st["kind"] == common.FAILED and st["failed"] == [bad], "the failed file is on record (it was not)"
    assert de._capped(folder) and not em.incomplete, "the limit is no failure of the task and stays on record"
    eng.em = em2 = Emitter(io.StringIO())
    assert eng._streak(folder, de._capped(folder)).limit == 0, "the next anonymous run scans once to fetch it again"
    assert "上次有文件下载失败" in em2._stream.getvalue()
    anonymous_run(fails=True)                                           # the same file fails again: given up
    assert IncompleteMarker(folder).read()["kind"] == common.GAVEUP and de._capped(folder)
    eng.em = Emitter(io.StringIO())
    assert eng._streak(folder, True).limit == 5, "given up: anonymous runs are incremental again"
    eng.logged_in = True
    assert eng._streak(folder, True).limit == 0, "the first logged-in run still scans everything"
    eng.logged_in = False
    em = anonymous_run(fails=False)                                     # a clean run at the limit
    st = IncompleteMarker(folder).read()
    assert st["kind"] == common.CAP and de.ANON_CAP_REASON in st["reason"] and not em.incomplete
    # a marker an older version wrote (plain set(reason)): still the limit; an incremental stop keeps it
    IncompleteMarker(folder).set(de.ANON_CAP_REASON)
    assert de._capped(folder) and eng._streak(folder, True).limit == 5
    anonymous_run(fails=False, capped=False)
    assert de._capped(folder) and IncompleteMarker(folder).read()["kind"] == common.CAP


# ====================================================================== E7: runs limited by 最多 N 条 / a date range
ig, wb = TEP.ig, TEP.wb
V010_IG = "2026-10-28 08:00 rate_limited: Instagram 限流（HTTP 429）\n"     # a v0.10 one-line marker (a gap)


def _ig_seed_gap(folder: Path) -> set:
    """Every post of the recorded grid on disk but the oldest one (a v0.10 run was rate-limited before it), plus
    the marker that v0.10 run left.  Returns the oldest post's file names."""
    nodes = [e["node"] for e in
             TEP.load("instagram", "timeline_page1")["xdt_get_owner_to_timeline_media_logged_out"]["edges"]]
    folder.mkdir(parents=True, exist_ok=True)
    for node in nodes[:-1]:
        for n in TEP._ig_expected(node):
            (folder / n).write_bytes(b"x")
    (folder / common.INCOMPLETE_FILE).write_text(V010_IG, "utf-8")
    return set(TEP._ig_expected(nodes[-1]))


def _new(em) -> set:
    return {Path(p).name for st, p, _ in em.files if st == "ok" and not p.endswith(".txt")}


@pytest.mark.parametrize("limit", [{"max_items": 2}, {"date_from": "20990101"}], ids=["max2", "date"])
def test_a_limited_run_keeps_the_marker_and_the_next_run_fills_the_gap(ig, og_tmp, limit):
    folder = og_tmp / "instagram" / "nasa"
    gap = _ig_seed_gap(folder)
    eng, spec, em, _ = ig(og_tmp, "https://www.instagram.com/nasa/", stop_on_existing=2, **limit)
    eng.run(spec, em)
    st = IncompleteMarker(folder).read()
    assert st["kind"] == common.INTERRUPTED and "Instagram 限流" in st["reason"], "the limited run keeps the marker"
    assert st["limited"] == [common.run_range(spec.options)], "... and records the range it scanned completely"
    assert "只完整检查这个范围，其余的留到下次不加限制的运行补齐" in em.text("warn")
    assert "做一次完整扫描" not in em.text() and not gap & _new(em)
    # the same limit again (a subscription with its own 最多 N 条): that range is done -- no forced scan, no warning
    eng, spec, em, _ = ig(og_tmp, "https://www.instagram.com/nasa/", stop_on_existing=2, **limit)
    eng.run(spec, em)
    assert "只完整检查这个范围" not in em.text() and IncompleteMarker(folder).read()["limited"] == st["limited"]
    eng, spec, em, _ = ig(og_tmp, "https://www.instagram.com/nasa/", stop_on_existing=2)     # 只补新内容
    eng.run(spec, em)
    assert "本次忽略「只补新内容」做一次完整扫描" in em.text("warn") and gap <= _new(em)
    assert not (folder / common.INCOMPLETE_FILE).exists()


def test_a_limited_run_clears_failures_only_once_their_files_are_there(ig, og_tmp):
    folder = og_tmp / "instagram" / "nasa"
    gap = _ig_seed_gap(folder)
    IncompleteMarker(folder).set("1 个文件下载失败", common.FAILED, 1, sorted(gap))
    eng, spec, em, _ = ig(og_tmp, "https://www.instagram.com/nasa/", stop_on_existing=2, max_items=2)
    eng.run(spec, em)
    assert IncompleteMarker(folder).read()["kind"] == common.FAILED, "the failed files are still missing"
    for n in gap:                                                       # fetched since
        (folder / n).write_bytes(b"x")
    eng, spec, em, _ = ig(og_tmp, "https://www.instagram.com/nasa/", stop_on_existing=2, max_items=2)
    eng.run(spec, em)
    assert not IncompleteMarker(folder).exists(), "resolved failures go, also in a limited run"


def test_a_limited_weibo_run_keeps_the_marker(wb, og_tmp):
    folder = og_tmp / "weibo" / "人民日报"
    folder.mkdir(parents=True)
    (folder / common.INCOMPLETE_FILE).write_text("2026-10-28 08:00 rate_limited: 微博限流\n", "utf-8")
    eng, spec, em, _ = wb(og_tmp, "https://weibo.com/u/2803301701", "profile", stop_on_existing=5, max_items=1)
    eng.run(spec, em)
    assert "微博限流" in IncompleteMarker(folder).text() and "「最多 1 条」" in em.text("warn")


def test_finish_listing_partial_keeps_gap_markers(og_tmp):
    """The marker decision itself: a partial listing keeps an interrupted / short marker, with its own failures
    recorded on it (they lie inside its range: the next limited run scans it again); a cap marker with failures
    becomes ``failed`` with the cap line (an anonymous run is never forced by the cap alone - engines-3); without a
    marker its failures are recorded as usual; only a listing that was not limited clears."""
    folder = og_tmp / "x" / "someone"
    bad = folder / "20260101_1_1.jpg"
    m = IncompleteMarker(folder)
    for kind in (common.INTERRUPTED, common.SHORT):
        m.set("原因", kind if kind != common.INTERRUPTED else "")
        em = TEP.FakeEm()
        em.file("fail", str(bad), "HTTP 500")
        common.finish_listing(em, folder, complete=True, partial=True)
        common.settle_listings(em)
        st = m.read()
        assert (st["kind"], st["reason"], st["failed"], st["rounds"]) == (kind, "原因", [bad.name], 1), kind
        assert m.forces_full_scan(False, (5, "", "")), "the next limited run looks at its range again"
        assert "有 1 个文件下载失败" in em.text()
    m.set("未登录：只列出了部分作品", common.CAP)
    em = TEP.FakeEm()
    em.file("fail", str(bad), "HTTP 500")
    common.finish_listing(em, folder, complete=True, partial=True)
    common.settle_listings(em)
    st = m.read()
    assert (st["kind"], st["failed"], st["cap"]) == (common.FAILED, [bad.name], "未登录：只列出了部分作品")
    assert m.forces_full_scan(logged_in=False), "the next anonymous run fetches the failed file again"
    m.clear()
    em = TEP.FakeEm()
    em.file("fail", str(bad), "HTTP 500")
    common.finish_listing(em, folder, complete=True, partial=True)
    assert m.read()["kind"] == common.FAILED and m.read()["failed"] == [bad.name]
    common.finish_listing(TEP.FakeEm(), folder, complete=True)
    assert not m.exists()


# ====================================================================== E8: B站 合集 order, .og_done.txt records
def test_bilibili_season_checks_every_episode(bl, og_tmp):
    """A 合集 is in the UP's own order (new episodes last): 「只补新内容」 must not stop at the first episodes on disk,
    or an appended episode would never be downloaded (the done record makes the check local)."""
    from cozone.engines import bilibili_engine as BLE

    arcs = TEP.load("bilibili", "space_archives_page1")["archives"][:4]
    old, new = list(reversed(arcs[1:])), arcs[0]                        # oldest first; the newest comes later

    def session(items):
        s = TEP.bl_session()
        s.route("/x/polymer/web-space/seasons_archives_list", TEP.FakeResponse(200, body={"code": 0, "data": {
            "archives": items, "page": {"total": len(items)}, "meta": {"title": "测试合集"}}}))
        return s

    url = "https://space.bilibili.com/528182630/lists/77?type=season"
    folder = og_tmp / "bilibili" / "叨叨冯聊音乐" / "合集_测试合集"
    eng, spec, em, grabs = bl(og_tmp, url, sess=session(old), kind="collection", stop_on_existing=2)
    eng.run(spec, em)
    assert len(grabs) == 3
    for a in old:                                                       # "downloaded"
        (folder / f"{BLE._date(a['pubdate'])}_{a['bvid']}_x.mp4").write_bytes(b"x")
    eng, spec, em, grabs = bl(og_tmp, url, sess=session(old + [new]), kind="collection", stop_on_existing=2)
    eng.run(spec, em)
    assert grabs == [f"https://www.bilibili.com/video/{new['bvid']}"]
    assert em.skip == 3 and "增量更新" not in em.text()


BV3, UP3 = "BV1xx411c7mD", "多P测试UP"
PART_MB = {1: 50, 2: 60, 3: 200}                                       # P3 is over a 100 MB size cap


class _BiliApi3:
    """``BiliApi`` stand-in: one video of three parts, also the only episode of a 合集."""

    def __init__(self, spec, em):
        self._ready = False
        self.s = type("S", (), {"cookies": []})()

    def view(self, bvid="", aid=""):
        return {"bvid": BV3, "owner": {"name": UP3}, "videos": 3, "title": "多P", "pubdate": 1_780_000_000}

    def season(self, mid, sid, limit, meta_out=None):
        if meta_out is not None:
            meta_out["title"] = "合集"
        return [{"bvid": BV3, "title": "多P", "pubdate": 1_780_000_000, "pic": ""}]

    def card(self, mid):
        return {"name": UP3}


class _Ydl3:
    """Just enough of ``yt_dlp.YoutubeDL`` for the engine's ``_grab`` / ``_grab_entry`` / ``_fetch_video``."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.params = {"outtmpl": {"default": str(folder / "x")}}

    def extract_info(self, url, download=False, process=False):
        return {"_type": "playlist", "id": BV3, "entries": [
            {"_type": "url", "url": f"https://www.bilibili.com/video/{BV3}?p={n}", "id": f"{BV3}_p{n}"}
            for n in (1, 2, 3)]}

    def process_ie_result(self, entry, download=False):
        n = int(entry["url"].rsplit("=", 1)[-1])
        fmt = {"url": f"https://upos.example/{n}.m4s", "protocol": "https", "filesize": PART_MB[n] * 1024 * 1024,
               "format_id": "30080", "ext": "mp4", "height": 1080, "vcodec": "avc1"}
        return {"_type": "video", "id": f"{BV3}_p{n}", "title": f"P{n}", "ext": "mp4", "og_date": "20260528",
                "requested_formats": [fmt], "formats": [fmt]}

    def prepare_filename(self, info):
        return str(self.folder / f"{info['og_date']}_{info['id']}_{info['title']}.mp4")

    def close(self):
        pass


@pytest.fixture
def bili3(monkeypatch):
    """The real engine and ``YtdlRunner`` accounting for ``BV3``; the streams are "fetched" into place locally."""
    from concurrent.futures import Future

    from cozone.engines import bilibili_engine as BLE

    fetched: list[str] = []

    class Dl:
        def __init__(self):
            self.pool = self

        def fetch(self, *a, **k):
            raise AssertionError("streams go through the pool")

        def submit(self, fn, urls, tmp, hdr):
            fetched.append(Path(tmp).name)
            Path(tmp).write_bytes(b"v" * 100)
            f = Future()
            f.set_result(None)
            return f

    orig = BLE.BilibiliEngine._runner

    def runner(self, folder, playlistend=None, date_filter=False):
        r = orig(self, folder, playlistend, date_filter)
        r.ydl.close()
        r.ydl = _Ydl3(folder)
        return r

    monkeypatch.setattr(BLE, "BiliApi", _BiliApi3)
    monkeypatch.setattr(BLE.BilibiliEngine, "_runner", runner)
    monkeypatch.setattr(BLE.BilibiliEngine, "_downloader", lambda self: Dl())

    def run(og_tmp, url, kind, **opts):
        em = TEP.FakeEm()
        spec = TaskSpec(url=url, platform="bilibili", kind=kind, out_dir=str(og_tmp / "out"),
                        options=TaskOptions(**opts))
        BLE.BilibiliEngine().run(spec, em)
        return em
    run.fetched = fetched
    return run


@pytest.mark.parametrize("url, kind, sub", [
    (f"https://www.bilibili.com/video/{BV3}", "single", ()),
    ("https://space.bilibili.com/42/lists/7?type=season", "collection", ("合集_合集",)),
], ids=["link", "season"])
def test_bilibili_part_skipped_by_the_size_cap_is_fetched_once_the_cap_is_gone(bili3, og_tmp, url, kind, sub):
    from cozone.engines import bilibili_engine as BLE

    folder = og_tmp / "out" / "bilibili" / UP3 / Path(*sub)
    em = bili3(og_tmp, url, kind, max_file_mb=100)
    assert [s for s, _, _ in em.files] == ["ok", "ok", "skip"] and "超过大小上限 100 MB" in em.files[2][2]
    assert not (folder / BLE.DONE_FILE).exists(), "P3 is not on disk: the video is not fully downloaded"
    em = bili3(og_tmp, url, kind, max_file_mb=0)                       # the user lifted the cap
    assert [s for s, _, _ in em.files] == ["skip", "skip", "ok"] and any("_p3" in n for n in bili3.fetched)
    assert (folder / BLE.DONE_FILE).read_text("utf-8").split() == [BV3, "3"]


def test_bilibili_dry_run_writes_no_record_and_no_folder(bili3, og_tmp):
    up = og_tmp / "out" / "bilibili" / UP3
    up.mkdir(parents=True)                                              # downloaded from this UP before
    em = bili3(og_tmp, f"https://www.bilibili.com/video/{BV3}", "single", dry_run=True)
    assert [m for _, _, m in em.files] == ["dry-run"] * 3 and not bili3.fetched
    assert sorted(p.name for p in up.iterdir()) == [], "no .og_done.txt from a dry run"
    em = bili3(og_tmp, "https://space.bilibili.com/42/lists/7?type=season", "collection", dry_run=True)
    assert len(em.files) == 3 and not (up / "合集_合集").exists(), "a dry run creates no 合集 folder"
