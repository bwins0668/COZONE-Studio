"""v0.13 B站 图文 (G1): parsers, the .og_opus.txt ledger, the shared daily quota, the engine on a fake B站, and the
图文 phase's non-interference with the video listing (real worker, real Emitter / MediaDownloader, real scheduler
``_run`` / ``_finish``) - all offline.

* parsers on the three recorded answers (tests/fixtures/bilibili/opus_*.json, 2026-11-05, anonymous) and synthetic
  variants of them: MAJOR_TYPE_OPUS pics with live_url, MAJOR_TYPE_DRAW items, a forward and its original, a gone
  original, a shared video, 充电专属 (MAJOR_TYPE_BLOCKED / module_blocked), text only, 专栏, unknown kinds
* the engine (``test_bili_visitor.Bili``): videos first, then the 图文; nothing new = one list request; older 图文 by
  the run's cap and the day's quota, continued from the position; one refusal stops the backfill for the day; deleted /
  「只下视频」 / OG_BILI_OPUS=0 / dry run / 最多 N 条 / date range / retries by id / single links
* non-interference: a 404, a network drop, 取消 / 暂停 / the watchdog during the 图文 phase leave the video listing's
  .og_incomplete byte-identical; the next run retries only the unfinished 图文
"""
from __future__ import annotations

import copy
import io
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

import test_v012_e2e_sites as SITES
from cozone.core import errors as E
from cozone.core import scheduler as SM
from cozone.core import worker
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.router import classify
from cozone.engines import base, bili_opus, common
from cozone.engines import bilibili_engine as BLE
from test_bili_visitor import MID, UP_NAME, Bili
from test_bili_visitor import videos as bili_videos
from test_engine_parsers import FakeEm, FakeResponse, load, spec_for

FIX = Path(__file__).resolve().parent / "fixtures" / "bilibili"
UP = f"https://space.bilibili.com/{MID}"
OPUS_PAGE = f"https://space.bilibili.com/{MID}/upload/opus"
FEED, DETAIL = "/x/polymer/web-dynamic/v1/opus/feed/space", "/x/polymer/web-dynamic/v1/detail"
T0 = 1_800_000_000.0


def fixture(name: str):
    return load("bilibili", name)


# ====================================================================== parsers: the recorded answers
def test_the_recorded_feed_page_parses():
    page = bili_opus.parse_feed(fixture("opus_feed_page1"))
    raw = fixture("opus_feed_page1")
    assert page.ids == [str(it["opus_id"]) for it in raw["items"]] and len(page.ids) == 4
    assert [int(i) for i in page.ids] == sorted((int(i) for i in page.ids), reverse=True), "newest first, ids grow"
    assert page.has_more is True and page.offset == raw["offset"] == "600609012654080295"
    assert all(it["pub_time"] == "" and set(it["cover"]) >= {"url"} for it in raw["items"]), "no date, a cover only"


def test_the_recorded_detail_and_page_agree():
    d = bili_opus.parse_detail(fixture("opus_detail"))
    p = bili_opus.parse_page(fixture("opus_page_state"))
    assert (d.kind, d.id, d.mid, d.author, d.ts, d.day) == (bili_opus.PICS, "1265617486509768711", "528182630",
                                                             "叨叨冯聊音乐", 1793512934, "20261101")
    assert d.dyn_type == "DYNAMIC_TYPE_DRAW" and d.text.startswith("本周二，11月3日晚7:00")
    assert [(x.url, x.live) for x in d.pics] == [
        ("https://i0.hdslb.com/bfs/new_dyn/b9ed081a7ce7f39da65ab22c13621d9b528182630.png", "")], "http -> https"
    assert d.pics[0].size == int(1347.6533203125 * 1024)
    assert (p.kind, p.id, p.mid, p.author, p.ts) == (d.kind, d.id, d.mid, d.author, d.ts)
    assert [x.url for x in p.pics] == [x.url for x in d.pics] and p.text == d.text
    assert bili_opus.file_names(d) == [("i1.png", f"20261101_{d.id}_1.png", d.pics[0])]


def _detail(**major) -> dict:
    """The recorded detail with another ``module_dynamic.major`` (and item fields ``_type`` / ``_orig``)."""
    data = copy.deepcopy(fixture("opus_detail"))
    item = data["item"]
    if "_type" in major:
        item["type"] = major.pop("_type")
    if "_orig" in major:
        item["orig"] = major.pop("_orig")
    item["modules"]["module_dynamic"]["major"] = major or None
    return data


def _pics(*urls, live=()):
    return [{"url": u, "width": 10, "height": 10, "size": 1.0, "live_url": (live[i] if i < len(live) else None)}
            for i, u in enumerate(urls)]


def test_synthetic_variants_of_the_detail():
    live = bili_opus.parse_detail(_detail(type="MAJOR_TYPE_OPUS", opus={
        "pics": _pics("http://i0.hdslb.com/a.jpg", "//i0.hdslb.com/b.webp", live=("", "//x.bilivideo.com/b.mp4")),
        "summary": {"text": "实况"}, "title": "标题"}))
    assert live.kind == bili_opus.PICS and live.title == "标题" and live.text == "实况"
    assert [(x.url, x.live) for x in live.pics] == [("https://i0.hdslb.com/a.jpg", ""),
                                                    ("https://i0.hdslb.com/b.webp", "https://x.bilivideo.com/b.mp4")]
    assert [(c, n) for c, n, _ in bili_opus.file_names(live)] == [
        ("i1.jpg", f"20261101_{live.id}_1.jpg"), ("i2.webp", f"20261101_{live.id}_2.webp"),
        ("v2_live.mp4", f"20261101_{live.id}_2_live.mp4")]
    draw = bili_opus.parse_detail(_detail(type="MAJOR_TYPE_DRAW", draw={"items": [
        {"src": "http://i0.hdslb.com/bfs/album/x.png", "width": 1, "height": 1, "size": 2}]}))
    assert draw.kind == bili_opus.PICS and [x.url for x in draw.pics] == ["https://i0.hdslb.com/bfs/album/x.png"]
    assert draw.pics[0].size == 2048
    video = bili_opus.parse_detail(_detail(_type="DYNAMIC_TYPE_AV", type="MAJOR_TYPE_ARCHIVE", archive={
        "bvid": "BV1TAmBYVEJr", "jump_url": "//www.bilibili.com/video/BV1TAmBYVEJr/", "title": "开箱"}))
    assert (video.kind, video.bvid, video.title) == (bili_opus.VIDEO, "BV1TAmBYVEJr", "开箱")
    blocked = bili_opus.parse_detail(_detail(type="MAJOR_TYPE_BLOCKED", blocked={"hint_message": "upower专属动态"}))
    assert (blocked.kind, blocked.hint) == (bili_opus.BLOCKED, "upower专属动态")
    text = bili_opus.parse_detail(_detail(_type="DYNAMIC_TYPE_WORD", type="MAJOR_TYPE_OPUS",
                                          opus={"pics": [], "summary": {"text": "只有字"}}))
    assert (text.kind, text.text, text.pics) == (bili_opus.TEXT, "只有字", [])
    article = bili_opus.parse_detail(_detail(_type="DYNAMIC_TYPE_ARTICLE", type="MAJOR_TYPE_OPUS", opus={
        "pics": _pics("http://i0.hdslb.com/c.jpg"), "summary": {"text": "…"}}))
    assert article.kind == bili_opus.ARTICLE, "a 专栏-style 图文: its page has every picture"
    other = bili_opus.parse_detail(_detail(type="MAJOR_TYPE_LIVE_RCMD", live_rcmd={}))
    assert other.kind == bili_opus.OTHER
    orig = copy.deepcopy(fixture("opus_detail")["item"])
    orig["id_str"] = "777"
    orig["modules"]["module_author"].update(mid=2, name="原作者", pub_ts=1700000000)
    fwd = bili_opus.parse_detail(_detail(_type="DYNAMIC_TYPE_FORWARD", _orig=orig))
    assert fwd.kind == bili_opus.FORWARD and fwd.orig is not None
    assert (fwd.orig.kind, fwd.orig.id, fwd.orig.mid, fwd.orig.author) == (bili_opus.PICS, "777", "2", "原作者")
    gone = bili_opus.parse_detail(_detail(_type="DYNAMIC_TYPE_FORWARD", _orig={
        "id_str": "778", "type": "DYNAMIC_TYPE_NONE",
        "modules": {"module_dynamic": {"major": {"type": "MAJOR_TYPE_NONE", "none": {"tips": "源动态已被作者删除"}}}}}))
    assert (gone.orig.kind, gone.orig.hint) == (bili_opus.GONE, "源动态已被作者删除")
    plain = _detail()
    plain["item"]["orig"] = None                     # (a null ``orig`` is no forward)
    assert bili_opus.parse_detail(plain).kind == bili_opus.TEXT


