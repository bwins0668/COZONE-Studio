"""v0.13 G2: an Instagram / Threads profile cut by a rate limit (429) records how deep it got (``common.ListDepth``, the
v0.12 rounds) and cools the platform down at once (``listing_interrupted`` -> ``Emitter.rate_cut``) -- the real
engines' ``_profile`` against fake clients, the real markers, an update every 8 hours.

* Instagram (the scout's ig_wall): a 400-post account whose anonymous grid is refused from about post 156 (± a page or
  two from run to run), 「只补新内容」 3, one new post per update, 11 updates.  v0.12.0 (the cut without a depth):
  every update after the first a forced full scan, 1704 timeline items.  Now: two counted rounds without progress, then
  the listing rests - from the 5th update on each update looks at 3 posts, about 774 items in all -, a forced full scan
  every 7 days only, and every cut sends ``rate_limited`` with ``cut``.
* Threads: the same through its GraphQL paging (25 threads a page, the 429 on page 7 ± 1).
* What the depth is (both engines): posts outside the date range count as listed, so do the photos the Instagram
  Reels tab skips and the Threads reposts; a post on top whose files failed before is an old one; a 429 hidden in
  another error's text gets the depth too, a network error none.
* The four kinds of cut the v0.12 scout checked (real ``common``): depth-less cuts stay forced, a cut with a depth
  rests after two rounds, a cut-short run forces the next one, an incremental run keeps a ``gaveup`` marker.
"""
from __future__ import annotations

import io
import json

import pytest

from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base, common
from cozone.engines import instagram_engine as ie
from cozone.engines import th_api
from cozone.engines import threads_engine as te
from cozone.engines.ig_api import RateLimited

T0 = 1_800_000_000
HOURS = 3600
N_POSTS = 400
IG_WALL = 156                                         # the grid is refused from about this position on
JITTER = (0, -12, 12, -24, 0, 12, -12, 0, 24, -12)    # the cut moves by a page or two from run to run


@pytest.fixture(autouse=True)
def _real_writes(monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)
    base.set_ignore_deleted(False)
    yield
    base.set_ignore_deleted(False)


@pytest.fixture
def clock(monkeypatch):
    now = {"t": float(T0)}
    monkeypatch.setattr(common, "clock", lambda: now["t"])
    return now


def _events(stream: io.StringIO) -> list[dict]:
    return [parse_line(x) for x in stream.getvalue().splitlines()]


def _cuts(evs: list[dict]) -> list[dict]:
    return [e for e in evs if e.get("t") == "rate_limited"]


def _text(evs: list[dict]) -> str:
    return "\n".join(e.get("msg", "") for e in evs if e.get("t") == "log")


class _Dl:
    """MediaDownloader stand-in: every queued file is there at once (one ok / skip event, as the pool reports)."""

    def __init__(self, em):
        self.em = em
        self.added = 0

    def add(self, url, path, headers=None, size=None) -> bool:
        self.added += 1
        self.em.add_total(1)
        existed = base.file_exists(path)
        if not existed:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
        self.em.file("skip" if existed else "ok", str(path), "已存在" if existed else "")
        return existed

    def submit(self, *a, **k):
        raise AssertionError("no DASH in these tests")

    def wait(self):
        pass


class _FailingTop(_Dl):
    """The top post's (P0000) file fails on every run."""

    def add(self, url, path, headers=None, size=None):
        if "P0000" in path.name:
            self.em.add_total(1)
            self.em.file("fail", str(path), "HTTP 500（测试）")
            return False
        return super().add(url, path, headers, size)


def _spec(platform: str, out, stop: int = 3, **kw) -> TaskSpec:
    url = {"instagram": "https://www.instagram.com/author/", "threads": "https://www.threads.com/@author"}[platform]
    return TaskSpec(url=url, platform=platform, kind="profile", out_dir=str(out),
                    options=TaskOptions(stop_on_existing=stop, sleep=0, captions=False, **kw))


