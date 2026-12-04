"""v0.11 final round 2 (engines-7): collections are checked to their end on every update (new episodes come last),
which must not turn every update of them into extra work.

* 抖音 合集: an update whose API listing stops short of the episode count exactly as last time, when the page scroll
  brought nothing more (the page's end, the anonymous login wall, nothing loading), does not open the hidden browser
  again: no page load, no repeated 「未登录时抖音只提供该合集的前 N 个作品」 warning, no 「需要登录」 for a logged-in
  page that just goes idle.  More episodes, a new one among those listed, a full check or a refused page do scroll.
* B站 合集: a video that keeps failing (twice in a row) or needs a login the run does not have is not extracted with
  yt-dlp again on each update with 「只补新内容」 (a full check does); a 合集 with videos downloaded already never
  ends with 「连续多个视频需要登录」 before the new videos that follow the login-only ones.
"""
from __future__ import annotations

from pathlib import Path

import pytest

import test_dy_scroll as TDS
import test_engine_parsers as TEP
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base, common
from cozone.engines import bilibili_engine as BLE
from cozone.engines import douyin_engine as de
from cozone.engines.common import IncompleteMarker

_no_sleep = TEP._no_sleep


@pytest.fixture(autouse=True)
def _real_writes(monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)


# ====================================================================== 抖音 合集
def _eps(n: int, total: int) -> list[dict]:
    return [dict(TDS.aw(i), mix_info={"mix_name": "合集A", "mix_id": "9", "statis": {"updated_to_episode": total}})
            for i in range(n)]


def _pages(items: list, size: int = 20) -> list[dict]:
    out = []
    for k in range(0, len(items), size):
        more = k + size < len(items)
        out.append({"aweme_list": items[k:k + size], "has_more": 1 if more else 0, "cursor": k + size if more else 0})
    return out


def _mix(og_tmp, items, batches, logged_in=False, stop_on_existing=10, browser_error=None):
    """``DouyinEngine._mix`` on the fake client; queued episodes are written to disk at once."""
    br = TDS.FakeScrollBrowser(batches)
    cl = TDS.FakeCl(([{"user": {"nickname": "我的小号"}}] if logged_in else []) + _pages(items), total=None, browser=br,
                    browser_error=browser_error)
    eng = de.DouyinEngine()
    eng.spec = TaskSpec(url="https://www.douyin.com/collection/9", platform="douyin", kind="collection",
                        out_dir=str(og_tmp), options=TaskOptions(stop_on_existing=stop_on_existing))
    eng.em = TEP.FakeEm()
    eng.cl, eng.dl = cl, None
    eng.sleep, eng.logged_in = 0.0, logged_in

    def queue(a, folder):
        p = folder / f"{a['aweme_id']}_1.mp4"
        if p.exists():
            return 1, 1
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
        return 1, 0
    eng._queue = queue
    eng._mix("9")
    common.settle_listings(eng.em)
    return eng, cl


def _folder(og_tmp) -> Path:
    return og_tmp / "douyin" / "测试用户" / "合集A"


END = {"items": [], "has_more": False, "end": True}


def test_mix_update_with_the_same_shortfall_does_not_scroll_again(og_tmp):
    eps = _eps(59, 60)                                                  # one episode hidden / deleted
    eng, cl = _mix(og_tmp, eps, [dict(END)])
    assert cl.browser_calls == 1 and (_folder(og_tmp) / de.MIX_SCROLL_FILE).exists()
    for _ in range(2):                                                  # updates, every episode on disk
        eng, cl = _mix(og_tmp, eps, [dict(END)])
        assert cl.browser_calls == 0, "the hidden browser is not opened for the same shortfall"
        assert "和上次一样" in eng.em.text() and not eng.em.text("warn")
    # a new episode (listed by the API) or a grown count: the page is scrolled again
    eng, cl = _mix(og_tmp, _eps(60, 61), [dict(END)])
    assert cl.browser_calls == 1
    eng, cl = _mix(og_tmp, _eps(60, 61), [dict(END)])
    assert cl.browser_calls == 0
    eng, cl = _mix(og_tmp, _eps(60, 62), [dict(END)])
    assert cl.browser_calls == 1
    # a full check (「只补新内容」 off) always looks
    eng, cl = _mix(og_tmp, _eps(60, 62), [dict(END)], stop_on_existing=0)
    assert cl.browser_calls == 1


