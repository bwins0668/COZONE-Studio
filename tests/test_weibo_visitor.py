"""微博 (v0.9): visitor identity kept between tasks, and the fast incremental check, offline.

* a session that already has the visitor SUB / SUBP of an earlier task skips the genvisitor2 handshake and
  is never mistaken for a login (``logged_in`` needs the user's own cookies)
* when Weibo refuses the kept identity (passport redirect / ``ok == -100``) it is forgotten
  (core/visitor.py) and the handshake is done once; the new identity is what gets saved
* incremental runs: image-wall posts whose recorded media plan (``.og_posts.txt``) is complete on disk
  count for the streak without a ``statuses/show`` request; anything missing still goes through it;
  v0.12: full scans use the plans too (``OG_WEIBO_REFETCH=1`` = v0.11); no sleep after the post that completes the
  streak
"""
from __future__ import annotations

import json

import pytest

from cozone.core import visitor
from cozone.engines import weibo_engine as WBE
from test_engine_parsers import FakeDownloader, FakeEm, FakeResponse, FakeSession, spec_for  # noqa: E402

UID = "2803301701"
USER = {"idstr": UID, "id": int(UID), "screen_name": "人民日报"}
# mids newest first; the mid encodes the post time, so the day prefix comes from it (no created_at needed)
MIDS = [5360823603037017 - k * 4_000_000_000 for k in range(8)]
WALL = {MIDS[0], MIDS[2], MIDS[3], MIDS[5], MIDS[6]}            # picture posts: only on the image wall
VIDEO = [m for m in MIDS if m not in WALL]                        # video posts: in the waterfall


def pic_status(mid: int, n: int = 2) -> dict:
    pids = [f"p{mid}x{i}" for i in range(n)]
    infos = {p: {"largest": {"url": f"https://wx1.sinaimg.cn/large/{p}.jpg"}, "type": "pic"} for p in pids}
    return {"idstr": str(mid), "mid": str(mid), "mblogid": f"B{mid}", "user": USER, "text_raw": f"图 {mid}",
            "pic_num": n, "pic_ids": pids, "pic_infos": infos}


def video_status(mid: int) -> dict:
    return {"idstr": str(mid), "mid": str(mid), "mblogid": f"V{mid}", "user": USER, "text_raw": f"视频 {mid}",
            "page_info": {"object_type": "video", "media_info": {"stream_url_hd": f"https://f.video.weibocdn.com/{mid}.mp4"}}}


def session(statuses: dict, refuse_first: str = "") -> FakeSession:
    """``refuse_first``: "redirect" | "-100" -> the first ajax call refuses the visitor identity."""
    s = FakeSession()
    state = {"refused": False}

    def cross(m, u, kw):
        s.cookies.set("SUB", "NEWSUB", domain=".weibo.com", path="/")
        s.cookies.set("SUBP", "NEWSUBP", domain=".weibo.com", path="/")
        return FakeResponse(302, "")

    s.route("passport.weibo.com/visitor/genvisitor2",
            FakeResponse(200, 'visitor_gray_callback({"data":{"tid":"t","sub":"S","subp":"P"}})'))
    s.route("passport.weibo.com/visitor/visitor", cross)

    def ajax(m, u, kw):
        path = u.split("/ajax/", 1)[1]
        params = kw.get("params") or {}
        if refuse_first and not state["refused"]:
            state["refused"] = True
            if refuse_first == "redirect":
                return FakeResponse(200, "<html>login</html>", url="https://passport.weibo.com/visitor/visitor?a=x")
            return FakeResponse(200, body={"ok": -100, "url": "https://passport.weibo.com/"})
        if path == "profile/info":
            return FakeResponse(200, body={"ok": 1, "data": {"user": dict(USER, statuses_count=len(MIDS))}})
        if path == "profile/getWaterFallContent":
            lst = [statuses[m] for m in VIDEO]
            return FakeResponse(200, body={"ok": 1, "data": {"list": lst, "next_cursor": "-1"}})
        if path == "profile/getImageWall":
            items = [{"mid": str(m), "pid": p, "type": "pic"} for m in sorted(WALL, reverse=True)
                     for p in statuses[m]["pic_ids"]]
            return FakeResponse(200, body={"ok": 1, "data": {"list": items, "since_id": "0"}})
        if path == "statuses/show":
            st = statuses.get(int(params.get("id", 0)))
            return FakeResponse(200, body=dict(st, ok=1) if st else {"ok": 0, "message": "not found"})
        if path == "statuses/mymblog":
            page = int(params.get("page") or 1)
            lst = [statuses[m] for m in MIDS] if page == 1 else []
            return FakeResponse(200, body={"ok": 1, "data": {"list": lst, "since_id": "1" if lst else ""}})
        return FakeResponse(200, body={"ok": 0, "message": f"unexpected {path}"})

    s.route(WBE.ROOT + "/ajax/", ajax)
    return s


