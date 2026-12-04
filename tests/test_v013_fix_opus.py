"""v0.13 final review, B站 图文 (bilibili-1 … bilibili-8): the fixes pinned on the fake B站 of test_bili_opus (the real
engine, the real MediaDownloader, a fresh %APPDATA% per test) - all offline.

* bilibili-1: 图文 whose detail keeps failing at the head of an UP主's first backfill (4101131, or a 专栏 whose page
  fails) are counted and given up after GIVE_UP_TRIES updates - the older ones come at once; the probe of a first
  backfill asks a listed 图文 (nothing on record), and one listed now that answered before (a deleted probe target).
* bilibili-2: the scheduler's one full scan after an interrupted attempt (``rescan``) keeps the 图文 incremental: one
  list page, no detail, the run cap (also without a folder hint); a pasted works page with 「只补新内容」 off still
  walks; the scheduler sets the flag on that attempt only and tasks.json never keeps it.
* bilibili-3: a long gap's new 图文 come over the next updates - at most ``NEW_PER_RUN`` details a run
  (``NEW_WHEN_STOPPED`` while a refusal stopped the day), all of them free.
* bilibili-4: a date range further back than one day's quota is reached over two days (the dates it learned are kept),
  and a limited run never promises 「明天」.
* bilibili-5: a new 图文 whose detail or picture failed once is retried as new at the next update - free, also when
  the day's quota is used up by other UP主.
* bilibili-6: a server error / refusal / overload answer of one 图文's detail never gives it up.
* bilibili-7: two accounts in one author folder keep their own position line.
* bilibili-8: the out-of-quota line says why, never 「明天」.

v0.13 regression check (r_bili-1 … r_bili-5):

* r_bili-1: the probe asks one that answered before ahead of a listed one not asked yet - 4 failing newest of an
  all-new first page (and a deleted newest record) no longer hold his new 图文; an outage stays 3 details and the
  probe's targets (at most three since the light check: 3–6 details).
* r_bili-4: an UP主 none of whose own 图文 answers is probed with the last detail another task got (the quota file).
* r_bili-2: newest first: the older new ones wait while he posts more than a run asks, and the log says 「以后」.
* r_bili-3: after ``NEW_DAY`` new details today (all B站 tasks) each run asks ``NEW_WHEN_STOPPED``.
* r_bili-5: limited runs: the new ones are bounded too (a refused day stops them), the line names what it looked at.

v0.13 light check (l_bili_sched-1, l_bili_sched-2):

* l_bili_sched-1: the probe's third target - a stored answer deleted since and a deleted newest record no longer cut
  the listed one not asked yet; an outage with three targets costs 3 + 3 details, a server in trouble at a target still
  ends the probe there.
* l_bili_sched-2: an infinite number in the quota file is no number (0): the 图文 of every B站 task still come.
"""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

import test_bili_opus as OP
import test_v012_e2e_sites as SITES
from cozone.core import errors as E
from cozone.core import scheduler as SM
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.router import classify
from cozone.core.task_state import RUNNING, TaskState
from cozone.engines import bili_opus, common
from cozone.engines import bilibili_engine as BLE
from test_bili_opus import DETAIL, details, feeds, folder_of, media, route, run, set_route, stem
from test_bili_visitor import MID, Bili, ImgResp
from test_bili_visitor import videos as bili_videos
from test_engine_parsers import FakeResponse, spec_for

bili, clock = OP.bili, OP.clock             # (the fixtures of test_bili_opus)
GONE = {"code": 4101131, "message": "加载错误，请稍后再试"}


def answer_for(fake: Bili, bad: dict) -> None:
    """The detail route of ``fake`` with ``bad[id]`` (a response) answering for those ids."""
    real = route(fake, DETAIL)
    set_route(fake, DETAIL, lambda m, u, kw: bad.get(str(kw["params"]["id"])) or real(m, u, kw))


def jpgs(root) -> list[str]:
    return [n for n in media(folder_of(root)) if n.endswith(".jpg")]


def warns(em, start: str = "") -> list[str]:
    return [m for lv, m in em.logs if lv == "warn" and m.startswith(start)]


# ====================================================================== bilibili-1
def test_three_failing_newest_opus_of_a_first_backfill_are_given_up_and_the_older_ones_come(bili, og_tmp, clock):
    """An UP主's first 图文 update: his 3 newest 图文 answer 4101131 every time.  Nothing is on record, so the probe
    asks a listed 图文 the run did not ask yet: it answers, the 3 count, the 7 older come in the same update; given up
    after GIVE_UP_TRIES updates (said once), then nothing more is asked."""
    posts = SITES.opus_posts("fx1", 10, pics=1)
    bad = {p["id"]: FakeResponse(200, body=GONE) for p in posts[:3]}
    rows = []
    for _ in range(4):
        fake = bili(Bili(bili_videos(1), opus=posts))
        answer_for(fake, bad)
        em = run(og_tmp, stop_on_existing=10)
        led = bili_opus.Ledger(folder_of(og_tmp))
        rows.append((details(fake), [led.entries.get(p["id"]) for p in posts[:3]], len(jpgs(og_tmp)),
                     BLE.OPUS_GIVEN_UP_DETAILS.format(n=3) in em.text("warn"), warns(em, "图文获取失败（")))
        clock.t += 86400
    ids = [p["id"] for p in posts]
    assert rows[0][0] == ids[:3] + [ids[3]] + ids[3:], "the 3, the probe (a listed one), then the 7 older"
    assert rows[0][1] == [("?", ["1"])] * 3 and rows[0][2] == 7 and rows[0][4] == []
    assert rows[1][1] == [("?", ["2"])] * 3 and rows[2][1] == [("?", ["3"])] * 3
    assert [r[3] for r in rows] == [False, False, True, False], "given up after 3 updates, said once"
    assert rows[3][0] == [], "nothing more is asked"


def test_columns_whose_page_fails_at_the_head_of_a_first_backfill_do_not_stall_it(bili, og_tmp, clock):
    """The 3 newest are 专栏-style and their page is not understood: their detail answered, so B站 gives details - the
    9 older come in the first update (2 pictures each) and the 3 are given up after GIVE_UP_TRIES updates."""
    posts = SITES.opus_posts("fx2", 12, pics=2)
    for p in posts[:3]:
        p["kind"] = "article"
    out = []
    for _ in range(4):
        fake = bili(Bili(bili_videos(1), opus=posts))
        set_route(fake, "www.bilibili.com/opus/", lambda m, u, kw: FakeResponse(200, "<html>改版后的页面</html>"))
        em = run(og_tmp, stop_on_existing=10)
        led = bili_opus.Ledger(folder_of(og_tmp))
        out.append((len(details(fake)), len(jpgs(og_tmp)), [led.entries.get(p["id"]) for p in posts[:3]],
                    warns(em, "图文获取失败（")))
        clock.t += 86400
    assert out[0][1] == 18 and out[0][2] == [("?", ["1"])] * 3 and out[0][3] == [], out[0]
    assert out[2][2] == [("?", ["3"])] * 3 and out[3][0] == 0, "given up after 3 updates, then nothing asked"


