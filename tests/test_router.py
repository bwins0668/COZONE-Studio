"""core.router: URL classification matrix (7 platforms x profile / single / collection / short link /
share-text extraction / unsupported) plus ``extract_urls`` on pasted share text.
v0.11: ``Route.tab`` / ``unsupported_tab`` name the profile sub-lists OmniGrab does not download (喜欢 / 收藏 /
转发 / 动态 …); default works pages, single posts, collections and short links have none.

The table encodes the *correct* behaviour.  Two known misclassifications and the look-alike-host
cases are being fixed in core/router.py by another change; until it lands they are marked
``xfail(strict=False)`` so the suite stays green either way.
"""
from __future__ import annotations

import pytest

from cozone.core.models import LinkKind as K
from cozone.core.models import Platform as P
from cozone.core.router import Route, classify, extract_urls, unsupported_tab


# (url, platform, kind, ident)  -- ident None = don't care
CASES = [
    # ---------------------------------------------------------------- Instagram
    ("https://www.instagram.com/nasa/", P.INSTAGRAM, K.PROFILE, "nasa"),
    ("https://instagram.com/NASA", P.INSTAGRAM, K.PROFILE, "NASA"),
    ("instagram.com/nasa", P.INSTAGRAM, K.PROFILE, "nasa"),                       # no scheme
    ("https://www.instagram.com/nasa/reels/", P.INSTAGRAM, K.PROFILE, "nasa"),
    ("https://www.instagram.com/p/ABC123xyz/", P.INSTAGRAM, K.SINGLE, "ABC123xyz"),
    ("https://www.instagram.com/reel/Cxyz987/?igsh=abc", P.INSTAGRAM, K.SINGLE, "Cxyz987"),
    ("https://www.instagram.com/tv/Btv123/", P.INSTAGRAM, K.SINGLE, "Btv123"),
    ("https://www.instagram.com/nasa/p/ABC123/", P.INSTAGRAM, K.SINGLE, "ABC123"),
    ("https://www.instagram.com/nasa/reel/DEF456/", P.INSTAGRAM, K.SINGLE, "DEF456"),
    ("https://www.instagram.com/stories/highlights/17912345678901234/", P.INSTAGRAM, K.COLLECTION, "17912345678901234"),
    ("https://www.instagram.com/stories/nasa/", P.INSTAGRAM, K.COLLECTION, "nasa"),
    ("https://www.instagram.com/stories/nasa/3141592653589793238/", P.INSTAGRAM, K.SINGLE, "nasa"),
    ("https://www.instagram.com/explore/tags/space/", P.INSTAGRAM, K.UNKNOWN, None),
    ("https://www.instagram.com/", P.INSTAGRAM, K.UNKNOWN, None),
    # ---------------------------------------------------------------- X / Twitter
    ("https://x.com/NASA", P.X, K.PROFILE, "NASA"),
    ("https://twitter.com/nasa/", P.X, K.PROFILE, "nasa"),
    ("https://mobile.twitter.com/nasa", P.X, K.PROFILE, "nasa"),
    ("https://x.com/NASA/status/2116256206922616862", P.X, K.SINGLE, "2116256206922616862"),
    ("https://x.com/NASA/status/2116256206922616862/photo/1", P.X, K.SINGLE, "2116256206922616862"),
    ("https://twitter.com/nasa/status/123?s=20&t=abc", P.X, K.SINGLE, "123"),
    ("https://x.com/i/status/123456", P.X, K.SINGLE, "123456"),
    ("https://x.com/i/web/status/123456", P.X, K.SINGLE, "123456"),
    ("https://fxtwitter.com/nasa/status/42", P.X, K.SINGLE, "42"),
    ("https://vxtwitter.com/nasa/status/42", P.X, K.SINGLE, "42"),
    ("https://x.com/i/lists/1234567890", P.X, K.COLLECTION, "1234567890"),
    ("https://t.co/AbCdEf123", P.X, K.SHORT, None),
    ("https://x.com/home", P.X, K.UNKNOWN, None),
    ("https://x.com/search?q=nasa", P.X, K.UNKNOWN, None),
    ("https://x.com/hashtag/space", P.X, K.UNKNOWN, None),
    # ---------------------------------------------------------------- Threads
    ("https://www.threads.com/@zuck", P.THREADS, K.PROFILE, "zuck"),
    ("https://www.threads.net/@zuck/", P.THREADS, K.PROFILE, "zuck"),
    ("https://threads.net/@nasa?hl=en", P.THREADS, K.PROFILE, "nasa"),
    ("https://www.threads.com/@zuck/post/Ddt7cL5EfUG", P.THREADS, K.SINGLE, "Ddt7cL5EfUG"),
    ("https://www.threads.net/@zuck/post/Ddt7cL5EfUG?xmt=abc", P.THREADS, K.SINGLE, "Ddt7cL5EfUG"),
    ("https://www.threads.com/t/Ddt7cL5EfUG/", P.THREADS, K.SINGLE, "Ddt7cL5EfUG"),
    ("https://www.threads.com/search?q=nasa", P.THREADS, K.UNKNOWN, None),
    ("https://www.threads.com/", P.THREADS, K.UNKNOWN, None),
    # ---------------------------------------------------------------- Weibo
    ("https://weibo.com/u/2803301701", P.WEIBO, K.PROFILE, "2803301701"),
    ("https://www.weibo.com/u/2803301701?tabtype=album", P.WEIBO, K.PROFILE, "2803301701"),
    ("https://weibo.com/2803301701", P.WEIBO, K.PROFILE, "2803301701"),
    ("https://weibo.com/n/央视新闻", P.WEIBO, K.PROFILE, "央视新闻"),
    ("https://weibo.com/rmrb", P.WEIBO, K.PROFILE, "rmrb"),
    ("https://weibo.com/profile/2803301701", P.WEIBO, K.PROFILE, "2803301701"),
    ("https://weibo.com/2803301701/RpdeudrJo", P.WEIBO, K.SINGLE, "RpdeudrJo"),
    ("https://weibo.com/detail/5360003324317089", P.WEIBO, K.SINGLE, "5360003324317089"),
    ("https://m.weibo.cn/detail/5360003324317089", P.WEIBO, K.SINGLE, "5360003324317089"),
    ("https://m.weibo.cn/status/RpdeudrJo", P.WEIBO, K.SINGLE, "RpdeudrJo"),
    ("https://weibo.com/tv/show/1034:5123456789012345", P.WEIBO, K.SINGLE, "1034:5123456789012345"),
    ("https://t.cn/A6abcDEF", P.WEIBO, K.SHORT, None),
    pytest.param("https://video.weibo.com/show?fid=1034:5123456789012345", P.WEIBO, K.SINGLE, None),
    pytest.param("https://weibo.com/p/1005051234567890/home", P.WEIBO, K.PROFILE, "1234567890"),
    ("https://weibo.com/", P.WEIBO, K.UNKNOWN, None),
    # ---------------------------------------------------------------- Bilibili
    ("https://space.bilibili.com/946974", P.BILIBILI, K.PROFILE, "946974"),
    ("https://space.bilibili.com/946974/upload/video", P.BILIBILI, K.PROFILE, "946974"),
    # a B站 list keeps the UP主's mid as ident; v0.12: its list id goes into the key (test_bili_list_keys)
    ("https://space.bilibili.com/946974/lists/123456?type=season", P.BILIBILI, K.COLLECTION, "946974"),
    ("https://space.bilibili.com/946974/channel/collectiondetail?sid=123", P.BILIBILI, K.COLLECTION, "946974"),
    ("https://space.bilibili.com/946974/favlist?fid=12345678", P.BILIBILI, K.COLLECTION, "946974"),
    ("https://www.bilibili.com/video/BV1wP4y1P72h", P.BILIBILI, K.SINGLE, "BV1wP4y1P72h"),
    ("https://www.bilibili.com/video/BV1wP4y1P72h/?p=2&spm_id_from=333", P.BILIBILI, K.SINGLE, "BV1wP4y1P72h"),
    ("https://www.bilibili.com/video/av170001", P.BILIBILI, K.SINGLE, "av170001"),
    ("https://m.bilibili.com/video/BV1wP4y1P72h", P.BILIBILI, K.SINGLE, "BV1wP4y1P72h"),
    ("https://www.bilibili.com/bangumi/play/ep123456", P.BILIBILI, K.SINGLE, "ep123456"),
    ("https://www.bilibili.com/list/946974?sid=123", P.BILIBILI, K.COLLECTION, "946974"),
    ("https://www.bilibili.com/medialist/detail/ml12345678", P.BILIBILI, K.COLLECTION, "ml12345678"),
    ("https://www.bilibili.com/festival/2024bnj?bvid=BV1xx", P.BILIBILI, K.COLLECTION, "2024bnj"),
    ("https://www.bilibili.com/opus/912345678901234567", P.BILIBILI, K.SINGLE, "912345678901234567"),
    ("https://t.bilibili.com/912345678901234567", P.BILIBILI, K.SINGLE, "912345678901234567"),
    ("https://b23.tv/BV1wP4y1P72h", P.BILIBILI, K.SHORT, None),
    ("https://bili2233.cn/abcDEF", P.BILIBILI, K.SHORT, None),
    ("https://www.bilibili.com/", P.BILIBILI, K.UNKNOWN, None),
    # ---------------------------------------------------------------- Douyin
    ("https://www.douyin.com/user/MS4wLjABAAAAQV_pA5lnyzp587JGcMnybVxpK-T0Ogdqeh-QkDAYfUM", P.DOUYIN, K.PROFILE,
     "MS4wLjABAAAAQV_pA5lnyzp587JGcMnybVxpK-T0Ogdqeh-QkDAYfUM"),
    ("https://www.douyin.com/video/7082989087535172896", P.DOUYIN, K.SINGLE, "7082989087535172896"),
    ("https://www.douyin.com/note/7082989087535172896", P.DOUYIN, K.SINGLE, "7082989087535172896"),
    ("https://www.douyin.com/slides/7082989087535172896", P.DOUYIN, K.SINGLE, "7082989087535172896"),
    ("https://www.douyin.com/user/MS4wLjABAAAAQV?modal_id=7082989087535172896", P.DOUYIN, K.SINGLE, "7082989087535172896"),
    ("https://www.douyin.com/discover?modal_id=7082989087535172896", P.DOUYIN, K.SINGLE, "7082989087535172896"),
    ("https://www.iesdouyin.com/share/video/7082989087535172896/", P.DOUYIN, K.SINGLE, "7082989087535172896"),
    ("https://www.iesdouyin.com/share/user/MS4wLjABAAAAQV", P.DOUYIN, K.PROFILE, "MS4wLjABAAAAQV"),
    ("https://www.douyin.com/collection/7123456789012345678", P.DOUYIN, K.COLLECTION, "7123456789012345678"),
    ("https://v.douyin.com/iRNBho6u/", P.DOUYIN, K.SHORT, None),
    ("https://www.douyin.com/", P.DOUYIN, K.UNKNOWN, None),
    ("https://www.douyin.com/search/nasa", P.DOUYIN, K.UNKNOWN, None),
    # ---------------------------------------------------------------- TikTok
    ("https://www.tiktok.com/@nasa", P.TIKTOK, K.PROFILE, "nasa"),
    ("https://www.tiktok.com/@nasa?lang=en", P.TIKTOK, K.PROFILE, "nasa"),
    ("https://www.tiktok.com/@nasa/video/7702504724049743117", P.TIKTOK, K.SINGLE, "7702504724049743117"),
    ("https://www.tiktok.com/@nasa/photo/7701866987609197837", P.TIKTOK, K.SINGLE, "7701866987609197837"),
    ("https://m.tiktok.com/v/7702504724049743117.html", P.TIKTOK, K.SINGLE, "7702504724049743117"),
    ("https://www.tiktok.com/video/7702504724049743117", P.TIKTOK, K.SINGLE, "7702504724049743117"),
    ("https://vm.tiktok.com/ZMabcdef/", P.TIKTOK, K.SHORT, None),
    ("https://vt.tiktok.com/ZSabcdef/", P.TIKTOK, K.SHORT, None),
    ("https://www.tiktok.com/t/ZTabcdef/", P.TIKTOK, K.SHORT, None),
    ("https://www.tiktok.com/", P.TIKTOK, K.UNKNOWN, None),
    ("https://www.tiktok.com/explore", P.TIKTOK, K.UNKNOWN, None),
    # v0.14: YouTube is a platform (its whole table: tests/test_route_table_v014.py)
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", P.YOUTUBE, K.SINGLE, "dQw4w9WgXcQ"),
    # ---------------------------------------------------------------- unsupported
    ("https://example.com/not/a/supported/page", P.UNKNOWN, K.UNKNOWN, None),
    # Pixiv & Kuaishou are first-class platforms since v0.64 P7
    ("https://www.pixiv.net/artworks/123", P.PIXIV, K.SINGLE, "123"),
    # 小红书 is supported since v0.9 (tests/test_xhs_parse.py); "abc" is no note id
    ("https://www.xiaohongshu.com/explore/abc", P.XIAOHONGSHU, K.UNKNOWN, None),
    ("https://www.kuaishou.com/short-video/3xabc", P.KUAISHOU, K.SINGLE, "3xabc"),
    ("ftp://instagram.com/nasa", P.INSTAGRAM, K.PROFILE, "nasa"),    # scheme is irrelevant, host decides
    # look-alike hosts must not be accepted (suffix matching needs a dot boundary)
    pytest.param("https://notinstagram.com/nasa/", P.UNKNOWN, K.UNKNOWN, None),
    pytest.param("https://evil-douyin.com/video/123", P.UNKNOWN, K.UNKNOWN, None),
    pytest.param("https://myweibo.com/u/123", P.UNKNOWN, K.UNKNOWN, None),
    pytest.param("https://fakethreads.net/@zuck", P.UNKNOWN, K.UNKNOWN, None),
    pytest.param("https://xbilibili.com/video/BV1wP4y1P72h", P.UNKNOWN, K.UNKNOWN, None),
    pytest.param("https://nottiktok.com/@nasa", P.UNKNOWN, K.UNKNOWN, None),
    ("https://instagram.com.evil.net/nasa/", P.UNKNOWN, K.UNKNOWN, None),
    ("https://x.com.evil.net/nasa/status/1", P.UNKNOWN, K.UNKNOWN, None),
    ("https://b23.tv.evil.net/abc", P.UNKNOWN, K.UNKNOWN, None),
]