# ====================================================================== Instagram
class _IgClient:
    def __init__(self, wall: int, new_on_top: int, error=None):
        self.wall, self.new_on_top, self.error = wall, new_on_top, error
        self.asked = 0

    def user_info(self, username):
        return {"username": username, "id": "1", "is_private": False}

    def timeline(self, uid, url):
        codes = [f"N{k:03d}" for k in range(self.new_on_top)] + [f"P{k:04d}" for k in range(N_POSTS)]
        for k, code in enumerate(codes):
            if k >= self.wall:
                raise self.error if self.error is not None else RateLimited("HTTP 429")
            self.asked += 1
            yield {"code": code, "taken_at": T0 - HOURS * k, "media_type": 1,
                   "image_versions2": {"candidates": [{"url": f"https://ig.invalid/{code}.jpg", "width": 9,
                                                       "height": 9}]}}


def _ig_run(out, wall: int, new_on_top: int, stop: int = 3, error=None, tab: str = "", client=_IgClient,
            **kw) -> dict:
    """One update of @author: the real ``InstagramEngine._profile`` and ``_queue_post``, then the worker's
    ``settle_listings``.  -> what it asked for, whether its marker forced a full scan, its events, the marker after."""
    spec = _spec("instagram", out, stop, **kw)
    folder = out / "instagram" / "author"
    forced = common.IncompleteMarker(folder).forces_full_scan(False)
    stream = io.StringIO()
    em = Emitter(stream)
    eng = ie.InstagramEngine()
    eng.spec, eng.em = spec, em
    eng.client = client(wall, new_on_top, error)
    eng.dl = _Dl(em)
    eng._profile("author", tab)
    common.settle_listings(em)
    evs = _events(stream)
    return {"asked": eng.client.asked, "forced": forced, "events": evs, "text": _text(evs),
            "marker": common.IncompleteMarker(folder).read(), "ok": em.ok}


def _ig_updates(out, clock, n: int = 11) -> list[dict]:
    """The first whole-account download, then an update every 8 hours, one new post on top each time."""
    rows = []
    for i in range(n):
        clock["t"] = T0 + i * 8 * HOURS
        rows.append(_ig_run(out, IG_WALL + JITTER[i % len(JITTER)], i))
    return rows


def test_instagram_wall_rests_after_two_rounds_and_cools_each_cut(og_tmp, clock):
    rows = _ig_updates(og_tmp, clock)
    forced = [r["forced"] for r in rows]
    asked = [r["asked"] for r in rows]
    # rounds: run 0 records the depth, runs 1-4 are full scans (one of them got deeper and started over), from
    # the 5th update on the listing rests - 3 posts a look (「只补新内容」 3), the cut never reached
    assert forced[1:5] == [True] * 4 and not any(forced[5:]), forced
    assert asked[5:] == [3] * 6, asked
    assert 700 <= sum(asked) <= 850, asked
    for r in rows[:5]:
        assert [(c["wait"], c["msg"], c["cut"]) for c in _cuts(r["events"])] == [(120.0, "@author被限流截断", True)]
        assert "获取中断" in r["text"]
    for r in rows[5:]:
        assert _cuts(r["events"]) == [] and "每 7 天完整扫描一次" in r["text"]
    st = rows[-1]["marker"]
    assert st["kind"] == common.INTERRUPTED and st["stuck"] >= common.STUCK_ROUNDS and st["recheck"]
    assert common._resting(st, clock["t"])
    # a week later the periodic full scan is due: forced again, cut at the same place, resting again
    clock["t"] = st["recheck"] + 60
    r = _ig_run(og_tmp, IG_WALL, 11)
    assert r["forced"] and "本次是定期的完整扫描" in r["text"] and len(_cuts(r["events"])) == 1
    assert common._resting(r["marker"], clock["t"]) and r["marker"]["recheck"] > st["recheck"]


