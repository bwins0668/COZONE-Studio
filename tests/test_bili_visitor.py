"""B站 (v0.9): anonymous visitor setup, identity reuse / renewal, space-listing fallbacks and the cheap
incremental check -- offline, with replayed / hand-made API answers.

* a new visitor gets buvid3 / b_nut (home page), buvid4 (finger/spi), _uuid / buvid_fp / b_lsid, the
  ExClimbWuzhi activation and bili_ticket; the space page is opened before its listing requests, which carry
  the space page's Origin / Referer
* a visitor identity kept from an earlier task (core/visitor.py) is used as it is -- only a missing or
  expiring bili_ticket is fetched again -- and when B站 refuses it, it is forgotten and the request retried
  once with a fresh identity, which is the one saved afterwards
* arc/search refused -> 播放全部 list (medialist) -> recArchivesByKeywords, newest first, nothing twice;
  everything refused -> RATE_LIMITED with a message that says what to do
* 「只补新内容」: a check that finds nothing new asks for one listing page, not the whole history
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest
import requests

import test_v012_e2e_sites as SITES
from cozone.core import visitor
from cozone.core.errors import ErrorKind, RateLimitedError
from cozone.engines import bilibili_engine as BLE
from test_engine_parsers import FakeDownloader, FakeEm, FakeResponse, FakeRunner, FakeSession, load, spec_for  # noqa: E402

MID = "528182630"
UP_NAME = "叨叨冯聊音乐"
DNS_DOWN = ("HTTPSConnectionPool(host='i0.hdslb.com', port=443): Max retries exceeded (Caused by NameResolutionError("
            "\"Failed to resolve 'i0.hdslb.com' ([Errno 11001] getaddrinfo failed)\"))")


class ImgResp:
    """The part of a streamed ``requests`` response MediaDownloader reads (v0.13 图文 pictures)."""

    def __init__(self, status: int = 200, content: bytes = b""):
        self.status_code, self.content, self.url = status, content, ""
        self.headers = {"Content-Length": str(len(content))}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error: Not Found")

    def iter_content(self, chunk_size=1, decode_unicode=False):
        yield self.content

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False
FIX = Path(__file__).resolve().parent / "fixtures" / "bilibili"
KEY_IMG, KEY_SUB = "a" * 32, "b" * 32


def fixture(name: str) -> dict:
    return json.loads((FIX / f"{name}.json").read_text("utf-8"))["data"]


def videos(n: int, start: int = 1_790_000_000) -> list[dict]:
    """``n`` uploads newest first (BV ids are unique and stable)."""
    return [{"bvid": f"BV1og{i:06d}x", "aid": 10_000 + n - i, "title": f"视频{i}", "pubdate": start - i * 3600,
             "pic": f"http://i0.hdslb.com/bfs/archive/{i}.jpg"} for i in range(n)]


class Bili:
    """Programmable stand-in for api.bilibili.com & co.  ``refuse[endpoint]`` = how many of the next calls
    answer with risk control ("412" or a code such as -352); endpoints: arc, medialist, rec, card; v0.13 opus_feed,
    opus_detail, opus_page.  ``opus``: the UP主's 图文 (``SITES.opus_posts``, newest first) or ``{mid: posts}`` (other
    authors for forwards), ``names``: their names."""

    def __init__(self, uploads: list[dict], refuse: dict | None = None, how: str = "412", opus=None,
                 names: dict | None = None):
        self.uploads = uploads
        self.refuse = dict(refuse or {})
        self.how = how
        self.s = FakeSession()
        self.payloads: list[dict] = []
        self.spi = 0
        self.opus = dict(opus) if isinstance(opus, dict) else {MID: list(opus or [])}
        self.names = {MID: UP_NAME, **(names or {})}
        s = self.s
        s.route("www.bilibili.com/opus/", self._opus_page)          # (before the home page's route)
        s.route("/x/polymer/web-dynamic/v1/opus/feed/space", self._opus_feed)
        s.route("/x/polymer/web-dynamic/v1/detail", self._opus_detail)
        s.route("hdslb.com/bfs/new_dyn/", self._opus_media)
        s.route("bilivideo.com/live/", self._opus_media)
        s.route("https://www.bilibili.com/", self._home)
        s.route("space.bilibili.com/", FakeResponse(200, "<html>space</html>"))
        s.route("/x/frontend/finger/spi", self._spi)
        s.route("ExClimbWuzhi", self._climb)
        s.route("GenWebTicket", lambda m, u, kw: FakeResponse(200, body={"code": 0, "message": "OK", "data": {
            "ticket": "TICKET-NEW", "created_at": int(time.time()), "ttl": 259200,
            "nav": {"img": f"https://i0.hdslb.com/bfs/wbi/{KEY_IMG}.png", "sub": f"https://i0.hdslb.com/bfs/wbi/{KEY_SUB}.png"}}}))
        s.route("/x/web-interface/nav", FakeResponse(200, body={"code": -101, "data": {"wbi_img": {
            "img_url": f"https://i/{KEY_IMG}.png", "sub_url": f"https://i/{KEY_SUB}.png"}}}))
        s.route("/x/web-interface/card", lambda m, u, kw: self._maybe("card") or FakeResponse(
            200, body={"code": 0, "data": {"card": load("bilibili", "card")}}))
        s.route("/x/space/wbi/arc/search", self._arc)
        s.route("/x/v2/medialist/resource/list", self._medialist)
        s.route("/x/series/recArchivesByKeywords", self._rec)

    # ------------------------------------------------------------ answers
    def _home(self, m, u, kw):
        self.s.cookies.set("buvid3", f"HOME-B3-{len(self.s.calls)}infoc", domain=".bilibili.com", path="/")
        self.s.cookies.set("b_nut", "1790000000", domain=".bilibili.com", path="/")
        return FakeResponse(200, "<html>home</html>")

    def _spi(self, m, u, kw):
        self.spi += 1
        return FakeResponse(200, body={"code": 0, "data": {"b_3": f"SPI-B3-{self.spi}infoc",
                                                           "b_4": f"SPI-B4-{self.spi}"}})

    def _climb(self, m, u, kw):
        self.payloads.append(json.loads(kw["json"]["payload"]))
        return FakeResponse(200, body={"code": 0, "message": "0", "data": {}})

    def _maybe(self, endpoint: str):
        if self.refuse.get(endpoint, 0) > 0:
            self.refuse[endpoint] -= 1
            if self.how == "412":
                return FakeResponse(412, body={"code": -412, "message": "request was banned"})
            return FakeResponse(200, body={"code": int(self.how), "message": "风控校验失败"})
        return None

    def _arc(self, m, u, kw):
        r = self._maybe("arc")
        if r:
            return r
        p = kw["params"]
        assert "w_rid" in p and "wts" in p and "dm_img_inter" in p, "WBI-signed with dm_img_* like the page"
        pn, ps = int(p["pn"]), int(p["ps"])
        page = self.uploads[(pn - 1) * ps:pn * ps]
        return FakeResponse(200, body={"code": 0, "data": {"page": {"pn": pn, "ps": ps, "count": len(self.uploads)},
                                                           "list": {"vlist": [
            {"bvid": v["bvid"], "aid": v["aid"], "title": v["title"], "created": v["pubdate"], "pic": v["pic"],
             "author": "叨叨冯聊音乐", "mid": int(MID), "meta": None} for v in page]}}})

    def _medialist(self, m, u, kw):
        r = self._maybe("medialist")
        if r:
            return r
        p = kw["params"]
        ps = int(p["ps"])
        oid = str(p.get("oid") or "")
        start = 0 if not oid else next(i for i, v in enumerate(self.uploads) if str(v["aid"]) == oid) + 1
        page = self.uploads[start:start + ps]
        medias = [{"id": v["aid"], "type": 2, "title": v["title"], "cover": v["pic"], "pubtime": v["pubdate"],
                   "bv_id": v["bvid"], "bvid": v["bvid"], "upper": {"mid": int(MID), "name": "叨叨冯聊音乐"}}
                  for v in page]
        return FakeResponse(200, body={"code": 0, "data": {"has_more": start + ps < len(self.uploads),
                                                           "total_count": len(self.uploads), "media_list": medias}})

    def _rec(self, m, u, kw):
        r = self._maybe("rec")
        if r:
            return r
        p = kw["params"]
        pn, ps = int(p["pn"]), int(p["ps"])
        page = self.uploads[(pn - 1) * ps:pn * ps]
        return FakeResponse(200, body={"code": 0, "data": {"page": {"num": pn, "size": ps, "total": len(self.uploads)},
                                                           "archives": [dict(v) for v in page]}})

    # ------------------------------------------------------------ v0.13 图文
    def _opus_feed(self, m, u, kw):
        r = self._maybe("opus_feed")
        if r:
            return r
        p = kw["params"]
        assert "w_rid" in p and "wts" in p, "WBI-signed like the space page"
        posts = self.opus.get(str(p["host_mid"])) or []
        return FakeResponse(200, body={"code": 0, "data": SITES.opus_feed_page(posts, str(p.get("offset") or ""))})

    def _opus_detail(self, m, u, kw):
        r = self._maybe("opus_detail")
        if r:
            return r
        oid, by_id = str(kw["params"]["id"]), SITES.opus_index(self.opus)
        if oid not in by_id:
            return FakeResponse(200, body={"code": 4101131, "message": "加载错误，请稍后再试"})
        return FakeResponse(200, body={"code": 0, "data": {"item": SITES.opus_detail_item(oid, by_id, self.names)}})

    def _opus_page(self, m, u, kw):
        r = self._maybe("opus_page")
        if r:
            return r
        oid, by_id = u.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1], SITES.opus_index(self.opus)
        if oid not in by_id:
            return FakeResponse(404, "")
        return FakeResponse(200, SITES.opus_page_html(oid, by_id, self.names))

    def _opus_media(self, m, u, kw):
        if "netdown" in u:
            raise requests.exceptions.ConnectionError(DNS_DOWN)
        if "/gone" in u:
            return ImgResp(404)
        return ImgResp(200, b"\xff\xd8\xff\xe0" + u.encode() + bytes(64))

    # ------------------------------------------------------------ inspection
    def hits(self, part: str) -> list:
        return [c for c in self.s.calls if part in c[1]]


@pytest.fixture
def store(og_tmp, monkeypatch):
    monkeypatch.setenv("APPDATA", str(og_tmp / "appdata"))
    monkeypatch.setenv("OG_VISITOR", "1")
    visitor._reset_for_tests()
    yield og_tmp / "appdata" / "COZONE" / "visitor"
    visitor._reset_for_tests()


@pytest.fixture
def engine(monkeypatch):
    """Run the engine against a ``Bili`` fake; make_session behaves like base.make_session for an anonymous
    task (stored visitor cookies in, tracked for the exit flush)."""
    monkeypatch.setattr(BLE.time, "sleep", lambda s: None)

    def run(fake: Bili, og_tmp, url=f"https://space.bilibili.com/{MID}", kind="profile", **opts):
        def make(spec, headers=None):
            fake.s.headers.update(headers or {})
            visitor.apply(fake.s, spec.platform)
            visitor.track(fake.s, spec.platform)
            return fake.s
        monkeypatch.setattr(BLE, "make_session", make)
        monkeypatch.setattr(BLE, "MediaDownloader", FakeDownloader)
        monkeypatch.setattr(BLE.BilibiliEngine, "_runner",
                            lambda self, folder, playlistend=None, date_filter=False: FakeRunner())
        grabs: list[str] = []

        def grab(self, yr, u, playlistend=None):
            grabs.append(u)
            yr.ok += 1
            return True
        monkeypatch.setattr(BLE.BilibiliEngine, "_grab", grab)
        em = FakeEm()
        eng = BLE.BilibiliEngine()
        eng.run(spec_for("bilibili", url, og_tmp, kind=kind, **opts), em)
        return eng, em, grabs
    return run


def keep_identity(ticket_left: float = 2 * 86400, **extra) -> dict:
    """Store a complete visitor identity like a finished task would have left it."""
    import requests

    now = time.time()
    cookies = {"buvid3": "KEPT-B3infoc", "buvid4": "KEPT-B4", "b_nut": "1780000000",
               "_uuid": BLE.gen_uuid(now - 86400), "buvid_fp": "f" * 32, "bili_ticket": "TICKET-KEPT",
               "bili_ticket_expires": str(int(now + ticket_left))}
    cookies.update(extra)
    s = requests.Session()
    for k, v in cookies.items():
        s.cookies.set(k, v, domain=".bilibili.com", path="/")
    assert visitor.remember(s, "bilibili") == len(cookies)
    return cookies


def names(fake: Bili) -> set[str]:
    return {c.name for c in fake.s.cookies if c.value}


# ====================================================================== new visitor
def test_new_visitor_gets_the_full_browser_setup(engine, og_tmp):
    fake = Bili(videos(5))
    _, em, grabs = engine(fake, og_tmp)
    assert len(grabs) == 5
    order = [c[1] for c in fake.s.calls]
    first = [next(i for i, u in enumerate(order) if part in u)
             for part in ("www.bilibili.com/", "finger/spi", "ExClimbWuzhi", "GenWebTicket",
                          f"space.bilibili.com/{MID}/upload/video", "/x/space/wbi/arc/search")]
    assert first == sorted(first), "home -> spi -> activation -> ticket -> space page -> listing"
    assert set(BLE.IDENTITY_COOKIES) <= names(fake)
    assert re.fullmatch(r"[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}\d{5}infoc",
                        fake.s.cookies.get("_uuid"))
    assert re.fullmatch(r"[0-9a-f]{32}", fake.s.cookies.get("buvid_fp"))
    assert re.fullmatch(r"[0-9A-F]{8}_[0-9A-F]+", fake.s.cookies.get("b_lsid"))
    # the activation reports the same _uuid the cookie carries, as the page script does
    assert len(fake.payloads) == 1 and fake.payloads[0]["df35"] == fake.s.cookies.get("_uuid")
    assert fake.payloads[0]["3c43"]["b8ce"] == BLE.DEFAULT_UA
    # WBI keys came with the ticket: no nav request; the listing carries the space page's Origin / Referer
    assert not fake.hits("/x/web-interface/nav")
    arc = fake.hits("/x/space/wbi/arc/search")[0]
    assert arc[2]["headers"]["Origin"] == "https://space.bilibili.com"
    assert arc[2]["headers"]["Referer"] == f"https://space.bilibili.com/{MID}/upload/video"
    assert fake.s.headers["sec-ch-ua-platform"] == '"Windows"' and "Chrome" in fake.s.headers["sec-ch-ua"]


def test_climb_payload_and_cookie_formats():
    p = json.loads(BLE.climb_payload("U-1infoc", now=1_790_000_000))
    assert p["df35"] == "U-1infoc" and p["5062"] == "1790000000000" and p["39c8"] == "333.1007.fp.risk"
    assert p["3c43"]["6aa9"] == "Asia/Shanghai" and p["3c43"]["adca"] == "Win32"
    assert p["3c43"]["13ab"] == json.loads(BLE.climb_payload("U-1infoc"))["3c43"]["13ab"], "same visitor, same device"
    assert p["3c43"]["13ab"] != json.loads(BLE.climb_payload("U-2infoc"))["3c43"]["13ab"]
    assert BLE.gen_uuid(1_790_000_012.345).endswith("12345infoc")
    assert BLE.gen_lsid(0x10).endswith("_3E80")


# ====================================================================== kept identity
def test_kept_identity_is_used_without_setup_requests(engine, og_tmp, store):
    kept = keep_identity()
    fake = Bili(videos(3))
    _, em, grabs = engine(fake, og_tmp)
    assert len(grabs) == 3
    for part in ("www.bilibili.com/", "finger/spi", "ExClimbWuzhi", "GenWebTicket"):
        assert not fake.hits(part), f"{part} must not be asked again for a kept identity"
    assert fake.s.cookies.get("buvid3") == kept["buvid3"]
    assert len(fake.hits("/x/web-interface/nav")) == 1, "only the WBI keys are fetched (nav)"
    visitor.flush()
    saved = json.loads((store / "bilibili.json").read_text("utf-8"))
    assert {c["name"]: c["value"] for c in saved["cookies"]}["buvid3"] == kept["buvid3"]
    assert "b_lsid" not in {c["name"] for c in saved["cookies"]}, "b_lsid lives for one page session only"


def test_kept_identity_with_an_expiring_ticket_only_renews_the_ticket(engine, og_tmp, store):
    keep_identity(ticket_left=600)
    fake = Bili(videos(2))
    engine(fake, og_tmp)
    assert len(fake.hits("GenWebTicket")) == 1 and fake.s.cookies.get("bili_ticket") == "TICKET-NEW"
    assert not fake.hits("finger/spi") and not fake.hits("ExClimbWuzhi") and not fake.hits("www.bilibili.com/")
    exp = float(fake.s.cookies.get("bili_ticket_expires"))
    assert 259200 - 60 < exp - time.time() <= 259200


def test_kept_identity_survives_a_refusal_of_one_endpoint(engine, og_tmp, store):
    kept = keep_identity()
    fake = Bili(videos(4), refuse={"arc": 1})
    _, em, grabs = engine(fake, og_tmp)
    assert len(grabs) == 4 and "arc/search 被风控" in em.text() and fake.hits("/x/v2/medialist/resource/list")
    assert len(fake.hits("/x/space/wbi/arc/search")) == 1, "a refusal is not asked again with the same visitor"
    assert not fake.hits("finger/spi") and not fake.payloads, "the play-all list answered: the identity is fine"
    assert (store / "bilibili.json").exists() and fake.s.cookies.get("buvid3") == kept["buvid3"]


@pytest.mark.parametrize("how", ["412", "-352"])
def test_refused_kept_identity_is_forgotten_and_retried_once_fresh(engine, og_tmp, store, how):
    kept = keep_identity()
    fake = Bili(videos(4), refuse={"arc": 1, "medialist": 1, "rec": 1}, how=how)
    _, em, grabs = engine(fake, og_tmp)
    assert len(grabs) == 4 and "换一个新的访客身份再试一次" in em.text()
    assert len(fake.hits("/x/space/wbi/arc/search")) == 2, "refused, then answered for the fresh visitor"
    assert len(fake.hits("/x/v2/medialist/resource/list")) == 1 and len(fake.hits("recArchivesByKeywords")) == 1
    assert len(fake.hits(f"space.bilibili.com/{MID}/upload/video")) == 2, "the new visitor opens the page again"
    assert fake.hits("finger/spi") and len(fake.payloads) == 1, "fresh identity set up and activated"
    new_b3 = fake.s.cookies.get("buvid3")
    assert new_b3 != kept["buvid3"] and fake.s.cookies.get("_uuid") != kept["_uuid"]
    assert not (store / "bilibili.json").exists(), "the refused identity left the store at once"
    visitor.flush()
    saved = {c["name"]: c["value"] for c in json.loads((store / "bilibili.json").read_text("utf-8"))["cookies"]}
    assert saved["buvid3"] == new_b3 and saved["bili_ticket"] == "TICKET-NEW"
    assert "拒绝了沿用的访客身份" in em.text()


def test_fresh_identity_is_not_renewed_again(engine, og_tmp, store):
    fake = Bili(videos(3), refuse={"arc": 2}, how="-352")
    _, em, grabs = engine(fake, og_tmp)
    assert len(fake.hits("finger/spi")) == 1 and len(fake.payloads) == 1, "no second identity in one task"
    assert "arc/search 被风控" in em.text() and len(grabs) == 3      # the fallback listed them


def test_user_cookies_are_never_activated_or_forgotten(monkeypatch, og_tmp, store):
    keep_identity()
    (og_tmp / "c.txt").write_text("# Netscape HTTP Cookie File\n", "utf-8")
    fake = Bili(videos(1))
    monkeypatch.setattr(BLE, "make_session", lambda spec, headers=None: fake.s)
    spec = spec_for("bilibili", f"https://space.bilibili.com/{MID}", og_tmp)
    spec.cookies = {"file": str(og_tmp / "c.txt")}
    api = BLE.BiliApi(spec, FakeEm())
    api.prepare()
    assert not api.anonymous and not api.stored and not fake.payloads
    assert api.renew_identity() is False and (store / "bilibili.json").exists()


# ====================================================================== fallbacks
def test_listing_falls_back_to_the_play_all_list_then_rec_archives(engine, og_tmp):
    ups = videos(45)
    fake = Bili(ups, refuse={"arc": 2})
    _, em, grabs = engine(fake, og_tmp)
    assert grabs == [f"https://www.bilibili.com/video/{v['bvid']}" for v in ups], "newest first, complete"
    assert "arc/search 被风控（HTTP 412），改用备用接口" in em.text()
    ml = fake.hits("/x/v2/medialist/resource/list")
    assert [c[2]["params"]["oid"] for c in ml] == ["", str(ups[19]["aid"]), str(ups[39]["aid"])]
    assert ml[0][2]["headers"]["Referer"] == f"https://www.bilibili.com/list/{MID}"
    assert not fake.hits("recArchivesByKeywords")
    # the play-all list refused as well -> recArchivesByKeywords
    fake = Bili(ups, refuse={"arc": 2, "medialist": 2})
    _, em, grabs = engine(fake, og_tmp / "b")
    assert len(grabs) == 45 and "播放全部列表 被风控" in em.text() and fake.hits("recArchivesByKeywords")


def test_switch_mid_listing_continues_without_repeats(engine, og_tmp, monkeypatch):
    ups = videos(70)
    fake = Bili(ups)
    real = fake._arc

    def arc(m, u, kw):                                   # page 1 and 2 answer, page 3 is refused
        if int(kw["params"]["pn"]) >= 3:
            return FakeResponse(412, body={"code": -412, "message": "request was banned"})
        return real(m, u, kw)
    fake.s.routes = [(k, arc if k == "/x/space/wbi/arc/search" else v) for k, v in fake.s.routes]
    _, em, grabs = engine(fake, og_tmp)
    assert grabs == [f"https://www.bilibili.com/video/{v['bvid']}" for v in ups]


def test_everything_refused_is_rate_limited_with_advice(engine, og_tmp):
    fake = Bili(videos(3), refuse={"arc": 9, "medialist": 9, "rec": 9})
    with pytest.raises(RateLimitedError) as ei:
        engine(fake, og_tmp)
    msg = str(ei.value)
    assert ei.value.kind == ErrorKind.RATE_LIMITED
    assert "B站风控暂时拦截了投稿列表请求" in msg and "稍后会自动重试" in msg and "用小号登录 B站" in msg
    assert not list(og_tmp.rglob("*.mp4"))


# ====================================================================== incremental check
def _done_folder(og_tmp, ups: list[dict]) -> Path:
    folder = og_tmp / "bilibili" / "叨叨冯聊音乐"
    folder.mkdir(parents=True, exist_ok=True)
    rec = BLE._Done(folder)
    for v in ups:
        (folder / f"{BLE._date(v['pubdate'])}_{v['bvid']}_{v['title']}.mp4").write_bytes(b"x")
        rec.add(v["bvid"], 1)
    return folder


def test_incremental_check_reads_one_page_when_nothing_is_new(engine, og_tmp):
    ups = videos(90)
    _done_folder(og_tmp, ups[:40])
    fake = Bili(ups)
    _, em, grabs = engine(fake, og_tmp, stop_on_existing=10)
    assert grabs == [] and em.skip == 10
    assert [c[2]["params"]["pn"] for c in fake.hits("/x/space/wbi/arc/search")] == ["1"]
    assert "停止获取更早的投稿" in em.text()
    # one new video on top: downloaded, the check still stops on page 1
    new = videos(1, start=1_800_000_000)
    new[0]["bvid"] = "BV1ognew000x"
    fake = Bili(new + ups)
    _, em, grabs = engine(fake, og_tmp, stop_on_existing=10)
    assert grabs == ["https://www.bilibili.com/video/BV1ognew000x"]
    assert [c[2]["params"]["pn"] for c in fake.hits("/x/space/wbi/arc/search")] == ["1"]


def test_full_listing_when_incremental_cannot_decide(engine, og_tmp):
    ups = videos(70)
    _done_folder(og_tmp, ups)
    # a date range: the whole range must be read (old videos may lie behind newer done ones)
    fake = Bili(ups)
    engine(fake, og_tmp, stop_on_existing=10, date_from="20000101")
    assert [c[2]["params"]["pn"] for c in fake.hits("/x/space/wbi/arc/search")] == ["1", "2", "3"]
    # no 「只补新内容」: everything is read (and skipped file by file)
    fake = Bili(ups)
    _, em, grabs = engine(fake, og_tmp)
    assert len(fake.hits("/x/space/wbi/arc/search")) == 3 and grabs == [] and em.skip == 70
    # v0.12: the UP name cannot be read (card refused): the author folder is found by the mid (engines/accounts.py,
    # G1) - the incremental stop works as usual and no bilibili/<mid> folder is made
    fake = Bili(ups, refuse={"card": 9})
    engine(fake, og_tmp, stop_on_existing=10)
    assert len(fake.hits("/x/space/wbi/arc/search")) == 1
    assert not (og_tmp / "bilibili" / MID).exists()


def test_cdn_session_carries_no_visitor_cookies(monkeypatch, og_tmp):
    """The media session of an anonymous task starts empty: tracked for the exit flush like every anonymous
    session, it must not write the identity as it was at the start over the API session's newer one."""
    s = FakeSession()
    s.cookies.set("buvid3", "AT-START", domain=".bilibili.com", path="/")
    monkeypatch.setattr(BLE, "make_session", lambda spec, headers=None: s)
    monkeypatch.setattr(BLE, "MediaDownloader", FakeDownloader)
    eng = BLE.BilibiliEngine()
    eng.spec, eng.em, eng._dl = spec_for("bilibili", "u", og_tmp, kind="single"), FakeEm(), None
    assert eng._downloader().session is s and not list(s.cookies)