def _id(case) -> str:
    url = case.values[0] if hasattr(case, "values") else case[0]
    return url.replace("https://", "")[:60]


@pytest.mark.parametrize("url,platform,kind,ident", CASES, ids=[_id(c) for c in CASES])
def test_classify_matrix(url, platform, kind, ident):
    r = classify(url)
    assert (r.platform, r.kind) == (platform, kind), (r.platform, r.kind, r.ident)
    if ident is not None:
        assert r.ident == ident
    assert r.url.startswith(("http://", "https://", "ftp://")), r.url


def test_matrix_covers_every_platform_and_kind():
    seen = {(c.values[1] if hasattr(c, "values") else c[1], c.values[2] if hasattr(c, "values") else c[2]) for c in CASES}
    for p in (P.INSTAGRAM, P.X, P.THREADS, P.WEIBO, P.BILIBILI, P.DOUYIN, P.TIKTOK):
        assert (p, K.PROFILE) in seen and (p, K.SINGLE) in seen and (p, K.UNKNOWN) in seen, p
    assert len(CASES) >= 60


@pytest.mark.parametrize("url,list_id", [
    ("https://space.bilibili.com/946974/lists/123456?type=season", "season:123456"),
    ("https://space.bilibili.com/946974/channel/collectiondetail?sid=123", "season:123"),
    ("https://space.bilibili.com/946974/favlist?fid=12345678", "fav:12345678"),
    ("https://www.bilibili.com/list/946974?sid=123", "list:123"),
    ("https://space.bilibili.com/946974/favlist", ""),                     # no list named: the v0.11 key
])
def test_bili_list_keys(url, list_id):
    """v0.12 (C1): the ident stays the mid (CASES above), ``Route.key()`` adds the typed list id, so lists of one UP主
    are different subscriptions; ``legacy_key()`` is the v0.11 key (more in test_contracts_v012.py)."""
    r = classify(url)
    assert (r.ident, r.list_id) == ("946974", list_id)
    assert r.legacy_key() == "bilibili:collection:946974"
    assert r.key() == ("bilibili:collection:946974" + (f":{list_id}" if list_id else ""))


