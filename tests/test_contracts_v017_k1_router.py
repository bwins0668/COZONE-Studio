"""v0.17 contract step, the router (C4): offline.

* ``extract_urls``: links pasted without a gap are split; a link ends at full-width punctuation that is never part of
  one, at a zero-width character and at an emoji; more punctuation is dropped at its end; a bare ``host.com/path``
  line ends like the same link with https://.  A clean single link is what it was, and every link returned is found
  again, alone and unchanged, when it is read as text itself.
* ``safe_classify``: an UNKNOWN route where ``classify`` raises; ``classify`` keeps raising.
* ``LinkRule`` / ``_by_rules``: Bluesky's link table, and the mechanism with a made-up platform.

The older pins (tests/test_v014_pins.py, tests/test_v016_pins.py) keep comparing ``extract_urls`` and every route with
the old releases; what they accept as declared is ``link_ends_declared`` / ``is_v017_host``
(tests/test_contracts_v017_platforms.py).
"""
from __future__ import annotations

import re

import pytest

from cozone.core import platforms as P
from cozone.core import router
from cozone.core import task_state as TS
from cozone.core import worker
from cozone.core.models import LinkKind, Platform
from cozone.core.router import Route, classify, extract_urls, safe_classify

IG1 = "https://www.instagram.com/nasa/"
IG2 = "https://www.instagram.com/esa/"
XS = "https://x.com/someone/status/1700000000000000001"
YT = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
H = "0123456789abcdef0123456789abcdef01234567"
MAGNET = "magnet:?xt=urn:btih:" + H
ZW = "\u200b"
bluesky = pytest.mark.skipif(not P.BLUESKY_BUILTIN, reason="Bluesky is switched off (OG_V017_NO_BLUESKY=1)")


