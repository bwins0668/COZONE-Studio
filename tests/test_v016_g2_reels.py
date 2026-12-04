"""v0.16 G2, Instagram profiles through gallery-dl (in the audit's order) - offline: gallery-dl's own Instagram
extractors (the user dispatcher, posts, Reels, stories, highlights) and its job, with the requests of their API object
(``InstagramAPI``) answered by a fake that counts them; the media from a 127.0.0.1 server; the real Instagram engine's
gallery-dl run (``InstagramEngine._run_gdl`` -> ``run_gallery_dl(instagram=True)``):

* (a) the Reels list answers the reels already in the author folder (files there before the run, a deletion record, a
  post this run's grid queued) without their per-reel detail request: 30 reels, 10 of them in the grid -> at most 20
  detail requests and 20 new reels on the first download; a second run makes none; an update with new reels makes one
  per new reel
* (b) one streak per section counting only files that were there before the run: a first download never stops early,
  an update stops each section by itself
* (c) stories and highlights get no streak; an update reads the newest 10 highlight albums only
* a gallery-dl without the names the helpers use: the run as in v0.15, and a log line says so
* redirects: the challenge page -> NeedVerifyError, the home page -> the scheduler is told (reason soft_block with the
  section) and no further section is requested; nothing saved -> SoftBlockError
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from cozone.core.errors import NeedVerifyError, SoftBlockError
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base, gdl_compat
from cozone.engines import gdl_runner as GDL
from cozone.engines import instagram_engine as IG

T0 = int(datetime(2026, 11, 1, 12, tzinfo=timezone.utc).timestamp())
USER = "author"


class _Media(ThreadingHTTPServer):
    """127.0.0.1: any /m/<name> is a small file (the CDN of the fake posts)."""

    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


@pytest.fixture
def cdn():
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            body = b"M" * 300
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Type", "application/octet-stream")
            self.end_headers()
            self.wfile.write(body)

    srv = _Media(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(base, "DRY_RUN", False)
    base.set_ignore_deleted(False)


class Recorder:
    def __init__(self):
        self.events: list[dict] = []

    def write(self, s):
        for line in s.splitlines():
            self.events.append(parse_line(line))

    def flush(self):
        pass

    def text(self) -> str:
        return "\n".join(e.get("msg", "") for e in self.events if e.get("t") == "log")

    def of(self, t: str) -> list[dict]:
        return [e for e in self.events if e.get("t") == t]


class FakeIG:
    """What ``InstagramAPI`` answers for @author: a grid, a Reels tab, stories and highlight albums; every call is
    counted (``calls``), ``media`` (one reel's detail request) by shortcode."""

    def __init__(self, cdn: str, grid: list[str], reels: list[str], stories: int = 2, highlights: int = 3):
        self.cdn, self.grid, self.reels = cdn, list(grid), list(reels)
        self.stories, self.highlights = stories, highlights
        self.calls: dict[str, int] = {}
        self.media_codes: list[str] = []
        self.listed_reels = 0
        self.raise_at: dict[str, Exception] = {}        # API name -> what it raises (a redirect)
        self.album_items: dict[int, int] = {}           # highlight album n -> its number of items (default 1)
        self.private = False                            # gallery-dl warns that the posts are private
        self.lock = threading.Lock()

    def _count(self, name: str) -> None:
        with self.lock:
            self.calls[name] = self.calls.get(name, 0) + 1
        if name in self.raise_at:
            raise self.raise_at[name]

    def user_dict(self) -> dict:
        return {"pk": "4242", "id": "4242", "username": USER, "full_name": "Author", "is_private": False}

    def post(self, code: str, k: int) -> dict:
        reel = code.startswith("R")
        item = {"pk": f"{900000 + k}", "code": code, "taken_at": T0 - 3600 * k,
                "image_versions2": {"candidates": [{"url": f"{self.cdn}/m/{code}.jpg", "width": 9, "height": 9}]}}
        if reel:
            item["video_versions"] = [{"url": f"{self.cdn}/m/{code}.mp4", "width": 9, "height": 9}]
            item["media_type"], item["product_type"] = 2, "clips"
        return {**item, "caption": None, "user": self.user_dict()}

    def code_index(self, code: str) -> int:
        order = list(dict.fromkeys(self.reels + self.grid))
        return order.index(code)

    def install(self, monkeypatch):
        from gallery_dl.extractor import instagram as gig

        fake = self

        def user(api, handle, check_private=True):
            fake._count("user")
            if fake.private:                    # (gallery-dl's own words for a profile the login does not follow)
                api.extractor.log.warning("%s'%s posts are private", USER, "s")
            return fake.user_dict()

        def user_feed(api, handle):
            fake._count("user_feed")
            for code in fake.grid:
                yield fake.post(code, fake.code_index(code))

        def user_reels(api, handle):
            fake._count("user_reels")
            for code in fake.reels:
                with fake.lock:
                    fake.listed_reels += 1
                yield {"media": {"code": code, "pk": "x"}}

        def media(api, shortcode):
            with fake.lock:
                fake.media_codes.append(shortcode)
            fake._count("media")
            return iter([fake.post(shortcode, fake.code_index(shortcode))])

        def highlights_tray(api, handle):
            fake._count("highlights_tray")
            return [{"id": f"highlight:{h}"} for h in range(1, fake.highlights + 1)]

        def reels_media(api, reel_ids):
            fake._count("reels_media")
            out = []
            for rid in reel_ids:
                hl = str(rid).startswith("highlight:")
                n = int(str(rid).split(":")[-1]) if hl else 0
                items = [{"pk": f"{(n + 1) * 1000 + j}", "taken_at": T0 - 60 * j,
                          "image_versions2": {"candidates": [{"url": f"{fake.cdn}/m/s{n}_{j}.jpg", "width": 9,
                                                              "height": 9}]}}
                         for j in range(fake.album_items.get(n, 1) if hl else fake.stories)]
                out.append({"id": rid, "items": items, "user": fake.user_dict(), "seen": T0,
                            "latest_reel_media": T0, "title": f"H{n}"})
            return out

        for name, fn in (("user", user), ("user_feed", user_feed), ("user_reels", user_reels), ("media", media),
                         ("highlights_tray", highlights_tray), ("reels_media", reels_media)):
            monkeypatch.setattr(gig.InstagramAPI, name, fn)
        return self


def cookie_file(tmp: Path) -> Path:
    f = tmp / "ig_cookies.txt"
    f.write_text("# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\tTEST-VALUE\n",
                 "utf-8")
    return f


def make_spec(out: Path, **opts) -> TaskSpec:
    o = dict(sleep=0, timeout=5, captions=False, file_workers=2, chunks=1, stop_on_existing=10)
    o.update(opts)
    return TaskSpec(url=f"https://www.instagram.com/{USER}/", platform="instagram", kind="profile", out_dir=str(out),
                    options=TaskOptions(**o), cookies={"file": str(cookie_file(out))})


def run(spec) -> tuple[bool, Recorder, Emitter]:
    rec = Recorder()
    em = Emitter(rec)
    eng = IG.InstagramEngine()
    eng._gdl_login, eng._gdl_error = False, None
    got = eng._run_gdl(spec, em, "profile", USER, "")
    return got, rec, em


def folder(out: Path) -> Path:
    return out / "instagram" / USER


def reel_files(out: Path) -> set[str]:
    return {p.name.split("_")[1] for p in folder(out).glob("*_R*_1.mp4")}


GRID = [f"R{k:02d}" for k in range(10)] + [f"P{k:02d}" for k in range(5)]     # 10 reels and 5 photos on the grid
REELS = [f"R{k:02d}" for k in range(30)]                                        # the Reels tab: those 10 + 20 more


# ====================================================================== (a) + (b): the first download
def test_the_first_download_reads_the_whole_reels_tab_without_detail_requests_for_known_reels(cdn, og_tmp,
                                                                                              monkeypatch):
    ig = FakeIG(cdn, GRID, REELS).install(monkeypatch)
    got, rec, em = run(make_spec(og_tmp))
    assert got
    assert sorted(ig.media_codes) == REELS[10:], "detail requests only for the 20 reels the grid did not have"
    assert reel_files(og_tmp) == set(REELS), "every reel is on disk"
    assert em.ok == 15 + 20 + 2 + 3, (em.ok, em.skip)          # grid + reels-only + 2 stories + 3 highlights
    assert ig.listed_reels == 30 and "增量更新" not in rec.text(), "no early stop on a first download"
    assert ig.calls.get("reels_media", 0) >= 2, "stories and highlights were read"
    assert "10 条 Reels 已在作者文件夹里" in rec.text()


# ====================================================================== the second run / an update
def test_a_second_run_requests_no_detail_for_reels_on_disk(cdn, og_tmp, monkeypatch):
    ig = FakeIG(cdn, GRID, REELS).install(monkeypatch)
    run(make_spec(og_tmp))
    ig.media_codes.clear()
    ig.listed_reels = 0
    got, rec, em = run(make_spec(og_tmp))
    assert got and ig.media_codes == [], "0 detail requests for reels already on disk"
    assert em.ok == 0
    assert ig.listed_reels <= 11, "the Reels streak stops the list by itself"
    assert "增量更新（Reels）：连续 10 个作品" in rec.text() and "增量更新（帖子）：连续 10 个作品" in rec.text()


def test_an_update_requests_one_detail_per_new_reel(cdn, og_tmp, monkeypatch):
    ig = FakeIG(cdn, GRID, REELS).install(monkeypatch)
    run(make_spec(og_tmp))
    ig.reels = ["R90", "R91"] + REELS                        # two new reels, only on the Reels tab
    ig.media_codes.clear()
    got, rec, em = run(make_spec(og_tmp))
    assert ig.media_codes == ["R90", "R91"], "at most one detail request per new reel"
    assert {"R90", "R91"} <= reel_files(og_tmp) and em.ok == 2


def test_a_deleted_reel_is_answered_from_its_record(cdn, og_tmp, monkeypatch):
    ig = FakeIG(cdn, GRID, REELS).install(monkeypatch)
    run(make_spec(og_tmp))
    f = folder(og_tmp)
    gone = next(f.glob("*_R15_1.mp4"))
    (f / base.DELETED_FILE).write_text(gone.name + "\n", "utf-8")
    gone.unlink()
    ig.reels = ["R15"] + [r for r in REELS if r != "R15"]
    ig.media_codes.clear()
    got, rec, em = run(make_spec(og_tmp, stop_on_existing=0))  # a full scan: the whole tab
    assert "R15" not in ig.media_codes and not gone.exists(), "a deleted reel is neither asked for nor downloaded"
    assert ig.media_codes == []


# ====================================================================== (c) stories / highlights
def test_stories_and_highlights_are_never_stopped_and_an_update_reads_ten_albums(cdn, og_tmp, monkeypatch):
    ig = FakeIG(cdn, GRID, REELS, stories=4, highlights=14).install(monkeypatch)
    got, rec, em = run(make_spec(og_tmp))
    assert em.ok == 15 + 20 + 4 + 14, em.ok                 # grid, reels-only, 4 stories, 14 albums of one each
    assert ig.calls["reels_media"] == 1 + 3, "the first download reads all 14 albums (5 per request)"
    ig.calls.clear()
    got, rec, em = run(make_spec(og_tmp))
    assert ig.calls["reels_media"] == 1 + 2, "an update reads the newest 10 albums only"
    assert em.skip >= 4 + 10 and "更新只看最近 10 个精选集（其余 4 个留到完整扫描）" in rec.text()
    ig.calls.clear()
    run(make_spec(og_tmp, stop_on_existing=0))                  # a full scan: all of them again
    assert ig.calls["reels_media"] == 1 + 3


def test_an_update_still_reads_a_highlight_album_after_the_posts_and_reels_streaks(cdn, og_tmp, monkeypatch):
    """(c) the highlights inherit no streak: posts and Reels stop at their own streaks, yet an album further down the
    tray that got a new item since the last run is still read (a carried-over count would stop at the first album)."""
    ig = FakeIG(cdn, GRID, REELS, stories=2, highlights=5).install(monkeypatch)
    run(make_spec(og_tmp))
    ig.album_items[4] = 2                                   # the 4th album got a second item since the last run
    got, rec, em = run(make_spec(og_tmp))
    assert em.ok == 1, (em.ok, em.skip)
    assert "增量更新（帖子）：连续 10 个作品" in rec.text() and "增量更新（Reels）：连续 10 个作品" in rec.text()
    assert not any("精选" in line and "增量更新" in line for line in rec.text().splitlines())


# ====================================================================== gallery-dl without the names
def test_without_the_names_the_run_is_as_before_and_says_so(cdn, og_tmp, monkeypatch):
    ig = FakeIG(cdn, GRID, REELS).install(monkeypatch)
    monkeypatch.setattr(gdl_compat, "ig_sections_missing",
                        lambda: ["gallery_dl.extractor.instagram.InstagramAPI.media"])
    got, rec, em = run(make_spec(og_tmp))
    assert "Instagram 分段检查不可用（gallery-dl 缺少 gallery_dl.extractor.instagram.InstagramAPI.media）" in rec.text()
    assert ig.media_codes[:10] == REELS[:10], "the v0.15 Reels list: a detail request for every reel it looks at"
    assert "条 Reels 已在作者文件夹里" not in rec.text()


def test_the_compat_table_has_the_names_and_the_import_test_checks_them():
    assert gdl_compat.ig_sections_missing() == []
    assert gdl_compat.PLATFORM_MODULES["gallery_dl.extractor.instagram"] == "instagram"
    assert not any(m.startswith("gallery_dl.extractor.instagram") for m in gdl_compat.runtime_missing(platform="x"))


def test_a_missing_name_is_found(monkeypatch):
    from gallery_dl.extractor import instagram as gig

    monkeypatch.delattr(gig.InstagramAPI, "highlights_tray")
    gone = ["gallery_dl.extractor.instagram.InstagramAPI.highlights_tray"]
    assert gdl_compat.ig_sections_missing() == gone
    assert gdl_compat.missing("gallery_dl") == gone, "the import test refuses such a version"


# ====================================================================== redirects
def _abort(page: str):
    from gallery_dl import exception

    target = {"challenge": "challenge/", "home": "", "login": "accounts/login/"}[page]
    return exception.AbortExtraction(f"HTTP redirect to {page} page (https://www.instagram.com/{target})")


def test_a_home_redirect_in_the_reels_section_tells_the_scheduler_and_stops_the_run(cdn, og_tmp, monkeypatch):
    ig = FakeIG(cdn, GRID, REELS).install(monkeypatch)
    ig.raise_at["user_reels"] = _abort("home")
    got, rec, em = run(make_spec(og_tmp))
    assert got and em.ok == 15, "the grid's files are kept"
    reasons = rec.of("reason")
    assert reasons == [{"t": "reason", "code": "soft_block", "section": "Reels"}], reasons
    assert ig.calls.get("reels_media", 0) == 0 and ig.calls.get("highlights_tray", 0) == 0, \
        "no further section is requested after the redirect"
    assert "Instagram 把请求跳回了首页（读取 Reels 时；通常是请求太频繁）：已下载的文件保留" in rec.text()
    assert em.incomplete, "the listing is cut there (the folder marker forces a full scan next time)"


def test_a_home_redirect_before_any_file_is_a_soft_block_error(cdn, og_tmp, monkeypatch):
    ig = FakeIG(cdn, GRID, REELS).install(monkeypatch)
    ig.raise_at["user_feed"] = _abort("home")
    spec = make_spec(og_tmp)
    rec = Recorder()
    em = Emitter(rec)
    with pytest.raises(SoftBlockError, match="读取帖子时"):
        IG.InstagramEngine().run(spec, em)
    assert rec.of("reason") == [{"t": "reason", "code": "soft_block", "section": "帖子"}]
    assert ig.calls.get("user_reels", 0) == 0 and em.ok == 0


def test_a_challenge_redirect_is_need_verify_without_an_anonymous_route(cdn, og_tmp, monkeypatch):
    ig = FakeIG(cdn, GRID, REELS).install(monkeypatch)
    ig.raise_at["user_feed"] = _abort("challenge")
    anon = []
    monkeypatch.setattr(IG, "make_session", lambda *a, **k: anon.append(1) or pytest.fail("anonymous request"))
    with pytest.raises(NeedVerifyError, match="Instagram 要求验证这个账号"):
        IG.InstagramEngine().run(make_spec(og_tmp), Emitter(Recorder()))
    assert anon == [] and ig.calls.get("user_reels", 0) == 0


def test_a_private_profile_in_login_mode_says_so_without_an_anonymous_route(cdn, og_tmp, monkeypatch):
    ig = FakeIG(cdn, [], [], stories=0, highlights=0).install(monkeypatch)
    ig.private = True
    monkeypatch.setattr(IG, "make_session", lambda *a, **k: pytest.fail("anonymous request"))
    rec = Recorder()
    with pytest.raises(IG.PermanentError, match="@author 是私密账号：你登录的账号没有关注它，无法下载"):
        IG.InstagramEngine().run(make_spec(og_tmp), Emitter(rec))
    assert rec.of("reason") == [{"t": "reason", "code": "private"}]


def test_a_logged_in_profile_with_nothing_in_it_is_no_failure_of_the_login():
    assert IG.LOGIN_NOTHING == "登录模式：没有符合条件的新作品"


def test_the_new_hints_match_only_the_redirect_lines():
    assert GDL.redirect_page("HTTP redirect to challenge page (https://www.instagram.com/challenge/)") == "challenge"
    assert GDL.redirect_page("[instagram][error] HTTP redirect to home page (https://www.instagram.com/)") == "home"
    assert GDL.redirect_page("HTTP redirect to login page (https://www.instagram.com/accounts/login/)") == "login"
    for line in ("429 Too Many Requests", "challenge accepted", "home page", "redirect to login", ""):
        assert GDL.redirect_page(line) == "" or line == "redirect to login"
    assert not GDL.CHALLENGE_HINTS.search("HTTP redirect to login page (https://www.instagram.com/accounts/login/)")