# ====================================================================== recorded answers (2026-11-02, anonymous)
def test_recorded_play_all_list_page_parses(monkeypatch, og_tmp):
    """tests/fixtures/bilibili/medialist_page1.json: the real field names (``bv_id``, ``pubtime``, ``cover``,
    ``upper.name``) become the engine's listing items, newest first; ``has_more`` asks for the next page
    after the last aid."""
    rec = fixture("medialist_page1")
    fake = Bili([])
    pages = iter([rec, {"media_list": [], "has_more": False, "total_count": rec["total_count"]}])
    fake.s.routes = [(k, (lambda m, u, kw: FakeResponse(200, body={"code": 0, "data": next(pages)}))
                      if k == "/x/v2/medialist/resource/list" else v) for k, v in fake.s.routes]
    monkeypatch.setattr(BLE, "make_session", lambda spec, headers=None: fake.s)
    monkeypatch.setattr(BLE.time, "sleep", lambda s: None)
    api = BLE.BiliApi(spec_for("bilibili", f"https://space.bilibili.com/{MID}", og_tmp), FakeEm())
    items = list(api._list_medialist(MID))
    ml = rec["media_list"]
    assert [it["bvid"] for it in items] == [m["bv_id"] for m in ml]
    assert items[0] == {"bvid": ml[0]["bv_id"], "title": ml[0]["title"], "pubdate": ml[0]["pubtime"],
                        "pic": ml[0]["cover"], "author": "叨叨冯聊音乐"}
    assert [it["pubdate"] for it in items] == sorted((it["pubdate"] for it in items), reverse=True)
    calls = fake.hits("/x/v2/medialist/resource/list")
    assert [c[2]["params"]["oid"] for c in calls] == ["", str(ml[-1]["id"])]