def statuses() -> dict:
    return {m: (pic_status(m) if m in WALL else video_status(m)) for m in MIDS}


@pytest.fixture
def run(monkeypatch, og_tmp):
    sleeps: list[float] = []
    monkeypatch.setattr(WBE.time, "sleep", lambda s: sleeps.append(s))
    FakeDownloader.instances.clear()

    def go(sess, apply_visitor=False, **opts):
        def make(spec, headers=None):
            if apply_visitor:                       # what base.make_session does for an anonymous task
                visitor.apply(sess, spec.platform)
                visitor.track(sess, spec.platform)
            return sess
        monkeypatch.setattr(WBE, "make_session", make)
        monkeypatch.setattr(WBE, "MediaDownloader", FakeDownloader)
        spec = spec_for("weibo", f"https://weibo.com/u/{UID}", og_tmp, kind="profile", **opts)
        em = FakeEm()
        sleeps.clear()
        WBE.WeiboEngine().run(spec, em)
        return em, spec
    go.sleeps = sleeps
    return go


@pytest.fixture
def store(og_tmp, monkeypatch):
    monkeypatch.setenv("APPDATA", str(og_tmp / "appdata"))
    monkeypatch.setenv("OG_VISITOR", "1")
    visitor._reset_for_tests()
    yield og_tmp / "appdata" / "COZONE" / "visitor"
    visitor._reset_for_tests()


def calls(sess, part: str) -> list:
    return [c for c in sess.calls if part in c[1]]


def folder(og_tmp):
    return og_tmp / "weibo" / "人民日报"


def materialise() -> None:
    for _, p, _ in FakeDownloader.instances[-1].files:
        p.write_bytes(b"x")


# ====================================================================== visitor identity
def test_kept_visitor_skips_the_handshake_and_is_not_a_login(run):
    sess = session(statuses())
    sess.cookies.set("SUB", "KEPT", domain=".weibo.com", path="/")
    sess.cookies.set("SUBP", "KEPTP", domain=".weibo.com", path="/")
    em, _ = run(sess)
    assert not calls(sess, "passport.weibo.com"), "no genvisitor2 handshake with a kept identity"
    assert not calls(sess, "statuses/mymblog"), "a visitor SUB is not a login: the anonymous listing is used"
    assert calls(sess, "getWaterFallContent") and calls(sess, "getImageWall")
    assert "沿用之前的微博访客身份" in em.text()
    # without any SUB the handshake runs as before
    sess = session(statuses())
    run(sess)
    assert sess.calls[0][1].startswith("https://passport.weibo.com/visitor/genvisitor2")


@pytest.mark.parametrize("how", ["redirect", "-100"])
def test_refused_visitor_is_forgotten_and_renewed_once(run, store, how):
    old = FakeSession()
    old.cookies.set("SUB", "OLDSUB", domain=".weibo.com", path="/")
    old.cookies.set("SUBP", "OLDSUBP", domain=".weibo.com", path="/")
    assert visitor.remember(old, "weibo") == 2
    sess = session(statuses(), refuse_first=how)
    em, _ = run(sess, apply_visitor=True)
    assert sess.cookies.get("SUB", domain=".weibo.com") == "NEWSUB"
    assert len(calls(sess, "visitor/genvisitor2")) == 1, "one new handshake"
    assert not (store / "weibo.json").exists(), "the refused identity was dropped from the store"
    assert FakeDownloader.instances[-1].files, "the listing went on with the new identity"
    visitor.flush()                                   # what the worker does at exit
    saved = json.loads((store / "weibo.json").read_text(encoding="utf-8"))
    assert {c["name"]: c["value"] for c in saved["cookies"]} == {"SUB": "NEWSUB", "SUBP": "NEWSUBP"}
    assert "重新获取访客身份" in em.text()


