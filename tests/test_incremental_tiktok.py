"""TikTok subscription checks without a page request per post (v0.9, engines/gdl_runner.TiktokListing).

gallery-dl's real TikTok extractors run against a fake tiktok.com (``Extractor.request`` patched, no network):
a profile page, creator/item_list pages (cursor = createTime, like the real API) and one page per post.  The
tests count what gallery-dl asked for:

* incremental check, nothing new: the profile page and ONE listing page, no post page, the usual
  「增量更新：连续 10 个作品…」 stop (the soak's 30 s check made 5 listing + 11 post requests);
* new / partially downloaded posts at the top: exactly those post pages are requested and their files come
  from the post page's data (as before), then the streak stops the run;
* the streak only completes with the last post of a listing page: the next page is fetched so the stop is
  reported at the following post, as before;
* full scans (「只补新内容」 off, or forced by a marker) still fetch every listing page and request the pages of new /
  incomplete / failed posts, but no page of a post that is complete on disk (or deleted from the library) - v0.11;
  a first download (nothing on disk) requests every post page as before;
* with a date range the listing is not cut, but complete posts still need no page;
* a listing entry gallery-dl cannot turn into files is requested as before, without noise in the task log;
* the class-level patches are gone after the run.

v0.11 「下载不漏」 on the same fake site (real gallery-dl):

* a post page answering 403 ("Failed to extract post") is a failed file: 「失败 N」, the folder keeps its
  marker (also when gallery-dl's status stays 0), the next run scans everything; the same posts failing again
  -> no more forced scans, their names logged;
* a listing page that keeps failing ("failed to retrieve … page N") marks the listing incomplete;
* ``userInfo.stats.videoCount`` larger than the listing: 「TikTok 列出 N / 共 M」, 「TikTok 未登录只列出 …」, task
  incomplete, marker ``cap``: anonymous incremental runs stay incremental, a run with cookies scans everything;
* the user's cookies.txt is never rewritten (``cookies-update`` off), byte for byte.
"""
from __future__ import annotations

import copy
import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base
from cozone.engines import gdl_runner as GDL
from cozone.engines.gdl_runner import PostStreak
from cozone.engines.tiktok_engine import TikTokEngine

USER = "nasa"
SEC_UID = "MS4wLjABAAAA" + "q" * 40
NOW = int(time.time())


# ---------------------------------------------------------------- fake tiktok.com
class FakeResponse:
    def __init__(self, url: str, text: str):
        self.url = url
        self.text = text
        self.content = text.encode("utf-8")
        self.history: list = []
        self.status_code = 200
        self.headers: dict = {}
        self.encoding = "utf-8"

    def json(self):
        return json.loads(self.text)


def _page(scope: dict) -> str:
    return ('<html><head><script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
            + json.dumps({"__DEFAULT_SCOPE__": scope}) + "</script></head><body></body></html>")


def _video_item(pid: str, created: int, desc: str) -> dict:
    return {
        "id": pid, "desc": desc, "createTime": created,
        "author": {"uniqueId": USER, "nickname": "NASA"},
        "video": {"format": "mp4", "duration": 10, "width": 1080, "height": 1920,
                  "bitrateInfo": [{"Bitrate": 900, "PlayAddr": {
                      "UrlList": [f"https://v16.example.com/video/tos/{pid}/"],
                      "Width": 1080, "Height": 1920, "DataSize": 1000}}],
                  "playAddr": f"https://v16.example.com/play/{pid}/"},
        "music": {"playUrl": f"https://v16.example.com/music/{pid}", "title": "song", "authorName": "x", "id": "1"},
        "stats": {"diggCount": 5},
    }


def _photo_item(pid: str, created: int, desc: str, n: int = 3) -> dict:
    imgs = [{"imageURL": {"urlList": [f"https://p16.example.com/photomode/{pid}{i}~tplv-photomode-image.jpeg?x=1"]},
             "imageWidth": 1080, "imageHeight": 1440} for i in range(n)]
    return {
        "id": pid, "desc": desc, "createTime": created,
        "author": {"uniqueId": USER, "nickname": "NASA"},
        "imagePost": {"images": imgs},
        "music": {"playUrl": f"https://sf16.example.com/obj/music{pid}", "title": "song", "authorName": "x",
                  "id": "2", "duration": 30},
        "stats": {"diggCount": 7},
    }