def test_classify_strips_whitespace_and_adds_scheme():
    r = classify("  www.bilibili.com/video/BV1wP4y1P72h  ")
    assert r.url == "https://www.bilibili.com/video/BV1wP4y1P72h"
    assert (r.platform, r.kind, r.ident) == (P.BILIBILI, K.SINGLE, "BV1wP4y1P72h")


# ---------------------------------------------------------------- extract_urls (share text)
DOUYIN_SHARE = ("7.94 复制打开抖音，看看【NASA的作品】太空视角的地球 # 宇宙 # 科普  "
                "https://v.douyin.com/iRNBho6u/ W@q.Fb 11/15 oyu:/")
TIKTOK_SHARE = "Check this out! https://vm.tiktok.com/ZMabcdef/ via TikTok"
WEIBO_SHARE = "【央视新闻】发布了一条微博 http://t.cn/A6abcDEF （分享自 @微博）"
BILI_SHARE = "【太空视角看地球】 https://b23.tv/BV1wP4y1P72h 分享给你～"


@pytest.mark.parametrize("text, expected", [
    (DOUYIN_SHARE, ["https://v.douyin.com/iRNBho6u/"]),
    (TIKTOK_SHARE, ["https://vm.tiktok.com/ZMabcdef/"]),
    (WEIBO_SHARE, ["http://t.cn/A6abcDEF"]),
    (BILI_SHARE, ["https://b23.tv/BV1wP4y1P72h"]),
    ("看看 https://x.com/NASA/status/123。还有这个（https://www.threads.com/@zuck）！",
     ["https://x.com/NASA/status/123", "https://www.threads.com/@zuck"]),
    ("https://www.instagram.com/nasa/, https://www.instagram.com/nasa/;",       # trailing punctuation, dedup
     ["https://www.instagram.com/nasa/"]),
    ("instagram.com/nasa\nwww.tiktok.com/@nasa\nm.weibo.cn/detail/123\nnot a link",   # bare domains, one per line
     ["https://instagram.com/nasa", "https://www.tiktok.com/@nasa", "https://m.weibo.cn/detail/123"]),
    ("", []),
    (None, []),
    ("no links here, just text. example.com", []),
])
def test_extract_urls(text, expected):
    assert extract_urls(text) == expected