def test_a_deleted_probe_target_does_not_stall_the_backfill(bili, og_tmp, clock):
    """30 of 40 on record; the UP主 deletes his newest recorded 图文 (the probe of the old rule) and posts 3 new 专栏
    whose page fails: the 10 older ones still come in the next update, the 3 are counted."""
    old = SITES.opus_posts("fx3", 40, pics=1)
    bili(Bili(bili_videos(1), opus=old))
    run(og_tmp, stop_on_existing=10)                        # (30 of 40: the run's cap)
    new = SITES.opus_posts("fx3", 3, start=40, pics=1)
    for p in new:
        p["kind"] = "article"
    clock.t += 86400
    fake = bili(Bili(bili_videos(1), opus=new + old[1:]))   # (old[0] deleted)
    set_route(fake, "www.bilibili.com/opus/", lambda m, u, kw: FakeResponse(404, ""))
    em = run(og_tmp, stop_on_existing=10)
    assert details(fake) == [p["id"] for p in new] + [p["id"] for p in old[30:]] and warns(em) == []
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert [led.entries.get(p["id"]) for p in new] == [("?", ["1"])] * 3 and led.end
    assert len([n for n in jpgs(og_tmp) if n.endswith("_1.jpg")]) == 40


def test_the_probe_of_a_run_prefers_a_listed_opus_that_answered_before(bili, og_tmp, clock):
    """The newest 图文 on record is gone from the list (deleted): the probe asks one that is listed now and answered
    before - it answers, so the 3 new 图文 B站 never gives are counted instead of held for good."""
    old = SITES.opus_posts("fx3b", 5, pics=1)
    bili(Bili(bili_videos(1), opus=old))
    run(og_tmp, stop_on_existing=10)
    new = SITES.opus_posts("fx3b", 3, start=5, pics=1)
    clock.t += 86400
    fake = bili(Bili(bili_videos(1), opus=new + old[1:]))   # (old[0], the newest on record, deleted)
    answer_for(fake, {p["id"]: FakeResponse(200, body=GONE) for p in new + old[:1]})
    em = run(og_tmp, stop_on_existing=10)
    assert details(fake) == [p["id"] for p in new] + [old[1]["id"]] and warns(em) == []
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert [led.entries.get(p["id"]) for p in new] == [("?", ["1"])] * 3


# ====================================================================== bilibili-2
def _run_spec(root, url: str = OP.UP, hint: str = "", **opts):
    r = classify(url)
    spec = spec_for("bilibili", r.url, root, kind=r.kind.value, **opts)
    spec.folder_hint = hint
    em = OP.CutEm()
    BLE.BilibiliEngine().run(spec, em)
    return em


@pytest.mark.parametrize("hint", ["", "叨叨冯聊音乐"])
def test_the_full_scan_after_an_interrupted_attempt_keeps_the_opus_incremental(bili, og_tmp, hint):
    """2000 图文, all on record, the list's end reached: the scheduler's full scan after an interrupted attempt
    (stop_on_existing 0 + ``rescan``) asks one list page and no detail, as an update does - with or without the
    subscription's folder hint (a name the user typed)."""
    posts = SITES.opus_posts("fx4", 2000, pics=0)
    folder = folder_of(og_tmp)
    folder.mkdir(parents=True)
    (folder / bili_opus.LEDGER_FILE).write_text(
        "".join(f"{p['id']} {stem(p)}\n" for p in posts) + f"@ {posts[-1]['id']} {posts[0]['id']} end {MID}\n", "utf-8")
    fake = bili(Bili(bili_videos(1), opus=posts))
    _run_spec(og_tmp, hint=hint, stop_on_existing=0, rescan=True)
    assert feeds(fake) == [""] and details(fake) == []


def test_the_rescan_takes_the_run_cap_and_a_pasted_full_task_still_walks(bili, og_tmp, monkeypatch):
    """``rescan`` without a folder hint takes at most RUN_DEFAULT older 图文 (a subscription's run); a pasted works
    page with 「只补新内容」 off (no ``rescan``) may take the rest of the day."""
    posts = SITES.opus_posts("fx5", 45, pics=0)
    fake = bili(Bili(bili_videos(1), opus=posts))
    _run_spec(og_tmp / "a", stop_on_existing=0, rescan=True)
    assert len(details(fake)) == bili_opus.RUN_DEFAULT
    fake = bili(Bili(bili_videos(1), opus=posts))
    _run_spec(og_tmp / "b", stop_on_existing=0)
    assert len(details(fake)) == 45


@pytest.fixture
def fake_scheduler(monkeypatch, og_tmp, fresh_appdata):
    fed: list[TaskSpec] = []
    box = {"events": []}

    class _Proc:
        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(SM, "spawn_worker", lambda job=None: _Proc())
    monkeypatch.setattr(SM, "feed_spec", lambda proc, spec: fed.append(spec))
    monkeypatch.setattr(SM, "iter_events", lambda proc: iter(list(box["events"])))
    sched = SM.Scheduler(lambda: (1, {}), lambda st: None)
    sched.set_paused(True)

    def run_once(st: TaskState, events: list[dict]) -> None:
        box["events"] = events
        st.status = RUNNING
        sched._run(st)
    sched.run_once = run_once
    try:
        yield sched, fed
    finally:
        sched.shutdown()