# ====================================================================== (a) extract_urls
@pytest.mark.parametrize("text,want", [
    # ---- links pasted without a gap
    (IG1 + IG2, [IG1, IG2]),
    (IG1 + IG2 + XS, [IG1, IG2, XS]),
    (XS + "HTTPS://X.COM/B", [XS, "HTTPS://X.COM/B"]),
    (f"{IG1},{IG2}", [IG1, IG2]),
    (f"{IG1};{IG2};", [IG1, IG2]),
    (f"{XS}|{IG1}", [XS, IG1]),
    (f"{XS}{MAGNET}", [XS, MAGNET]),
    (f"{MAGNET}{XS}", [MAGNET, XS]),
    ("abc" + MAGNET, [MAGNET]),
    ("看这个" + IG1 + "还有" + IG2, [IG1, IG2]),              # v0.18: sharing words after an ASCII platform link end it
    # ---- what stays one link
    ("https://example.com/go?url=https://x.com/nasa", ["https://example.com/go?url=https://x.com/nasa"]),
    ("https://example.com/s?q=http://a.example/b", ["https://example.com/s?q=http://a.example/b"]),
    ("https://www.xiaohongshu.com/login?redirectPath=https://www.xiaohongshu.com/explore/1",
     ["https://www.xiaohongshu.com/login?redirectPath=https://www.xiaohongshu.com/explore/1"]),
    (MAGNET + "&dn=x&tr=http://tracker.example/announce&ws=https://seed.example/f",
     [MAGNET + "&dn=x&tr=http://tracker.example/announce&ws=https://seed.example/f"]),
    ("ytdl:https://example.com/v/1", ["https://example.com/v/1"]),
    ("https://web.archive.org/web/2024/https://example.com/x", ["https://web.archive.org/web/2024/https://example.com/x"]),
    # ---- where a link ends
    (f"{IG1}；{IG2}", [IG1, IG2]),
    (f"B站：{XS}：第二个", [XS]),
    (f"{XS}…", [XS]),
    (f"「{IG1}」『{IG2}』《{XS}》", [IG1, IG2, XS]),
    (f"“{IG1}”和‘{IG2}’", [IG1, IG2]),
    (f"〈{IG1}〉｜{IG2}", [IG1, IG2]),
    (f"{XS}{ZW}{IG1}", [XS, IG1]),
    (f"{XS}\u200d\u2060\ufeff 下一个", [XS]),
    (f"标题 😆 {XS}😆复制本条信息", [XS]),
    (f"{XS}❤{IG1}⭐", [XS, IG1]),
    ("https://x.com/中文路径/abc", ["https://x.com/中文路径/abc"]),
    # ---- punctuation after a link
    (f"{XS}.", [XS]), (f"{XS},", [XS]), (f"{XS};", [XS]), (f"({XS})", [XS]),
    (f"{XS}!", [XS]), (f"{XS}?", [XS]), (f"{XS}|", [XS]), (f"{XS}!?|.,;", [XS]),
    (f"[{XS}]", [XS]), (f"{{{XS}}}", [XS]), (f"{XS}]", [XS]), (f"{XS}]]", [XS]),
    ("https://example.com/a[1]", ["https://example.com/a[1]"]),          # (a closing one with its opening one stays)
    ("https://example.com/a{b}", ["https://example.com/a{b}"]),
    ("https://example.com/a[1]]", ["https://example.com/a[1]"]),
    ("https://en.wikipedia.org/wiki/Foo_(bar)", ["https://en.wikipedia.org/wiki/Foo_(bar"]),     # (as before v0.17)
    (f"{XS}|备注", [XS]),                                       # v0.18: the note is not part of the link
    ("https://example.com/?a=1!&b=2", ["https://example.com/?a=1!&b=2"]),
    ("https://)", []), ("see https://. and http://?!", []),              # (only the scheme is left: no link)
    # ---- bare lines
    ("instagram.com/nasa", ["https://instagram.com/nasa"]),
    ("instagram.com/nasa!\nwww.tiktok.com/@nasa）\nm.weibo.cn/detail/123】", [
        "https://instagram.com/nasa", "https://www.tiktok.com/@nasa", "https://m.weibo.cn/detail/123"]),
    ("x.com/nasa]", ["https://x.com/nasa"]), ("x.com/nasa；说明", ["https://x.com/nasa"]),
    ("x.com/nasa，看看", ["https://x.com/nasa"]), ("x.com/nasa（官方）", ["https://x.com/nasa"]),
    (f"x.com/nasa,{MAGNET}", ["https://x.com/nasa", MAGNET]),           # v0.18: retain source order
    (f"x.com/nasa {MAGNET}", ["https://x.com/nasa", MAGNET]),           # v0.18: a bare link may share a line
    ("youtu.be/dQw4w9WgXcQ…", ["https://youtu.be/dQw4w9WgXcQ"]), ("youtu.be/…", []),
    ("see youtu.be/dQw4w9WgXcQ；music.youtube.com/watch?v=dQw4w9WgXcQ!",
     ["https://youtu.be/dQw4w9WgXcQ", "https://music.youtube.com/watch?v=dQw4w9WgXcQ"]),
    # ---- magnet links keep their own rule
    (f"{MAGNET}&dn=【字幕组】某动画：第01话（1080p）「完」", [f"{MAGNET}&dn=【字幕组】某动画：第01话（1080p）「完」"]),
    (f"（{MAGNET}）。", [MAGNET]),
    ("（magnet:?dn=no-hash&tr=http://t.example/announce）还有" + XS, [XS]),
    # ---- order and repeats
    (f"{XS}\n{IG1}!\n{XS}.\n{IG1}", [XS, IG1]),
    ("", []), (None, []), ("no links here, just text. example.com", []),
])
def test_extract_urls_where_links_end(text, want):
    assert extract_urls(text) == want


