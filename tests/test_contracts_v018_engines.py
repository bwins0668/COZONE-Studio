"""v0.18 contract K3 (C4): the new-platform engine kit and the offline site server.

* the shapes: ``run_gallery_dl(guard=False)`` and the report's ``not_found`` / ``challenge`` / ``auth`` (by gallery-dl's
  error class, whatever its status bit), ``YtdlRunner(refuse_live=, guard=)``, the two base classes, the four stubs and
  ``engines.REGISTRY``;
* ``GdlSiteEngine`` with a fake gallery-dl extractor (gallery-dl's own ``Extractor`` base, the real job): folder, file
  name ('_' -> '-'), caption, the refusal of an unknown page before any request, the errors by the report's booleans,
  the child guard;
* ``YtdlSiteEngine`` with fake yt-dlp extractors (``site_server.install_ies``): output template, ``.og_account``, the
  flat listing with ``SiteLedger`` (a file that is there costs no request; the streak stops paging), the gap between two
  videos (a fake sleep), a dry run that writes nothing, the FFmpeg check, the error table, live / looping / capped
  listings, and an AES-128 HLS video that yt-dlp hands to FFmpeg on 127.0.0.1;
* ``tests/site_server.py``: fixtures by (host, path, query subset), counts, tokens, ranges, ``rewrite_transport`` (real
  requests of gallery-dl and yt-dlp land on 127.0.0.1) and ``local_only`` (sockets, names, child processes, playlists).

Offline: everything is on 127.0.0.1 and every test that runs a kernel runs inside ``local_only``.
"""
from __future__ import annotations

import inspect
import json
import re
import subprocess
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

import site_server as SS
from cozone.core import platforms
from cozone.core.errors import IN_DEVELOPMENT, NeedLoginError, PermanentError, RateLimitedError, TransientError
from cozone.core.events import Emitter, parse_line
from cozone.core.models import LinkKind, TaskOptions, TaskSpec
from cozone.core.router import classify
from cozone.engines import base
from cozone.engines import gdl_runner as GDL
from cozone.engines import site_gdl as SG
from cozone.engines import site_ytdl as SY
from cozone.engines.ytdl_runner import YtdlRunner

ENGINE_MODULES = ("site_gdl", "site_ytdl", "niconico_engine", "pinterest_engine", "twitch_engine", "tumblr_engine")
STUBS = ()  # G2 implemented all four; real extraction is covered in the platform test modules.
FAKE = "https://fake.example.test"
CDN = "cdn.example.test"


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(base, "DRY_RUN", False)


class Rec:
    """stdout stand-in for Emitter: every event."""

    def __init__(self):
        self.events: list[dict] = []

    def write(self, s):
        for line in s.splitlines():
            if line.strip():
                self.events.append(parse_line(line))

    def flush(self):
        pass

    def files(self, status=None):
        return [e for e in self.events if e.get("t") == "file" and (status is None or e["status"] == status)]

    def logs(self):
        return [e.get("msg", "") for e in self.events if e.get("t") == "log"]


def make_em():
    rec = Rec()
    return Emitter(rec), rec


def spec_of(url: str, out: Path, platform: str, **opts) -> TaskSpec:
    o = {"sleep": 0, "timeout": 5, "captions": True, "file_workers": 2, "chunks": 1, **opts}
    return TaskSpec(url=url, platform=platform, kind=classify(url).kind.value, out_dir=str(out),
                    options=TaskOptions(**o))


@pytest.fixture
def server():
    s = SS.SiteServer()
    yield s
    s.close()


# ====================================================================== shapes
def test_run_gallery_dl_takes_guard_last_and_off():
    params = list(inspect.signature(GDL.run_gallery_dl).parameters.values())
    assert params[-1].name == "guard" and params[-1].default is False
    assert [p.name for p in params[:-1]][-3:] == ["report", "child_guard", "ytdl_opts"]


def test_ytdl_runner_takes_two_keyword_flags(og_tmp):
    p = inspect.signature(YtdlRunner.__init__).parameters
    for name in ("refuse_live", "guard"):
        assert p[name].kind is inspect.Parameter.KEYWORD_ONLY and p[name].default is False
    em, _ = make_em()
    spec = spec_of("https://www.youtube.com/watch?v=abcdefghijk", og_tmp, "youtube")
    with YtdlRunner(spec, em, "%(id)s.%(ext)s") as yr:
        assert (yr.refuse_live, yr.guard) == (False, False)
    with YtdlRunner(spec, em, "%(id)s.%(ext)s", refuse_live=True, guard=True) as yr:
        assert (yr.refuse_live, yr.guard) == (True, True)