def test_synthetic_variants_of_the_page_state():
    state = copy.deepcopy(fixture("opus_page_state"))
    mods = state["detail"]["modules"]
    content = next(m for m in mods if m["module_type"] == "MODULE_TYPE_CONTENT")["module_content"]
    content["paragraphs"].append({"para_type": 2, "pic": {"pics": [
        {"url": "http://i0.hdslb.com/d.jpg", "live_url": "http://x.bilivideo.com/d.mp4", "size": 3}]}})
    mods.insert(1, {"module_type": "MODULE_TYPE_TOP", "module_top": {"display": {"album": {"pics": [
        {"url": "http://i0.hdslb.com/top.jpg"}]}}}})
    op = bili_opus.parse_page(state)
    assert [x.url for x in op.pics] == ["https://i0.hdslb.com/top.jpg",
                                        "https://i0.hdslb.com/bfs/new_dyn/b9ed081a7ce7f39da65ab22c13621d9b528182630.png",
                                        "https://i0.hdslb.com/d.jpg"]
    assert op.pics[-1].live == "https://x.bilivideo.com/d.mp4" and op.kind == bili_opus.PICS
    blocked = copy.deepcopy(fixture("opus_page_state"))
    bm = blocked["detail"]["modules"]
    bm[1]["module_content"]["paragraphs"] = [p for p in bm[1]["module_content"]["paragraphs"] if not p.get("pic")]
    bm.append({"module_type": "MODULE_TYPE_BLOCKED", "module_blocked": {"hint_message": "仅粉丝可见"}})
    assert (bili_opus.parse_page(blocked).kind, bili_opus.parse_page(blocked).hint) == (bili_opus.BLOCKED, "仅粉丝可见")
    html = "<html><script>window.__INITIAL_STATE__=" + json.dumps(state) + ";(function(){})()</script></html>"
    assert bili_opus.page_state(html)["detail"]["id_str"] == "1265617486509768711"
    assert bili_opus.page_state("<html>window._riskdata_</html>") is None


@pytest.mark.parametrize("bad", [None, [], {}, {"items": None}, {"items": "x"}])
def test_answers_without_the_known_fields_are_parse_errors(bad):
    if bad != {"items": None}:                          # (v0.13 integration O1: null items = an empty list)
        with pytest.raises(bili_opus.ParseError):
            bili_opus.parse_feed(bad)
    with pytest.raises(bili_opus.ParseError):
        bili_opus.parse_detail(bad if bad != [] else {"item": {}})
    with pytest.raises(bili_opus.ParseError):
        bili_opus.parse_page(bad)
    assert bili_opus.parse_feed({"items": [{"opus_id": "x"}, {"opus_id": 12}], "has_more": True}).ids == ["12"]
    empty = bili_opus.parse_feed({"items": [], "has_more": True})
    assert (empty.ids, empty.has_more, empty.offset) == ([], False, "")


def test_link_ids():
    assert bili_opus.link_id("https://www.bilibili.com/opus/123?spm_id_from=x") == "123"
    assert bili_opus.link_id("https://t.bilibili.com/77") == "77"
    assert bili_opus.link_id("https://m.bilibili.com/dynamic/88") == "88"
    assert bili_opus.link_id("https://m.bilibili.com/opus/89") == "89"
    for other in ("https://space.bilibili.com/2/dynamic", "https://www.bilibili.com/read/cv1",
                  "https://www.bilibili.com/video/BV1xx411c7aa", "https://evil.example/opus/1", ""):
        assert bili_opus.link_id(other) == "", other


def test_the_file_names_are_what_the_library_and_the_viewer_understand():
    from cozone.core import library

    stem = "20261101_1265617486509768711"
    for name in (f"{stem}_1.jpg", f"{stem}_2_live.mp4", f"{stem}_12.png"):
        assert library.parse_stem(Path(name).stem) == ("20261101", "1265617486509768711"), name
        assert base.deleted_work_key(name) == stem
    cands = [p.name for p in library.caption_candidates(Path(f"{stem}_2.jpg"))]
    assert f"{stem}.txt" in cands, "the caption <date>_<id>.txt belongs to every picture of the 图文"
    assert library.kind_of(f"{stem}_2_live.mp4") == "video" and library.kind_of(f"{stem}_2.jpg") == "image"


# ====================================================================== the ledger
def _ledger_lines(folder: Path) -> list[str]:
    return (folder / bili_opus.LEDGER_FILE).read_text("utf-8").splitlines()


def test_the_ledger_records_and_judges_by_the_files_on_disk(og_tmp):
    folder = og_tmp / "up"
    folder.mkdir()
    led = bili_opus.Ledger(folder)
    led.add("11", "20260101_11", ["i1.jpg", "v1_live.mp4"])
    led.add("12", "20260102_12", [])                        # text only: nothing to fetch
    led.need_login("13", "20260103_13")
    assert led.failed("14") == 1 and led.failed("14") == 2
    assert _ledger_lines(folder) == ["11 20260101_11 i1.jpg v1_live.mp4", "12 20260102_12", "13 20260103_13 login",
                                     "14 ? 1", "14 ? 2"]
    led = bili_opus.Ledger(folder)                          # (read back: the last line of an id wins)
    assert not led.complete("11") and led.complete("12") and led.complete("13") and not led.complete("14")
    assert not led.complete("13", logged_in=True), "a run with the user's login tries it again"
    other = bili_opus.Ledger(folder, dry=True)
    other.need_login("13", "20260103_13", logged_in=True)
    assert other.complete("13", logged_in=True) and other.complete("13"), "refused to the login too: done"
    (folder / "20260101_11_1.jpg").write_bytes(b"x")
    assert not led.complete("11") and led.complete("11", videos=False), "the motion part is a video"
    (folder / "20260101_11_1_live.mp4").write_bytes(b"x")
    assert led.complete("11") and not led.complete("11", captions=True), "with captions on, its caption too"
    (folder / "20260101_11.txt").write_text("文案", "utf-8")
    assert led.complete("11", captions=True)
    assert led.pending() == ["14"] and led.pending(logged_in=True) == ["14", "13"]
    assert led.failed("14") == 3 and led.complete("14") and led.pending() == [], "given up after GIVE_UP_TRIES"
    assert bili_opus.GIVE_UP_TRIES == 3
    led.need_login("13", "20260103_13", logged_in=True)
    again = bili_opus.Ledger(folder)
    assert again.entries["13"] == ("20260103_13", [bili_opus.MEMBERS]) and again.pending(logged_in=True) == []


def test_a_deleted_opus_counts_as_complete(og_tmp):
    folder = og_tmp / "up"
    folder.mkdir()
    oid = "1100000000000000011"
    (folder / base.DELETED_FILE).write_text(f"20260101_{oid}_1.jpg\t2026-01-02 10:00\n", "utf-8")
    led = bili_opus.Ledger(folder)
    led.add(oid, f"20260101_{oid}", ["i1.jpg", "i2.jpg"])
    assert led.complete(oid, captions=True), "any file of the work recorded as deleted: the whole 图文, caption too"


def test_the_position_line_and_strict_shapes(og_tmp):
    folder = og_tmp / "up"
    folder.mkdir()
    (folder / bili_opus.LEDGER_FILE).write_text(
        "junk line\n11 20260101_11 i1.jpg\n12 ../../x i1.jpg\n13 20260101_13 ../a.jpg\n14 20260101_99 i1.jpg\n"
        "@ 5 x more\n@ - 11 more\n", "utf-8")
    led = bili_opus.Ledger(folder)
    assert set(led.entries) == {"11"}, "a hand-edited line can never point outside the folder"
    assert (led.cursor, led.top, led.end) == ("", "11", False)
    other = bili_opus.Ledger(folder)
    other.add("15", "20260105_15", ["i1.jpg"])              # (another task appends meanwhile)
    led.add("16", "20260106_16", [])
    led.save_position("16", "16", True)
    lines = _ledger_lines(folder)
    assert lines[-1] == "@ 16 16 end" and sum(ln.startswith("@") for ln in lines) == 1
    assert {ln.split()[0] for ln in lines[:-1]} == {"11", "15", "16"}
    again = bili_opus.Ledger(folder)
    assert (again.cursor, again.top, again.end) == ("16", "16", True)
    assert not [p for p in folder.iterdir() if p.suffix == ".tmp"]


def test_a_dry_run_writes_no_ledger(og_tmp):
    folder = og_tmp / "up"
    folder.mkdir()
    led = bili_opus.Ledger(folder, dry=True)
    led.add("11", "20260101_11", ["i1.jpg"])
    led.failed("12")
    led.save_position("11", "11", True)
    assert not (folder / bili_opus.LEDGER_FILE).exists() and "11" in led.entries and led.top == "11"
    nowhere = bili_opus.Ledger(og_tmp / "missing")
    nowhere.add("11", "20260101_11", ["i1.jpg"])
    assert not (og_tmp / "missing").exists()


# ====================================================================== the daily quota
class Clock:
    def __init__(self, t: float = T0):
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(bili_opus, "clock", c)
    return c


