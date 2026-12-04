"""v0.17 「其他网站」: links met inside a download are never followed to a built-in platform (offline).

``run_gallery_dl(child_guard=sites.child_reason)`` asks before every queued link (with and without
``kwdict['_extractor']``), every ``ytdl:`` link and every file link; SitesEngine whitelists ``directlink`` for the
site's category; yt-dlp runs with ``allowed_extractors``.  Without a guard (every built-in platform) nothing changes.
"""
from __future__ import annotations

import pytest

from cozone.core import sites
from cozone.core.errors import PermanentError
from cozone.engines import gdl_runner as GDL
from cozone.engines import sites_engine as SE
from cozone.engines import base
from tests.test_gdl_media import LocalCDN, make_em
from tests.test_sites_engine import SITE, file_kw, install_ie, install_site, post, run, sites_spec

IG_POST = "https://www.instagram.com/p/AbCdEfGhIjK/"
YT = "https://www.youtube.com/watch?v=xxxxxxxxxxx"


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


@pytest.fixture
def instagram_made(monkeypatch):
    """Every Instagram extractor gallery-dl makes is listed; none may reach the network (no items, no API)."""
    from gallery_dl.extractor import instagram

    made: list = []
    real = instagram.InstagramExtractor.__init__

    def init(self, match):
        made.append(match.group(0))
        real(self, match)

    monkeypatch.setattr(instagram.InstagramExtractor, "__init__", init)
    monkeypatch.setattr(instagram.InstagramExtractor, "_init", lambda self: None)
    monkeypatch.setattr(instagram.InstagramExtractor, "items", lambda self: iter(()))
    return made


def _ig_post_class():
    from gallery_dl.extractor import instagram

    return instagram.InstagramPostExtractor


def test_queued_instagram_links_are_skipped_with_and_without_the_extractor(cdn, og_tmp, monkeypatch, instagram_made):
    install_site(monkeypatch, [
        ("dir", post(1)), ("url", cdn.url("media", "a.jpg"), file_kw(1, "a")),
        ("queue", IG_POST, {"_extractor": _ig_post_class()}),
        ("queue", "https://www.instagram.com/p/ZyXwVuTsRqP/", {}),
        ("queue", "https://www.facebook.com/someone/videos/1/", {}),
    ])
    em, rec = run(sites_spec(SITE + "/post/1", og_tmp))
    assert em.ok == 1 and instagram_made == [], "the Instagram extractor was never made"
    text = rec.text()
    assert "已跳过指向其他平台的链接（内置平台「Instagram」的链接）：www.instagram.com" in text
    assert text.count("已跳过指向其他平台的链接") == 3
    assert "已跳过指向其他平台的链接（Meta 旗下网站（Facebook / Instagram）的链接）：www.facebook.com" in text


def test_a_ytdl_link_to_youtube_is_skipped(cdn, og_tmp, monkeypatch):
    install_site(monkeypatch, [("dir", post(1)), ("url", cdn.url("media", "a.jpg"), file_kw(1, "a")),
                               ("url", "ytdl:" + YT, dict(file_kw(1, "v", ext="mp4"), num=2))])
    seen: list = []
    from gallery_dl.downloader import ytdl as gdl_ytdl

    monkeypatch.setattr(gdl_ytdl.YoutubeDLDownloader, "download", lambda self, u, p: seen.append(u) or False)
    em, rec = run(sites_spec(SITE + "/post/1", og_tmp))
    assert em.ok == 1 and em.fail == 0 and seen == []
    assert "已跳过指向其他平台的链接（内置平台「YouTube」的链接）：www.youtube.com" in rec.text()


def test_a_file_link_on_metas_cdn_is_skipped(cdn, og_tmp, monkeypatch):
    install_site(monkeypatch, [("dir", post(1)), ("url", cdn.url("media", "a.jpg"), file_kw(1, "a")),
                               ("url", "https://scontent.cdninstagram.com/v/t51/1.jpg",
                                dict(file_kw(1, "b"), num=2))])
    em, rec = run(sites_spec(SITE + "/post/1", og_tmp))
    assert em.ok == 1 and em.fail == 0
    told = "已跳过指向其他平台的链接（Meta 旗下网站（Facebook / Instagram）的链接）：scontent.cdninstagram.com"
    assert told in rec.text()