def test_user_cookies_with_sub_mean_logged_in(run, monkeypatch):
    sess = session(statuses())
    sess.cookies.set("SUB", "LOGIN", domain=".weibo.com", path="/")
    monkeypatch.setattr(WBE, "_user_cookies", lambda spec: True)     # the task sends the user's cookies
    run(sess)
    assert calls(sess, "statuses/mymblog"), "the user's own SUB uses the full timeline"
    assert not calls(sess, "passport.weibo.com")
    assert WBE._user_cookies(None) is True
    monkeypatch.undo()
    from cozone.core.models import TaskSpec

    assert WBE._user_cookies(TaskSpec(url="u", platform="weibo", kind="profile", out_dir="x")) is False
    assert WBE._user_cookies(TaskSpec(url="u", platform="weibo", kind="profile", out_dir="x",
                                      cookies={"file": "Z:/does/not/exist.txt"})) is False
    assert WBE._user_cookies(TaskSpec(url="u", platform="weibo", kind="profile", out_dir="x",
                                      cookies={"browser": "firefox"})) is True


# ====================================================================== incremental speed
def test_incremental_check_trusts_complete_plans_and_stops_early(run, og_tmp):
    st = statuses()
    sess = session(st)
    run(sess)                                             # first (full) run: everything queued
    plans = (folder(og_tmp) / WBE.PLAN_FILE).read_text("utf-8").splitlines()
    assert sorted(int(line.split()[0]) for line in plans) == sorted(WALL), "only image-wall posts are recorded"
    mid0 = MIDS[0]
    day0 = WBE._ymd({"mid": str(mid0)})
    assert f"{mid0} {day0}_{mid0} i1.jpg i2.jpg" in plans
    assert len(calls(sess, "statuses/show")) == len(WALL)
    materialise()

    sess = session(st)
    em, _ = run(sess, stop_on_existing=4)
    assert calls(sess, "statuses/show") == [], "complete image-wall posts need no statuses/show"
    assert "增量更新：连续 4 个作品都已下载过" in em.text()
    assert em.ok == 0 and em.skip == 7                  # MIDS[0..3]: 3 picture posts x 2 files + 1 video
    assert all(s[0] == "skip" and s[2] == "已存在" for s in em.files)
    assert run.sleeps == [], "nothing to wait for: no request was paced and none follows the decision"
    day1 = WBE._ymd({"mid": str(MIDS[1])})
    assert FakeDownloader.instances[-1].names == [f"{day1}_{MIDS[1]}_1.mp4"], "only the waterfall post"

    # a file of a recorded post went missing: that post is asked again and the file re-queued
    (folder(og_tmp) / f"{day0}_{mid0}_2.jpg").unlink()
    sess = session(st)
    em, _ = run(sess, stop_on_existing=4)
    shows = calls(sess, "statuses/show")
    assert [c[2]["params"]["id"] for c in shows] == [str(mid0)]
    dl = FakeDownloader.instances[-1]
    assert [p.name for _, p, _ in dl.files if not p.exists()] == [f"{day0}_{mid0}_2.jpg"]


def test_plans_only_count_for_the_wanted_kinds_and_captions(run, og_tmp):
    st = statuses()
    st[MIDS[0]]["pic_infos"][st[MIDS[0]]["pic_ids"][1]].update(type="livephoto", video="https://v/live.mov")
    sess = session(st)
    run(sess, videos=False)                               # images only: the live video is planned, not fetched
    materialise()
    plan = WBE._Plans(folder(og_tmp))
    day0 = WBE._ymd({"mid": str(MIDS[0])})
    assert plan.complete(str(MIDS[0]), images=True, videos=False, captions=True) is not None
    assert plan.complete(str(MIDS[0]), images=True, videos=True, captions=False) is None, "the live part is missing"
    (folder(og_tmp) / f"{day0}_{MIDS[0]}.txt").unlink()
    assert plan.complete(str(MIDS[0]), images=True, videos=False, captions=True) is None, "caption missing"
    assert plan.complete(str(MIDS[0]), images=True, videos=False, captions=False) is not None
    # now videos are wanted too: that post goes through statuses/show again
    sess = session(st)
    run(sess, stop_on_existing=3, captions=False)
    assert str(MIDS[0]) in [c[2]["params"]["id"] for c in calls(sess, "statuses/show")]


