"""v0.14 contract C1: the YouTube and magnet link table (core/router.py), offline.

Every YouTube shape the plan names (watch / youtu.be / shorts / live / embed / nocookie / m. / music. / kids, &list=
singles, @handle with percent-encoding and case, channel/UC, c/, user/, a bare /name, every channel tab, every
refusal, PL / OLAK5uy_ / UU playlists, RD mixes, WL / LL / LM) and every magnet shape (hex upper / lower, base32,
btmh, both, tr / dn with 【】, invalid hashes, the same torrent through other trackers) is pinned: the route
(platform, kind, ident, tab, section, Route.url), the identity (``Route.key`` = ``legacy_key`` = ``sub_key`` =
``_url_key``), ``subscribe_problem``, the worker's refusal before any engine starts (``worker.tab_error``, also through
``run_worker``) and ``extract_urls`` on pasted texts.  Every other link routes as in v0.13 (tests/test_v014_pins.py).

The groups read this table, they do not change the router: G1 relies on ``Route.section`` ('' = the whole channel:
videos + Shorts + live replays; videos / shorts / streams = that tab only, never part of the key) and on
``Route.url`` (the www link: watch?v=<id> without list / si / t for a video, playlist?list=<id> for a list, the
channel page with its tab); G2 / G3 on the bt route (ident = ``torrent_meta`` ident, key ``bt:single:<ident>``).
"""
from __future__ import annotations

import base64
import hashlib
import io

import pytest

from cozone.core import platforms as PF
from cozone.core import subscriptions as SUBS
from cozone.core import torrent_meta as TM
from cozone.core import worker
from cozone.core.bt_policy import BT_REMOVED_MESSAGE
from cozone.core.events import Emitter, parse_line
from cozone.core.models import LinkKind, Platform, TaskSpec
from cozone.core.router import classify, extract_urls, unsupported_tab
from cozone.core.task_state import _url_key

S, P, C, U = "single", "profile", "collection", "unknown"
V, V2 = "dQw4w9WgXcQ", "aBcD_eFg-12"
PL, UU, UC = "PLBB231211A4F62143", "UUXuqSBlHAE6Xw-yeJA0Tunw", "UCXuqSBlHAE6Xw-yeJA0Tunw"
OLAK = "OLAK5uy_m4xAFdmMC5rX3Ji3g93pQe3hqLZw_9LhM"
WATCH = "https://www.youtube.com/watch?v={}"
LIST = "https://www.youtube.com/playlist?list={}"
ROOT = "https://www.youtube.com/"
H = "c12fe1c06bba254a9dc9f519b335aa7c1367a88a"