def test_share_text_routes_to_short_links():
    for text, platform in ((DOUYIN_SHARE, P.DOUYIN), (TIKTOK_SHARE, P.TIKTOK), (WEIBO_SHARE, P.WEIBO),
                           (BILI_SHARE, P.BILIBILI)):
        urls = extract_urls(text)
        assert len(urls) == 1
        r = classify(urls[0])
        assert (r.platform, r.kind) == (platform, K.SHORT), text


def test_extract_urls_keeps_order_and_mixes_schemes_and_bare():
    text = "https://x.com/a/status/1\ninstagram.com/b\nhttps://x.com/a/status/1"
    assert extract_urls(text) == ["https://x.com/a/status/1", "https://instagram.com/b"]


# ---------------------------------------------------------------- v0.11 profile sub-lists (Route.tab)
XHS_U = "https://www.xiaohongshu.com/user/profile/5f3c1a2b0000000001001234"
DY_U = "https://www.douyin.com/user/MS4wLjABAAAAQV"
TAB_CASES = [
    # (url, platform, ident, tab) -- every one is still a PROFILE route
    ("https://www.tiktok.com/@nasa/liked", P.TIKTOK, "nasa", "喜欢"),
    ("https://www.tiktok.com/@nasa/Liked?lang=en", P.TIKTOK, "nasa", "喜欢"),
    ("https://www.tiktok.com/@nasa/reposts", P.TIKTOK, "nasa", "转发"),
    ("https://www.tiktok.com/@nasa/collection/Space-7234567890123456789", P.TIKTOK, "nasa", "收藏夹"),
    ("https://www.tiktok.com/@nasa/playlist/Moon-7234567890123456789", P.TIKTOK, "nasa", "合集"),
    ("https://www.tiktok.com/@nasa", P.TIKTOK, "nasa", ""),
    ("https://www.tiktok.com/@nasa?lang=en", P.TIKTOK, "nasa", ""),
    (DY_U + "?showTab=like", P.DOUYIN, "MS4wLjABAAAAQV", "喜欢"),
    (DY_U + "?from_tab_name=main&showTab=favorite_collection", P.DOUYIN, "MS4wLjABAAAAQV", "收藏"),
    ("https://www.douyin.com/user/self?showTab=like", P.DOUYIN, "self", "喜欢"),
    ("https://www.iesdouyin.com/share/user/MS4wLjABAAAAQV?showTab=like", P.DOUYIN, "MS4wLjABAAAAQV", "喜欢"),
    (DY_U + "?showTab=post", P.DOUYIN, "MS4wLjABAAAAQV", ""),
    (DY_U, P.DOUYIN, "MS4wLjABAAAAQV", ""),
    (XHS_U + "?tab=fav&subTab=note", P.XIAOHONGSHU, "5f3c1a2b0000000001001234", "收藏"),
    (XHS_U + "?tab=liked", P.XIAOHONGSHU, "5f3c1a2b0000000001001234", "点赞"),
    ("https://www.rednote.com/user/profile/5f3c1a2b0000000001001234?tab=fav", P.XIAOHONGSHU,
     "5f3c1a2b0000000001001234", "收藏"),
    (XHS_U + "?tab=note", P.XIAOHONGSHU, "5f3c1a2b0000000001001234", ""),
    (XHS_U, P.XIAOHONGSHU, "5f3c1a2b0000000001001234", ""),
    ("https://x.com/NASA/likes", P.X, "NASA", "喜欢"),
    ("https://twitter.com/nasa/likes/", P.X, "nasa", "喜欢"),
    ("https://x.com/NASA/media", P.X, "NASA", ""),
    ("https://x.com/NASA", P.X, "NASA", ""),
    # v0.13: the 动态 and 图文 pages are the UP主 (Route.section; test_route_table_v013)
    ("https://space.bilibili.com/946974/dynamic", P.BILIBILI, "946974", ""),
    ("https://space.bilibili.com/946974/article", P.BILIBILI, "946974", "专栏"),
    ("https://space.bilibili.com/946974/audio", P.BILIBILI, "946974", "音频"),
    ("https://space.bilibili.com/946974/upload/article", P.BILIBILI, "946974", "专栏"),
    ("https://space.bilibili.com/946974/upload/audio", P.BILIBILI, "946974", "音频"),
    ("https://space.bilibili.com/946974/upload/opus", P.BILIBILI, "946974", ""),
    ("https://space.bilibili.com/946974/upload/video", P.BILIBILI, "946974", ""),
    ("https://space.bilibili.com/946974/video", P.BILIBILI, "946974", ""),
    ("https://space.bilibili.com/946974", P.BILIBILI, "946974", ""),
    # Instagram /saved/ and /tagged/ are left to the engine
    ("https://www.instagram.com/nasa/saved/", P.INSTAGRAM, "nasa", ""),
    ("https://www.instagram.com/nasa/tagged/", P.INSTAGRAM, "nasa", ""),
    # G1 refinement: gallery-dl's spellings of the TikTok lists, B站's followed series
    ("https://www.tiktok.com/@nasa/likes", P.TIKTOK, "nasa", "喜欢"),
    ("https://www.tiktok.com/@nasa/saved", P.TIKTOK, "nasa", "收藏"),
    ("https://www.tiktok.com/@nasa/stories", P.TIKTOK, "nasa", "快拍"),
    ("https://space.bilibili.com/946974/bangumi", P.BILIBILI, "946974", "追番"),
    ("https://space.bilibili.com/946974/cinema", P.BILIBILI, "946974", "追剧"),
    ("https://space.bilibili.com/946974/favlist", P.BILIBILI, "946974", None),     # a collection: not a tab
]


