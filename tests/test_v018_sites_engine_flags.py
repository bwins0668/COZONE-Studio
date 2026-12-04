"""Sites rejection decisions, source dependency audit and runtime runner flags, without website requests."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from cozone.core import sites
from cozone.core.events import Emitter
from cozone.core.errors import PermanentError
from cozone.core.models import TaskSpec
from cozone.engines import sites_engine as SE


def test_gallery_runner_gets_its_runaway_guard(monkeypatch, og_tmp):
    from cozone.engines import gdl_runner

    calls = []
    monkeypatch.setattr(gdl_runner, "run_gallery_dl", lambda *a, **k: calls.append(k) or 0)
    monkeypatch.setattr(SE, "_gdl_category", lambda url: "example")
    spec = TaskSpec("https://example.test/a", "sites", "single", str(og_tmp))
    SE.SitesEngine()._gallery_dl(spec, Emitter(), "example")
    assert calls[0]["guard"] is True and calls[0]["child_guard"] is sites.child_reason


def test_ytdl_gets_both_guards_and_missing_fingerprint_is_permanent(monkeypatch, og_tmp):
    from cozone.engines import ytdl_runner

    calls = []

    class FakeRunner:
        ok = skip = 0
        capped = login_problem = False
        errors = ["The extractor is attempting impersonation but required target is unavailable"]
        last_error = errors[0]

        def __init__(self, *a, **kw):
            calls.append(kw)
            self.ydl = SimpleNamespace(params={})

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def download(self, url):
            pass

    monkeypatch.setattr(ytdl_runner, "YtdlRunner", FakeRunner)
    monkeypatch.setattr(sites, "ytdl_allowed", lambda: ["default", "-generic"])
    with pytest.raises(PermanentError, match="浏览器指纹组件"):
        SE.SitesEngine()._ytdl(TaskSpec("https://example.test/a", "sites", "single", str(og_tmp)), Emitter(), "example")
    assert calls[0]["guard"] is True and calls[0]["refuse_live"] is True


@pytest.mark.parametrize("info", [{"is_live": True}, {"is_upcoming": True}, {"live_status": "is_live"},
                                  {"live_status": "is_upcoming"}])
def test_live_and_upcoming_entries_are_refused(info):
    assert sites.ytdl_match_filter(info) == sites.LIVE_TEXT
    assert sites.ytdl_match_filter({"live_status": "was_live"}) is None


@pytest.mark.parametrize("url", ["https://vimeo.com/123456789", "https://www.dailymotion.com/video/x7tgad0",
                                 "https://someone.bandcamp.com/album/some-album", "https://streamable.com/abc123"])
def test_optional_impersonation_or_stream_in_a_name_does_not_refuse_a_vod(url):
    m = sites.match(url)
    assert m.verdict == "ok", m
    assert m.extractor


@pytest.mark.parametrize("category,sub,want", [("seiga", "user", "login"), ("nijie", "illustration", "login"),
                                             ("example", "search", "unsupported"), ("example", "tag", "unsupported"),
                                             ("example", "user", "ok")])
def test_gdl_rejections_and_extractor_identity(category, sub, want):
    ex = SimpleNamespace(category=category, subcategory=sub)
    k = SimpleNamespace(gdl_find=lambda url: ex, ytdl_owned=[], ytdl_free=[])
    m = sites._judge(k, "https://g1-site.example/a", "https://g1-site.example/a")
    assert (m.verdict, m.extractor) == (want, f"gdl:{category}:{sub}")


@pytest.mark.parametrize("extractor,allowed", [("gdl:example:user", True), ("gdl:example:blog", True),
                                           ("gdl:example:posts", True), ("gdl:example:tag", False),
                                           ("gdl:example:post", False), ("ytdl:ExampleChannel", True),
                                           ("ytdl:ExamplePlaylist", True), ("ytdl:Example", False)])
def test_subscription_whitelist_only_reads_existing_verdicts(extractor, allowed):
    url = "https://v018-subscribe-test.example/alice"
    sites._CACHE[url] = sites.SiteMatch(url, "ok", extractor=extractor)
    try:
        assert (sites.subscribable(url) == "") is allowed
    finally:
        sites._CACHE.pop(url, None)


def test_the_login_and_impersonation_inventory_covers_the_bundled_sources():
    import gallery_dl
    import yt_dlp

    login, impersonation = set(), set()
    for f in (Path(gallery_dl.__file__).parent / "extractor").glob("*.py"):
        for cls in (n for n in ast.walk(ast.parse(f.read_text("utf-8"))) if isinstance(n, ast.ClassDef)):
            for fn in cls.body:
                if (isinstance(fn, ast.FunctionDef) and fn.name == "login"
                        and any(isinstance(n, ast.Raise) for n in fn.body)):
                    login.add(f.stem)
    for f in (Path(yt_dlp.__file__).parent / "extractor").glob("*.py"):
        if f.name in ("common.py", "generic.py", "lazy_extractors.py", "__init__.py", "_extractors.py"):
            continue
        for cls in (n for n in ast.walk(ast.parse(f.read_text("utf-8"))) if isinstance(n, ast.ClassDef)):
            for n in ast.walk(cls):
                if (isinstance(n, ast.keyword) and n.arg in ("impersonate", "require_impersonation")
                        and isinstance(n.value, ast.Constant) and n.value.value is True):
                    impersonation.add(cls.name)
                if isinstance(n, ast.Dict) and any(isinstance(k, ast.Constant) and k.value == "require_impersonation"
                                                 and isinstance(v, ast.Constant) and v.value is True
                                                 for k, v in zip(n.keys, n.values, strict=True)):
                    impersonation.add(cls.name)
    assert {"seiga", "nijie"} <= login <= sites.GDL_LOGIN
    assert impersonation <= sites.IMPERSONATE_IES


def test_site_identity_preserves_case_sensitive_paths_and_query_values():
    assert sites.url_key(" HTTPS://Example.COM/Case/?Token=AbC/#view ") == "https://example.com/Case?Token=AbC/"
    assert sites.url_key("https://example.com/Case") != sites.url_key("https://example.com/case")
    assert sites.url_key("https://example.com/a?token=A") != sites.url_key("https://example.com/a?token=a")
    assert sites.url_key("http://[bad") == "http://[bad"


@pytest.mark.parametrize("name,kind,text", [("NotFoundError", "permanent", SE.GONE_TEXT),
                                         ("ChallengeError", "rate_limited", SE.CHALLENGE_TEXT),
                                         ("AuthenticationError", "permanent", SE.LOGIN_TEXT),
                                         ("AuthorizationError", "permanent", SE.LOGIN_TEXT),
                                         ("AuthRequired", "permanent", SE.LOGIN_TEXT),
                                         ("HttpError429", "rate_limited", "请求过于频繁")])
def test_real_gallery_extractor_exception_classes_determine_the_sites_error(monkeypatch, og_tmp, name, kind, text):
    from gallery_dl import exception
    from cozone.core.errors import EngineError
    from tests.test_sites_engine import install_site

    sites._reset_for_tests()
    if name == "ChallengeError":
        response = SimpleNamespace(status_code=403, reason="Forbidden", url="https://g1-report.example/post/1")
        error = exception.ChallengeError("synthetic challenge", response)
    elif name == "HttpError429":
        response = SimpleNamespace(status_code=429, reason="Too Many Requests", url="https://g1-report.example/post/1")
        error = exception.HttpError(response=response)
    else:
        error = getattr(exception, name)("synthetic")
    install_site(monkeypatch, [], prefix="https://g1-report.example", raise_exc=error)
    spec = TaskSpec("https://g1-report.example/post/1", "sites", "single", str(og_tmp))
    try:
        with pytest.raises(EngineError) as caught:
            SE.SitesEngine().run(spec, Emitter())
        assert caught.value.kind.value == kind
        assert text in str(caught.value) if name == "HttpError429" else str(caught.value) == text
    finally:
        sites._reset_for_tests()
