"""小红书 whole-profile listing with a login (v0.10), offline.

The engine side of ``engines/xhs_browser.py``: a fake lister stands in for the hidden browser (its batches are
what the scrolled profile page would deliver), note pages come from the fake ``requests`` session of
test_xhs_engine.  Covered: every batch is fetched and downloaded in order (server-rendered first page with dates,
API pages without), max items / incremental / date stops end the scrolling, a visitor login -> 需要登录, a
refusal or an idle page half-way -> files kept + listing incomplete, a rednote.com login (pages go to
www.rednote.com, the desktop note page falls back to the H5 page and the H5 page is then asked first), a guest
login on one site and a real one on the other, the lister switch / lite fallback, and the parsing of the API
answers (``user_posted`` / ``user/me``) and of the two sites.
v0.11: a captcha / a login the site refuses -> NeedVerify (half-way: files kept, listing incomplete, a need_verify
error event), a login that turns into a visitor half-way and 3 notes in a row asking for a login -> need_login
error event, the 20-minute cap of a whole-profile listing, the random pause between logged-in note pages.
"""
from __future__ import annotations

import copy
import shutil
from pathlib import Path

import pytest

from cozone.core.errors import NeedLoginError, NeedVerifyError, RateLimitedError, TransientError
from cozone.engines import common
from cozone.engines import xiaohongshu_engine as XE
from cozone.engines import xiaohongshu_parse as X
from cozone.engines.xhs_browser import Batch, cookie_dicts, url_allowed
import test_xhs_engine as TE
from test_xhs_engine import USER, Resp, Session, masked_profile, note_state, page, pages

run = TE.run                      # the engine-run fixture of test_xhs_engine

T0 = 1793529236000
DAY = 86400_000
NAME = "呆猫八条"


def nid(i: int) -> str:
    return f"6ae71593000000002501{i:04x}"


def card(i: int, dated: bool = True, sticky: bool = False) -> X.Card:
    return X.Card(note_id=nid(i), token=f"ABcard{i}=", type="normal", title=f"笔记 {i}",
                  time_ms=T0 - i * DAY if dated else 0, sticky=sticky)


def profile(posted: int) -> X.Profile:
    return X.Profile(user_id=USER, nickname=NAME, posted=posted, has_more=True)


def notes_for(n: int) -> dict:
    return {nid(i): note_state(nid(i), time_ms=T0 - i * DAY) for i in range(n)}


class FakeLister:
    """``XhsBrowser`` double: ``begin`` = the first batch (or one per site), ``batches`` = what list_next gives."""

    def __init__(self, begin, batches=()):
        self.begin = list(begin) if isinstance(begin, list) else [begin]
        self.batches = list(batches)
        self.urls: list[str] = []
        self.next_calls = 0
        self.ended = self.closed = False

    def list_begin(self, url, timeout=45):
        self.urls.append(url)
        return self.begin.pop(0) if len(self.begin) > 1 else self.begin[0]

    def list_next(self):
        self.next_calls += 1
        return self.batches.pop(0) if self.batches else Batch(idle=True, has_more=False)

    def list_end(self):
        self.ended = True

    def close(self):
        self.closed = True


@pytest.fixture
def browsed(run, monkeypatch):
    """browsed(lister, page_session, cookies=[(name, domain)], **options) -> (em, err, page_session)."""
    def go(lister, ps, cookies=(("web_session", ".xiaohongshu.com"),), **opts):
        for name, dom in cookies:
            ps.cookies.set(name, "040069b0fixture" if name == "web_session" else "x", domain=dom, path="/")
        monkeypatch.setattr(XE.XiaohongshuEngine, "_make_lister", lambda self: lister)
        o = dict(captions=False)
        o.update(opts)
        em, err, ps, _ = run(f"https://www.xiaohongshu.com/user/profile/{USER}?xsec_token=ABuser=&xsec_source=pc_note",
                             ps, **o)
        return em, err, ps
    return go


def downloaded_ids(em) -> list[str]:
    seen: list[str] = []
    for s, p, _ in em.files:
        if s == "ok":
            i = Path(p).name.split("_")[1]
            if i not in seen:
                seen.append(i)
    return seen