def test_base_classes_are_configured_by_class_attributes():
    g = SG.GdlSiteEngine
    assert (g.category, g.directory, g.caption, g.date_field, g.post_keys) == ("", None, None, "date", ("id",))
    assert g.filename.startswith(GDL.GDL_DAY + "_") and "{id!s:R_/-/}" in g.filename     # (an id spells '_' as '-')
    assert SG.gdl_id("post_id") == "{post_id!s:R_/-/}"
    for cls in (SG.GdlSiteEngine, SY.YtdlSiteEngine):
        assert {"not_found", "login", "rate", "challenge", "nothing", "unknown_page"} <= set(cls.texts)
        assert all(isinstance(v, str) and v for v in cls.texts.values())
        assert cls.kinds == ("single", "profile", "collection")
    for name in ("normalize", "opts", "incremental_folder", "child_reason", "judge", "run"):
        assert callable(getattr(g, name))
    y = SY.YtdlSiteEngine
    assert "%(og_id" in y.outtmpl                     # (``og_id`` = the id with '_' as '-')
    lo, hi = y.gap
    assert 0 <= lo <= hi and (y.needs_ffmpeg, y.errors) == (False, ())
    for name in ("normalize", "opts", "folder_of", "list_folder", "entry_url", "caption", "error_for", "run"):
        assert callable(getattr(y, name))
    assert SY.FFMPEG_MISSING.replace("{label}", "niconico") == "缺少 FFmpeg，无法下载 niconico 的加密视频"
    assert SY.LIST_CAP == 2000 and SY.LIST_CAP_TEXT == "列表超过 2,000 条，只下载了最新的 2,000 条"
    assert SY.file_id("a_b-c") == "a-b-c"


def test_module_docs_state_the_rules():
    import importlib

    for mod in ("site_gdl", "site_ytdl"):
        doc = importlib.import_module(f"cozone.engines.{mod}").__doc__
        assert "新平台引擎只配置、不打补丁" in doc and "ID 里的下划线换成「-」" in doc


def test_new_engine_modules_patch_no_kernel():
    """The kit only configures the runners: no setattr on kernel objects, no gdl_compat table of its own."""
    import ast

    root = Path(GDL.__file__).parent
    for mod in ENGINE_MODULES:
        src = (root / f"{mod}.py").read_text("utf-8")
        names = {n.id for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Name)}
        imported = {a.name for n in ast.walk(ast.parse(src)) if isinstance(n, (ast.Import, ast.ImportFrom))
                    for a in n.names}
        assert not ({"setattr", "gdl_compat"} & (names | imported)), mod
        assert "\r\n" not in src


@pytest.mark.parametrize("key,cls_name,base_cls", STUBS)
def test_stub_engines(key, cls_name, base_cls, og_tmp):
    import importlib

    from cozone import engines

    mod = importlib.import_module(f"cozone.engines.{key}_engine")
    cls = getattr(mod, cls_name)
    assert issubclass(cls, base_cls) and cls.name == key
    em, rec = make_em()
    with pytest.raises(PermanentError) as ei:
        cls().run(TaskSpec(url="https://example.test/x", platform=key, kind="single", out_dir=str(og_tmp),
                           options=TaskOptions()), em)
    assert str(ei.value) == IN_DEVELOPMENT and rec.events == []
    if platforms.is_known(key):                         # (switched on: the descriptor's engine field)
        assert engines.REGISTRY[key] == f"{key}_engine:{cls_name}" == platforms.info(key).engine
        assert isinstance(engines.get_engine(key), cls)
    else:
        assert key not in engines.REGISTRY


@pytest.mark.parametrize("key,url", [])  # no platform entry remains a development stub
def test_a_stub_platform_task_ends_permanent_in_the_worker(key, url, og_tmp):
    from cozone.core import worker

    if classify(url).platform.value != key:
        pytest.skip(f"{key} is switched off (its links are 「其他网站」)")
    em, rec = make_em()
    with SS.local_only():
        worker.run_worker(TaskSpec(url=url, platform=key, kind="single", out_dir=str(og_tmp),
                                   options=TaskOptions()), em)
    errors = [e for e in rec.events if e.get("t") == "error"]
    assert [(e["kind"], e["msg"]) for e in errors] == [("permanent", IN_DEVELOPMENT)]
    assert not any(og_tmp.iterdir())


# ====================================================================== fake gallery-dl extractors
def install_gdl(monkeypatch, prefix: str, items, category: str = "fake"):
    """``extractor.find(url)`` -> a gallery-dl extractor (its own ``Extractor`` base) for every url starting with
    ``prefix``; ``items(extractor)`` yields its messages.  Returns the urls of the extractors that ran.  (A child of
    the same category is never followed: gallery-dl's default blacklist.)"""
    from gallery_dl import extractor
    from gallery_dl.extractor import common as gcommon

    made: list = []

    class FakeExtractor(gcommon.Extractor):
        subcategory = "user"
        directory_fmt = ("{category}",)
        filename_fmt = "{filename}.{extension}"
        archive_fmt = "{id}"
        pattern = re.escape(prefix) + ".*"
        root = prefix

        def items(self):
            made.append(self.url)
            yield from items(self)

    FakeExtractor.category = category
    orig = extractor.find

    def find(url):
        if str(url).startswith(prefix):
            return FakeExtractor(re.match(FakeExtractor.pattern, url))
        return orig(url)

    monkeypatch.setattr(extractor, "find", find)
    return made


