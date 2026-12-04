"""v0.12 contract step (C1 / C2), offline.

C1 ``Route.key()``: the identity of a link.  ``subscriptions.sub_key`` and ``task_state._url_key`` go through it.
Every key is the one v0.11 gave (golden list: the links of test_router / test_subscriptions / test_router_hosts /
test_xhs_parse with the keys recorded on v0.11), except a B站 list (合集 / 列表 / 收藏夹): its ``ident`` stays the
UP主's mid, its typed list id goes into the key, so 4 lists of one UP主 are 4 subscriptions.

C2 ``engines/accounts.py``: ``author_folder`` / ``list_folder`` stubs behind ``base.user_dir``.  For every call
shape of the four id-based engines (B站 / 抖音 / 微博 / 小红书, run on the replay doubles of the engine tests) the
folder is byte-identical to v0.11 and the stable id that reaches the stub is checked; ``create=False`` gives None
for a missing folder; a dry run creates nothing.  ``TaskSpec.folder_hint`` survives tasks.json / the worker pipe.

v0.12 G1: the stubs became the lookup by id (claim order in accounts.py, tested in test_author_folders.py).  Every
test here still runs unchanged against it: a fresh folder still gets exactly the v0.11 path (the id is only written
into its ``.og_account``), ``create=False`` still creates nothing and a dry run still writes nothing.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import test_dy_scroll as TDS
import test_engine_parsers as TEP
import test_xhs_engine as TXE
from cozone.core.models import LinkKind, Platform, TaskOptions, TaskSpec
from cozone.core.router import Route, classify
from cozone.core.subscriptions import SubscriptionStore, sub_key
from cozone.core.task_state import TaskState, _url_key
from cozone.engines import accounts, base
from cozone.engines import bilibili_engine as BLE
from cozone.engines import douyin_engine as DYE
from cozone.engines.base import ExistingStreak, safe_name, user_dir

bl, wb, dy, run = TEP.bl, TEP.wb, TEP.dy, TXE.run
_no_sleep = TEP._no_sleep                       # (autouse: no real sleeps, fresh FakeDownloader list)
FakeResponse = TEP.FakeResponse


@pytest.fixture(autouse=True)
def _real_writes(monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)


def v011_user_dir(spec: TaskSpec, user) -> Path:
    """``base.user_dir`` as v0.11 had it (without the mkdir): the path the stubs must keep."""
    return Path(spec.out_dir) / spec.platform / safe_name(user, 60)


def v011_sub_key(url: str) -> str:
    """``subscriptions.sub_key`` / ``task_state._url_key`` as v0.11 had them."""
    r = classify(url)
    if r.platform.value != "unknown" and r.ident:
        return f"{r.platform.value}:{r.kind.value}:{r.ident.lower()}"
    return url.strip().rstrip("/").lower()


def v018_runtime_key(url: str, old_key: str) -> str:
    """Declared generic URL identity only; frozen Route.key/legacy_key still use the v0.11 value."""
    from tests.tools.v018_pin_rules import _url_key as reference_url_key

    route = classify(url)
    if route.platform.value in ('unknown', 'sites') and (':/' + '/' in url or '.' in url.split('/', 1)[0]):
        return reference_url_key(url)
    return old_key


# ====================================================================== C1: Route.key()
# (link, key recorded on v0.11 at HEAD c857b0b) -- unchanged by v0.12
GOLDEN = [
    # Instagram
    ("https://www.instagram.com/nasa/", "instagram:profile:nasa"),
    ("https://instagram.com/NASA", "instagram:profile:nasa"),
    ("instagram.com/nasa", "instagram:profile:nasa"),
    ("https://www.instagram.com/nasa/reels/", "instagram:profile:nasa"),
    ("https://www.instagram.com/nasa/saved/", "instagram:profile:nasa"),
    ("https://www.instagram.com/p/ABC123xyz/", "instagram:single:abc123xyz"),
    ("https://www.instagram.com/reel/Cxyz987/?igsh=abc", "instagram:single:cxyz987"),
    ("https://www.instagram.com/nasa/reel/DEF456/", "instagram:single:def456"),
    ("https://www.instagram.com/stories/highlights/17912345678901234/", "instagram:collection:17912345678901234"),
    ("https://www.instagram.com/stories/nasa/", "instagram:collection:nasa"),
    ("https://www.instagram.com/stories/nasa/3141592653589793238/", "instagram:single:nasa"),
    ("https://www.instagram.com/explore/tags/space/", "https://www.instagram.com/explore/tags/space"),
    ("https://www.instagram.com/", "https://www.instagram.com"),
    ("https://www.instagram.com/share/reel/x/", "https://www.instagram.com/share/reel/x"),
    ("ftp://instagram.com/nasa", "instagram:profile:nasa"),
    # X / Twitter
    ("https://x.com/NASA", "x:profile:nasa"),
    ("https://twitter.com/nasa/", "x:profile:nasa"),
    ("https://mobile.twitter.com/nasa", "x:profile:nasa"),
    ("https://x.com/NASA/likes", "x:profile:nasa"),
    ("https://x.com/NASA/media", "x:profile:nasa"),
    ("https://x.com/NASA/status/2116256206922616862/photo/1", "x:single:2116256206922616862"),
    ("https://twitter.com/nasa/status/123?s=20&t=abc", "x:single:123"),
    ("https://x.com/i/web/status/123456", "x:single:123456"),
    ("https://fxtwitter.com/nasa/status/42", "x:single:42"),
    ("https://x.com/i/lists/1234567890", "x:collection:1234567890"),
    ("https://t.co/AbCdEf123", "https://t.co/abcdef123"),
    ("https://x.com/search?q=nasa", "https://x.com/search?q=nasa"),
    # Threads
    ("https://www.threads.com/@zuck", "threads:profile:zuck"),
    ("https://www.threads.net/@zuck/", "threads:profile:zuck"),
    ("https://threads.net/@nasa?hl=en", "threads:profile:nasa"),
    ("https://www.threads.com/@zuck/post/Ddt7cL5EfUG", "threads:single:ddt7cl5efug"),
    ("https://www.threads.com/t/Ddt7cL5EfUG/", "threads:single:ddt7cl5efug"),
    ("https://www.threads.com/", "https://www.threads.com"),
    # 微博
    ("https://weibo.com/u/2803301701", "weibo:profile:2803301701"),
    ("https://www.weibo.com/u/2803301701?tabtype=album", "weibo:profile:2803301701"),
    ("https://weibo.com/2803301701", "weibo:profile:2803301701"),
    ("https://weibo.com/n/央视新闻", "weibo:profile:央视新闻"),
    ("https://weibo.com/rmrb", "weibo:profile:rmrb"),
    ("https://weibo.com/p/1005055644764907/home?from=page_100505", "weibo:profile:5644764907"),
    ("https://weibo.com/2803301701/RpdeudrJo", "weibo:single:rpdeudrjo"),
    ("https://m.weibo.cn/detail/5360003324317089", "weibo:single:5360003324317089"),
    ("https://weibo.com/tv/show/1034:5123456789012345", "weibo:single:1034:5123456789012345"),
    ("https://video.weibo.com/show?fid=1034:5047128905252934", "weibo:single:1034:5047128905252934"),
    ("https://t.cn/A6abcDEF", "https://t.cn/a6abcdef"),
    ("https://weibo.com/", "https://weibo.com"),
    # B站: everything but a list with a list id
    ("https://space.bilibili.com/946974", "bilibili:profile:946974"),
    ("https://space.bilibili.com/946974/upload/video", "bilibili:profile:946974"),
    ("https://space.bilibili.com/946974/dynamic", "bilibili:profile:946974"),
    ("https://space.bilibili.com/946974/favlist", "bilibili:collection:946974"),
    ("https://www.bilibili.com/video/BV1wP4y1P72h", "bilibili:single:bv1wp4y1p72h"),
    ("https://www.bilibili.com/video/BV1wP4y1P72h/?p=2&spm_id_from=333", "bilibili:single:bv1wp4y1p72h"),
    ("https://m.bilibili.com/video/BV1wP4y1P72h", "bilibili:single:bv1wp4y1p72h"),
    ("https://www.bilibili.com/bangumi/play/ep123456", "bilibili:single:ep123456"),
    ("https://www.bilibili.com/medialist/detail/ml12345678", "bilibili:collection:ml12345678"),
    ("https://www.bilibili.com/list/ml1234567?oid=113&bvid=BV1xx411c7mD", "bilibili:collection:ml1234567"),
    ("https://www.bilibili.com/list/1", "bilibili:collection:1"),
    ("https://www.bilibili.com/festival/2024bnj?bvid=BV1xx", "bilibili:collection:2024bnj"),
    ("https://www.bilibili.com/festival/musicgala2022?bvid=BV1wP4y1P72h", "bilibili:collection:musicgala2022"),
    ("https://www.bilibili.com/opus/912345678901234567", "bilibili:single:912345678901234567"),
    ("https://t.bilibili.com/912345678901234567", "bilibili:single:912345678901234567"),
    ("https://b23.tv/BV1wP4y1P72h", "https://b23.tv/bv1wp4y1p72h"),
    ("https://www.bilibili.com/", "https://www.bilibili.com"),
    # 抖音
    ("https://www.douyin.com/user/MS4wLjABAAAAQV_pA5lnyzp587JGcMnybVxpK-T0Ogdqeh-QkDAYfUM",
     "douyin:profile:ms4wljabaaaaqv_pa5lnyzp587jgcmnybvxpk-t0ogdqeh-qkdayfum"),
    ("https://www.douyin.com/user/MS4wLjABAAAAlikes?showTab=like", "douyin:profile:ms4wljabaaaalikes"),
    ("https://www.douyin.com/user/self?showTab=like", "douyin:profile:self"),
    ("https://www.iesdouyin.com/share/user/MS4wLjABAAAAshare?sec_uid=MS4wLjABAAAAshare&from_ssr=1",
     "douyin:profile:ms4wljabaaaashare"),
    ("https://www.douyin.com/video/7082989087535172896", "douyin:single:7082989087535172896"),
    ("https://www.douyin.com/user/MS4wLjABAAAAQV?modal_id=7082989087535172896", "douyin:single:7082989087535172896"),
    ("https://www.iesdouyin.com/share/video/7300000000000000001/?region=CN", "douyin:single:7300000000000000001"),
    ("https://www.douyin.com/collection/7123456789012345678", "douyin:collection:7123456789012345678"),
    ("https://v.douyin.com/iRNBho6u/", "https://v.douyin.com/irnbho6u"),
    ("https://www.douyin.com/search/nasa", "https://www.douyin.com/search/nasa"),
    # TikTok
    ("https://www.tiktok.com/@nasa", "tiktok:profile:nasa"),
    ("https://www.tiktok.com/@nasa?lang=en", "tiktok:profile:nasa"),
    ("https://www.tiktok.com/@nasa/liked", "tiktok:profile:nasa"),
    ("https://www.tiktok.com/@nasa/playlist/Moon-7234567890123456789", "tiktok:profile:nasa"),
    ("https://www.tiktok.com/@nasa/video/7702504724049743117", "tiktok:single:7702504724049743117"),
    ("https://m.tiktok.com/v/7702504724049743117.html", "tiktok:single:7702504724049743117"),
    ("https://vm.tiktok.com/ZMabcdef/", "https://vm.tiktok.com/zmabcdef"),
    ("https://www.tiktok.com/t/ZTabcdef/", "https://www.tiktok.com/t/ztabcdef"),
    ("https://www.tiktok.com/explore", "https://www.tiktok.com/explore"),
    # 小红书
    ("https://www.xiaohongshu.com/user/profile/6537bf67000000000400a948?xsec_token=AB=&xsec_source=pc_note",
     "xiaohongshu:profile:6537bf67000000000400a948"),
    ("https://www.rednote.com/user/profile/5f3c1a2b0000000001001234?tab=fav",
     "xiaohongshu:profile:5f3c1a2b0000000001001234"),
    ("https://www.xiaohongshu.com/user/profile/6537bf67000000000400a948/6ae715930000000025019d76",
     "xiaohongshu:single:6ae715930000000025019d76"),
    ("https://www.xiaohongshu.com/discovery/item/6a9e234f00000000250363b5?xsec_token=CBpK%3D&xsec_source=app_share",
     "xiaohongshu:single:6a9e234f00000000250363b5"),
    ("https://www.rednote.com/explore/69ce30d3000000002100791c?xsec_token=ABQ=",
     "xiaohongshu:single:69ce30d3000000002100791c"),
    ("http://xhslink.com/o/8wvDcEylIRP", "http://xhslink.com/o/8wvdceylirp"),
    ("https://www.xiaohongshu.com/explore/abc", "https://www.xiaohongshu.com/explore/abc"),
    # v0.14: YouTube is a platform; its keys keep the case of video ids (tests/test_route_table_v014.py)
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube:single:dQw4w9WgXcQ"),
    # unsupported / look-alike hosts / junk: the link's own text
    ("https://example.com/not/a/supported/page", "https://example.com/not/a/supported/page"),
    ("https://notinstagram.com/nasa/", "https://notinstagram.com/nasa"),
    ("https://bilibili.com.attacker.test/video/BV1xx411c7mD", "https://bilibili.com.attacker.test/video/bv1xx411c7md"),
    ("https://xbilibili.com/bangumi/play/ss1?p=2", "https://xbilibili.com/bangumi/play/ss1?p=2"),
    ("https://evil.example/list/1", "https://evil.example/list/1"),
    ("https://", "https:"),
    ("https://v.douyin.com/Video1/：单个作品不能订阅", "https://v.douyin.com/video1/：单个作品不能订阅"),
]


@pytest.mark.parametrize("url,key", GOLDEN, ids=[g[0][:70] for g in GOLDEN])
def test_keys_of_other_links_are_byte_identical_to_v011(url, key):
    expected = v018_runtime_key(url, key)
    assert sub_key(url) == expected and _url_key(url) == expected
    r = classify(url)
    assert r.list_id == "" and r.legacy_key() == r.key()
    if "://" in url or r.ident:                 # (a link without a scheme: the router adds https:// to Route.url)
        assert r.key() == key


def _router_links() -> list[str]:
    import test_router as TR

    urls = [c.values[0] if hasattr(c, "values") else c[0] for c in TR.CASES] + [c[0] for c in TR.TAB_CASES]
    return [u for u in urls if u] + [u for u, _ in GOLDEN]


def test_every_router_test_link_keeps_its_v011_key_unless_it_names_a_bili_list():
    changed = []
    for url in _router_links():
        r = classify(url)
        if r.platform == Platform.YOUTUBE:
            continue                    # (v0.14: a platform of its own, keys keep the id's case; test_route_table_v014)
        if r.list_id:
            assert r.platform.value == "bilibili" and r.kind.value == "collection"
            assert r.legacy_key() == v011_sub_key(url) and sub_key(url) == r.key() != r.legacy_key()
            changed.append(url)
        else:
            old = v011_sub_key(url)
            assert r.key() == old, url
            assert sub_key(url) == _url_key(url) == v018_runtime_key(url, old), url
    assert len(changed) == 4, changed            # the four B站 list links of test_router.CASES


# (link, list id) -- read the way BilibiliEngine.run reads the link
BILI_LISTS = [
    ("https://space.bilibili.com/528182630/lists/111111?type=season", "season:111111"),
    ("https://space.bilibili.com/528182630/lists/111111", "season:111111"),                   # engine default
    ("https://space.bilibili.com/528182630/lists/111111?type=series", "series:111111"),
    ("https://space.bilibili.com/528182630/channel/collectiondetail?sid=111111", "season:111111"),
    ("https://space.bilibili.com/528182630/channel/seriesdetail?sid=333333", "series:333333"),
    ("https://space.bilibili.com/528182630/favlist?fid=444444", "fav:444444"),
    ("https://space.bilibili.com/528182630/favlist?fid=444444&ftype=create", "fav:444444"),
    ("https://space.bilibili.com/528182630?fid=444444", "fav:444444"),
    ("https://www.bilibili.com/list/528182630?sid=555555&desc=1&oid=113&bvid=BV1xx411c7mD", "list:555555"),
    ("https://www.bilibili.com/medialist/play/528182630?business=space_series&business_id=333333&desc=1",
     "series:333333"),
    ("https://www.bilibili.com/medialist/play/528182630?business=space_collection&business_id=111111",
     "season:111111"),
    # no list id in the link: the key of v0.11
    ("https://space.bilibili.com/528182630/favlist", ""),
    ("https://space.bilibili.com/528182630/channel/index", ""),
    ("https://space.bilibili.com/528182630/lists", ""),
    ("https://www.bilibili.com/list/528182630", ""),
]


@pytest.mark.parametrize("url,list_id", BILI_LISTS, ids=[b[0][8:80] for b in BILI_LISTS])
def test_bili_list_links_keep_the_mid_and_key_by_their_list(url, list_id):
    r = classify(url)
    assert (r.platform.value, r.kind.value, r.ident, r.list_id) == ("bilibili", "collection", "528182630", list_id)
    old = "bilibili:collection:528182630"
    assert r.legacy_key() == old == v011_sub_key(url)
    want = f"{old}:{list_id}" if list_id else old
    assert r.key() == sub_key(url) == _url_key(url) == want


def test_four_lists_of_one_up_are_four_subscriptions(og_tmp):
    """(a v0.12 planning probe) v0.11 kept 1 subscription and called the other 3 「已存在」."""
    links = ["https://space.bilibili.com/528182630/lists/111111?type=season",
             "https://space.bilibili.com/528182630/lists/222222?type=season",
             "https://space.bilibili.com/528182630/channel/seriesdetail?sid=333333",
             "https://space.bilibili.com/528182630/favlist?fid=444444"]
    store = SubscriptionStore(og_tmp / "subs.json")
    subs = []
    for u in links:
        sub, created = store.add(u)
        assert created, u
        subs.append(sub)
    assert len(store.items) == 4 and len({s.key for s in subs}) == 4 and len({_url_key(u) for u in links}) == 4
    assert all(store.find(u) is s for u, s in zip(links, subs, strict=True))
    # ident (and with it the name and the task file name) stays the mid
    assert {(s.ident, s.name, s.platform, s.kind) for s in subs} == {
        ("528182630", "528182630", "bilibili", "collection")}
    assert {classify(u).legacy_key() for u in links} == {"bilibili:collection:528182630"}
    # a season and a series with the same number are two lists
    assert sub_key("https://space.bilibili.com/1/lists/7?type=season") != sub_key(
        "https://space.bilibili.com/1/lists/7?type=series")
    # the same list in both link styles is one subscription
    assert store.add("https://space.bilibili.com/528182630/channel/collectiondetail?sid=111111") == (subs[0], False)
    # other links of the same UP主: the profile and the 抖音 collections are untouched
    assert sub_key("https://space.bilibili.com/528182630") == "bilibili:profile:528182630"
    assert sub_key("https://www.douyin.com/collection/7300000000000000001") != sub_key(
        "https://www.douyin.com/collection/7300000000000000002")


def test_a_stored_v011_list_subscription_gets_its_new_key_at_load(og_tmp):
    """subscriptions.json stores no key: it is recomputed from the stored link (G4 migrates new_src)."""
    f = og_tmp / "subs.json"
    old = {"url": "https://space.bilibili.com/528182630/lists/111111?type=season", "platform": "bilibili",
           "ident": "528182630", "name": "某UP / 合集A", "kind": "collection", "added": 1.0, "last_run": 2.0}
    f.write_text(json.dumps([old], ensure_ascii=False), "utf-8")
    store = SubscriptionStore.load(f)
    sub = store.items[0]
    assert sub.key == "bilibili:collection:528182630:season:111111"
    assert classify(sub.url).legacy_key() == "bilibili:collection:528182630"     # what library new_src holds
    assert store.find("https://space.bilibili.com/528182630/lists/222222?type=season") is None
    assert "key" not in json.loads(f.read_text("utf-8"))[0]


def test_route_key_without_platform_or_ident_is_the_link():
    assert Route("https://x.com/home/", Platform.X, LinkKind.UNKNOWN).key() == "https://x.com/home"
    r = Route("https://Example.com/A/", Platform.UNKNOWN, LinkKind.UNKNOWN, "a", list_id="season:1")
    assert r.key() == r.legacy_key() == "https://example.com/a"
    assert Route("https://x.com/a", Platform.X, LinkKind.PROFILE, "a") == \
        Route("https://x.com/a", Platform.X, LinkKind.PROFILE, "a", "", "")


# ====================================================================== C2: the stubs
NAMES = ["叨叨冯聊音乐", "NASA", "a/b:c*d?", "con", "名字. ", "x" * 80, "", "  spaced   name  ", "\u200b零宽"]


@pytest.mark.parametrize("name", NAMES, ids=range(len(NAMES)))
def test_author_folder_stub_is_the_v011_user_dir(og_tmp, name):
    for platform, account in (("bilibili", "528182630"), ("douyin", "MS4wLjABAAAAtest"), ("weibo", ""),
                              ("x", "")):
        spec = TEP.spec_for(platform, "u", og_tmp)
        want = v011_user_dir(spec, name)
        assert accounts.author_folder(spec, name, account) == want and want.is_dir()
        assert user_dir(spec, name, account=account) == want and user_dir(spec, name) == want
        assert str(user_dir(spec, name, account, True)) == str(want)
        assert user_dir(spec, name, account=account, create=False) == want


def test_create_false_never_creates_and_gives_none_for_a_missing_folder(og_tmp):
    spec = TEP.spec_for("bilibili", "u", og_tmp)
    assert user_dir(spec, "某UP", account="1", create=False) is None
    assert accounts.author_folder(spec, "某UP", "1", create=False) is None
    assert not (og_tmp / "bilibili").exists()
    (og_tmp / "bilibili" / "某UP").mkdir(parents=True)
    assert user_dir(spec, "某UP", account="1", create=False) == og_tmp / "bilibili" / "某UP"
    (og_tmp / "bilibili" / "文件").write_bytes(b"x")                 # a file of that name is no folder
    assert user_dir(spec, "文件", account="1", create=False) is None
    parent = og_tmp / "bilibili" / "某UP"
    assert accounts.list_folder(spec, parent, "合集_标题", "season:1", create=False) is None
    assert not (parent / "合集_标题").exists()
    (parent / "合集_标题").mkdir()
    assert accounts.list_folder(spec, parent, "合集_标题", "season:1", create=False) == parent / "合集_标题"


def test_list_folder_stub_is_the_v011_sub_folder(og_tmp):
    spec = TEP.spec_for("bilibili", "u", og_tmp)
    parent = user_dir(spec, "某UP", account="1")
    long_title = "很长的合集标题" * 10
    for label, list_id, limit in (("合集_" + long_title, "season:1", 50), ("列表_a/b", "series:2", 50),
                                  ("收藏_默认收藏夹", "fav:3", 50), (long_title, "7300000000000000001", 40)):
        want = parent / safe_name(label, limit)
        got = accounts.list_folder(spec, parent, label, list_id=list_id, limit=limit)
        assert got == want and want.is_dir(), label
    assert accounts.list_folder(spec, parent, "合集_x") == parent / safe_name("合集_x", 50)       # default limit 50
    assert accounts.list_folder(spec, None, "合集_x", "season:1") is None
    assert accounts.list_folder(spec, None, "合集_x", "season:1", create=False) is None


@pytest.mark.parametrize("how", ["spec", "process"])
def test_a_dry_run_creates_no_folder(og_tmp, monkeypatch, how):
    if how == "spec":
        spec = TEP.spec_for("douyin", "u", og_tmp, dry_run=True)
    else:
        spec = TEP.spec_for("douyin", "u", og_tmp)
        monkeypatch.setattr(base, "DRY_RUN", True)       # (worker.run_worker: set_dry_run)
    folder = user_dir(spec, "作者", account="MS4wLjABAAAAtest")
    assert folder == og_tmp / "douyin" / "作者" and not folder.exists()
    assert accounts.list_folder(spec, folder, "合集A", "9", limit=40) == folder / "合集A"
    assert user_dir(spec, "作者", account="x", create=False) is None
    assert not (og_tmp / "douyin").exists()


# ====================================================================== C2: every engine call shape
@pytest.fixture
def spy(monkeypatch):
    """Every ``author_folder`` / ``list_folder`` call as the engines make it (the stubs still run)."""
    calls: dict[str, list] = {"author": [], "list": []}
    real_author, real_list = accounts.author_folder, accounts.list_folder

    def author(spec, user, account="", create=True):
        calls["author"].append((str(user), account, create))
        return real_author(spec, user, account, create)

    def lst(spec, parent, label, list_id="", create=True, limit=50, owns=None):
        calls["list"].append((parent, label, list_id, create, limit))
        return real_list(spec, parent, label, list_id, create, limit, owns=owns)

    monkeypatch.setattr(accounts, "author_folder", author)
    for mod in (accounts, BLE, DYE):
        monkeypatch.setattr(mod, "list_folder", lst)
    return calls


BILI_UP = "https://space.bilibili.com/528182630"
UP_NAME = "叨叨冯聊音乐"                       # tests/fixtures/bilibili/card.json (mid 528182630)


def test_bili_single_video_folder_passes_the_owner_mid(bl, og_tmp, spy):
    eng, spec, em, grabs = bl(og_tmp, "https://www.bilibili.com/video/BV1wP4y1P72h")
    eng.run(spec, em)
    folder = og_tmp / "bilibili" / UP_NAME
    assert folder == v011_user_dir(spec, UP_NAME) and (folder / BLE.DONE_FILE).exists()
    assert spy["author"] == [(UP_NAME, "528182630", True)]


def test_bili_profile_folder_and_incremental_lookup_pass_the_mid(bl, og_tmp, spy):
    arch = TEP.load("bilibili", "space_archives_page1")["archives"]
    eng, spec, em, grabs = bl(og_tmp, BILI_UP, kind="profile", stop_on_existing=2)
    eng.run(spec, em)
    folder = og_tmp / "bilibili" / UP_NAME
    # first run: no folder yet -> no incremental lookup result (v0.11: the folder did not exist either)
    assert spy["author"] == [(UP_NAME, "528182630", False), (UP_NAME, "528182630", True)]
    assert folder == v011_user_dir(spec, UP_NAME) and len(grabs) == len(arch)
    for a in arch:
        (folder / f"{BLE._date(a['pubdate'])}_{a['bvid']}_x.mp4").write_bytes(b"x")
    spy["author"].clear()
    eng, spec, em, grabs = bl(og_tmp, BILI_UP, kind="profile", stop_on_existing=2)
    eng.run(spec, em)
    assert grabs == [] and "停止获取更早的投稿" in em.text(), "the listing is cut in the existing folder"
    assert spy["author"] == [(UP_NAME, "528182630", False), (UP_NAME, "528182630", True)]


def test_bili_profile_without_the_name_looks_up_the_folder_by_mid(bl, og_tmp, spy):
    """card() refused (-412) and the uploads from recArchivesByKeywords (no author): v0.11 never stopped early
    then (name == mid).  Now the lookup by the mid decides: the stub finds a folder named by the mid only."""
    arch = TEP.load("bilibili", "space_archives_page1")["archives"]
    eng, spec, em, grabs = bl(og_tmp, BILI_UP, kind="profile", stop_on_existing=2,
                              sess=TEP.bl_session(card_code=-412))
    eng.run(spec, em)
    folder = og_tmp / "bilibili" / "528182630"
    assert spy["author"] == [("528182630", "528182630", False), ("528182630", "528182630", True)]
    assert folder.is_dir() and len(grabs) == len(arch) and "停止获取更早的投稿" not in em.text()
    for a in arch:
        (folder / f"{BLE._date(a['pubdate'])}_{a['bvid']}_x.mp4").write_bytes(b"x")
    eng, spec, em, grabs = bl(og_tmp, BILI_UP, kind="profile", stop_on_existing=2,
                              sess=TEP.bl_session(card_code=-412))
    eng.run(spec, em)
    assert grabs == [] and "停止获取更早的投稿" in em.text()


def _bili_list_session():
    arch = TEP.load("bilibili", "space_archives_page1")["archives"][:2]
    arcs = [{"bvid": a["bvid"], "title": a["title"], "pubdate": a["pubdate"], "pic": a["pic"]} for a in arch]
    s = TEP.bl_session()
    s.route("/x/polymer/web-space/seasons_archives_list", FakeResponse(200, body={"code": 0, "data": {
        "meta": {"title": "合集标题"}, "archives": arcs, "page": {"total": len(arcs)}}}))
    s.route("/x/series/series", FakeResponse(200, body={"code": 0, "data": {"meta": {"name": "列表标题"}}}))
    s.route("/x/series/archives", FakeResponse(200, body={"code": 0, "data": {
        "archives": arcs, "page": {"total": len(arcs)}}}))
    s.route("/x/v3/fav/resource/list", FakeResponse(200, body={"code": 0, "data": {
        "info": {"title": "收藏标题", "upper": {"name": "收藏者", "mid": 777}, "media_count": len(arcs)},
        "medias": [{"type": 2, "bvid": a["bvid"], "title": a["title"], "pubtime": a["pubdate"], "cover": a["pic"]}
                   for a in arch], "has_more": False}}))
    return s


@pytest.mark.parametrize("url,author,account,label,list_id", [
    ("https://space.bilibili.com/528182630/lists/111?type=season", UP_NAME, "528182630", "合集_合集标题", "season:111"),
    ("https://space.bilibili.com/528182630/channel/seriesdetail?sid=222", UP_NAME, "528182630", "列表_列表标题",
     "series:222"),
    ("https://space.bilibili.com/777/favlist?fid=444", "收藏者", "777", "收藏_收藏标题", "fav:444"),
    ("https://www.bilibili.com/medialist/detail/ml444", "收藏者", "777", "收藏_收藏标题", "fav:444"),
])
def test_bili_list_folders_pass_the_mid_and_the_list_id(bl, og_tmp, spy, url, author, account, label, list_id):
    eng, spec, em, grabs = bl(og_tmp, url, sess=_bili_list_session(), kind="collection")
    eng.run(spec, em)
    parent = v011_user_dir(spec, author)
    folder = parent / safe_name(label, 50)                      # v0.11: user_dir(...) / safe_name(label, 50)
    assert len(grabs) == 2 and folder.is_dir() and (folder / BLE.DONE_FILE).exists()
    assert spy["author"] == [(author, account, True)]
    assert spy["list"] == [(parent, label, list_id, True, 50)]
    # (the same link classified: the key carries the same list id)
    if "space." in url:
        assert classify(url).list_id == list_id


def test_bili_list_dry_run_creates_no_folder(bl, og_tmp, spy, monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", True)
    eng, spec, em, grabs = bl(og_tmp, "https://space.bilibili.com/528182630/lists/111?type=season",
                              sess=_bili_list_session(), kind="collection", dry_run=True)
    eng.run(spec, em)
    assert len(grabs) == 2 and spy["list"] and not (og_tmp / "bilibili").exists()


def test_douyin_single_work_folder_passes_the_sec_uid(dy, og_tmp, spy):
    aw = TEP.load("douyin", "aweme_detail")
    eng, spec, em, _ = dy(og_tmp, f"https://www.douyin.com/note/{aw['aweme_id']}")
    eng.run(spec, em)
    nick, sec = aw["author"]["nickname"], aw["author"]["sec_uid"]
    assert spy["author"] == [(nick, sec, True)]
    dl = TEP.FakeDownloader.instances[-1]
    assert dl.files and {p.parent for _, p, _ in dl.files} == {v011_user_dir(spec, nick)}


class _NoNicknameCl(TDS.FakeCl):
    """The profile info answers without a nickname (the folder is named from the first page)."""

    def get_json(self, path, params, timeout=0, retries=3):
        if path.endswith("/user/profile/other/"):
            self.api_calls.append(path)
            return {"user": {}}
        return super().get_json(path, params, timeout, retries)


@pytest.mark.parametrize("cl_type", [TDS.FakeCl, _NoNicknameCl], ids=["nickname", "first-page"])
def test_douyin_profile_folder_passes_the_sec_uid(og_tmp, spy, cl_type):
    cl = cl_type([{"aweme_list": [TDS.aw(i) for i in range(3)], "has_more": 0, "max_cursor": 0}], total=3)
    eng, em, queued = TDS.make_engine(og_tmp, cl)
    eng._profile(TDS.SEC)
    assert queued == ["1000", "1001", "1002"]
    assert spy["author"] == [("测试用户", TDS.SEC, True)]
    folder = og_tmp / "douyin" / "测试用户"
    assert folder == v011_user_dir(eng.spec, "测试用户") and folder.is_dir()


def test_douyin_profile_without_any_name_uses_the_sec_uid_as_name_and_id(og_tmp, spy):
    items = [dict(TDS.aw(i), author={"sec_uid": TDS.SEC}) for i in range(2)]
    eng, em, queued = TDS.make_engine(og_tmp, _NoNicknameCl([{"aweme_list": items, "has_more": 0}], total=2))
    eng._profile(TDS.SEC)
    assert spy["author"] == [(TDS.SEC, TDS.SEC, True)] and (og_tmp / "douyin" / TDS.SEC).is_dir()


def test_douyin_mix_folder_passes_the_sec_uid_and_the_mix_id(og_tmp, spy):
    long_title = "很长很长的合集标题" * 6                       # cut at 40 like v0.11's safe_name(mix, 40)
    for mix, mix_id in (("合集A", "9"), (long_title, "7300000000000000001")):
        spy["author"].clear()
        spy["list"].clear()
        eps = [dict(TDS.aw(i), mix_info={"mix_name": mix, "mix_id": mix_id, "statis": {"updated_to_episode": 3}})
               for i in range(3)]
        eng, em, queued = TDS.make_engine(og_tmp, TDS.FakeCl([{"aweme_list": eps, "has_more": 0, "cursor": 0}],
                                                             total=None))
        eng._mix(mix_id)
        parent = v011_user_dir(eng.spec, "测试用户")
        assert spy["author"] == [("测试用户", TDS.SEC, True)]
        assert spy["list"] == [(parent, mix, mix_id, True, 40)]
        assert len(queued) == 3 and (parent / safe_name(mix, 40)).is_dir()


@pytest.mark.parametrize("account", [TDS.SEC, ""], ids=["threaded", "from-the-work"])
def test_douyin_scroll_folder_passes_the_sec_uid(og_tmp, spy, account):
    br = TDS.FakeScrollBrowser([{"items": [TDS.aw(0)], "has_more": False, "end": True}])
    eng, em, queued = TDS.make_engine(og_tmp, TDS.FakeCl([], total=None, browser=br))
    ls = DYE._Listing(None, ExistingStreak(0, em))
    outcome = eng._scroll_more(f"https://www.douyin.com/user/{TDS.SEC}", "user", None, ls, None, account=account)
    assert outcome == "end" and queued == ["1000"]
    assert spy["author"] == [("测试用户", TDS.SEC, True)]


def test_weibo_folders_pass_the_uid(wb, og_tmp, spy):
    eng, spec, em, _ = wb(og_tmp, "https://weibo.com/u/2803301701", "profile")
    eng.run(spec, em)
    assert spy["author"] == [("人民日报", "2803301701", True)]
    dl = TEP.FakeDownloader.instances[-1]
    assert dl.files and {p.parent for _, p, _ in dl.files} == {v011_user_dir(spec, "人民日报")}
    spy["author"].clear()
    show = TEP.load("weibo", "status_show")
    eng, spec, em, _ = wb(og_tmp, f"https://weibo.com/2803301701/{show['mblogid']}", "single")
    eng.run(spec, em)
    assert spy["author"] == [("人民日报", "2803301701", True)]
    dl = TEP.FakeDownloader.instances[-1]
    assert dl.files and {p.parent for _, p, _ in dl.files} == {v011_user_dir(spec, "人民日报")}


def test_xiaohongshu_folders_pass_the_user_id(run, og_tmp, spy):
    folder = og_tmp / "xiaohongshu" / "呆猫八条"
    em, err, _, _ = run(TXE.note_url(TXE.IMG_ID), TXE.pages(h5=TXE.load("h5_note_images")))
    assert err is None, err
    assert spy["author"] == [("呆猫八条", TXE.USER, True)]
    assert em.files and {Path(p).parent for _, p, _ in em.files} == {folder}
    spy["author"].clear()
    st, notes = TXE.open_profile(2)
    em, err, _, _ = run(TXE.PROFILE_URL, TXE.pages(profile=st, notes=notes), logged_in=True, captions=False)
    assert err is None, err
    assert spy["author"] == [("呆猫八条", TXE.USER, True)]
    assert len(em.names()) == 4 and {Path(p).parent for _, p, _ in em.files} == {folder}


# ====================================================================== C2: TaskSpec.folder_hint
def test_folder_hint_round_trips_and_old_files_load():
    spec = TaskSpec(url="https://space.bilibili.com/1/lists/2?type=season", platform="bilibili",
                    kind="collection", out_dir="D:/dl", options=TaskOptions(max_items=3), folder_hint="某UP / 合集A")
    again = TaskSpec.from_json(spec.to_json())                       # the worker pipe (worker_proc)
    assert again == spec and again.folder_hint == "某UP / 合集A"
    st = TaskState.from_dict(json.loads(json.dumps(TaskState(spec).to_dict(), ensure_ascii=False)))   # tasks.json
    assert st.spec == spec and st.spec.folder_hint == "某UP / 合集A"
    # a tasks.json of v0.11 (no folder_hint) / a hand-edited value
    old = json.loads(spec.to_json())
    del old["folder_hint"]
    assert TaskSpec.from_dict(old).folder_hint == "" and TaskSpec.from_dict(old).options.max_items == 3
    assert TaskSpec(url="u", platform="x", kind="profile", out_dir=".").folder_hint == ""
    assert TaskSpec.from_dict(dict(old, folder_hint=None)).folder_hint == ""
    assert TaskSpec.from_dict(dict(old, folder_hint=5)).folder_hint == "5"
    assert TaskSpec.from_dict(dict(old, future_field=1, folder_hint="作者")).folder_hint == "作者"