# ====================================================================== the whole profile
def test_every_batch_is_listed_and_downloaded(browsed, og_tmp):
    first = Batch(profile=profile(10), cards=[card(i) for i in range(4)], has_more=True, me="我的小号")
    lister = FakeLister(first, [Batch(cards=[card(i, dated=False) for i in range(4, 8)], has_more=True),
                                Batch(cards=[card(i, dated=False) for i in range(8, 10)], has_more=False)])
    em, err, ps = browsed(lister, pages(notes=notes_for(10)))
    assert err is None, err
    assert downloaded_ids(em) == [nid(i) for i in range(10)] and len(em.names()) == 20
    assert lister.next_calls == 2 and lister.ended and lister.closed
    assert lister.urls == [f"https://www.xiaohongshu.com/user/profile/{USER}?xsec_token=ABuser%3D&xsec_source=pc_note"]
    # each note through its own desktop page (token of the card, source pc_user), never the profile page itself
    assert ps.urls()[0] == f"https://www.xiaohongshu.com/explore/{nid(0)}?xsec_token=ABcard0%3D&xsec_source=pc_user"
    assert len(ps.calls) == 10 and not any("/user/profile/" in u for u in ps.urls())
    assert "已获取 10 篇笔记 / 10" in em.text() and "登录账号：我的小号" in em.text()
    assert not em.text("warn") and not em.incomplete
    assert not (og_tmp / "xiaohongshu" / NAME / common.INCOMPLETE_FILE).exists()


def test_stop_rules_end_the_scrolling(browsed):
    first = Batch(profile=profile(10), cards=[card(i) for i in range(4)], has_more=True)
    lister = FakeLister(first, [Batch(cards=[card(i) for i in range(4, 8)], has_more=True)])
    em, err, ps = browsed(lister, pages(notes=notes_for(8)), max_items=3)
    assert err is None and downloaded_ids(em) == [nid(i) for i in range(3)] and lister.next_calls == 0
    # incremental: the first 3 exist now -> 2 existing in a row stop before any scrolling
    lister = FakeLister(first, [Batch(cards=[card(i) for i in range(4, 8)], has_more=True)])
    em, err, ps = browsed(lister, pages(notes=notes_for(8)), stop_on_existing=2)
    assert err is None and "增量更新：连续 2 个作品都已下载过" in em.text() and lister.next_calls == 0


def test_date_filter_uses_the_note_date_for_api_cards(browsed):
    first = Batch(profile=profile(10), cards=[card(i) for i in range(2)], has_more=True)
    # API cards carry no date: the note page's own date decides; note 5 is older than the range -> stop
    lister = FakeLister(first, [Batch(cards=[card(i, dated=False) for i in range(2, 8)], has_more=True)])
    day4 = common.day_str(T0 - 4 * DAY)
    em, err, ps = browsed(lister, pages(notes=notes_for(8)), date_from=day4)
    assert err is None, err
    assert downloaded_ids(em) == [nid(i) for i in range(5)] and lister.next_calls == 1
    assert len(ps.calls) == 6                               # notes 0-5: note 5 was fetched to learn its date


def test_visitor_login_needs_login(browsed):
    lister = FakeLister(Batch(profile=profile(10), masked=4, guest=True, has_more=False))
    em, err, ps = browsed(lister, pages())
    assert isinstance(err, NeedLoginError) and "重新登录" in str(err)
    assert ps.calls == [] and lister.closed


def test_profile_page_refusals(browsed):
    em, err, _ = browsed(FakeLister(Batch(issue=X.PageIssue("captcha", "461"))), pages())
    assert isinstance(err, NeedVerifyError) and "「处理验证」" in str(err)       # v0.11: logged in -> a human
    em, err, _ = browsed(FakeLister(Batch(issue=X.PageIssue("risk", "300013", "访问频次异常"))), pages())
    assert isinstance(err, RateLimitedError)
    em, err, _ = browsed(FakeLister(Batch(issue=X.PageIssue("login"))), pages())
    assert isinstance(err, NeedLoginError) and "登录状态可能已失效" in str(err)


def test_refusal_half_way_keeps_files_and_marks_incomplete(browsed, og_tmp):
    first = Batch(profile=profile(10), cards=[card(i) for i in range(3)], has_more=True)
    lister = FakeLister(first, [Batch(issue=X.PageIssue("risk", "300013", "访问频次异常"))])
    em, err, ps = browsed(lister, pages(notes=notes_for(3)))
    assert err is None, err
    assert len(downloaded_ids(em)) == 3 and em.incomplete and "获取中断" in em.text("warn")
    assert "安全限制" in em.text("warn")
    assert (og_tmp / "xiaohongshu" / NAME / common.INCOMPLETE_FILE).exists()