CLEAN = [
    IG1, IG2, XS, YT, MAGNET, "https://www.instagram.com/p/C_xY-12AbCd/?img_index=2",
    "https://x.com/NASA/media", "https://www.threads.com/@zuck/post/Ddt7cL5EfUG", "https://weibo.com/u/1234567890",
    "https://m.weibo.cn/detail/4567890123456789", "https://space.bilibili.com/2/lists/123?type=season",
    "https://www.bilibili.com/video/BV1xx411c7mD?p=2&t=10.5", "https://b23.tv/BV1wP4y1P72h",
    "https://v.douyin.com/iRNBho6u/", "https://www.douyin.com/user/MS4wLjABAAAA-abc_DEF?showTab=post",
    "https://www.tiktok.com/@nasa/video/7702504724049743117?is_from_webapp=1&sender_device=pc",
    "https://vm.tiktok.com/ZMabcdef/", "http://xhslink.com/o/8wvDcEylIRP",
    "https://www.xiaohongshu.com/explore/5f3c1a2b0000000001001234?xsec_token=AB_cd-ef%3D&xsec_source=pc_user",
    "https://youtu.be/dQw4w9WgXcQ?si=abcdEFGH1234", "https://www.youtube.com/@LinusTechTips/videos",
    "https://www.youtube.com/playlist?list=PLBB231211A4F62143", "https://music.youtube.com/browse/MPREb_9nqEki4ZDpp",
    "https://p26-sign.douyinpic.com/tos-cn-i-0813/db6c~tplv-dy-aweme-images:q75.webp?lk3s=138a59ce&x-expires=1&s=A_B",
    "https://f.video.weibocdn.com/o0/x.mp4?label=mp4_hd&template=540x720.24.0&tp=8x8A3El%3AYTkl0eM8&ab=1-g0%2C2-g4",
    "https://bsky.app/profile/someone.example/post/3kabcdefgh2x", "https://www.tumblr.com/someone/123456/a-title",
    "http://127.0.0.1:8080/a/b.jpg?x=1#frag", "https://example.com/a(b)c", "https://example.com/~user/a+b@c,d;e:f",
    MAGNET + "&dn=Some.Name.2024&tr=udp://tracker.example:1337/announce&tr=http://t.example/announce",
]


@pytest.mark.parametrize("link", CLEAN)
def test_a_clean_single_link_is_what_it_was(link):
    assert extract_urls(link) == [link]
    assert extract_urls(f"  {link}  \n") == [link] and extract_urls(f"看看 {link} 分享给你") == [link]
    assert extract_urls(f"{link}\n{link}") == [link]


def test_every_link_found_is_found_again_alone_and_unchanged():
    """What the input box and the bulk import rely on: they put the links on lines of their own and read those lines
    again later."""
    from tests.test_v014_pins import SHARE_TEXTS

    texts = list(SHARE_TEXTS)
    for i, u in enumerate(CLEAN):
        v = CLEAN[(i * 7 + 3) % len(CLEAN)]
        bare = re.sub(r"^[a-z]+://", "", u, flags=re.I)
        texts += [u + v, f"{u},{v}", f"{u};{v};", f"{u}|{v}", f"{u}，{v}。", f"({u}) [{v}]!", f"「{u}」{v}…",
                  f"{u}😆{v}", f"{bare}\n{v}\n  {bare}  ", f"{bare}）\n{bare}；x\n{bare}，y", f"{u}{ZW}{v}?",
                  f"看看（{u}）！还有{v}。"]
    found = 0
    for t in texts:
        links = extract_urls(t)
        assert len(set(links)) == len(links), t
        for u in links:
            assert extract_urls(u) == [u], (t, u)
            found += 1
    assert found >= 600


def test_pasting_twice_without_a_line_break_gives_both_profiles():
    """The round's first complaint: two browser 「复制链接」 pasted one after the other."""
    links = extract_urls(IG1.rstrip("/") + IG2.rstrip("/"))
    assert links == [IG1.rstrip("/"), IG2.rstrip("/")]
    assert [classify(u).ident for u in links] == ["nasa", "esa"]
    assert [TS._url_key(u) for u in links] == ["instagram:profile:nasa", "instagram:profile:esa"]