class FakeTikTok:
    """``n_posts`` posts newest first (every ``photo_every``-th a 3-image photo post with music);
    creator/item_list pages of ``page_size`` entries.  ``requests`` = [(kind, url, cookies-at-request)]."""

    def __init__(self, n_posts: int = 40, page_size: int = 15, photo_every: int = 7):
        self.page_size = page_size
        self.items: list[dict] = []
        for i in range(n_posts):
            pid = str(7_300_000_000_000_000_000 + n_posts - i)
            created = NOW - 3600 - i * 86400
            if photo_every and i % photo_every == 3:
                self.items.append(_photo_item(pid, created, f"photo post {i}"))
            else:
                self.items.append(_video_item(pid, created, f"video post {i}"))
        self.detail_patch: dict[str, dict] = {}    # pid -> fields only the post page has / differs in
        self.list_patch: dict[str, dict] = {}      # pid -> fields only the listing entry has / differs in
        self.requests: list[tuple[str, str, dict]] = []
        self.set_cookies = {"msToken": "server-ms", "tt_chain_token": "server-chain"}
        self.give_ttwid = "server-ttwid"           # set when the session has none (like the real site)
        self.list_broken = False
        self.video_count: int | None = None        # userInfo.stats.videoCount (None = len(items))
        self.forbidden: set[str] = set()           # post ids whose page answers 403
        self.list_fail_after: int | None = None    # listing pages after this many answer garbage
        self.ok_cursors: set[str] = set()

    # -- what gallery-dl asked for
    def kinds(self, kind: str) -> list[str]:
        return [u for k, u, _ in self.requests if k == kind]

    def post_ids(self) -> list[str]:
        return [re.search(r"/video/(\d+)", u).group(1) for u in self.kinds("post")]

    # -- responses
    def _list_entry(self, item: dict) -> dict:
        e = copy.deepcopy(item)
        e.update(copy.deepcopy(self.list_patch.get(item["id"], {})))
        return e

    def _detail(self, pid: str) -> dict:
        item = next(i for i in self.items if i["id"] == pid)
        d = copy.deepcopy(item)
        d["createTime"] = str(d["createTime"])          # the post page has it as a string
        d.update(copy.deepcopy(self.detail_patch.get(pid, {})))
        return d

    def request(self, extr, url: str, *args, **kwargs) -> FakeResponse:
        jar = extr.cookies
        cookies = {c.name: c.value for c in jar}
        u = urlparse(url)
        if u.path.startswith("/api/creator/item_list"):
            kind = "list"
            q = parse_qs(u.query)
            if self.list_broken or (self.list_fail_after is not None and q["cursor"][0] not in self.ok_cursors
                                    and len(self.ok_cursors) >= self.list_fail_after):
                body = "not json"
            else:
                self.ok_cursors.add(q["cursor"][0])
                cursor = int(q["cursor"][0]) // 1000
                older = [i for i in self.items if i["createTime"] < cursor]
                page = older[:self.page_size]
                body = json.dumps({"itemList": [self._list_entry(i) for i in page],
                                   "hasMorePrevious": len(older) > len(page), "statusCode": 0})
        elif re.search(r"/(?:video|photo)/(\d+)", u.path):
            kind = "post"
            pid = re.search(r"/(?:video|photo)/(\d+)", u.path).group(1)
            if pid in self.forbidden:
                from gallery_dl import exception

                self.requests.append((kind, url, cookies))
                extr.status |= exception.HttpError.code          # what Extractor.request does before raising
                raise exception.HttpError(f"'403 Forbidden' for '{url}'")
            body = _page({"webapp.video-detail": {"itemInfo": {"itemStruct": self._detail(pid)}, "statusCode": 0}})
        elif u.path.rstrip("/") == f"/@{USER}":
            kind = "profile"
            count = len(self.items) if self.video_count is None else self.video_count
            body = _page({"webapp.user-detail": {"userInfo": {"user": {
                "id": "1234567", "secUid": SEC_UID, "uniqueId": USER,
                "avatarLarger": "https://p16.example.com/avatar/abc~c5_1080x1080.jpeg"},
                "stats": {"videoCount": count}}, "statusCode": 0},
                "webapp.app-context": {"region": "US"}})
        else:
            kind, body = "other", ""
        self.requests.append((kind, url, cookies))
        if self.give_ttwid and "ttwid" not in cookies:
            jar.set("ttwid", self.give_ttwid, domain=".tiktok.com", path="/")
        for k, v in self.set_cookies.items():
            jar.set(k, v, domain=".tiktok.com", path="/")
        return FakeResponse(url, body)