def _raising(exc):
    def items(ex):
        raise exc
        yield  # noqa: B901 - a generator
    return items


def _challenge():
    from gallery_dl import exception

    return exception.ChallengeError("Cloudflare challenge",
                                    SimpleNamespace(status_code=403, reason="Forbidden", url=FAKE + "/x"))


def _errors():
    from gallery_dl import exception

    return {"NotFoundError": (lambda: exception.NotFoundError("user"), "not_found"),
            "ChallengeError": (_challenge, "challenge"),
            "AuthorizationError": (lambda: exception.AuthorizationError(), "auth"),
            "AuthRequired": (lambda: exception.AuthRequired("cookies", "posts"), "auth"),
            "AuthenticationError": (lambda: exception.AuthenticationError(), "auth"),
            "HttpError": (lambda: exception.HttpError("'500 Server Error' for 'x'"), ""),
            "AbortExtraction": (lambda: exception.AbortExtraction("API request failed"), "")}


@pytest.mark.parametrize("name", list(_errors()))
def test_report_says_which_error_class_stopped_the_run(name, og_tmp, monkeypatch):
    make, key = _errors()[name]
    install_gdl(monkeypatch, FAKE, _raising(make()))
    em, _ = make_em()
    report: dict = {}
    with SS.local_only():
        try:
            GDL.run_gallery_dl(spec_of(FAKE + "/user/a", og_tmp, "x"), em, report=report)
        except Exception:  # noqa: BLE001 - (a login wall raises; the report is filled before)
            pass
    assert {k: report[k] for k in ("not_found", "challenge", "auth")} == {
        k: k == key for k in ("not_found", "challenge", "auth")}
    if name == "NotFoundError":
        assert report["status"] == 4                    # (the bit of every extraction error: never judged by it)


def test_report_sees_a_child_that_was_not_found(og_tmp, monkeypatch):
    from gallery_dl import exception
    from gallery_dl.extractor.common import Message

    install_gdl(monkeypatch, FAKE, lambda ex: iter([(Message.Queue, "https://child.example.test/p/1", {})]))
    ran = install_gdl(monkeypatch, "https://child.example.test", _raising(exception.NotFoundError("post")), "kid")
    em, _ = make_em()
    report: dict = {}
    with SS.local_only():
        GDL.run_gallery_dl(spec_of(FAKE + "/user/a", og_tmp, "x"), em, report=report)
    assert ran and report["not_found"] is True and not report["challenge"] and not report["auth"]


def test_events_are_the_same_with_and_without_the_report(og_tmp, monkeypatch):
    from gallery_dl import exception
    from gallery_dl.extractor.common import Message

    folder = og_tmp / "x" / "alice"
    folder.mkdir(parents=True)
    for n in (1, 2):
        (folder / f"p{n}.jpg").write_bytes(b"J" * 100)

    def items(ex):
        for n in (1, 2):
            kw = {"id": f"p{n}", "filename": f"p{n}", "extension": "jpg", "user": "alice"}
            yield Message.Directory, "", kw
            yield Message.Url, f"https://{CDN}/p{n}.jpg", kw
        raise exception.NotFoundError("page")
    install_gdl(monkeypatch, FAKE, items)
    runs = []
    for kw in ({}, {"report": {}, "guard": False}):
        em, rec = make_em()
        with SS.local_only():
            GDL.run_gallery_dl(spec_of(FAKE + "/user/alice", og_tmp, "x"), em, directory=["x", "{user}"], **kw)
        runs.append(rec.events)
    assert runs[0] == runs[1] and any(e.get("status") == "skip" for e in runs[0])


# ====================================================================== GdlSiteEngine
class GdlDemo(SG.GdlSiteEngine):
    """A configured engine on X links (any built-in key does: the kit routes by ``name``)."""
    name = "x"
    category = "fake"
    directory = ["x", "{user}"]
    caption = {"stem": GDL.GDL_DAY + "_{id!s:R_/-/}", "text": "{content}", "author": "{user}", "date": GDL.GDL_DAY,
               "url": "https://x.com/{user}/status/{id}"}

    def normalize(self, route):
        return f"{FAKE}/user/{route.ident}"