def test_the_link_end_tables():
    assert router._LINK_TRAIL == ".,;)|!?"
    assert set("；：…「」『』《》“”‘’〈〉｜\u200b\u200c\u200d\u2060\ufeff") == set(router._LINK_STOPS)
    assert router._trim_link("https://x.com/a).") == "https://x.com/a" and router._trim_link("") == ""
    assert router._trim_link("https://x.com/a[b]") == "https://x.com/a[b]"
    for closer in "]}）】」』》":
        assert router._trim_link("https://x.com/a" + closer) == "https://x.com/a", closer
    assert router.URL_RE.pattern.startswith("https?://") and router.URL_RE.flags & re.I
    assert router._GLUE_RE.sub(" ", "a=https://b.example https://c.example:https://d.example") == \
        "a=https://b.example https://c.example:https://d.example", "after '=' and ':' nothing is split"
    assert router._GLUE_RE.sub(" ", "xhttps://a.example/magnet:?xt=1") == "x https://a.example/ magnet:?xt=1"


# ====================================================================== (b) safe_classify
def test_safe_classify_never_raises_and_classify_still_does():
    bad = "http://[x"
    with pytest.raises(ValueError):
        classify(bad)
    with pytest.raises(ValueError):
        TS._url_key(bad)
    r = safe_classify(bad)
    assert r == Route(bad, Platform.UNKNOWN, LinkKind.UNKNOWN) and r.key() == bad and r.tab == ""
    assert safe_classify("  [https://www.instagram.com]  ").platform == Platform.UNKNOWN
    assert safe_classify("  [https://www.instagram.com]  ").url == "[https://www.instagram.com]"
    for junk in (None, 5, 1.5, b"https://x.com/a", ["https://x.com/a"]):
        r = safe_classify(junk)
        assert (r.platform, r.kind) == (Platform.UNKNOWN, LinkKind.UNKNOWN) and isinstance(r.url, str)
    assert safe_classify(None).url == "" and safe_classify("").platform == Platform.UNKNOWN
    for u in CLEAN + ["instagram.com/nasa", "https://example.com/", "magnet:?dn=only", "not a link"]:
        assert safe_classify(u) == classify(u), u


# ====================================================================== (c) rules
BSKY = "https://bsky.app"
BLUESKY_TABLE = [
    # (link, kind, ident, tab, Route.url)
    (BSKY + "/profile/someone.example", "profile", "someone.example", "", BSKY + "/profile/someone.example"),
    (BSKY + "/profile/Someone.Example/", "profile", "someone.example", "", BSKY + "/profile/Someone.Example"),
    ("bsky.app/profile/someone.example?x=1#top", "profile", "someone.example", "", BSKY + "/profile/someone.example"),
    ("https://www.bsky.app/profile/did:plc:abcdefghijklmnopqrstuvwx", "profile", "did:plc:abcdefghijklmnopqrstuvwx", "",
     BSKY + "/profile/did:plc:abcdefghijklmnopqrstuvwx"),
    (BSKY + "/profile/someone.example/post/3kabcdefgh2x", "single", "3kabcdefgh2x", "",
     BSKY + "/profile/someone.example/post/3kabcdefgh2x"),
    ("https://fxbsky.app/profile/someone.example/post/3kabcdefgh2x?utm=1", "single", "3kabcdefgh2x", "",
     BSKY + "/profile/someone.example/post/3kabcdefgh2x"),
    ("https://main.bsky.dev/profile/someone.example", "profile", "someone.example", "",
     BSKY + "/profile/someone.example"),
    ("https://vxbsky.app/profile/a.example", "profile", "a.example", "", BSKY + "/profile/a.example"),
    ("https://cbsky.app/profile/a.example", "profile", "a.example", "", BSKY + "/profile/a.example"),
    ("https://bskye.app/profile/a.example", "profile", "a.example", "", BSKY + "/profile/a.example"),
    ("https://bskyx.app/profile/a.example", "profile", "a.example", "", BSKY + "/profile/a.example"),
    # refused by name
    (BSKY + "/profile/someone.example/likes", "profile", "someone.example", "喜欢",
     BSKY + "/profile/someone.example/likes"),
    (BSKY + "/profile/someone.example/feed/whats-hot", "profile", "someone.example", "自定义动态",
     BSKY + "/profile/someone.example/feed/whats-hot"),
    (BSKY + "/profile/someone.example/lists/3kabc", "profile", "someone.example", "列表",
     BSKY + "/profile/someone.example/lists/3kabc"),
    (BSKY + "/profile/someone.example/follows", "profile", "someone.example", "关注",
     BSKY + "/profile/someone.example/follows"),
    (BSKY + "/profile/someone.example/followers", "profile", "someone.example", "粉丝",
     BSKY + "/profile/someone.example/followers"),
    (BSKY + "/search?q=cats", "unknown", "", "搜索", BSKY + "/search?q=cats"),
    (BSKY + "/search/cats", "unknown", "", "搜索", BSKY + "/search/cats"),
    (BSKY + "/hashtag/cats", "unknown", "", "话题", BSKY + "/hashtag/cats"),
    (BSKY + "/saved", "unknown", "", "收藏", BSKY + "/saved"),
    # pages no rule names: Bluesky's, but nothing to download
    (BSKY + "/", "unknown", "", "", BSKY + "/"),
    (BSKY + "/settings", "unknown", "", "", BSKY + "/settings"),
    (BSKY + "/profile/someone.example/post", "unknown", "", "", BSKY + "/profile/someone.example/post"),
    (BSKY + "/profile/someone.example/post/3k/liked-by", "unknown", "", "",
     BSKY + "/profile/someone.example/post/3k/liked-by"),
    (BSKY + "/starter-pack/someone.example/3kabc", "unknown", "", "", BSKY + "/starter-pack/someone.example/3kabc"),
]