@pytest.fixture
def site(monkeypatch):
    from gallery_dl.extractor import common as gcommon
    from gallery_dl.extractor import tiktok as gtt

    s = FakeTikTok()
    monkeypatch.setattr(gcommon.Extractor, "request", lambda self, url, *a, **kw: s.request(self, url, *a, **kw))
    # gallery-dl caches profile pages on the class: every test starts from an empty cache
    monkeypatch.setattr(gtt.TiktokExtractor, "rehydration_data_cache", {})
    monkeypatch.setattr(gtt.TiktokExtractor, "rehydration_data_app_context_cache", {})
    monkeypatch.setattr(base, "DRY_RUN", False)
    return s


class Recorder:
    def __init__(self):
        self.events: list[dict] = []

    def write(self, s):
        for line in s.splitlines():
            self.events.append(parse_line(line))

    def flush(self):
        pass

    def logs(self) -> str:
        return "\n".join(str(e.get("msg")) for e in self.events if e.get("t") == "log")

    def files(self, status: str) -> list[str]:
        return [e["path"] for e in self.events if e.get("t") == "file" and e.get("status") == status]


def run(out: Path, incremental: int = 10, dry_run: bool = True, cookies=None, **opts):
    from gallery_dl.extractor import tiktok as gtt

    gtt.TiktokExtractor.rehydration_data_cache.clear()      # one task per worker process in the app
    o = dict(sleep=0, timeout=5, file_workers=2, chunks=1, stop_on_existing=incremental, dry_run=dry_run)
    o.update(opts)
    spec = TaskSpec(url=f"https://www.tiktok.com/@{USER}", platform="tiktok", kind="profile", out_dir=str(out),
                    cookies=cookies, options=TaskOptions(**o))
    rec = Recorder()
    em = Emitter(rec)
    TikTokEngine().run(spec, em)
    return em, rec


def populate(site: FakeTikTok, out: Path) -> dict[str, list[Path]]:
    """Full dry-run scan -> placeholder files at every planned path; returns {post id: [paths]}."""
    em, rec = run(out, incremental=0)
    by_post: dict[str, list[Path]] = {}
    for p in rec.files("ok"):
        pid = re.search(r"_(73\d{17})", Path(p).name).group(1)
        fp = Path(p)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_bytes(b"x")
        by_post.setdefault(pid, []).append(fp)
    site.requests.clear()
    return by_post


def ids(site: FakeTikTok, *idx: int) -> list[str]:
    return [site.items[i]["id"] for i in idx]


STOP = "增量更新：连续 10 个作品的文件都已存在，停止继续翻页"


# ---------------------------------------------------------------- PostStreak (unit)
def test_pending_and_boundary_judge_at_the_next_posts_directory():
    s = PostStreak(2)
    assert s.file("a", True) is False
    assert s.pending() is False                  # a alone: streak would be 1 of 2
    assert s.boundary("b") is False and s.streak == 1
    assert s.file("b", True) is False
    assert s.pending() is True                   # b completes the streak once judged
    assert s.boundary("b") is False              # same post: not a boundary
    assert s.boundary(None) is False             # unknown key: left to file()
    assert s.boundary("c") is True and s.stopped and s.streak == 2


def test_boundary_with_a_new_file_resets_and_never_stops():
    s = PostStreak(1)
    s.file("a", False)
    assert s.pending() is False
    assert s.boundary("b") is False and s.streak == 0
    assert PostStreak(0).boundary("x") is False and PostStreak(0).pending() is False


# ---------------------------------------------------------------- full scan
def test_first_full_download_requests_every_post_page(site, og_tmp):
    em, rec = run(og_tmp, incremental=0)                      # nothing on disk yet
    assert len(site.kinds("list")) == 3                       # 15 + 15 + 10
    assert sorted(site.post_ids()) == sorted(i["id"] for i in site.items)
    assert em.fail == 0 and em.ok == len(rec.files("ok")) > 40
    assert "直接按列表数据核对" not in rec.logs()