def _post(n: int, pid: str):
    from gallery_dl.extractor.common import Message

    kw = {"id": pid, "user": "alice", "num": n, "extension": "jpg", "content": f"第 {n} 条",
          "date": datetime(2026, 1, 2, 20, 0, 0)}
    return [(Message.Directory, "", kw), (Message.Url, f"https://{CDN}/media/{pid}.jpg", kw)]


def _spy(monkeypatch, module, name="run_gallery_dl"):
    calls: list[dict] = []
    real = getattr(module, name)

    def spy(*a, **k):
        calls.append(k)
        return real(*a, **k)
    monkeypatch.setattr(module, name, spy)
    return calls


def test_gdl_site_engine_saves_by_its_templates(og_tmp, monkeypatch, server):
    server.add(CDN, "/media/a_b.jpg", b"\xff\xd8" + b"J" * 3000)
    install_gdl(monkeypatch, FAKE, lambda ex: iter(_post(1, "a_b")))
    SS.rewrite_transport(monkeypatch, server, [CDN])
    calls = _spy(monkeypatch, SG)
    em, rec = make_em()
    with SS.local_only(server) as guard:
        GdlDemo().run(spec_of("https://x.com/alice", og_tmp, "x"), em)
    folder = og_tmp / "x" / "alice"
    assert (folder / "20260103_a-b_1.jpg").read_bytes()[:2] == b"\xff\xd8"
    assert "第 1 条" in (folder / "20260103_a-b.txt").read_text("utf-8")
    k = calls[0]
    assert k["guard"] is True and isinstance(k["report"], dict)
    assert k["child_guard"].__func__ is SG.GdlSiteEngine.child_reason
    assert k["incremental_folder"] == folder and k["date_field"] == "date" and k["post_key_fields"] == ("id",)
    assert server.count(CDN, "/media/a_b.jpg") == 1 and guard.count == 0


def test_gdl_site_engine_refuses_an_unknown_page_before_any_request(og_tmp, monkeypatch):
    made = install_gdl(monkeypatch, FAKE, lambda ex: iter(()))
    calls = _spy(monkeypatch, SG)
    monkeypatch.setattr(SG, "classify", lambda url: replace(classify("https://x.com/alice"), kind=LinkKind.UNKNOWN))
    em, rec = make_em()
    with SS.local_only(), pytest.raises(PermanentError) as ei:
        GdlDemo().run(spec_of("https://x.com/alice", og_tmp, "x"), em)
    assert str(ei.value) == GdlDemo().text("unknown_page") and "X / Twitter" in str(ei.value)
    assert calls == [] and made == []


@pytest.mark.parametrize("case", ["not_found", "challenge", "auth", "rate", "http", "nothing"])
def test_gdl_site_engine_maps_errors_by_the_report(case, og_tmp, monkeypatch):
    from gallery_dl import exception

    def rate(ex):
        ex.log.warning("'429 Too Many Requests' for '%s'", FAKE + "/api")
        return iter(())
    items = {"not_found": _raising(exception.NotFoundError("user")), "challenge": _raising(_challenge()),
             "auth": _raising(exception.AuthorizationError()), "rate": rate,
             "http": _raising(exception.HttpError("'500 Server Error' for 'x'")), "nothing": lambda ex: iter(())}
    install_gdl(monkeypatch, FAKE, items[case])
    eng = GdlDemo()
    em, rec = make_em()
    want = {"not_found": (PermanentError, "not_found"), "challenge": (RateLimitedError, "challenge"),
            "auth": (NeedLoginError, "login"), "rate": (RateLimitedError, "rate"), "http": (TransientError, "failed")}
    with SS.local_only():
        if case == "nothing":
            eng.run(spec_of("https://x.com/alice", og_tmp, "x"), em)
            assert eng.text("nothing") in [e.get("msg") for e in rec.events]
            return
        with pytest.raises(want[case][0]) as ei:
            eng.run(spec_of("https://x.com/alice", og_tmp, "x"), em)
    assert isinstance(ei.value, want[case][0]) and str(ei.value) == eng.text(want[case][1])
    assert want[case][0] is not TransientError or not isinstance(ei.value, (PermanentError, RateLimitedError))


def test_gdl_site_engine_never_follows_another_platform(og_tmp, monkeypatch):
    from gallery_dl.extractor.common import Message

    install_gdl(monkeypatch, FAKE, lambda ex: iter([(Message.Queue, "https://www.instagram.com/p/abc/", {})]))
    em, rec = make_em()
    with SS.local_only() as guard:
        GdlDemo().run(spec_of("https://x.com/alice", og_tmp, "x"), em)
    assert any("已跳过指向其他平台的链接" in m and "instagram.com" in m for m in rec.logs()) and guard.count == 0
    eng = GdlDemo()
    assert eng.child_reason("https://x.com/bob") == "" and eng.child_reason(f"https://{CDN}/a.jpg") == ""
    assert eng.child_reason("ytdl:https://www.youtube.com/watch?v=abcdefghijk")
    assert eng.child_reason("https://www.facebook.com/x")