def test_the_quota_counts_a_day_stops_on_a_refusal_and_starts_over_the_next_day(og_tmp, clock, monkeypatch):
    q = bili_opus.Quota(og_tmp, limit=3)
    assert [q.take() for _ in range(5)] == [True, True, True, False, False]
    assert q.status() == {"day": common.day_str(T0), "used": 3, "stopped": False}
    clock.t += 86400
    assert q.take() and bili_opus.Quota(og_tmp, limit=3).status()["used"] == 1, "a new day (Asia/Shanghai)"
    q.stop()
    assert not q.take() and bili_opus.Quota(og_tmp, limit=99).status() == {
        "day": common.day_str(T0 + 86400), "used": 1, "stopped": True}, "one refusal: no more for the day"
    clock.t += 86400
    assert q.take()
    (og_tmp / bili_opus.QUOTA_FILE).write_text("{not json", "utf-8")
    assert q.take() and q.status()["used"] == 1, "a file that cannot be read is a fresh day"
    monkeypatch.setenv(bili_opus.ENV_DAY, "7")
    assert bili_opus.day_limit() == 7 and bili_opus.Quota(og_tmp).limit == 7
    monkeypatch.setenv(bili_opus.ENV_DAY, "junk")
    assert bili_opus.day_limit() == bili_opus.DAY_DEFAULT == 150


_TAKER = """
import sys, time
sys.path.insert(0, {root!r})
from cozone.engines import bili_opus
q = bili_opus.Quota({folder!r}, limit={limit})
while time.time() < {start}:
    time.sleep(0.005)
print(sum(q.take() for _ in range({n})))
"""