@pytest.mark.parametrize("url,platform,ident,tab", TAB_CASES, ids=[c[0].replace("https://", "")[:70]
                                                                    for c in TAB_CASES])
def test_profile_sub_list_tabs(url, platform, ident, tab):
    r = classify(url)
    if tab is None:                                     # not a profile route at all
        assert r.kind != K.PROFILE and r.tab == "" and unsupported_tab(url) == ""
        return
    assert (r.platform, r.kind, r.ident, r.tab) == (platform, K.PROFILE, ident, tab)
    assert unsupported_tab(url) == tab


@pytest.mark.parametrize("url", [
    # a single work opened from a 喜欢 / 收藏 list is downloaded as usual
    DY_U + "?showTab=like&modal_id=7082989087535172896",
    "https://www.tiktok.com/@nasa/video/7702504724049743117",
    XHS_U + "/65a1b2c3d4e5f6a7b8c9d0e1?tab=fav",
    "https://x.com/NASA/status/123",
    # collections, short links (resolve them first), other links, junk
    "https://space.bilibili.com/946974/favlist?fid=12345678",
    "https://www.douyin.com/collection/7123456789012345678",
    "https://v.douyin.com/iRNBho6u/", "https://vm.tiktok.com/ZMabcdef/", "https://xhslink.com/a/abc",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "", "http://[::1", None,
])
def test_no_tab_outside_profile_sub_lists(url):
    assert unsupported_tab(url) == ""
    if url and "[" not in url:
        assert classify(url).tab == ""