def test_anonymous_mix_wall_is_said_once_as_a_warning(og_tmp):
    eps = _eps(20, 30)                                                  # the anonymous 合集 limit
    wall = {"items": eps, "has_more": True, "login_wall": True}
    eng, cl = _mix(og_tmp, eps, [dict(wall)])
    assert cl.browser_calls == 1 and de.MIX_WALL_HINT.format(n=20) in eng.em.text("warn")
    eng, cl = _mix(og_tmp, eps, [dict(wall)])
    assert cl.browser_calls == 0 and not eng.em.text("warn")
    assert de.MIX_WALL_HINT.format(n=20) in eng.em.text(), "still said, as a plain log line"
    # logged in now: a different situation, the page is scrolled
    eng, cl = _mix(og_tmp, eps, [dict(END)], logged_in=True)
    assert cl.browser_calls == 1


def test_logged_in_mix_page_that_goes_idle_is_not_a_login_problem_on_every_update(og_tmp):
    eps = _eps(59, 60)
    idle = {"items": [], "has_more": False, "idle": True}
    eng, cl = _mix(og_tmp, eps, [dict(idle)], logged_in=True)
    assert cl.browser_calls == 1 and eng.em.errors, "the first time: said, and the listing is marked incomplete"
    assert IncompleteMarker(_folder(og_tmp)).exists()
    eng, cl = _mix(og_tmp, eps, [dict(idle)], logged_in=True)
    assert cl.browser_calls == 0 and not eng.em.errors and not eng.em.text("warn")
    assert not IncompleteMarker(_folder(og_tmp)).exists()


def test_a_scroll_that_found_episodes_is_not_remembered(og_tmp):
    eps = _eps(30, 30)
    api = eps[:20]                                                      # the API stops at 20, the page has them all

    def run():
        br = TDS.FakeScrollBrowser([{"items": eps[20:], "has_more": False, "end": True}])
        cl = TDS.FakeCl(_pages(api), total=None, browser=br)
        eng = de.DouyinEngine()
        eng.spec = TaskSpec(url="https://www.douyin.com/collection/9", platform="douyin", kind="collection",
                            out_dir=str(og_tmp), options=TaskOptions(stop_on_existing=10))
        eng.em, eng.cl, eng.dl, eng.sleep, eng.logged_in = TEP.FakeEm(), cl, None, 0.0, False
        eng._queue = lambda a, folder: (1, 1)
        eng._mix("9")
        return cl
    assert run().browser_calls == 1
    assert run().browser_calls == 1, "new episodes come through the scroll: every update scrolls"
    assert not (_folder(og_tmp) / de.MIX_SCROLL_FILE).exists()


def test_a_scroll_the_lite_build_could_not_do_is_not_remembered_for_the_full_build(og_tmp, monkeypatch):
    """review: the lite build has no browser kernel, so it records 「lite」 (no page scroll, warned once).  The full
    build (another copy / an upgrade) can scroll: the same shortfall must not keep it from fetching the rest."""
    eps = _eps(20, 30)
    monkeypatch.setattr(de, "browser_available", lambda: False)
    eng, cl = _mix(og_tmp, eps, [], browser_error=de.BrowserUnavailable("缺少 QtWebEngine 组件"))
    assert cl.browser_calls == 1 and (_folder(og_tmp) / de.MIX_SCROLL_FILE).exists()
    eng, cl = _mix(og_tmp, eps, [], browser_error=de.BrowserUnavailable("缺少 QtWebEngine 组件"))
    assert cl.browser_calls == 0, "the lite build itself does not try (and warn) again"
    assert de.LITE_HINT in eng.em.text() and "上次页面滚动" not in eng.em.text(), "no scroll ever happened there"
    monkeypatch.setattr(de, "browser_available", lambda: True)
    rest = _eps(30, 30)[20:]
    eng, cl = _mix(og_tmp, eps, [{"items": rest, "has_more": False, "end": True}])
    assert cl.browser_calls == 1
    assert all((_folder(og_tmp) / f"{a['aweme_id']}_1.mp4").exists() for a in rest)