def test_the_quota_file_is_shared_by_worker_processes(og_tmp, child_env):
    """Six processes take 40 each from a day of 100 at the same moment: exactly 100 are granted (lock + atomic
    write), and the file says so."""
    start = time.time() + 2.0
    code = _TAKER.format(root=str(SITES.ROOT), folder=str(og_tmp), limit=100, n=40, start=start)
    procs = [subprocess.Popen([sys.executable, "-X", "utf8", "-c", code], env=child_env(og_tmp / "appdata"),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(6)]
    got = []
    for p in procs:
        out, err = p.communicate(timeout=120)
        assert p.returncode == 0, err.decode("utf-8", "replace")
        got.append(int(out.decode().strip()))
    assert sum(got) == 100 and json.loads((og_tmp / bili_opus.QUOTA_FILE).read_text("utf-8"))["used"] == 100, got


# ====================================================================== the engine on a fake B站
class _Runner:
    """yt-dlp's YtdlRunner: only the counters the engine reads."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.ok = self.skip = self.fail = self.capped = 0
        self.login_problem = False
        self.last_error = ""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def download(self, url):
        return False


def _grab_for(fake: Bili, pending: bool = False):
    """The engine's ``_grab`` for ``fake``'s uploads: writes ``<date>_<bvid>_<title>.mp4`` and reports it (``pending``:
    one more file is announced that never reports - a download still running)."""
    by = {v["bvid"]: v for v in fake.uploads}

    def grab(self, yr, url, playlistend=None):
        bvid = re.search(r"/video/([0-9A-Za-z]+)", url).group(1)
        v = by.get(bvid) or {"title": bvid, "pubdate": 0}
        path = yr.folder / f"{BLE._date(v['pubdate'])}_{bvid}_{BLE.safe_name(v['title'], 60)}.mp4"
        self.em.add_total(2 if pending else 1)
        if BLE.file_exists(path):
            self.em.file("skip", str(path), "已存在")
            yr.skip += 1
            return True
        if BLE.is_dry_run(self.spec):
            self.em.file("ok", str(path), "dry-run", dry_run=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"video " + bvid.encode())
            self.em.file("ok", str(path))
        yr.ok += 1
        return True
    return grab


class CutEm(FakeEm):
    """FakeEm that takes ``rate_cut`` too (C2)."""

    def __init__(self):
        super().__init__()
        self.cuts: list[str] = []

    def rate_cut(self, reason=""):
        self.cuts.append(str(reason))


@pytest.fixture
def bili(monkeypatch, fresh_appdata):
    """``bili(fake)``: the real engine on ``fake`` (the API and the picture host), videos by ``_grab_for``, pictures by
    the real MediaDownloader; a fresh %APPDATA% (the quota file) per test."""
    monkeypatch.setattr(BLE.time, "sleep", lambda s: None)
    monkeypatch.setattr(base, "_retry_sleep", lambda attempt, retry_after=None: None)

    def use(fake: Bili, pending: bool = False) -> Bili:
        fake.s.route("hdslb.com/bfs/archive/", fake._opus_media)          # (video covers)
        monkeypatch.setattr(BLE, "make_session", lambda spec, headers=None: fake.s)
        monkeypatch.setattr(BLE.BilibiliEngine, "_runner",
                            lambda self, folder, playlistend=None, date_filter=False: _Runner(folder))
        monkeypatch.setattr(BLE.BilibiliEngine, "_grab", _grab_for(fake, pending))
        return fake
    return use


def run(root, url: str = UP, em=None, cookies=None, **opts):
    em = em if em is not None else CutEm()
    r = classify(url)
    spec = spec_for("bilibili", r.url, root, kind=r.kind.value, **opts)
    spec.cookies = cookies
    BLE.BilibiliEngine().run(spec, em)
    return em


def folder_of(root: Path) -> Path:
    return Path(root) / "bilibili" / UP_NAME


def media(folder: Path) -> list[str]:
    return sorted(p.name for p in Path(folder).iterdir() if p.is_file() and not p.name.startswith(".")) \
        if Path(folder).exists() else []


def stem(post: dict) -> str:
    return f"{common.day_str(post['pubdate'])}_{post['id']}"


def feeds(fake: Bili) -> list[str]:
    return [str(c[2]["params"].get("offset") or "") for c in fake.hits(FEED)]


def details(fake: Bili) -> list[str]:
    return [str(c[2]["params"]["id"]) for c in fake.hits(DETAIL)]


def route(fake: Bili, part: str):
    return next(v for k, v in fake.s.routes if k == part)


def set_route(fake: Bili, part: str, responder) -> None:
    fake.s.routes = [(k, responder if k == part else v) for k, v in fake.s.routes]


def refuse_nth(fake: Bili, part: str, n: int) -> None:
    """The ``n``-th request of ``part`` and every later one are refused (412)."""
    real, seen = route(fake, part), [0]

    def answer(m, u, kw):
        seen[0] += 1
        if seen[0] >= n:
            return FakeResponse(412, body={"code": -412, "message": "request was banned"})
        return real(m, u, kw)
    set_route(fake, part, answer)


def test_the_videos_come_first_then_the_opus(bili, og_tmp):
    posts = SITES.opus_posts("e1", 3, pics=2, live=1)
    fake = bili(Bili(bili_videos(3), opus=posts))
    em = run(og_tmp, stop_on_existing=10)
    calls = [c[1] for c in fake.s.calls]
    assert max(i for i, u in enumerate(calls) if "/x/space/wbi/arc/search" in u) < \
        min(i for i, u in enumerate(calls) if "/x/polymer/web-dynamic/" in u), "the video listing first"
    oks = [Path(p).name for s, p, _ in em.files if s == "ok"]
    assert all("_BV" in n for n in oks[:3]) and not any("_BV" in n for n in oks[3:]), "every video before the 图文"
    folder = folder_of(og_tmp)
    want = sorted(n for p in posts for n in (f"{stem(p)}_1.jpg", f"{stem(p)}_2.jpg", f"{stem(p)}_2_live.mp4",
                                             f"{stem(p)}.txt"))
    assert [n for n in media(folder) if "_BV" not in n] == want
    led = bili_opus.Ledger(folder)
    assert set(led.entries) == {p["id"] for p in posts}
    assert (led.cursor, led.top, led.end) == (posts[-1]["id"], posts[0]["id"], True)
    cap = (folder / f"{stem(posts[0])}.txt").read_text("utf-8")
    assert f"链接: https://www.bilibili.com/opus/{posts[0]['id']}" in cap and posts[0]["text"] in cap
    assert f"作者: {UP_NAME}" in cap
    assert "图文：本次 3 篇" in em.text() and not common.IncompleteMarker(folder).exists()
    assert em.cuts == [] and em.incomplete == [] and em.fail == 0


def test_a_refused_video_part_asks_for_no_opus(bili, og_tmp):
    fake = bili(Bili(bili_videos(3), refuse={"arc": 9, "medialist": 9, "rec": 9}, opus=SITES.opus_posts("e2", 3)))
    with pytest.raises(E.RateLimitedError):
        run(og_tmp, stop_on_existing=10)
    assert not fake.hits("/x/polymer/web-dynamic/"), "the 图文 wait until the video part ends complete"


def test_an_update_with_nothing_new_costs_one_list_request(bili, og_tmp):
    posts = SITES.opus_posts("e3", 5)
    bili(Bili(bili_videos(3), opus=posts))
    run(og_tmp, stop_on_existing=10)
    fake = bili(Bili(bili_videos(3), opus=posts))
    em = run(og_tmp, stop_on_existing=10)
    assert feeds(fake) == [""] and details(fake) == []
    assert not [f for f in em.files if f[0] == "ok"] and "图文：本次" not in em.text()
    new = SITES.opus_posts("e3", 1, start=5)
    fake = bili(Bili(bili_videos(3), opus=new + posts))
    em = run(og_tmp, stop_on_existing=10)
    assert feeds(fake) == [""] and details(fake) == [new[0]["id"]], "a new 图文 on top: one detail request"
    assert "图文：本次 1 篇（新 1 篇）" in em.text()


def test_a_first_run_without_any_budget_lists_one_page_and_records_the_top(bili, og_tmp, monkeypatch, clock):
    """v0.13 integration O4: the day's quota is used up before an UP主's first 图文 run - one list request (no quota
    unit) and the top of his newest page is recorded, no detail; a 图文 he posts after that is new at once (also while
    the quota stays used up); the page's own 图文 come the next day as older ones, newest first."""
    monkeypatch.setenv(bili_opus.ENV_DAY, "0")
    posts = SITES.opus_posts("e3b", 3, pics=1)
    fake = bili(Bili(bili_videos(1), opus=posts))
    em = run(og_tmp, stop_on_existing=10)
    assert feeds(fake) == [""] and details(fake) == [] and bili_opus.Quota().status()["used"] == 0
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert (led.cursor, led.top, led.end, led.entries) == ("", posts[0]["id"], False, {})
    # (v0.13 final review: the day's quota is shared first come first served - the line never promises 「明天」)
    day = BLE.OPUS_DAY_USED.format(limit=0) + "：" + BLE.OPUS_NO_BUDGET.format(when="以后")
    assert day == ("今天所有 B站 任务共用的补图文额度（每天 0 篇）已用完："
                   "这个 UP主 以前的图文以后开始补，新发的图文照常下载")
    assert day in em.text() and "图文还有更早的" not in em.text() and "明天" not in em.text()
    new = SITES.opus_posts("e3b", 1, start=3, pics=1)
    fake = bili(Bili(bili_videos(1), opus=new + posts))
    em = run(og_tmp, stop_on_existing=10)               # (the same day: the quota is still used up)
    assert feeds(fake) == [""] and details(fake) == [new[0]["id"]], "new from the first update on"
    assert f"{stem(new[0])}_1.jpg" in media(folder_of(og_tmp)) and "图文：本次 1 篇（新 1 篇）" in em.text()
    monkeypatch.delenv(bili_opus.ENV_DAY)
    clock.t += 86400
    fake = bili(Bili(bili_videos(1), opus=new + posts))
    run(og_tmp, stop_on_existing=10)
    assert details(fake) == [p["id"] for p in posts], "the newest page's 图文 as older ones, newest first"
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert led.end and led.top == new[0]["id"] and bili_opus.Quota().status()["used"] == 3


def test_an_up_without_opus_is_looked_at_again(bili, og_tmp):
    fake = bili(Bili(bili_videos(1)))
    run(og_tmp, stop_on_existing=10)
    assert feeds(fake) == [""] and not (folder_of(og_tmp) / bili_opus.LEDGER_FILE).exists()
    posts = SITES.opus_posts("later", 2)
    fake = bili(Bili(bili_videos(1), opus=posts))
    run(og_tmp, stop_on_existing=10)
    assert details(fake) == [p["id"] for p in posts], "the first 图文 come later"


def test_older_opus_come_by_the_run_cap_then_from_the_position(bili, og_tmp):
    posts = SITES.opus_posts("e4", 45, pics=1)
    fake = bili(Bili(bili_videos(2), opus=posts))
    em = run(og_tmp, stop_on_existing=10)          # an update (「只补新内容」): at most RUN_DEFAULT older 图文
    assert bili_opus.RUN_DEFAULT == 30
    assert details(fake) == [p["id"] for p in posts[:30]] and feeds(fake) == ["", posts[19]["id"]]
    assert BLE.OPUS_LATER.format(when="下次更新", n=30) == "图文还有更早的，下次更新接着补（已补 30 篇）"
    assert BLE.OPUS_LATER.format(when="下次更新", n=30) in em.text()
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert (led.cursor, led.top, led.end) == (posts[29]["id"], posts[0]["id"], False)
    fake = bili(Bili(bili_videos(2), opus=posts))
    em = run(og_tmp, stop_on_existing=10)
    assert feeds(fake) == ["", posts[29]["id"]], "the top for new ones, then from the position"
    assert details(fake) == [p["id"] for p in posts[30:]] and "图文还有更早的" not in em.text()
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert (led.cursor, led.end) == (posts[-1]["id"], True)
    fake = bili(Bili(bili_videos(2), opus=posts))
    run(og_tmp, stop_on_existing=10)
    assert feeds(fake) == [""] and details(fake) == [], "the list's end was reached: no more paging"
    assert len([n for n in media(folder_of(og_tmp)) if n.endswith("_1.jpg")]) == 45


def test_the_day_quota_is_shared_and_starts_over_the_next_day(bili, og_tmp, clock, monkeypatch):
    monkeypatch.setenv(bili_opus.ENV_DAY, "25")
    posts = SITES.opus_posts("e5", 45, pics=1)
    fake = bili(Bili(bili_videos(1), opus=posts))
    em = run(og_tmp, stop_on_existing=10)
    later = BLE.OPUS_DAY_USED.format(limit=25) + "：" + BLE.OPUS_LATER.format(when="以后", n=25)
    assert later == "今天所有 B站 任务共用的补图文额度（每天 25 篇）已用完：图文还有更早的，以后接着补（已补 25 篇）"
    assert len(details(fake)) == 25 and later in em.text()
    fake = bili(Bili(bili_videos(1), opus=posts))
    em = run(og_tmp)                                # a one-off task asking for everything: the day is used up
    assert details(fake) == [] and feeds(fake) == [""] and later in em.text()
    clock.t += 86400
    fake = bili(Bili(bili_videos(1), opus=posts))
    run(og_tmp)                                     # (no run cap: the rest of the new day)
    assert details(fake) == [p["id"] for p in posts[25:]] and bili_opus.Ledger(folder_of(og_tmp)).end
    assert bili_opus.Quota().status()["used"] == 20


def test_one_refusal_stops_the_backfill_for_the_day_new_opus_still_come(bili, og_tmp, clock):
    posts = SITES.opus_posts("e6", 40, pics=1)
    fake = bili(Bili(bili_videos(1), opus=posts))
    refuse_nth(fake, DETAIL, 3)
    em = run(og_tmp, stop_on_existing=10)
    assert details(fake) == [p["id"] for p in posts[:3]], "a refusal is not asked again"
    assert len(em.cuts) == 1 and "B站图文被风控截断" in em.cuts[0], "B站 cools down (rate_cut)"
    warn = em.text("warn")
    assert "B站风控拦截了图文请求" in warn and "视频照常" in warn and "今天不再补更早的图文" in warn
    assert bili_opus.Quota().status()["stopped"] and em.incomplete == [], "the video part stays complete"
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert set(led.entries) == {posts[0]["id"], posts[1]["id"]} and led.cursor == posts[1]["id"]
    new = SITES.opus_posts("e6", 1, start=40, pics=1)
    fake = bili(Bili(bili_videos(1), opus=new + posts))
    em = run(og_tmp, stop_on_existing=10)           # later that day
    assert details(fake) == [new[0]["id"]] and feeds(fake) == [""], "a new 图文 still comes, no older one"
    assert em.cuts == [] and BLE.OPUS_DAY_STOPPED + "：" + BLE.OPUS_LATER.format(when="以后", n=3) in em.text()
    clock.t += 86400
    fake = bili(Bili(bili_videos(1), opus=new + posts))
    run(og_tmp, stop_on_existing=10)
    assert details(fake) == [p["id"] for p in posts[2:32]], "the next day: on from the position, by the run's cap"


def test_deleted_opus_are_not_asked_again(bili, og_tmp):
    import os

    posts = SITES.opus_posts("e7", 3, pics=2)
    bili(Bili(bili_videos(1), opus=posts))
    run(og_tmp, stop_on_existing=10)
    folder, s = folder_of(og_tmp), stem(posts[1])
    trash = og_tmp / "recycle"
    trash.mkdir()
    for n in (f"{s}_1.jpg", f"{s}_2.jpg", f"{s}.txt"):
        os.replace(folder / n, trash / n)              # (to the recycle bin, as core.trash records it)
    (folder / base.DELETED_FILE).write_text(f"{s}_1.jpg\t2026-01-01 10:00\n{s}_2.jpg\t2026-01-01 10:00\n", "utf-8")
    fake = bili(Bili(bili_videos(1), opus=posts))
    run(og_tmp)                                     # 「只补新内容」 off: every 图文 of the list looked at
    assert details(fake) == [] and not (folder / f"{s}_1.jpg").exists()
    os.replace(folder / bili_opus.LEDGER_FILE, trash / bili_opus.LEDGER_FILE)
    fake = bili(Bili(bili_videos(1), opus=posts))
    em = run(og_tmp)                                # (the ledger lost: asked again, and still not downloaded)
    assert sorted(details(fake)) == sorted(p["id"] for p in posts) and not (folder / f"{s}_1.jpg").exists()
    assert not [f for f in em.files if f[0] == "ok"]


def test_videos_only_and_the_switch_send_no_opus_request(bili, og_tmp, monkeypatch):
    fake = bili(Bili(bili_videos(2), opus=SITES.opus_posts("e8", 3)))
    run(og_tmp, images=False, stop_on_existing=10)   # 「只下视频」 (a subscription's own download choice)
    assert not fake.hits("/x/polymer/web-dynamic/") and len(media(folder_of(og_tmp))) == 2
    monkeypatch.setenv(bili_opus.ENV_SWITCH, "0")
    fake = bili(Bili(bili_videos(2), opus=SITES.opus_posts("e8", 3)))
    run(og_tmp, stop_on_existing=10)
    em = run(og_tmp, url=OPUS_PAGE)
    assert "图文下载已关闭（诊断开关 OG_BILI_OPUS=0）" in em.text("warn")
    assert not fake.hits("/x/polymer/web-dynamic/") and not (folder_of(og_tmp) / bili_opus.LEDGER_FILE).exists()


def test_images_only_gets_the_covers_and_the_opus_stills(bili, og_tmp):
    bili(Bili(bili_videos(2), opus=SITES.opus_posts("e9", 2, pics=2, live=1)))
    run(og_tmp, videos=False, stop_on_existing=10)
    names = media(folder_of(og_tmp))
    covers = [n for n in names if "_BV" in n]
    assert len(covers) == 2 and all(n.endswith(".jpg") for n in covers), "the video covers, as before"
    assert not [n for n in names if n.endswith(".mp4")], "a live photo's motion part is a video"
    assert len([n for n in names if re.fullmatch(r"\d{8}_\d+_\d\.jpg", n)]) == 4


def test_a_dry_run_writes_nothing_and_counts_the_quota(bili, og_tmp, monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", True)      # (what the worker sets for a dry run)
    posts = SITES.opus_posts("e10", 4)
    fake = bili(Bili(bili_videos(1), opus=posts))
    em = run(og_tmp, dry_run=True, stop_on_existing=10)
    assert not (og_tmp / "bilibili").exists(), "no folder, no file, no .og_opus.txt"
    planned = [Path(p).name for p in em.dry_runs if "_BV" not in p]
    assert sorted(planned) == sorted(f"{stem(p)}_{k}.jpg" for p in posts for k in (1, 2))
    assert len(details(fake)) == 4 and bili_opus.Quota().status()["used"] == 4, "a dry run's details count"


def test_max_n_and_a_date_range_limit_the_opus_too(bili, og_tmp):
    posts = SITES.opus_posts("e11", 8, pics=1)
    bili(Bili(bili_videos(1), opus=posts))
    run(og_tmp, max_items=2, stop_on_existing=10)
    led = bili_opus.Ledger(folder_of(og_tmp))
    assert set(led.entries) == {posts[0]["id"], posts[1]["id"]}, "最多 N 条: the newest N 图文"
    # (v0.13 integration O4: its newest 图文 is on record - new ones are free -, the backfill position stays)
    assert (led.cursor, led.top, led.end) == ("", posts[0]["id"], False), "a limited run moves no backfill position"
    days = [common.day_str(p["pubdate"]) for p in posts]
    fake = bili(Bili(bili_videos(1), opus=posts))
    run(og_tmp, date_from=days[5], date_to=days[3])
    assert details(fake) == [p["id"] for p in posts[2:]], "the list has no dates: the details tell them"
    got = set(bili_opus.Ledger(folder_of(og_tmp)).entries)
    assert got == {p["id"] for p in posts[:2] + posts[3:6]}
    assert len([n for n in media(folder_of(og_tmp)) if n.endswith("_1.jpg")]) == 5


def test_a_limited_subscriptions_new_opus_are_not_held_by_the_quota(bili, og_tmp):
    """「最多 N 条」 (a subscription's own setting) records no position: a 图文 newer than every one on record is new
    all the same - it comes also when a refusal stopped the older 图文 for the day."""
    posts = SITES.opus_posts("e11b", 6, pics=1)
    bili(Bili(bili_videos(1), opus=posts))
    run(og_tmp, max_items=3, stop_on_existing=10)
    bili_opus.Quota().stop()                         # (another task's 图文 were refused today)
    new = SITES.opus_posts("e11b", 1, start=6, pics=1)
    fake = bili(Bili(bili_videos(1), opus=new + posts))
    em = run(og_tmp, max_items=3, stop_on_existing=10)
    assert details(fake) == [new[0]["id"]] and f"{stem(new[0])}_1.jpg" in media(folder_of(og_tmp))
    assert "图文：本次 1 篇（新 1 篇）" in em.text() and "图文还有更早的" not in em.text()


def test_a_detail_that_fails_for_every_post_is_bilibilis_trouble(bili, og_tmp):
    """Every detail of a run answers an error code (B站 changed something): after GIVE_UP_TRIES of them the run stops
    with the one warning instead of giving up 图文 after 图文; once B站 answers again, every one of them comes."""
    posts = SITES.opus_posts("e13b", 10, pics=1)
    fake = bili(Bili(bili_videos(1), opus=posts))
    set_route(fake, DETAIL, lambda m, u, kw: FakeResponse(200, body={"code": -400, "message": "请求错误"}))
    em = run(og_tmp, stop_on_existing=10)
    # (v0.13 final review: nothing on record yet - the probe asks a listed 图文 the run did not ask yet)
    assert details(fake) == [p["id"] for p in posts[:bili_opus.GIVE_UP_TRIES + 1]]
    warns = [m for lv, m in em.logs if lv == "warn" and m.startswith("图文获取失败（")]
    assert len(warns) == 1 and "请求错误" in warns[0] and em.cuts == [] and em.incomplete == []
    fake = bili(Bili(bili_videos(1), opus=posts))
    run(og_tmp, stop_on_existing=10)
    assert sorted(details(fake)) == sorted(p["id"] for p in posts), "B站 answers again: all of them, none given up"
    assert len([n for n in media(folder_of(og_tmp)) if n.endswith("_1.jpg")]) == 10


def test_a_cursor_that_comes_back_never_loops(bili, og_tmp, monkeypatch):
    """A broken 图文 list (has_more, but a cursor seen before): the walk ends - the pages are cached, so a loop would
    spin without a single request."""
    calls: list[str] = []
    real = BLE._OpusPhase.page

    def page(self, offset, n):
        calls.append(offset)
        assert len(calls) < 50, "the walk loops"
        return real(self, offset, n)
    monkeypatch.setattr(BLE._OpusPhase, "page", page)
    old = SITES.opus_posts("e20", 2, pics=1)
    bili(Bili(bili_videos(1), opus=old))
    run(og_tmp, stop_on_existing=10)                 # (a top on record: the next run looks for new ones first)
    new = SITES.opus_posts("e20", 2, start=2, pics=1)
    same = {"items": [{"opus_id": p["id"]} for p in new], "has_more": True, "offset": new[-1]["id"]}
    fake = bili(Bili(bili_videos(1), opus=new + old))
    set_route(fake, FEED, lambda m, u, kw: FakeResponse(200, body={"code": 0, "data": same}))
    calls.clear()
    em = run(og_tmp, stop_on_existing=10)
    assert len(calls) < 5 and "the walk loops" not in em.text("warn")
    assert sorted(details(fake)) == sorted(p["id"] for p in new)
    ring = SITES.opus_posts("e21", 3, pics=1)          # the older 图文: "" -> A -> B -> A ...
    pages = {"": (ring[0], "1"), "1": (ring[1], "2"), "2": (ring[2], "1")}

    def cycle(m, u, kw):
        item, nxt = pages[str(kw["params"].get("offset") or "")]
        return FakeResponse(200, body={"code": 0, "data": {"items": [{"opus_id": item["id"]}], "has_more": True,
                                                           "offset": nxt}})
    fake = bili(Bili(bili_videos(1), opus=ring))
    set_route(fake, FEED, cycle)
    calls.clear()
    em = run(og_tmp / "ring", stop_on_existing=10)
    assert len(calls) < 5 and "the walk loops" not in em.text("warn") and len(details(fake)) == 3


def test_an_unfinished_opus_is_retried_by_id(bili, og_tmp):
    posts = SITES.opus_posts("e12", 3, pics=2)
    good = posts[1]["pics"][1]["url"]
    posts[1]["pics"][1]["url"] = good.replace("/new_dyn/", "/new_dyn/gone/")
    bili(Bili(bili_videos(1), opus=posts))
    em = run(og_tmp, stop_on_existing=10)
    assert [Path(p).name for s, p, _ in em.files if s == "fail"] == [f"{stem(posts[1])}_2.jpg"]
    assert em.incomplete == [] and not common.IncompleteMarker(folder_of(og_tmp)).exists()
    posts[1]["pics"][1]["url"] = good
    fake = bili(Bili(bili_videos(1), opus=posts))
    em = run(og_tmp, stop_on_existing=10)
    assert feeds(fake) == [""] and details(fake) == [posts[1]["id"]], "only that 图文, by its id"
    assert [Path(p).name for s, p, _ in em.files if s == "ok"] == [f"{stem(posts[1])}_2.jpg"]
    assert "图文：本次 1 篇（重试 1 篇）" in em.text()
    assert bili_opus.Quota().status()["used"] == 3 + 1, "a retry by id counts in the day's quota"


def test_a_detail_that_keeps_failing_is_given_up(bili, og_tmp):
    posts = SITES.opus_posts("e13", 2, pics=1)
    gone = posts[0]["id"]

    def make() -> Bili:
        fake = bili(Bili(bili_videos(1), opus=posts))
        real = route(fake, DETAIL)

        def answer(m, u, kw):
            if str(kw["params"]["id"]) == gone:
                return FakeResponse(200, body={"code": 4101131, "message": "加载错误，请稍后再试"})
            return real(m, u, kw)
        set_route(fake, DETAIL, answer)
        return fake
    make()
    run(og_tmp, stop_on_existing=10)
    for k in range(2):
        fake = make()
        em = run(og_tmp, stop_on_existing=10)
        # (v0.13 integration O3: the only detail of the run failed - the newest 图文 on record is asked once more, it
        # answers, so the failure is that 图文's own and counts)
        assert details(fake) == [gone, posts[1]["id"]]
        assert (BLE.OPUS_GIVEN_UP_DETAILS.format(n=1) in em.text("warn")) == (k == 1), "said once, when given up"
    fake = make()
    run(og_tmp, stop_on_existing=10)
    assert details(fake) == [], f"given up after {bili_opus.GIVE_UP_TRIES} tries"


def test_a_post_that_needs_a_login(bili, og_tmp):
    posts = SITES.opus_posts("e14", 2, pics=1)
    posts[0]["kind"] = "blocked"
    bili(Bili(bili_videos(1), opus=posts))
    em = run(og_tmp, stop_on_existing=10)
    assert "有 1 篇图文是充电专属 / 仅粉丝可见，需要登录 B站 才能下载" in em.text("warn")
    assert f"{posts[0]['id']} {stem(posts[0])} login" in _ledger_lines(folder_of(og_tmp))
    fake = bili(Bili(bili_videos(1), opus=posts))
    em = run(og_tmp, stop_on_existing=10)
    assert details(fake) == [] and "充电专属" not in em.text(), "not asked again without a login"
    cookies = og_tmp / "c.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n", "utf-8")
    fake = bili(Bili(bili_videos(1), opus=posts))
    em = run(og_tmp, cookies={"file": str(cookies)}, stop_on_existing=10)
    assert details(fake) == [posts[0]["id"]], "a run with the user's login tries it again"
    assert "有 1 篇图文是充电专属 / 仅粉丝可见，" + BLE.OPUS_MEMBERS in em.text("warn")
    assert bili_opus.Ledger(folder_of(og_tmp)).entries[posts[0]["id"]] == (stem(posts[0]), [bili_opus.MEMBERS])
    for cookie in ({"file": str(cookies)}, None):
        fake = bili(Bili(bili_videos(1), opus=posts))
        em = run(og_tmp, cookies=cookie, stop_on_existing=10)
        assert details(fake) == [] and "充电专属" not in em.text(), "refused to the login too: never asked again"


def test_posts_refused_to_the_login_too_do_not_eat_the_backfill(bili, og_tmp):
    """With the user's login, 图文 that B站 still refuses (充电专属 of an UP the account does not charge) are not
    retried on every update: the next updates go on with the older 图文."""
    posts = SITES.opus_posts("e14b", 35, pics=1)
    for p in posts[:32]:
        p["kind"] = "blocked"
    cookies = og_tmp / "c.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n", "utf-8")
    fake = bili(Bili(bili_videos(1), opus=posts))
    run(og_tmp, cookies={"file": str(cookies)}, stop_on_existing=10)
    assert details(fake) == [p["id"] for p in posts[:30]]
    fake = bili(Bili(bili_videos(1), opus=posts))
    run(og_tmp, cookies={"file": str(cookies)}, stop_on_existing=10)
    assert details(fake) == [p["id"] for p in posts[30:]], "on from the position, nothing asked twice"
    assert bili_opus.Quota().status()["used"] == 35 and bili_opus.Ledger(folder_of(og_tmp)).end