def test_full_scan_lists_every_page_but_requests_no_page_of_a_complete_post(site, og_tmp):
    """v0.11: a full scan (「只补新内容」 off) still fetches every listing page, but a post whose files are all there -
    or that the user deleted from the library - is checked against its listing entry (it used to request every
    post page: 40 of 40 here); a post with a missing file is requested and planned as before."""
    from cozone.core import trash

    by_post = populate(site, og_tmp)
    partial, gone = ids(site, 5, 7)
    by_post[partial][0].unlink()
    for p in by_post[gone]:
        p.unlink()
    trash.record_deleted([str(p) for p in by_post[gone]])
    em, rec = run(og_tmp, incremental=0)
    assert len(site.kinds("list")) == 3 and site.post_ids() == [partial]
    assert [Path(p).name for p in rec.files("ok")] == [by_post[partial][0].name]
    assert {p.name for p in by_post[gone]} <= {Path(p).name for p in rec.files("skip")}
    assert em.fail == 0 and em.skip > 40
    assert STOP not in rec.logs() and "直接按列表数据核对" in rec.logs()


# ---------------------------------------------------------------- incremental: the speed path
def test_nothing_new_needs_one_listing_page_and_no_post_page(site, og_tmp):
    populate(site, og_tmp)
    em, rec = run(og_tmp)
    assert site.kinds("profile") and len(site.kinds("list")) == 1
    assert site.post_ids() == [], "complete posts are checked from the listing entry"
    assert STOP in rec.logs()
    assert em.ok == 0 and em.fail == 0
    # 10 posts judged: the files of exactly those 10 posts were reported as existing
    first10 = {i["id"] for i in site.items[:10]}
    assert em.skip == len(rec.files("skip")) and em.skip >= 10
    assert all(re.search(r"_(73\d{17})", Path(p).name).group(1) in first10 for p in rec.files("skip"))
    assert "直接按列表数据核对" in rec.logs()


def test_new_and_partial_posts_are_requested_and_named_from_the_post_page(site, og_tmp):
    by_post = populate(site, og_tmp)
    new_id, photo_id = ids(site, 0)[0], ids(site, 3)[0]
    assert len(by_post[photo_id]) == 4                         # 3 images + music
    for p in by_post[new_id]:
        p.unlink()
    by_post[photo_id][1].unlink()                              # one image of the photo post is missing
    site.list_patch[new_id] = {"desc": "listing title"}        # the post page decides the file name
    site.detail_patch[new_id] = {"desc": "page title"}
    em, rec = run(og_tmp)
    assert site.post_ids() == [new_id, photo_id]
    assert len(site.kinds("list")) == 1
    planned = [Path(p).name for p in rec.files("ok")]
    assert len(planned) == 2
    assert any(new_id in n and "page title" in n for n in planned)
    assert any(photo_id in n and n.endswith(".jpg") for n in planned)
    assert STOP in rec.logs()


def test_streak_completed_by_the_last_entry_of_a_page_fetches_the_next_page(site, og_tmp):
    site.page_size = 10
    populate(site, og_tmp)
    em, rec = run(og_tmp)
    assert len(site.kinds("list")) == 2                        # the 11th post (stop point) is on page 2
    assert site.post_ids() == []
    assert STOP in rec.logs()


@pytest.mark.parametrize("new, pages, stop", [
    ((0, 9, 18), 2, True),              # posts 19..28 complete the streak, the stop post 29 is on page 2
    ((0, 9, 18, 27, 36), 3, False),     # a new post every 9 posts: the streak never reaches 10
])
def test_listing_goes_exactly_as_far_as_the_streak_needs(site, og_tmp, new, pages, stop):
    by_post = populate(site, og_tmp)
    for i in new:
        for p in by_post[site.items[i]["id"]]:
            p.unlink()
    em, rec = run(og_tmp)
    assert len(site.kinds("list")) == pages
    assert sorted(site.post_ids()) == sorted(ids(site, *new))
    assert (STOP in rec.logs()) is stop
    assert len({re.search(r"_(73\d{17})", Path(p).name).group(1) for p in rec.files("ok")}) == len(new)


