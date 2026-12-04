"""v0.13 review of the B站 图文 integration (O2 / O4 / O5), offline on the fake B站 of test_bili_visitor /
test_bili_opus (the real engine, the real MediaDownloader).

* a picture host in trouble - a dropped or timed-out connection, a refusal (403 / 412 / 429), a server error (503) -
  never gives an 图文 up, however many updates it lasts (only "not there", HTTP 404, counts); the 图文 come once the
  host answers; a completed 图文 starts its count over
* the given-up 图文 are named with their links (what the warning says to paste)
* a page of the list without any 图文 (null or empty ``items``) is never taken for the list's end
* the gaps the mutation check found: a video-only UP主 after the day's quota is used up hears nothing of 图文; an
  append while another task rewrites the ledger is kept (the lock, deterministically); a dry run judges nothing
"""
from __future__ import annotations

import threading

import pytest
import requests

import test_bili_opus as OP
import test_v012_e2e_sites as SITES
from cozone.engines import base, bili_opus
from cozone.engines import bilibili_engine as BLE
from test_bili_opus import FEED, details, feeds, folder_of, media, route, run, set_route, stem
from test_bili_visitor import Bili, ImgResp
from test_bili_visitor import videos as bili_videos
from test_engine_parsers import FakeResponse

bili, clock = OP.bili, OP.clock             # (the fixtures of test_bili_opus)
PICS = "hdslb.com/bfs/new_dyn/"


def lines_of(folder) -> list[str]:
    return (folder / bili_opus.LEDGER_FILE).read_text("utf-8").splitlines()


def picture_host(fake: Bili, answer) -> None:
    """The picture host of ``fake`` answers ``answer(url)`` (a response, or raises); None: the real answer."""
    real = route(fake, PICS)

    def media_route(m, u, kw):
        r = answer(u)
        return real(m, u, kw) if r is None else r
    set_route(fake, PICS, media_route)


def _raise(cls, text: str):
    def answer(u):
        raise cls(text)                     # (a fresh one each time)
    return answer


TROUBLE = {
    "reset": _raise(requests.exceptions.ConnectionError,
                    "('Connection aborted.', ConnectionResetError(10054, '远程主机强迫关闭了一个现有的连接。', None, "
                    "10054, None))"),
    "timeout": _raise(requests.exceptions.ReadTimeout,
                      "HTTPSConnectionPool(host='i0.hdslb.com', port=443): Read timed out. (read timeout=5)"),
    "403": lambda u: ImgResp(403),
    "412": lambda u: ImgResp(412),
    "429": lambda u: ImgResp(429),
    "503": lambda u: ImgResp(503),
    "404": lambda u: ImgResp(404),      # (the control: "not there" is the picture's own trouble)
}


# ====================================================================== O2: whose fault a failed picture is
@pytest.mark.parametrize("how", list(TROUBLE))
def test_a_picture_host_in_trouble_never_gives_an_opus_up(bili, og_tmp, clock, how):
    """Every picture fails for four updates: a dropped / timed-out connection, a refusal or a server error is the
    network's or the host's - nothing is counted, nothing given up, and every 图文 comes once the host answers.  Only
    HTTP 404 (the picture is not there) counts: given up on the third update, said once, with the links."""
    posts = SITES.opus_posts("rv1" + how, 3, pics=1)
    ids = [p["id"] for p in posts]
    asked, warned = [], []
    for _ in range(4):
        fake = bili(Bili(bili_videos(1), opus=posts))
        picture_host(fake, TROUBLE[how])
        em = run(og_tmp, stop_on_existing=10)
        asked.append(details(fake))
        warned.append(BLE.OPUS_GIVEN_UP_FILES.format(n=3) in em.text("warn"))
        assert em.incomplete == [] and em.cuts == []
        if how != "404":
            assert BLE.OPUS_NOT_COUNTED.format(n=3) in em.text(), em.text()
        clock.t += 86400
    lines = lines_of(folder_of(og_tmp))
    if how == "404":
        assert asked == [ids, ids, ids, []] and warned == [False, False, True, False]
        assert all(f"{p['id']} {stem(p)} i1.jpg #3" in lines for p in posts)
        return
    assert asked == [ids] * 4 and warned == [False] * 4, "retried by id every update, never given up"
    assert not [ln for ln in lines if "#" in ln], lines
    fake = bili(Bili(bili_videos(1), opus=posts))             # (the host answers again)
    run(og_tmp, stop_on_existing=10)
    assert details(fake) == ids and {f"{stem(p)}_1.jpg" for p in posts} <= set(media(folder_of(og_tmp)))
    assert bili_opus.Ledger(folder_of(og_tmp)).pending(captions=True) == []