@bluesky
@pytest.mark.parametrize("row", BLUESKY_TABLE, ids=[r[0].split("//")[-1][:50] for r in BLUESKY_TABLE])
def test_bluesky_link_table(row):
    link, kind, ident, tab, url = row
    r = classify(link)
    assert (r.platform, r.kind.value, r.ident, r.tab, r.url) == (Platform.BLUESKY, kind, ident, tab, url)
    assert (r.list_id, r.section) == ("", "")
    if ident:
        assert r.key() == r.legacy_key() == f"bluesky:{kind}:{ident}" == TS._url_key(link)
    else:
        assert r.key() == r.url.strip().rstrip("/").lower()
    assert router.unsupported_tab(link) == tab and safe_classify(link) == r
    if kind != "unknown" and not tab:
        assert classify(r.url) == r, "the rewritten link routes to itself"


@bluesky
def test_bluesky_keys_refusals_and_look_alike_hosts():
    k = lambda u: classify(u).key()                                     # noqa: E731
    assert k(BSKY + "/profile/Someone.Example") == k("https://fxbsky.app/profile/someone.example/") == \
        "bluesky:profile:someone.example"
    assert k(BSKY + "/profile/a.example/post/3kabc") == k("https://vxbsky.app/profile/A.EXAMPLE/post/3kabc")
    assert k(BSKY + "/profile/a.example") != k(BSKY + "/profile/a.example/post/3kabc")
    # the worker refuses a named page before any engine starts, in the words it uses for the other platforms
    err = worker.tab_error(classify(BSKY + "/profile/someone.example/likes"))
    assert str(err) == ("暂不支持下载 Bluesky 的「喜欢」列表，未下载任何内容"
                        "（要下载该用户自己发布的作品，请粘贴主页链接）")
    assert worker.tab_error(classify(BSKY + "/profile/someone.example")) is None
    assert "「搜索」" in str(worker.tab_error(classify(BSKY + "/search?q=x")))
    # hosts that only look like Bluesky's are unknown links
    for host in ("evilbsky.app", "bsky.app.example", "sub.bsky.app", "bsky.social", "bsky.dev", "bskyy.app"):
        assert classify(f"https://{host}/profile/someone.example").platform == Platform.UNKNOWN, host
    # (v0.18: the platforms added since have rules too - the registry's ruled platforms, Bluesky first)
    assert [p.value for p, _d, _r in router._RULED] == [p.key for p in P.REGISTRY if p.rules]
    assert router._RULED[0][0] == Platform.BLUESKY and len(router._RULED[0][2]) == len(P.BLUESKY_RULES)