# ====================================================================== fake yt-dlp extractors
class Site:
    """The fake video site: videos by id (an info dict or an exception), listings by user (entry ids or dicts, a
    page size); ``calls`` = video extractions, ``pages`` = listing pages fetched."""

    def __init__(self, server: SS.SiteServer):
        self.server = server
        self.videos: dict = {}
        self.users: dict = {}
        self.page = 3
        self.calls: list[str] = []
        self.pages = 0

    def video(self, vid: str, *, title: str = "标题", uploader: str = "投稿者A", uploader_id: str = "12345",
              ts: int = 1767225600, fmt: dict | None = None, **more) -> dict:
        path = f"/media/{vid}.mp4"
        self.server.add(CDN, path, b"V" * 6000, content_type="video/mp4")
        f = fmt or {"format_id": "mp4", "url": f"https://{CDN}{path}", "ext": "mp4", "vcodec": "avc1",
                    "acodec": "mp4a", "filesize": 6000}
        self.videos[vid] = {"id": vid, "title": title, "uploader": uploader, "uploader_id": uploader_id,
                            "timestamp": ts, "formats": [f], "webpage_url": f"https://video.example.test/watch/{vid}",
                            "description": f"{title} 的简介", "tags": ["甲", "乙"], **more}
        return self.videos[vid]


SITE: dict = {}


def _fake_ies():
    from yt_dlp.extractor.common import InfoExtractor
    from yt_dlp.utils import ExtractorError

    class FakeVideoIE(InfoExtractor):
        _VALID_URL = r"https?://video\.example\.test/watch/(?P<id>[\w-]+)"

        def _real_extract(self, url):
            site = SITE["site"]
            vid = self._match_id(url)
            site.calls.append(vid)
            item = site.videos.get(vid)
            if item is None:
                raise ExtractorError("Video not found", expected=True)
            if isinstance(item, BaseException):
                raise item
            return json.loads(json.dumps(item))

    class FakeUserIE(InfoExtractor):
        _VALID_URL = r"https?://video\.example\.test/user/(?P<id>\w+)"

        def _real_extract(self, url):
            site = SITE["site"]
            uid = self._match_id(url)
            entries = site.users[uid]

            def gen():
                for k in range(0, len(entries), site.page):
                    site.pages += 1
                    for e in entries[k:k + site.page]:
                        e = e if isinstance(e, dict) else {"id": e}
                        yield self.url_result(f"https://video.example.test/watch/{e['id']}", FakeVideoIE.ie_key(),
                                              e["id"], e.get("title"), **{k2: v for k2, v in e.items()
                                                                          if k2 not in ("id", "title")})
            return self.playlist_result(gen(), uid, f"{uid} 的视频", uploader="投稿者A", uploader_id="12345")

    return FakeVideoIE, FakeUserIE


class YtdlDemo(SY.YtdlSiteEngine):
    """A configured engine on YouTube links (its folders are 'account': ``.og_account``)."""
    name = "youtube"
    gap = (2.0, 3.0)
    target = ""

    def normalize(self, route):
        return self.target


@pytest.fixture
def site(server, monkeypatch):
    s = Site(server)
    SITE["site"] = s
    SS.install_ies(monkeypatch, *_fake_ies())
    SS.rewrite_transport(monkeypatch, server, [CDN])
    waits: list[float] = []
    monkeypatch.setattr(SY, "_sleep", waits.append)
    s.waits = waits
    yield s
    SITE.clear()


def _run(eng, url: str, out: Path, **opts):
    em, rec = make_em()
    spec = spec_of(url, out, eng.name, **opts)
    eng.run(spec, em)
    return em, rec


VIDEO_LINK = "https://www.youtube.com/watch?v=abcdefghijk"
USER_LINK = "https://www.youtube.com/@test"


def test_ytdl_site_engine_single_video(site, og_tmp, monkeypatch):
    site.video("sm_9x")
    made: list[dict] = []
    real = SY.YtdlRunner

    def runner(*a, **k):
        made.append(k)
        return real(*a, **k)
    monkeypatch.setattr(SY, "YtdlRunner", runner)
    eng = YtdlDemo()
    eng.target = "https://video.example.test/watch/sm_9x"
    with SS.local_only(site.server) as guard:
        em, rec = _run(eng, VIDEO_LINK, og_tmp)
    folder = og_tmp / "youtube" / "投稿者A"
    media = folder / "20260101_sm-9x_标题.mp4"
    assert media.read_bytes() == b"V" * 6000 and [e["status"] for e in rec.files()] == ["ok"]
    assert "youtube:12345" in (folder / ".og_account").read_text("utf-8")
    assert "sm_9x 1" in (folder / ".og_done.txt").read_text("utf-8")
    cap = (folder / "20260101_sm-9x_标题.txt").read_text("utf-8")
    assert "标题 的简介" in cap and "甲, 乙" in cap and "投稿者A" in cap
    assert made[0]["refuse_live"] is True and made[0]["guard"] is True and guard.count == 0
    assert not (folder / SY.TEMP_DIR).exists()