def test_instagram_wall_without_a_depth_is_the_v012_behaviour(og_tmp, clock, monkeypatch):
    """The same 11 updates with the depth dropped (what v0.12.0 reported): every update after the first is a forced
    full scan, 1704 timeline items - the numbers the scout measured on 69745f2."""
    real = ie.listing_interrupted

    def no_depth(em, folder, err, n_posts, what="列表", depth=None, *, seen_posts=0):
        # Deliberately discard both new observations: this is the v0.12 no-depth counterfactual.
        return real(em, folder, err, n_posts, what)
    monkeypatch.setattr(ie, "listing_interrupted", no_depth)
    rows = _ig_updates(og_tmp, clock)
    assert [r["forced"] for r in rows] == [False] + [True] * 10
    assert sum(r["asked"] for r in rows) == 1704
    assert all(r["marker"]["stuck"] == 0 and not r["marker"]["recheck"] for r in rows)


def test_instagram_depth_counts_skipped_posts_and_only_rate_limits(og_tmp, clock):
    """(The first download of a profile is all new posts on top: no depth yet - its second full scan counts.)"""
    def two_runs(out, **second):
        first = _ig_run(out, 50, 0, stop=0)
        assert first["marker"]["depth"] is None and len(_cuts(first["events"])) == 1
        clock["t"] += 8 * HOURS
        return _ig_run(out, 50, 0, stop=0, **second)

    # posts outside the date range are listed too: the depth is the place the grid got to, not the 20 kept
    dto = common.day_str(T0 - HOURS * 30)
    kept = sum(common.day_str(T0 - HOURS * k) <= dto for k in range(50))
    r = two_runs(og_tmp / "a", date_to=dto)
    st = r["marker"]
    assert 0 < kept < 50 and r["ok"] == 0 and (st["depth"], st["listed"]) == (50, 50)
    # a 429 in another error's text: a depth and a cooled platform; a network error: neither (forced next time)
    r = two_runs(og_tmp / "b", error=RuntimeError("HTTP Error 429: Too Many Requests"))
    assert (r["marker"]["depth"], r["marker"]["stuck"]) == (50, 1) and len(_cuts(r["events"])) == 1
    r = two_runs(og_tmp / "c", error=OSError("Connection reset by peer"))
    st = r["marker"]
    assert st["kind"] == common.INTERRUPTED and st["depth"] is None and _cuts(r["events"]) == []
    assert common.IncompleteMarker(og_tmp / "c" / "instagram" / "author").forces_full_scan(False)
    # a cut before any post: the RateLimitedError goes to the scheduler (which cools the platform), no marker
    with pytest.raises(common.RateLimitedError):
        _ig_run(og_tmp / "d", 0, 0)
    assert not (og_tmp / "d" / "instagram" / "author" / common.INCOMPLETE_FILE).exists()


def test_instagram_failed_posts_on_top_are_old_ones(og_tmp, clock):
    """A post whose files failed in the run before is no new post on top (``failed_before``): the depth stays the
    full place of the cut, so the listing still rests."""
    folder = og_tmp / "instagram" / "author"
    for i in range(4):
        clock["t"] = T0 + i * 8 * HOURS
        spec = _spec("instagram", og_tmp)
        em = Emitter(io.StringIO())
        eng = ie.InstagramEngine()
        eng.spec, eng.em, eng.client, eng.dl = spec, em, _IgClient(60, 0), _FailingTop(em)
        eng._profile("author", "")
        common.settle_listings(em)
    st = common.IncompleteMarker(folder).read()
    assert (st["depth"], st["listed"]) == (60, 60) and common._resting(st, clock["t"])
    assert any("P0000" in n for n in st["failed"])


class _Reels(_IgClient):
    """The grid as the Reels tab lists it: every other post is a reel (a video), the others are photos."""

    def timeline(self, uid, url):
        for k, node in enumerate(super().timeline(uid, url)):
            if k % 2 == 0:
                node = dict(node, media_type=2, product_type="clips",
                            video_versions=[{"url": f"https://ig.invalid/{node['code']}.mp4", "width": 9,
                                             "height": 16}])
            yield node


def test_instagram_reels_tab_counts_the_photos_it_skips(og_tmp, clock):
    """The Reels tab skips the photos of the grid, but they are part of the listing: the depth is the place of the
    cut, not the number of reels."""
    first = _ig_run(og_tmp, 50, 0, stop=0, tab="reels", client=_Reels)
    assert first["ok"] == 25 and len(_cuts(first["events"])) == 1
    clock["t"] += 8 * HOURS
    st = _ig_run(og_tmp, 50, 0, stop=0, tab="reels", client=_Reels)["marker"]
    assert (st["depth"], st["listed"]) == (50, 50), st