def test_the_rules_are_read_only_for_the_platforms_that_have_them():
    ruled = [p.key for p in P.REGISTRY if p.rules]
    assert [p.value for p, _d, _r in router._RULED] == ruled and ("bluesky" in ruled) == P.BLUESKY_BUILTIN
    assert all(p.since >= 17 for p in P.REGISTRY if p.rules), "the 10 older platforms keep the router's own branches"
    assert router._by_rules("https://example.com/a", "example.com", ["a"], {}) is None
    assert router._by_rules("https://x.com/nasa", "x.com", ["nasa"], {}) is None
    assert classify("https://example.com/profile/someone").platform == Platform.UNKNOWN


def test_the_rule_mechanism_with_a_made_up_platform(monkeypatch):
    """First match wins, the pattern is matched against the whole path, groups fill the template, ``lower`` / ``tab``
    / ``ident_group`` 0 do what they say, and a page no rule names is the platform's UNKNOWN link."""
    rules = (
        P.LinkRule(r"/v/([A-Za-z0-9]+)", "single", 1, "https://site.example/v/{1}", "", False),
        P.LinkRule(r"/u/([^/]+)/album/([^/]+)", "collection", 2, "https://site.example{0}"),
        P.LinkRule(r"/u/([^/]+)/likes", "profile", 1, "", "喜欢"),
        P.LinkRule(r"/u/([^/]+)(?:/works)?", "profile"),
        P.LinkRule(r"/live/.*", "unknown", 0, "", "直播"),
    )
    desc = P._p(99, "made_up", "虚构", "虚", hosts=("site.example",), domains=("site-cdn.example",),
                short_hosts=("s.example",), rules=rules)
    compiled = tuple((r, re.compile(r.pattern), LinkKind(r.kind)) for r in rules)
    monkeypatch.setattr(router, "_RULED", ((Platform.SITES, desc, compiled),))     # (any member stands in)
    plat = Platform.SITES
    assert classify("https://www.site.example/v/AbC123?t=5") == Route("https://site.example/v/AbC123", plat,
                                                                     LinkKind.SINGLE, "AbC123")
    assert classify("https://site.example/u/Some.One/album/Best_Of") == Route(
        "https://site.example/u/Some.One/album/Best_Of", plat, LinkKind.COLLECTION, "best_of")
    likes = classify("https://m.site-cdn.example/u/Some.One/likes?x=1")
    assert likes == Route("https://m.site-cdn.example/u/Some.One/likes?x=1", plat, LinkKind.PROFILE, "some.one", "喜欢")
    assert classify("https://s.example/u/Some.One/works") == Route("https://s.example/u/Some.One/works", plat,
                                                                  LinkKind.PROFILE, "some.one")
    assert classify("https://site.example/live/123") == Route("https://site.example/live/123", plat,
                                                             LinkKind.UNKNOWN, "", "直播")
    assert classify("https://site.example/u/a/b/c") == Route("https://site.example/u/a/b/c", plat, LinkKind.UNKNOWN)
    assert classify("https://site.example/") == Route("https://site.example/", plat, LinkKind.UNKNOWN)
    # hosts: that very name (hosts, short_hosts), the name or a sub-domain (domains)
    assert classify("https://sub.site.example/v/AbC").platform == Platform.UNKNOWN
    assert classify("https://sub.s.example/v/AbC").platform == Platform.UNKNOWN
    assert classify("https://evilsite-cdn.example/v/AbC").platform == Platform.UNKNOWN
    # an older platform's link never gets there
    assert classify("https://x.com/v/AbC").platform == Platform.X