def test_real_download_of_a_new_post_uses_the_post_page_urls(site, og_tmp, monkeypatch):
    populate(site, og_tmp)
    new_id = site.items[0]["id"]
    for p in (og_tmp / "tiktok" / USER).glob(f"*_{new_id}_*"):
        p.unlink()
    site.detail_patch[new_id] = {"video": {**site.items[0]["video"], "bitrateInfo": [{"Bitrate": 900, "PlayAddr": {
        "UrlList": ["https://v16.example.com/video/from-page/"], "Width": 1080, "Height": 1920}}]}}
    fetched: list[list[str]] = []

    def fake_fetch(self, urls, path, headers=None, size=None):
        fetched.append(list(urls))
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"video")

    monkeypatch.setattr(base.MediaDownloader, "fetch", fake_fetch)
    em, rec = run(og_tmp, dry_run=False)
    assert site.post_ids() == [new_id]
    assert len(fetched) == 1 and fetched[0][0] == "https://v16.example.com/video/from-page/"
    assert em.ok == 1 and em.fail == 0
    assert STOP in rec.logs()


def test_date_range_keeps_the_full_listing_but_skips_post_pages(site, og_tmp):
    populate(site, og_tmp)
    em, rec = run(og_tmp, date_from="20000101", date_to="20991231")
    assert len(site.kinds("list")) == 3
    assert site.post_ids() == []
    assert STOP in rec.logs()


def test_undecidable_listing_entry_is_requested_quietly(site, og_tmp):
    populate(site, og_tmp)
    broken = site.items[1]["id"]
    site.list_patch[broken] = {"video": {"format": "mp4"}}      # no URLs in the listing entry
    em, rec = run(og_tmp)
    assert site.post_ids() == [broken]                          # the post page has them: existing -> skipped
    assert em.ok == 0 and em.fail == 0
    assert "Failed to extract post" not in rec.logs()
    assert not [e for e in rec.events if e.get("t") == "log" and e.get("level") == "error"]
    assert STOP in rec.logs()


def test_patches_are_removed_after_the_run(site, og_tmp):
    from gallery_dl.extractor import tiktok as gtt

    page, exit_early = gtt.TiktokExtractor._extract_rehydration_data, gtt.TiktokItemListRequest.exit_early
    populate(site, og_tmp)
    run(og_tmp)
    assert gtt.TiktokExtractor._extract_rehydration_data is page
    assert gtt.TiktokItemListRequest.exit_early is exit_early


def test_incomplete_marker_forces_a_full_listing_without_post_pages(site, og_tmp):
    """The rescan a marker forces walks every listing page (no incremental stop) but, like any full scan, requests
    no page of a post that is complete on disk (v0.11; it used to request all 40)."""
    from cozone.engines.common import IncompleteMarker

    populate(site, og_tmp)
    IncompleteMarker(og_tmp / "tiktok" / USER).set("test")
    em, rec = run(og_tmp)
    assert site.post_ids() == [] and len(site.kinds("list")) == 3
    assert STOP not in rec.logs() and FULL in rec.logs()
    assert em.ok == 0 and em.fail == 0 and _marker(og_tmp) == {}


# ---------------------------------------------------------------- generic: stop at the next post's directory
def test_stop_happens_before_the_next_post_is_touched(monkeypatch, og_tmp):
    """Without per-file ``count`` (TikTok-like kwdicts) the streak used to be judged at the next post's first
    file - after that file had been queued for download.  Now the next post's directory message stops it."""
    from gallery_dl import extractor
    from gallery_dl.extractor import common as gcommon
    from gallery_dl.extractor.common import Message

    folder = og_tmp / "x" / "user"
    folder.mkdir(parents=True)
    for p in (1, 2, 3):
        (folder / f"{p}_1.jpg").write_bytes(b"x")

    class Fake(gcommon.Extractor):
        category, subcategory = "fake", "posts"
        directory_fmt, filename_fmt, archive_fmt = ("{category}",), "{tweet_id}_{num}.{extension}", "{tweet_id}"
        pattern = r"fake://.*"
        root = "fake://"

        def items(self):
            for p in range(1, 6):
                yield Message.Directory, "", {"tweet_id": p}
                yield Message.Url, f"http://127.0.0.1:9/{p}.jpg", {"tweet_id": p, "num": 1, "extension": "jpg"}

    monkeypatch.setattr(extractor, "find", lambda url: Fake(re.match(Fake.pattern, url)))
    spec = TaskSpec(url="fake://x", platform="x", kind="profile", out_dir=str(og_tmp),
                    options=TaskOptions(stop_on_existing=3, timeout=1, dry_run=True))
    rec = Recorder()
    em = Emitter(rec)
    GDL.run_gallery_dl(spec, em, "fake://x", directory=["x", "user"], filename="{tweet_id}_{num}.{extension}",
                       post_key_fields=("tweet_id",))
    assert em.skip == 3 and em.ok == 0, "post 4 must not even be planned"
    assert "增量更新：连续 3 个作品" in rec.logs()