def _raise(exc):
    def answer(m, u, kw):
        raise exc
    return answer


def test_a_changed_answer_is_one_warning_and_the_videos_stay_done(bili, og_tmp):
    import requests

    answers = (lambda m, u, kw: FakeResponse(200, body={"code": 0, "data": {"cards": []}}),
               lambda m, u, kw: FakeResponse(404, ""),
               _raise(requests.exceptions.ReadTimeout("Read timed out. (read timeout=5)")))
    for i, answer in enumerate(answers):
        root = og_tmp / f"r{i}"
        fake = bili(Bili(bili_videos(2), opus=SITES.opus_posts("e15", 2)))
        set_route(fake, FEED, answer)
        em = run(root, stop_on_existing=10)
        warns = [m for lv, m in em.logs if lv == "warn" and m.startswith("图文获取失败（")]
        assert len(warns) == 1 and warns[0].endswith("），本次跳过图文，视频照常"), em.text("warn")
        assert len(media(folder_of(root))) == 2 and em.cuts == [] and em.incomplete == [] and fake.hits(DETAIL) == []
    fake = bili(Bili(bili_videos(2), opus=SITES.opus_posts("e15", 2)))
    set_route(fake, FEED, _raise(requests.exceptions.ConnectionError(
        "Failed to resolve 'api.bilibili.com' ([Errno 11001] getaddrinfo failed)")))
    with pytest.raises(E.NetworkDownError):
        run(og_tmp / "net", stop_on_existing=10)      # (this machine's network: the task waits for it)


