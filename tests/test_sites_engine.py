"""v0.17 「其他网站」: engines/sites_engine.SitesEngine, offline.

A fake gallery-dl extractor (``install_site``, the way tests/test_gdl_media.py fakes one), a fake yt-dlp
InfoExtractor (``install_ie``: in yt-dlp's extractor list for the matcher and for ``YoutubeDL``) and the local CDN
of tests/test_gdl_media.py on 127.0.0.1.  The real matcher (core/sites.py) judges every link.
"""
from __future__ import annotations

import re
import sys

import pytest

from cozone.core import sites
from cozone.core.errors import PermanentError, RateLimitedError, TransientError
from cozone.engines import base
from cozone.engines import sites_engine as SE
from tests.test_gdl_media import LocalCDN, make_em, spec_for

SITE = "https://fakesite.example"


@pytest.fixture
def cdn():
    c = LocalCDN({"a.jpg": b"J" * 5000, "b.jpg": b"K" * 3000, "v.mp4": b"V" * 70000})
    yield c
    c.close()


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(base, "DRY_RUN", False)
    sites._reset_for_tests()
    yield
    sites._reset_for_tests()


# ---------------------------------------------------------------- fakes (also used by test_sites_children.py)
def install_site(monkeypatch, messages: list, prefix: str = SITE, category: str = "fakesite",
                 subcategory: str = "post", raise_exc=None):
    """``extractor.find(url)`` -> a fake extractor of ``category`` for links starting with ``prefix``; it yields
    ``messages`` = [("dir", kwdict) | ("url", url, kwdict) | ("queue", url, kwdict)] (then raises ``raise_exc``).
    Returns the class; ``made`` lists every instance's link."""
    from gallery_dl import extractor
    from gallery_dl.extractor import common as gcommon
    from gallery_dl.extractor.common import Message

    class FakeSite(gcommon.Extractor):
        directory_fmt = ("{category}",)
        filename_fmt = "{filename}.{extension}"
        archive_fmt = "{filename}"
        pattern = re.escape(prefix) + ".*"
        made: list = []

        def __init__(self, match):
            super().__init__(match)
            FakeSite.made.append(match.group(0))

        def items(self):
            for m in messages:
                if m[0] == "dir":
                    yield Message.Directory, "", dict(m[1])
                elif m[0] == "url":
                    yield Message.Url, m[1], dict(m[2])
                else:
                    kw = dict(m[2])
                    if kw.get("_extractor") == "self":
                        kw["_extractor"] = FakeSite
                    yield Message.Queue, m[1], kw
            if raise_exc is not None:
                raise raise_exc

    FakeSite.category, FakeSite.subcategory, FakeSite.root = category, subcategory, prefix
    real = extractor.find

    def find(url):
        if url.startswith(prefix):
            return FakeSite(re.match(FakeSite.pattern, url))
        return real(url)

    monkeypatch.setattr(extractor, "find", find)
    return FakeSite


def install_ie(monkeypatch, pattern: str, result, name: str = "FakeVideo", working: bool = True):
    """A yt-dlp InfoExtractor for ``pattern`` whose extraction returns ``result(ie, url)``, listed first in yt-dlp's
    extractors (the matcher's and every ``YoutubeDL``'s)."""
    import yt_dlp.extractor as YE
    from yt_dlp.extractor.common import InfoExtractor

    real = YE.gen_extractor_classes
    ie = type(name + "IE", (InfoExtractor,), {
        "_VALID_URL": pattern, "IE_NAME": name.lower(), "_WORKING": working,
        "_real_extract": lambda self, url: result(self, url)})
    every = [ie] + list(real())
    monkeypatch.setattr(YE, "gen_extractor_classes", lambda: every)
    ydl_mod = sys.modules["yt_dlp.YoutubeDL"]
    monkeypatch.setattr(ydl_mod, "gen_extractor_classes", lambda: every)
    real_get = ydl_mod.get_info_extractor
    monkeypatch.setattr(ydl_mod, "get_info_extractor", lambda key: ie if key == name else real_get(key))
    sites._reset_for_tests()
    return ie


def post(n: int = 1, author: str = "alice") -> dict:
    return {"id": n, "post_id": n, "author": {"name": author}, "date": None}


def file_kw(n: int, name: str, ext: str = "jpg", author: str = "alice") -> dict:
    return dict(post(n, author), filename=f"{n}_{name}", extension=ext, num=1)


def sites_spec(url: str, out, **opts):
    return spec_for("sites", url, out, captions=False, **opts)


def run(spec):
    em, rec = make_em()
    SE.SitesEngine().run(spec, em)
    return em, rec