def test_the_scheduler_flags_only_the_attempt_after_an_interruption(fake_scheduler, og_tmp):
    sched, fed = fake_scheduler
    spec = TaskSpec(url=f"https://space.bilibili.com/{MID}", platform="bilibili", kind="profile", out_dir=str(og_tmp),
                    options=TaskOptions(stop_on_existing=10))
    st = sched.add(spec)
    sched.run_once(st, [{"t": "done", "incomplete": False}])
    assert fed[-1].options.stop_on_existing == 10 and fed[-1].options.rescan is False
    st.interrupted = True
    sched.run_once(st, [{"t": "done", "incomplete": False}])
    assert fed[-1].options.stop_on_existing == 0 and fed[-1].options.rescan is True, "the scheduler's one full scan"
    assert st.spec.options.rescan is False and st.spec.options.stop_on_existing == 10, "the saved spec keeps the choice"
    st.spec.options = replace(st.spec.options, rescan=True)            # (never saved, whatever happens)
    assert "rescan" not in json.dumps(st.to_dict())
    assert TaskState.from_dict(st.to_dict()).spec.options.rescan is False
    assert TaskSpec.from_json(fed[-1].to_json()).options.rescan is True, "the worker gets it"


# ====================================================================== bilibili-3
def _gap(bili, og_tmp, tag: str, n_new: int):
    old = SITES.opus_posts(tag, 3, pics=1)
    bili(Bili(bili_videos(1), opus=old))
    run(og_tmp, stop_on_existing=10)                        # (his top on record, nothing older left)
    used = bili_opus.Quota().status()["used"]
    return old, SITES.opus_posts(tag, n_new, start=3, pics=1), used


def test_a_long_gaps_new_opus_come_over_the_next_updates(bili, og_tmp, clock):
    """30 days later he has 40 new 图文: the next update asks for NEW_PER_RUN of them (newest first), the one after
    for the other 10 - all 40 within two updates, none behind the quota, nothing asked twice."""
    old, new, used = _gap(bili, og_tmp, "fx6", 40)
    asked = []
    said = []
    for _ in range(3):
        fake = bili(Bili(bili_videos(1), opus=new + old))
        em = run(og_tmp, stop_on_existing=10)
        asked.append(details(fake))
        said.append(BLE.OPUS_NEW_LATER.format(n=30) in em.text())
    assert BLE.NEW_PER_RUN == 30 and asked[0] == [p["id"] for p in new[:30]] and said == [True, False, False]
    assert BLE.OPUS_NEW_LATER.format(n=30) == "新发的图文较多：本次先下最新的 30 篇，较早的以后接着下"
    assert asked[1] == [p["id"] for p in new[30:]] and asked[2] == []
    assert {f"{stem(p)}_1.jpg" for p in new} <= set(media(folder_of(og_tmp)))
    assert bili_opus.Quota().status()["used"] == used, "new 图文 take no quota"
    assert bili_opus.Ledger(folder_of(og_tmp)).top == new[0]["id"]


def test_while_a_refusal_stopped_the_day_new_opus_come_a_few_at_a_time(bili, og_tmp):
    old, new, used = _gap(bili, og_tmp, "fx7", 25)
    bili_opus.Quota().stop()                                # (another task's 图文 were refused today)
    asked = []
    for _ in range(3):
        fake = bili(Bili(bili_videos(1), opus=new + old))
        run(og_tmp, stop_on_existing=10)
        asked.append(details(fake))
    assert BLE.NEW_WHEN_STOPPED == 10 and [len(a) for a in asked] == [10, 10, 5]
    assert sum(asked, []) == [p["id"] for p in new], "newest first, each once"


# ====================================================================== bilibili-4
def test_a_date_range_further_back_than_the_quota_is_reached_the_next_day(bili, og_tmp, clock):
    """200 图文, the range = the 10 oldest days, a pasted task (no run cap): the first day the quota ends before the
    range (150 details) and the run says how far it got - no 「明天」; the next day it asks nothing for the 150 dates it
    learned and reaches the range."""
    posts = SITES.opus_posts("fx8", 200, pics=1)
    days = [common.day_str(p["pubdate"]) for p in posts]
    fake = bili(Bili(bili_videos(1), opus=posts))
    em = run(og_tmp, date_from=days[-1], date_to=days[-10])
    assert len(details(fake)) == 150 and jpgs(og_tmp) == []
    assert BLE.OPUS_LIMITED_CUT.format(n=150) in em.text() and "明天" not in em.text()
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert len(led.dated) == 150 and led.entries == {} and led.pending() == [], "dates only: no record"
    clock.t += 86400
    fake = bili(Bili(bili_videos(1), opus=posts))
    run(og_tmp, date_from=days[-1], date_to=days[-10])
    assert details(fake) == [p["id"] for p in posts[150:]], "the dates it knew: no request"
    assert sorted(jpgs(og_tmp)) == sorted(f"{stem(p)}_1.jpg" for p in posts[-10:])
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert set(led.entries) == {p["id"] for p in posts[-10:]} and led.cursor == ""
    lines = (folder_of(og_tmp) / bili_opus.LEDGER_FILE).read_text("utf-8").splitlines()
    assert f"{posts[0]['id']} {stem(posts[0])} ~" in lines


def test_a_dated_record_is_no_record(og_tmp):
    """``<id> <stem> ~`` (strict) only tells the date: complete / pending / tried never see it, a real record replaces
    it, and it survives a rewrite of the position."""
    folder = og_tmp / "up"
    folder.mkdir()
    (folder / bili_opus.LEDGER_FILE).write_text(
        "21 20260101_21 ~\n22 20260101_99 ~\n23 ? ~\n24 20260101_24 ~ x\n25 20260101_25 i1.jpg\n", "utf-8")
    led = bili_opus.Ledger(folder)
    assert led.dated == {"21": "20260101_21"} and set(led.entries) == {"25"}
    assert not led.complete("21") and "21" not in led.pending() and led.tried("21") == 0
    led.date("25", "20260101_25")
    assert "25" not in led.dated, "a record wins"
    led.save_position("-", "25", False)
    again = bili_opus.Ledger(folder)
    assert again.dated == {"21": "20260101_21"} and set(again.entries) == {"25"}
    again.add("21", "20260101_21", ["i1.jpg"])
    assert bili_opus.Ledger(folder).entries["21"] == ("20260101_21", ["i1.jpg"])


