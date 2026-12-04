"""v0.12 G2 「小号更安全、完整扫描不白跑」, fix B for 微博 and 小红书: a post whose files failed in an earlier run is an
old post, no new one on top of the listing.

A listing the platform cuts records how deep it got (``common.ListDepth``: posts listed minus the incomplete posts on
its top before the first complete one); two full-scan rounds that stop at the same depth let the marker rest.  A post
whose files are not all on disk because they failed in an earlier run (named on the ``failed:`` lines of the marker the
listing started from, ``common.failed_before``) used to count as a new post on top: one such post on top made the depth
one short, and with every post above the cut failing the depth stayed 0, no round ever counted and every update was a
forced full scan - on a logged-in 小号 the very account risk G2 is meant to stop.  抖音 had the fix already
(tests/test_marker_model.py); these run the real 微博 / 小红书 listings offline with the fakes of
tests/test_weibo_visitor.py and tests/test_xhs_engine.py, a CDN / downloader that keeps failing some files, and the
real marker files:

* 微博 anonymous (video waterfall + image wall; risk control refuses statuses/show half-way) and logged in (the
  statuses/mymblog timeline; risk control refuses page 2; a repost's ``_rt`` files)
* 小红书 logged in through the hidden browser (risk control on a note page; a page that stops loading; a live photo's
  motion part) and the profile page alone (lite build)
* the controls: a genuinely new post on top still counts as new, a post id never matches another post's names, and
  「只补新内容」 is untouched - a failing post restarts its streak and is tried again
"""
from __future__ import annotations

import copy
from pathlib import Path

import pytest

import test_weibo_visitor as TWV
import test_xhs_engine as TXE
from cozone.engines import base, common
from cozone.engines import weibo_engine as WBE
from cozone.engines import xiaohongshu_engine as XE
from cozone.engines.common import IncompleteMarker
from test_engine_parsers import FakeDownloader, FakeEm, FakeResponse, spec_for

# test_xhs_engine's ``run`` fixture (the 小红书 engine behind fake page / CDN sessions), under its own name here
xhs = TXE.run


class _Clock:
    """``common.clock`` under the test's control (the round rules: ``ROUND_GAP``, ``RECHECK_DAYS``)."""

    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self) -> float:
        return self.t

    def add(self, hours: float) -> None:
        self.t += hours * 3600


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(common, "clock", c)
    return c


@pytest.fixture(autouse=True)
def _real_writes(monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)


def marker(folder: Path) -> dict:
    return IncompleteMarker(folder).read()


def failed_in(em) -> set:
    """Names of the files that failed in this run."""
    return {Path(p).name for s, p, _ in em.files if s == "fail"}


# ====================================================================== 微博
class Flaky(FakeDownloader):
    """``FakeDownloader`` that fails the files named in ``fail`` (HTTP 403, in every run) and writes every other new
    file at once, so what a run downloaded is on disk for the next one."""

    fail: frozenset = frozenset()

    def add(self, url, path, headers=None, size=None) -> bool:
        path = Path(path)
        if path.name in self.fail and not base.file_exists(path):
            self.added += 1
            self.em.add_total(1)
            self.files.append((url, path, headers or {}))
            self.em.file("fail", str(path), "HTTPError: 403 Forbidden（测试）")
            return False
        existed = super().add(url, path, headers, size)
        if not existed:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
        return existed


@pytest.fixture
def wb(monkeypatch, og_tmp):
    """test_weibo_visitor's ``run`` with ``Flaky`` as the downloader: ``wb(session, fail=names, **options)`` -> the
    task's FakeEm (``logged_in``: the task sends the user's own cookies - the statuses/mymblog timeline)."""
    monkeypatch.setattr(WBE.time, "sleep", lambda s: None)
    FakeDownloader.instances.clear()

    def go(sess, fail=(), logged_in=False, **opts):
        monkeypatch.setattr(WBE, "make_session", lambda spec, headers=None: sess)
        monkeypatch.setattr(WBE, "MediaDownloader", Flaky)
        monkeypatch.setattr(Flaky, "fail", frozenset(fail))
        monkeypatch.setattr(WBE, "_user_cookies", lambda spec: logged_in)
        if logged_in:
            sess.cookies.set("SUB", "LOGIN", domain=".weibo.com", path="/")
        em = FakeEm()
        WBE.WeiboEngine().run(spec_for("weibo", f"https://weibo.com/u/{TWV.UID}", og_tmp, kind="profile", **opts), em)
        return em
    return go