# ---------------------------------------------------------------- gallery-dl
def test_a_gallery_dl_site_lands_in_sites_site_author(cdn, og_tmp, monkeypatch):
    install_site(monkeypatch, [("dir", post(1)), ("url", cdn.url("media", "a.jpg"), file_kw(1, "a")),
                               ("url", cdn.url("media", "b.jpg"), dict(file_kw(1, "b"), num=2))])
    spec = sites_spec(SITE + "/post/1", og_tmp)
    spec.cookies = {"file": str(og_tmp / "cookies.txt")}
    em, rec = run(spec)
    folder = og_tmp / "sites" / "fakesite.example" / "alice"
    assert em.ok == 2 and em.fail == 0
    assert (folder / "1_a.jpg").read_bytes() == cdn.files["a.jpg"] and (folder / "1_b.jpg").exists()
    assert spec.cookies == {}, "never cookies"
    assert all("Cookie" not in h or "og_" not in h.get("Cookie", "") for _p, h in cdn.stats.requests)
    assert "其他网站：fakesite.example（gallery-dl）" in rec.text()


def test_without_an_author_the_folder_is_qita(cdn, og_tmp, monkeypatch):
    install_site(monkeypatch, [("dir", {"id": 7}), ("url", cdn.url("media", "a.jpg"),
                                                     {"id": 7, "filename": "x", "extension": "jpg"})])
    em, _rec = run(sites_spec(SITE + "/post/7", og_tmp))
    assert em.ok == 1 and (og_tmp / "sites" / "fakesite.example" / "其他" / "x.jpg").exists()


def test_a_direct_file_link_is_gallery_dls_directlink_and_the_native_download(cdn, og_tmp):
    url = cdn.url("media", "a.jpg")
    m = sites.match(url)
    assert (m.verdict, m.kernel, m.site) == ("ok", "gallery-dl", "127.0.0.1")
    em, _rec = run(sites_spec(url, og_tmp))
    path = og_tmp / "sites" / "127.0.0.1" / "其他" / "a.jpg"
    assert em.ok == 1 and path.read_bytes() == cdn.files["a.jpg"]
    assert [p for p in (og_tmp / "sites").rglob("*") if p.is_file()] == [path], "no host / path sub-folders"


def test_a_dry_run_writes_nothing(cdn, og_tmp, monkeypatch):
    install_site(monkeypatch, [("dir", post(1)), ("url", cdn.url("media", "a.jpg"), file_kw(1, "a"))])
    em, rec = run(sites_spec(SITE + "/post/1", og_tmp, dry_run=True))
    assert em.ok == 1 and rec.files("ok")[0].get("dry_run") is True
    assert not (og_tmp / "sites").exists() and not cdn.stats.requests


def test_a_site_that_wants_a_login_ends_permanent(og_tmp, monkeypatch):
    from gallery_dl import exception

    install_site(monkeypatch, [], raise_exc=exception.AuthenticationError("login required"))
    with pytest.raises(PermanentError) as err:
        run(sites_spec(SITE + "/post/1", og_tmp))
    assert str(err.value) == SE.LOGIN_TEXT == "这个网站需要登录才能下载；其他网站目前只下载不用登录的公开内容"


def test_a_rate_limit_is_a_rate_limited_error(og_tmp, monkeypatch):
    from gallery_dl import exception

    install_site(monkeypatch, [], raise_exc=exception.HttpError("429 Too Many Requests"))
    with pytest.raises(RateLimitedError):
        run(sites_spec(SITE + "/post/1", og_tmp))


def test_nothing_found_says_so(og_tmp, monkeypatch):
    install_site(monkeypatch, [("dir", post(1))])
    with pytest.raises(PermanentError) as err:
        run(sites_spec(SITE + "/post/1", og_tmp))
    assert str(err.value) == SE.NOTHING_TEXT == "没有找到可下载的内容"


def test_a_download_error_is_transient(og_tmp, cdn, monkeypatch):
    install_site(monkeypatch, [("dir", post(1)), ("url", cdn.url("gone", "a.jpg"), file_kw(1, "a"))])
    em, rec = make_em()
    with pytest.raises(TransientError):
        SE.SitesEngine().run(sites_spec(SITE + "/post/1", og_tmp), em)
    assert em.fail == 1 and em.ok == 0


# ---------------------------------------------------------------- refusals before any request
@pytest.mark.parametrize("verdict,reason", [
    ("broken", sites.BROKEN_TEXT), ("login", "x.example 需要登录才能下载；其他网站目前只下载不用登录的公开内容"),
    ("unsupported", "不支持的网站：x.example（如果这是分享短链接，请在浏览器打开后复制完整链接）"),
    ("owned", "这是 YouTube 的链接（镜像或其他域名），请改用 youtube.com 的链接"),
])
def test_a_refused_link_ends_before_any_request(og_tmp, monkeypatch, verdict, reason):
    monkeypatch.setattr(sites, "match", lambda u: sites.SiteMatch(u, verdict, site="x.example", reason=reason))
    monkeypatch.setattr(SE, "_gdl_category", lambda u: pytest.fail("no kernel for a refused link"))
    with pytest.raises(PermanentError) as err:
        run(sites_spec("https://x.example/1", og_tmp))
    assert str(err.value) == reason
    assert sites.BROKEN_TEXT == "yt-dlp 标记该站点的提取器暂时失效，等内核更新后再试"