# ---------------------------------------------------------------- v0.11: 下载不漏
FULL = "本次忽略「只补新内容」"                            # the warning of a run forced to scan everything


def _marker(out: Path) -> dict:
    from cozone.engines.common import IncompleteMarker

    return IncompleteMarker(out / "tiktok" / USER).read()


def _post_of(path: str) -> str:
    return re.search(r"/video/(\d+)", path).group(1)


def test_post_page_403_is_a_failed_file_and_keeps_the_marker_until_given_up(site, og_tmp):
    """soak-2 N4: two post pages answer 403 -> 「失败 2」, marker kept, the next run scans everything; the same two
    posts failing in that full scan -> no more forced scans, their links in the log."""
    by_post = populate(site, og_tmp)
    bad = ids(site, 2, 5)
    for pid in bad:
        for p in by_post[pid]:
            p.unlink()
    site.forbidden.update(bad)
    em, rec = run(og_tmp)                                      # incremental check: both posts are new
    assert sorted(site.post_ids()) == sorted(bad) and len(site.kinds("list")) == 2
    assert em.fail == 2 and sorted(_post_of(p) for p in rec.files("fail")) == sorted(bad)
    assert all(e["msg"].startswith("作品提取失败") and "403" in e["msg"]
               for e in rec.events if e.get("t") == "file" and e.get("status") == "fail")
    st = _marker(og_tmp)
    assert st["kind"] == "failed" and st["rounds"] == 1 and sorted(_post_of(n) for n in st["failed"]) == sorted(bad)
    assert not em.incomplete and STOP in rec.logs()
    # the next run (a subscription check / 重试) scans everything: every listing page, and the two failed posts are
    # requested again - no page of a complete post (v0.11: it used to request all 40)
    site.requests.clear()
    em, rec = run(og_tmp)
    assert "上次有文件下载失败" in rec.logs() and STOP not in rec.logs()
    assert sorted(site.post_ids()) == sorted(bad) and len(site.kinds("list")) == 3
    assert em.fail == 2
    st = _marker(og_tmp)
    assert st["kind"] == "gaveup" and "不再为它们强制完整扫描" in rec.logs()
    assert all(pid in rec.logs() for pid in bad)
    # given up: the next check is incremental again (the two posts are still tried, nothing else)
    site.requests.clear()
    em, rec = run(og_tmp)
    assert FULL not in rec.logs() and STOP in rec.logs() and len(site.kinds("list")) == 2    # posts 6..15 + stop
    assert sorted(site.post_ids()) == sorted(bad) and _marker(og_tmp)["kind"] == "gaveup"
    # the posts come back.  v0.12 (G2): a check 「只补新内容」 never clears a gaveup marker unless what it names is
    # on disk again (this dry run writes nothing); a full scan that finds them all clears it
    site.forbidden.clear()
    run(og_tmp)
    assert _marker(og_tmp)["kind"] == "gaveup"
    run(og_tmp, incremental=0)
    assert _marker(og_tmp) == {}


def test_post_failure_with_gallery_dl_status_0_does_not_clear_the_marker(site, og_tmp):
    """A post page without video URLs: gallery-dl logs "Failed to extract post" but its status stays 0 -- the
    marker of an earlier interrupted run used to be cleared right there."""
    from cozone.engines.common import IncompleteMarker

    broken = ids(site, 4)[0]
    site.detail_patch[broken] = {"video": {"format": "mp4"}}
    IncompleteMarker(og_tmp / "tiktok" / USER).set("earlier")
    em, rec = run(og_tmp, incremental=0)
    assert em.fail == 1 and _post_of(rec.files("fail")[0]) == broken
    assert _marker(og_tmp)["kind"] == "failed"


