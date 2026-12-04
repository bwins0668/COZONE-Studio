"""v0.13 integration of the B站 图文 phase (O1-O5): robustness of the phase and of the backfill - all offline, on the
fake B站 of test_bili_visitor / test_bili_opus (the real engine, the real MediaDownloader).

* O1 an UP主 without 图文 whose list answers ``items: null`` (or leaves it out): no 图文, no warning, the same requests
  as for ``[]``; an answer that is no feed stays the one warning
* O2 a picture that never downloads: tried by id for ``GIVE_UP_TRIES`` updates, then given up (said once, no request
  or quota any more, the backfill moves on, a pasted link still downloads it); a task that stops (network down, full
  disk, killed: 取消 / 暂停 / the watchdog / exit) counts no try; a file over the size cap is done while the cap stays
  and fetched by a run without it, as for videos
* O3 a detail B站 does not give (an error code, HTTP 404, an answer the parsers do not know, a 专栏 page that fails, a
  图文 deleted since the list was read) is that 图文's failure once the run shows B站 gives details (a detail answered,
  or the probe: the newest 图文 on record asked again); every detail failing - the probe too - is B站's trouble: one
  warning, nothing counted, nothing given up (also new 图文 posted meanwhile)
* O4 the batch after the upgrade: every UP主's first 图文 run records the top of his newest page whatever the quota
  allows, so his new 图文 are free from his next update on
* O5 two tasks of one UP主 writing his .og_opus.txt at once lose nothing (the ledger lock); a single link's
  risk-control page stops the day's backfill; a 图文 without any media on disk never becomes a library post
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

import test_bili_opus as OP
import test_v012_e2e_sites as SITES
from cozone.core import errors as E
from cozone.core.library import Library
from cozone.engines import bili_opus
from cozone.engines import bilibili_engine as BLE
from test_bili_opus import DETAIL, FEED, details, feeds, folder_of, media, route, run, set_route, stem
from test_bili_visitor import Bili, ImgResp
from test_bili_visitor import videos as bili_videos
from test_engine_parsers import FakeResponse

bili, clock = OP.bili, OP.clock             # (the fixtures of test_bili_opus)
MB = 1024 * 1024


def lines_of(folder: Path) -> list[str]:
    return (Path(folder) / bili_opus.LEDGER_FILE).read_text("utf-8").splitlines()


def warns(em, start: str = "") -> list[str]:
    return [m for lv, m in em.logs if lv == "warn" and m.startswith(start)]


def answer_for(fake: Bili, bad: dict) -> None:
    """The detail route of ``fake`` with ``bad[id]`` (a response, or a callable) answering for those ids."""
    real = route(fake, DETAIL)

    def answer(m, u, kw):
        r = bad.get(str(kw["params"]["id"]))
        if r is None:
            return real(m, u, kw)
        return r(m, u, kw) if callable(r) else r
    set_route(fake, DETAIL, answer)


def ok_body(data) -> FakeResponse:
    return FakeResponse(200, body={"code": 0, "data": data})


# ====================================================================== O1: an empty 图文 list as null
@pytest.mark.parametrize("data", [{"items": None, "has_more": False, "offset": ""}, {"items": None},
                                  {"has_more": False, "offset": ""}, {"items": [], "has_more": False}])
def test_an_empty_list_may_be_null_or_left_out(data):
    page = bili_opus.parse_feed(data)
    assert (page.ids, page.has_more, page.offset) == ([], False, "")


@pytest.mark.parametrize("bad", [None, [], "x", {}, {"items": "x"}, {"items": {"opus_id": "1"}}, {"code": 0}])
def test_answers_that_are_no_feed_stay_parse_errors(bad):
    with pytest.raises(bili_opus.ParseError):
        bili_opus.parse_feed(bad)


def test_an_up_without_opus_answering_null_costs_what_an_empty_list_costs(bili, og_tmp):
    """A video-only UP主 (the most common B站 subscription) whose 图文 list says ``items: null`` - or leaves it out -
    gets no warning, records nothing, and every update asks exactly what an empty list ``[]`` costs: one list page."""
    answers = {"list": {"items": [], "has_more": False, "offset": ""},
               "null": {"items": None, "has_more": False, "offset": ""},
               "absent": {"has_more": False, "offset": ""}}
    second = {}
    for name, data in answers.items():
        root = og_tmp / name
        for _ in range(2):
            fake = bili(Bili(bili_videos(2)))
            set_route(fake, FEED, lambda m, u, kw, d=data: ok_body(d))
            em = run(root, stop_on_existing=10)
            assert warns(em) == [], (name, em.text("warn"))
            assert feeds(fake) == [""] and details(fake) == [], name
        second[name] = [c[1].split("?", 1)[0] for c in fake.s.calls]
        assert not (folder_of(root) / bili_opus.LEDGER_FILE).exists(), "nothing recorded: the top is looked at again"
        assert len(media(folder_of(root))) == 2, "the videos"
    assert second["null"] == second["absent"] == second["list"]
    fake = bili(Bili(bili_videos(2)))
    set_route(fake, FEED, lambda m, u, kw: FakeResponse(200, body={"code": 0, "data": None}))
    em = run(og_tmp / "nofeed", stop_on_existing=10)
    assert [w for w in warns(em, "图文获取失败（")] == [BLE.OPUS_SKIP_WARN.format(why="图文列表没有 items")], \
        "an answer without any field of the feed is still B站 changing it: one warning"


# ====================================================================== O2: pictures that never download
def test_a_picture_that_never_downloads_is_given_up_and_the_backfill_moves_on(bili, og_tmp, clock, monkeypatch):
    """Two 图文 with a picture that is gone for good (404) and a day's quota of 2: they are tried by id on three
    updates (the whole quota each day), then given up - said once -, and from then on the quota goes to the backfill;
    pasting the link still downloads the picture."""
    monkeypatch.setenv(bili_opus.ENV_DAY, "2")
    posts = SITES.opus_posts("g1", 6, pics=2)
    for p in posts[:2]:
        p["pics"][1]["url"] = p["pics"][1]["url"].replace("/new_dyn/", "/new_dyn/gone/")
    ids = [p["id"] for p in posts]
    asked, said, used = [], [], []
    for _day in range(6):
        fake = bili(Bili(bili_videos(1), opus=posts))
        em = run(og_tmp, stop_on_existing=10)
        asked.append(details(fake))
        said.append(BLE.OPUS_GIVEN_UP_FILES.format(n=2) in em.text("warn"))
        used.append(bili_opus.Quota().status()["used"])
        assert em.incomplete == [] and em.cuts == []
        clock.t += 86400
    assert asked == [ids[:2], ids[:2], ids[:2], ids[2:4], ids[4:], []]
    assert said == [False, False, True, False, False, False], "said once, by the update that gave them up"
    assert used == [2, 2, 2, 2, 2, 0]
    text = "有 2 篇图文的图片多次下载失败，已放弃（直接粘贴图文链接可以重新下载）"
    assert BLE.OPUS_GIVEN_UP_FILES.format(n=2) == text
    folder = folder_of(og_tmp)
    assert f"{ids[0]} {stem(posts[0])} i1.jpg i2.jpg #3" in lines_of(folder)
    led = bili_opus.Ledger(folder)
    assert led.end and led.pending(captions=True) == [] and led.complete(ids[0], captions=True)
    posts[0]["pics"][1]["url"] = posts[0]["pics"][1]["url"].replace("/gone/", "/")
    bili(Bili([], opus=posts))
    run(og_tmp, url=f"https://www.bilibili.com/opus/{ids[0]}")
    assert f"{stem(posts[0])}_2.jpg" in media(folder), "a pasted link still downloads it"


def test_a_picture_that_comes_later_makes_its_opus_complete(bili, og_tmp):
    """The try count never outweighs the files: a 图文 whose missing picture answers again on its second try is
    complete, and one whose picture appears on disk is complete without any request."""
    posts = SITES.opus_posts("g1b", 2, pics=2)
    good = posts[0]["pics"][1]["url"]
    posts[0]["pics"][1]["url"] = good.replace("/new_dyn/", "/new_dyn/gone/")
    posts[1]["pics"][1]["url"] = posts[1]["pics"][1]["url"].replace("/new_dyn/", "/new_dyn/gone/")
    bili(Bili(bili_videos(1), opus=posts))
    run(og_tmp, stop_on_existing=10)
    folder = folder_of(og_tmp)
    assert sum(ln.endswith("#1") for ln in lines_of(folder)) == 2
    (folder / f"{stem(posts[1])}_2.jpg").write_bytes(b"\xff\xd8 copied in by hand")
    posts[0]["pics"][1]["url"] = good
    fake = bili(Bili(bili_videos(1), opus=posts))
    run(og_tmp, stop_on_existing=10)
    assert details(fake) == [posts[0]["id"]], "the one on disk now asks nothing"
    led = bili_opus.Ledger(folder)
    assert led.pending(captions=True) == [] and f"{stem(posts[0])}_2.jpg" in media(folder)


class _Killed(BaseException):
    """The worker ends right here (取消 / 暂停 / the watchdog / the exit kill it): nothing after this runs."""


@pytest.mark.parametrize("how", ["net", "disk", "killed"])
def test_a_task_that_stops_counts_no_try(bili, og_tmp, monkeypatch, how):
    """Not the picture's fault: a network that is down, a full disk (保留空间) or a worker that is killed during the
    downloads of the 图文 phase count no try - the 图文 stay as they were laid out, tried again by id."""
    posts = SITES.opus_posts("g2" + how, 2, pics=1)
    posts[0]["pics"][0]["url"] = posts[0]["pics"][0]["url"].replace(
        "/new_dyn/", "/new_dyn/netdown/" if how == "net" else "/new_dyn/gone/")
    bili(Bili(bili_videos(1), opus=posts))
    opts = {"stop_on_existing": 10}
    if how == "disk":
        opts["min_free_mb"] = 10 ** 9                   # (no drive keeps that much free: 保留空间 refuses the file)
    real = BLE._OpusPhase.wait
    if how == "killed":
        def wait(self):
            real(self)
            raise _Killed()
        monkeypatch.setattr(BLE._OpusPhase, "wait", wait)
    exc = {"net": E.NetworkDownError, "disk": E.DiskFullError, "killed": _Killed}[how]
    with pytest.raises(exc):
        run(og_tmp, **opts)
    lines = lines_of(folder_of(og_tmp))
    assert posts[0]["id"] in " ".join(lines) and not any("#" in ln for ln in lines), lines
    if how == "killed":                 # (the control: the same 404 in a run that ends counts one try)
        monkeypatch.setattr(BLE._OpusPhase, "wait", real)
        bili(Bili(bili_videos(1), opus=posts))
        run(og_tmp, stop_on_existing=10)
        assert any(ln.startswith(posts[0]["id"] + " ") and ln.endswith("#1") for ln in lines_of(folder_of(og_tmp)))


class _BigResp(ImgResp):
    """The picture host says the file is 5 MB (its body is never read: the size cap stops the download first)."""

    def __init__(self):
        super().__init__(200, b"x")
        self.headers = {"Content-Length": str(5 * MB)}


def test_a_file_over_the_size_cap_is_done_while_the_cap_stays(bili, og_tmp):
    """单个文件大小上限 1 MB: a picture B站 says is 2 MB is skipped at once, a live part whose host says 5 MB on the
    first answer (size unknown before) is skipped too - both recorded as over the cap: no try is counted and the
    next updates ask nothing for it while the cap stays (a video's part the cap skipped is not given up either).
    A bigger cap or none: the 图文 is tried again and the files come."""
    posts = SITES.opus_posts("g3", 2, pics=2, live=1)
    big = posts[0]
    state = {"huge": True}

    def make() -> Bili:
        fake = bili(Bili(bili_videos(1), opus=posts))
        real = route(fake, DETAIL)

        def detail(m, u, kw):
            body = real(m, u, kw).json()
            if str(kw["params"]["id"]) == big["id"]:
                body["data"]["item"]["modules"]["module_dynamic"]["major"]["opus"]["pics"][0]["size"] = 2048.0
            return FakeResponse(200, body=body)
        set_route(fake, DETAIL, detail)
        media_route = route(fake, "bilivideo.com/live/")
        set_route(fake, "bilivideo.com/live/",
                  lambda m, u, kw: _BigResp() if state["huge"] and big["id"] in u else media_route(m, u, kw))
        return fake
    make()
    em = run(og_tmp, stop_on_existing=10, max_file_mb=1)
    folder, s = folder_of(og_tmp), stem(big)
    skipped = sorted(Path(p).name for st, p, m in em.files if st == "skip" and m == "超过大小上限 1 MB")
    assert skipped == [f"{s}_1.jpg", f"{s}_2_live.mp4"], em.files
    assert f"{big['id']} {s} i1.jpg>1 i2.jpg v2_live.mp4>1" in lines_of(folder), lines_of(folder)
    assert BLE.OPUS_GIVEN_UP_FILES.format(n=1) not in em.text("warn")
    for _ in range(2):
        fake = make()
        run(og_tmp, stop_on_existing=10, max_file_mb=1)
        assert details(fake) == [], "done while the cap stays: no request, no quota"
    state["huge"] = False
    fake = make()
    run(og_tmp, stop_on_existing=10, max_file_mb=10)     # (a bigger cap: the 2 MB picture fits now)
    assert details(fake) == [big["id"]]
    assert {f"{s}_1.jpg", f"{s}_2_live.mp4"} <= set(media(folder))
    led = bili_opus.Ledger(folder)
    assert led.complete(big["id"], captions=True) and led.entries[big["id"]][1] == ["i1.jpg", "i2.jpg", "v2_live.mp4"]


def test_the_ledger_accepts_the_new_shapes_and_every_old_one(og_tmp):
    folder = og_tmp / "up"
    folder.mkdir()
    (folder / bili_opus.LEDGER_FILE).write_text(
        "11 20260101_11 i1.jpg v1_live.mp4\n12 20260101_12\n13 20260101_13 login\n14 20260101_14 members\n"
        "15 ? 2\n16 20260101_16 i1.jpg>50 i2.png #2\n17 20260101_17 i1.jpg #2 i2.jpg\n18 20260101_18 i1.jpg>x\n"
        "19 ? ²\n20 20260101_20 #1\n21 ? 0\n@ 16 11 more\n", "utf-8")
    led = bili_opus.Ledger(folder)
    assert set(led.entries) == {"11", "12", "13", "14", "15", "16", "20", "21"}, "strict: a token in its place only"
    assert led.entries["16"] == ("20260101_16", ["i1.jpg>50", "i2.png", "#2"])
    (folder / "20260101_16_2.png").write_bytes(b"x")
    assert not led.complete("16") and led.complete("16", cap=50) and led.complete("16", cap=10)
    assert not led.complete("16", cap=60), "a bigger cap fetches the file"
    assert led.complete("16", images=False) and not led.complete("21") and led.pending() == ["21", "16", "15", "11"]
    assert led.tried("16", cap=0) == 3 and led.complete("16"), "given up after GIVE_UP_TRIES updates in a row"
    led.add("16", "20260101_16", ["i1.jpg", "i2.png"])
    assert led.entries["16"] == ("20260101_16", ["i1.jpg", "i2.png", "#3"]), "a new lay-out keeps the count"
    led.hold("15")
    led.hold("22")
    assert led.entries["15"] == ("?", ["2"]) and led.entries["22"] == ("?", ["0"]) and led.failed("22") == 1
    assert led.answered() == "20" and led.answered(skip={"20", "16"}) == "14"
    again = bili_opus.Ledger(folder)
    assert again.entries == led.entries and (again.cursor, again.top) == ("16", "11")


# ====================================================================== O3: one bad 图文 never stalls an UP主
def test_one_opus_bilibili_answers_oddly_for_does_not_stall_the_up(bili, og_tmp):
    """After a detail of the run answered, an answer the parsers do not know for one 图文 is that 图文's failure: the
    phase goes on (no warning); retried by id, given up after GIVE_UP_TRIES updates (said once)."""
    posts = SITES.opus_posts("h1", 5, pics=1)
    odd = posts[2]["id"]
    asked = []
    for k in range(4):
        fake = bili(Bili(bili_videos(1), opus=posts))
        answer_for(fake, {odd: ok_body({"card": {}})})
        em = run(og_tmp, stop_on_existing=10)
        asked.append(details(fake))
        assert warns(em, "图文获取失败（") == [], em.text("warn")
        assert (BLE.OPUS_GIVEN_UP_DETAILS.format(n=1) in em.text("warn")) == (k == 2)
    ids = [p["id"] for p in posts]
    assert asked[0] == ids, "the phase went on after the odd one"
    assert asked[1] == asked[2] == [odd, ids[0]], "retried by id; the newest on record shows B站 answers"
    assert asked[3] == [] and bili_opus.Ledger(folder_of(og_tmp)).entries[odd] == ("?", ["3"])
    assert len([n for n in media(folder_of(og_tmp)) if n.endswith("_1.jpg")]) == 4
    assert BLE.OPUS_GIVEN_UP_DETAILS.format(n=1) == "有 1 篇图文多次获取失败，已放弃（直接粘贴图文链接可以重新下载）"


@pytest.mark.parametrize("page", ["404", "no state"])
def test_a_column_whose_page_fails_is_that_opus_trouble_only(bili, og_tmp, page):
    posts = SITES.opus_posts("h2", 4, pics=2)
    posts[1]["kind"] = "article"
    fake = bili(Bili(bili_videos(1), opus=posts))
    answer = FakeResponse(404, "") if page == "404" else FakeResponse(200, "<html>改版后的页面</html>")
    set_route(fake, "www.bilibili.com/opus/", lambda m, u, kw: answer)
    em = run(og_tmp, stop_on_existing=10)
    assert warns(em) == [] and details(fake) == [p["id"] for p in posts]
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert led.entries[posts[1]["id"]] == ("?", ["1"]) and len(led.entries) == 4
    assert len([n for n in media(folder_of(og_tmp)) if n.endswith(".jpg")]) == 6


@pytest.mark.parametrize("how", ["code", "http404"])
def test_an_opus_deleted_since_the_list_was_read_fails_on_its_own(bili, og_tmp, how):
    """The newest 图文 is deleted between the list and its detail (B站 answers 4101131 with HTTP 200 - what the fakes
    and G1's notes say; HTTP 404 covered as well): even as the run's first detail it is that 图文's failure once the
    next one answers - never a stop of the phase."""
    posts = SITES.opus_posts("h3" + how, 4, pics=1)
    gone = posts[0]["id"]
    resp = (FakeResponse(200, body={"code": 4101131, "message": "加载错误，请稍后再试"}) if how == "code"
            else FakeResponse(404, ""))
    fake = bili(Bili(bili_videos(1), opus=posts))
    answer_for(fake, {gone: resp})
    em = run(og_tmp, stop_on_existing=10)
    assert warns(em) == [] and details(fake) == [p["id"] for p in posts]
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert led.entries[gone] == ("?", ["1"]) and led.end
    assert len([n for n in media(folder_of(og_tmp)) if n.endswith("_1.jpg")]) == 3


def test_three_bad_opus_at_the_head_do_not_stall_the_backfill(bili, og_tmp, clock):
    """Three new 图文 B站 never gives (the run's first details, every run) ahead of older ones still to fill in: the
    probe (the newest 图文 on record) answers, so they are counted and the backfill goes on in the same run; after
    GIVE_UP_TRIES updates they cost nothing more."""
    old = SITES.opus_posts("h4", 40, pics=1)
    bili(Bili(bili_videos(1), opus=old))
    run(og_tmp, stop_on_existing=10)                     # (30 of 40: the run's cap)
    new = SITES.opus_posts("h4", 3, start=40, pics=1)
    bad = {p["id"]: FakeResponse(200, body={"code": 4101131, "message": "加载错误，请稍后再试"}) for p in new}
    asked = []
    for k in range(4):
        clock.t += 86400
        fake = bili(Bili(bili_videos(1), opus=new + old))
        answer_for(fake, bad)
        em = run(og_tmp, stop_on_existing=10)
        asked.append(details(fake))
        assert warns(em, "图文获取失败（") == []
        assert (BLE.OPUS_GIVEN_UP_DETAILS.format(n=3) in em.text("warn")) == (k == 2)
    head = [p["id"] for p in new]
    assert asked[0] == head + [old[0]["id"]] + [p["id"] for p in old[30:]], "the backfill went on at once"
    assert asked[1] == asked[2] == head + [old[0]["id"]] and asked[3] == []
    assert len([n for n in media(folder_of(og_tmp)) if n.endswith("_1.jpg")]) == 40


@pytest.mark.parametrize("how", ["code", "http404", "parse"])
def test_new_opus_while_bilibili_gives_no_detail_are_never_given_up(bili, og_tmp, clock, how):
    """Every detail fails for days (an error code for all, the endpoint answering HTTP 404 - B站 changed it -, or an
    answer the parsers do not know): the probe fails too, so it is B站's trouble - one warning a run, at most
    GIVE_UP_TRIES + 1 requests, nothing counted; the new 图文 of those days are held (tried again by id, no quota),
    never given up, and all of them come once B站 answers again."""
    old = SITES.opus_posts("h5" + how, 2, pics=1)
    bili(Bili(bili_videos(1), opus=old))
    run(og_tmp, stop_on_existing=10)                     # (two on record: the probe's 图文)
    new = SITES.opus_posts("h5" + how, 4, start=2, pics=1)
    outage = {"code": lambda m, u, kw: FakeResponse(200, body={"code": -400, "message": "请求错误"}),
              "http404": lambda m, u, kw: FakeResponse(404, ""),
              "parse": lambda m, u, kw: ok_body({"cards": []})}[how]
    for _day in range(4):
        clock.t += 86400
        fake = bili(Bili(bili_videos(1), opus=new + old))
        set_route(fake, DETAIL, outage)
        em = run(og_tmp, stop_on_existing=10)
        assert len(warns(em, "图文获取失败（")) == 1 and BLE.OPUS_GIVEN_UP_DETAILS.format(n=1)[3:] not in em.text()
        assert details(fake) == [p["id"] for p in new[:3]] + [old[0]["id"]], "three, then the probe"
        assert bili_opus.Quota().status()["used"] == 0, "new ones and the probe take no quota"
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert [led.entries.get(p["id"]) for p in new] == [("?", ["0"])] * 3 + [None]
    clock.t += 86400
    fake = bili(Bili(bili_videos(1), opus=new + old))
    em = run(og_tmp, stop_on_existing=10)
    assert sorted(details(fake)) == sorted(p["id"] for p in new) and warns(em) == []
    assert {f"{stem(p)}_1.jpg" for p in new} <= set(media(folder_of(og_tmp)))


# ====================================================================== O4: the upgrade batch
def test_every_up_has_his_top_after_his_first_update_whatever_the_quota(bili, og_tmp, clock, monkeypatch):
    """Twelve UP主 with older 图文 and a day's quota of 30: after the first batch every one of them has his newest
    图文 on record (one list request each, no quota), so the 图文 each one posts that day come at once - the quota is
    used up - while the older ones come day by day."""
    monkeypatch.setenv(bili_opus.ENV_DAY, "30")
    ups = [(str(4000 + k), f"UP{k}") for k in range(12)]
    posts = {mid: SITES.opus_posts(f"u{mid}", 25, pics=1) for mid, _ in ups}
    names = dict(ups)

    def batch(extra: dict | None = None) -> list[Bili]:
        fakes = []
        for mid, name in ups:
            mine = (extra or {}).get(mid, []) + posts[mid]
            fake = bili(Bili(bili_videos(1), opus={mid: mine}, names={mid: name}))
            run(og_tmp, url=f"https://space.bilibili.com/{mid}", stop_on_existing=10)
            fakes.append(fake)
        return fakes
    _rename_ups(monkeypatch, names)
    fakes = batch()
    assert sum(len(details(f)) for f in fakes) == 30 and [len(feeds(f)) for f in fakes] == [2] + [1] * 11
    leds = {mid: bili_opus.Ledger(og_tmp / "bilibili" / name) for mid, name in ups}
    assert {mid: led.top for mid, led in leds.items()} == {mid: posts[mid][0]["id"] for mid, _ in ups}
    new = {mid: SITES.opus_posts(f"u{mid}", 1, start=25, pics=1) for mid, _ in ups}
    fakes = batch(new)
    assert [details(f) for f in fakes] == [[new[mid][0]["id"]] for mid, _ in ups], "free from the next update on"
    assert bili_opus.Quota().status()["used"] == 30


def test_a_limited_subscription_without_quota_gets_its_new_opus_too(bili, og_tmp, monkeypatch):
    """A subscription of 「最多 3 条」 whose first update got no quota: its newest 图文 is on record all the same (the
    backfill position stays), so the 图文 it posts next comes at once."""
    monkeypatch.setenv(bili_opus.ENV_DAY, "0")
    posts = SITES.opus_posts("u2", 6, pics=1)
    fake = bili(Bili(bili_videos(1), opus=posts))
    run(og_tmp, max_items=3, stop_on_existing=10)
    assert feeds(fake) == [""] and details(fake) == []
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert (led.cursor, led.top, led.end, led.entries) == ("", posts[0]["id"], False, {})
    new = SITES.opus_posts("u2", 1, start=6, pics=1)
    fake = bili(Bili(bili_videos(1), opus=new + posts))
    em = run(og_tmp, max_items=3, stop_on_existing=10)
    assert details(fake) == [new[0]["id"]] and "图文：本次 1 篇（新 1 篇）" in em.text()


def _rename_ups(monkeypatch, names: dict) -> None:
    """The fake's card answers the recorded UP主 for every mid: each mid gets its own name (its own folder)."""
    from test_engine_parsers import load

    real = BLE.BiliApi.card

    def card(self, mid):
        if str(mid) in names:
            return dict(load("bilibili", "card"), mid=str(mid), name=names[str(mid)])
        return real(self, mid)
    monkeypatch.setattr(BLE.BiliApi, "card", card)


# ====================================================================== O5
_WRITER = """
import sys, time
sys.path.insert(0, {root!r})
from cozone.engines import bili_opus
led = bili_opus.Ledger({folder!r})
while time.time() < {start}:
    time.sleep(0.002)
for k in range({n}):
    oid = str({base} + k)
    led.add(oid, "20260101_" + oid, ["i1.jpg"])
    if k % 4 == 1:
        led.save_position(oid, str({base} + {n}), False)
print("ok")
"""


def test_two_tasks_of_one_up_never_lose_each_others_lines(og_tmp, child_env):
    """O5(a): the scheduler never runs two works-page tasks of one UP主 (works page, 图文 page and 动态 page share the
    route key bilibili:profile:<mid>: scheduler.find_active), but his pasted 图文 links (bilibili:single:<id>) run
    beside his works page and write the same .og_opus.txt.  Six processes append and rewrite it at once: under the
    ledger lock every line of every one of them is there."""
    folder = og_tmp / "up"
    folder.mkdir()
    start, n = time.time() + 2.0, 40
    env = child_env(og_tmp / "appdata")
    procs = [subprocess.Popen([sys.executable, "-X", "utf8", "-c", _WRITER.format(
        root=str(SITES.ROOT), folder=str(folder), start=start, n=n, base=1_000_000 + i * 1000)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for i in range(6)]
    for p in procs:
        out, err = p.communicate(timeout=120)
        assert p.returncode == 0 and out.decode().strip() == "ok", err.decode("utf-8", "replace")
    led = bili_opus.Ledger(folder)
    missing = {str(1_000_000 + i * 1000 + k) for i in range(6) for k in range(n)} - set(led.entries)
    assert not missing and len(led.entries) == 6 * n, sorted(missing)[:5]
    assert sum(ln.startswith("@") for ln in lines_of(folder)) <= 1
    assert not [p for p in folder.iterdir() if p.suffix == ".tmp"]
    assert (og_tmp / "appdata" / "COZONE" / bili_opus.LEDGER_LOCK).exists(), "the lock is in the app folder"
    assert sorted(p.name for p in folder.iterdir()) == [bili_opus.LEDGER_FILE], "nothing else in the UP主's folder"


def test_a_risk_control_page_of_a_single_link_stops_the_days_backfill(bili, og_tmp):
    """O5(b): a single 专栏-style 图文 link whose page answers B站's risk-control page (window._riskdata_) ends rate
    limited and stops the older 图文 for the rest of the day, as a refused detail does."""
    art = SITES.opus_posts("r1", 1, pics=2)[0]
    art["kind"] = "article"
    fake = bili(Bili([], opus=[art]))
    set_route(fake, "www.bilibili.com/opus/", lambda m, u, kw: FakeResponse(
        200, '<html><script>window._riskdata_={"v_voucher":"x"}</script></html>'))
    assert not bili_opus.Quota().status()["stopped"]
    with pytest.raises(E.RateLimitedError) as ei:
        run(og_tmp, url=f"https://www.bilibili.com/opus/{art['id']}")
    assert "_riskdata_" in str(ei.value) and bili_opus.Quota().status()["stopped"]


def test_an_opus_without_media_on_disk_never_becomes_a_library_post(bili, og_tmp):
    """O5(c): a text-only 图文 is in the ledger only, and one whose every picture failed leaves its caption alone: the
    library (a full scan, a caption handed to it) makes no post of either - the viewer never gets one without media."""
    posts = SITES.opus_posts("l1", 3, pics=2)
    posts[0]["pics"] = []
    for x in posts[1]["pics"]:
        x["url"] = x["url"].replace("/new_dyn/", "/new_dyn/gone/")
    bili(Bili(bili_videos(1), opus=posts))
    root = og_tmp / "dl"
    run(root, stop_on_existing=10)
    folder = folder_of(root)
    names = media(folder)
    assert f"{stem(posts[1])}.txt" in names and not [n for n in names if n.startswith(stem(posts[0]))]
    lib = Library(og_tmp / "lib.db")
    try:
        lib.scan(root)
        works = {lib.row(i)["work_id"] for i in lib.item_ids()}
        assert posts[2]["id"] in works and not works & {posts[0]["id"], posts[1]["id"]}, works
        assert lib.add_file(folder / f"{stem(posts[1])}.txt", root=root) is None
        assert {lib.row(i)["work_id"] for i in lib.item_ids()} == works
        assert all(lib.files_of(i) for i in lib.item_ids()), "every post has media"
    finally:
        lib.close()
    assert json.loads((bili_opus.Quota().path).read_text("utf-8"))["used"] == 3