def test_route_keeps_its_old_constructor():
    r = Route("https://x.com/a", P.X, K.PROFILE, "a")
    assert r.tab == "" and r == Route("https://x.com/a", P.X, K.PROFILE, "a", "")


# ---------------------------------------------------------------- v0.11: the worker refuses tab links
import io  # noqa: E402

from cozone.core import errors as E  # noqa: E402
from cozone.core import worker  # noqa: E402
from cozone.core.events import Emitter, parse_line  # noqa: E402
from cozone.core.models import TaskSpec  # noqa: E402


def _run_worker(monkeypatch, url: str) -> list[dict]:
    import cozone.engines as engines

    def no_engine(platform):
        pytest.fail(f"an engine was started for {url}")
    monkeypatch.setattr(engines, "get_engine", no_engine)
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: pytest.fail("no ffmpeg lookup for a tab link"))
    buf = io.StringIO()
    worker.run_worker(TaskSpec(url=url, platform="", kind="", out_dir="."), Emitter(buf))
    return [parse_line(line) for line in buf.getvalue().splitlines()]


@pytest.mark.parametrize("url,tab", [
    ("https://www.tiktok.com/@nasa/liked", "喜欢"),
    (DY_U + "?showTab=favorite_collection", "收藏"),
    (XHS_U + "?tab=fav", "收藏"),
    ("https://x.com/NASA/likes", "喜欢"),
    ("https://space.bilibili.com/946974/audio", "音频"),
])
def test_worker_refuses_a_tab_link_before_any_engine_starts(monkeypatch, url, tab):
    evs = _run_worker(monkeypatch, url)
    err = [e for e in evs if e["t"] == "error"]
    assert len(err) == 1 and err[0]["kind"] == "unsupported" and not err[0]["need_login"]
    assert f"「{tab}」列表" in err[0]["msg"] and "未下载任何内容" in err[0]["msg"] and "暂不支持下载" in err[0]["msg"]
    assert evs[-1] == {"t": "done", "ok": 0, "skip": 0, "fail": 0, "incomplete": False}
    # UNSUPPORTED: no automatic retry, never counted as a platform change (scheduler._FINAL_KINDS / TRANSIENT only)
    from cozone.core import scheduler

    assert E.ErrorKind.UNSUPPORTED in scheduler._FINAL_KINDS