# ====================================================================== bilibili-5
@pytest.mark.parametrize("how", ["detail", "netdown"])
def test_a_new_opus_that_failed_once_is_retried_as_new(bili, og_tmp, monkeypatch, how):
    """The day's quota is used up by other UP主s' backfill; his new 图文 fails once (its detail answers 4101131, or its
    picture fails as the network goes down): the next update retries it as new - downloaded, no quota taken."""
    old = SITES.opus_posts("fx9" + how, 3, pics=1)
    bili(Bili(bili_videos(1), opus=old))
    run(og_tmp, stop_on_existing=10)
    monkeypatch.setenv(bili_opus.ENV_DAY, "0")              # (the day's quota: gone to the others)
    new = SITES.opus_posts("fx9" + how, 1, start=3, pics=1)
    good = new[0]["pics"][0]["url"]
    fake = bili(Bili(bili_videos(1), opus=new + old))
    if how == "detail":
        answer_for(fake, {new[0]["id"]: FakeResponse(200, body=GONE)})
        run(og_tmp, stop_on_existing=10)
        assert bili_opus.Ledger(folder_of(og_tmp)).entries[new[0]["id"]] == ("?", ["1"])
    else:
        new[0]["pics"][0]["url"] = good.replace("/new_dyn/", "/new_dyn/netdown/")
        fake = bili(Bili(bili_videos(1), opus=new + old))
        with pytest.raises(E.NetworkDownError):
            run(og_tmp, stop_on_existing=10)
        new[0]["pics"][0]["url"] = good
    top = bili_opus.Ledger(folder_of(og_tmp)).top
    assert int(old[0]["id"]) <= int(top) < int(new[0]["id"]), "not past the new one it is not done with"
    used = bili_opus.Quota().status()["used"]
    fake = bili(Bili(bili_videos(1), opus=new + old))
    em = run(og_tmp, stop_on_existing=10)
    assert details(fake) == [new[0]["id"]] and f"{stem(new[0])}_1.jpg" in media(folder_of(og_tmp))
    assert "图文：本次 1 篇（新 1 篇）" in em.text() and bili_opus.Quota().status()["used"] == used
    assert bili_opus.Ledger(folder_of(og_tmp)).top == new[0]["id"]


def test_a_new_opus_a_server_never_serves_goes_the_quotas_way_after_its_free_retry(bili, og_tmp, clock):
    """Bounded: a new 图文 whose picture fails without counting (HTTP 503) is retried as new once; failing again, the
    top moves past it and its retries take the quota (as for older ones)."""
    old = SITES.opus_posts("fx10", 2, pics=1)
    bili(Bili(bili_videos(1), opus=old))
    run(og_tmp, stop_on_existing=10)
    new = SITES.opus_posts("fx10", 1, start=2, pics=1)
    new[0]["pics"][0]["url"] = new[0]["pics"][0]["url"].replace("/new_dyn/", "/new_dyn/x503/")
    tops = []
    for _ in range(3):
        fake = bili(Bili(bili_videos(1), opus=new + old))
        real = route(fake, "hdslb.com/bfs/new_dyn/")
        set_route(fake, "hdslb.com/bfs/new_dyn/",
                  lambda m, u, kw, real=real: ImgResp(503) if "/x503/" in u else real(m, u, kw))
        used = bili_opus.Quota().status()["used"]
        run(og_tmp, stop_on_existing=10)
        tops.append((bili_opus.Ledger(folder_of(og_tmp)).top, bili_opus.Quota().status()["used"] - used))
        clock.t += 86400
    assert int(tops[0][0]) < int(new[0]["id"]) and tops[0][1] == 0, "the first failure: still new"
    assert tops[1:] == [(new[0]["id"], 0), (new[0]["id"], 1)], "its free retry failed too: the quota's way"


# ====================================================================== bilibili-6
@pytest.mark.parametrize("answer", [FakeResponse(503, ""), FakeResponse(502, ""), FakeResponse(403, ""),
                                    FakeResponse(200, body={"code": -500, "message": "服务器错误"}),
                                    FakeResponse(200, body={"code": -503, "message": "过载保护,稍后再试"})],
                         ids=["503", "502", "403", "-500", "-503"])
def test_a_server_in_trouble_for_one_opus_never_gives_it_up(bili, og_tmp, clock, answer):
    posts = SITES.opus_posts("fx11", 5, pics=1)
    odd = posts[2]["id"]
    said = []
    for _ in range(4):
        fake = bili(Bili(bili_videos(1), opus=posts))
        answer_for(fake, {odd: answer})
        em = run(og_tmp, stop_on_existing=10)
        said.append("已放弃" in em.text())
        clock.t += 86400
    assert bili_opus.Ledger(folder_of(og_tmp)).entries[odd] == ("?", ["0"]) and said == [False] * 4
    assert details(fake) == [odd], "still tried again by id"
    assert len(jpgs(og_tmp)) == 4


def test_three_server_errors_in_a_run_leave_bilibili_alone_for_the_rest_of_it(bili, og_tmp):
    posts = SITES.opus_posts("fx12", 6, pics=1)
    fake = bili(Bili(bili_videos(1), opus=posts))
    set_route(fake, DETAIL, lambda m, u, kw: FakeResponse(200, body={"code": -503, "message": "过载保护,稍后再试"}))
    em = run(og_tmp, stop_on_existing=10)
    assert len(details(fake)) == bili_opus.GIVE_UP_TRIES and len(warns(em, "图文获取失败（")) == 1
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert [led.entries.get(p["id"]) for p in posts[:3]] == [("?", ["0"])] * 3


def test_a_parser_text_is_not_said_twice():
    """(ux_docs-8 c) 「图文获取失败（图文详情没有 item）」, not 「图文详情 图文详情没有 item」; a request error
    keeps the prefix."""
    assert BLE._OpusPhase._why(bili_opus.ParseError("图文详情没有 item")) == "图文详情没有 item"
    assert BLE._OpusPhase._why(BLE.ApiError(404, "HTTP 404")) == "图文详情 HTTP 404 (404)"


# ====================================================================== bilibili-7
MID_B = "777"


def _shared(bili, monkeypatch, og_tmp):
    shared = folder_of(og_tmp)
    real = BLE.user_dir
    monkeypatch.setattr(BLE, "user_dir", lambda spec, user, account="", create=True:
                        shared if account == MID_B else real(spec, user, account=account, create=create))
    return shared


def _ids_below(posts, base: int):
    for i, p in enumerate(posts):
        old, p["id"] = p["id"], str(base - i * 1000)
        for x in p["pics"]:
            x["url"] = x["url"].replace(old, p["id"])
    return posts


