"""Offline replay of recorded platform responses through the engines (tests/fixtures/<platform>/*.json,
recorded once with tests/fixtures/record_fixtures.py from public content and scrubbed).

The HTTP layer is replaced by ``FakeSession`` (routes URLs to fixture bodies) and the downloader by
``FakeDownloader`` (records what would be fetched), so every engine's *parsing and selection* logic
runs for real: caption text, media URL choice, file-name date prefix, pinned-post handling, date
filter, incremental streak and the NeedLogin / permanent / rate-limited error paths.

Robustness notes: dates are asserted through the engines' own helpers (``common.day_str`` /
``weibo_engine._ymd`` ...) instead of hard-coded strings, and error expectations accept both the legacy
``base.NeedLogin`` and the ``core.errors`` subclasses.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import pytest
import requests

from cozone.core import errors as E
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base, common
from cozone.engines.base import NeedLogin as BaseNeedLogin
from cozone.engines.base import ext_from_url

FIX = Path(__file__).resolve().parent / "fixtures"
day_str = common.day_str

NEED_LOGIN = (BaseNeedLogin, E.NeedLoginError)
PERMANENT = (E.PermanentError, ValueError)
RATE_LIMITED = (E.RateLimitedError,)
ANY_FAILURE = (E.EngineError, RuntimeError, ValueError, IOError)


def load(platform: str, name: str):
    return json.loads((FIX / platform / f"{name}.json").read_text("utf-8"))["data"]


# ---------------------------------------------------------------- doubles
class FakeEm:
    """Records every event an engine emits (same API as core.events.Emitter)."""

    def __init__(self):
        self.logs: list[tuple[str, str]] = []
        self.files: list[tuple[str, str, str]] = []
        self.errors: list[str] = []
        self.total = 0
        self.ok = self.skip = self.fail = 0
        self.incomplete: list[str] = []
        self.dry_runs: list[str] = []            # paths reported with dry_run=True
        self.local_fail = 0                      # v0.12: fails this machine caused (Emitter.file(local=True))
        self.local_files: list[tuple[str, str]] = []

    def log(self, msg, level="info"):
        self.logs.append((level, str(msg)))

    def warn(self, msg):
        self.log(msg, "warn")

    def add_total(self, n=1):
        self.total += n

    def file(self, status, path, msg="", dry_run=False, local=False):
        if local and status not in ("ok", "skip"):
            # v0.12 (Emitter contract C4): counted as a fail, never a failed file of the listing's marker
            self.fail += 1
            self.local_fail += 1
            self.local_files.append((str(path), msg))
            return
        self.files.append((status, str(path), msg))
        if dry_run:
            self.dry_runs.append(str(path))
        if status == "ok":
            self.ok += 1
        elif status == "skip":
            self.skip += 1
        else:
            self.fail += 1

    def bytes(self, *a, **k):
        pass

    def error(self, msg, need_login=False, **k):
        self.errors.append(str(msg))

    def done(self):
        pass

    def mark_incomplete(self, reason=""):
        self.incomplete.append(str(reason))

    def text(self, level=None) -> str:
        return "\n".join(m for lv, m in self.logs if level is None or lv == level)


class _Pool:
    def __init__(self):
        self.jobs: list = []

    def submit(self, fn, *a, **k):
        self.jobs.append((fn, a, k))

        class _F:
            def result(self_inner):
                return None
        return _F()

    def shutdown(self, wait=True):
        pass


class FakeDownloader:
    """Stands in for base.MediaDownloader: records add() calls, "downloads" instantly, never touches
    the network.  ``files`` = [(url_or_list, Path, headers)]."""

    instances: list = []

    def __init__(self, spec, em, session=None, retries=3):
        self.spec, self.em, self.session = spec, em, session
        self.files: list = []
        self.sizes: dict = {}                    # file name -> size hint passed to add()
        self.added = 0
        self.pool = _Pool()
        FakeDownloader.instances.append(self)

    def add(self, url, path, headers=None, size=None) -> bool:
        path = Path(path)
        self.added += 1
        self.em.add_total(1)
        self.files.append((url, path, headers or {}))
        self.sizes[path.name] = size
        existed = base.file_exists(path)
        if not existed and base.over_size_cap(size, self.spec):      # same contract as MediaDownloader.add
            self.em.file("skip", str(path), base.cap_message(self.spec))
            return False
        if base.is_dry_run(self.spec):
            return base.report_planned(self.em, path, existed)
        self.em.file("skip" if existed else "ok", str(path), "已存在" if existed else "")
        return existed

    def submit(self, fn, *a, count=True, **k):
        if count:
            self.added += 1
            self.em.add_total(1)
        return self.pool.submit(fn, *a, **k)

    def fetch(self, url, path, headers=None):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"x")

    def wait(self):
        pass

    @property
    def names(self) -> list[str]:
        return sorted(p.name for _, p, _ in self.files)


class FakeResponse:
    def __init__(self, status=200, text="", url="", headers=None, body=None):
        self.status_code = status
        self.ok = 200 <= status < 300
        self._text = json.dumps(body, ensure_ascii=False) if body is not None else text
        self.url = url
        self.headers = headers or {}
        self.content = self._text.encode("utf-8")

    @property
    def text(self):
        return self._text

    def json(self):
        return json.loads(self._text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_content(self, n):
        yield self.content


class FakeSession:
    """requests.Session double: ``routes`` = [(predicate(method, url, kw) | substring, responder)]."""

    def __init__(self):
        self.headers: dict = {}
        self.cookies = requests.cookies.RequestsCookieJar()
        self.proxies: dict = {}
        self.routes: list = []
        self.calls: list[tuple[str, str, dict]] = []

    def route(self, match, responder):
        self.routes.append((match, responder))
        return self

    def _dispatch(self, method, url, **kw):
        self.calls.append((method, url, kw))
        for match, responder in self.routes:
            hit = match(method, url, kw) if callable(match) else (match in url)
            if hit:
                r = responder(method, url, kw) if callable(responder) else responder
                if isinstance(r, FakeResponse) and not r.url:
                    r.url = url
                return r
        return FakeResponse(404, "", url)

    def get(self, url, **kw):
        return self._dispatch("GET", url, **kw)

    def post(self, url, **kw):
        return self._dispatch("POST", url, **kw)

    def mount(self, *a, **k):
        pass


def spec_for(platform: str, url: str, out_dir: Path, kind: str = "profile", **opts) -> TaskSpec:
    o = dict(sleep=0, timeout=5, captions=True, file_workers=1)
    o.update(opts)
    return TaskSpec(url=url, platform=platform, kind=kind, out_dir=str(out_dir), options=TaskOptions(**o))


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    for mod in ("cozone.engines.ig_api", "cozone.engines.instagram_engine", "cozone.engines.threads_engine",
                "cozone.engines.weibo_engine", "cozone.engines.bilibili_engine", "cozone.engines.x_engine",
                "cozone.engines.ytdl_runner"):
        m = __import__(mod, fromlist=["time"])
        if hasattr(m, "time"):
            monkeypatch.setattr(m.time, "sleep", lambda s: None, raising=False)
    FakeDownloader.instances.clear()


def _txt(folder: Path, stem: str) -> str:
    return (folder / f"{stem}.txt").read_text("utf-8")


# ====================================================================== Instagram
from cozone.engines import ig_api  # noqa: E402
from cozone.engines import instagram_engine as IGE  # noqa: E402

IG_PROFILE_HTML = ('<html><script>"LSD",[],{"token":"lsd-token"}</script>'
                   '<script>{"profile_id":"528817151","is_private":false}</script></html>')


def ig_session(timeline=None, post=None, limited=False, page_html=IG_PROFILE_HTML, status=200):
    s = FakeSession()
    s.route(ig_api.ROOT + "/api/graphql", lambda m, u, kw: (
        FakeResponse(429, '{"require_login":true}') if limited else
        FakeResponse(200, body={"data": (timeline if kw["data"]["fb_api_req_friendly_name"] == ig_api.Q_TIMELINE
                                         else {"xig_polaris_media": {"if_not_gated_logged_out": post}})})))
    s.route(lambda m, u, kw: u.startswith(ig_api.ROOT + "/") and "/api/" not in u,
            lambda m, u, kw: FakeResponse(status, page_html, u))
    return s


@pytest.fixture
def ig(monkeypatch):
    def make(og_tmp, url, **kw):
        timeline = kw.pop("timeline", load("instagram", "timeline_page1"))
        post = kw.pop("post", load("instagram", "post"))
        sess = ig_session(timeline, post, limited=kw.pop("limited", False), page_html=kw.pop("page_html", IG_PROFILE_HTML))
        monkeypatch.setattr(IGE, "make_session", lambda spec, headers=None: sess)
        monkeypatch.setattr(IGE, "MediaDownloader", FakeDownloader)
        sp = spec_for("instagram", url, og_tmp, kind=kw.pop("kind", "profile"), **kw)
        em = FakeEm()
        return IGE.InstagramEngine(), sp, em, sess
    return make


def _ig_expected(node) -> list[str]:
    day, code = day_str(node["taken_at"]), node["code"]
    out = []
    for n, item in enumerate(ig_api.media_items(node), 1):
        if ig_api.is_video(item):
            out.append(f"{day}_{code}_{n}.mp4")
        else:
            out.append(f"{day}_{code}_{n}{ext_from_url(ig_api.best_image(item))}")
    return out


def test_ig_profile_replays_timeline_files_captions_and_dates(ig, og_tmp):
    eng, spec, em, sess = ig(og_tmp, "https://www.instagram.com/nasa/")
    eng.run(spec, em)
    dl = FakeDownloader.instances[-1]
    nodes = [e["node"] for e in load("instagram", "timeline_page1")["xdt_get_owner_to_timeline_media_logged_out"]["edges"]]
    expected = sorted(n for node in nodes for n in _ig_expected(node))
    assert dl.names == expected and len(expected) == 9
    folder = og_tmp / "instagram" / "nasa"
    assert all(p.parent == folder for _, p, _ in dl.files)
    # every file name starts with the Asia/Shanghai day of the post, never 00000000
    assert all(re.match(r"^20\d{6}_", n) for n in dl.names)
    for node in nodes:
        txt = _txt(folder, f"{day_str(node['taken_at'])}_{node['code']}")
        assert "平台: Instagram" in txt and "作者: @nasa" in txt
        assert f"链接: https://www.instagram.com/p/{node['code']}/" in txt
        assert ig_api.caption_text(node).strip().splitlines()[0] in txt
        d = day_str(node["taken_at"])
        assert f"发布时间: {d[:4]}-{d[4:6]}-{d[6:]}" in txt
    assert "已到主页末尾" in em.text() and em.total == 9
    assert not (folder / common.INCOMPLETE_FILE).exists()
    # the GraphQL request carried the owner id from the profile page and the LSD token
    gql = [c for c in sess.calls if c[1].endswith("/api/graphql")]
    assert gql and json.loads(gql[0][2]["data"]["variables"])["owner_id"] == "528817151"
    assert gql[0][2]["headers"]["X-FB-LSD"] == "lsd-token"


def test_ig_profile_pinned_posts_and_date_filter(ig, og_tmp):
    nodes = [e["node"] for e in load("instagram", "timeline_page1")["xdt_get_owner_to_timeline_media_logged_out"]["edges"]]
    days = [day_str(n["taken_at"]) for n in nodes]
    # the recorded grid starts with three pinned (older) posts and ends with the newest one
    assert days[3] > max(days[:3])
    # date_from newer than the pinned posts: the three pinned entries are skipped, the newest is kept
    eng, spec, em, _ = ig(og_tmp / "a", "https://www.instagram.com/nasa/", date_from=days[3])
    eng.run(spec, em)
    dl = FakeDownloader.instances[-1]
    assert dl.names == sorted(_ig_expected(nodes[3])) and "3 个不在日期范围内" in em.text()
    # date_from after everything: the 4th (non-pinned) older post stops the listing
    eng, spec, em, _ = ig(og_tmp / "b", "https://www.instagram.com/nasa/", date_from="20991231")
    eng.run(spec, em)
    assert FakeDownloader.instances[-1].files == [] and "停止" in em.text()
    # date_to before the newest: only posts up to that day are downloaded
    cut = sorted(days)[1]
    eng, spec, em, _ = ig(og_tmp / "c", "https://www.instagram.com/nasa/", date_to=cut)
    eng.run(spec, em)
    kept = [n for n, d in zip(nodes, days, strict=False) if d <= cut]
    assert FakeDownloader.instances[-1].names == sorted(x for n in kept for x in _ig_expected(n))


def test_ig_profile_options_max_items_reels_and_images_only(ig, og_tmp):
    eng, spec, em, _ = ig(og_tmp / "a", "https://www.instagram.com/nasa/", max_items=1, captions=False)
    eng.run(spec, em)
    assert len(FakeDownloader.instances[-1].files) == 1 and "达到数量上限" in em.text()
    assert not list((og_tmp / "a").rglob("*.txt"))
    eng, spec, em, _ = ig(og_tmp / "b", "https://www.instagram.com/nasa/reels/")
    eng.run(spec, em)
    assert all(n.endswith(".mp4") for n in FakeDownloader.instances[-1].names) and "Reels" in em.text()
    eng, spec, em, _ = ig(og_tmp / "c", "https://www.instagram.com/nasa/", videos=False)
    eng.run(spec, em)
    assert not any(n.endswith(".mp4") for n in FakeDownloader.instances[-1].names)
    assert len(FakeDownloader.instances[-1].files) == 8


def test_ig_incremental_streak_stops_on_existing_posts(ig, og_tmp):
    eng, spec, em, _ = ig(og_tmp, "https://www.instagram.com/nasa/", captions=False)
    eng.run(spec, em)
    first = FakeDownloader.instances[-1]
    for _, p, _ in first.files:                       # "download" everything
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    eng, spec, em, _ = ig(og_tmp, "https://www.instagram.com/nasa/", captions=False, stop_on_existing=2)
    eng.run(spec, em)
    second = FakeDownloader.instances[-1]
    assert em.skip == len(second.files) and em.ok == 0
    assert len(second.files) < len(first.files) and "增量更新" in em.text()


def test_ig_single_post_and_need_login_paths(ig, og_tmp):
    post = load("instagram", "post")
    eng, spec, em, _ = ig(og_tmp, f"https://www.instagram.com/reel/{post['code']}/", kind="single")
    eng.run(spec, em)
    dl = FakeDownloader.instances[-1]
    assert dl.names == _ig_expected(post) == [f"{day_str(post['taken_at'])}_{post['code']}_1.mp4"]
    url = dl.files[0][0]
    assert url == ig_api.video_plan(post, False)["url"] and ".mp4" in url
    assert post["caption"]["text"].splitlines()[0] in _txt(og_tmp / "instagram" / "nasa", f"{day_str(post['taken_at'])}_{post['code']}")
    for url in ("https://www.instagram.com/stories/nasa/", "https://www.instagram.com/stories/highlights/123/",
                "https://www.instagram.com/nasa/tagged/"):
        eng, spec, em, _ = ig(og_tmp, url)
        with pytest.raises(NEED_LOGIN):
            eng.run(spec, em)
    eng, spec, em, _ = ig(og_tmp, "https://www.instagram.com/explore/")
    with pytest.raises(PERMANENT):
        eng.run(spec, em)


def test_ig_rate_limit_and_private_and_missing_user(ig, og_tmp):
    eng, spec, em, _ = ig(og_tmp, "https://www.instagram.com/nasa/", limited=True)
    with pytest.raises((*RATE_LIMITED, *NEED_LOGIN)) as ei:
        eng.run(spec, em)
    assert "限" in str(ei.value)
    # private account with an empty timeline -> NeedLogin
    empty = {"xdt_get_owner_to_timeline_media_logged_out": {"edges": [], "page_info": {"has_next_page": False}}}
    html = IG_PROFILE_HTML.replace('"is_private":false', '"is_private":true')
    eng, spec, em, _ = ig(og_tmp, "https://www.instagram.com/someone/", timeline=empty, page_html=html)
    with pytest.raises(NEED_LOGIN) as ei:
        eng.run(spec, em)
    assert "私密" in str(ei.value)
    # unknown user: profile page 404 + api 404 -> permanent
    sess = FakeSession()
    sess.route("web_profile_info", FakeResponse(404, "{}"))
    sess.route(ig_api.ROOT, FakeResponse(404, "", ""))
    eng = IGE.InstagramEngine()
    cl = ig_api.IGClient(sess)
    with pytest.raises(LookupError):
        cl.user_info("nobody_here")


def test_ig_cookie_mode_uses_gallery_dl(ig, og_tmp, monkeypatch):
    calls = []

    def fake_gdl(spec, em, url, **kw):
        calls.append((url, kw))
        em.file("ok", str(Path(spec.out_dir) / "instagram" / "nasa" / "x.jpg"))
        return 0
    from cozone.engines import gdl_runner
    monkeypatch.setattr(gdl_runner, "run_gallery_dl", fake_gdl)
    eng, spec, em, _ = ig(og_tmp, "https://www.instagram.com/nasa/")
    spec.cookies = {"file": str(og_tmp / "c.txt")}
    eng.run(spec, em)
    assert calls and calls[0][0] == "https://www.instagram.com/nasa/"
    kw = calls[0][1]
    assert kw["extractor_opts"]["instagram"]["include"] == "posts,reels,stories,highlights"
    assert kw["directory"] == ["instagram", "nasa"] and kw.get("date_field") == "date"
    assert "gallery-dl" in em.text()


# ------------------------------------------------------------------ ig_api unit
def test_ig_api_helpers_on_fixture():
    post = load("instagram", "post")
    assert ig_api.shortcode_to_id(post["code"]) == post["pk"]
    assert ig_api.shortcode_to_id("B") == "1" and ig_api.shortcode_to_id("BA") == "64"
    assert ig_api.shortcode_to_id("DeTUk4sDSp-" + "x" * 28) == post["pk"]       # private-post suffix
    assert ig_api.is_video(post) and ig_api.media_items(post) == [post]
    cands = post["image_versions2"]["candidates"]
    best = ig_api.best_image(post)
    assert best == max(cands, key=lambda c: c["width"] * c["height"])["url"]
    mpd = ('<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period>'
           '<AdaptationSet contentType="video"><Representation bandwidth="500" width="640" height="360" mimeType="video/mp4">'
           '<BaseURL>https://v/360.mp4?a=1&amp;b=2</BaseURL></Representation>'
           '<Representation bandwidth="2000" width="1080" height="1920" mimeType="video/mp4" codecs="avc1"><BaseURL>https://v/1080.mp4</BaseURL></Representation>'
           '</AdaptationSet><AdaptationSet contentType="audio"><Representation bandwidth="64" mimeType="audio/mp4"><BaseURL>https://v/a64.m4a</BaseURL></Representation>'
           '<Representation bandwidth="128" mimeType="audio/mp4"><BaseURL>https://v/a128.m4a</BaseURL></Representation></AdaptationSet></Period></MPD>')
    v, a = ig_api.parse_dash(mpd)
    assert (v["url"], v["h"], a["url"]) == ("https://v/1080.mp4", 1920, "https://v/a128.m4a")
    assert ig_api.parse_dash("<not xml") == (None, None)
    # the recorded manifest is truncated by the scrubber (>4000 chars): must degrade to "no dash", never raise
    assert ig_api.video_plan(post, can_mux=True)["url"] == ig_api.video_plan(post, can_mux=False)["url"]
    assert ig_api.video_plan(post, can_mux=False)["dash"] is None
    item = {"media_type": 2, "has_audio": True, "video_dash_manifest": mpd,
            "video_versions": [{"url": "https://v/p720.mp4", "height": 720, "width": 405}]}
    plan = ig_api.video_plan(item, True)
    assert (plan["url"], plan["dash"]) == ("https://v/p720.mp4", ("https://v/1080.mp4", "https://v/a128.m4a"))
    assert (plan["q"], plan["best_q"]) == (1080, 1080)
    item["video_versions"][0]["height"] = 1920
    assert ig_api.video_plan(item, True)["dash"] is None, "progressive already as tall as the best DASH stream"
    assert ig_api.video_plan({"media_type": 2}, True) is None
    assert ig_api.caption_text(post) == post["caption"]["text"]
    assert ig_api.caption_text({"caption": "plain"}) == "plain"
    assert ig_api.caption_text({"edge_media_to_caption": {"edges": [{"node": {"text": "legacy"}}]}}) == "legacy"
    assert ig_api.caption_text({"caption": None}) == ""
    # no sizes given: the first candidate without a "sNNNxNNN" resize marker is the original
    assert ig_api.best_image({"image_versions2": {"candidates": [
        {"url": "https://x/a.jpg?_nc_ht=1&stp=s640x640"}, {"url": "https://x/b.jpg?e=1"}]}}) == "https://x/b.jpg?e=1"
    assert ig_api.best_image({"display_url": "https://x/d.jpg"}) == "https://x/d.jpg"
    assert ig_api._find_conn({"a": {"b": {"edges": [], "page_info": {}}}}) == {"edges": [], "page_info": {}}
    page = '<script type="application/json">{"x":{"xig_polaris_media":{"if_not_gated_logged_out":{"code":"Z"}}}}</script>'
    assert ig_api._find_prefetched_media(page) == {"code": "Z"}
    assert ig_api._find_prefetched_media("<html></html>") is None


def test_ig_client_page_and_graphql_error_handling(monkeypatch):
    sess = FakeSession()
    sess.route("/accounts/login", FakeResponse(200, "", ig_api.ROOT + "/accounts/login/?next=x"))
    sess.route("/gone/", FakeResponse(404, ""))
    sess.route("/ok/", FakeResponse(200, '"LSD",[],{"token":"T"}'))
    cl = ig_api.IGClient(sess, sleep=0)
    with pytest.raises(ig_api.RateLimited):
        cl.page("/accounts/login")
    assert cl.page("/gone/") == "" and cl.page("/gone/") == ""          # cached
    assert "T" not in (cl.lsd or "") and cl.page("/ok/") and cl.lsd == "T"
    assert cl.csrf and sess.cookies.get("csrftoken")
    # graphql: an outdated doc_id (no "data") is rotated, then the discovery fallback, then RuntimeError
    bad = FakeSession()
    bad.route("/api/graphql", FakeResponse(200, '{"errors":[{"message":"bad doc"}]}'))
    bad.route(ig_api.ROOT, FakeResponse(200, '"LSD",[],{"token":"T"}'))
    cl2 = ig_api.IGClient(bad, sleep=0)
    monkeypatch.setattr(cl2, "_discover_doc_ids", lambda: False)
    with pytest.raises(RuntimeError) as ei:
        cl2.graphql(ig_api.Q_POST, {"media_id": "1"}, ig_api.ROOT)
    assert "接口已变化" in str(ei.value)
    # 401/429 -> RateLimited after the two waits (sleep patched out)
    lim = FakeSession()
    lim.route("/api/graphql", FakeResponse(401, "{}"))
    lim.route(ig_api.ROOT, FakeResponse(200, '"LSD",[],{"token":"T"}'))
    cl3 = ig_api.IGClient(lim, sleep=0)
    with pytest.raises(ig_api.RateLimited):
        cl3.graphql(ig_api.Q_POST, {"media_id": "1"}, ig_api.ROOT)
    # post(): gated content -> Gated
    gated = FakeSession()
    gated.route("/api/graphql", FakeResponse(200, '{"data":{"xig_polaris_media":{"if_not_gated_logged_out":null}}}'))
    gated.route(ig_api.ROOT, FakeResponse(200, '"LSD",[],{"token":"T"}'))
    with pytest.raises(ig_api.Gated):
        ig_api.IGClient(gated, sleep=0).post("ABC")
    # embed_images picks the widest srcset candidate
    emb = FakeSession()
    emb.route("/embed/captioned/", FakeResponse(200, '<img class="EmbeddedMediaImage" srcset="https://a/s.jpg 320w, https://a/l.jpg 1080w, https://a/m.jpg 640w">'))
    assert ig_api.IGClient(emb).embed_images("X") == ["https://a/l.jpg"]
    # user_info: page without id -> api fallback -> LookupError on 404; not-found page -> LookupError
    nf = FakeSession()
    nf.route("web_profile_info", FakeResponse(404, "{}"))
    nf.route(ig_api.ROOT, FakeResponse(200, "<html>Page Not Found</html>"))
    with pytest.raises(LookupError):
        ig_api.IGClient(nf).user_info("ghost")
    api_ok = FakeSession()
    api_ok.route("web_profile_info", FakeResponse(200, '{"data":{"user":{"id":"42","username":"Ghost","is_private":true}}}'))
    api_ok.route(ig_api.ROOT, FakeResponse(200, "<html></html>"))
    assert ig_api.IGClient(api_ok).user_info("ghost") == {"username": "Ghost", "id": "42", "is_private": True}


# ====================================================================== Threads
from cozone.engines import th_api  # noqa: E402
from cozone.engines import threads_engine as THE  # noqa: E402


def th_profile_html(fx, private=False) -> str:
    blob = {"require": [["ScheduledServerJS", "handle", None, [{"__bbox": {"require": [["x", "n", None, [{"__bbox": {
        "result": {"data": {"mediaData": fx["mediaData"]}}}}]]]}}]]]}
    pre = json.dumps(fx["preloader"], ensure_ascii=False, separators=(",", ":"))     # compact, like the real page
    priv = '"text_post_app_is_private":true' if private else '"text_post_app_is_private":false'
    return (f'<html><script>"LSD",[],{{"token":"th-lsd"}};{priv}</script><script>{pre}</script>'
            f'<script type="application/json" data-sjs>{json.dumps(blob, ensure_ascii=False)}</script></html>')


def th_post_html(post) -> str:
    blob = {"__bbox": {"result": {"data": {"data": {"edges": [{"node": {"thread_items": [{"post": post}]}}]}}}}}
    return f'<html><script>"LSD",[],{{"token":"th-lsd"}}</script><script type="application/json" data-sjs>{json.dumps(blob, ensure_ascii=False)}</script></html>'


def th_posts(fx) -> list[dict]:
    return [ti["post"] for e in fx["mediaData"]["edges"] for ti in e["node"]["thread_items"]]


@pytest.fixture
def th(monkeypatch):
    def make(og_tmp, url, html, page2=None, final=None, graphql_status=200, **kw):
        sess = FakeSession()
        p2 = page2 if page2 is not None else load("threads", "profile_page2")
        sess.route(th_api.BASE + "/api/graphql",
                   lambda m, u, k: FakeResponse(graphql_status, body={"data": p2} if graphql_status == 200 else None,
                                                text="" if graphql_status == 200 else "for (;;);{}"))
        sess.route(th_api.BASE, lambda m, u, k: FakeResponse(200, html, final or u))
        monkeypatch.setattr(THE, "make_session", lambda spec, headers=None: sess)
        monkeypatch.setattr(THE, "MediaDownloader", FakeDownloader)
        monkeypatch.setattr(th_api.Client, "cached_doc", staticmethod(lambda name: "doc-" + name))
        kind = kw.pop("kind", "profile")
        return THE.ThreadsEngine(), spec_for("threads", url, og_tmp, kind=kind, **kw), FakeEm(), sess
    return make


def _th_expected(post, repost=False) -> list[str]:
    day, code = day_str(post["taken_at"] or 0), post["code"]
    suf = "_repost" if repost else ""
    out = []
    for n, m in enumerate(th_api.media_of(post), 1):
        out.append(f"{day}_{code}_{n}{suf}.mp4" if m["kind"] == "video" else f"{day}_{code}_{n}{suf}{ext_from_url(m['url'], '.jpg')}")
    return out


def test_threads_profile_replay(th, og_tmp):
    fx = load("threads", "profile_page")
    eng, spec, em, sess = th(og_tmp, "https://www.threads.com/@nasa", th_profile_html(fx))
    eng.run(spec, em)
    dl = FakeDownloader.instances[-1]
    posts = th_posts(fx)
    with_media = [p for p in posts if th_api.media_of(p)]
    assert with_media, "fixture must contain at least one media post"
    assert dl.names == sorted(x for p in with_media for x in _th_expected(p))
    assert all(h == THE.CDN_HEADERS for _, _, h in dl.files)
    folder = og_tmp / "threads" / "nasa"
    for p in with_media:
        txt = _txt(folder, f"{day_str(p['taken_at'])}_{p['code']}")
        assert "平台: Threads" in txt and "作者: @nasa" in txt and f"/@nasa/post/{p['code']}" in txt
        assert ((p.get("caption") or {}).get("text") or "").strip().splitlines()[0] in txt
    assert eng.posts == len(with_media)
    assert f"{len(posts) - len(with_media)} 条无可下载媒体" in em.text()
    gql = [c for c in sess.calls if c[1].endswith("/api/graphql")]
    assert gql and gql[0][2]["data"]["lsd"] == "th-lsd" and gql[0][2]["headers"]["X-FB-LSD"] == "th-lsd"
    assert json.loads(gql[0][2]["data"]["variables"])["userID"] == fx["preloader"]["variables"]["userID"]
    assert not (folder / common.INCOMPLETE_FILE).exists()


def test_threads_profile_date_filter_and_pinned(th, og_tmp):
    fx = load("threads", "profile_page")
    posts = th_posts(fx)
    media_days = sorted(day_str(p["taken_at"]) for p in posts if th_api.media_of(p))
    # mark the first (newest) post as pinned and give it an old date: it must be skipped, not stop the listing
    fx2 = json.loads(json.dumps(fx))
    first = th_posts(fx2)[0]
    first["taken_at"] = 946684800                       # 2000-01-01
    first.setdefault("text_post_app_info", {})["pinned_post_info"] = {"is_pinned_to_profile": True}
    eng, spec, em, _ = th(og_tmp / "a", "https://www.threads.com/@nasa", th_profile_html(fx2), page2={"mediaData": fx2["mediaData"]},
                          date_from=media_days[0], date_to=media_days[-1])
    eng.run(spec, em)
    assert eng.posts == len(media_days) and "不在日期范围内" in em.text()
    # everything older than date_from (none pinned beyond the first three): the listing stops
    eng, spec, em, _ = th(og_tmp / "b", "https://www.threads.com/@nasa", th_profile_html(fx), date_from="20991231")
    eng.run(spec, em)
    assert eng.posts == 0 and FakeDownloader.instances[-1].files == []


def test_threads_profile_login_private_and_api_failure(th, og_tmp):
    fx = load("threads", "profile_page")
    eng, spec, em, _ = th(og_tmp, "https://www.threads.com/@secret", th_profile_html(fx), final=th_api.BASE + "/login?next=x")
    with pytest.raises(NEED_LOGIN):
        eng.run(spec, em)
    empty = json.loads(json.dumps(fx))
    empty["mediaData"]["edges"] = []
    eng, spec, em, _ = th(og_tmp, "https://www.threads.com/@secret", th_profile_html(empty, private=True))
    with pytest.raises(NEED_LOGIN) as ei:
        eng.run(spec, em)
    assert "私密" in str(ei.value)
    eng, spec, em, _ = th(og_tmp, "https://www.threads.com/@nasa", "<html>no preloader</html>")
    with pytest.raises(NEED_LOGIN):
        eng.run(spec, em)
    # paging API broken on page 1 (and doc discovery finds nothing): embedded posts are still used
    eng, spec, em, sess = th(og_tmp / "e", "https://www.threads.com/@nasa", th_profile_html(fx), graphql_status=500)
    sess.route("static.cdninstagram.com", FakeResponse(200, "nothing here"))
    eng.run(spec, em)
    assert eng.posts == len([p for p in th_posts(fx) if th_api.media_of(p)])
    assert "无法分页" in em.text() and (og_tmp / "e" / "threads" / "nasa" / common.INCOMPLETE_FILE).exists()
    assert em.incomplete, "an interrupted listing flags the task as incomplete"


def test_threads_single_post_paths(th, og_tmp):
    fx = load("threads", "profile_page")
    media_post = next(p for p in th_posts(fx) if th_api.media_of(p))
    eng, spec, em, _ = th(og_tmp, f"https://www.threads.net/@nasa/post/{media_post['code']}", th_post_html(media_post), kind="single")
    eng.run(spec, em)
    assert FakeDownloader.instances[-1].names == _th_expected(media_post)
    assert f"{media_post['code']}: {len(th_api.media_of(media_post))} 个媒体文件" in em.text()
    # text-only post (the recorded single post): no files, a warning
    text_post = load("threads", "post")["post"]
    eng, spec, em, _ = th(og_tmp, f"https://www.threads.com/t/{text_post['code']}", th_post_html(text_post), kind="single")
    eng.run(spec, em)
    assert FakeDownloader.instances[-1].files == [] and "没有可下载" in em.text("warn")
    # post not embedded and GraphQL has nothing -> NeedLogin; a 429 -> rate limited
    eng, spec, em, _ = th(og_tmp, "https://www.threads.com/t/ZZZ", '<html><script>"LSD",[],{"token":"t"}</script></html>',
                          page2={"media": None}, kind="single")
    with pytest.raises(NEED_LOGIN):
        eng.run(spec, em)
    eng, spec, em, _ = th(og_tmp, "https://www.threads.com/t/ZZZ", '<html><script>"LSD",[],{"token":"t"}</script></html>',
                          graphql_status=429, kind="single")
    with pytest.raises((*RATE_LIMITED, *NEED_LOGIN)):
        eng.run(spec, em)
    # login redirect
    eng, spec, em, _ = th(og_tmp, "https://www.threads.com/t/ZZZ", "<html></html>", final=th_api.BASE + "/login", kind="single")
    with pytest.raises(NEED_LOGIN):
        eng.run(spec, em)
    eng, spec, em, _ = th(og_tmp, "https://www.threads.com/search?q=x", "<html></html>", kind="unknown")
    with pytest.raises(PERMANENT):
        eng.run(spec, em)


def test_th_api_helpers_on_fixture(monkeypatch, og_tmp):
    post = load("threads", "post")["post"]
    assert th_api.code_to_pk(post["code"]) == post["pk"]
    fx = load("threads", "profile_page")
    html = th_profile_html(fx)
    assert th_api.page_tokens(html)["lsd"] == "th-lsd"
    assert th_api.preloader(html, th_api.Q_PROFILE_DIRECT)["queryID"] == fx["preloader"]["queryID"]
    assert th_api.preloader(html, "NoSuchQuery") is None
    blobs = th_api.sjs_blobs(html)
    assert blobs and th_api.find_media_data(blobs)["edges"] == fx["mediaData"]["edges"]
    assert th_api.sjs_blobs('<script type="application/json" data-sjs>{"x":1}</script>') == []     # no __bbox
    media_post = next(p for p in th_posts(fx) if th_api.media_of(p))
    assert th_api.find_post(blobs, media_post["code"]) == media_post and th_api.find_post(blobs, "nope") is None
    assert th_api.is_private(html) is False and th_api.is_private(th_profile_html(fx, private=True)) is True
    m = th_api.media_of(media_post)
    assert m and all(x["url"].startswith("https://") for x in m)
    img = media_post if media_post.get("image_versions2") else media_post["carousel_media"][0]
    assert th_api.best_image(img) == max(img["image_versions2"]["candidates"], key=lambda c: c["width"] * c["height"])["url"]
    assert th_api.best_image({"image_versions2": {"candidates": [{"width": 1}]}}) is None
    # DASH: a bigger representation wins over the progressive file
    mpd = ('<MPD><AdaptationSet><Representation mimeType="video/mp4" width="1920" height="1080" bandwidth="900" codecs="avc1">'
           '<BaseURL>https://v/hd.mp4</BaseURL></Representation><Representation mimeType="video/mp4" width="640" height="360" bandwidth="300">'
           '<BaseURL>https://v/sd.mp4</BaseURL></Representation><Representation mimeType="audio/mp4" bandwidth="128">'
           '<BaseURL>https://v/a.m4a</BaseURL></Representation></AdaptationSet></MPD>')
    d = th_api.parse_dash(mpd)
    assert {k: d[k] for k in ("video", "audio", "long", "q")} == {"video": "https://v/hd.mp4", "audio": "https://v/a.m4a",
                                                                  "long": 1920, "q": 1080}
    vi = th_api.video_info({"video_versions": [{"url": "https://v/p.mp4", "width": 720, "height": 1280}], "video_dash_manifest": mpd})
    assert vi["url"] == "https://v/p.mp4" and vi["dash"] == d
    assert th_api.video_info({"video_versions": [{"url": "https://v/p.mp4", "width": 1080, "height": 1920}], "video_dash_manifest": mpd})["dash"] is None
    assert th_api.parse_dash("") is None and th_api.video_info({}) is None
    assert th_api.media_of({"carousel_media": [{"image_versions2": {"candidates": [{"url": "https://i/1.jpg", "width": 9, "height": 9}]}}]}) == \
        [{"kind": "image", "url": "https://i/1.jpg", "dash": None}]
    # Client.graphql error shapes
    sess = FakeSession()
    sess.route("/api/graphql", FakeResponse(200, 'for (;;);{"errors":[{"description":"boom"}]}'))
    cl = th_api.Client(sess, 5, lambda *a: None)
    with pytest.raises(th_api.ApiError):
        cl.graphql("doc", {}, th_api.Q_POST)           # no LSD token yet
    cl.tokens = {"lsd": "L", "dtsg": "D", "viewer": "0"}
    with pytest.raises(th_api.ApiError) as ei:
        cl.graphql("doc", {}, th_api.Q_POST)
    assert "boom" in str(ei.value) and not ei.value.rate_limited
    sess.routes.clear()
    sess.route("/api/graphql", FakeResponse(429, "{}"))
    with pytest.raises(th_api.ApiError) as ei:
        cl.graphql("doc", {}, th_api.Q_POST)
    assert ei.value.rate_limited
    sess.routes.clear()
    sess.route("/api/graphql", FakeResponse(200, "<html>"))
    with pytest.raises(th_api.ApiError):
        cl.graphql("doc", {}, th_api.Q_POST)
    # doc cache file
    monkeypatch.setattr(th_api, "_CACHE_FILE", str(og_tmp / "docs.json"))
    assert th_api.Client.cached_doc(th_api.Q_POST) == th_api.KNOWN_DOCS[th_api.Q_POST]
    th_api.Client._store_doc(th_api.Q_POST, "123")
    assert th_api.Client.cached_doc(th_api.Q_POST) == "123"
    # discover_doc scans the referenced bundles
    page = '<html>"https://static.cdninstagram.com/rsrc.php/v4/a.js"</html>'
    sess.routes.clear()
    sess.route("rsrc.php", FakeResponse(200, '__d("BarcelonaPostPageTargetQuery_instagramRelayOperation",[],(function(a,b,c,d,e,f){e.exports="98765"}'))
    assert cl.discover_doc(page, th_api.Q_POST) == "98765" and th_api.Client.cached_doc(th_api.Q_POST) == "98765"


# ====================================================================== Weibo
from cozone.engines import weibo_engine as WBE  # noqa: E402


def wb_session(show=None, info=None, waterfall=None, imagewall=None, show_ok_ids=None, throttle_path=None):
    show = show if show is not None else load("weibo", "status_show")
    info = info if info is not None else load("weibo", "profile_info")
    waterfall = waterfall if waterfall is not None else load("weibo", "waterfall_page1")
    imagewall = imagewall if imagewall is not None else load("weibo", "imagewall_page1")
    ok_ids = set(show_ok_ids if show_ok_ids is not None else {show.get("idstr"), show.get("mblogid"), show.get("mid")})
    s = FakeSession()
    s.route("passport.weibo.com/visitor/genvisitor2", FakeResponse(200, 'visitor_gray_callback({"data":{"tid":"t","sub":"S","subp":"P"}})'))
    s.route("passport.weibo.com/visitor/visitor", FakeResponse(302, ""))

    def ajax(m, u, kw):
        path = u.split("/ajax/", 1)[1]
        params = kw.get("params") or {}
        if throttle_path and path == throttle_path:
            return FakeResponse(432, "")
        if path == "statuses/show":
            return FakeResponse(200, body=show if str(params.get("id")) in ok_ids else {"ok": 0, "message": "not found"})
        if path == "profile/info":
            return FakeResponse(200, body=info)
        if path == "profile/getWaterFallContent":
            return FakeResponse(200, body=waterfall)
        if path == "profile/getImageWall":
            return FakeResponse(200, body=imagewall)
        return FakeResponse(200, body={"ok": 0, "message": f"unexpected {path}"})
    s.route(WBE.ROOT + "/ajax/", ajax)
    return s


@pytest.fixture
def wb(monkeypatch):
    def make(og_tmp, url, kind, sess=None, **kw):
        sess = sess or wb_session()
        monkeypatch.setattr(WBE, "make_session", lambda spec, headers=None: sess)
        monkeypatch.setattr(WBE, "MediaDownloader", FakeDownloader)
        return WBE.WeiboEngine(), spec_for("weibo", url, og_tmp, kind=kind, **kw), FakeEm(), sess
    return make


def test_weibo_profile_merges_waterfall_and_imagewall(wb, og_tmp):
    eng, spec, em, sess = wb(og_tmp, "https://weibo.com/u/2803301701", "profile")
    eng.run(spec, em)
    wf = load("weibo", "waterfall_page1")["data"]["list"]
    expected = []
    for st in wf:
        media = eng._media(st)
        assert media, "every recorded waterfall entry carries a video"
        day, mid = WBE._ymd(st), st["idstr"]
        expected += [f"{day}_{mid}_{n}{ext_from_url(u, '.mp4')}" for n, (k, u, _) in enumerate(media, 1)]
    dl = FakeDownloader.instances[-1]
    assert dl.names == sorted(expected)
    assert all(h == WBE.FILE_HEADERS for _, _, h in dl.files)
    folder = og_tmp / "weibo" / "人民日报"
    assert dl.files[0][1].parent == folder
    for st in wf:
        txt = _txt(folder, f"{WBE._ymd(st)}_{st['idstr']}")
        assert "平台: 微博" in txt and "作者: 人民日报" in txt
        assert f"链接: https://weibo.com/2803301701/{st['mblogid']}" in txt
        assert WBE._plain_text(st).splitlines()[0] in txt
    assert "微博用户: 人民日报 (uid 2803301701)" in em.text()
    # the image-wall-only mid was looked up through statuses/show (and skipped because Weibo refused it)
    shows = [c for c in sess.calls if "statuses/show" in c[1]]
    extra = {i["mid"] for i in load("weibo", "imagewall_page1")["data"]["list"]} - {st["mid"] for st in wf}
    assert extra and all(any(c[2]["params"]["id"] == mid for c in shows) for mid in extra)
    # a visitor identity was requested before the first API call
    assert sess.calls[0][1].startswith("https://passport.weibo.com/visitor/genvisitor2")
    assert not (folder / common.INCOMPLETE_FILE).exists()


def test_weibo_profile_date_filter_streak_and_limits(wb, og_tmp):
    wf = load("weibo", "waterfall_page1")["data"]["list"]
    days = sorted({WBE._ymd(st) for st in wf})
    eng, spec, em, _ = wb(og_tmp / "a", "https://weibo.com/u/2803301701", "profile", max_items=2)
    eng.run(spec, em)
    assert len(FakeDownloader.instances[-1].files) == 2
    eng, spec, em, _ = wb(og_tmp / "b", "https://weibo.com/u/2803301701", "profile", date_to="20000101")
    eng.run(spec, em)
    assert FakeDownloader.instances[-1].files == [] and "没有符合日期范围" in em.text("warn")
    eng, spec, em, _ = wb(og_tmp / "c", "https://weibo.com/u/2803301701", "profile", date_from=days[0], date_to=days[-1], captions=False)
    eng.run(spec, em)
    assert len(FakeDownloader.instances[-1].files) == len(wf)
    # incremental: everything exists -> streak stops after N posts
    for _, p, _ in FakeDownloader.instances[-1].files:
        p.write_bytes(b"x")
    eng, spec, em, _ = wb(og_tmp / "c", "https://weibo.com/u/2803301701", "profile", captions=False, stop_on_existing=2)
    eng.run(spec, em)
    assert em.ok == 0 and em.skip == 2 and "增量更新" in em.text()


def test_weibo_single_tv_and_error_paths(wb, og_tmp):
    show = load("weibo", "status_show")
    eng, spec, em, _ = wb(og_tmp, f"https://weibo.com/2803301701/{show['mblogid']}", "single")
    eng.run(spec, em)
    dl = FakeDownloader.instances[-1]
    media = eng._media(show)
    assert media and dl.names == [f"{WBE._ymd(show)}_{show['idstr']}_{n}{ext_from_url(u, '.mp4')}" for n, (k, u, _) in enumerate(media, 1)]
    assert "作者: 人民日报" in _txt(og_tmp / "weibo" / "人民日报", f"{WBE._ymd(show)}_{show['idstr']}")
    # numeric mid / mblogid conversion path: the detail URL uses the mid
    eng, spec, em, _ = wb(og_tmp, f"https://weibo.com/detail/{show['mid']}", "single", captions=False)
    eng.run(spec, em)
    assert len(FakeDownloader.instances[-1].files) == len(media)
    # unknown status: anonymous -> NeedLogin; logged in -> permanent
    sess = wb_session(show_ok_ids=set())
    sess.route("m.weibo.cn/statuses/show", FakeResponse(200, '{"ok":0}'))
    eng, spec, em, _ = wb(og_tmp, "https://weibo.com/2803301701/Zzzzzzzzz", "single", sess=sess)
    with pytest.raises(NEED_LOGIN):
        eng.run(spec, em)
    sess = wb_session(show_ok_ids=set())
    sess.route("m.weibo.cn/statuses/show", FakeResponse(200, '{"ok":0}'))
    sess.cookies.set("SUB", "x", domain=".weibo.com")
    eng, spec, em, _ = wb(og_tmp, "https://weibo.com/2803301701/Zzzzzzzzz", "single", sess=sess)
    # v0.9: a SUB means "logged in" only when the task sends the user's own cookies (a stored visitor SUB does not)
    (og_tmp / "wb_cookies.txt").write_text("# Netscape HTTP Cookie File\n", "utf-8")
    spec.cookies = {"file": str(og_tmp / "wb_cookies.txt")}
    with pytest.raises(PERMANENT):
        eng.run(spec, em)
    # rate limited API -> RateLimitedError (never a silently empty profile)
    eng, spec, em, _ = wb(og_tmp, "https://weibo.com/u/2803301701", "profile", sess=wb_session(throttle_path="profile/getWaterFallContent"))
    with pytest.raises(RATE_LIMITED):
        eng.run(spec, em)
    # tv/show: the component API resolves the mid
    sess = wb_session()
    sess.route("/tv/api/component", FakeResponse(200, body={"data": {"Component_Play_Playinfo": {"mid": show["mid"]}}}))
    eng, spec, em, _ = wb(og_tmp / "tv", "https://weibo.com/tv/show/1034:4567", "single", sess=sess, captions=False)
    eng.run(spec, em)
    assert len(FakeDownloader.instances[-1].files) == len(media)


def test_weibo_helpers():
    show = load("weibo", "status_show")
    assert WBE.mblogid_to_mid(show["mblogid"]) == show["mid"] and WBE.mblogid_to_mid("123") == "123"
    assert WBE._ymd(show) == WBE._ymd({"mid": show["mid"]}) == day_str(int(show["mid"]) // 2 ** 22 + 515483463)
    assert WBE._ymd({}) == "00000000"
    assert WBE._https("//img/x.jpg") == "https://img/x.jpg" and WBE._https("http://a/b") == "https://a/b"
    assert WBE._plain_text({"text": "a<br/>b <img alt=\"[笑]\"> &amp; <a href='x'>c</a>"}) == "a\nb [笑] & c"
    assert WBE._plain_text({"text_raw": " raw "}) == "raw" and WBE._plain_text({"longText": {"longTextContent": "L"}}) == "L"
    mi = {"playback_list": [{"meta": {"quality_index": 720}, "play_info": {"url": "http://v/720.mp4"}},
                            {"meta": {"quality_index": 1080}, "play_info": {"url": "http://v/1080.mp4"}},
                            {"meta": {"quality_index": 2000}, "play_info": {"url": "http://v/x.m3u8"}}]}
    assert WBE.WeiboEngine._best_video(mi) == "https://v/1080.mp4"
    assert WBE.WeiboEngine._best_video({"live_status": 1}) is None
    assert WBE.WeiboEngine._best_video({"mp4_720p_mp4": "//v/a.mp4"}) == "https://v/a.mp4"
    e = WBE.WeiboEngine()
    st = {"pic_ids": ["p1", "p2"], "pic_infos": {"p1": {"largest": {"url": "https://i/p1.jpg"}, "type": "livephoto", "video": "//i/p1.mov"}},
          "page_info": {"object_type": "video", "media_info": {"stream_url_hd": "https://v/hd.mp4"}}}
    assert e._media(st) == [("image", "https://i/p1.jpg", ""), ("video", "https://i/p1.mov", "_live"),
                            ("image", "https://wx1.sinaimg.cn/large/p2.jpg", ""), ("video", "https://v/hd.mp4", "")]
    mix = {"mix_media_info": {"items": [{"type": "pic", "data": {"largest": {"url": "https://i/m.jpg"}}},
                                        {"type": "video", "data": {"media_info": {"mp4_hd_url": "https://v/m.mp4"}}}]}}
    assert e._media(mix) == [("image", "https://i/m.jpg", ""), ("video", "https://v/m.mp4", "")]
    rt = {"retweeted_status": {"pic_ids": ["q"], "pic_infos": {}}, "page_info": {"object_type": "video", "media_info": {"stream_url": "https://v/rt.mp4"}}}
    media, is_rt, _ = e._post_files(rt)
    assert is_rt and media == [("image", "https://wx1.sinaimg.cn/large/q.jpg", ""), ("video", "https://v/rt.mp4", "")]


def test_weibo_show_mobile_and_resolve_user(wb, og_tmp):
    sess = wb_session(show_ok_ids=set())
    sess.route("m.weibo.cn/statuses/show", FakeResponse(200, body={"ok": 1, "data": {
        "id": 777, "created_at": "Sun Nov 01 14:59:26 +0800 2026", "user": {"id": 5, "screen_name": "移动端"},
        "pics": [{"pid": "a", "large": {"url": "https://i/a.jpg"}, "videoSrc": "https://i/a.mov"}],
        "page_info": {"type": "video", "urls": {"mp4_720p_mp4": "https://v/720.mp4"}}}}))
    eng, spec, em, _ = wb(og_tmp, "https://m.weibo.cn/detail/777", "single", sess=sess, captions=False)
    eng.run(spec, em)
    names = FakeDownloader.instances[-1].names
    assert names == sorted([f"{day_str(0) if False else WBE._ymd({'created_at': 'Sun Nov 01 14:59:26 +0800 2026'})}_777_1.jpg",
                            f"{WBE._ymd({'created_at': 'Sun Nov 01 14:59:26 +0800 2026'})}_777_1_live.mov",
                            f"{WBE._ymd({'created_at': 'Sun Nov 01 14:59:26 +0800 2026'})}_777_2.mp4"])
    assert "m.weibo.cn" in em.text()
    # _resolve_user: /n/<name>, /p/<pagetype+uid>/home, custom domain, unknown
    eng, spec, em, sess = wb(og_tmp, "https://weibo.com/n/人民日报", "profile")
    eng.spec, eng.em, eng.s = spec, em, sess
    assert eng._resolve_user(["n", "人民日报"])["idstr"] == "2803301701"
    assert sess.calls[-1][2]["params"] == {"screen_name": "人民日报"}
    assert eng._resolve_user(["p", "1005052803301701", "home"])["idstr"] == "2803301701"
    assert sess.calls[-1][2]["params"] == {"uid": "2803301701"}
    assert eng._resolve_user(["rmrb"])["idstr"] == "2803301701" and sess.calls[-1][2]["params"] == {"custom": "rmrb"}
    bad = wb_session(info={"ok": 0, "message": "no"})
    eng.s = bad
    assert eng._resolve_user(["u", "42"]) == {"idstr": "42", "screen_name": "42"}
    with pytest.raises(PERMANENT):
        eng._resolve_user(["nobody"])


# ====================================================================== Bilibili
from cozone.engines import bilibili_engine as BLE  # noqa: E402


class FakeRunner:
    """Stands in for YtdlRunner inside the engine (no yt-dlp, no network)."""

    def __init__(self, *a, **k):
        self.ok = self.skip = self.fail = 0
        self.login_problem = False
        self.last_error = ""
        self.quality_note = ""
        self.downloaded: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def download(self, url):
        self.downloaded.append(url)
        self.ok += 1
        return True


def bl_session(view=None, card=None, archives=None, wbi_fail=True, view_code=0, card_code=0):
    view = view if view is not None else load("bilibili", "view")
    card = card if card is not None else load("bilibili", "card")
    archives = archives if archives is not None else load("bilibili", "space_archives_page1")
    s = FakeSession()
    s.route("https://www.bilibili.com/", FakeResponse(200, "<html>"))
    s.route("/x/frontend/finger/spi", FakeResponse(200, body={"code": 0, "data": {"b_3": "B3", "b_4": "B4"}}))
    s.route("GenWebTicket", FakeResponse(200, body={"code": 0, "data": {"ticket": "TICKET"}}))
    s.route("/x/web-interface/nav", FakeResponse(200, body={"data": {"wbi_img": {
        "img_url": "https://i/" + "a" * 32 + ".png", "sub_url": "https://i/" + "b" * 32 + ".png"}}}))
    s.route("/x/web-interface/view", lambda m, u, kw: FakeResponse(200, body={"code": view_code, "message": "err" if view_code else "0", "data": view}))
    s.route("/x/web-interface/card", lambda m, u, kw: FakeResponse(200, body={"code": card_code, "message": "err" if card_code else "0", "data": {"card": card}}))
    s.route("/x/space/wbi/arc/search", lambda m, u, kw: FakeResponse(412, "") if wbi_fail else FakeResponse(200, body={
        "code": 0, "data": {"page": {"count": len(archives["archives"])}, "list": {"vlist": [
            {"bvid": a["bvid"], "title": a["title"], "created": a["pubdate"], "pic": a["pic"], "author": "UP"} for a in archives["archives"]]}}}))
    s.route("/x/series/recArchivesByKeywords", lambda m, u, kw: FakeResponse(200, body={"code": 0, "data": (
        archives if str((kw.get("params") or {}).get("pn")) == "1" else {"archives": [], "page": archives["page"]})}))
    return s


@pytest.fixture
def bl(monkeypatch):
    def make(og_tmp, url, sess=None, grab_ok=True, **kw):
        sess = sess or bl_session()
        monkeypatch.setattr(BLE, "make_session", lambda spec, headers=None: sess)
        monkeypatch.setattr(BLE, "MediaDownloader", FakeDownloader)
        monkeypatch.setattr(BLE.BilibiliEngine, "_runner", lambda self, folder, playlistend=None, date_filter=False: FakeRunner())
        grabs: list[str] = []
        grab_error = kw.pop("grab_error", "boom")

        def grab(self, yr, url, playlistend=None):
            grabs.append(url)
            if grab_ok:
                yr.ok += 1
            else:
                yr.fail += 1
                yr.last_error = grab_error
                yr.login_problem = "登录" in yr.last_error
            return grab_ok
        monkeypatch.setattr(BLE.BilibiliEngine, "_grab", grab)
        kind = kw.pop("kind", "single")
        return BLE.BilibiliEngine(), spec_for("bilibili", url, og_tmp, kind=kind, **kw), FakeEm(), grabs
    return make


def test_bili_single_video_done_record_and_skip(bl, og_tmp):
    view = load("bilibili", "view")
    eng, spec, em, grabs = bl(og_tmp, "https://www.bilibili.com/video/BV1wP4y1P72h")
    eng.run(spec, em)
    assert grabs == ["https://www.bilibili.com/video/BV1wP4y1P72h"]
    folder = og_tmp / "bilibili" / view["owner"]["name"]
    assert (folder / BLE.DONE_FILE).read_text("utf-8").strip() == "BV1wP4y1P72h 1"
    assert "未登录模式" in em.text()
    # second run with the file in place: reported as skipped, nothing grabbed
    (folder / f"{BLE._date(view['pubdate'])}_BV1wP4y1P72h_title.mp4").write_bytes(b"x")
    eng, spec, em, grabs = bl(og_tmp, "https://www.bilibili.com/video/BV1wP4y1P72h")
    eng.run(spec, em)
    assert grabs == [] and em.skip == 1 and em.files[0][0] == "skip"
    # ?p=2 bypasses the done record and keeps the part in the URL; av ids are accepted
    eng, spec, em, grabs = bl(og_tmp, "https://www.bilibili.com/video/BV1wP4y1P72h?p=2")
    eng.run(spec, em)
    assert grabs == ["https://www.bilibili.com/video/BV1wP4y1P72h?p=2"]
    eng, spec, em, grabs = bl(og_tmp, "https://m.bilibili.com/video/av893839363/", max_items=1)
    eng.run(spec, em)
    assert grabs and grabs[0].endswith("/video/BV1wP4y1P72h")       # the view API resolved the bvid


def test_bili_single_images_only_downloads_cover(bl, og_tmp):
    view = load("bilibili", "view")
    eng, spec, em, grabs = bl(og_tmp, "https://www.bilibili.com/video/BV1wP4y1P72h", videos=False)
    eng.run(spec, em)
    assert grabs == []
    dl = FakeDownloader.instances[-1]
    assert len(dl.files) == 1 and dl.files[0][0].startswith("https://") and dl.files[0][0].endswith(Path(view["pic"]).name)
    name = dl.files[0][1].name
    assert name.startswith(f"{BLE._date(view['pubdate'])}_BV1wP4y1P72h_") and name.endswith(".jpg")
    assert dl.files[0][2]["Referer"] == "https://www.bilibili.com/"


def test_bili_single_error_mapping(bl, og_tmp):
    eng, spec, em, _ = bl(og_tmp, "https://www.bilibili.com/video/BV1wP4y1P72h", sess=bl_session(view_code=-404))
    with pytest.raises(PERMANENT):
        eng.run(spec, em)
    eng, spec, em, _ = bl(og_tmp, "https://www.bilibili.com/video/BV1wP4y1P72h", sess=bl_session(view_code=-403))
    with pytest.raises(NEED_LOGIN):
        eng.run(spec, em)
    # view refused by risk control (412) -> the download still proceeds (yt-dlp decides)
    s = bl_session()
    s.routes = [r for r in s.routes if r[0] != "/x/web-interface/view"]
    s.route("/x/web-interface/view", FakeResponse(412, ""))
    eng, spec, em, grabs = bl(og_tmp, "https://www.bilibili.com/video/BV1wP4y1P72h", sess=s)
    eng.run(spec, em)
    assert grabs and "风控" in em.text()
    # nothing downloaded -> error text classified
    for err, exc in (("需要登录才能观看 大会员", NEED_LOGIN), ("geo restricted", PERMANENT), ("HTTP 412 Precondition Failed", RATE_LIMITED),
                     ("视频不存在", PERMANENT), ("something else", (E.TransientError, RuntimeError))):
        eng, spec, em, _ = bl(og_tmp / "e", "https://www.bilibili.com/video/BV1wP4y1P72h", grab_ok=False, grab_error=err)
        with pytest.raises(exc):
            eng.run(spec, em)


def test_bili_profile_listing_fallback_and_limits(bl, og_tmp):
    arch = load("bilibili", "space_archives_page1")["archives"]
    eng, spec, em, grabs = bl(og_tmp, "https://space.bilibili.com/528182630", kind="profile")
    eng.run(spec, em)
    assert grabs == [f"https://www.bilibili.com/video/{a['bvid']}" for a in arch]
    assert "改用备用接口" in em.text() and f"共 {len(arch)} 个视频" in em.text()
    assert "UP主: 叨叨冯聊音乐 (mid 528182630)" in em.text()
    folder = og_tmp / "bilibili" / "叨叨冯聊音乐"
    assert (folder / BLE.DONE_FILE).read_text("utf-8").count("\n") == len(arch)
    # max_items
    eng, spec, em, grabs = bl(og_tmp / "m", "https://space.bilibili.com/528182630", kind="profile", max_items=2)
    eng.run(spec, em)
    assert len(grabs) == 2
    # WBI listing works -> used directly
    eng, spec, em, grabs = bl(og_tmp / "w", "https://space.bilibili.com/528182630", sess=bl_session(wbi_fail=False), kind="profile")
    eng.run(spec, em)
    assert len(grabs) == len(arch) and "备用接口" not in em.text()
    # date range on the newest-first listing (dates through the module's own helper)
    days = [BLE._date(a["pubdate"]) for a in arch]
    eng, spec, em, grabs = bl(og_tmp / "d", "https://space.bilibili.com/528182630", kind="profile", date_from=days[1], date_to=days[1])
    eng.run(spec, em)
    assert grabs == [f"https://www.bilibili.com/video/{arch[1]['bvid']}"]
    # unknown UP: -404 -> permanent
    eng, spec, em, _ = bl(og_tmp / "u", "https://space.bilibili.com/1", sess=bl_session(card_code=-404), kind="profile")
    with pytest.raises(PERMANENT):
        eng.run(spec, em)
    # incremental: all done -> streak stops the loop
    eng, spec, em, grabs = bl(og_tmp, "https://space.bilibili.com/528182630", kind="profile", stop_on_existing=2)
    for a in arch:
        (folder / f"{BLE._date(a['pubdate'])}_{a['bvid']}_x.mp4").write_bytes(b"x")
    eng.run(spec, em)
    assert grabs == [] and em.skip == 2 and "增量更新" in em.text()


def test_bili_select_and_helpers(og_tmp):
    eng = BLE.BilibiliEngine()
    eng.em = FakeEm()
    items = [{"bvid": f"BV{i}", "pubdate": 1_700_000_000 - i * 86400} for i in range(8)]
    days = [BLE._date(it["pubdate"]) for it in items]
    eng.spec = spec_for("bilibili", "x", og_tmp, date_from=days[2], date_to=days[1])
    assert [it["bvid"] for it in eng._select(items, stop_on_older=True)] == ["BV1", "BV2"]
    assert "停止获取列表" in eng.em.text()
    eng.spec = spec_for("bilibili", "x", og_tmp, date_from=days[6])
    assert len(eng._select(items, stop_on_older=False)) == 7
    eng.spec = spec_for("bilibili", "x", og_tmp)
    assert eng._select(iter(items), stop_on_older=True) == items
    # _Done
    d = BLE._Done(og_tmp)
    d.add("BVx", 2)
    (og_tmp / "20240101_BVx_a.mp4").write_bytes(b"a")
    assert BLE._Done(og_tmp).is_done("BVx") == [] and BLE._Done(og_tmp).data == {"BVx": 2}
    (og_tmp / "20240101_BVx_b.mp4").write_bytes(b"b")
    (og_tmp / "20240101_BVx_b.mp4.part").write_bytes(b"b")
    assert len(BLE._Done(og_tmp).is_done("BVx")) == 2
    # caption hook from a yt-dlp info dict
    eng.spec = spec_for("bilibili", "x", og_tmp)
    eng._caption({"filepath": str(og_tmp / "v" / "20220204_BV1_t.mp4"), "title": "T", "description": "D", "uploader": "U",
                  "upload_date": "20220204", "tags": ["a", "b"], "duration": 125, "webpage_url": "https://www.bilibili.com/video/BV1"})
    txt = (og_tmp / "v" / "20220204_BV1_t.txt").read_text("utf-8")
    assert "标题: T" in txt and "标签: a, b" in txt and "时长: 2:05" in txt and "作者: U" in txt and txt.rstrip().endswith("D")
    assert BLE.canonical_url("https://xbilibili.com/video/BV1") == "https://www.bilibili.com/video/BV1"
    assert BLE.canonical_url("https://m.bilibili.com/video/BV1") == "https://m.bilibili.com/video/BV1"
    # BiliApi.sign is deterministic for a fixed key / time
    api = BLE.BiliApi(eng.spec, eng.em)
    api._wbi_key = "k" * 32
    import time as _t
    p = api.sign({"mid": "1", "ps": 30})
    assert set(p) == {"mid", "ps", "wts", "w_rid"} and len(p["w_rid"]) == 32 and abs(int(p["wts"]) - _t.time()) < 5
    assert set(BLE.BiliApi.dm_params()) == {"dm_img_list", "dm_img_str", "dm_cover_img_str", "dm_img_inter"}


def test_bili_run_dispatch(bl, og_tmp, monkeypatch):
    calls = []
    for name in ("_favlist", "_season", "_profile", "_single", "_generic"):
        monkeypatch.setattr(BLE.BilibiliEngine, name, lambda self, *a, _n=name, **k: calls.append((_n, a, k)))
    eng, spec, em, _ = bl(og_tmp, "x")
    for url, want in (("https://space.bilibili.com/1/favlist?fid=22", ("_favlist", ("1", "22"))),
                      ("https://space.bilibili.com/1/lists/33?type=series", ("_season", ("1", "33"))),
                      ("https://space.bilibili.com/1/channel/seriesdetail?sid=44", ("_season", ("1", "44"))),
                      ("https://space.bilibili.com/1", ("_profile", ("1",))),
                      ("https://www.bilibili.com/medialist/detail/ml55", ("_favlist", ("", "55"))),
                      ("https://www.bilibili.com/bangumi/play/ep1", ("_generic",)),
                      ("https://www.bilibili.com/list/1?sid=2", ("_generic",))):
        calls.clear()
        spec.url = url
        eng.run(spec, em)
        assert calls[0][0] == want[0] and (len(want) == 1 or calls[0][1][:len(want[1])] == want[1]), (url, calls)
    spec.options.videos = spec.options.images = False
    calls.clear()
    eng.run(spec, em)
    assert calls == [] and "未勾选" in em.text("warn")


# ====================================================================== X / Twitter
from cozone.engines import x_engine as XE  # noqa: E402

TID = "2116256206922616862"


def x_session(syn=True, fx=True, vx=True):
    s = FakeSession()
    s.route("cdn.syndication.twimg.com/tweet-result", lambda m, u, kw: FakeResponse(200, body=load("x", "syndication_tweet")) if syn else FakeResponse(404, ""))
    s.route("api.fxtwitter.com/status/", lambda m, u, kw: FakeResponse(200, body=load("x", "fxtwitter_status")) if fx else FakeResponse(500, ""))
    s.route("api.vxtwitter.com/i/status/", lambda m, u, kw: FakeResponse(200, body=load("x", "vxtwitter_status")) if vx else FakeResponse(404, ""))
    return s


@pytest.fixture
def xe(monkeypatch):
    def make(og_tmp, url, sess=None, gdl=None, **kw):
        sess = sess or x_session()
        monkeypatch.setattr(XE, "make_session", lambda spec, headers=None: sess)
        monkeypatch.setattr(XE, "MediaDownloader", FakeDownloader)
        gdl_calls: list = []

        def fake_gdl(spec, em, url=None, **k):
            gdl_calls.append((url, k))
            if gdl is None:
                return 0
            return gdl(spec, em, url, **k)
        monkeypatch.setattr(XE, "run_gallery_dl", fake_gdl)
        kind = kw.pop("kind", "single")
        return XE.XEngine(), spec_for("x", url, og_tmp, kind=kind, **kw), FakeEm(), gdl_calls
    return make


def test_x_single_tweet_sources(xe, og_tmp):
    syn = load("x", "syndication_tweet")
    eng, spec, em, gdl = xe(og_tmp / "a", f"https://x.com/NASA/status/{TID}")
    eng.run(spec, em)
    dl = FakeDownloader.instances[-1]
    day = XE._ymd_from_iso(syn["created_at"])
    assert dl.names == [f"{day}_{TID}_1.jpg"] and day == day_str(load("x", "fxtwitter_status")["tweet"]["created_timestamp"])
    url, path, hdr = dl.files[0]
    assert url.startswith("https://pbs.twimg.com/media/") and url.endswith("?format=jpg&name=orig")
    assert path.parent == og_tmp / "a" / "x" / "NASA" and hdr["Referer"] == "https://x.com/"
    txt = _txt(path.parent, f"{day}_{TID}")
    assert "作者: NASA (@NASA)" in txt and f"链接: https://x.com/NASA/status/{TID}" in txt
    assert XE._tweet_text(syn["text"], syn["entities"]) in txt and "https://t.co/" not in txt
    assert "来源: syndication" in em.text() and gdl == []
    # syndication 404 -> fxtwitter gives the same file; both down -> vxtwitter
    eng, spec, em, _ = xe(og_tmp / "b", f"https://x.com/NASA/status/{TID}", sess=x_session(syn=False))
    eng.run(spec, em)
    assert FakeDownloader.instances[-1].names == [f"{day}_{TID}_1.jpg"] and "来源: fxtwitter" in em.text()
    eng, spec, em, _ = xe(og_tmp / "c", f"https://x.com/NASA/status/{TID}", sess=x_session(syn=False, fx=False))
    eng.run(spec, em)
    assert FakeDownloader.instances[-1].names == [f"{day}_{TID}_1.jpg"] and "来源: vxtwitter" in em.text()
    # everything down and gallery-dl empty -> NeedLogin (anonymous) / transient (with cookies)
    eng, spec, em, gdl = xe(og_tmp / "d", f"https://x.com/NASA/status/{TID}", sess=x_session(False, False, False))
    with pytest.raises(NEED_LOGIN):
        eng.run(spec, em)
    assert gdl and gdl[0][0] == f"https://x.com/i/status/{TID}"
    eng, spec, em, gdl = xe(og_tmp / "e", f"https://x.com/NASA/status/{TID}", sess=x_session(False, False, False))
    spec.cookies = {"file": "c.txt"}
    with pytest.raises((E.TransientError, RuntimeError)):
        eng.run(spec, em)
    assert gdl[0][0] == f"https://x.com/i/status/{TID}" and gdl[0][1]["directory"] == ["x", "{author[name]}"]
    eng, spec, em, _ = xe(og_tmp, "https://x.com/NASA/status/notanid")
    with pytest.raises(PERMANENT):
        eng.run(spec, em)


def test_x_profile_gdl_and_syndication_fallback(xe, og_tmp):
    def gdl_ok(spec, em, url, **k):
        em.file("ok", str(Path(spec.out_dir) / "x" / "NASA" / "20261031_1_1.jpg"))
        return 0
    eng, spec, em, gdl = xe(og_tmp, "https://x.com/NASA", gdl=gdl_ok, kind="profile")
    eng.run(spec, em)
    assert gdl[0][0] == "https://x.com/NASA/tweets" and gdl[0][1]["date_field"] == "date"
    assert gdl[0][1]["pinned_expr"] == XE.GDL_PINNED and gdl[0][1]["filename"] == XE.GDL_FILENAME
    assert gdl[0][1]["directory"] == ["x", "{user[name]}"] and gdl[0][1]["caption"] is XE.GDL_CAPTION
    # with cookies the media timeline is tried first
    eng, spec, em, gdl = xe(og_tmp, "https://x.com/NASA", gdl=gdl_ok, kind="profile")
    spec.cookies = {"browser": "firefox"}
    eng.run(spec, em)
    assert gdl[0][0] == "https://x.com/NASA/media"
    # gallery-dl needs login -> syndication timeline fallback (pinned tweet + date filter)
    tweets = []
    for i, (tid, day) in enumerate((("3000", "20260105"), ("2000", "20260110"), ("1000", "20260101"))):
        tweets.append({"content": {"tweet": {"id_str": tid, "created_at": f"Mon Jan {int(day[6:]):02d} 10:00:00 +0000 2026",
                                             "full_text": f"t{i} https://t.co/x", "user": {"screen_name": "NASA", "name": "NASA"},
                                             "extended_entities": {"media": [{"type": "photo", "media_url_https": f"https://pbs.twimg.com/media/{tid}.png"}]}}},
                       "pinned": i == 0})
    tweets.append({"content": {"tweet": {"id_str": "5", "retweeted_status": {}}}})
    page = '<html><script id="__NEXT_DATA__" type="application/json">' + json.dumps(
        {"props": {"pageProps": {"timeline": {"entries": tweets}}}}) + "</script></html>"
    sess = x_session()
    sess.route("syndication.twitter.com/srv/timeline-profile", FakeResponse(200, page))

    def gdl_login(spec, em, url, **k):
        raise common.NeedLogin("Unable to retrieve Tweets from this timeline")
    eng, spec, em, _ = xe(og_tmp / "s", "https://x.com/NASA", sess=sess, gdl=gdl_login, kind="profile", date_from="20260108")
    eng.run(spec, em)
    dl = FakeDownloader.instances[-1]
    # pinned old tweet skipped (not a stop), 2000 downloaded, 1000 older -> stop
    assert dl.names == ["20260110_2000_1.png"] and "来源: syndication timeline-profile" in em.text()
    assert "日期过滤：跳过" in em.text()
    assert _txt(og_tmp / "s" / "x" / "NASA", "20260110_2000") .count("t1") == 1
    # nothing anywhere -> NeedLogin
    sess2 = x_session()
    sess2.route("syndication.twitter.com", FakeResponse(403, ""))
    eng, spec, em, _ = xe(og_tmp / "n", "https://x.com/NASA", sess=sess2, gdl=gdl_login, kind="profile")
    with pytest.raises(NEED_LOGIN):
        eng.run(spec, em)


def test_x_helpers():
    syn = load("x", "syndication_tweet")
    assert XE.syndication_token(TID) == "54oexs1bxwh"           # recorded token that the endpoint accepted
    assert re.fullmatch(r"[0-9a-z]+", XE.syndication_token("20"))
    assert XE._ymd_from_snowflake(TID) == XE._ymd_from_iso(syn["created_at"]) == "20261031"
    assert XE._ymd_from_twitter("Fri Oct 30 19:49:32 +0000 2026") == "20261031"    # 19:49 UTC = next day in Shanghai
    assert XE._ymd_from_snowflake("x") == "00000000" and XE._ymd_from_iso("bad") == ""
    assert XE._orig_image("https://pbs.twimg.com/media/ABC.jpg") == ("https://pbs.twimg.com/media/ABC?format=jpg&name=orig", ".jpg")
    assert XE._orig_image("https://pbs.twimg.com/media/ABC.jpeg?x=1") == ("https://pbs.twimg.com/media/ABC?format=jpeg&name=orig", ".jpg")
    assert XE._orig_image("https://pbs.twimg.com/media/ABC?format=png&name=small") == ("https://pbs.twimg.com/media/ABC?format=png&name=orig", ".png")
    assert XE._best_variant([{"content_type": "application/x-mpegURL", "url": "https://v/x.m3u8"},
                             {"content_type": "video/mp4", "bitrate": 832000, "url": "https://v/832.mp4"},
                             {"content_type": "video/mp4", "bitrate": 2176000, "url": "https://v/2176.mp4"}]) == "https://v/2176.mp4"
    assert XE._best_variant([]) is None
    assert XE._tweet_text("hi https://t.co/a https://t.co/b", {"urls": [{"url": "https://t.co/a", "expanded_url": "https://ex.com/"}]}) == "hi https://ex.com/"
    assert XE._tweet_id("123", "9") == "123" and XE._tweet_id("x", "9") == "9" and XE._tweet_id(None, "9") == "9"
    media = XE._media_from_legacy(syn["mediaDetails"])
    assert media == [("image", "https://pbs.twimg.com/media/HV5zzgvXYAAqPJW?format=jpg&name=orig", ".jpg")]
    assert XE._media_from_legacy([{"type": "video", "video_info": {"variants": [{"content_type": "video/mp4", "url": "https://v/1.mp4", "bitrate": 1}]}},
                                  {"type": "animated_gif", "video_info": {"variants": []}}]) == [("video", "https://v/1.mp4", ".mp4")]
    assert XE.XEngine._gdl_opts(foo=1)["twitter"]["foo"] == 1 and XE.XEngine._gdl_opts()["twitter"]["retweets"] is False


# ====================================================================== Douyin
from cozone.engines import douyin_engine as DYE  # noqa: E402


class FakeDyClient:
    def __init__(self, proxy=None, cookiejar=None, log=None, detail=None, error=None):
        self.detail, self.error = detail, error
        self.has_login_cookie = False
        self.argus_blocked = False
        self.api_timeout = 0
        self.opened: list[str] = []
        self.closed = False

    def open(self, url):
        self.opened.append(url)

    def share_detail(self, aid):
        if self.error:
            raise RuntimeError(self.error)
        return self.detail

    def get_json(self, path, params):
        raise RuntimeError("no api in tests")

    def close(self):
        self.closed = True

    def wait(self, ms):
        pass


@pytest.fixture
def dy(monkeypatch):
    def make(og_tmp, url, detail="fixture", error=None, **kw):
        aw = load("douyin", "aweme_detail") if detail == "fixture" else detail
        holder = {}

        def factory(proxy=None, cookiejar=None, log=None, **kw):     # v0.9: + visitor_identity=True
            holder["cl"] = FakeDyClient(proxy, cookiejar, log, detail=aw, error=error)
            return holder["cl"]
        monkeypatch.setattr(DYE, "DyClient", factory)
        monkeypatch.setattr(DYE, "browser_available", lambda: False)
        monkeypatch.setattr(DYE, "MediaDownloader", FakeDownloader)
        monkeypatch.setattr(DYE, "load_cookiejar", lambda spec: None)
        monkeypatch.setattr(DYE, "make_session", lambda spec, headers=None: FakeSession())
        return DYE.DouyinEngine(), spec_for("douyin", url, og_tmp, kind="single", **kw), FakeEm(), holder
    return make


def test_douyin_single_image_post_replay(dy, og_tmp):
    aw = load("douyin", "aweme_detail")
    aid = aw["aweme_id"]
    eng, spec, em, holder = dy(og_tmp, f"https://www.douyin.com/note/{aid}")
    eng.run(spec, em)
    dl = FakeDownloader.instances[-1]
    day = DYE._date(aw)
    assert day == day_str(aw["create_time"]) and day != "00000000"
    expected = []
    for n, img in enumerate(aw["images"], 1):
        u = DYE.best_image_url(img)
        expected.append(f"{day}_{aid}_{n}{ext_from_url(u, '.jpg').replace('.jpeg', '.jpg')}")
    assert dl.names == sorted(expected) and len(expected) == 3
    assert all(h == {"Referer": DYE.REFERER} for _, _, h in dl.files)
    folder = og_tmp / "douyin" / aw["author"]["nickname"]
    txt = _txt(folder, f"{day}_{aid}")
    tags = [t["hashtag_name"] for t in aw["text_extra"] if t.get("hashtag_name")]
    assert f"标签: {' '.join(tags)}" in txt and aw["desc"][:20] in txt and f"https://www.douyin.com/video/{aid}" in txt
    assert "点赞" not in txt                        # statistics scrubbed -> empty extra is dropped
    assert holder["cl"].opened == [f"https://www.douyin.com/video/{aid}"] and holder["cl"].closed
    # images-only / videos-only switches
    eng, spec, em, _ = dy(og_tmp / "v", f"https://www.douyin.com/note/{aid}", images=False)
    eng.run(spec, em)
    assert FakeDownloader.instances[-1].files == []


def test_douyin_single_video_and_error_paths(dy, og_tmp):
    aw = load("douyin", "aweme_detail")
    vid = {"aweme_id": "123", "create_time": aw["create_time"], "desc": "v", "author": {"nickname": "A"},
           "video": {"bit_rate": [
               {"format": "mp4", "is_h265": 1, "bit_rate": 900, "play_addr": {"width": 1080, "height": 1920, "url_list": ["https://a/hi265.mp4"]}},
               {"format": "mp4", "is_h265": 0, "bit_rate": 800, "play_addr": {"width": 1080, "height": 1920, "url_list": ["https://a/hi264.mp4", "https://b/hi264.mp4"]}},
               {"format": "dash", "play_addr": {"url_list": ["https://a/dash"]}},
               {"format": "mp4", "bit_rate": 500, "play_addr": {"width": 540, "height": 960, "url_list": ["https://a/lo.mp4"]}}],
                     "play_addr": {"url_list": ["https://www.iesdouyin.com/aweme/v1/playwm/?video_id=v0&ratio=720p"]}}}
    eng, spec, em, _ = dy(og_tmp, "https://www.douyin.com/video/123", detail=vid, captions=False)
    eng.run(spec, em)
    dl = FakeDownloader.instances[-1]
    assert dl.names == [f"{DYE._date(vid)}_123_1.mp4"]
    urls = dl.files[0][0]
    # only the mirrors of the single best gear (same resolution: h264 preferred over h265); lower gears and
    # DASH streams are never offered as fallbacks (a different gear is a different file)
    assert urls == ["https://a/hi264.mp4", "https://b/hi264.mp4"]
    assert DYE.best_video_urls(vid["video"]) == urls
    # without bit_rate gears the share page's playwm URL becomes no-watermark play URLs, 1080p first
    assert DYE.best_video_urls({"play_addr": vid["video"]["play_addr"]}) == [
        "https://www.iesdouyin.com/aweme/v1/play/?video_id=v0&ratio=1080p",
        "https://www.iesdouyin.com/aweme/v1/play/?video_id=v0&ratio=720p"]
    eng, spec, em, _ = dy(og_tmp, "https://www.douyin.com/video/123", detail=None)
    with pytest.raises(PERMANENT):
        eng.run(spec, em)
    eng, spec, em, _ = dy(og_tmp, "https://www.douyin.com/video/123", detail=None, error="空响应 风控")
    with pytest.raises(RATE_LIMITED):
        eng.run(spec, em)
    eng, spec, em, _ = dy(og_tmp, "https://www.douyin.com/search/x", detail=None)
    with pytest.raises(PERMANENT):
        eng.run(spec, em)


def test_douyin_helpers():
    assert DYE.parse_target("https://www.douyin.com/video/7082989087535172896") == ("video", "7082989087535172896")
    assert DYE.parse_target("https://www.douyin.com/user/MS4w?modal_id=55") == ("video", "55")
    assert DYE.parse_target("https://www.douyin.com/user/MS4wABC") == ("user", "MS4wABC")
    assert DYE.parse_target("https://www.douyin.com/user/self") == ("", "")
    assert DYE.parse_target("https://www.douyin.com/collection/777") == ("mix", "777")
    assert DYE.parse_target("https://www.douyin.com/x?sec_uid=S") == ("user", "S")
    assert DYE.best_image_url({"url_list": ["https://p/a.webp", "https://p/a.jpeg?x", "https://p/water_a.jpg"]}) == "https://p/a.jpeg?x"
    assert DYE.best_image_url({"download_url_list": ["https://p/d.jpg"]}) == "https://p/d.jpg" and DYE.best_image_url({}) == ""
    assert DYE.best_video_urls({}) == []
    assert DYE.best_video_urls({"play_addr": {"url_list": ["https://www.iesdouyin.com/aweme/v1/playwm/?video_id=https://x"]}}) == []
    assert DYE._date({"create_time": 0}) == "00000000" and DYE._date({}) == "00000000"
    ls = DYE._Listing(2, base.ExistingStreak(0, FakeEm()))
    assert not ls.done
    ls.n_works = 2
    assert ls.done


# ====================================================================== TikTok
from cozone.engines import tiktok_engine as TTE  # noqa: E402


def test_tiktok_normalize():
    n = TTE._normalize
    assert n("https://www.tiktok.com/@nasa/video/77?lang=en") == "https://www.tiktok.com/@nasa/video/77"
    assert n("https://www.tiktok.com/@nasa/photo/77") == "https://www.tiktok.com/@nasa/photo/77"
    assert n("https://m.tiktok.com/v/77.html") == "https://www.tiktok.com/@/video/77"
    assert n("https://www.tiktok.com/share/video/77/") == "https://www.tiktok.com/@/video/77"
    assert n("tiktok.com/@nasa?x=1") == "https://www.tiktok.com/@nasa"
    assert n("https://vm.tiktok.com/ZM/") == "https://vm.tiktok.com/ZM/"


def test_tiktok_engine_configures_gallery_dl(og_tmp, monkeypatch):
    calls: list = []
    state = {"status": 0, "files": 1}

    def fake_gdl(spec, em, url, **kw):
        calls.append((url, kw))
        for _ in range(state["files"]):
            em.file("ok", str(Path(spec.out_dir) / "tiktok" / "nasa" / "20260101_1_x.mp4"))
        return state["status"]
    monkeypatch.setattr(TTE, "run_gallery_dl", fake_gdl)
    eng, em = TTE.TikTokEngine(), FakeEm()
    spec = spec_for("tiktok", "https://www.tiktok.com/@nasa", og_tmp, max_items=5, images=False)
    eng.run(spec, em)
    url, kw = calls[-1]
    tk = kw["extractor_opts"]["tiktok"]
    assert url == "https://www.tiktok.com/@nasa" and tk["tiktok-range"] == "1-5" and tk["videos"] is True
    assert tk["photos"] is False and tk["image-filter"] == "type == 'video'" and tk["timeout"] == 5
    assert kw["date_field"] == "date" and kw["pinned_expr"] == TTE.PINNED and kw["filename"] == TTE.FILENAME
    assert kw["directory"] == ["tiktok", "{user|author[uniqueId]|id}"] and kw["caption"] is TTE.CAPTION
    assert kw["incremental_folder"] == og_tmp / "tiktok" / "nasa"
    # a single post: no date filter, no range
    spec = spec_for("tiktok", "https://www.tiktok.com/@nasa/video/77", og_tmp, max_items=5, date_from="20260101")
    eng.run(spec, FakeEm())
    url, kw = calls[-1]
    assert kw["date_field"] is None and "tiktok-range" not in kw["extractor_opts"]["tiktok"] and kw["incremental_folder"] is None
    assert kw["extractor_opts"]["tiktok"]["image-filter"] == "type != 'avatar'"
    # a profile with a date range never uses tiktok-range (it would count filtered posts)
    spec = spec_for("tiktok", "https://www.tiktok.com/@nasa", og_tmp, max_items=5, date_from="20260101")
    eng.run(spec, FakeEm())
    assert "tiktok-range" not in calls[-1][1]["extractor_opts"]["tiktok"]
    # nothing downloaded: status bits decide the error class
    state["files"] = 0
    # v0.11 G1: status 1 / 128 (unexpected error, bad JSON, network) is transient, not 「风控」; other bits stay
    for status, exc in ((16, NEED_LOGIN), (8, PERMANENT), (4, (E.TransientError, RuntimeError)), (1, E.TransientError),
                        (128, E.TransientError), (32, RATE_LIMITED)):
        state["status"] = status
        with pytest.raises(exc):
            eng.run(spec_for("tiktok", "https://www.tiktok.com/@nasa", og_tmp), FakeEm())
    state["status"] = 0
    em = FakeEm()
    eng.run(spec_for("tiktok", "https://www.tiktok.com/@nasa", og_tmp, date_from="20260101"), em)
    assert "日期范围内没有" in em.text("warn")
    em = FakeEm()
    eng.run(spec_for("tiktok", "https://www.tiktok.com/@nasa/video/1", og_tmp), em)
    assert "没有找到可下载" in em.text("warn")


# ====================================================================== gdl_runner
from cozone.engines import gdl_runner as GDL  # noqa: E402


def test_gdl_date_filter_expr_and_post_streak():
    o = TaskOptions()
    assert GDL.date_filter_expr(o) is None
    o = TaskOptions(date_from="20260101", date_to="20260131")
    expr = GDL.date_filter_expr(o, "date", "locals().get('pinned')")
    assert "timedelta(hours=8)" in expr and "<= '20260131'" in expr and ">= '20260101'" in expr
    assert "(not (locals().get('pinned')) and abort())" in expr and expr.startswith("(not date) or (")
    assert "abort()" in GDL.date_filter_expr(TaskOptions(date_from="20260101")) and "False" in GDL.date_filter_expr(TaskOptions(date_from="20260101"))
    assert "abort" not in GDL.date_filter_expr(TaskOptions(date_to="20260101"))
    # a post with many files counts once; N consecutive fully-existing posts stop the extractor
    s = GDL.PostStreak(2)
    assert not s.file("p1", True, 1, 3) and not s.file("p1", True, 2, 3) and not s.file("p1", True, 3, 3)
    assert s.streak == 1 and s.posts == 1
    assert not s.file("p2", False, 1, 1) and s.streak == 0
    assert not s.file("p3", True, 1, 1) and s.file("p4", True, 1, 1) is True and s.stopped
    s2 = GDL.PostStreak(1)
    assert not s2.file("a", True) and s2.file("b", True) is True        # judged when the next post starts
    s3 = GDL.PostStreak(1)
    s3.file("a", True)
    s3.finish()
    assert s3.posts == 1 and not s3.stopped
    assert GDL.PostStreak(0).file("a", True, 1, 1) is False
    assert GDL.post_key({"tweet_id": 5}) == "5" and GDL.post_key({"id": ""}) is None and GDL.post_key({"x": 1}, ("x",)) == "1"


def test_gdl_log_handler_and_caption_writer(og_tmp):
    em = FakeEm()
    h = GDL._EmitterLogHandler(em)
    log = logging.getLogger("og_test_gdl")
    log.propagate = False
    log.addHandler(h)
    log.setLevel(logging.INFO)
    log.info("hello")
    log.warning("AuthorizationError: login required")
    log.error("429 Too Many Requests")
    log.error("NotFoundError: user not found")
    log.removeHandler(h)
    assert h.login_problem and h.rate_limited and h.not_found and len(h.errors) == 2
    assert [lv for lv, _ in em.logs] == ["info", "warn", "error", "error"]
    spec = spec_for("x", "u", og_tmp, kind="profile")
    cw = GDL._CaptionWriter(spec, em, XE.GDL_CAPTION)

    class PF:
        realdirectory = str(og_tmp / "x" / "nasa")
        directory = realdirectory

        @staticmethod
        def clean_segment(s):
            return s.replace("/", "_")
    from datetime import datetime
    kw = {"date": datetime(2026, 10, 30, 19, 49, 32), "tweet_id": 42, "content": "hello world", "num": 1,
          "author": {"nick": "NASA", "name": "NASA"}, "favorite_count": 7, "retweet_count": 0}
    cw.write(PF, kw)
    cw.write(PF, kw)                                            # same post again: written once
    assert cw.written == 1
    txt = (og_tmp / "x" / "nasa" / "20261031_42.txt").read_text("utf-8")   # 19:49 UTC -> 10-31 in Shanghai
    assert "作者: NASA (@NASA)" in txt and "点赞: 7" in txt and "转发: 0" in txt and txt.rstrip().endswith("hello world")
    assert "发布时间: 2026-10-31" in txt


def test_gdl_run_configures_and_classifies(og_tmp, monkeypatch):
    from gallery_dl import config, exception, job

    seen = {}

    def bare_init(self):
        # gallery-dl's predicates without touching the extractor (its initialize() would load the browser cookies)
        self.pred_url = self.pred_post = self.pred_queue = lambda u, kw: True
    monkeypatch.setattr(job.Job, "_init", bare_init)

    def fake_run(self):
        seen["url"] = self.url if hasattr(self, "url") else None
        seen["skip"] = config.get(("extractor",), "skip")
        if seen.get("posts"):
            self._init()                                         # (gdl_runner's _Job wraps the post predicate)
            try:
                for _ in range(seen["posts"]):                   # the listing offers these posts, newest first
                    self.pred_post("", {"date": None})
            except exception.StopExtraction:
                seen["stopped"] = True
        seen["filter"] = config.get(("extractor",), "post-filter")
        seen["range"] = config.get(("extractor",), "post-range")
        seen["tiktok"] = config.get(("extractor", "tiktok"), "videos")
        seen["rate"] = config.get(("downloader",), "rate")
        seen["proxy"] = config.get(("extractor",), "proxy")
        seen["cookies"] = config.get(("extractor",), "cookies")
        for status, logmsg in seen.get("script", []):
            if logmsg:
                logging.getLogger("gallery-dl").error(logmsg)
            return status
        return 0
    monkeypatch.setattr(job.DownloadJob, "run", fake_run)
    em = FakeEm()
    spec = spec_for("tiktok", "https://www.tiktok.com/@nasa", og_tmp, kind="profile", max_items=3, date_from="20260101",
                    speed_limit_kb=200, stop_on_existing=5)
    spec.proxy = "http://127.0.0.1:1"
    spec.cookies = {"browser": "firefox"}
    folder = og_tmp / "tiktok" / "nasa"
    common.IncompleteMarker(folder).set("earlier")
    em.ok = 1                                                    # pretend one file was saved
    seen["posts"] = 4                                            # one more than 最多 3 条: the limit cuts the listing
    status = GDL.run_gallery_dl(spec, em, extractor_opts={"tiktok": {"videos": True}}, date_field="date",
                                incremental_folder=folder)
    seen["posts"] = 0
    assert status == 0 and seen["skip"] is True and seen["range"] == "1-3" and "20260101" in seen["filter"]
    assert seen["tiktok"] is True and seen["rate"] == 200 * 1024 and seen["proxy"] == "http://127.0.0.1:1"
    assert seen["cookies"] == ["firefox"] and seen["stopped"]
    # v0.11 final: 最多 3 条 + a date range only scan that range: the marker stays for the next run without limits
    assert "本次设了「最多 3 条」和「日期范围」，只完整检查这个范围" in em.text("warn")
    assert common.IncompleteMarker(folder).exists(), "a limited run keeps the marker"
    em = FakeEm()
    em.ok = 1
    spec = spec_for("tiktok", "https://www.tiktok.com/@nasa", og_tmp, kind="profile", stop_on_existing=5)
    spec.cookies = {"browser": "firefox"}
    GDL.run_gallery_dl(spec, em, extractor_opts={"tiktok": {"videos": True}}, date_field="date",
                       incremental_folder=folder)
    assert "本次忽略「只补新内容」做一次完整扫描" in em.text("warn")
    assert not common.IncompleteMarker(folder).exists(), "a complete run clears the marker"
    # status 16 with nothing downloaded -> NeedLogin; a 429 error line -> rate limited; not found -> permanent
    for script, exc in (([(16, "")], NEED_LOGIN), ([(0, "HTTP 429 Too Many Requests")], RATE_LIMITED),
                        ([(8, "NotFoundError: user not found")], PERMANENT)):
        seen["script"] = script
        with pytest.raises(exc):
            GDL.run_gallery_dl(spec_for("tiktok", "https://www.tiktok.com/@nasa", og_tmp, kind="profile"), FakeEm())
    # rate limited after some files: task flagged incomplete + marker set
    seen["script"] = [(4, "HTTP 429 Too Many Requests")]
    em = FakeEm()
    em.ok = 2
    GDL.run_gallery_dl(spec_for("tiktok", "https://www.tiktok.com/@nasa", og_tmp, kind="profile"), em, incremental_folder=folder)
    assert em.incomplete and common.IncompleteMarker(folder).exists()


# ====================================================================== ytdl_runner
from cozone.engines import ytdl_runner as YR  # noqa: E402


def test_ytdl_runner_accounting_and_logger(og_tmp, monkeypatch):
    em = FakeEm()
    spec = spec_for("bilibili", "https://www.bilibili.com/video/BV1", og_tmp, kind="single", speed_limit_kb=100)
    spec.proxy = "http://127.0.0.1:1"
    caps: list = []
    yr = YR.YtdlRunner(spec, em, str(og_tmp / "%(upload_date)s_%(id)s.%(ext)s"), caption_hook=caps.append, playlistend=2)
    assert yr.ydl.params["ratelimit"] == 100 * 1024 and yr.ydl.params["proxy"] == "http://127.0.0.1:1"
    assert yr.ydl.params["playlistend"] == 2 and yr.ydl.params["outtmpl"]["default"].endswith(".%(ext)s")
    lg = YR._Logger(yr)
    lg.debug("[debug] noise")
    lg.debug("[Merger] merging")
    lg.warning("Format(s) 1080P 60帧 are missing; you have to become a premium member")
    lg.warning("Falling back on generic information extractor")
    lg.warning("real warning")
    lg.error("ERROR: [BiliBili] 1: This video is only available for premium members")
    assert yr.login_problem and yr.errors == ["[BiliBili] 1: This video is only available for premium members"]
    assert "清晰度 1080P 60帧 需要大会员" in em.text() and "[yt-dlp] real warning" in em.text("warn")
    assert "generic" not in em.text()
    # announce / finish / report
    info = {"id": "BV1", "title": "T", "timestamp": 1643947497}
    yr._announce(info)
    assert em.total == 1 and info.get("og_date") == day_str(1643947497) == info.get("upload_date")
    yr._announce(info)
    assert em.total == 1, "announced once per id"
    yr.report(dict(info), og_tmp / "f.mp4", downloaded=True)
    yr.report(dict(info), og_tmp / "f.mp4", downloaded=True)
    assert yr.ok == 1 and em.ok == 1 and len(caps) == 1 and caps[0]["filepath"] == str(og_tmp / "f.mp4")
    yr.report({"id": "BV2"}, og_tmp / "g.mp4", downloaded=False)
    assert yr.skip == 1 and em.skip == 1 and em.total == 2
    # date filter: a video outside the range is neither announced nor counted
    spec2 = spec_for("bilibili", "u", og_tmp, kind="single", date_from="20300101")
    yr2 = YR.YtdlRunner(spec2, FakeEm(), str(og_tmp / "%(id)s.%(ext)s"), date_filter=True)
    yr2._announce({"id": "old", "timestamp": 1643947497})
    assert yr2.date_skipped == 1 and yr2.em.total == 0
    yr.close()
    yr2.close()


def test_ytdl_runner_download_retries_transient_then_reports(og_tmp, monkeypatch):
    em = FakeEm()
    yr = YR.YtdlRunner(spec_for("bilibili", "u", og_tmp, kind="single"), em, str(og_tmp / "%(id)s.%(ext)s"))
    attempts = []

    def extract_info(url, download=True):
        attempts.append(url)
        if len(attempts) == 1:
            yr._announce({"id": "v1", "title": "T"})
            raise RuntimeError("HTTP Error 412: Precondition Failed")
        yr._finish({"id": "v1", "filepath": str(og_tmp / "v1.mp4"), "__real_download": True})
        return {}
    monkeypatch.setattr(yr.ydl, "extract_info", extract_info)
    assert yr.download("https://www.bilibili.com/video/v1") is True
    assert len(attempts) == 2 and yr.ok == 1 and "秒后重试" in em.text("warn")
    # a permanent error: the announced video is reported as failed, download() returns False
    em2 = FakeEm()
    yr2 = YR.YtdlRunner(spec_for("bilibili", "u", og_tmp, kind="single"), em2, str(og_tmp / "%(id)s.%(ext)s"))

    def fail(url, download=True):
        yr2._announce({"id": "v2", "title": "T2"})
        raise RuntimeError("[BiliBili] v2: 稿件不可见")
    monkeypatch.setattr(yr2.ydl, "extract_info", fail)
    assert yr2.download("u") is False and yr2.fail == 1 and em2.fail == 1 and em2.files[0][1] == "T2"
    assert "稿件不可见" in yr2.last_error
    # error before any video was announced -> one failed entry for the URL
    em3 = FakeEm()
    yr3 = YR.YtdlRunner(spec_for("bilibili", "u", og_tmp, kind="single"), em3, str(og_tmp / "%(id)s.%(ext)s"))
    monkeypatch.setattr(yr3.ydl, "extract_info", lambda url, download=True: (_ for _ in ()).throw(RuntimeError("Unsupported URL")))
    assert yr3.download("https://x/") is False and em3.fail == 1 and em3.total == 1 and em3.files[0][1] == "https://x/"
    for r in (yr, yr2, yr3):
        r.close()


# ====================================================================== v0.8 quality / size caps
# One fixture with several qualities per engine: cap 720 picks 720, a cap between rungs picks the
# nearest lower one, a cap below every rung picks the smallest; a known size over max_file_mb is a
# "超过大小上限 N MB" skip; 「画质上限 …」 is logged once per task.  (Downloader / yt-dlp / gallery-dl
# level: tests/test_quality_caps.py and tests/test_gdl_media.py.)
CAP_MSG = "超过大小上限 {} MB"


def _cap_notes(em) -> list[str]:
    return [m for _, m in em.logs if m.startswith("画质上限")]


# ---- Weibo: playback_list quality_index 1080 / 720 / 480 (recorded status_show)
@pytest.mark.parametrize("cap, label", [(0, "mp4_1080p"), (720, "mp4_720p"), (600, "mp4_hd"), (240, "mp4_hd")])
def test_weibo_quality_cap_on_recorded_status(wb, og_tmp, cap, label):
    show = load("weibo", "status_show")
    eng, spec, em, _ = wb(og_tmp, f"https://weibo.com/2803301701/{show['mblogid']}", "single", captions=False, max_height=cap)
    eng.run(spec, em)
    videos = [u for u, p, _ in FakeDownloader.instances[-1].files if p.suffix == ".mp4"]
    assert len(videos) == 1 and f"label={label}&" in videos[0]
    notes = _cap_notes(em)
    if cap == 0:
        assert notes == []
    elif cap == 240:
        assert notes == ["画质上限 240p：没有不高于 240p 的画质，选择最低的 480p（原画 1080p）"]
    else:
        assert notes == [f"画质上限 {cap}p：选择 {720 if cap == 720 else 480}p（原画 1080p）"]


def test_weibo_size_cap_uses_playback_size(wb, og_tmp):
    show = load("weibo", "status_show")
    url = f"https://weibo.com/2803301701/{show['mblogid']}"
    # the 1080p file is 11.8 MB (play_info.size): over a 10 MB cap -> skipped, the pictures are kept
    eng, spec, em, _ = wb(og_tmp, url, "single", captions=False, max_file_mb=10)
    eng.run(spec, em)
    skips = [(Path(p).suffix, m) for s, p, m in em.files if s == "skip"]
    assert skips == [(".mp4", CAP_MSG.format(10))] and em.fail == 0
    sizes = FakeDownloader.instances[-1].sizes
    assert max(v or 0 for v in sizes.values()) == 11815191
    # cap 720 picks the 6.9 MB rendition, which fits
    eng, spec, em, _ = wb(og_tmp / "b", url, "single", captions=False, max_file_mb=10, max_height=720)
    eng.run(spec, em)
    assert [s for s, p, _ in em.files if p.endswith(".mp4")] == ["ok"]
    # m.weibo.cn fallback: the urls dict becomes a ladder the cap can choose from
    sess = FakeSession()
    sess.route("m.weibo.cn/statuses/show", FakeResponse(200, body={"ok": 1, "data": {"id": 1, "page_info": {
        "type": "video", "urls": {"mp4_720p_mp4": "https://v/720.mp4", "mp4_hd_mp4": "https://v/hd.mp4",
                                  "mp4_ld_mp4": "https://v/ld.mp4"}}}}))
    eng.s, eng.spec = sess, spec_for("weibo", url, og_tmp, kind="single")
    mi = eng._show_mobile("1")["page_info"]["media_info"]
    assert mi["stream_url_hd"] == "https://v/720.mp4"
    assert WBE.WeiboEngine._best_video(mi, 480) == "https://v/hd.mp4"
    assert WBE.WeiboEngine._best_video(mi, 100) == "https://v/ld.mp4"
    assert WBE.WeiboEngine._best_video({"mp4_720p_mp4": "//v/7.mp4", "mp4_hd_url": "//v/h.mp4"}, 480) == "https://v/h.mp4"


# ---- Douyin: bit_rate gears 1080 (h264 + h265) / 720 / 576 with data_size
@pytest.mark.parametrize("cap, gear", [(0, "normal_1080_0"), (720, "normal_720_0"), (600, "adapt_540_1"),
                                       (480, "adapt_540_1")])
def test_douyin_gear_choice_under_cap(dy, og_tmp, cap, gear):
    aw = load("douyin", "video_gears")
    eng, spec, em, _ = dy(og_tmp, f"https://www.douyin.com/video/{aw['aweme_id']}", detail=aw, captions=False, max_height=cap)
    eng.run(spec, em)
    urls, path, _ = FakeDownloader.instances[-1].files[0]
    want = next(g for g in aw["video"]["bit_rate"] if g["gear_name"] == gear)["play_addr"]["url_list"]
    assert path.name.endswith("_1.mp4") and urls == want                  # that gear's mirrors only
    notes = _cap_notes(em)
    assert (notes == []) if cap == 0 else (len(notes) == 1 and "原画 1080p" in notes[0])


def test_douyin_size_cap_and_share_page_ratio(dy, og_tmp):
    aw = load("douyin", "video_gears")
    # 1080p gear data_size 12.5 MB > 10 MB -> skipped at once; with cap 720 the 6.8 MB gear fits
    eng, spec, em, _ = dy(og_tmp, f"https://www.douyin.com/video/{aw['aweme_id']}", detail=aw, captions=False,
                          max_file_mb=10)
    eng.run(spec, em)
    assert [(s, m) for s, _, m in em.files] == [("skip", CAP_MSG.format(10))]
    eng, spec, em, _ = dy(og_tmp / "b", f"https://www.douyin.com/video/{aw['aweme_id']}", detail=aw, captions=False,
                          max_file_mb=10, max_height=720)
    eng.run(spec, em)
    assert [s for s, _, _ in em.files] == ["ok"]
    assert FakeDownloader.instances[-1].sizes == {f"{DYE._date(aw)}_{aw['aweme_id']}_1.mp4": 6_800_000}
    # share page (no gear list): the play URL's ratio carries the cap
    share = {"play_addr": {"url_list": ["https://www.iesdouyin.com/aweme/v1/playwm/?video_id=v0&ratio=720p"]},
             "width": 1080, "height": 1920}
    play = "https://www.iesdouyin.com/aweme/v1/play/?video_id=v0&ratio="
    assert DYE.best_video_urls(share) == [play + "1080p", play + "720p"]
    assert DYE.best_video_urls(share, 720) == [play + "720p"]
    assert DYE.best_video_urls(share, 600) == [play + "540p"]
    assert DYE.best_video_urls(share, 100) == [play + "360p"]
    ch = DYE.video_choice(share, 720)
    assert (ch["q"], ch["best_q"], ch["size"]) == (720, 1080, None)


# ---- Instagram: progressive 720x1280 + DASH 1080 / 720 / 480 / 360 (labels + FBContentLength)
def _ig_engine(og_tmp, **opts):
    ff = og_tmp / "ffmpeg.exe"
    ff.parent.mkdir(parents=True, exist_ok=True)
    ff.write_bytes(b"")
    eng = IGE.InstagramEngine()
    eng.spec = spec_for("instagram", "https://www.instagram.com/p/DLadder01/", og_tmp, kind="single", captions=False, **opts)
    eng.spec.ffmpeg = str(ff)
    eng.em = FakeEm()
    eng.dl = FakeDownloader(eng.spec, eng.em)
    return eng


@pytest.mark.parametrize("cap, want", [(0, "1080"), (720, "prog"), (600, "480"), (480, "480"), (240, "360")])
def test_instagram_quality_cap_on_dash_ladder(og_tmp, cap, want):
    item = load("instagram", "dash_ladder")
    plan = ig_api.video_plan(item, can_mux=True, max_height=cap)
    if want == "prog":                                    # the 720p progressive file ties DASH 720p: no mux needed
        assert plan["dash"] is None and "/prog720.mp4" in plan["url"] and plan["q"] == 720
    else:
        assert f"/{want}.mp4" in plan["dash"][0] and "/aud.mp4" in plan["dash"][1] and plan["q"] == int(want)
    eng = _ig_engine(og_tmp, max_height=cap)
    n_files, _ = eng._queue_post(item, og_tmp / "ig")
    assert n_files == 1
    notes = _cap_notes(eng.em)
    assert (notes == []) if cap == 0 else (len(notes) == 1 and "原画 1080p" in notes[0])
    if want == "prog":
        assert eng.dl.files[0][0] == plan["url"]
    else:
        fn, args, kw = eng.dl.pool.jobs[0]
        assert fn is common.dash_job and args[2] == plan["dash"][0] and "sizes" not in kw   # no size cap: no sizes


def test_instagram_size_cap_passes_manifest_sizes(og_tmp):
    item = load("instagram", "dash_ladder")
    eng = _ig_engine(og_tmp, max_height=480, max_file_mb=3)
    eng._queue_post(item, og_tmp / "ig")
    fn, args, kw = eng.dl.pool.jobs[0]
    assert fn is common.dash_job and kw["sizes"] == (3_200_000, 520_000)      # FBContentLength of video + audio
    # no ffmpeg: the progressive file is the only choice
    assert ig_api.video_plan(item, False, 480) == {"url": item["video_versions"][0]["url"], "dash": None, "q": 720,
                                                    "best_q": 720, "sizes": None}


# ---- Threads: the same ladder through th_api.video_info / ThreadsEngine._queue_video
@pytest.mark.parametrize("cap, want", [(0, "1080"), (720, None), (480, "480"), (100, "360")])
def test_threads_quality_cap_on_dash_ladder(og_tmp, cap, want):
    item = load("instagram", "dash_ladder")
    vi = th_api.video_info(item, cap)
    if want is None:
        assert vi["dash"] is None and vi["q"] == 720
    else:
        assert f"/{want}.mp4" in vi["dash"]["video"] and vi["dash"]["q"] == int(want)
    ff = og_tmp / "ffmpeg.exe"
    ff.parent.mkdir(parents=True, exist_ok=True)
    ff.write_bytes(b"")
    eng = THE.ThreadsEngine()
    eng.spec = spec_for("threads", "https://www.threads.com/@nasa/post/DLadder01", og_tmp, kind="single",
                        captions=False, max_height=cap, max_file_mb=5 if cap == 480 else 0)
    eng.spec.ffmpeg = str(ff)
    eng.em = FakeEm()
    eng.dl = FakeDownloader(eng.spec, eng.em)
    assert eng._queue_post(item, og_tmp / "th")[0] == 1
    notes = _cap_notes(eng.em)
    assert (notes == []) if cap == 0 else (len(notes) == 1 and "原画 1080p" in notes[0])
    if want is None:
        assert eng.dl.files[0][0] == vi["url"]
    else:
        fn, args, kw = eng.dl.pool.jobs[0]
        assert args[2] == vi["dash"]["video"]
        assert args[-1] == (f"DASH 画质 {want}p (长边 {vi['dash']['long']}px)" if cap else "DASH 最高画质 (长边 1920px)")
        assert kw.get("sizes") == ((3_200_000, 520_000) if cap == 480 else None)


# ---- X: syndication mediaDetails with mp4 variants 320x568 / 480x852 / 720x1280
@pytest.mark.parametrize("cap, res", [(0, "720x1280"), (720, "720x1280"), (600, "480x852"), (480, "480x852"),
                                      (240, "320x568")])
def test_x_quality_cap_on_video_variants(xe, og_tmp, cap, res):
    sess = FakeSession()
    sess.route("cdn.syndication.twimg.com/tweet-result", FakeResponse(200, body=load("x", "video_variants")))
    eng, spec, em, _ = xe(og_tmp, "https://x.com/NASA/status/2116000000000000001", sess=sess, captions=False,
                          max_height=cap)
    eng.run(spec, em)
    files = FakeDownloader.instances[-1].files
    assert [p.suffix for _, p, _ in files] == [".mp4", ".jpg"] and f"/vid/avc1/{res}/" in files[0][0]
    notes = _cap_notes(em)
    assert (notes == []) if res == "720x1280" else (len(notes) == 1 and notes[0].endswith("（原画 720p）"))
    variants = load("x", "video_variants")["mediaDetails"][0]["video_info"]["variants"]
    assert XE.variant_q(variants[1]) == 320
    assert XE.variant_q({"url": "https://v/x.mp4", "width": 1280, "height": 720}) == 720
    assert XE._best_variant(variants, cap) == files[0][0]