def test_recorded_ticket_answer_sets_ticket_and_wbi_key(monkeypatch, og_tmp):
    rec = fixture("gen_web_ticket")
    fake = Bili([])
    fake.s.routes = [(k, FakeResponse(200, body=rec) if k == "GenWebTicket" else v) for k, v in fake.s.routes]
    monkeypatch.setattr(BLE, "make_session", lambda spec, headers=None: fake.s)
    api = BLE.BiliApi(spec_for("bilibili", "u", og_tmp), FakeEm())
    api._ticket()
    nav = rec["data"]["nav"]
    assert api.s.cookies.get("bili_ticket") == "REDACTED"
    assert 0 < float(api.s.cookies.get("bili_ticket_expires")) - time.time() <= rec["data"]["ttl"]
    assert api.wbi_key() == BLE.BiliApi._mix_key(nav["img"], nav["sub"]) and not fake.hits("/x/web-interface/nav")
# ====================================================================== v0.12: risk control at the same page
from cozone.core import errors as E  # noqa: E402
from cozone.engines import common  # noqa: E402


class _Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(common, "clock", c)
    return c


def blocked_at(ups: list[dict], page: int) -> Bili:
    """arc/search answers up to ``page`` - 1 and refuses from ``page`` on (412); the fallbacks refuse everything."""
    fake = Bili(ups, refuse={"medialist": 99, "rec": 99})
    real = fake._arc

    def arc(m, u, kw):
        if int(kw["params"]["pn"]) >= page:
            return FakeResponse(412, body={"code": -412, "message": "request was banned"})
        return real(m, u, kw)
    fake.s.routes = [(k, arc if k == "/x/space/wbi/arc/search" else v) for k, v in fake.s.routes]
    return fake