@pytest.fixture(autouse=True)
def _bt_gate_closed():
    """v0.44: the worker's BT refusal pinned here is the gate-closed behaviour; the default gate is open now."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(False)
    yield
    bt_policy.override_bt_enabled(None)
B32 = base64.b32encode(bytes.fromhex(H)).decode()                   # YEX6DQDLXISUVHOJ6UM3GNNKPQJWPKEK
MH = "1220" + hashlib.sha256(b"omnigrab v0.14").hexdigest()        # a v2 multihash
MI = "m" + MH[4:]                                                    # its ident
SAME = "<the link>"                                                  # Route.url: the link as pasted (https:// added)

SINGLE = "单个作品不能订阅，请分享作者主页"
NOT = "不是主页或合集链接"
BT_SUB = "磁力链接 / 种子不能订阅"
SUB_TAB = "暂不支持订阅「{tab}」列表，只能订阅作品页"
TAB_LIST = "暂不支持下载 YouTube 的「{tab}」列表，未下载任何内容（要下载该用户自己发布的作品，请粘贴主页链接）"
TAB_PAGE = "暂不支持下载 YouTube 的「{tab}」，未下载任何内容（请粘贴视频、频道或播放列表的链接）"
TAB_LIVE = "暂不支持下载 YouTube 的「直播」，未下载任何内容（要下载该用户自己发布的作品，请粘贴主页链接）"
TAB_PLAYLISTS = ("暂不支持下载 YouTube 频道的「播放列表页」，未下载任何内容（请粘贴单个播放列表的链接，"
                 "或者频道主页链接）")
BAD_MAGNET = "无效的磁力链接（没有有效的哈希），未下载任何内容"

# (link, platform, kind, ident, tab, section, Route.url)
YOUTUBE = [
    # ---- videos: SINGLE, the canonical watch link (no list / si / t)
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube", S, V, "", "", WATCH.format(V)),
    ("https://youtube.com/watch?v=dQw4w9WgXcQ&t=42s", "youtube", S, V, "", "", WATCH.format(V)),
    ("https://m.youtube.com/watch?v=dQw4w9WgXcQ&feature=share", "youtube", S, V, "", "", WATCH.format(V)),
    ("https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=RDAMVMdQw4w9WgXcQ", "youtube", S, V, "", "", WATCH.format(V)),
    ("https://www.youtubekids.com/watch?v=dQw4w9WgXcQ", "youtube", S, V, "", "", WATCH.format(V)),
    ("https://youtu.be/dQw4w9WgXcQ", "youtube", S, V, "", "", WATCH.format(V)),
    ("https://youtu.be/dQw4w9WgXcQ?si=abcdEFGH1234&t=30", "youtube", S, V, "", "", WATCH.format(V)),
    ("https://youtu.be/dQw4w9WgXcQ?list=PLBB231211A4F62143", "youtube", S, V, "", "", WATCH.format(V)),
    ("youtu.be/dQw4w9WgXcQ", "youtube", S, V, "", "", WATCH.format(V)),
    ("https://www.youtube.com/shorts/aBcD_eFg-12", "youtube", S, V2, "", "", WATCH.format(V2)),
    ("https://www.youtube.com/shorts/aBcD_eFg-12?feature=share", "youtube", S, V2, "", "", WATCH.format(V2)),
    ("https://www.youtube.com/live/aBcD_eFg-12?si=Q1w2", "youtube", S, V2, "", "", WATCH.format(V2)),
    ("https://www.youtube.com/embed/dQw4w9WgXcQ?start=10", "youtube", S, V, "", "", WATCH.format(V)),
    ("https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ", "youtube", S, V, "", "", WATCH.format(V)),
    ("https://www.youtube.com/v/dQw4w9WgXcQ", "youtube", S, V, "", "", WATCH.format(V)),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLBB231211A4F62143&index=3", "youtube", S, V, "", "",
     WATCH.format(V)),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=RDdQw4w9WgXcQ&start_radio=1", "youtube", S, V, "", "",
     WATCH.format(V)),
    ("https://www.youtube.com/watch?feature=share&v=dQw4w9WgXcQ", "youtube", S, V, "", "", WATCH.format(V)),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ#t=1m", "youtube", S, V, "", "", WATCH.format(V)),
    ("https://www.youtube.com/watch?v=DQW4W9WGXCQ", "youtube", S, "DQW4W9WGXCQ", "", "", WATCH.format("DQW4W9WGXCQ")),
    ("https://www.youtube.com/watch?v=short", "youtube", U, "", "", "", SAME),
    ("https://youtu.be/", "youtube", U, "", "", "", SAME),
    # ---- channels: PROFILE; section '' = the whole channel; the www link of that page
    ("https://www.youtube.com/@LinusTechTips", "youtube", P, "@linustechtips", "", "", ROOT + "@LinusTechTips"),
    ("https://m.youtube.com/@LinusTechTips/videos?app=desktop", "youtube", P, "@linustechtips", "", "videos",
     ROOT + "@LinusTechTips/videos"),
    ("https://www.youtube.com/@LinusTechTips/shorts", "youtube", P, "@linustechtips", "", "shorts",
     ROOT + "@LinusTechTips/shorts"),
    ("https://www.youtube.com/@LinusTechTips/streams", "youtube", P, "@linustechtips", "", "streams",
     ROOT + "@LinusTechTips/streams"),
    ("https://www.youtube.com/@LinusTechTips/featured", "youtube", P, "@linustechtips", "", "",
     ROOT + "@LinusTechTips"),
    ("https://www.youtube.com/@LinusTechTips/about", "youtube", P, "@linustechtips", "", "", ROOT + "@LinusTechTips"),
    ("https://www.youtube.com/@LinusTechTips/no-such-tab", "youtube", P, "@linustechtips", "", "",
     ROOT + "@LinusTechTips"),
    ("https://www.youtube.com/@linustechtips?si=x", "youtube", P, "@linustechtips", "", "", ROOT + "@linustechtips"),
    ("https://www.youtube.com/%40LinusTechTips", "youtube", P, "@linustechtips", "", "", ROOT + "%40LinusTechTips"),
    ("https://www.youtube.com/@%E6%97%A5%E6%9C%AC%E8%AA%9E", "youtube", P, "@日本語", "", "",
     ROOT + "@%E6%97%A5%E6%9C%AC%E8%AA%9E"),
    ("https://www.youtube.com/@日本語/videos", "youtube", P, "@日本語", "", "videos", ROOT + "@日本語/videos"),
    ("https://www.youtube.com/channel/UCXuqSBlHAE6Xw-yeJA0Tunw", "youtube", P, UC, "", "", ROOT + "channel/" + UC),
    ("https://www.youtube.com/channel/UCXuqSBlHAE6Xw-yeJA0Tunw/videos", "youtube", P, UC, "", "videos",
     ROOT + f"channel/{UC}/videos"),
    ("https://www.youtube.com/channel/UCXuqSBlHAE6Xw-yeJA0Tunw/streams?view=2", "youtube", P, UC, "", "streams",
     ROOT + f"channel/{UC}/streams"),
    ("https://music.youtube.com/channel/UCXuqSBlHAE6Xw-yeJA0Tunw", "youtube", P, UC, "", "", ROOT + "channel/" + UC),
    ("https://music.youtube.com/browse/UCXuqSBlHAE6Xw-yeJA0Tunw", "youtube", P, UC, "", "", ROOT + "channel/" + UC),
    ("https://www.youtube.com/c/LinusTechTips", "youtube", P, "c/linustechtips", "", "", ROOT + "c/LinusTechTips"),
    ("https://www.youtube.com/c/ИгорьКлейнер/videos", "youtube", P, "c/игорьклейнер", "", "videos",
     ROOT + "c/ИгорьКлейнер/videos"),
    ("https://www.youtube.com/user/LinusTechTips/shorts", "youtube", P, "user/linustechtips", "", "shorts",
     ROOT + "user/LinusTechTips/shorts"),
    ("https://www.youtube.com/LinusTechTips", "youtube", P, "linustechtips", "", "", ROOT + "LinusTechTips"),
    ("https://www.youtube.com/LinusTechTips/videos", "youtube", P, "linustechtips", "", "videos",
     ROOT + "LinusTechTips/videos"),
    ("youtube.com/@LinusTechTips", "youtube", P, "@linustechtips", "", "", ROOT + "@LinusTechTips"),
    # ---- channel tabs refused by name (the channel's key; the link as pasted)
    ("https://www.youtube.com/@LinusTechTips/community", "youtube", P, "@linustechtips", "社区帖子", "", SAME),
    ("https://www.youtube.com/@LinusTechTips/community?lb=UgkxAbCd", "youtube", P, "@linustechtips", "社区帖子", "",
     SAME),
    ("https://www.youtube.com/@LinusTechTips/posts", "youtube", P, "@linustechtips", "社区帖子", "", SAME),
    ("https://www.youtube.com/@LinusTechTips/live", "youtube", P, "@linustechtips", "直播", "", SAME),
    ("https://www.youtube.com/@LinusTechTips/playlists", "youtube", P, "@linustechtips", "播放列表页", "", SAME),
    ("https://www.youtube.com/@LinusTechTips/releases", "youtube", P, "@linustechtips", "发行", "", SAME),
    ("https://www.youtube.com/@LinusTechTips/podcasts", "youtube", P, "@linustechtips", "播客", "", SAME),
    ("https://www.youtube.com/@LinusTechTips/courses", "youtube", P, "@linustechtips", "课程", "", SAME),
    ("https://www.youtube.com/@LinusTechTips/store", "youtube", P, "@linustechtips", "商店", "", SAME),
    ("https://www.youtube.com/@LinusTechTips/membership", "youtube", P, "@linustechtips", "会员专享", "", SAME),
    ("https://www.youtube.com/@LinusTechTips/join", "youtube", P, "@linustechtips", "会员专享", "", SAME),
    ("https://www.youtube.com/@LinusTechTips/channels", "youtube", P, "@linustechtips", "推荐的频道", "", SAME),
    ("https://www.youtube.com/@LinusTechTips/search?query=cpu", "youtube", P, "@linustechtips", "搜索", "", SAME),
    ("https://www.youtube.com/channel/UCXuqSBlHAE6Xw-yeJA0Tunw/live", "youtube", P, UC, "直播", "", SAME),
    ("https://www.youtube.com/c/LinusTechTips/community", "youtube", P, "c/linustechtips", "社区帖子", "", SAME),
    # ---- playlists: COLLECTION by the list id (case kept)
    ("https://www.youtube.com/playlist?list=PLBB231211A4F62143", "youtube", C, PL, "", "", LIST.format(PL)),
    ("https://m.youtube.com/playlist?list=PLBB231211A4F62143&si=x", "youtube", C, PL, "", "", LIST.format(PL)),
    ("https://www.youtube.com/playlist?list=UUXuqSBlHAE6Xw-yeJA0Tunw", "youtube", C, UU, "", "", LIST.format(UU)),
    ("https://music.youtube.com/playlist?list=" + OLAK, "youtube", C, OLAK, "", "", LIST.format(OLAK)),
    ("https://www.youtube.com/watch?list=PLBB231211A4F62143", "youtube", C, PL, "", "", LIST.format(PL)),
    ("https://www.youtube.com/embed/videoseries?list=PLBB231211A4F62143", "youtube", C, PL, "", "", LIST.format(PL)),
    ("https://music.youtube.com/browse/VLPLBB231211A4F62143", "youtube", C, PL, "", "", LIST.format(PL)),
    ("https://music.youtube.com/browse/MPREb_9nqEki4ZDpp", "youtube", C, "MPREb_9nqEki4ZDpp", "", "",
     "https://music.youtube.com/browse/MPREb_9nqEki4ZDpp"),
    ("https://www.youtube.com/playlist?list=plbb231211a4f62143", "youtube", C, "plbb231211a4f62143", "", "",
     LIST.format("plbb231211a4f62143")),
    # ---- lists refused by name: mixes, the viewer's own lists
    ("https://www.youtube.com/playlist?list=RDdQw4w9WgXcQ", "youtube", C, "RDdQw4w9WgXcQ", "自动合辑", "", SAME),
    ("https://www.youtube.com/watch?list=RDMM", "youtube", C, "RDMM", "自动合辑", "", SAME),
    ("https://www.youtube.com/playlist?list=WL", "youtube", C, "WL", "稍后观看", "", SAME),
    ("https://www.youtube.com/playlist?list=LL", "youtube", C, "LL", "喜欢", "", SAME),
    ("https://music.youtube.com/playlist?list=LM", "youtube", C, "LM", "喜欢", "", SAME),
    # ---- other pages refused by name
    ("https://www.youtube.com/post/UgkxABCDEFG", "youtube", U, "", "社区帖子", "", SAME),
    ("https://www.youtube.com/clip/UgkxU2HSeGL_NvmDJ-nQJrlLwllwMDBdGZFs", "youtube", U, "", "剪辑", "", SAME),
    ("https://www.youtube.com/hashtag/cats", "youtube", U, "", "话题", "", SAME),
    ("https://www.youtube.com/results?search_query=cats", "youtube", U, "", "搜索", "", SAME),
    ("https://music.youtube.com/search?q=cats", "youtube", U, "", "搜索", "", SAME),
    ("https://www.youtube.com/", "youtube", U, "", "首页 / 动态", "", SAME),
    ("https://www.youtube.com", "youtube", U, "", "首页 / 动态", "", SAME),
    ("https://www.youtube.com/feed/subscriptions", "youtube", U, "", "首页 / 动态", "", SAME),
    ("https://www.youtube.com/feed/history", "youtube", U, "", "首页 / 动态", "", SAME),
    ("https://www.youtube.com/trending", "youtube", U, "", "首页 / 动态", "", SAME),
    ("https://music.youtube.com/", "youtube", U, "", "首页 / 动态", "", SAME),
    ("https://www.youtube.com/embed/live_stream?channel=UCXuqSBlHAE6Xw-yeJA0Tunw", "youtube", U, "", "直播", "", SAME),
    # ---- YouTube pages without a rule: the engine decides (G1)
    ("https://www.youtube.com/premium", "youtube", U, "", "", "", SAME),
    ("https://www.youtube.com/watch", "youtube", U, "", "", "", SAME),
    ("https://www.youtube.com/playlist", "youtube", U, "", "", "", SAME),
    ("https://www.youtube.com/favicon.ico", "youtube", U, "", "", "", SAME),
    ("https://www.youtube.com/@", "youtube", U, "", "", "", SAME),
    ("https://www.youtube.com/playlist?list=bad%20id", "youtube", U, "", "", "", SAME),
    # ---- not YouTube
    ("https://studio.youtube.com/channel/UCXuqSBlHAE6Xw-yeJA0Tunw/videos", "unknown", U, "", "", "", SAME),
    ("https://www.youtube.com.evil.net/watch?v=dQw4w9WgXcQ", "unknown", U, "", "", "", SAME),
    ("https://notyoutube.com/watch?v=dQw4w9WgXcQ", "unknown", U, "", "", "", SAME),
    ("https://youtu.be.evil.net/dQw4w9WgXcQ", "unknown", U, "", "", "", SAME),
]

MAGNETS = [
    # (link, ident or '' = refused)
    ("magnet:?xt=urn:btih:" + H, H),
    ("magnet:?xt=urn:btih:" + H.upper() + "&dn=Ubuntu", H),
    ("magnet:?xt=urn:btih:" + B32, H),
    ("magnet:?xt=urn:btih:" + B32.lower() + "&tr=udp%3A%2F%2Ftracker.example%3A1337%2Fannounce", H),
    ("magnet:?xt=urn:btmh:" + MH, MI),
    ("magnet:?xt=urn:btih:" + H + "&xt=urn:btmh:" + MH, H),
    ("magnet:?xt=urn:btmh:" + MH.upper() + "&xt=urn:btih:" + H.upper(), H),
    ("magnet:?xt.1=urn:btih:" + H + "&xt.2=urn:btmh:" + MH, H),
    ("magnet:?dn=【字幕组】某动画（1080p）&xt=urn:btih:" + H + "&tr=http://a.example/announce", H),
    ("magnet:?xt=urn:btih:" + H + "&tr=http://a.example/announce&tr=udp://b.example:80&ws=https://c.example/f", H),
    ("MAGNET:?XT=URN:BTIH:" + H.upper(), H),
    ("magnet:?xt=urn:btih:" + H + "，大家自取", H),
    ("magnet:?xt=urn:btih:" + H[:39], ""),
    ("magnet:?xt=urn:btih:" + H + "a", ""),
    ("magnet:?xt=urn:btih:" + B32[:31] + "1", ""),
    ("magnet:?xt=urn:btmh:1114" + "ab" * 32, ""),
    ("magnet:?dn=only-a-name&tr=udp://t.example:1", ""),
    ("magnet:?xt=urn:ed2k:31D6CFE0D16AE931B73C59D7E0C089C0", ""),
]


def _url(link: str, want: str) -> str:
    return (link if "://" in link or link.lower().startswith("magnet:") else "https://" + link) if want == SAME \
        else want


def _key(platform: str, kind: str, ident: str, url: str) -> str:
    return f"{platform}:{kind}:{ident}" if platform != "unknown" and ident else url.strip().rstrip("/").lower()


def _sub(platform: str, kind: str, ident: str, tab: str) -> str:
    if platform == "unknown":
        return "不是支持的平台链接"
    if platform == "bt":
        return BT_SUB
    if tab:
        return SUB_TAB.format(tab=tab)
    if kind == S:
        return SINGLE
    return "" if kind in (P, C) and ident else NOT


def _refused(platform: str, kind: str, tab: str):
    if not tab:
        return None
    if platform == "bt":
        return BT_REMOVED_MESSAGE  # v0.26.2: built-in BT retired; run_worker refuses every bt task with this
    if tab == "直播":
        return TAB_LIVE
    if tab == "播放列表页":
        return TAB_PLAYLISTS
    return (TAB_LIST if kind == P else TAB_PAGE).format(tab=tab)


def _expect_youtube(row) -> dict:
    link, platform, kind, ident, tab, section, url = row
    url = _url(link, url)
    return {"platform": platform, "kind": kind, "ident": ident, "tab": tab, "list_id": "", "section": section,
            "url": url, "key": _key(platform, kind, ident, url), "sub": _sub(platform, kind, ident, tab),
            "refused": _refused(platform, kind, tab)}


def _observe(link: str) -> dict:
    r = classify(link)
    err = worker.tab_error(r)
    return {"platform": r.platform.value, "kind": r.kind.value, "ident": r.ident, "tab": r.tab,
            "list_id": r.list_id, "section": r.section, "url": r.url, "key": r.key(),
            "sub": SUBS.subscribe_problem(link), "refused": None if err is None else str(err)}


def test_the_tables_are_complete():
    links = [r[0] for r in YOUTUBE] + [m[0] for m in MAGNETS]
    assert len(links) == len(set(links)) and len(YOUTUBE) >= 90 and len(MAGNETS) >= 18
    tabs = {r[4] for r in YOUTUBE if r[4]}
    assert tabs == {"社区帖子", "直播", "播放列表页", "发行", "播客", "课程", "商店", "会员专享", "推荐的频道", "搜索",
                    "自动合辑", "稍后观看", "喜欢", "剪辑", "话题", "首页 / 动态"}
    assert {r[5] for r in YOUTUBE} == {"", "videos", "shorts", "streams"}


@pytest.mark.parametrize("row", YOUTUBE, ids=[r[0].replace("https://", "")[:70] for r in YOUTUBE])
def test_youtube_link_table(row):
    link = row[0]
    want, got = _expect_youtube(row), _observe(link)
    assert got == want
    r = classify(link)
    # one identity for subscriptions, the scheduler's duplicate check and the library's 「新」 source
    if r.platform.value == "unknown":
        from cozone.core.sites import url_key
        assert SUBS.sub_key(link) == _url_key(link) == url_key(link)
        assert r.key() == r.legacy_key() == SUBS.legacy_key(link)
    else:
        assert SUBS.sub_key(link) == _url_key(link) == r.key() == r.legacy_key() == SUBS.legacy_key(link)
    assert unsupported_tab(link) == want["tab"]
    if want["ident"] and want["platform"] == "youtube":
        assert r.key() == f"youtube:{want['kind']}:{want['ident']}"         # (the ident as it is: case kept)
        # the canonical link is the same route and key
        r2 = classify(r.url)
        assert (r2.key(), r2.kind, r2.ident) == (r.key(), r.kind, r.ident)
        if not want["tab"]:
            assert (r2.url, r2.section) == (r.url, r.section)


@pytest.mark.parametrize("link,ident", MAGNETS, ids=[m[0][:70] for m in MAGNETS])
def test_magnet_table(link, ident):
    r = classify(link)
    assert r.url == link.strip() and r.platform == Platform.BT and r.list_id == "" and r.section == ""
    if ident:
        assert (r.kind, r.ident, r.tab) == (LinkKind.SINGLE, ident, "")
        assert r.key() == r.legacy_key() == f"bt:single:{ident}" == SUBS.sub_key(link) == _url_key(link)
        assert worker.tab_error(r) is None and TM.parse_magnet(link).ident == ident
    else:
        assert (r.kind, r.ident, r.tab) == (LinkKind.UNKNOWN, "", "无效的磁力链接")
        assert r.key() == link.strip().lower() == _url_key(link)
        assert str(worker.tab_error(r)) == BAD_MAGNET
    assert SUBS.subscribe_problem(link) == BT_SUB and unsupported_tab(link) == r.tab


def test_one_torrent_is_one_key_whatever_the_trackers_and_spelling():
    keys = {classify(m).key() for m, ident in MAGNETS if ident == H}
    assert keys == {"bt:single:" + H}
    assert classify("magnet:?xt=urn:btmh:" + MH).key() == "bt:single:" + MI != "bt:single:" + H


def test_youtube_keys_keep_the_case_of_ids_and_fold_names():
    k = lambda u: classify(u).key()                         # noqa: E731
    assert k(WATCH.format("aBcDeFgHiJk")) != k(WATCH.format("abcdefghijk"))
    assert k(LIST.format("PLabcdefghijklmnop")) != k(LIST.format("PLABCDEFGHIJKLMNOP"))
    assert k(ROOT + "channel/UCabcdefghijklmnopqrstuv") != k(ROOT + "channel/UCABCDEFGHIJKLMNOPQRSTUV")
    assert k(ROOT + "@LinusTechTips") == k(ROOT + "@linustechtips") == k(ROOT + "%40LinusTechTips") \
        == k("https://m.youtube.com/@LINUSTECHTIPS/videos") == k(ROOT + "@LinusTechTips/community")
    assert k(ROOT + "@%E6%97%A5%E6%9C%AC%E8%AA%9E") == k(ROOT + "@日本語")
    assert k(ROOT + "c/Foo") == k(ROOT + "c/FOO") != k(ROOT + "user/foo") != k(ROOT + "Foo") != k(ROOT + "@foo")
    # section is never part of the key: a channel is one subscription whichever tab its link opens
    assert len({k(ROOT + "@LinusTechTips" + t) for t in ("", "/videos", "/shorts", "/streams", "/featured")}) == 1


def test_subscriptions_store_the_page_of_the_link():
    """A channel's subscription keeps the tab its link opens (which tabs an update downloads); a video's playlist
    link the playlist; refused pages cannot be subscribed."""
    assert SUBS.subscription_url(ROOT + "@LinusTechTips/shorts?si=x") == ROOT + "@LinusTechTips/shorts"
    assert SUBS.subscription_url("https://music.youtube.com/playlist?list=" + OLAK) == LIST.format(OLAK)
    assert SUBS.subscribe_problem(ROOT + "@LinusTechTips/shorts") == ""
    assert SUBS.subscribe_problem(WATCH.format(V) + "&list=" + PL) == SINGLE


# ---------------------------------------------------------------- the worker refuses before any engine starts
def _run_worker(monkeypatch, url: str) -> list[dict]:
    import cozone.engines as engines

    monkeypatch.setattr(engines, "get_engine", lambda platform: pytest.fail(f"an engine was started for {url}"))
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: pytest.fail("no ffmpeg lookup for a refused link"))
    buf = io.StringIO()
    r = classify(url)                                       # (kind as the main window / --cli pass it)
    worker.run_worker(TaskSpec(url=url, platform=r.platform.value, kind=r.kind.value, out_dir="."), Emitter(buf))
    return [parse_line(line) for line in buf.getvalue().splitlines()]


REFUSED = [r for r in YOUTUBE if r[4]][::2] + [r for r in YOUTUBE if r[4] in ("直播", "播放列表页")] + \
    [(m, "bt", U, "", "无效的磁力链接", "", SAME) for m, ident in MAGNETS[-3:]]


@pytest.mark.parametrize("row", REFUSED, ids=[r[0].replace("https://", "")[:60] for r in REFUSED])
def test_the_worker_refuses_with_the_chinese_name(monkeypatch, row):
    evs = _run_worker(monkeypatch, row[0])
    err = [e for e in evs if e["t"] == "error"]
    assert len(err) == 1 and err[0]["kind"] == "unsupported" and not err[0]["need_login"]
    assert err[0]["msg"] == _refused(row[1], row[2], row[4])
    assert evs[-1] == {"t": "done", "ok": 0, "skip": 0, "fail": 0, "incomplete": False}


def test_an_unknown_link_names_youtube_and_the_added_platforms(monkeypatch):
    evs = _run_worker(monkeypatch, "https://example.com/video/1")
    err = [e for e in evs if e["t"] == "error"]
    assert [e["msg"] for e in err] == [worker.UNKNOWN_LINK] and err[0]["kind"] == "permanent"
    # v0.17 (declared: v017-unknown-link-text): the names of the platforms added since follow v0.14's, nothing else
    from tests.test_contracts_v017_platforms import V017_LINK_NAMES, declared_append, unknown_link_v017

    # v0.26.2: built-in BT retired - the unknown-link text no longer names 磁力链接 (bt excluded by key).
    v014 = ("无法识别的链接，目前支持 Instagram / X / Threads / 微博 / B站 / 抖音 / TikTok / "
            "小红书 / YouTube")
    assert worker.UNKNOWN_LINK == unknown_link_v017() and worker.UNKNOWN_LINK.startswith(v014)
    # (v0.18: and the platforms of v0.18 whose switches are on, before 其他网站)
    declared_append(v014.split(" / "), worker.UNKNOWN_LINK.split(" / "),
                    added=tuple(V017_LINK_NAMES[k] for k in PF.ADDED))


def test_the_worker_hands_youtube_links_to_the_engine_and_refuses_bt(monkeypatch):
    """YouTube reaches its engine with ``Route.url`` and the kind; v0.26.2 retired built-in BT, so a magnet is
    refused with BT_REMOVED_MESSAGE before any engine is asked (the contract's engines are stubs)."""
    import cozone.engines as engines

    seen = []

    class Engine:
        def run(self, spec, em):
            seen.append((spec.platform, spec.kind, spec.url))

    monkeypatch.setattr(engines, "get_engine", lambda platform: Engine())
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    for url in ("https://youtu.be/dQw4w9WgXcQ?si=x", "https://m.youtube.com/@LinusTechTips/shorts"):
        r = classify(url)
        worker.run_worker(TaskSpec(url=url, platform=r.platform.value, kind=r.kind.value, out_dir="."),
                          Emitter(io.StringIO()))
    youtube = [("youtube", "single", WATCH.format(V)), ("youtube", "profile", ROOT + "@LinusTechTips/shorts")]
    assert seen == youtube
    # a valid magnet is refused at the top of run_worker, never handed to an engine
    magnet = "magnet:?xt=urn:btih:" + B32 + "&dn=x"
    r = classify(magnet)
    buf = io.StringIO()
    worker.run_worker(TaskSpec(url=magnet, platform=r.platform.value, kind=r.kind.value, out_dir="."), Emitter(buf))
    err = [e for e in (parse_line(line) for line in buf.getvalue().splitlines()) if e["t"] == "error"]
    assert seen == youtube and len(err) == 1 and err[0]["kind"] == "unsupported" and err[0]["msg"] == BT_REMOVED_MESSAGE


# ---------------------------------------------------------------- extract_urls
M = "magnet:?xt=urn:btih:" + H


@pytest.mark.parametrize("text,want", [
    (f"【磁力】{M}&dn=【字幕组】某动画（1080p）&tr=udp://t.example:1337 下载", [f"{M}&dn=【字幕组】某动画（1080p）&tr=udp://t.example:1337"]),
    (f"（{M}）。", [M]),
    (f"链接：{M}，大家自取", [M]),
    (f"「{M}」", [M]),
    (f"{M}&tr=http://t.example/announce\nhttps://x.com/a/status/1", [f"{M}&tr=http://t.example/announce",
                                                                     "https://x.com/a/status/1"]),
    (f"{M}\n{M}&tr=udp://other.example:80", [M, f"{M}&tr=udp://other.example:80"]),
    ("magnet:?dn=no-hash&tr=http://t.example/announce", []),
    ("看这个youtu.be/dQw4w9WgXcQ，还有 music.youtube.com/watch?v=dQw4w9WgXcQ。",
     ["https://youtu.be/dQw4w9WgXcQ", "https://music.youtube.com/watch?v=dQw4w9WgXcQ"]),
    ("youtu.be/dQw4w9WgXcQ\nwww.youtube.com/@LinusTechTips",
     ["https://youtu.be/dQw4w9WgXcQ", "https://www.youtube.com/@LinusTechTips"]),
    ("https://youtu.be/dQw4w9WgXcQ?si=x【分享】", ["https://youtu.be/dQw4w9WgXcQ?si=x"]),
    # (v0.17, declared v017-link-ends: a magnet link glued to what stands before it is split off and found; a host
    # that only ends in youtu.be is still no bare YouTube link)
    ("foo.youtu.be/x xmagnet:?xt=urn:btih:" + H, [M]),
    ("foo.youtu.be/x notmagnet:xt=urn:btih:" + H, []),
    (f"B站 https://www.bilibili.com/video/BV1xx411c7mD 和 {M} 和 youtu.be/{V2}",
     ["https://www.bilibili.com/video/BV1xx411c7mD", M, f"https://youtu.be/{V2}"]),
])
def test_extract_urls_finds_magnets_and_bare_youtube_links(text, want):
    assert extract_urls(text) == want
    for u in want:
        assert classify(u).platform != Platform.UNKNOWN