def test_two_accounts_in_one_folder_keep_their_own_position(bili, og_tmp, monkeypatch):
    """B's 图文 come in B's first update into the folder A's 图文 are in (README v0.12: two accounts sharing a folder
    lose no file); A's position stays as it was."""
    shared = _shared(bili, monkeypatch, og_tmp)
    a = SITES.opus_posts("fx13a", 5, pics=1)
    b = _ids_below(SITES.opus_posts("fx13b", 5, pics=1), min(int(p["id"]) for p in a) - 10_000_000)
    bili(Bili(bili_videos(1), opus={MID: a, MID_B: b}, names={MID_B: "B主"}))
    run(og_tmp, stop_on_existing=10)
    pos_a = bili_opus.Ledger(shared, mid=MID).positions[MID]
    fake = bili(Bili(bili_videos(1), opus={MID: a, MID_B: b}, names={MID_B: "B主"}))
    run(og_tmp, url=f"https://space.bilibili.com/{MID_B}", stop_on_existing=10)
    assert sorted(details(fake)) == sorted(p["id"] for p in b)
    assert {f"{stem(p)}_1.jpg" for p in a + b} <= set(media(shared))
    led = bili_opus.Ledger(shared, mid=MID)
    assert led.positions[MID] == pos_a and led.positions[MID_B][1] == b[0]["id"]
    lines = (shared / bili_opus.LEDGER_FILE).read_text("utf-8").splitlines()
    assert sorted(ln for ln in lines if ln.startswith("@")) == sorted(
        [f"@ {a[-1]['id']} {a[0]['id']} end {MID}", f"@ {b[-1]['id']} {b[0]['id']} end {MID_B}"])


def test_an_accounts_new_opus_survives_the_other_accounts_newer_one(bili, og_tmp, monkeypatch):
    """A posts one, then B (same folder) posts a newer one, and B's update runs first: A's next update still gets
    his."""
    shared = _shared(bili, monkeypatch, og_tmp)
    a_old = SITES.opus_posts("fx14", 3, pics=1)
    bili(Bili(bili_videos(1), opus={MID: a_old, MID_B: []}, names={MID_B: "B主"}))
    run(og_tmp, stop_on_existing=10)
    a_new = _ids_below(SITES.opus_posts("fx14n", 1, pics=1), int(a_old[0]["id"]) + 5000)
    b_new = _ids_below(SITES.opus_posts("fx14b", 1, pics=1), int(a_old[0]["id"]) + 9000)
    opus = {MID: a_new + a_old, MID_B: b_new}
    bili(Bili(bili_videos(1), opus=opus, names={MID_B: "B主"}))
    run(og_tmp, url=f"https://space.bilibili.com/{MID_B}", stop_on_existing=10)
    fake = bili(Bili(bili_videos(1), opus=opus, names={MID_B: "B主"}))
    run(og_tmp, stop_on_existing=10)
    assert details(fake) == [a_new[0]["id"]] and f"{stem(a_new[0])}_1.jpg" in media(shared)


def test_a_position_line_without_a_mid_is_the_folders_own_accounts(og_tmp):
    """A line written before (no mid) is the folder's account's: his first save gives it the mid; it is nobody's when
    the folder's account record names another account; a ledger without a mid reads the folder's only line."""
    folder = og_tmp / "up"
    folder.mkdir()
    (folder / bili_opus.LEDGER_FILE).write_text("11 20260101_11 i1.jpg\n@ 11 11 end\n", "utf-8")
    mine = bili_opus.Ledger(folder, mid="5", legacy=True)
    assert (mine.cursor, mine.top, mine.end) == ("11", "11", True)
    other = bili_opus.Ledger(folder, mid="6", legacy=False)
    assert (other.cursor, other.top, other.end) == ("", "", False)
    mine.save_position("11", "12", True)
    lines = (folder / bili_opus.LEDGER_FILE).read_text("utf-8").splitlines()
    assert [ln for ln in lines if ln.startswith("@")] == ["@ 11 12 end 5"]
    assert bili_opus.Ledger(folder).top == "12"
    assert BLE._legacy_position(None, "5") and BLE._legacy_position(og_tmp / "nowhere", "5")
    (folder / ".og_account").write_text("bilibili:5\t甲\n", "utf-8")
    assert BLE._legacy_position(folder, "5") and not BLE._legacy_position(folder, "6")
    (folder / ".og_account").write_text("bilibili:5\t甲\nbilibili:6\t乙\n", "utf-8")
    assert not BLE._legacy_position(folder, "5"), "two accounts in one folder: nobody's"


# ====================================================================== bilibili-8
def test_an_up_left_without_quota_is_never_promised_tomorrow(bili, og_tmp, monkeypatch, clock):
    """The day's quota (shared, first come first served) is used up by the UP主 before him: the line says why, not
    「明天」 - the day after, the others may take it again."""
    monkeypatch.setenv(bili_opus.ENV_DAY, "5")
    posts = SITES.opus_posts("fx15", 8, pics=1)
    fake = bili(Bili(bili_videos(1), opus=posts))
    run(og_tmp / "first", stop_on_existing=10)              # (another UP主's update takes the day)
    fake = bili(Bili(bili_videos(1), opus=posts))
    em = run(og_tmp / "second", stop_on_existing=10)
    text = BLE.OPUS_DAY_USED.format(limit=5) + "：" + BLE.OPUS_NO_BUDGET.format(when="以后")
    assert details(fake) == [] and text in em.text() and "明天" not in em.text()


# ====================================================================== v0.13 regression check (r_bili-1 … r_bili-5)
NO_ITEM = {"code": 0, "message": "0", "data": {}}


def _on_disk(root, posts) -> int:
    on = set(media(folder_of(root)))
    return sum(f"{stem(p)}_1.jpg" in on for p in posts)


@pytest.mark.parametrize("answer", [FakeResponse(200, body=GONE), FakeResponse(200, body=NO_ITEM),
                                    FakeResponse(404, "")], ids=["4101131", "noitem", "404"])
def test_four_failing_newest_of_an_all_new_page_do_not_hold_his_new_opus(bili, og_tmp, clock, answer):
    """(r_bili-1) 20 new since his last update - the first list page lists no 图文 on record - and the 4 newest fail:
    the probe asks a 图文 that answered before (one on record) before a listed one not asked yet - the 16 others come
    in this update; the 4 count, are given up after GIVE_UP_TRIES updates, then nothing more is asked."""
    tag = "rb1" + str(answer.status_code) + str(bool(getattr(answer, "body", None)))
    old = SITES.opus_posts(tag, 5, pics=1)
    bili(Bili(bili_videos(1), opus=old))
    run(og_tmp, stop_on_existing=10)
    new = SITES.opus_posts(tag, 20, start=5, pics=1)
    rows = []
    for _ in range(4):
        fake = bili(Bili(bili_videos(1), opus=new + old))
        answer_for(fake, {p["id"]: answer for p in new[:4]})
        em = run(og_tmp, stop_on_existing=10)
        led = bili_opus.Ledger(folder_of(og_tmp))
        rows.append((len(details(fake)), _on_disk(og_tmp, new[4:]), [led.entries.get(p["id"]) for p in new[:4]],
                     warns(em, "图文获取失败（")))
        clock.t += 86400
    assert rows[0][1:] == (16, [("?", ["1"])] * 4, []), rows[0]
    assert rows[2][2] == [("?", ["3"])] * 4 and rows[3][0] == 0, rows