def test_ytdl_site_engine_listing_ledger_and_gap(site, og_tmp):
    ids = ["v_1", "v_2", "v_3", "v_4", "v_5"]
    for v in ids:
        site.video(v, title=f"视频{v[-1]}")
    site.users["u1"] = ids
    folder = og_tmp / "youtube" / "投稿者A"
    folder.mkdir(parents=True)
    (folder / "20251201_v-3_改过的标题.mp4").write_bytes(b"old")       # (there already, under another title)
    eng = YtdlDemo()
    eng.target = "https://video.example.test/user/u1"
    with SS.local_only(site.server):
        em, rec = _run(eng, USER_LINK, og_tmp, stop_on_existing=0)
    assert sorted(site.calls) == ["v_1", "v_2", "v_4", "v_5"] and site.pages == 2
    assert [e["status"] for e in rec.files()].count("ok") == 4
    assert any(e["status"] == "skip" and e.get("msg") == "已下载过" for e in rec.files())
    assert len(site.waits) == 3 and all(2.0 <= w <= 3.0 for w in site.waits)
    done = (folder / ".og_done.txt").read_text("utf-8").split()
    assert {"v_1", "v_2", "v_3", "v_4", "v_5"} <= set(done[::2])
    # the update: newest first, 「只补新内容」 2 -> two known videos stop it on the first page, nothing requested
    site.users["u1"] = ["v_6"] + ids
    site.video("v_6")
    site.calls.clear()
    site.pages = 0
    site.waits.clear()
    with SS.local_only(site.server):
        em, rec = _run(eng, USER_LINK, og_tmp, stop_on_existing=2)
    assert site.calls == ["v_6"] and site.pages == 1 and site.waits == []
    assert any("连续 2 个都已下载过" in m for m in rec.logs())


def test_ytdl_site_engine_dry_run_writes_nothing(site, og_tmp):
    for v in ("d_1", "d_2"):
        site.video(v)
    site.users["u2"] = ["d_1", "d_2"]
    eng = YtdlDemo()
    eng.target = "https://video.example.test/user/u2"
    with SS.local_only(site.server):
        em, rec = _run(eng, USER_LINK, og_tmp, dry_run=True)
    files = rec.files()
    assert [(e["status"], e.get("msg")) for e in files] == [("ok", "dry-run")] * 2
    assert all(Path(e["path"]).name.startswith("20260101_d-") for e in files)
    assert not (og_tmp / "youtube").exists() and site.server.count(CDN) == 0


def test_ytdl_site_engine_needs_ffmpeg_before_any_request(site, og_tmp):
    site.video("n1")

    class Needs(YtdlDemo):
        needs_ffmpeg = True
    eng = Needs()
    eng.target = "https://video.example.test/watch/n1"
    em, rec = make_em()
    spec = replace(spec_of(VIDEO_LINK, og_tmp, "youtube"), ffmpeg=None)
    with SS.local_only(site.server), pytest.raises(PermanentError) as ei:
        eng.run(spec, em)
    assert str(ei.value) == "缺少 FFmpeg，无法下载 YouTube 的加密视频" and site.calls == []


@pytest.mark.parametrize("said,cls,text", [
    ("This video is only available in Japan", PermanentError, "这个视频只能在日本观看"),
    ("Unable to download JSON metadata: HTTP Error 429: Too Many Requests", RateLimitedError, "rate"),
    ("Unable to download webpage: HTTP Error 404: Not Found", PermanentError, "not_found"),
    ("Something odd happened", TransientError, None),
])
def test_ytdl_site_engine_error_table_then_generic_rules(said, cls, text, site, og_tmp):
    from yt_dlp.utils import ExtractorError

    site.videos["e1"] = ExtractorError(said, expected=True)

    class Errs(YtdlDemo):
        errors = ((r"only available in Japan", PermanentError, "这个视频只能在日本观看"),)
    eng = Errs()
    eng.target = "https://video.example.test/watch/e1"
    with SS.local_only(site.server), pytest.raises(cls) as ei:
        _run(eng, VIDEO_LINK, og_tmp)
    want = text if text in (None, "这个视频只能在日本观看") else eng.text(text)
    assert type(ei.value) is cls and (want is None or str(ei.value) == want)
    if cls is TransientError:
        assert said in str(ei.value)