def wb_day(mid) -> str:
    return WBE._ymd({"mid": str(mid)})


def refused(st: dict, mid: int):
    """test_weibo_visitor's session whose statuses/show of ``mid`` risk control refuses (HTTP 418)."""
    sess = TWV.session(st)
    sess.routes.insert(0, (lambda m, u, kw: "statuses/show" in u
                           and str((kw.get("params") or {}).get("id")) == str(mid), FakeResponse(418, "")))
    return sess


def repost(mid: int, orig: int) -> dict:
    """A repost of someone else's picture post: its files are ``<day>_<mid>_rt_<n>`` (the original's pictures)."""
    other = {"idstr": "1000000001", "id": 1000000001, "screen_name": "原作者"}
    return {"idstr": str(mid), "mid": str(mid), "mblogid": f"R{mid}", "user": TWV.USER, "text_raw": f"转发 {mid}",
            "retweeted_status": dict(TWV.pic_status(orig), user=other)}


def timeline(st: dict, page1: list):
    """test_weibo_visitor's session for a logged-in task: statuses/mymblog gives ``page1``, then risk control
    refuses page 2 (HTTP 418)."""
    sess = TWV.session(st)

    def mymblog(m, u, kw):
        if int((kw.get("params") or {}).get("page") or 1) == 1:
            return FakeResponse(200, body={"ok": 1, "data": {"list": page1, "since_id": "1"}})
        return FakeResponse(418, "")
    sess.routes.insert(0, (lambda m, u, kw: "statuses/mymblog" in u, mymblog))
    return sess


def test_weibo_post_on_top_that_failed_before_counts_as_an_old_post(wb, og_tmp, clock):
    """Anonymous: the newest post (an image-wall post) has a picture that keeps failing, and risk control refuses
    statuses/show further down (MIDS[5], a file of it gone).  The two forced full scans after the run where the
    picture first failed count that post as one that was there - depth 5 of 5 listed, not 4 - and the folder rests.
    The next update is incremental and asks for the failing post again (it restarts the 「只补新内容」 streak)."""
    st = TWV.statuses()
    m0, m5 = TWV.MIDS[0], TWV.MIDS[5]
    bad = f"{wb_day(m0)}_{m0}_2.jpg"
    em = wb(TWV.session(st), fail={bad})                           # the first download: complete, one file failed
    f = TWV.folder(og_tmp)
    assert failed_in(em) == {bad} and not em.incomplete
    assert (marker(f)["kind"], marker(f)["failed"]) == (common.FAILED, [bad])
    sorted(f.glob(f"*_{m5}_1.*"))[0].unlink()                     # MIDS[5] goes through statuses/show again ...
    for hours, stuck in ((1, 1), (7, 2)):
        clock.add(hours)
        em = wb(refused(st, m5), fail={bad}, stop_on_existing=2)    # ... and risk control refuses it there
        assert em.incomplete and "获取中断" in em.text("warn") and "做一次完整扫描" in em.text("warn")
        assert failed_in(em) == {bad}, "the failing picture is tried again in every full scan"
        m = marker(f)
        assert (m["depth"], m["listed"], m["stuck"]) == (5, 5, stuck), m      # (before fix B: depth 4)
    assert common._resting(m) and m["failed"] == [bad] and "下次完整扫描" in em.text("warn")
    clock.add(8)
    sess = refused(st, m5)
    em = wb(sess, fail={bad}, stop_on_existing=2)
    assert not em.incomplete and "每 7 天完整扫描一次" in em.text() and "做一次完整扫描" not in em.text("warn")
    assert failed_in(em) == {bad} and "增量更新：连续 2 个作品都已下载过" in em.text()
    assert [c[2]["params"]["id"] for c in TWV.calls(sess, "statuses/show")] == [str(m0)]
    assert common._resting(marker(f))