def test_the_opus_page_with_four_failing_newest_new_ones_completes(bili, og_tmp):
    """(r_bili-1) The same on a pasted 图文 page task: it completes with the 16 (it ended 「B站 的图文接口可能已变化」
    before)."""
    old = SITES.opus_posts("rb1p", 5, pics=1)
    bili(Bili(bili_videos(1), opus=old))
    run(og_tmp, stop_on_existing=10)
    new = SITES.opus_posts("rb1p", 20, start=5, pics=1)
    fake = bili(Bili(bili_videos(1), opus=new + old))
    answer_for(fake, {p["id"]: FakeResponse(200, body=GONE) for p in new[:4]})
    em = run(og_tmp, url=OP.OPUS_PAGE, stop_on_existing=10)
    assert _on_disk(og_tmp, new[4:]) == 16 and warns(em, "图文获取失败（") == []


def test_three_failing_new_ones_and_a_deleted_newest_record_do_not_hold_his_new_opus(bili, og_tmp):
    """(r_bili-1) The newest 图文 on record was deleted (its detail fails too): the probe's second target - a listed
    one not asked yet - answers; the 17 others come."""
    old = SITES.opus_posts("rb1d", 5, pics=1)
    bili(Bili(bili_videos(1), opus=old))
    run(og_tmp, stop_on_existing=10)
    new = SITES.opus_posts("rb1d", 20, start=5, pics=1)
    fake = bili(Bili(bili_videos(1), opus=new + old[1:]))
    answer_for(fake, {p["id"]: FakeResponse(200, body=GONE) for p in new[:3] + old[:1]})
    em = run(og_tmp, stop_on_existing=10)
    assert details(fake)[:5] == [p["id"] for p in new[:3]] + [old[0]["id"], new[3]["id"]]
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert _on_disk(og_tmp, new[3:]) == 17 and [led.entries.get(p["id"]) for p in new[:3]] == [("?", ["1"])] * 3
    assert warns(em, "图文获取失败（") == []


def test_a_total_outage_on_an_all_new_page_still_counts_nothing(bili, og_tmp):
    """(r_bili-1, must not change) B站 gives no detail at all: one warning, nothing counted - 3 details and the
    probe's two targets here (the stored answer is his newest record; README: 3–6 requests)."""
    old = SITES.opus_posts("rb1o", 5, pics=1)
    bili(Bili(bili_videos(1), opus=old))
    run(og_tmp, stop_on_existing=10)
    new = SITES.opus_posts("rb1o", 25, start=5, pics=1)
    fake = bili(Bili(bili_videos(1), opus=new + old))
    set_route(fake, DETAIL, lambda m, u, kw: FakeResponse(200, body={"code": -400, "message": "请求错误"}))
    em = run(og_tmp, stop_on_existing=10)
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert len(details(fake)) == 3 + 2 and len(warns(em, "图文获取失败（")) == 1
    assert [led.entries.get(p["id"]) for p in new[:3]] == [("?", ["0"])] * 3


OTHER = "888"


@pytest.mark.parametrize("case", ["head4", "only2", "outage"])
def test_the_probe_asks_a_detail_another_up_got(bili, og_tmp, clock, case):
    """(r_bili-4) An UP主 none of whose own 图文 answers - the 4 newest of his first backfill, or the only 2 he has: the
    probe asks the last 图文 another B站 task got (kept with the quota) - it answers, so his failures count: the older
    ones come, the bad ones are given up after GIVE_UP_TRIES updates, then they take neither a request nor quota.  When
    B站 gives no detail at all, that one fails too: one warning, nothing counted."""
    other = SITES.opus_posts("rb4o" + case, 2, pics=1)
    mine = SITES.opus_posts("rb4" + case, 2 if case == "only2" else 10, pics=1)
    bad = {p["id"]: FakeResponse(200, body=GONE) for p in mine[:2 if case == "only2" else 4]}
    opus, names = {MID: mine, OTHER: other}, {OTHER: "别的UP"}
    bili(Bili(bili_videos(1), opus=opus, names=names))
    run(og_tmp / "other", url=f"https://space.bilibili.com/{OTHER}", stop_on_existing=10)   # (his own folder)
    assert bili_opus.Quota().answered() in {p["id"] for p in other}
    rows = []
    for _ in range(4):
        fake = bili(Bili(bili_videos(1), opus=opus, names=names))
        if case == "outage":
            set_route(fake, DETAIL, lambda m, u, kw: FakeResponse(200, body={"code": -400, "message": "请求错误"}))
        else:
            answer_for(fake, bad)
        used = bili_opus.Quota().status()["used"]
        em = run(og_tmp, stop_on_existing=10)
        led = bili_opus.Ledger(folder_of(og_tmp))
        rows.append((len(details(fake)), bili_opus.Quota().status()["used"] - used, _on_disk(og_tmp, mine),
                     [led.entries.get(i) for i in bad], len(warns(em, "图文获取失败（"))))
        clock.t += 6 * 3600
    if case == "outage":
        assert rows[0][0] == 3 + 2 and rows[0][3] == [("?", ["0"])] * 3 + [None] and rows[0][4] == 1, rows[0]
        return
    good = len(mine) - len(bad)
    assert rows[0][2:] == (good, [("?", ["1"])] * len(bad), 0), rows[0]
    assert rows[2][3] == [("?", ["3"])] * len(bad) and rows[3][:2] == (0, 0), rows