def test_idle_page_half_way_marks_incomplete(browsed):
    first = Batch(profile=profile(10), cards=[card(i) for i in range(3)], has_more=True)
    em, err, _ = browsed(FakeLister(first, [Batch(idle=True, has_more=False)]), pages(notes=notes_for(3)))
    assert err is None and em.incomplete and "页面滚动没有加载出更多笔记（已列出 3 篇 / 共 10 篇）" in em.text("warn")


def test_page_without_more_notes_is_complete_even_when_the_count_is_higher(browsed):
    first = Batch(profile=profile(12), cards=[card(i) for i in range(3)], has_more=False)
    em, err, _ = browsed(FakeLister(first), pages(notes=notes_for(3)))
    assert err is None and not em.incomplete
    assert "主页显示共 12 篇，列出 3 篇" in em.text()


# ====================================================================== the two sites
def site_pages(answers: dict):
    """Router by host + kind: ``answers[(site, 'h5'|'web')] = state | redirect URL``; unknown -> 404."""
    def handler(url, headers, kw):
        site = url.split("/", 3)[2]
        kind = "h5" if "/discovery/item/" in url else "web"
        v = answers.get((site, kind))
        if v is None:
            return Resp(404, "", url)
        if isinstance(v, str):
            return Resp(200, "<html>redirected</html>", v)
        if isinstance(v, dict) and "_by_id" in v:
            nid_ = url.split("?", 1)[0].rsplit("/", 1)[-1]
            return Resp(200, page(v["_by_id"][nid_]), url)
        return Resp(200, page(v), url)
    return Session(handler)


def test_rednote_login_uses_rednote_and_learns_the_working_page(browsed):
    by_id = {"_by_id": notes_for(3)}
    redirect = "https://www.rednote.com/discovery/item/x?xsec_token=y"     # desktop page -> H5 path, no note
    ps = site_pages({("www.rednote.com", "web"): redirect, ("www.rednote.com", "h5"): by_id})
    first = Batch(profile=profile(3), cards=[card(i) for i in range(3)], has_more=False,
                  url=f"https://www.rednote.com/user/profile/{USER}")
    lister = FakeLister(first)
    em, err, ps = browsed(lister, ps, cookies=(("web_session", ".rednote.com"), ("a1", ".rednote.com")))
    assert err is None, err
    assert lister.urls[0].startswith(f"https://www.rednote.com/user/profile/{USER}?")
    assert downloaded_ids(em) == [nid(i) for i in range(3)]
    hosts_kinds = [(u.split("/", 3)[2], "h5" if "/discovery/item/" in u else "web") for u in ps.urls()]
    # note 0: desktop then H5 on rednote.com; notes 1-2: straight to the H5 page that answered
    assert hosts_kinds == [("www.rednote.com", "web"), ("www.rednote.com", "h5"),
                           ("www.rednote.com", "h5"), ("www.rednote.com", "h5")]


def test_rednote_login_falls_back_to_the_anonymous_h5_page(browsed):
    ps = site_pages({("www.xiaohongshu.com", "h5"): {"_by_id": notes_for(2)}})
    first = Batch(profile=profile(2), cards=[card(i) for i in range(2)], has_more=False)
    em, err, ps = browsed(FakeLister(first), ps, cookies=(("web_session", ".rednote.com"),))
    assert err is None and downloaded_ids(em) == [nid(0), nid(1)]
    assert [u.split("/", 3)[2] for u in ps.urls()] == ["www.rednote.com", "www.rednote.com",
                                                        "www.xiaohongshu.com", "www.xiaohongshu.com"]


def test_guest_on_one_site_tries_the_other(browsed):
    guest = Batch(profile=profile(2), masked=2, guest=True, has_more=False)
    good = Batch(profile=profile(2), cards=[card(i) for i in range(2)], has_more=False,
                 url=f"https://www.rednote.com/user/profile/{USER}")
    lister = FakeLister([guest, good])
    ps = site_pages({("www.rednote.com", "web"): {"_by_id": notes_for(2)}})
    em, err, ps = browsed(lister, ps, cookies=(("web_session", ".xiaohongshu.com"), ("web_session", ".rednote.com")))
    assert err is None, err
    assert [u.split("/", 3)[2] for u in lister.urls] == ["www.xiaohongshu.com", "www.rednote.com"]
    assert downloaded_ids(em) == [nid(0), nid(1)]
    assert all("www.rednote.com" in u for u in ps.urls())