def test_a_matcher_that_cannot_judge_refuses(og_tmp, monkeypatch):
    from cozone.engines import gdl_compat

    monkeypatch.setitem(gdl_compat.SITES_NAMES, "yt_dlp.extractor", ("gen_extractor_classes", "no_such_name"))
    with pytest.raises(PermanentError) as err:
        run(sites_spec("https://www.deviantart.com/someone/art/1", og_tmp))     # (v0.18: Tumblr is built in now)
    assert str(err.value).startswith("其他网站的判定与当前 gallery-dl / yt-dlp 版本不兼容（缺少 ")


def test_a_real_broken_extractor_is_refused_by_the_matcher(og_tmp):
    with pytest.raises(PermanentError) as err:
        run(sites_spec("https://www.cbssports.com/nfl/video/some-video-id/", og_tmp))
    assert str(err.value) == sites.BROKEN_TEXT


# ---------------------------------------------------------------- yt-dlp
def _video(cdn, uploader="bob"):
    def result(ie, url):
        vid = ie._match_valid_url(url).group("id")
        return {"id": vid, "title": "Hello world", "uploader": uploader, "timestamp": 1700000000,
                "formats": [{"url": cdn.url("media", "v.mp4"), "ext": "mp4", "format_id": "0", "vcodec": "h264",
                             "acodec": "aac"}]}
    return result


def test_a_yt_dlp_site_lands_in_sites_site_uploader(cdn, og_tmp, monkeypatch):
    install_ie(monkeypatch, r"https?://tube\.example/v/(?P<id>\w+)", _video(cdn))
    url = "https://tube.example/v/abc"
    assert (sites.match(url).verdict, sites.match(url).kernel) == ("ok", "yt-dlp")
    em, rec = run(sites_spec(url, og_tmp))
    files = [p for p in (og_tmp / "sites").rglob("*.mp4")]
    assert em.ok == 1 and len(files) == 1
    assert files[0].parent == og_tmp / "sites" / "tube.example" / "bob"
    assert re.fullmatch(r"\d{8}_abc_Hello world\.mp4", files[0].name) and files[0].read_bytes() == cdn.files["v.mp4"]


def test_gallery_dl_with_nothing_falls_back_to_yt_dlp_into_the_same_site_folder(cdn, og_tmp, monkeypatch):
    install_ie(monkeypatch, r"https?://fakesite\.example/post/(?P<id>\w+)", _video(cdn, uploader="carol"))
    install_site(monkeypatch, [])                      # (gallery-dl knows the site but lists nothing)
    url = SITE + "/post/9"
    assert sites.match(url).kernel == "gallery-dl"
    em, rec = run(sites_spec(url, og_tmp))
    files = list((og_tmp / "sites" / "fakesite.example").rglob("*.mp4"))
    assert em.ok == 1 and [f.parent.name for f in files] == ["carol"]
    assert "gallery-dl 没有找到文件，改用 yt-dlp 再试一次" in rec.text()


def test_no_fallback_to_a_yt_dlp_extractor_that_does_not_work(og_tmp, monkeypatch, cdn):
    install_ie(monkeypatch, r"https?://fakesite\.example/post/(?P<id>\w+)", _video(cdn), working=False)
    install_site(monkeypatch, [])
    with pytest.raises(PermanentError) as err:
        run(sites_spec(SITE + "/post/9", og_tmp))
    assert str(err.value) == SE.NOTHING_TEXT and not cdn.stats.requests


def test_a_yt_dlp_error_without_a_file(og_tmp, monkeypatch):
    from yt_dlp.utils import ExtractorError

    def boom(ie, url):
        raise ExtractorError("HTTP Error 404: Not Found", expected=True)

    install_ie(monkeypatch, r"https?://tube\.example/v/(?P<id>\w+)", boom)
    with pytest.raises(PermanentError) as err:
        run(sites_spec("https://tube.example/v/abc", og_tmp))
    assert str(err.value).startswith("内容不存在或已删除。")

    def busy(ie, url):
        raise ExtractorError("HTTP Error 429: Too Many Requests", expected=True)

    install_ie(monkeypatch, r"https?://tube2\.example/v/(?P<id>\w+)", busy, name="FakeBusy")
    with pytest.raises(RateLimitedError):
        run(sites_spec("https://tube2.example/v/abc", og_tmp))

    def odd(ie, url):
        raise ExtractorError("Unable to extract the player", expected=True)

    install_ie(monkeypatch, r"https?://tube3\.example/v/(?P<id>\w+)", odd, name="FakeOdd")
    with pytest.raises(TransientError):
        run(sites_spec("https://tube3.example/v/abc", og_tmp))