def test_while_he_posts_more_than_a_run_asks_the_older_new_ones_wait_and_the_log_says_so(bili, og_tmp):
    """(r_bili-2) 35 new between two updates, twice: each update asks the newest 30 and says the older ones come
    later (no 「下次」 promise); once he posts 5, the next update gets those 5 and the 10 that waited - free."""
    old, new, used = _gap(bili, og_tmp, "rb2", 35)
    fake = bili(Bili(bili_videos(1), opus=new + old))
    em = run(og_tmp, stop_on_existing=10)
    assert details(fake) == [p["id"] for p in new[:30]] and BLE.OPUS_NEW_LATER.format(n=30) in em.text()
    assert "下次更新接着下" not in em.text()
    more = SITES.opus_posts("rb2", 35, start=3 + 35, pics=1)
    fake = bili(Bili(bili_videos(1), opus=more + new + old))
    run(og_tmp, stop_on_existing=10)
    assert details(fake) == [p["id"] for p in more[:30]], "newest first: the older ones of both batches wait"
    calm = SITES.opus_posts("rb2", 5, start=3 + 70, pics=1)
    fake = bili(Bili(bili_videos(1), opus=calm + more + new + old))
    em = run(og_tmp, stop_on_existing=10)
    assert sorted(details(fake)) == sorted(p["id"] for p in calm + more[30:] + new[30:])
    assert _on_disk(og_tmp, calm + more + new) == 75 and "新发的图文较多" not in em.text()
    assert bili_opus.Quota().status()["used"] == used and bili_opus.Ledger(folder_of(og_tmp)).top == calm[0]["id"]


def test_after_a_long_gap_many_ups_together_ask_fewer_new_ones_a_run(bili, og_tmp, clock, monkeypatch):
    """(r_bili-3) 6 UP主, 40 new each after a gap: once every B站 task together asked NEW_DAY new 图文 today, each run
    asks at most NEW_WHEN_STOPPED - the batch stays far below 6 x 30 (the line says why); all of them come over the
    next batches, none behind the quota; the next day a run asks NEW_PER_RUN again."""
    monkeypatch.setattr(BLE, "NEW_DAY", 50)
    mids = [str(9100 + k) for k in range(6)]
    names = {m: f"UP{k}" for k, m in enumerate(mids)}       # (the fake lists one author: one folder, a line each)
    olds = {m: SITES.opus_posts(f"rb3{m}", 3, pics=1) for m in mids}
    bili(Bili(bili_videos(1), opus=olds, names=names))
    for m in mids:
        run(og_tmp, url=f"https://space.bilibili.com/{m}", stop_on_existing=10)
    clock.t += 30 * 86400
    used = bili_opus.Quota().status()["used"]
    news = {m: SITES.opus_posts(f"rb3{m}", 40, start=3, pics=1) for m in mids}
    opus = {m: news[m] + olds[m] for m in mids}
    batches = []
    for _ in range(4):
        per, said = [], []
        for m in mids:
            fake = bili(Bili(bili_videos(1), opus=opus, names=names))
            em = run(og_tmp, url=f"https://space.bilibili.com/{m}", stop_on_existing=10)
            per.append(len(details(fake)))
            said.append(BLE.OPUS_NEW_DAY.format(day=50, n=per[-1]) in em.text())
        batches.append((per, said))
        clock.t += 3600
    assert batches[0] == ([30, 20, 10, 10, 10, 10], [False] + [True] * 5), batches[0]
    assert sum(sum(b[0]) for b in batches) == 240 and batches[3][0] == [0, 0, 10, 10, 10, 10], batches
    assert _on_disk(og_tmp, sum(news.values(), [])) == 240
    assert bili_opus.Quota().status()["used"] == used == 0, "new 图文 take no quota"
    clock.t += 86400
    late = SITES.opus_posts(f"rb3{mids[0]}", 35, start=43, pics=1)
    fake = bili(Bili(bili_videos(1), opus={**opus, mids[0]: late + opus[mids[0]]}, names=names))
    run(og_tmp, url=f"https://space.bilibili.com/{mids[0]}", stop_on_existing=10)
    assert len(details(fake)) == BLE.NEW_PER_RUN, "a new day: a run's share again"


@pytest.mark.parametrize("how", ["date", "max"])
def test_a_limited_run_on_a_refused_day_asks_a_few_new_ones(bili, og_tmp, clock, how):
    """(r_bili-5) A pasted date-range task (or 「最多 N 条」) for an UP主 with his top on record, 60 new since, on a day
    B站 refused earlier: NEW_WHEN_STOPPED new details, then the refusal stops it - and the line says so."""
    old = SITES.opus_posts("rb5" + how, 40, pics=1)
    bili(Bili(bili_videos(1), opus=old))
    run(og_tmp, stop_on_existing=10)
    new = SITES.opus_posts("rb5" + how, 60, start=40, pics=1)
    clock.t += 86400
    bili_opus.Quota().stop()
    fake = bili(Bili(bili_videos(1), opus=new + old))
    d = common.day_str(old[-1]["pubdate"])
    em = run(og_tmp, date_from=d, date_to=d) if how == "date" else run(og_tmp, max_items=50)
    assert len(details(fake)) == BLE.NEW_WHEN_STOPPED == 10
    assert f"{BLE.OPUS_DAY_STOPPED}：" + BLE.OPUS_LIMITED_LOOKED.format(n=10) in em.text()
    assert "额度用完" not in em.text()


def test_a_limited_run_names_the_opus_it_looked_at(bili, og_tmp, monkeypatch):
    """(r_bili-5) 5 details on a day's quota of 5: 「这次只看了最新的 5 篇图文」 (it said 6: one it never asked)."""
    monkeypatch.setenv(bili_opus.ENV_DAY, "5")
    posts = SITES.opus_posts("rb5n", 30, pics=1)
    d = common.day_str(posts[-1]["pubdate"])
    fake = bili(Bili(bili_videos(1), opus=posts))
    em = run(og_tmp, date_from=d, date_to=d)
    assert len(details(fake)) == 5 and BLE.OPUS_LIMITED_CUT.format(n=5) in em.text()


def test_the_quota_file_keeps_the_last_answered_detail_and_counts_the_new_ones(og_tmp, clock):
    """(r_bili-3 / r_bili-4) ``Quota``: the new 图文 of the day are counted (a fresh day starts over), the last answered
    detail is kept across days; ``status`` keeps its three keys."""
    q = bili_opus.Quota(og_tmp, limit=3)
    assert q.answered() == "" and q.new_today() == 0
    q.note("123")
    q.note("not an id")
    assert [q.count_new() for _ in range(3)] == [1, 2, 3] and q.new_today() == 3 and q.answered() == "123"
    assert q.take() and q.status() == {"day": common.day_str(OP.T0), "used": 1, "stopped": False}
    clock.t += 86400
    assert q.new_today() == 0 and q.answered() == "123" and q.status()["used"] == 0


# ====================================================================== v0.13 light check (l_bili_sched-1 / -2)
STALE = "1099999999999999000"           # (another UP主's 图文 whose detail answered once: deleted since)