# ====================================================================== .og_notes.txt (incremental runs)
def test_note_ledger_spares_page_requests_on_incremental_runs(browsed, og_tmp, monkeypatch):
    folder = og_tmp / "xiaohongshu" / NAME

    def lister():
        return FakeLister(Batch(profile=profile(4), cards=[card(i) for i in range(4)], has_more=False))
    em, err, ps = browsed(lister(), pages(notes=notes_for(4)))
    assert err is None and len(ps.calls) == 4
    lines = (folder / XE.LEDGER_FILE).read_text("utf-8").splitlines()
    assert len(lines) == 4 and lines[0].split()[0] == nid(0) and lines[0].split()[2:] == ["i1", "i2"]
    # v0.12: a full scan (no 「只补新内容」) asks no page of a complete note either
    em, err, ps = browsed(lister(), pages(notes=notes_for(4)))
    assert err is None and len(ps.calls) == 0
    # ... OG_XHS_REFETCH=1 restores v0.11: a full scan asks every page again
    monkeypatch.setenv("OG_XHS_REFETCH", "1")
    em, err, ps = browsed(lister(), pages(notes=notes_for(4)))
    assert err is None and len(ps.calls) == 4
    monkeypatch.delenv("OG_XHS_REFETCH")
    # incremental: complete notes cost no request; a deleted file brings its note back
    stem = lines[2].split()[1]
    (folder / f"{stem}_2.jpg").unlink()
    em, err, ps = browsed(lister(), pages(notes=notes_for(4)), stop_on_existing=10)
    assert err is None and [u.split("?", 1)[0].rsplit("/", 1)[-1] for u in ps.urls()] == [nid(2)]
    assert em.names() == [f"{stem}_2.jpg"] and len(em.names("skip")) == 7
    assert "（已下载过，未重新请求）" in em.text()
    # a hand-edited / foreign line is ignored, the file is never trusted for paths
    with open(folder / XE.LEDGER_FILE, "a", encoding="utf-8") as f:
        f.write(f"{nid(3)} ../../evil i1\nnot-a-note x y\n")
    led = XE._Ledger(folder)
    assert led.complete(nid(3), True, True, False)[0].endswith(nid(3)) and led.complete("not-a-note", 1, 1, 0) is None


def test_note_ledger_knows_the_live_part_and_captions(og_tmp):
    led = XE._Ledger(og_tmp)
    stem = f"20261101_{nid(7)}"
    led.add(nid(7), stem, ["i1", "i2", "v2_live"])
    (og_tmp / f"{stem}_1.png").write_bytes(b"x")         # renamed after the download: any image extension
    (og_tmp / f"{stem}_2.jpg").write_bytes(b"x")
    assert led.complete(nid(7), True, False, False)[1] == [og_tmp / f"{stem}_1.png", og_tmp / f"{stem}_2.jpg"]
    assert led.complete(nid(7), True, True, False) is None          # videos wanted now: the live part is missing
    (og_tmp / f"{stem}_2_live.mp4").write_bytes(b"x")
    assert len(led.complete(nid(7), True, True, False)[1]) == 3
    assert led.complete(nid(7), True, True, True) is None           # captions wanted: the .txt is missing
    (og_tmp / f"{stem}.txt").write_text("c", "utf-8")
    assert led.complete(nid(7), True, True, True) is not None
    assert XE._Ledger(og_tmp).complete(nid(7), True, True, True) is not None     # read back from the file


# ====================================================================== a login the site rejects
def rejecting(notes: dict, profile_state=None):
    """Pages that answer HTTP 500 to the login (measured 2026-11-02 for an invalid ``web_session``) and the normal
    page without it (``X-Anon``, see test_xhs_engine.AnonSession)."""
    def handler(url, headers, kw):
        if not headers.get("X-Anon"):
            return Resp(500, "", url)
        path = url.split("?", 1)[0]
        if "/user/profile/" in path:
            return Resp(200, page(profile_state), url) if profile_state else Resp(500, "", url)
        nid_ = path.rsplit("/", 1)[-1]
        return Resp(200, page(notes[nid_]), url) if nid_ in notes else Resp(404, "", url)
    return Session(handler)


def test_rejected_login_single_note_falls_back_to_no_login(run):
    em, err, ps, _ = run(f"https://www.xiaohongshu.com/discovery/item/{nid(0)}?xsec_token=CBx=&xsec_source=app_share",
                         rejecting(notes_for(1)), logged_in=True, captions=False)
    assert err is None, err
    assert downloaded_ids(em) == [nid(0)]
    anon = [h.get("X-Anon") == "1" for _, _, h in ps.calls]
    assert anon == [False, False, True] and "/discovery/item/" in ps.urls()[2]
    assert "小红书对当前登录返回HTTP 500，这篇笔记改为不带登录下载" in em.text("warn")