def test_only_the_pictures_own_failure_counts():
    gone = [f"HTTPError: {c} Client Error: Not Found for url: https://i0.hdslb.com/bfs/new_dyn/404.jpg" for c in
            (400, 404, 410)]
    not_own = ["HTTPError: 403 Client Error: Forbidden for url: https://i0.hdslb.com/bfs/new_dyn/x.jpg",
               "HTTPError: 412 Client Error: Precondition Failed", "HTTPError: 429 Client Error: Too Many Requests",
               "HTTPError: 408 Client Error: Request Timeout", "HTTPError: 503 Server Error: Service Unavailable",
               "ConnectionError: ('Connection aborted.', RemoteDisconnected('Remote end closed connection'))",
               "ReadTimeout: HTTPSConnectionPool(host='i0.hdslb.com', port=443): Read timed out. (404)",
               "OSError: 下载不完整 100/404", "SSLError: EOF occurred in violation of protocol", "", None]
    assert all(BLE._picture_gone(m) for m in gone) and not any(BLE._picture_gone(m) for m in not_own)


def test_a_completed_opus_starts_its_count_over(og_tmp):
    """「n updates in a row」: an 图文 whose files are all there drops its count; one whose failure was not its own
    keeps it as it was."""
    folder = og_tmp / "up"
    folder.mkdir()
    (folder / bili_opus.LEDGER_FILE).write_text("31 20260101_31 i1.jpg i2.jpg #2\n", "utf-8")
    for k in (1, 2):
        (folder / f"20260101_31_{k}.jpg").write_bytes(b"x")
    led = bili_opus.Ledger(folder)
    assert led.tried("31") == 0 and led.entries["31"] == ("20260101_31", ["i1.jpg", "i2.jpg"])
    (folder / "20260101_31_2.jpg").unlink()
    assert led.tried("31") == 1 and led.tried("31", count=False) == 1 and led.tried("31") == 2
    assert lines_of(folder)[-1] == "31 20260101_31 i1.jpg i2.jpg #2"
    assert bili_opus.Ledger(folder).entries == led.entries


def test_the_given_up_opus_are_named_with_their_links(bili, og_tmp, clock):
    """The give-up warnings say to paste the 图文 links: the next line gives them (ten at most, then how many)."""
    posts = SITES.opus_posts("rv2", 12, pics=1)
    for p in posts:
        p["pics"][0]["url"] = p["pics"][0]["url"].replace("/new_dyn/", "/new_dyn/gone/")
    for _ in range(3):
        bili(Bili(bili_videos(1), opus=posts))
        em = run(og_tmp, stop_on_existing=10)
        clock.t += 86400
    said = [m for lv, m in em.logs if m.startswith("已放弃的图文：")]
    links = " ".join(f"https://www.bilibili.com/opus/{p['id']}" for p in posts[:10])
    assert said == [BLE.OPUS_GIVEN_UP_LINKS.format(links=links + " 等 12 篇")], said
    assert BLE.OPUS_GIVEN_UP_FILES.format(n=12) in em.text("warn")
    assert BLE.OPUS_GIVEN_UP_LINKS.format(links="x") == "已放弃的图文：x"


def test_a_given_up_detail_is_named_with_its_link(bili, og_tmp):
    posts = SITES.opus_posts("rv3", 3, pics=1)
    odd = posts[1]["id"]
    texts = []
    for _ in range(3):
        fake = bili(Bili(bili_videos(1), opus=posts))
        real = route(fake, "/x/polymer/web-dynamic/v1/detail")
        set_route(fake, "/x/polymer/web-dynamic/v1/detail", lambda m, u, kw, real=real: FakeResponse(
            200, body={"code": 0, "data": {"card": {}}}) if str(kw["params"]["id"]) == odd else real(m, u, kw))
        texts.append(run(og_tmp, stop_on_existing=10).text())
    assert [BLE.OPUS_GIVEN_UP_LINKS.format(links=f"https://www.bilibili.com/opus/{odd}") in t for t in texts] == [
        False, False, True]


# ====================================================================== the list's end
@pytest.mark.parametrize("empty", [{"items": None, "has_more": True, "offset": ""}, {"items": [], "has_more": False},
                                   {"has_more": False, "offset": ""}])