def test_ytdl_site_engine_refuses_unknown_pages(site, og_tmp, monkeypatch):
    monkeypatch.setattr(SY, "classify", lambda url: replace(classify(VIDEO_LINK), kind=LinkKind.UNKNOWN))
    eng = YtdlDemo()
    eng.target = "https://video.example.test/watch/x"
    with SS.local_only(site.server), pytest.raises(PermanentError) as ei:
        _run(eng, VIDEO_LINK, og_tmp)
    assert str(ei.value) == eng.text("unknown_page") and site.calls == []


def test_ytdl_site_engine_live_loop_and_cap(site, og_tmp, monkeypatch):
    for v in ("a1", "a2", "a3"):
        site.video(v)
    site.users["live"] = [{"id": "l1", "title": "直播中", "live_status": "is_live"}, "a1"]
    eng = YtdlDemo()
    eng.target = "https://video.example.test/user/live"
    with SS.local_only(site.server):
        em, rec = _run(eng, USER_LINK, og_tmp, stop_on_existing=0)
    assert site.calls == ["a1"] and any(SY.LIVE_TEXT in m for m in rec.logs())
    # an id listed a third time: the listing goes round in circles
    site.users["loop"] = ["a2", "a2", "a2", "a3"]
    site.calls.clear()
    eng.target = "https://video.example.test/user/loop"
    with SS.local_only(site.server):
        em, rec = _run(eng, USER_LINK, og_tmp, stop_on_existing=0)
    assert site.calls == ["a2"] and em.incomplete
    assert any(SY.LOOP_TEXT.format(id="a2", n=3) in str(e.get("msg")) for e in rec.events)
    # without 「最多 N 条」 the listing stops at the cap: told, task incomplete
    monkeypatch.setattr(SY, "LIST_CAP", 2)
    site.users["big"] = ["a1", "a2", "a3"]
    site.calls.clear()
    eng.target = "https://video.example.test/user/big"
    with SS.local_only(site.server):
        em, rec = _run(eng, USER_LINK, og_tmp, stop_on_existing=0)
    assert "a3" not in site.calls and em.incomplete
    assert SY.LIST_CAP_TEXT in [e.get("msg") for e in rec.events]


def test_ytdl_site_engine_aes128_hls_goes_to_ffmpeg_on_127_0_0_1(site, og_tmp):
    """An AES-128 HLS format (the domand case): yt-dlp's HLS downloader hands it to FFmpeg, which fetches the playlist,
    the key and the segments itself - on 127.0.0.1 only, as the fixture says (local_only checks what FFmpeg got)."""
    m3u8 = SS.add_hls(site.server, "hls.example.test", encrypted=True)
    site.video("h_1", fmt={"format_id": "hls", "url": m3u8, "ext": "mp4", "protocol": "m3u8_native",
                           "vcodec": "avc1", "acodec": "mp4a"})

    class Hls(YtdlDemo):
        needs_ffmpeg = True
    eng = Hls()
    eng.target = "https://video.example.test/watch/h_1"
    em, rec = make_em()
    spec = replace(spec_of(VIDEO_LINK, og_tmp, "youtube"), ffmpeg=SS.ffmpeg_exe())
    with SS.local_only(site.server) as guard:
        eng.run(spec, em)
    media = og_tmp / "youtube" / "投稿者A" / "20260101_h-1_标题.mp4"
    assert media.stat().st_size > 1000 and [e["status"] for e in rec.files()] == ["ok"]
    assert m3u8 in guard.handed and site.server.count("hls.example.test", "/hls/key.bin") >= 1


# ====================================================================== the site server
def test_site_server_fixtures_counts_and_tokens(og_tmp):
    root = og_tmp / "fx"
    (root / "api.example.test" / "v1").mkdir(parents=True)
    (root / "api.example.test" / "v1" / "info.json").write_text('{"cdn": "@@cdn.example.test@@/a.jpg"}', "utf-8")
    (root / "routes.json").write_text(json.dumps([
        {"host": "api.example.test", "path": "/search", "query": {"q": "cat"}, "json": {"hits": 1}},
        {"host": "api.example.test", "path": "/search", "json": {"hits": 0}},
        {"host": "api.example.test", "path": "/post", "method": "POST", "status": 201, "body": "made"},
    ]), "utf-8")
    with SS.SiteServer(root) as s, SS.local_only(s):
        api = s.origin("api.example.test")
        assert requests.get(api + "/search?q=cat&page=2").json() == {"hits": 1}      # a subset of the query
        assert requests.get(api + "/search?q=dog").json() == {"hits": 0}
        assert requests.post(api + "/post", data=b"x").status_code == 201
        info = requests.get(api + "/v1/info.json").json()
        assert info["cdn"] == s.origin("cdn.example.test") + "/a.jpg"
        s.add("cdn.example.test", "/a.jpg", b"0123456789")
        s.add("cdn.example.test", "/a.jpg", b"busy", status=429, times=1)            # (a later one wins, once)
        assert requests.get(info["cdn"]).status_code == 429
        r = requests.get(info["cdn"], headers={"Range": "bytes=2-5"})
        assert (r.status_code, r.content) == (206, b"2345")
        assert requests.get(api + "/nothing").status_code == 404
        assert s.count("api.example.test", "/search") == 2 and s.count(method="POST") == 1
        assert [(m.host, m.path) for m in s.misses] == [("api.example.test", "/nothing")]
        assert s.public(api + "/x?y=1") == "https://api.example.test/x?y=1" == s.public(s.local(
            "https://api.example.test/x?y=1"))