# ====================================================================== Threads
TH_PAGE = 25
TH_WALL_PAGE = 6                                      # the 429 comes for this page (± 1 from run to run)
TH_JITTER = (0, -1, 1, 0, -1, 0, 1, 0, 0, -1)
PRELOADER = ('<html><script>{"actorID":"0","queryName":"' + th_api.Q_PROFILE_DIRECT + '","queryID":"1",'
             '"variables":{"userID":"42"}}</script></html>')


class _ThClient:
    """Threads' anonymous GraphQL paging: the profile page (preloader only), then 25 threads a page; from page
    ``wall`` on the answer is a 429."""

    def __init__(self, wall: int, new_on_top: int):
        self.wall, self.new_on_top = wall, new_on_top
        self.asked = 0
        self.codes = [f"N{k:03d}" for k in range(new_on_top)] + [f"P{k:04d}" for k in range(N_POSTS)]

    def get_page(self, url):
        return PRELOADER, url

    def graphql(self, doc, variables, friendly):
        page = int(variables.get("after") or 0)
        if page >= self.wall:
            raise th_api.ApiError("HTTP 429 请求过于频繁", 429)
        chunk = self.codes[page * TH_PAGE:(page + 1) * TH_PAGE]
        self.asked += len(chunk)
        edges = [{"node": {"thread_items": [{"post": self._post(c)}]}} for c in chunk]
        more = (page + 1) * TH_PAGE < len(self.codes)
        return {"data": {"mediaData": {"edges": edges,
                                       "page_info": {"has_next_page": more, "end_cursor": str(page + 1)}}}}

    def _post(self, code: str) -> dict:
        k = self.codes.index(code)
        return {"code": code, "pk": str(10_000 + k), "taken_at": T0 - HOURS * k, "media_type": 1,
                "user": {"pk": "42", "username": "author"},
                "image_versions2": {"candidates": [{"url": f"https://th.invalid/{code}.jpg", "width": 9, "height": 9}]},
                "text_post_app_info": {"share_info": {}}}

    def discover_doc(self, *a, **k):
        return None


def _th_run(out, wall: int, new_on_top: int, stop: int = 3, client=None, dl=_Dl, **kw) -> dict:
    spec = _spec("threads", out, stop, **kw)
    folder = out / "threads" / "author"
    forced = common.IncompleteMarker(folder).forces_full_scan(False)
    stream = io.StringIO()
    em = Emitter(stream)
    eng = te.ThreadsEngine()
    eng.spec, eng.em, eng.logged, eng.posts = spec, em, False, 0
    eng.client = client if client is not None else _ThClient(wall, new_on_top)
    eng.dl = dl(em)
    eng._profile("author")
    common.settle_listings(em)
    evs = _events(stream)
    return {"asked": eng.client.asked, "forced": forced, "events": evs, "text": _text(evs),
            "marker": common.IncompleteMarker(folder).read(), "posts": eng.posts}


def test_threads_wall_rests_after_two_rounds_and_cools_each_cut(og_tmp, clock, monkeypatch):
    monkeypatch.setattr(te.time, "sleep", lambda s: None)

    def updates(out, t0):
        rows = []
        for i in range(11):
            clock["t"] = t0 + i * 8 * HOURS
            rows.append(_th_run(out, TH_WALL_PAGE + TH_JITTER[i % len(TH_JITTER)], i))
        return rows

    rows = updates(og_tmp, T0)
    forced = [r["forced"] for r in rows]
    assert forced[1:5] == [True] * 4 and not any(forced[5:]), forced
    for r in rows[:5]:
        assert [(c["msg"], c["cut"]) for c in _cuts(r["events"])] == [("@author被限流截断", True)]
    for r in rows[5:]:
        assert _cuts(r["events"]) == [] and r["asked"] == TH_PAGE    # one page: the incremental stop, not the wall
    st = rows[-1]["marker"]
    assert st["kind"] == common.INTERRUPTED and common._resting(st, clock["t"])
    total = sum(r["asked"] for r in rows)
    # the same updates without a depth (v0.12.0): every one after the first scans to the wall
    monkeypatch.setattr(te, "listing_interrupted",
                        lambda em, folder, err, n, what="列表", depth=None: common.listing_interrupted(em, folder,
                                                                                                    err, n, what))
    old = updates(og_tmp / "old", T0 + 200 * 8 * HOURS)
    assert [r["forced"] for r in old] == [False] + [True] * 10
    assert total * 1.5 < sum(r["asked"] for r in old)