def test_rejected_login_profile_listing_learns_the_working_page(browsed):
    first = Batch(profile=profile(3), cards=[card(i) for i in range(3)], has_more=False)
    em, err, ps = browsed(FakeLister(first), rejecting(notes_for(3)))
    assert err is None and downloaded_ids(em) == [nid(i) for i in range(3)]
    anon = [h.get("X-Anon") == "1" for _, _, h in ps.calls]
    assert anon == [False, False, True, True, True]          # notes 1-2 go straight to the page that answered
    assert em.text("warn").count("改为不带登录下载") == 1


def test_profile_page_rejecting_the_login_needs_login(browsed):
    lister = FakeLister(Batch(issue=X.PageIssue("server", "500")))
    em, err, ps = browsed(lister, rejecting({}, profile_state=masked_profile()))
    # v0.11: a login the site refuses is a human verification (hold + 「处理验证」), never retried with the account
    assert isinstance(err, NeedVerifyError) and "拒绝了当前登录" in str(err) and "HTTP 500" in str(err)
    assert [h.get("X-Anon") for _, _, h in ps.calls] == ["1"]      # one check of the profile without the login
    # the profile fails without the login too: a server problem, not the login
    em, err, ps = browsed(FakeLister(Batch(issue=X.PageIssue("server", "500"))), rejecting({}))
    assert not isinstance(err, (NeedLoginError, NeedVerifyError)) and "服务器错误" in str(err)


def test_profile_page_rejecting_the_login_without_browser(run, monkeypatch):
    """Lite build / no browser: the profile page itself (requests) gets the 500 -> the same need-login answer."""
    monkeypatch.setattr(XE.XiaohongshuEngine, "_make_lister", lambda self: None)
    em, err, ps, _ = run(f"https://www.xiaohongshu.com/user/profile/{USER}?xsec_token=ABuser=&xsec_source=pc_note",
                         rejecting({}, profile_state=masked_profile()), logged_in=True, captions=False)
    assert isinstance(err, NeedVerifyError) and "拒绝了当前登录" in str(err)
    assert [h.get("X-Anon") for _, _, h in ps.calls] == [None, "1"]


def test_anonymous_session_never_carries_the_login(monkeypatch):
    from cozone.core.models import TaskOptions, TaskSpec

    spec = TaskSpec(url="u", platform="xiaohongshu", kind="single", out_dir=".", proxy="http://127.0.0.1:9",
                    options=TaskOptions())
    s = XE.anonymous_session(spec)
    assert {c.name for c in s.cookies} == {"a1", "webId"} and s.proxies["https"] == "http://127.0.0.1:9"


# ====================================================================== switches
def test_without_a_lister_the_profile_page_gives_the_newest_page(run, monkeypatch):
    from test_xhs_engine import open_profile

    st, notes = open_profile(2, posted=40, has_more=True)
    monkeypatch.setattr(XE.XiaohongshuEngine, "_make_lister", lambda self: None)
    em, err, ps, _ = run(f"https://www.xiaohongshu.com/user/profile/{USER}?xsec_token=ABuser=&xsec_source=pc_note",
                         pages(profile=st, notes=notes), logged_in=True, captions=False)
    assert err is None and "已获取最新的 2 篇笔记" in em.text("warn")


def test_anonymous_profile_never_starts_the_browser(run, monkeypatch):
    def boom(self):
        raise AssertionError("no browser for a visitor")
    monkeypatch.setattr(XE.XiaohongshuEngine, "_make_lister", boom)
    em, err, ps, _ = run(f"https://www.xiaohongshu.com/user/profile/{USER}?xsec_token=ABuser=&xsec_source=pc_note",
                         pages(profile=masked_profile()))
    assert isinstance(err, NeedLoginError)


def test_make_lister_switches(monkeypatch):
    eng = XE.XiaohongshuEngine.__new__(XE.XiaohongshuEngine)
    monkeypatch.setenv("OG_XHS_BROWSER", "0")
    assert eng._make_lister() is None
    monkeypatch.setenv("OG_XHS_BROWSER", "1")
    monkeypatch.setenv("OG_FORCE_LITE", "1")
    assert eng._make_lister() is None


# ====================================================================== parsing
def posted(notes, has_more=False, **top):
    body = {"code": 0, "success": True, "msg": "成功", "data": {"has_more": has_more, "cursor": "c1", "notes": notes}}
    body.update(top)
    return body