def test_a_forced_scan_blocked_deep_in_the_list_records_its_depth(engine, og_tmp, clock):
    """FakeBili, arc/search refused from page 3 on, every fallback refused: the forced full scan for the gap fails
    rate-limited as before, but records how deep it got; the second round (6 hours on) makes the folder rest - the
    next update is incremental and downloads the new video (v0.11: every update read the whole list first and
    failed at page 3, nothing new ever came)."""
    ups = videos(90)
    folder = _done_folder(og_tmp, ups[:60])
    common.IncompleteMarker(folder).set("上次扫描被风控中断（测试）")
    with pytest.raises(RateLimitedError):
        engine(blocked_at(ups, 3), og_tmp, stop_on_existing=10)
    st = common.IncompleteMarker(folder).read()
    assert (st["depth"], st["stuck"], st["recheck"]) == (60, 1, 0)
    clock.t += 30 * 60                                     # the scheduler's retry: the same round
    with pytest.raises(RateLimitedError):
        engine(blocked_at(ups, 3), og_tmp, stop_on_existing=10)
    assert common.IncompleteMarker(folder).read()["stuck"] == 1
    clock.t += 7 * 3600                                    # the next update: round 2
    with pytest.raises(RateLimitedError):
        engine(blocked_at(ups, 3), og_tmp, stop_on_existing=10)
    st = common.IncompleteMarker(folder).read()
    assert st["stuck"] == 2 and common._resting(st)
    # a new video on top: the next update reads one page (no 412) and downloads it
    new = videos(1, start=1_800_000_000)
    new[0]["bvid"] = "BV1ognew000x"
    clock.t += 8 * 3600
    fake = blocked_at(new + ups, 3)
    _, em, grabs = engine(fake, og_tmp, stop_on_existing=10)
    assert grabs == ["https://www.bilibili.com/video/BV1ognew000x"]
    assert [c[2]["params"]["pn"] for c in fake.hits("/x/space/wbi/arc/search")] == ["1"]
    assert "每 7 天完整扫描一次" in em.text() and common._resting(common.IncompleteMarker(folder).read())
    # day 8: the forced re-check, blocked again: still rate limited, the next re-check 7 days on
    clock.t += 8 * 86400
    with pytest.raises(RateLimitedError):
        engine(blocked_at(new + ups, 3), og_tmp, stop_on_existing=10)
    st = common.IncompleteMarker(folder).read()
    assert st["stuck"] == 3 and st["recheck"] == int(clock.t) + 7 * 86400