def test_threads_reposts_and_dated_posts_count_as_listed(og_tmp, clock, monkeypatch):
    monkeypatch.setattr(te.time, "sleep", lambda s: None)

    class _WithReposts(_ThClient):
        def _post(self, code):
            p = super()._post(code)
            if code.endswith(("1", "7")):
                p["text_post_app_info"]["share_info"] = {"reposted_post": {"code": "X" + code}}
            return p

    def two_runs(out, client, **opts) -> dict:
        for _ in range(2):                      # (the first download: all new posts on top, no depth yet)
            clock["t"] += 8 * HOURS
            r = _th_run(out, 2, 0, stop=0, client=client(2, 0), **opts)
        return r

    r = two_runs(og_tmp / "reposts", _WithReposts)
    st = r["marker"]
    # 10 of the 50 threads are reposts (skipped, no files): listed all the same
    assert r["posts"] == 40 and (st["depth"], st["listed"]) == (50, 50), st
    # posts outside the date range are listed too: the depth is the place the listing got to, not the posts kept
    dto = common.day_str(T0 - HOURS * 30)
    kept = sum(common.day_str(T0 - HOURS * k) <= dto for k in range(50))
    r = two_runs(og_tmp / "dated", _ThClient, date_to=dto)
    st = r["marker"]
    assert 0 < kept < 50 and r["posts"] == kept and (st["depth"], st["listed"]) == (50, 50), st


class _ThRefused(_ThClient):
    """From page ``wall`` on, the paging request fails with ``error`` (an OSError, as requests' own errors are)."""

    def __init__(self, wall: int, new_on_top: int, error: Exception):
        super().__init__(wall, new_on_top)
        self.error = error

    def graphql(self, doc, variables, friendly):
        if int(variables.get("after") or 0) >= self.wall:
            raise self.error
        return super().graphql(doc, variables, friendly)


def test_threads_depth_only_for_rate_limits(og_tmp, clock, monkeypatch):
    """An OSError whose text says 429 cuts the listing at a depth and cools Threads down; a network error does
    neither (the next update is a forced full scan)."""
    monkeypatch.setattr(te.time, "sleep", lambda s: None)

    def two_runs(out, error) -> dict:
        for _ in range(2):
            clock["t"] += 8 * HOURS
            r = _th_run(out, 2, 0, stop=0, client=_ThRefused(2, 0, error))
        return r

    r = two_runs(og_tmp / "a", OSError("429 Client Error: Too Many Requests for url: https://www.threads.com/api"))
    assert (r["marker"]["depth"], r["marker"]["stuck"]) == (50, 1) and len(_cuts(r["events"])) == 1
    r = two_runs(og_tmp / "b", OSError("Connection reset by peer"))
    st = r["marker"]
    assert st["kind"] == common.INTERRUPTED and st["depth"] is None and _cuts(r["events"]) == []
    assert common.IncompleteMarker(og_tmp / "b" / "threads" / "author").forces_full_scan(False)


def test_threads_failed_posts_on_top_are_old_ones(og_tmp, clock, monkeypatch):
    """As for Instagram: a post on top whose file failed in the run before is an old one, so the listing still
    rests at the full place of the cut."""
    monkeypatch.setattr(te.time, "sleep", lambda s: None)
    for i in range(4):
        clock["t"] = T0 + i * 8 * HOURS
        r = _th_run(og_tmp, 2, 0, dl=_FailingTop)
    st = r["marker"]
    assert (st["depth"], st["listed"]) == (50, 50) and common._resting(st, clock["t"])
    assert any("P0000" in n for n in st["failed"])