def test_user_posted_answers():
    visitor = posted([{"note_id": "", "xsec_token": "ABx=", "type": "normal", "display_title": "关于自我介绍 ",
                       "interact_info": {"sticky": True}}] * 3)
    pg = X.posted_page(200, visitor)
    assert pg.issue is None and pg.has_more is False and [c.note_id for c in pg.cards] == ["", "", ""]
    assert pg.cards[0].sticky and pg.cards[0].title == "关于自我介绍" and pg.cards[0].token == "ABx="
    real = posted([{"note_id": nid(1), "xsec_token": "ABy=", "type": "video", "display_title": "t",
                    "interact_info": {"sticky": False}}], has_more=True)
    pg = X.posted_page(200, real)
    assert [(c.note_id, c.type, c.time_ms) for c in pg.cards] == [(nid(1), "video", 0)] and pg.has_more
    assert pg.cursor == "c1"
    for status, body, kind in [(200, {"code": -101, "success": False, "msg": "无登录信息，或登录信息为空"}, "login"),
                               (200, {"code": -100, "success": False, "msg": "登录已过期"}, "login"),
                               (200, {"code": 300013, "success": False, "msg": "访问频次异常"}, "risk"),
                               (461, None, "captcha"), (429, None, "rate"), (502, None, "server"),
                               (200, None, "empty"), (200, {"code": 1234, "success": False, "msg": "x"}, "server")]:
        assert X.posted_page(status, body).issue.kind == kind, (status, body)


def test_user_me_answers():
    assert X.me_answer(200, {"code": 0, "success": True, "data": {"guest": True, "user_id": "u"}}) == \
        {"guest": True, "nickname": ""}
    assert X.me_answer(200, {"code": 0, "success": True, "data": {"guest": False, "nickname": " 小号 "}}) == \
        {"guest": False, "nickname": "小号"}
    assert X.me_answer(200, {"code": -101, "success": False, "msg": "无登录信息"})["guest"] is True
    assert X.me_answer(500, None) is None and X.me_answer(200, {"code": 7, "success": False}) is None


def test_sites_and_urls():
    assert X.site_of_host(".rednote.com") == X.REDNOTE_SITE and X.site_of_host("www.xiaohongshu.com") == X.SITE
    assert X.site_of_host("example.com") == "" and X.site_of_host("notrednote.com") == ""

    class C:
        def __init__(self, name, domain, value="v"):
            self.name, self.domain, self.value = name, domain, value
    assert X.login_sites([C("web_session", ".rednote.com"), C("web_session", ".xiaohongshu.com")]) == \
        [X.SITE, X.REDNOTE_SITE]
    assert X.login_sites([C("web_session", ".rednote.com"), C("a1", ".xiaohongshu.com")]) == [X.REDNOTE_SITE]
    assert X.login_sites([C("web_session", ".rednote.com", "")]) == []
    assert X.note_page_url(nid(1), "T=", "pc_user", site=X.REDNOTE_SITE) == \
        f"https://www.rednote.com/explore/{nid(1)}?xsec_token=T%3D&xsec_source=pc_user"
    assert X.profile_page_url(USER, site=X.REDNOTE_SITE) == f"https://www.rednote.com/user/profile/{USER}"


def test_browser_helpers():
    assert url_allowed("https://www.rednote.com/user/profile/x") and url_allowed("https://www.xiaohongshu.com/")
    assert not url_allowed("https://www.douyin.com/") and not url_allowed("file:///c:/x")
    assert url_allowed("http://127.0.0.1:8123/user/profile/x", ("127.0.0.1",))

    class C:
        def __init__(self, name, domain):
            self.name, self.domain, self.value, self.path, self.secure = name, domain, "v", "/", True
    out = cookie_dicts([C("web_session", ".rednote.com"), C("a1", ".xiaohongshu.com"), C("sessionid", ".douyin.com")])
    assert [(c["name"], c["domain"]) for c in out] == [("web_session", ".rednote.com"), ("a1", ".xiaohongshu.com")]


def test_page_state_js_constructs():
    """rednote.com page states carry ``new Set([])`` (seen 2026-11-02); strings that look alike stay untouched."""
    html = ('<script>window.__INITIAL_STATE__={"user":{"loggedIn":false,"notes":[[]]},"translate":'
            '{"originalCommentIds":new Set([]),"m":new Map([["k",1]]),"d":new Date(17),"e":new Set()},'
            '"s":"new Set([1]) renew undefined","u":undefined}</script>')
    st = X.extract_state(html)
    assert st["translate"] == {"originalCommentIds": [], "m": [["k", 1]], "d": 17, "e": []}
    assert st["s"] == "new Set([1]) renew undefined" and st["u"] is None
    assert X.state_logged_in(st) is False
    assert X.state_logged_in({"user": {}}) is None and X.state_logged_in(None) is None