def test_an_empty_page_inside_the_list_is_not_its_end(bili, og_tmp, clock, monkeypatch, empty):
    """The backfill's page at the saved position answers no 图文 once (null / empty ``items``: a glitch, a soft
    block): the walk stops there, but the end is not recorded - the next updates go on from the same position and
    fill in the rest (before, the backfill of that UP主 was over for good)."""
    monkeypatch.setenv(bili_opus.ENV_DAY, "10")
    posts = SITES.opus_posts("rv4", 25, pics=1)
    bili(Bili(bili_videos(1), opus=posts))
    run(og_tmp, stop_on_existing=10)
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert (led.cursor, led.end) == (posts[9]["id"], False)
    clock.t += 86400
    fake = bili(Bili(bili_videos(1), opus=posts))
    real = route(fake, FEED)
    set_route(fake, FEED, lambda m, u, kw: FakeResponse(200, body={"code": 0, "data": empty})
              if str(kw["params"].get("offset") or "") == posts[9]["id"] else real(m, u, kw))
    em = run(og_tmp, stop_on_existing=10)
    assert details(fake) == [] and feeds(fake) == ["", posts[9]["id"]] and em.text("warn") == ""
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert (led.cursor, led.end) == (posts[9]["id"], False), "not the end: looked at again"
    got = []
    for _ in range(2):
        clock.t += 86400
        fake = bili(Bili(bili_videos(1), opus=posts))
        run(og_tmp, stop_on_existing=10)
        got += details(fake)
    assert got == [p["id"] for p in posts[10:]] and bili_opus.Ledger(folder_of(og_tmp)).end


# ====================================================================== gaps of the mutation check
def test_a_video_only_up_hears_nothing_of_opus_when_the_quota_is_used_up(bili, og_tmp, monkeypatch):
    """O4 lists every UP主's newest page whatever the quota allows: one without any 图文 is told nothing about older
    图文 to come (nor that they wait) - one list request, no ledger."""
    monkeypatch.setenv(bili_opus.ENV_DAY, "0")
    for _ in range(2):
        fake = bili(Bili(bili_videos(2), opus=[]))
        em = run(og_tmp, stop_on_existing=10)
        assert feeds(fake) == [""] and details(fake) == []
        said = [BLE.OPUS_NO_BUDGET.format(when=w) for w in ("明天", "下次更新")] + ["图文还有更早的"]
        assert not [s for s in said if s in em.text()] and em.text("warn") == "", em.text()
    assert not (folder_of(og_tmp) / bili_opus.LEDGER_FILE).exists()


def test_an_append_during_a_rewrite_is_kept(og_tmp, monkeypatch):
    """O5(a), deterministic: a task appends to the UP主's ledger (a pasted 图文 link) while another rewrites it (the
    works page's position) - between the rewrite's read and its replace.  The append waits for the lock and lands in
    the new file."""
    folder = og_tmp / "up"
    folder.mkdir()
    (folder / bili_opus.LEDGER_FILE).write_text("41 20260101_41 i1.jpg\n", "utf-8")
    works, pasted = bili_opus.Ledger(folder), bili_opus.Ledger(folder)
    real, state = bili_opus.os.replace, {"done": None}

    def replace(src, dst):
        if state["done"] is None and str(dst).endswith(bili_opus.LEDGER_FILE):
            state["done"] = threading.Event()
            t = threading.Thread(target=lambda: (pasted.add("42", "20260101_42", ["i1.jpg"]), state["done"].set()))
            t.start()
            state["done"].wait(1.0)                 # (unlocked, the append would land in the old file now)
            state["early"] = state["done"].is_set()
            real(src, dst)
            state["thread"] = t
            return
        real(src, dst)
    monkeypatch.setattr(bili_opus.os, "replace", replace)
    works.save_position("41", "41", False)
    state["thread"].join(15)
    assert state["early"] is False, "the append waited for the rewrite"
    again = bili_opus.Ledger(folder)
    assert set(again.entries) == {"41", "42"} and (again.cursor, again.top) == ("41", "41"), lines_of(folder)


def test_a_dry_run_judges_no_opus(bili, og_tmp, clock, monkeypatch):
    """A dry run downloads nothing: it never counts an update toward giving an 图文 up, nor says it gave one up."""
    posts = SITES.opus_posts("rv5", 2, pics=1)
    posts[0]["pics"][0]["url"] = posts[0]["pics"][0]["url"].replace("/new_dyn/", "/new_dyn/gone/")
    for _ in range(2):
        bili(Bili(bili_videos(1), opus=posts))
        run(og_tmp, stop_on_existing=10)
        clock.t += 86400
    before = (folder_of(og_tmp) / bili_opus.LEDGER_FILE).read_bytes()
    assert f"{posts[0]['id']} {stem(posts[0])} i1.jpg #2" in lines_of(folder_of(og_tmp))
    monkeypatch.setattr(base, "DRY_RUN", True)
    fake = bili(Bili(bili_videos(1), opus=posts))
    em = run(og_tmp, dry_run=True, stop_on_existing=10)
    assert details(fake) == [posts[0]["id"]] and "已放弃" not in em.text()
    assert (folder_of(og_tmp) / bili_opus.LEDGER_FILE).read_bytes() == before
    monkeypatch.setattr(base, "DRY_RUN", False)
    bili(Bili(bili_videos(1), opus=posts))
    em = run(og_tmp, stop_on_existing=10)
    assert BLE.OPUS_GIVEN_UP_FILES.format(n=1) in em.text("warn"), "the third real update gives it up"