def test_the_opus_page_downloads_the_opus_only(bili, og_tmp):
    posts = SITES.opus_posts("e16", 45, pics=1)
    fake = bili(Bili(bili_videos(3), opus=posts))
    run(og_tmp, url=OPUS_PAGE, stop_on_existing=10)
    assert not fake.hits("/x/space/wbi/arc/search") and not fake.hits("medialist") and not fake.hits("recArchives")
    assert fake.hits(f"space.bilibili.com/{MID}/upload/opus"), "the 图文 page is what a browser opens"
    assert len(details(fake)) == 45, "a one-off task for the 图文: the rest of the day's quota, not the run's cap"
    assert not [n for n in media(folder_of(og_tmp)) if "_BV" in n]
    bili(Bili(bili_videos(3), opus=posts, refuse={"opus_feed": 9}))
    with pytest.raises(E.RateLimitedError) as ei:
        run(og_tmp / "b", url=OPUS_PAGE)
    assert "B站风控暂时拦截了图文列表请求" in str(ei.value)


def test_an_opus_page_without_any_opus_says_so(bili, og_tmp):
    fake = bili(Bili(bili_videos(2)))
    em = run(og_tmp, url=OPUS_PAGE, stop_on_existing=10)
    assert "没有找到任何图文" in em.text("warn") and feeds(fake) == [""] and not fake.hits("/x/space/wbi/arc/search")
    fake = bili(Bili(bili_videos(2)))
    em = run(og_tmp, stop_on_existing=10)
    assert feeds(fake) == [""] and "没有找到任何图文" not in em.text(), "the works page: its videos say enough"


# ---------------------------------------------------------------- single 图文 / 动态 links
def test_a_single_opus_link(bili, og_tmp):
    posts = SITES.opus_posts("e17", 1, pics=2, live=1)
    fake = bili(Bili([], opus=posts))
    oid, s = posts[0]["id"], stem(posts[0])
    run(og_tmp, url=f"https://www.bilibili.com/opus/{oid}")
    assert media(folder_of(og_tmp)) == sorted([f"{s}_1.jpg", f"{s}_2.jpg", f"{s}_2_live.mp4", f"{s}.txt"])
    assert details(fake) == [oid] and not fake.hits(FEED)
    assert bili_opus.Ledger(folder_of(og_tmp)).complete(oid, captions=True), "a later profile run asks nothing"


def test_a_forward_brings_the_original_into_its_authors_folder(bili, og_tmp):
    orig = SITES.opus_posts("orig", 1, pics=2)[0]
    fwd = SITES.opus_posts("fwd", 1, pics=0)[0]
    fwd.update(kind="forward", orig=orig["id"])
    fake = bili(Bili([], opus={MID: [fwd], "2": [orig]}, names={"2": "原作者"}))
    em = run(og_tmp, url=f"https://t.bilibili.com/{fwd['id']}")
    s = stem(orig)
    assert media(og_tmp / "bilibili" / "原作者") == sorted([f"{s}_1.jpg", f"{s}_2.jpg", f"{s}.txt"])
    assert not folder_of(og_tmp).exists() and details(fake) == [fwd["id"]], "the original comes with the forward"
    assert f"转发的动态：下载原作 {orig['id']}（原作者）" in em.text()
    gone = SITES.opus_posts("fwd2", 1, pics=0)[0]
    gone.update(kind="forward", orig="1")
    bili(Bili([], opus=[gone]))
    em = run(og_tmp / "g", url=f"https://t.bilibili.com/{gone['id']}")
    assert "这条动态转发的原作已删除或不可见（源动态已被作者删除）" in em.text("warn")