def test_new_videos_on_top_are_no_progress(engine, og_tmp, clock):
    """(reviewer) ``_measure``: videos ``.og_done.txt`` does not know (new uploads on top) are not counted in the
    depth - a wall one page further down after 30 new uploads is the same place, no progress."""
    ups = videos(90)
    folder = _done_folder(og_tmp, ups[:60])
    common.IncompleteMarker(folder).set("上次扫描被风控中断（测试）")
    with pytest.raises(RateLimitedError):
        engine(blocked_at(ups, 3), og_tmp, stop_on_existing=10)
    assert common.IncompleteMarker(folder).read()["depth"] == 60
    new = videos(30, start=1_800_000_000)
    for i, v in enumerate(new):
        v["bvid"] = f"BV1ognew{i:03d}x"
    clock.t += 7 * 3600
    with pytest.raises(RateLimitedError):
        engine(blocked_at(new + ups, 4), og_tmp, stop_on_existing=10)
    st = common.IncompleteMarker(folder).read()
    assert (st["depth"], st["listed"], st["stuck"]) == (60, 90, 2) and common._resting(st)


def test_the_first_page_refused_counts_no_round(engine, og_tmp, clock):
    ups = videos(40)
    folder = _done_folder(og_tmp, ups[:30])
    common.IncompleteMarker(folder).set("上次扫描被风控中断（测试）")
    before = common.IncompleteMarker(folder).text()
    with pytest.raises(RateLimitedError):
        engine(blocked_at(ups, 1), og_tmp, stop_on_existing=10)
    assert common.IncompleteMarker(folder).text() == before, "depth 0: no round, the marker as it was"
    # an incremental update blocked half-way writes no marker either (nothing was downloaded: no gap)
    common.IncompleteMarker(folder).clear()
    with pytest.raises(RateLimitedError):
        engine(blocked_at(videos(5, start=1_800_000_000) + ups, 1), og_tmp, stop_on_existing=10)
    assert not common.IncompleteMarker(folder).exists()