def test_a_yt_dlp_entry_that_points_at_youtube_fails_the_task_with_the_reason(og_tmp, monkeypatch):
    install_ie(monkeypatch, r"https?://embedder\.example/v/(?P<id>\w+)", lambda ie, url: ie.url_result(YT, "Youtube"))
    url = "https://embedder.example/v/abc"
    assert sites.match(url).kernel == "yt-dlp"
    with pytest.raises(PermanentError) as err:
        run(sites_spec(url, og_tmp))
    assert str(err.value) == "已跳过指向其他平台的链接（内置平台「YouTube」的链接）：www.youtube.com"
    assert not list(og_tmp.rglob("*.mp4"))


def test_a_yt_dlp_playlist_entry_of_a_built_in_platform_is_filtered(og_tmp, monkeypatch, cdn):
    """The second wall: an entry yt-dlp extracted although it is a built-in platform's (``match_filter``)."""
    def result(ie, url):
        return {"id": "e1", "title": "t", "extractor_key": "Youtube", "extractor": "youtube",
                "webpage_url": YT, "formats": [{"url": cdn.url("media", "v.mp4"), "ext": "mp4", "format_id": "0"}]}

    install_ie(monkeypatch, r"https?://embedder\.example/v/(?P<id>\w+)", result)
    em, rec = make_em()
    with pytest.raises(PermanentError):
        SE.SitesEngine().run(sites_spec("https://embedder.example/v/abc", og_tmp), em)
    assert "已跳过指向其他平台的链接（内置平台「YouTube」的链接）：youtube.com" in rec.text()
    assert not cdn.stats.requests and not list(og_tmp.rglob("*.mp4"))


def test_the_sites_own_children_go_on_and_other_sites_give_direct_files_only(cdn, og_tmp, monkeypatch):
    msgs: list = [("dir", post(1)), ("url", cdn.url("media", "a.jpg"), file_kw(1, "a"))]
    cls = install_site(monkeypatch, msgs)
    msgs += [("queue", SITE + "/post/2", {"_extractor": "self"}),          # the same site: followed
             ("queue", "https://www.tumblr.com/someone/123456789", {}),   # another site: not a direct file
             ("queue", cdn.url("media", "b.jpg"), {})]                    # another site's direct file: followed
    from gallery_dl.extractor import tumblr

    tumblr_made: list = []
    monkeypatch.setattr(tumblr.TumblrExtractor, "_init", lambda self: tumblr_made.append(1))
    em, rec = run(sites_spec(SITE + "/post/1", og_tmp))
    assert SITE + "/post/2" in cls.made, "the same site's child job ran"
    assert tumblr_made == [], "another site's extractor never started"
    assert (og_tmp / "sites" / "fakesite.example" / "alice" / "1_a.jpg").exists()
    assert list(og_tmp.rglob("b.jpg")), "a direct file of another site is downloaded"


def test_without_a_guard_nothing_changes(cdn, og_tmp, monkeypatch, instagram_made):
    """A built-in platform's run (child_guard None): the queued link is followed as in v0.16 (here: an Instagram
    extractor that lists nothing), and no line about skipped links."""
    install_site(monkeypatch, [("dir", post(1)), ("url", cdn.url("media", "a.jpg"), file_kw(1, "a")),
                               ("queue", IG_POST, {"_extractor": _ig_post_class()}),
                               ("queue", "https://www.instagram.com/p/ZyXwVuTsRqP/", {})])
    em, rec = make_em()
    GDL.run_gallery_dl(sites_spec(SITE + "/post/1", og_tmp), em, SITE + "/post/1",
                       directory=["fake", "{author[name]}"])
    assert em.ok == 1 and len(instagram_made) == 2
    assert "已跳过" not in rec.text()
    # the guard's signature
    import inspect

    p = inspect.signature(GDL.run_gallery_dl).parameters["child_guard"]
    assert p.default is None and p.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD


def test_a_guard_that_fails_refuses(cdn, og_tmp, monkeypatch):
    install_site(monkeypatch, [("dir", post(1)), ("url", cdn.url("media", "a.jpg"), file_kw(1, "a"))])
    em, rec = make_em()

    def broken(url):
        raise RuntimeError("guard broke")

    GDL.run_gallery_dl(sites_spec(SITE + "/post/1", og_tmp), em, SITE + "/post/1", directory=["fake", "x"],
                       child_guard=broken)
    assert em.ok == 0 and "已跳过指向其他平台的链接（RuntimeError: guard broke）：127.0.0.1" in rec.text()