def test_carried_along_works_the_user_deleted_stay_deleted(bili, og_tmp):
    """C4 in a single task (IGNORE_DELETED on, as the worker sets it): the original of a forward and the video a 动态
    shares are not downloaded when they were deleted before; their records stay byte-identical, the note is logged
    once per task, nothing is revived."""
    orig = SITES.opus_posts("orig2", 1, pics=2)[0]
    fwd = SITES.opus_posts("fwd3", 1, pics=0)[0]
    fwd.update(kind="forward", orig=orig["id"])
    vid = bili_videos(1)[0]
    share = SITES.opus_posts("share2", 1, pics=0)[0]
    share.update(kind="video", bvid=vid["bvid"])
    odir, udir = og_tmp / "bilibili" / "原作者", folder_of(og_tmp)
    odir.mkdir(parents=True)
    udir.mkdir(parents=True)
    (odir / base.DELETED_FILE).write_text(f"{stem(orig)}_1.jpg\t2026-01-01 10:00\n", "utf-8")
    vname = f"{BLE._date(vid['pubdate'])}_{vid['bvid']}_{vid['title']}.mp4"
    (udir / base.DELETED_FILE).write_text(f"{vname}\t2026-01-01 10:00\n", "utf-8")
    before = [(d / base.DELETED_FILE).read_bytes() for d in (odir, udir)]
    base.set_ignore_deleted(True)
    try:
        fake = bili(Bili([vid], opus={MID: [fwd, share], "2": [orig]}, names={"2": "原作者"}))
        em = run(og_tmp, url=f"https://t.bilibili.com/{fwd['id']}")
        em2 = run(og_tmp, url=f"https://www.bilibili.com/opus/{share['id']}")
        revived = base.take_revived()
    finally:
        base.set_ignore_deleted(False)
    assert media(odir) == [] and media(udir) == [], "neither the original's pictures / caption nor the video"
    assert [(d / base.DELETED_FILE).read_bytes() for d in (odir, udir)] == before and revived == []
    assert em.text().count(base.SECONDARY_DELETED_NOTE) == 1 and em2.text().count(base.SECONDARY_DELETED_NOTE) == 1
    assert not fake.hits("/x/web-interface/view"), "the deleted video is not even looked up"


def test_the_pasted_opus_comes_back_after_a_delete(bili, og_tmp):
    posts = SITES.opus_posts("back", 1, pics=1)
    udir, s = folder_of(og_tmp), stem(posts[0])
    udir.mkdir(parents=True)
    (udir / base.DELETED_FILE).write_text(f"{s}_1.jpg\t2026-01-01 10:00\n", "utf-8")
    base.set_ignore_deleted(True)
    try:
        bili(Bili([], opus=posts))
        run(og_tmp, url=f"https://www.bilibili.com/opus/{posts[0]['id']}")
        revived = base.take_revived()
    finally:
        base.set_ignore_deleted(False)
    assert (udir / f"{s}_1.jpg").is_file() and revived == [str(udir / f"{s}_1.jpg")], "that very 图文, as pasted"


def test_single_links_that_need_a_login_are_gone_or_are_columns(bili, og_tmp):
    blocked = SITES.opus_posts("blk", 1)[0]
    blocked["kind"] = "blocked"
    art = SITES.opus_posts("art", 1, pics=3)[0]
    art["kind"] = "article"
    fake = bili(Bili([], opus=[blocked, art]))
    with pytest.raises(E.NeedLoginError) as ei:
        run(og_tmp, url=f"https://www.bilibili.com/opus/{blocked['id']}")
    assert "充电专属 / 仅粉丝可见（upower专属动态）" in str(ei.value)
    with pytest.raises(E.PermanentError):
        run(og_tmp, url="https://www.bilibili.com/opus/123456789")
    run(og_tmp, url=f"https://www.bilibili.com/opus/{art['id']}")
    s = stem(art)
    got = [n for n in media(folder_of(og_tmp)) if n.startswith(s)]
    assert got == [f"{s}.txt"] + [f"{s}_{k}.jpg" for k in (1, 2, 3)]
    assert fake.hits(f"www.bilibili.com/opus/{art['id']}"), "a 专栏-style 图文: its page has every picture"


def test_a_column_page_without_pictures_keeps_the_details_pictures(bili, og_tmp):
    """A 专栏-style 图文 whose page shows its text only (a page shape the parser does not know): the picture the detail
    named is downloaded all the same - it is never recorded as text only and lost."""
    art = SITES.opus_posts("e22", 1, pics=2)[0]
    art["kind"] = "article"
    state = {"detail": {"id_str": art["id"], "type": 0, "modules": [
        {"module_type": "MODULE_TYPE_AUTHOR", "module_author": {"mid": int(MID), "name": UP_NAME,
                                                                "pub_ts": str(art["pubdate"])}},
        {"module_type": "MODULE_TYPE_CONTENT", "module_content": {"paragraphs": [
            {"para_type": 1, "text": {"nodes": [{"word": {"words": "只有字的页面"}}]}}]}}]}}
    page = FakeResponse(200, "<html><script>window.__INITIAL_STATE__=" + json.dumps(state) + ";</script></html>")
    fake = bili(Bili([], opus=[art]))
    set_route(fake, "www.bilibili.com/opus/", lambda m, u, kw: page)
    run(og_tmp, url=f"https://www.bilibili.com/opus/{art['id']}")
    s = stem(art)
    assert [n for n in media(folder_of(og_tmp)) if n.startswith(s)] == [f"{s}.txt", f"{s}_1.jpg"]
    assert "只有字的页面" in (folder_of(og_tmp) / f"{s}.txt").read_text("utf-8")


def test_a_refused_single_link_stops_the_older_opus_for_the_day_too(bili, og_tmp):
    posts = SITES.opus_posts("e18", 1, pics=1)
    bili(Bili([], opus=posts, refuse={"opus_detail": 9}))
    with pytest.raises(E.RateLimitedError):
        run(og_tmp, url=f"https://www.bilibili.com/opus/{posts[0]['id']}")
    assert bili_opus.Quota().status()["stopped"], "one refusal of a 图文 request: no older 图文 today"


def test_a_risk_control_page_is_a_refusal_not_a_change(bili, og_tmp):
    """The opus page of a 专栏-style 图文 answers B站's risk-control page (window._riskdata_): in the 图文 phase that
    is a refusal (rate_cut, the day's backfill stops), for a single link a rate limit (retried later) - never
    「B站 改版」."""
    art = SITES.opus_posts("e19", 1, pics=2)[0]
    art["kind"] = "article"
    risk = FakeResponse(200, '<html><script>window._riskdata_={"v_voucher":"x"}</script></html>')
    fake = bili(Bili(bili_videos(1), opus=[art]))
    set_route(fake, "www.bilibili.com/opus/", lambda m, u, kw: risk)
    em = run(og_tmp, stop_on_existing=10)
    assert len(em.cuts) == 1 and "B站风控拦截了图文请求" in em.text("warn") and bili_opus.Quota().status()["stopped"]
    assert "图文获取失败（" not in em.text("warn")
    fake = bili(Bili([], opus=[art]))
    set_route(fake, "www.bilibili.com/opus/", lambda m, u, kw: risk)
    with pytest.raises(E.RateLimitedError) as ei:
        run(og_tmp / "single", url=f"https://www.bilibili.com/opus/{art['id']}")
    assert "_riskdata_" in str(ei.value)


# ====================================================================== non-interference with the video listing
T_FIX = 1_800_000_000.0
CUT = f"2026-01-01 10:00 {common.CUT_SHORT_REASON}\n"


@pytest.fixture
def fixed_clock(monkeypatch):
    """The markers' clock (their first line carries the date): byte-identical texts across runs."""
    monkeypatch.setattr(common, "clock", lambda: T_FIX)


class _Proc:
    """A worker process that has exited already (nothing to kill)."""

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


@pytest.fixture
def live(monkeypatch):
    """Schedulers without their loop thread: ``sched.run(st, script)`` drives the real ``_run`` / ``_finish`` over a
    worker's events; a callable in the script is an interruption right then (the worker is gone after it)."""
    monkeypatch.setattr(SM.Scheduler, "_loop", lambda self: None)
    monkeypatch.setattr(SM, "spawn_worker", lambda job=None: _Proc())
    monkeypatch.setattr(SM, "feed_spec", lambda proc, spec: None)
    monkeypatch.setattr(SM, "net_reachable", lambda target: True)
    box: dict = {}

    def iter_events(proc):
        for item in box["script"]:
            if callable(item):
                item()
                return
            yield item
    monkeypatch.setattr(SM, "iter_events", iter_events)
    made: list = []

    def make():
        sched = SM.Scheduler(lambda: (1, {}), lambda st: None, auto_retry=lambda: 0)
        sched.clock = lambda: T_FIX

        def go(st, script):
            box["script"] = list(script)
            st.status = SM.RUNNING
            sched._run(st)
        sched.run = go
        made.append(sched)
        return sched
    yield make
    for s in made:
        s.shutdown()


def worker_run(monkeypatch, root: Path, url: str = UP, **opts) -> list[dict]:
    """One task through the real worker (routing, its ending: settle_listings, the local cut, ``done``) around the
    real engine: the events it wrote."""
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    o = dict(sleep=0, timeout=5, file_workers=1, captions=True, stop_on_existing=10)
    o.update(opts)
    buf = io.StringIO()
    worker.run_worker(TaskSpec(url=url, platform="bilibili", kind=classify(url).kind.value, out_dir=str(root),
                               options=TaskOptions(**o)), Emitter(buf))
    return [parse_line(line) for line in buf.getvalue().splitlines()]


def _bad_grab(fake: Bili, bad: set):
    real = _grab_for(fake)

    def grab(self, yr, url, playlistend=None):
        bvid = re.search(r"/video/([0-9A-Za-z]+)", url).group(1)
        if bvid not in bad:
            return real(self, yr, url, playlistend)
        self.em.add_total(1)
        self.em.file("fail", str(yr.folder / f"20200101_{bvid}_坏视频.mp4"), "HTTPError: 404 Client Error")
        yr.fail += 1
        return False
    return grab