DNS = ("HTTPSConnectionPool(host='api.bilibili.com', port=443): Max retries exceeded with url: /x/space/wbi/arc/search "
       "(Caused by NameResolutionError(\"<urllib3.connection.HTTPSConnection object>: Failed to resolve "
       "'api.bilibili.com' ([Errno 11001] getaddrinfo failed)\"))")


def test_a_network_failure_is_no_risk_control(engine, og_tmp, store, monkeypatch):
    """No connection / DNS / time-out: not 「B站风控暂时拦截」, the kept visitor identity stays (no visitor.forget),
    kind is not rate_limited (no platform cooldown); the original text stays.  412 / -352 still renew it
    (test_refused_kept_identity_is_forgotten_and_retried_once_fresh)."""
    import requests

    keep_identity()
    forgets = []
    real_forget = visitor.forget
    monkeypatch.setattr(visitor, "forget", lambda *a, **k: forgets.append(a) or real_forget(*a, **k))
    for exc in (requests.exceptions.ConnectionError(DNS), requests.exceptions.ReadTimeout("Read timed out. (30)")):
        fake = Bili(videos(3))

        def fail(m, u, kw, exc=exc):
            raise exc
        fake.s.routes = [(k, fail if k in ("/x/space/wbi/arc/search", "/x/web-interface/card") else v)
                         for k, v in fake.s.routes]
        with pytest.raises(E.EngineError) as ei:
            engine(fake, og_tmp)
        err = ei.value
        assert err.kind != ErrorKind.RATE_LIMITED and "风控" not in str(err), str(err)
        assert type(exc).__name__ in str(err)
        assert len(fake.hits("/x/space/wbi/arc/search")) == 2, "retried once, never handed to the fallbacks"
        assert not fake.hits("/x/v2/medialist/resource/list") and not fake.hits("finger/spi")
        if isinstance(exc, requests.exceptions.ConnectionError):
            assert isinstance(err, E.NetworkDownError) and E.is_network_down(str(err))
            assert "getaddrinfo failed" in str(err)
        else:
            assert err.kind == ErrorKind.TRANSIENT and not E.is_network_down(str(err)), "a time-out is no outage"
    assert forgets == [] and (store / "bilibili.json").exists(), "the kept visitor identity stays"