def test_worker_refuses_a_short_link_that_resolves_to_a_tab(monkeypatch):
    monkeypatch.setattr(worker, "resolve_short", lambda url, proxy=None: DY_U + "?showTab=like&from=share")
    evs = _run_worker(monkeypatch, "https://v.douyin.com/iRNBho6u/")
    assert any("解析短链接" in e.get("msg", "") for e in evs if e["t"] == "log")
    err = [e for e in evs if e["t"] == "error"]
    assert len(err) == 1 and err[0]["kind"] == "unsupported" and "「喜欢」" in err[0]["msg"]


def test_worker_still_starts_the_engine_for_works_pages(monkeypatch):
    import cozone.engines as engines

    ran = []

    class Probe:
        def run(self, spec, em):
            ran.append(spec.url)
    monkeypatch.setattr(engines, "get_engine", lambda p: Probe())
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    for url in (DY_U + "?showTab=post", XHS_U + "?tab=note", "https://space.bilibili.com/946974/upload/video",
                "https://www.instagram.com/nasa/saved/"):
        worker.run_worker(TaskSpec(url=url, platform="", kind="", out_dir="."), Emitter(io.StringIO()))
    assert len(ran) == 4


# ---------------------------------------------------------------- v0.11: Instagram /saved/ and /tagged/
from cozone.engines import instagram_engine as IGE  # noqa: E402