def _scene(root: Path, new: bool, bad: bool) -> tuple[Bili, list[dict]]:
    """An UP主 folder: an old video downloaded before, a new one (``new``: not yet), a video that always fails
    (``bad``), a cut-short marker; three 图文 on the fake."""
    ups = bili_videos(3)
    folder = folder_of(root)
    folder.mkdir(parents=True)
    rec = BLE._Done(folder)
    for v in ups[2:] if new else ups[1:]:
        (folder / f"{BLE._date(v['pubdate'])}_{v['bvid']}_{v['title']}.mp4").write_bytes(b"x")
        rec.add(v["bvid"], 1)
    (folder / common.INCOMPLETE_FILE).write_text(CUT, "utf-8")
    vids = ups if bad else ups[1:]
    return Bili(vids, opus=SITES.opus_posts("ni", 3, pics=1)), ups


def _marker(root: Path):
    m = folder_of(root) / common.INCOMPLETE_FILE
    return m.read_bytes() if m.exists() else None


def _interrupt(sched, st, how: str):
    def go():
        if how == "cancel":
            sched.cancel(st.id)
        elif how == "pause":
            assert sched.pause(st.id)
        else:
            st.last_event_at = time.monotonic() - SM.WATCHDOG_SECS - 5
            sched._last_watch = 0.0
            assert sched._watchdog() == [st]
    return go


@pytest.mark.parametrize("bad", [False, True], ids=["videos fine", "a video fails"])
@pytest.mark.parametrize("new", [True, False], ids=["new videos", "nothing new"])
@pytest.mark.parametrize("how", ["404", "net", "cancel", "pause", "watchdog"])
def test_the_opus_phase_never_touches_the_video_listing(bili, live, monkeypatch, og_tmp, fixed_clock, how, new, bad):
    """plan G1 verification [3]: a picture 404, a network drop, 取消 / 暂停 / the watchdog during the 图文 phase - with
    and without new videos, with and without a failed video - leave .og_incomplete byte-identical to a run without
    图文, the task is not marked 「中断、下次完整扫描」 (the watchdog's own retry is: _finish unchanged), and the next
    run retries only the unfinished 图文."""
    # the same task without the 图文 phase: what the video listing alone leaves
    base_root = og_tmp / "baseline"
    fake, ups = _scene(base_root, new, bad)
    bili(fake)
    monkeypatch.setattr(BLE.BilibiliEngine, "_grab", _bad_grab(fake, {ups[0]["bvid"]}))
    monkeypatch.setenv(bili_opus.ENV_SWITCH, "0")
    worker_run(monkeypatch, base_root)
    monkeypatch.delenv(bili_opus.ENV_SWITCH)
    want = _marker(base_root)
    assert (want is not None) == bad, "a failed video keeps the listing's marker, a complete one clears it"

    root = og_tmp / "run"
    fake, ups = _scene(root, new, bad)
    posts = fake.opus[MID]
    broken = {"404": [1], "net": [1]}.get(how, [1, 2])
    for i in broken:
        url = posts[i]["pics"][0]["url"]
        posts[i]["pics"][0]["url"] = url.replace("/new_dyn/", "/new_dyn/netdown/" if how == "net" else "/new_dyn/gone/")
    bili(fake)
    monkeypatch.setattr(BLE.BilibiliEngine, "_grab", _bad_grab(fake, {ups[0]["bvid"]}))
    evs = worker_run(monkeypatch, root)
    assert _marker(root) == want, "the worker's ending: the video listing's marker as without 图文"
    settled = [e for e in evs if e["t"] == "settled"]
    assert len(settled) == 1 and settled[0]["n"] == int(new), settled
    side = [e for e in evs if e["t"] == "file" and e.get("listing") is False]
    assert side and all(Path(e["path"]).parent == folder_of(root) for e in side)
    first_side = next(i for i, e in enumerate(evs) if e["t"] == "file" and e.get("listing") is False)
    assert first_side > evs.index(settled[0]), "the 图文 phase starts after the video listing settled"
    sched = live()
    st = sched.add(TaskSpec(url=UP, platform="bilibili", kind="profile", out_dir=str(root),
                            options=TaskOptions(stop_on_existing=10)))
    if how in ("404", "net"):
        sched.run(st, evs)
    else:
        sched.run(st, evs[:first_side + 1] + [_interrupt(sched, st, how)])
    assert _marker(root) == want, "no interruption of the 图文 phase marks the settled folder"
    status = {"404": SM.DONE, "net": SM.QUEUED, "cancel": SM.CANCELED, "pause": SM.PAUSED, "watchdog": SM.FAILED}[how]
    assert st.status == status, (st.status, st.message)
    assert st.interrupted == (how == "watchdog"), "only the watchdog's retry scans everything once"
    assert not st.cut_short and st.saved_folders == {}
    if how == "net":
        assert (st.local_wait, st.retries) == ("net", 0)
    if how == "404":
        assert not st.incomplete and st.message.startswith("完成：")
    # the next run (pictures answer again): only the unfinished 图文, by their ids
    for i in broken:
        posts[i]["pics"][0]["url"] = posts[i]["pics"][0]["url"].replace("netdown/", "").replace("gone/", "")
    fake2 = bili(Bili(fake.uploads, opus={MID: posts}))
    monkeypatch.setattr(BLE.BilibiliEngine, "_grab", _bad_grab(fake2, {ups[0]["bvid"]}))
    worker_run(monkeypatch, root)
    got = details(fake2)
    if how == "net":                    # (whether the third 图文 was laid out before the stop is a matter of timing)
        assert posts[1]["id"] in got and set(got) <= {posts[1]["id"], posts[2]["id"]}, got
    else:
        assert got == [posts[i]["id"] for i in broken], got
    assert len([n for n in media(folder_of(root)) if re.fullmatch(r"\d{8}_\d+_1\.jpg", n)]) == 3


def test_entering_the_opus_phase_while_videos_download_is_refused_and_would_be_caught(bili, live, monkeypatch,
                                                                                       og_tmp, fixed_clock):
    """The negative test: (1) while a video of the task is still downloading, ``settled`` refuses and the 图文 phase
    does not start (not one 图文 request); (2) an engine that went on without settling would have its folder marked
    by a 取消 during the 图文 phase - the byte-identical check of the test above catches it."""
    fake, _ = _scene(og_tmp / "pending", True, False)
    bili(fake, pending=True)
    evs = worker_run(monkeypatch, og_tmp / "pending")
    assert not fake.hits("/x/polymer/web-dynamic/") and not [e for e in evs if e["t"] == "settled"]
    assert any("投稿视频还有文件没下载完，本次不下载图文" in e.get("msg", "") for e in evs if e["t"] == "log")
    # (2) a 图文 phase that started without settling
    base_root, root = og_tmp / "baseline", og_tmp / "unsettled"
    fake, _ = _scene(base_root, True, False)
    bili(fake)
    monkeypatch.setenv(bili_opus.ENV_SWITCH, "0")
    worker_run(monkeypatch, base_root)
    monkeypatch.delenv(bili_opus.ENV_SWITCH)
    want = _marker(base_root)
    fake, _ = _scene(root, True, False)
    bili(fake)
    monkeypatch.setattr(Emitter, "settled", lambda self, folder: True)       # (a broken engine: no settling)
    evs = worker_run(monkeypatch, root)
    first_side = next(i for i, e in enumerate(evs) if e["t"] == "file" and e.get("listing") is False)
    sched = live()
    st = sched.add(TaskSpec(url=UP, platform="bilibili", kind="profile", out_dir=str(root),
                            options=TaskOptions(stop_on_existing=10)))
    sched.run(st, evs[:first_side + 1] + [_interrupt(sched, st, "cancel")])
    with pytest.raises(AssertionError):
        assert _marker(root) == want, "caught: the unsettled folder was marked"
    assert common.CUT_SHORT_REASON in _marker(root).decode("utf-8") and st.interrupted


def test_a_refused_opus_phase_cools_bilibili_and_the_task_stays_complete(bili, live, monkeypatch, og_tmp, fixed_clock):
    """图文 refused (412): the worker sends rate_cut, the scheduler cools B站 for 120 s (the throttle goes up); the
    task ends DONE, not 「不完整」, the listing's marker as without 图文."""
    fake, _ = _scene(og_tmp / "r", True, False)
    bili(fake)
    refuse_nth(fake, DETAIL, 2)
    evs = worker_run(monkeypatch, og_tmp / "r")
    cuts = [e for e in evs if e["t"] == "rate_limited"]
    assert len(cuts) == 1 and cuts[0]["cut"] is True and cuts[0]["wait"] == 120.0
    assert evs[-1] == {"t": "done", "ok": 2, "skip": 1, "fail": 0, "incomplete": False}
    sched = live()
    st = sched.add(TaskSpec(url=UP, platform="bilibili", kind="profile", out_dir=str(og_tmp / "r"),
                            options=TaskOptions(stop_on_existing=10)))
    sched.run(st, evs)
    assert st.status == SM.DONE and not st.incomplete and not st.interrupted
    assert sched.cooldown_until.get("bilibili", 0) >= T_FIX + 119 and sched.throttle.get("bilibili", 0) >= 1
    assert _marker(og_tmp / "r") is None