# ====================================================================== the four kinds of cut (real common)
def _plain_run(folder, stop: int, now: float, clock, *, complete=True, reason="", depth=None, failed=()) -> dict:
    """markers_v012: one run of ``folder``'s listing the way the engines report it (no engine)."""
    clock["t"] = now
    em = Emitter(io.StringIO())
    spec = TaskSpec(url="https://weibo.com/u/1", platform="weibo", kind="profile",
                    out_dir=str(folder.parent.parent), options=TaskOptions(stop_on_existing=stop))
    plan = common.plan_scan(spec, em, folder)
    em.ok = 1
    for name in failed:
        em.add_total(1)
        em.file("fail", str(folder / name), "HTTP 500（测试）")
    common.finish_listing(em, folder, complete=complete, reason=reason, depth=depth)
    common.settle_listings(em)
    st = common.IncompleteMarker(folder).read()
    return {"forced": plan.forced, "kind": st.get("kind"), "stuck": st.get("stuck"), "recheck": bool(st.get("recheck"))}


@pytest.mark.parametrize("kind", ["rate_cut_without_depth", "browser_crash", "with_depth"])
def test_cuts_with_and_without_a_depth(og_tmp, clock, kind):
    folder = og_tmp / "weibo" / "someone"
    folder.mkdir(parents=True)
    kw = {"rate_cut_without_depth": {"reason": "rate_limited: Instagram 限流（HTTP 429）"},
          "browser_crash": {"reason": "内置浏览器意外退出（可能内存不足），已下载的保留，下次运行补齐"},
          "with_depth": {"reason": "rate_limited: B站风控", "depth": 120}}[kind]
    rows = [_plain_run(folder, 3, T0 + i * 8 * HOURS, clock, complete=False, **kw) for i in range(5)]
    assert all(r["kind"] == common.INTERRUPTED for r in rows)
    if kind == "with_depth":
        assert [r["forced"] for r in rows] == [False, True, True, False, False]
        assert [r["stuck"] for r in rows] == [0, 1, 2, 2, 2] and rows[-1]["recheck"]
    else:
        assert [r["forced"] for r in rows] == [False, True, True, True, True]
        assert all(r["stuck"] == 0 and not r["recheck"] for r in rows)


def test_cut_short_runs_force_the_next_scan_every_time(og_tmp, clock):
    folder = og_tmp / "weibo" / "someone"
    folder.mkdir(parents=True)
    forced = []
    for i in range(4):
        clock["t"] = T0 + i * 8 * HOURS
        em = Emitter(io.StringIO())
        spec = TaskSpec(url="https://weibo.com/u/1", platform="weibo", kind="profile", out_dir=str(og_tmp),
                        options=TaskOptions(stop_on_existing=3))
        forced.append(common.plan_scan(spec, em, folder).forced)
        common.mark_cut_short(folder)
        assert common.IncompleteMarker(folder).read()["stuck"] == 0
    assert forced == [False, True, True, True]


def test_an_incremental_run_keeps_a_gaveup_marker(og_tmp, clock):
    folder = og_tmp / "weibo" / "someone"
    folder.mkdir(parents=True)
    common.IncompleteMarker(folder).set("1 个文件下载失败", common.GAVEUP, 2, ["20200101_1_1.mp4"])
    r = _plain_run(folder, 3, T0, clock)
    assert not r["forced"] and r["kind"] == common.GAVEUP
    assert common.IncompleteMarker(folder).read()["failed"] == ["20200101_1_1.mp4"]


def test_rate_cut_event_shape_through_the_real_emitter(og_tmp, clock):
    """What the scheduler reads (``_rate_limit_wait``): one ``rate_limited`` event with the wait and the cut flag."""
    r = _ig_run(og_tmp, 5, 0, stop=0)
    cut = _cuts(r["events"])
    assert len(cut) == 1 and json.loads(json.dumps(cut[0])) == {"t": "rate_limited", "wait": 120.0,
                                                                "msg": "@author被限流截断", "cut": True}