def test_profile_data_from_user_otherinfo_and_cards_without_profile_data():
    body = {"code": 0, "success": True, "data": {"basic_info": {"nickname": " 呆猫八条 ", "red_id": "9861276720"},
                                                 "posted": 302}}
    p = X.profile_from_otherinfo(200, body, USER)
    assert (p.nickname, p.red_id, p.posted, p.cards) == (NAME, "9861276720", 302, [])
    assert X.profile_from_otherinfo(200, {"code": -101, "success": False}) is None
    assert X.profile_from_otherinfo(200, {"code": 0, "success": True, "data": {"basic_info": {}}}) is None
    # a page state without profile data still lists its cards (the name comes from user/otherinfo then)
    st = copy.deepcopy(masked_profile())
    st["user"]["userPageData"] = {}
    for i, c in enumerate(st["user"]["notes"][0]):
        c["noteCard"]["noteId"] = nid(i)
    prof = X.profile_from_state(st, USER)
    assert prof.nickname == "" and prof.posted is None and len(prof.usable) == len(st["user"]["notes"][0])
    st["user"]["notes"] = [[], [], []]
    assert X.profile_from_state(st, USER) is None


def test_cards_from_a_logged_in_style_page_state():
    """The first batch of the browser comes from the page's own state, parsed like the requests path does."""
    st = copy.deepcopy(masked_profile())
    for i, c in enumerate(st["user"]["notes"][0]):
        c["noteCard"]["noteId"] = nid(i)
    prof = X.profile_from_state(st, USER)
    assert prof.nickname == NAME and len(prof.usable) == len(prof.cards) > 0


# ====================================================================== v0.11: login problems half-way, time cap
class RecEm(TE.Em):
    """The test Em plus the ``error`` events the engine sends for a problem met half-way."""

    def __init__(self):
        super().__init__()
        self.errors: list[tuple[str, str]] = []

    def error(self, msg, need_login=False, kind=None, need_verify=False):
        self.errors.append((kind, str(msg)))


@pytest.fixture
def rec(monkeypatch):
    monkeypatch.setattr(TE, "Em", RecEm)           # the run fixture builds its Em from this name


def test_captcha_half_way_keeps_files_and_says_need_verify(browsed, rec, og_tmp):
    first = Batch(profile=profile(10), cards=[card(i) for i in range(3)], has_more=True)
    lister = FakeLister(first, [Batch(issue=X.PageIssue("captcha", "461", "需要安全验证"))])
    em, err, ps = browsed(lister, pages(notes=notes_for(3)))
    assert err is None, err
    assert len(downloaded_ids(em)) == 3 and em.incomplete
    assert [k for k, _ in em.errors] == ["need_verify"] and "「处理验证」" in em.errors[0][1]
    assert "获取中断" in em.text("warn")
    assert (og_tmp / "xiaohongshu" / NAME / common.INCOMPLETE_FILE).exists()


def test_note_page_captcha_stops_at_once(browsed, rec, og_tmp):
    """A captcha on a note page while logged in: NeedVerify, no further note page is asked for."""
    st = notes_for(4)
    st[nid(1)] = TE.CAPTCHA
    lister = FakeLister(Batch(profile=profile(4), cards=[card(i) for i in range(4)], has_more=False))
    em, err, ps = browsed(lister, pages(notes=st))
    assert err is None and downloaded_ids(em) == [nid(0)] and em.incomplete
    assert [k for k, _ in em.errors] == ["need_verify"]
    assert [u.split("?", 1)[0].rsplit("/", 1)[-1] for u in ps.urls()] == [nid(0), nid(1)]
    # the very first note: nothing saved -> the task ends with the error itself (a fresh folder: v0.12 never asks
    # again for nid(0), downloaded above)
    shutil.rmtree(og_tmp / "xiaohongshu", ignore_errors=True)
    st = notes_for(2)
    st[nid(0)] = TE.CAPTCHA
    lister = FakeLister(Batch(profile=profile(2), cards=[card(i) for i in range(2)], has_more=False))
    em, err, ps = browsed(lister, pages(notes=st))
    assert isinstance(err, NeedVerifyError) and len(ps.calls) == 1


def test_visitor_half_way_says_need_login(browsed, rec):
    first = Batch(profile=profile(10), cards=[card(i) for i in range(3)], has_more=True)
    lister = FakeLister(first, [Batch(guest=True, has_more=False)])
    em, err, _ = browsed(lister, pages(notes=notes_for(3)))
    assert err is None and len(downloaded_ids(em)) == 3 and em.incomplete
    assert em.errors == [("need_login", XE.LOGIN_EXPIRED)]