def test_a_logged_in_mix_page_that_wants_a_login_is_scrolled_again(og_tmp):
    """review: the page asked for a login although the task sent one - the login has expired.  Remembering that
    (the record only knows 「logged in」) kept a new login from ever getting past it, and every later update said
    完成 without the episodes and without 「需要登录」."""
    eps = _eps(30, 30)
    wall = {"items": [], "has_more": True, "login_wall": True}
    eng, cl = _mix(og_tmp, eps[:20], [dict(wall)], logged_in=True)
    assert cl.browser_calls == 1 and eng.em.errors, "said: the login has expired"
    eng, cl = _mix(og_tmp, eps[:20], [dict(wall)], logged_in=True)
    assert cl.browser_calls == 1 and eng.em.errors, "still expired: said again"
    # logged in again: the page gives the rest
    eng, cl = _mix(og_tmp, eps[:20], [{"items": eps[20:], "has_more": False, "end": True}], logged_in=True)
    assert cl.browser_calls == 1 and not eng.em.errors
    assert all((_folder(og_tmp) / f"{a['aweme_id']}_1.mp4").exists() for a in eps)


def test_an_unreadable_mix_scroll_record_is_ignored(og_tmp):
    """review: ``.og_mix_scroll`` that is not UTF-8 (a damaged file, an editor's UTF-16) used to fail every update of
    the 合集 with UnicodeDecodeError; it is ignored like any other record that does not match."""
    eps = _eps(59, 60)
    _mix(og_tmp, eps, [dict(END)])
    (_folder(og_tmp) / de.MIX_SCROLL_FILE).write_bytes("0 59 60 end\n".encode("utf-16"))
    eng, cl = _mix(og_tmp, eps, [dict(END)])
    assert cl.browser_calls == 1
    eng, cl = _mix(og_tmp, eps, [dict(END)])
    assert cl.browser_calls == 0, "rewritten as UTF-8 by the scroll"


# ====================================================================== B站 合集
URL = "https://space.bilibili.com/528182630/lists/77?type=season"


def _arc(i: int) -> dict:
    return {"bvid": f"BV1ep{i:02d}xxxxx", "title": f"第{i}集", "pubdate": 1_700_000_000 + i * 86400, "pic": ""}


def _season(monkeypatch, og_tmp, items, bad, login=False, stop_on_existing=10, cookies=None,
            error="HTTP Error 404: Not Found"):
    """The 合集 ``items`` (UP's order); ``bad`` BV ids fail with ``error`` (``login``: they need a login / 充电).
    Returns (videos extracted with yt-dlp, emitter, error raised)."""
    sess = TEP.bl_session()
    sess.route("/x/polymer/web-space/seasons_archives_list", TEP.FakeResponse(200, body={"code": 0, "data": {
        "archives": items, "page": {"total": len(items)}, "meta": {"title": "测试合集"}}}))
    monkeypatch.setattr(BLE, "make_session", lambda spec, headers=None: sess)
    monkeypatch.setattr(BLE, "MediaDownloader", TEP.FakeDownloader)
    monkeypatch.setattr(BLE.BilibiliEngine, "_runner",
                        lambda self, folder, playlistend=None, date_filter=False: TEP.FakeRunner())
    grabs: list[str] = []
    folder = og_tmp / "bilibili" / "叨叨冯聊音乐" / "合集_测试合集"

    def grab(self, yr, url, playlistend=None):
        bvid = url.rsplit("/", 1)[-1]
        grabs.append(bvid)
        if bvid in bad:
            yr.fail += 1
            yr.last_error = "需要登录（大会员 / 充电专属）" if login else error
            yr.login_problem = login
            return False
        it = next(a for a in items if a["bvid"] == bvid)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{BLE._date(it['pubdate'])}_{bvid}_x.mp4").write_bytes(b"x")
        yr.ok += 1
        return True
    monkeypatch.setattr(BLE.BilibiliEngine, "_grab", grab)
    spec = TEP.spec_for("bilibili", URL, og_tmp, kind="collection", stop_on_existing=stop_on_existing)
    if cookies:
        spec.cookies = cookies
    em = TEP.FakeEm()
    err = None
    try:
        BLE.BilibiliEngine().run(spec, em)
    except Exception as e:  # noqa: BLE001
        err = e
    return grabs, em, err