def test_full_scan_uses_plans_too(run, og_tmp, monkeypatch):
    """v0.12: a full scan (「只补新内容」 off, a retry after 暂停 / 退出, a marker's full scan) asks statuses/show only
    for what is not complete on disk; ``OG_WEIBO_REFETCH=1`` restores v0.11 (every image-wall post again)."""
    st = statuses()
    run(session(st))
    materialise()
    sess = session(st)
    em, _ = run(sess, stop_on_existing=0)
    assert calls(sess, "statuses/show") == [], "complete image-wall posts need no statuses/show in a full scan"
    assert em.ok == 0 and em.skip == 13                   # 5 picture posts x 2 files + 3 videos
    monkeypatch.setenv("OG_WEIBO_REFETCH", "1")
    sess = session(st)
    em, _ = run(sess, stop_on_existing=0)
    assert len(calls(sess, "statuses/show")) == len(WALL), "the switch asks every image-wall post again"
    assert em.ok == 0 and em.skip == 13


def test_show_calls_are_spaced_before_not_after(run, og_tmp, monkeypatch):
    monkeypatch.setattr(WBE, "SHOW_GAP", 30.0)            # a gap no machine load can eat up: exact counts
    st = statuses()
    sess = session(st)
    run(sess, stop_on_existing=0, sleep=60)
    # 5 statuses/show calls: the waits come before calls 2..5 (the patched sleep does not pass time, so each
    # wait is about the whole gap) and never after the last one
    assert len(run.sleeps) == len(WALL) - 1 and all(25 < s <= 30 for s in run.sleeps), run.sleeps


def test_plan_file_rejects_foreign_lines(og_tmp):
    f = og_tmp / "plans"
    f.mkdir()
    (f / WBE.PLAN_FILE).write_text("\n".join([
        "123 20240101_123 i1.jpg v1_live.mov",
        "456 ../../x i1.jpg",                             # stem with a path: ignored
        "789 20240101_789 i1.jpg ../../../evil.exe",      # name with a path: ignored
        "abc 20240101_abc i1.jpg",                        # not a mid
        "garbage",
    ]), "utf-8")
    p = WBE._Plans(f)
    p._load()
    assert set(p.data) == {"123"}
    (f / "20240101_123_1.jpg").write_bytes(b"x")
    assert p.complete("123", images=True, videos=False, captions=False) == [f / "20240101_123_1.jpg"]
    assert p.complete("123", images=True, videos=True, captions=False) is None
    p.add("999", "../x", ["i1.jpg"])                      # never writes a line _load would reject
    assert "999" not in (f / WBE.PLAN_FILE).read_text("utf-8")


def test_a_rate_limit_half_way_records_the_depth_and_rests_after_two_rounds(run, og_tmp, monkeypatch):
    """(reviewer) v0.12 rounds: a forced full scan refused (HTTP 418) at the same post twice, 7 hours apart, records
    how deep the listing got (the posts listed when it was cut); then the folder rests and the next update is
    incremental (no statuses/show, nothing forced)."""
    from cozone.engines import common

    clock = [1_800_000_000.0]
    monkeypatch.setattr(common, "clock", lambda: clock[0])
    st = statuses()
    run(session(st))
    materialise()
    f = folder(og_tmp)
    common.IncompleteMarker(f).set("上次扫描被风控中断（测试）")
    m5 = MIDS[5]
    sorted(f.glob(f"*_{m5}_1.*"))[0].unlink()            # its post goes through statuses/show again ...

    def refused():
        sess = session(st)
        sess.routes.insert(0, (lambda m, u, kw: "statuses/show" in u and str((kw.get("params") or {}).get("id"))
                               == str(m5), FakeResponse(418, "")))      # ... and is refused there
        return sess
    for hours in (0, 7):
        clock[0] += hours * 3600
        em, _ = run(refused())
        assert em.incomplete and "获取中断" in em.text("warn")
    m = common.IncompleteMarker(f).read()
    assert (m["depth"], m["listed"], m["stuck"]) == (5, 5, 2) and common._resting(m)
    assert "下次完整扫描" in em.text("warn")
    clock[0] += 8 * 3600
    sess = refused()
    em, _ = run(sess, stop_on_existing=2)
    assert not em.incomplete and "每 7 天完整扫描一次" in em.text() and calls(sess, "statuses/show") == []
    assert common._resting(common.IncompleteMarker(f).read())