from test_engine_parsers import FakeDownloader, FakeEm, FakeSession, spec_for  # noqa: E402


def _ig(monkeypatch, og_tmp, url, cookies=False, gdl_files=0):
    sess = FakeSession()                     # answers 404 to everything: the anonymous grid must not be asked
    monkeypatch.setattr(IGE, "make_session", lambda spec, headers=None: sess)
    monkeypatch.setattr(IGE, "MediaDownloader", FakeDownloader)
    calls = []

    def fake_gdl(spec, em, url, **kw):
        calls.append((url, kw))
        for i in range(gdl_files):
            em.file("ok", str(og_tmp / "instagram" / "nasa" / f"{i}.jpg"))
        return 0
    from cozone.engines import gdl_runner
    monkeypatch.setattr(gdl_runner, "run_gallery_dl", fake_gdl)
    spec = spec_for("instagram", url, og_tmp)
    if cookies:
        spec.cookies = {"file": str(og_tmp / "ig.txt")}
    return IGE.InstagramEngine(), spec, FakeEm(), sess, calls


@pytest.mark.parametrize("tab", ["saved", "tagged"])
def test_instagram_saved_and_tagged_need_a_login(monkeypatch, og_tmp, tab):
    url = f"https://www.instagram.com/nasa/{tab}/"
    eng, spec, em, sess, calls = _ig(monkeypatch, og_tmp, url)
    with pytest.raises(E.NeedLoginError) as ei:
        eng.run(spec, em)
    assert "需要登录" in str(ei.value) and not sess.calls and not calls
    # Cookie mode without content: NeedLogin as well, never the profile grid
    eng, spec, em, sess, calls = _ig(monkeypatch, og_tmp, url, cookies=True)
    with pytest.raises(E.NeedLoginError) as ei:
        eng.run(spec, em)
    assert "不会改为下载整个主页" in str(ei.value) and not sess.calls
    assert calls and calls[0][0] == url and calls[0][1]["incremental_folder"] is None
    # Cookie mode with content: done
    eng, spec, em, sess, calls = _ig(monkeypatch, og_tmp, url, cookies=True, gdl_files=2)
    eng.run(spec, em)
    assert em.ok == 2 and not sess.calls