def test_bilibili_season_does_not_extract_videos_that_keep_failing_on_every_update(monkeypatch, og_tmp):
    items = [_arc(i) for i in range(1, 16)]
    bad = {a["bvid"] for a in items[12:]}                               # three episodes keep failing
    grabs, em, err = _season(monkeypatch, og_tmp, items, bad)
    assert err is None and len(grabs) == 15
    grabs, em, err = _season(monkeypatch, og_tmp, items, bad)            # failed twice in a row now: given up
    assert sorted(grabs) == sorted(bad)
    items = items + [_arc(50)]
    grabs, em, err = _season(monkeypatch, og_tmp, items, bad)
    assert grabs == [_arc(50)["bvid"]], "only the new episode: the given-up ones are not extracted again"
    assert "跳过 3 个之前多次下载失败（或需要登录）的视频" in em.text()
    grabs, em, err = _season(monkeypatch, og_tmp, items, bad, stop_on_existing=0)   # a full check retries them
    assert sorted(grabs) == sorted(bad)
    grabs, em, err = _season(monkeypatch, og_tmp, items, set())           # updates leave them alone ...
    assert grabs == []
    folder = og_tmp / "bilibili" / "叨叨冯聊音乐" / "合集_测试合集"
    grabs, em, err = _season(monkeypatch, og_tmp, items, set(), stop_on_existing=0)   # ... a full check fetches them
    assert sorted(grabs) == sorted(bad) and not (folder / BLE.FAILED_FILE).exists()
    grabs, em, err = _season(monkeypatch, og_tmp, items, set())
    assert grabs == [] and "跳过" not in em.text()


def test_bilibili_season_with_login_only_videos_still_fetches_the_new_one(monkeypatch, og_tmp):
    items = [_arc(i) for i in range(1, 18)]
    bad = {a["bvid"] for a in items[12:]}                               # five login-only episodes after 12 done
    grabs, em, err = _season(monkeypatch, og_tmp, items, set())
    assert err is None and len(grabs) == 17
    folder = og_tmp / "bilibili" / "叨叨冯聊音乐" / "合集_测试合集"
    for a in items[12:]:                                                 # (they turned 充电专属 since)
        for p in folder.glob(f"*_{a['bvid']}_*"):
            p.unlink()
    (folder / BLE.DONE_FILE).write_text("".join(f"{a['bvid']} 1\n" for a in items[:12]), "utf-8")
    items = items + [_arc(50)]
    grabs, em, err = _season(monkeypatch, og_tmp, items, bad, login=True)
    assert err is None, "videos of this 合集 were downloaded before: no 「连续多个视频需要登录」 abort"
    assert grabs[-1] == _arc(50)["bvid"] and (folder / f"{BLE._date(_arc(50)['pubdate'])}_{_arc(50)['bvid']}_x.mp4"
                                              ).exists(), "the new episode after them is fetched"
    grabs, em, err = _season(monkeypatch, og_tmp, items, bad, login=True)
    assert err is None and grabs == [], "anonymous again: the login-only videos are not extracted again"
    jar = og_tmp / "bilibili_cookies.txt"
    jar.write_text("# Netscape HTTP Cookie File\n", "utf-8")
    grabs, em, err = _season(monkeypatch, og_tmp, items, bad, login=True, cookies={"file": str(jar)})
    assert sorted(grabs) == sorted(bad), "with the user's login they are tried again"


def test_bilibili_list_without_anything_downloaded_still_stops_at_a_login_wall(monkeypatch, og_tmp):
    items = [_arc(i) for i in range(1, 9)]
    for _ in range(2):                                                  # every update: 「需要登录」, not 「没有找到…」
        grabs, em, err = _season(monkeypatch, og_tmp, items, {a["bvid"] for a in items}, login=True)
        assert isinstance(err, common.NeedLogin) and len(grabs) == 5


def test_bilibili_season_does_not_give_up_videos_that_only_met_a_rate_limit(monkeypatch, og_tmp):
    """review: risk control (412 / -352), time-outs and 5xx say nothing about the video.  Two updates in such a phase
    used to give the new episodes up for good: subscription updates always run with 「只补新内容」, so they never
    fetched them again, and the task said 完成."""
    items = [_arc(i) for i in range(1, 16)]
    bad = {a["bvid"] for a in items[12:]}
    grabs, em, err = _season(monkeypatch, og_tmp, items, bad, error="HTTP Error 412: Precondition Failed")
    assert err is None and len(grabs) == 15
    grabs, em, err = _season(monkeypatch, og_tmp, items, bad, error="B站风控 -352，请稍后再试")
    assert sorted(grabs) == sorted(bad)
    grabs, em, err = _season(monkeypatch, og_tmp, items, set())        # the risk control is over
    assert sorted(grabs) == sorted(bad) and "跳过" not in em.text()
    folder = og_tmp / "bilibili" / "叨叨冯聊音乐" / "合集_测试合集"
    assert not (folder / BLE.FAILED_FILE).exists()