def test_three_notes_in_a_row_asking_for_a_login_stop_the_listing(browsed, rec):
    st = notes_for(8)
    for i in (2, 3, 4):
        st[nid(i)] = TE.LOGIN
    lister = FakeLister(Batch(profile=profile(8), cards=[card(i) for i in range(8)], has_more=False))
    em, err, ps = browsed(lister, pages(notes=st))
    assert err is None and downloaded_ids(em) == [nid(0), nid(1)] and em.incomplete
    assert [k for k, _ in em.errors] == ["need_login"] and "连续 3 篇" in em.errors[0][1]
    asked = [u.split("?", 1)[0].rsplit("/", 1)[-1] for u in ps.urls()]
    assert nid(5) not in asked, "the listing stops after the third refused note"
    # two in a row then a good one: the count starts again
    st = notes_for(6)
    st[nid(1)] = st[nid(2)] = TE.LOGIN
    lister = FakeLister(Batch(profile=profile(6), cards=[card(i) for i in range(6)], has_more=False))
    em, err, ps = browsed(lister, pages(notes=st))
    # (note 0 exists from the first run: skipped, not downloaded again)
    assert err is None and downloaded_ids(em) == [nid(3), nid(4), nid(5)] and em.errors == []
    assert not em.incomplete


def test_whole_profile_time_cap(browsed, rec, og_tmp):
    first = Batch(profile=profile(10), cards=[card(i) for i in range(3)], has_more=True)
    lister = FakeLister(first, [Batch(timed_out=True, has_more=False)])
    em, err, _ = browsed(lister, pages(notes=notes_for(3)))
    assert err is None and len(downloaded_ids(em)) == 3
    assert em.incomplete and em.errors == [], "a time cap is no error"
    assert "整页列表已运行 20 分钟" in em.text("warn") and "已列出 3 篇 / 共 10 篇" in em.text("warn")
    assert (og_tmp / "xiaohongshu" / NAME / common.INCOMPLETE_FILE).exists()


def test_browse_error_mapping():
    cap = XE.browse_error(X.PageIssue("captcha", "461"), None)
    assert isinstance(cap, NeedVerifyError) and "461" in str(cap)
    assert isinstance(XE.browse_error(X.PageIssue("rate", "461"), None), NeedVerifyError)
    assert isinstance(XE.browse_error(X.PageIssue("risk", "300011", "需要验证"), None), NeedVerifyError)
    assert isinstance(XE.browse_error(X.PageIssue("captcha", "461"), None, logged_in=False), RateLimitedError)
    assert isinstance(XE.browse_error(X.PageIssue("risk", "300013", "访问频次异常"), None), RateLimitedError)
    assert isinstance(XE.browse_error(X.PageIssue("rate", "429"), None), RateLimitedError)
    assert isinstance(XE.browse_error(X.PageIssue("login"), None), NeedLoginError)
    assert isinstance(XE.browse_error(None, True), NeedLoginError)
    assert XE.browse_error(None, False) is None and XE.browse_error(X.PageIssue("empty"), None) is None
    assert not isinstance(XE.browse_error(X.PageIssue("server", "500"), None), (NeedLoginError, TransientError))


def test_logged_in_note_pages_get_a_random_pause(monkeypatch):
    from cozone.core.models import TaskOptions, TaskSpec

    eng = XE.XiaohongshuEngine.__new__(XE.XiaohongshuEngine)
    eng.spec = TaskSpec(url="u", platform="xiaohongshu", kind="profile", out_dir=".", options=TaskOptions())
    eng.sleep, eng.timeout, eng.logged_in, eng._anon = 2.0, 5.0, True, None
    slept: list[float] = []
    monkeypatch.setattr(XE.time, "sleep", slept.append)
    monkeypatch.setattr(XE.random, "uniform", lambda a, b: b)

    class S:
        def get(self, url, **kw):
            return TE.Resp(200, "", url)
    eng.s = S()
    eng._last_page = XE.time.monotonic()
    eng._get_page("https://www.xiaohongshu.com/explore/x", h5=False)
    assert slept and 2.0 < slept[0] <= 2.0 * (1 + XE.PAGE_JITTER) + 0.01
    eng.logged_in, slept[:] = False, []
    eng._last_page = XE.time.monotonic()
    eng._get_page("https://www.xiaohongshu.com/explore/x", h5=False)
    assert slept and slept[0] <= 2.0 + 0.01, "anonymous: the plain interval"