def test_weibo_every_post_above_the_cut_failing_still_counts_rounds(wb, og_tmp, clock):
    """Logged in (statuses/mymblog): risk control refuses page 2 of the timeline, and both posts of page 1 keep a file
    failing - a repost (its ``_rt`` files) and a video post.  The first, full download, where they were new, counts no
    round (depth 0); from then on they are old posts whose files failed before: two forced full scans are rounds and
    the folder rests.  Before fix B the depth stayed 0, no round ever counted and every update of the logged-in
    account was a forced full scan.  The resting update is incremental and tries both again."""
    rm, vm = TWV.MIDS[0] + 4_000_000_000, TWV.MIDS[1]
    st = TWV.statuses()
    page1 = [repost(rm, 5_350_000_000_000_001), st[vm]]
    bad = {f"{wb_day(rm)}_{rm}_rt_2.jpg", f"{wb_day(vm)}_{vm}_1.mp4"}
    f = TWV.folder(og_tmp)
    em = wb(timeline(st, page1), fail=bad, logged_in=True)
    assert "完整时间线" in em.text() and em.incomplete and failed_in(em) == bad
    m = marker(f)
    assert m["kind"] == common.INTERRUPTED and set(m["failed"]) == bad and m["depth"] is None, m
    for hours, stuck in ((7, 1), (7, 2)):
        clock.add(hours)
        em = wb(timeline(st, page1), fail=bad, logged_in=True, stop_on_existing=2)
        assert em.incomplete and "做一次完整扫描" in em.text("warn") and failed_in(em) == bad
        m = marker(f)
        assert (m["depth"], m["listed"], m["stuck"]) == (2, 2, stuck), m      # (before fix B: no depth, stuck 0)
    assert common._resting(m)
    clock.add(8)
    em = wb(timeline(st, page1), fail=bad, logged_in=True, stop_on_existing=2)
    assert "每 7 天完整扫描一次" in em.text() and "做一次完整扫描" not in em.text("warn")
    assert failed_in(em) == bad and common._resting(marker(f))


def test_weibo_new_post_on_top_still_counts_as_new(wb, og_tmp, clock):
    """Control: a post the author made since (a video on top of the waterfall) is new - no progress into the gap -,
    the post below it whose picture failed before is an old one: depth 5 of 6 listed (before fix B 4; 6 if a new post
    counted as old).  The marker's names match that post only: never another post's id, part of an id or the date."""
    st = TWV.statuses()
    m0, m5 = TWV.MIDS[0], TWV.MIDS[5]
    new = m0 + 4_000_000_000
    bad = f"{wb_day(m0)}_{m0}_2.jpg"
    wb(TWV.session(st), fail={bad})
    f = TWV.folder(og_tmp)
    sorted(f.glob(f"*_{m5}_1.*"))[0].unlink()
    st[new] = TWV.video_status(new)
    sess = refused(st, m5)
    lst = [st[m] for m in [new] + TWV.VIDEO]
    sess.routes.insert(0, (lambda m, u, kw: "profile/getWaterFallContent" in u,
                           FakeResponse(200, body={"ok": 1, "data": {"list": lst, "next_cursor": "-1"}})))
    clock.add(1)
    em = wb(sess, fail={bad}, stop_on_existing=2)
    assert em.incomplete and failed_in(em) == {bad}
    assert f"{wb_day(new)}_{new}_1.mp4" in {Path(p).name for s, p, _ in em.files if s == "ok"}
    m = marker(f)
    assert (m["depth"], m["listed"]) == (5, 6), m
    assert common.failed_before(em, f, m0) and common.failed_before(em, f, str(m0))
    for other in (new, TWV.MIDS[1], str(m0)[:-1], str(m0)[1:], f"{m0}7", wb_day(m0)):
        assert not common.failed_before(em, f, other), other