def test_bilibili_season_does_not_give_up_videos_this_computer_could_not_save(monkeypatch, og_tmp):
    """verify: a full disk or a file the app may not write (an OS error in yt-dlp's message) says nothing about the
    video either.  Two updates while the disk was full used to give the new episodes up for good."""
    items = [_arc(i) for i in range(1, 16)]
    bad = {a["bvid"] for a in items[12:]}
    _season(monkeypatch, og_tmp, items, bad, error="unable to write data: [Errno 28] No space left on device")
    _season(monkeypatch, og_tmp, items, bad, error="Unable to download video: [WinError 5] 拒绝访问。")
    grabs, em, err = _season(monkeypatch, og_tmp, items, set())        # room again
    assert sorted(grabs) == sorted(bad) and "跳过" not in em.text()
    assert not (og_tmp / "bilibili" / "叨叨冯聊音乐" / "合集_测试合集" / BLE.FAILED_FILE).exists()


def test_bilibili_login_only_videos_are_tried_again_once_there_is_a_login(monkeypatch, og_tmp):
    """review: full checks without a login (「只补新内容」 off, or the one full scan after a run the scheduler cut
    short) try the login-only videos too; that used to count them as 「failed twice」, so an update with the user's
    login never tried them again.  A login that is not enough (大会员 / 充电) is given up after two runs with it."""
    items = [_arc(i) for i in range(1, 16)]
    bad = {a["bvid"] for a in items[12:]}
    for _ in range(2):
        grabs, em, err = _season(monkeypatch, og_tmp, items, bad, login=True, stop_on_existing=0)
        assert err is None and bad <= set(grabs)
    jar = og_tmp / "bilibili_cookies.txt"
    jar.write_text("# Netscape HTTP Cookie File\n", "utf-8")
    grabs, em, err = _season(monkeypatch, og_tmp, items, bad, login=True, cookies={"file": str(jar)})
    assert sorted(grabs) == sorted(bad), "with the user's login they are tried again"
    grabs, em, err = _season(monkeypatch, og_tmp, items, bad, login=True, cookies={"file": str(jar)})
    assert sorted(grabs) == sorted(bad)
    grabs, em, err = _season(monkeypatch, og_tmp, items, bad, login=True, cookies={"file": str(jar)})
    assert grabs == [], "failed twice with the login: updates leave them alone"
    grabs, em, err = _season(monkeypatch, og_tmp, items, bad, login=True)
    assert grabs == []


def test_bilibili_list_with_downloads_after_its_login_only_videos_reaches_the_new_one(monkeypatch, og_tmp):
    """review: 「连续多个视频需要登录」 is for a list with nothing downloaded.  One whose downloaded videos come after
    five login-only ones (the UP put those first) used to end there, before the new episode."""
    items = [_arc(i) for i in range(1, 9)]
    folder = og_tmp / "bilibili" / "叨叨冯聊音乐" / "合集_测试合集"
    folder.mkdir(parents=True)
    for a in items[5:]:
        (folder / f"{BLE._date(a['pubdate'])}_{a['bvid']}_x.mp4").write_bytes(b"x")
    (folder / BLE.DONE_FILE).write_text("".join(f"{a['bvid']} 1\n" for a in items[5:]), "utf-8")
    items = items + [_arc(50)]
    grabs, em, err = _season(monkeypatch, og_tmp, items, {a["bvid"] for a in items[:5]}, login=True)
    assert err is None and grabs[-1] == _arc(50)["bvid"]


def test_bilibili_unreadable_failure_record_is_ignored(monkeypatch, og_tmp):
    """review: a ``.og_failed.txt`` that is not UTF-8 (a damaged file, an editor's UTF-16) used to fail every update of
    the 合集 with UnicodeDecodeError."""
    items = [_arc(i) for i in range(1, 6)]
    grabs, em, err = _season(monkeypatch, og_tmp, items, set())
    folder = og_tmp / "bilibili" / "叨叨冯聊音乐" / "合集_测试合集"
    (folder / BLE.FAILED_FILE).write_bytes(f"{items[0]['bvid']} 2 error\n".encode("utf-16"))
    items = items + [_arc(50), _arc(51)]
    grabs, em, err = _season(monkeypatch, og_tmp, items, {_arc(51)["bvid"]})
    assert err is None and grabs == [_arc(50)["bvid"], _arc(51)["bvid"]]
    assert (folder / BLE.FAILED_FILE).read_text("utf-8") == f"{_arc(51)['bvid']} 1 error\n"