def test_listing_page_that_keeps_failing_marks_the_listing_incomplete(site, og_tmp):
    site.list_fail_after = 2                                   # page 3 never answers properly
    em, rec = run(og_tmp, incremental=0, timeout=0.01)
    assert "failed to retrieve creator/item_list page 3" in rec.logs()
    assert len(site.post_ids()) == 30 and em.ok > 0
    assert em.incomplete and _marker(og_tmp)["kind"] == "interrupted"
    assert "列表获取中断" in rec.logs() and "共 40" not in rec.logs(), "a cut listing is not counted"


def test_listing_shorter_than_the_video_count_is_capped(site, og_tmp, monkeypatch):
    site.video_count = 120                                     # the profile says 120, the listing gives 40
    em, rec = run(og_tmp, incremental=0)
    assert "TikTok 列出 40 / 共 120 个作品" in rec.logs()
    assert "TikTok 未登录只列出 40 / 120 个作品" in rec.logs()
    assert em.incomplete and _marker(og_tmp)["kind"] == "cap"
    # an anonymous subscription check is not forced to scan everything (it cannot get further anyway)
    populate(site, og_tmp)
    em, rec = run(og_tmp)
    assert FULL not in rec.logs() and len(site.kinds("list")) == 1 and STOP in rec.logs()
    assert not em.incomplete and _marker(og_tmp)["kind"] == "cap"
    # with cookies: one full scan; still short -> 「只列出」 (no cap: a logged-in run got what there is)
    jar = og_tmp / "cookies.txt"
    jar.write_text("# Netscape HTTP Cookie File\n.tiktok.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\tuser\n", "utf-8")
    site.requests.clear()
    em, rec = run(og_tmp, cookies={"file": str(jar)})
    # the whole listing (every page); the posts are all on disk, so no post page (v0.11)
    assert "上次未登录时只列出了部分作品" in rec.logs() and len(site.kinds("list")) == 3 and site.post_ids() == []
    assert "TikTok 只列出 40 / 120 个作品" in rec.logs() and em.incomplete
    st = _marker(og_tmp)
    assert st["kind"] == "short" and st["rounds"] == 1
    # the profile count matches again: nothing to report, the marker goes away with a full listing
    site.video_count = None
    site.requests.clear()
    em, rec = run(og_tmp, cookies={"file": str(jar)})
    assert "TikTok 列出 40 / 共 40 个作品" in rec.logs() and not em.incomplete and _marker(og_tmp) == {}


def test_a_listing_cut_by_its_limit_or_dates_is_never_judged_by_the_count(site, og_tmp):
    site.video_count = 500
    em, rec = run(og_tmp, incremental=0, max_items=5)                  # stopped at 最多 5 条
    assert "共 500" not in rec.logs() and not em.incomplete
    em, rec = run(og_tmp, incremental=0, date_from=time.strftime("%Y%m%d", time.localtime(NOW - 10 * 86400)))
    assert "共 500" not in rec.logs() and not em.incomplete           # stopped at an older post
    # a date range / 最多 N 条 that cut nothing listed everything: as short as without them (test_marker_model:
    # an anonymous listing that ended at the platform cap inside the range)
    for opts in ({"date_from": "20000101"}, {"max_items": 100}):
        em, rec = run(og_tmp, incremental=0, **opts)
        assert "TikTok 未登录只列出 40 / 500 个作品" in rec.logs() and em.incomplete


def test_users_cookies_txt_is_never_rewritten(site, og_tmp):
    """gallery-dl's default ``cookies-update`` writes the session's cookies back into the loaded cookies.txt;
    the site sets msToken / tt_chain_token / ttwid on every answer."""
    jar = og_tmp / "cookies.txt"
    jar.write_bytes(b"# Netscape HTTP Cookie File\n"
                    b".tiktok.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\tuser-login\n")
    before = jar.read_bytes()
    em, rec = run(og_tmp, incremental=0, cookies={"file": str(jar)})
    assert em.ok > 0 and site.requests and all(c.get("sessionid") == "user-login" for _, _, c in site.requests)
    assert any(c.get("msToken") == "server-ms" for _, _, c in site.requests[1:]), "the session did get new cookies"
    assert jar.read_bytes() == before
    assert not (og_tmp / "cookies.txt.tmp").exists()