# ====================================================================== 小红书
NAME = "呆猫八条"
T0 = 1793529236000                  # test_xhs_engine.open_profile / _cards: note i is i days older


def nid(i: int) -> str:
    return f"6ae71593000000002501{i:04x}"


def xhs_day(i: int) -> str:
    return common.day_str(T0 - i * 86400_000)


def xhs_folder(og_tmp) -> Path:
    return og_tmp / "xiaohongshu" / NAME


def browse(xhs, monkeypatch, notes, cards, rest, fail=(), stop=2, posted=6):
    """One logged-in profile run through the hidden browser - test_xhs_engine's ``_browse`` (``_Lister``: the first
    batch holds the notes ``cards``, then ``rest``) with a CDN that refuses every URL containing one of ``fail``."""
    from cozone.engines.xhs_browser import Batch

    prof = XE.X.Profile(user_id=TXE.USER, nickname=NAME, posted=posted, has_more=True)
    lister = TXE._Lister(Batch(profile=prof, cards=TXE._cards(cards), has_more=True), rest)
    monkeypatch.setattr(XE.XiaohongshuEngine, "_make_lister", lambda self: lister)
    em, err, _, _ = xhs(TXE.PROFILE_URL, TXE.pages(notes=notes), TXE.media({k: TXE.Resp(403) for k in fail}),
                        logged_in=True, captions=False, stop_on_existing=stop)
    assert err is None, err
    return em


def test_xhs_note_on_top_that_failed_before_counts_as_an_old_note(xhs, og_tmp, monkeypatch, clock):
    """Logged in, the whole profile through the hidden browser: the newest note's 2nd picture keeps failing and risk
    control refuses the page of a note further down (note 3, a file of it gone).  The forced full scans count that
    note as one that was there (depth 3 of 3, not 2), the folder rests after two rounds, and the next update is
    incremental: the failing note's page is asked again (it restarts the streak), nothing is forced."""
    from cozone.engines.xhs_browser import Batch

    _, notes = TXE.open_profile(4)
    fail = [f"{nid(0)}img1"]
    bad = f"{xhs_day(0)}_{nid(0)}_2.jpg"
    f = xhs_folder(og_tmp)
    em = browse(xhs, monkeypatch, notes, range(4), [Batch(has_more=False)], fail=fail, stop=0, posted=4)
    assert failed_in(em) == {bad} and not em.incomplete
    assert (marker(f)["kind"], marker(f)["failed"]) == (common.FAILED, [bad])
    (f / f"{xhs_day(3)}_{nid(3)}_1.jpg").unlink()                  # note 3's page is asked again ...
    notes[nid(3)] = TXE.RISK                                        # ... and risk control refuses it
    for hours, stuck in ((1, 1), (7, 2)):
        clock.add(hours)
        em = browse(xhs, monkeypatch, notes, range(4), [], fail=fail, posted=4)
        assert em.incomplete and "获取中断" in em.text("warn") and "做一次完整扫描" in em.text("warn")
        assert failed_in(em) == {bad}
        m = marker(f)
        assert (m["depth"], m["listed"], m["stuck"]) == (3, 3, stuck), m      # (before fix B: depth 2)
    assert common._resting(m) and m["failed"] == [bad]
    clock.add(8)
    em = browse(xhs, monkeypatch, notes, range(4), [], fail=fail, posted=4)
    assert not em.incomplete and "每 7 天完整扫描一次" in em.text() and "做一次完整扫描" not in em.text("warn")
    assert failed_in(em) == {bad} and "增量更新：连续 2 个作品都已下载过" in em.text()
    assert common._resting(marker(f))