def test_an_answer_that_is_not_json_stays_risk_control(engine, og_tmp):
    """(reviewer) requests' JSONDecodeError is an OSError too: an answer of B站 that is not JSON (an HTML block page)
    is risk control as in v0.11 - the next listing source takes over; every source refused = rate limited (not a
    transient failure that counts toward 「平台多次失败」)."""
    import requests

    class Html(FakeResponse):
        def json(self):
            raise requests.exceptions.JSONDecodeError("Expecting value", "<html>", 0)

    def html(m, u, kw):
        return Html(200, "<html>blocked</html>")
    fake = Bili(videos(5))
    fake.s.routes = [(k, html if k == "/x/space/wbi/arc/search" else v) for k, v in fake.s.routes]
    _, _, grabs = engine(fake, og_tmp)
    assert len(grabs) == 5 and fake.hits("/x/v2/medialist/resource/list"), "the next source listed"
    fake = Bili(videos(5))
    lists = ("/x/space/wbi/arc/search", "/x/v2/medialist/resource/list", "/x/series/recArchivesByKeywords")
    fake.s.routes = [(k, html if k in lists else v) for k, v in fake.s.routes]
    with pytest.raises(RateLimitedError):
        engine(fake, og_tmp)
    assert not BLE.net_failure(requests.exceptions.JSONDecodeError("x", "y", 0))
    assert not BLE.net_failure(requests.exceptions.HTTPError("HTTP 500"))
    assert BLE.net_failure(requests.exceptions.ConnectionError("x")) and BLE.net_failure(ConnectionResetError())
    assert BLE.net_failure(requests.exceptions.ReadTimeout("Read timed out."))