def _stale_answer(bili, og_tmp, tag: str):
    """5 图文 on record, then the quota file's last answered detail is ``STALE``; 20 new since."""
    old = SITES.opus_posts(tag, 5, pics=1)
    bili(Bili(bili_videos(1), opus=old))
    run(og_tmp, stop_on_existing=10)
    bili_opus.Quota().note(STALE)
    assert bili_opus.Quota().answered() == STALE
    return old, SITES.opus_posts(tag, 20, start=5, pics=1)


@pytest.mark.parametrize("other_between", [False, True], ids=["alone", "other_between"])
def test_a_stale_stored_answer_and_a_deleted_newest_record_do_not_hold_his_new_opus(bili, og_tmp, clock,
                                                                                     other_between):
    """(l_bili_sched-1) The stored answer was deleted since, so was his newest record, and the 3 newest of 20 new fail:
    the probe asks those two, then a listed one not asked yet - it answers, so the 17 others come in this update (no
    quota, no record of the two) and the 3 count, given up after GIVE_UP_TRIES updates - with or without another
    UP主's update in between (it stalled every update until another B站 task got a detail)."""
    old, new = _stale_answer(bili, og_tmp, "lb1" + str(other_between))
    other = SITES.opus_posts("lb1o" + str(other_between), 2, pics=1)
    bad = {i: FakeResponse(200, body=GONE) for i in [p["id"] for p in new[:3]] + [old[0]["id"], STALE]}
    kept = bili_opus.Ledger(folder_of(og_tmp)).entries[old[0]["id"]]
    rows = []
    for k in range(4):
        fake = bili(Bili(bili_videos(1), opus=new + old[1:]))  # (old[0], his newest record, deleted)
        answer_for(fake, bad)
        used = bili_opus.Quota().status()["used"]
        em = run(og_tmp, stop_on_existing=10)
        led = bili_opus.Ledger(folder_of(og_tmp))
        rows.append((details(fake), _on_disk(og_tmp, new[3:]), [led.entries.get(p["id"]) for p in new[:3]],
                     warns(em, "图文获取失败（"), bili_opus.Quota().status()["used"] - used,
                     (led.entries.get(STALE), led.entries.get(old[0]["id"]))))
        if other_between:
            bili(Bili(bili_videos(1), opus=other))
            run(og_tmp / f"other{k}", stop_on_existing=10)          # (another UP主's update: a detail answers)
        clock.t += 6 * 3600
    ids = [p["id"] for p in new]
    assert rows[0][0] == ids[:3] + [STALE, old[0]["id"], ids[3]] + ids[3:], "the 3, the probe's 3 targets, the 17"
    assert rows[0][1:] == (17, [("?", ["1"])] * 3, [], 0, (None, kept)), rows[0][1:]
    assert rows[2][2] == [("?", ["3"])] * 3 and rows[3][0] == [], "given up after 3 updates, then nothing asked"


def test_a_total_outage_with_three_probe_targets_costs_six_details(bili, og_tmp):
    """(l_bili_sched-1, the bound) B站 gives no detail at all while the stored answer, his newest record and a listed
    one not asked yet are three different 图文: 3 details and the probe's three targets (README: 3–6 requests), one
    warning, nothing counted, no quota."""
    old, new = _stale_answer(bili, og_tmp, "lb1x")
    fake = bili(Bili(bili_videos(1), opus=new + old))
    set_route(fake, DETAIL, lambda m, u, kw: FakeResponse(200, body={"code": -400, "message": "请求错误"}))
    used = bili_opus.Quota().status()["used"]
    em = run(og_tmp, stop_on_existing=10)
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert details(fake) == [p["id"] for p in new[:3]] + [STALE, old[0]["id"], new[3]["id"]]
    assert len(warns(em, "图文获取失败（")) == 1 and bili_opus.Quota().status()["used"] == used
    assert [led.entries.get(p["id"]) for p in new[:4]] == [("?", ["0"])] * 3 + [None]


@pytest.mark.parametrize("at", [0, 1], ids=["first_target", "second_target"])
def test_a_server_in_trouble_at_a_probe_target_ends_the_probe(bili, og_tmp, at):
    """(l_bili_sched-1, must not change) The probe's target answers 过载保护 (the first, or the second after a plain
    failure of the first): no further target is asked - one warning, nothing counted."""
    old, new = _stale_answer(bili, og_tmp, f"lb1s{at}")
    fake = bili(Bili(bili_videos(1), opus=new + old[1:]))
    busy = FakeResponse(200, body={"code": -503, "message": "过载保护,稍后再试"})
    targets = [STALE, old[0]["id"]]
    bad = {p["id"]: FakeResponse(200, body=GONE) for p in new[:3]}
    bad.update({targets[0]: busy if at == 0 else FakeResponse(200, body=GONE), targets[1]: busy})
    answer_for(fake, bad)
    em = run(og_tmp, stop_on_existing=10)
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert details(fake) == [p["id"] for p in new[:3]] + targets[:at + 1]
    assert len(warns(em, "图文获取失败（")) == 1 and [led.entries.get(p["id"]) for p in new[:3]] == [("?", ["0"])] * 3


def test_an_infinite_number_in_the_quota_file_is_no_number(bili, og_tmp, clock):
    """(l_bili_sched-2) A hand-edited bili_opus_quota.json for today holding ``"new": Infinity`` and ``"used": 1e999``
    (they raised OverflowError: every B站 task skipped its 图文 until the day changed): read as 0, as text or NaN are -
    his 3 new 图文 come, no warning, and the file is written back with whole numbers."""
    old = SITES.opus_posts("lb2", 3, pics=1)
    bili(Bili(bili_videos(1), opus=old))
    run(og_tmp, stop_on_existing=10)
    q = bili_opus.Quota()
    today = common.day_str(clock.t)
    q.path.write_text('{"day": "%s", "used": 1e999, "stopped": false, "new": Infinity}' % today, "utf-8")
    assert q.status() == {"day": today, "used": 0, "stopped": False} and q.new_today() == 0
    new = SITES.opus_posts("lb2", 3, start=3, pics=1)
    fake = bili(Bili(bili_videos(1), opus=new + old))
    em = run(og_tmp, stop_on_existing=10)
    assert details(fake) == [p["id"] for p in new] and _on_disk(og_tmp, new) == 3 and warns(em) == []
    st = json.loads(q.path.read_text("utf-8"))
    assert (st["day"], st["used"], st["new"]) == (today, 0, 3)
    assert [bili_opus._int(v) for v in ("1e999", float("inf"), -float("inf"), 10 ** 400, "7", 7.9)] == [0] * 4 + [7, 7]