def test_xhs_every_note_above_the_cut_failing_still_counts_rounds(xhs, og_tmp, monkeypatch, clock):
    """The page stops loading after two notes, and both keep a file failing: a live photo's motion part
    (``_1_live.mp4``) and a picture.  The first, full download, where they were new, counts no round; from then on
    they are old notes whose files failed before: two forced full scans are rounds and the folder rests (before fix B:
    depth 0 for ever, every update a forced full scan with the logged-in account).  The resting update is incremental
    and asks both note pages again."""
    from cozone.engines.xhs_browser import Batch

    _, notes = TXE.open_profile(2)
    notes[nid(0)] = TXE.note_state(nid(0), "h5_note_live", time_ms=T0)
    live = TXE.load("h5_note_live")["noteData"]["data"]["noteData"]["imageList"][0]["stream"]["h264"][0]["masterUrl"]
    fail = [live.split("?", 1)[0].rsplit("/", 1)[-1], f"{nid(1)}img1"]   # (the motion part on every mirror)
    bad = {f"{xhs_day(0)}_{nid(0)}_1_live.mp4", f"{xhs_day(1)}_{nid(1)}_2.jpg"}
    f = xhs_folder(og_tmp)
    idle = [Batch(idle=True, has_more=False)]
    em = browse(xhs, monkeypatch, notes, range(2), idle, fail=fail, stop=0, posted=10)
    assert em.incomplete and failed_in(em) == bad and f"{xhs_day(0)}_{nid(0)}_2_live.mp4" in em.names()
    m = marker(f)
    assert m["kind"] == common.INTERRUPTED and set(m["failed"]) == bad and m["depth"] is None, m
    for hours, stuck in ((7, 1), (7, 2)):
        clock.add(hours)
        em = browse(xhs, monkeypatch, notes, range(2), idle, fail=fail, posted=10)
        assert em.incomplete and "做一次完整扫描" in em.text("warn") and failed_in(em) == bad
        m = marker(f)
        assert (m["depth"], m["listed"], m["stuck"]) == (2, 2, stuck), m      # (before fix B: no depth, stuck 0)
    assert common._resting(m)
    clock.add(8)
    em = browse(xhs, monkeypatch, notes, range(2), idle, fail=fail, posted=10)
    assert "每 7 天完整扫描一次" in em.text() and "做一次完整扫描" not in em.text("warn")
    assert failed_in(em) == bad and common._resting(marker(f))


def test_xhs_new_note_on_top_still_counts_as_new(xhs, og_tmp, monkeypatch, clock):
    """Control, the profile page alone (logged in without a browser kernel: the lite build): a note posted since is
    new, the note below it whose picture failed before is an old one - depth 4 of 5 listed before risk control
    refused note 5's page (before fix B 3).  The marker's names match that note only."""
    monkeypatch.setattr(XE.XiaohongshuEngine, "_make_lister", lambda self: None)
    st, notes = TXE.open_profile(6)
    earlier = copy.deepcopy(st)                                     # the first download: note 0 was not posted yet
    earlier["user"]["notes"][0] = earlier["user"]["notes"][0][1:]
    earlier["user"]["userPageData"]["posted"] = 5
    fail = {f"{nid(1)}img1": TXE.Resp(403)}
    bad = f"{xhs_day(1)}_{nid(1)}_2.jpg"
    f = xhs_folder(og_tmp)
    em, err, _, _ = xhs(TXE.PROFILE_URL, TXE.pages(profile=earlier, notes=notes), TXE.media(fail), logged_in=True,
                        captions=False)
    assert err is None and failed_in(em) == {bad} and marker(f)["kind"] == common.FAILED, err
    (f / f"{xhs_day(5)}_{nid(5)}_1.jpg").unlink()
    notes[nid(5)] = TXE.RISK
    clock.add(1)
    em, err, _, _ = xhs(TXE.PROFILE_URL, TXE.pages(profile=st, notes=notes), TXE.media(fail), logged_in=True,
                        captions=False, stop_on_existing=2)
    assert err is None and em.incomplete and failed_in(em) == {bad}, err
    assert {f"{xhs_day(0)}_{nid(0)}_1.jpg", f"{xhs_day(0)}_{nid(0)}_2.jpg"} <= set(em.names())
    m = marker(f)
    assert (m["depth"], m["listed"]) == (4, 5), m
    assert common.failed_before(em, f, nid(1))
    for other in (nid(0), nid(2), nid(1)[:-1], nid(1)[1:], f"{nid(1)}0", xhs_day(1)):
        assert not common.failed_before(em, f, other), other