class _GenericRunner(FakeRunner):
    """FakeRunner for ``_generic`` (it sets yt-dlp's output template)."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.ydl = type("Ydl", (), {"params": {"outtmpl": {}}})()


TEXT_ID = "998134289197432852"


def _text_only() -> list[dict]:
    post = SITES.opus_posts("text", 1, pics=0)[0]
    post["id"] = TEXT_ID
    return [post]


@pytest.mark.parametrize("url", [f"https://www.bilibili.com/opus/{TEXT_ID}", f"https://t.bilibili.com/{TEXT_ID}",
                                 f"https://m.bilibili.com/dynamic/{TEXT_ID}"])
def test_a_text_only_post_is_a_warning_not_a_failure(monkeypatch, og_tmp, url):
    """v0.13: a 图文 / 动态 link is no longer handed to yt-dlp (v0.12: TEXT_POST_UNSUPPORTED); a text-only one says
    「这条图文没有图片」 and raises nothing (no retry, no 「平台多次失败」), nothing is written, yt-dlp is never
    asked."""
    class Runner(_GenericRunner):
        def download(self, u):
            raise AssertionError("yt-dlp must not be asked")
    fake = Bili([], opus=_text_only())
    monkeypatch.setattr(BLE, "make_session", lambda spec, headers=None: fake.s)
    monkeypatch.setattr(BLE.BilibiliEngine, "_runner",
                        lambda self, folder, playlistend=None, date_filter=False: Runner())
    em = FakeEm()
    BLE.BilibiliEngine().run(spec_for("bilibili", url, og_tmp, kind="single"), em)
    assert BLE.OPUS_TEXT_ONLY == "这条图文没有图片" and BLE.OPUS_TEXT_ONLY in em.text("warn")
    assert em.files == [] and not (og_tmp / "bilibili").exists()
    assert [c[2]["params"]["id"] for c in fake.hits("/x/polymer/web-dynamic/v1/detail")] == [TEXT_ID]


def test_old_columns_and_the_switch_keep_the_v012_answer(monkeypatch, og_tmp):
    """read/cv links still go to yt-dlp (UnsupportedError TEXT_POST_UNSUPPORTED when it finds no video), and so does
    every 图文 link with the diagnostics switch OG_BILI_OPUS=0 - not one 图文 request."""
    class Runner(_GenericRunner):
        def download(self, u):
            self.fail += 1
            self.last_error = f"Unsupported URL: {u}"
            return False
    fake = Bili([], opus=_text_only())
    monkeypatch.setattr(BLE, "make_session", lambda spec, headers=None: fake.s)
    monkeypatch.setattr(BLE.BilibiliEngine, "_runner",
                        lambda self, folder, playlistend=None, date_filter=False: Runner())
    urls = ["https://www.bilibili.com/read/cv12345678"]
    with pytest.raises(E.UnsupportedError) as ei:
        BLE.BilibiliEngine().run(spec_for("bilibili", urls[0], og_tmp, kind="single"), FakeEm())
    assert str(ei.value) == BLE.TEXT_POST_UNSUPPORTED == "B站 图文 / 专栏暂不支持下载，未下载任何内容"
    assert ei.value.kind == ErrorKind.UNSUPPORTED
    monkeypatch.setenv("OG_BILI_OPUS", "0")
    for url in (f"https://www.bilibili.com/opus/{TEXT_ID}", f"https://t.bilibili.com/{TEXT_ID}"):
        with pytest.raises(E.UnsupportedError):
            BLE.BilibiliEngine().run(spec_for("bilibili", url, og_tmp, kind="single"), FakeEm())
    assert not fake.hits("/x/polymer/web-dynamic/"), "the switch: no 图文 request at all"


def test_a_dynamic_that_shares_a_video_downloads_it_and_other_errors_stay(engine, monkeypatch, og_tmp):
    """v0.13: the video a 动态 shares goes through the single-video path into the UP主's folder (v0.12: yt-dlp put it
    under 「其他」); risk control on a 图文 link stays risk control; other links as before."""
    share = SITES.opus_posts("share", 1, pics=0)[0]
    share.update(id=TEXT_ID, kind="video", bvid="BV1TAmBYVEJr")
    fake = Bili([], opus=[share])
    _, em, grabs = engine(fake, og_tmp, url=f"https://t.bilibili.com/{TEXT_ID}", kind="single")
    assert grabs == ["https://www.bilibili.com/video/BV1TAmBYVEJr"]
    assert "这条动态分享了视频 BV1TAmBYVEJr" in em.text()
    assert (og_tmp / "bilibili" / UP_NAME).is_dir() and not (og_tmp / "bilibili" / "其他").exists()
    fake = Bili([], opus=[share], refuse={"opus_detail": 9})
    with pytest.raises(RateLimitedError) as ei:                 # risk control on a 图文 link stays risk control
        engine(fake, og_tmp, url=f"https://www.bilibili.com/opus/{TEXT_ID}", kind="single")
    assert "B站风控暂时拦截了图文请求" in str(ei.value)

    class Runner(_GenericRunner):
        def download(self, u):
            self.fail += 1
            self.last_error = "Unsupported URL: https://www.bilibili.com/festival/x"
            return False
    monkeypatch.setattr(BLE.BilibiliEngine, "_runner",
                        lambda self, folder, playlistend=None, date_filter=False: Runner())
    with pytest.raises(E.TransientError):                    # not a 图文 / 专栏 link: as before
        BLE.BilibiliEngine().run(spec_for("bilibili", "https://www.bilibili.com/festival/x", og_tmp, kind="single"),
                                 FakeEm())
    assert BLE.is_text_post("https://m.bilibili.com/opus/1") and not BLE.is_text_post("https://www.bilibili.com/video/BV1")