def test_rewrite_transport_takes_real_kernel_requests_to_127_0_0_1(og_tmp, monkeypatch, server):
    import yt_dlp
    from gallery_dl.extractor.common import Message

    server.add("api.example.test", "/page", '{"ok": 1}', query={"x": "1"}, content_type="application/json")
    server.add("api.example.test", "/moved", b"", status=302,
               headers={"Location": "https://api.example.test/final", "Set-Cookie": "k=v; Path=/"})
    server.add("api.example.test", "/final", "final")
    seen: dict = {}

    def items(ex):
        r = ex.request("https://api.example.test/page", params={"x": "1"})
        seen["page"], seen["url"] = r.json(), r.url
        r = ex.request("https://api.example.test/moved")
        seen["final"], seen["final_url"] = r.text, r.url
        seen["cookie"] = ex.cookies.get("k", domain="api.example.test")
        return iter([(Message.Directory, "", {"id": "1", "user": "a"})])
    install_gdl(monkeypatch, "https://example.test", items)
    SS.rewrite_transport(monkeypatch, server, ["api.example.test", "*.cdn.test"])
    em, _ = make_em()
    with SS.local_only(server) as guard:
        GDL.run_gallery_dl(spec_of("https://example.test/user/a", og_tmp, "x"), em)
        with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
            body = ydl.urlopen("https://api.example.test/page?x=1").read()
    assert seen == {"page": {"ok": 1}, "url": "https://api.example.test/page?x=1", "final": "final",
                    "final_url": "https://api.example.test/final", "cookie": "v"}
    assert body == b'{"ok": 1}' and server.count("api.example.test", "/page") == 2 and guard.count == 0
    assert SS._host_matcher(["*.cdn.test"])("a.b.cdn.test") and not SS._host_matcher(["*.cdn.test"])("xcdn.test")


def test_local_only_refuses_everything_off_this_machine(server):
    import socket

    server.add("pl.example.test", "/bad.m3u8", "#EXTM3U\n#EXTINF:1,\nhttps://cdn.example.com/seg0.ts\n")
    with pytest.raises(AssertionError) as ei:
        with SS.local_only(server) as guard:
            with pytest.raises(socket.gaierror):
                socket.getaddrinfo("example.invalid", 443)
            s = socket.socket()
            try:
                with pytest.raises(ConnectionRefusedError):
                    s.connect(("10.255.255.1", 9))
            finally:
                s.close()
            with pytest.raises(PermissionError):
                subprocess.Popen([sys.executable, "-c", "pass", "-i", "https://example.com/a.m3u8"])
            # a header that names a site is no link FFmpeg opens; 127.0.0.1 is fine
            subprocess.run([sys.executable, "-c", "pass", "-headers", "Referer: https://example.com/\r\n",
                            "http://127.0.0.1:9/x"], check=True)
            assert requests.get(server.url("pl.example.test", "/bad.m3u8")).status_code == 500
    assert len(guard.attempts) == 3 and guard.handed[-1] == "http://127.0.0.1:9/x"
    assert "off 127.0.0.1" in str(ei.value) and server.problems


def test_media_helpers_make_real_streams(server, og_tmp):
    mp4 = SS.mp4_bytes()
    assert mp4[4:8] == b"ftyp" and len(mp4) > 1000
    files = SS.hls_files(encrypted=True)
    text = files["index.m3u8"].decode("utf-8")
    assert "#EXT-X-KEY:METHOD=AES-128" in text and 'URI="key.bin"' in text and files["key.bin"] == SS.AES_KEY
    assert "://" not in text and any(n.endswith(".ts") for n in files)
    url = SS.add_hls(server, "plain.example.test")
    out = og_tmp / "plain.ts"
    with SS.local_only(server) as guard:
        p = subprocess.run([SS.ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-i", url, "-c", "copy", str(out)],
                           capture_output=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert p.returncode == 0 and out.stat().st_size > 1000 and guard.handed == [url]
