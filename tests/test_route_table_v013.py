"""v0.13 contract C1: the link table (core/router.py), offline.

Every link shape of the v0.13 content scout (112 shapes a user may paste) is pinned: the route (platform, kind,
ident, ``tab``, ``list_id``, ``section``, ``Route.url``), the worker's refusal before any engine starts
(``core.worker.tab_error``, the 「暂不支持下载…」 text), ``subscriptions.subscribe_problem``, the identity
(``sub_key`` = ``Route.key`` = the scheduler's ``task_state._url_key``) and the link a subscription stores
(``subscriptions.subscription_url``).

``V012`` lists what 69745f2 (v0.12.0) gave for the 22 shapes v0.13 changes.  When git and that commit are at hand, a
child process imports its ``git archive`` (tests/tools/behaviour_diff.tree_for_ref) and classifies the whole table:
nothing else may differ.

The router is frozen after this step; G1 relies on ``Route.section`` (B站 图文 / 动态 page) and on m.bilibili.com
links reaching the engine as their www / space link (``test_bili_routes_for_the_engine``).
"""
from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from cozone.core import subscriptions as SUBS
from cozone.core import worker
from cozone.core.events import Emitter, parse_line
from cozone.core.models import LinkKind, Platform, TaskSpec
from cozone.core.router import Route, classify, unsupported_tab
from cozone.core.task_state import _url_key
from tools.archive_package import package_at

P, S, C, U = "profile", "single", "collection", "unknown"
K, URL = "<platform>:<kind>:<ident>", "<the link>"            # key shorthands, see expected_key
OK, SINGLE, NOT, TAB = "", "单个作品不能订阅，请分享作者主页", "不是主页或合集链接", "<tab>"
SUB_TAB = "暂不支持订阅「{tab}」列表，只能订阅作品页"
REFUSED = "暂不支持下载{label}的「{tab}」列表，未下载任何内容（要下载该用户自己发布的作品，请粘贴主页链接）"
# (v0.13 final review: the two refused links that are no list say so)
REFUSED_NO_LIST = {
    "直播": "暂不支持下载{label}的「直播」，未下载任何内容（要下载该用户自己发布的作品，请粘贴主页链接）",
    "我的主页": ("暂不支持下载{label}的「我的主页」链接，未下载任何内容（链接里没有账号："
                 "请粘贴自己主页的完整链接，douyin.com/user/ 后面带一串字符）")}
LABEL = {"instagram": " Instagram ", "x": " X / Twitter ", "threads": " Threads ", "weibo": "微博",
         "bilibili": "哔哩哔哩", "douyin": "抖音", "tiktok": " TikTok ", "xiaohongshu": "小红书"}

OPUS = "998134289197432852"
DY = "7123456789012345678"
XU = "5f0000000000000000000001"
XHS_U = f"www.xiaohongshu.com/user/profile/{XU}"
UP = "https://space.bilibili.com/2"

# (platform, link without https://, kind, ident, tab, key, subscribe problem[, extras])
# extras: url = Route.url when it is not the link; section / list_id; stored = what a subscription keeps
ROWS = [
    ("instagram", "www.instagram.com/nasa/saved/", P, "nasa", "", K, OK),
    ("instagram", "www.instagram.com/nasa/saved/all-posts/17900000000000000/", P, "nasa", "", K, OK),
    ("instagram", "www.instagram.com/nasa/tagged/", P, "nasa", "", K, OK),
    ("instagram", "www.instagram.com/stories/nasa/", C, "nasa", "", K, OK),
    ("instagram", "www.instagram.com/stories/highlights/17900000000000000/", C, "17900000000000000", "", K, OK),
    ("instagram", "www.instagram.com/explore/tags/cat/", U, "", "", URL, NOT),
    ("instagram", "www.instagram.com/nasa/reels/", P, "nasa", "", K, OK),
    ("instagram", "www.instagram.com/nasa/p/ABCdef123/", S, "ABCdef123", "", K, SINGLE),
    ("x", "x.com/nasa/likes", P, "nasa", "喜欢", K, TAB),
    ("x", "x.com/nasa/media", P, "nasa", "", K, OK),
    ("x", "x.com/nasa/with_replies", P, "nasa", "", K, OK),
    ("x", "x.com/nasa/highlights", P, "nasa", "精选", K, TAB),
    ("x", "x.com/nasa/articles", P, "nasa", "文章", K, TAB),
    ("x", "x.com/nasa/superfollows", P, "nasa", "超级关注", K, TAB),
    ("x", "x.com/i/bookmarks", U, "", "", URL, NOT),
    ("x", "x.com/i/lists/1234567890", C, "1234567890", "", K, OK),
    ("x", "x.com/i/communities/1234567890", U, "", "", URL, NOT),
    ("x", "x.com/hashtag/cat", U, "", "", URL, NOT),
    ("x", "x.com/search?q=cat", U, "", "", URL, NOT),
    ("x", "x.com/nasa/status/1234567890123456789/quotes", S, "1234567890123456789", "", K, SINGLE),
    ("x", "x.com/nasa/status/1234567890123456789/photo/1", S, "1234567890123456789", "", K, SINGLE),
    ("x", "x.com/nasa/status/1234567890123456789/video/1", S, "1234567890123456789", "", K, SINGLE),
    ("x", "x.com/i/article/1234567890123456789", U, "", "", URL, NOT),
    ("x", "x.com/i/broadcasts/1ABCdefGHIjkl", U, "", "", URL, NOT),
    ("x", "x.com/i/spaces/1ABCdefGHIjkl", U, "", "", URL, NOT),
    ("threads", "www.threads.com/@zuck/reposts", P, "zuck", "转发", K, TAB),
    ("threads", "www.threads.com/@zuck/replies", P, "zuck", "回复", K, TAB),
    ("threads", "www.threads.com/@zuck/media", P, "zuck", "", K, OK),
    ("threads", "www.threads.com/search?q=cat", U, "", "", URL, NOT),
    ("threads", "www.threads.com/tag/cat", U, "", "", URL, NOT),
    ("threads", "www.threads.com/@zuck/post/ABCdef123/media", S, "ABCdef123", "", K, SINGLE),
    ("weibo", "weibo.com/u/1234567890?tabtype=album", P, "1234567890", "", K, OK),
    ("weibo", "weibo.com/u/1234567890?tabtype=video", P, "1234567890", "", K, OK),
    ("weibo", "weibo.com/ttarticle/p/show?id=2309404900000000000000", U, "", "", URL, NOT),
    ("weibo", "weibo.com/p/1008087a3fa3f9e46d4e7b8b4d0a5f0e1b2c3d/super_index", U, "", "", URL, NOT),
    # (the refused 微博 pages keep the ident, hence the key, they had in v0.12)
    ("weibo", "weibo.com/fav", P, "fav", "收藏", K, TAB),
    ("weibo", "weibo.com/u/page/fav/1234567890", P, "page", "收藏", K, TAB),
    ("weibo", "weibo.com/u/page/like/1234567890", P, "page", "赞", K, TAB),
    ("weibo", "s.weibo.com/weibo?q=%E7%8C%AB", P, "weibo", "搜索", K, TAB),
    ("weibo", "weibo.com/tv/channel/1234", S, "1234", "", K, SINGLE),
    ("weibo", "weibo.com/a/hot/realtime", U, "", "", URL, NOT),
    ("weibo", "weibo.com/hot/weibo/102803", U, "", "", URL, NOT),
    ("weibo", "weibo.com/l/wblive/p/show/1022:2321324900000000000000", U, "", "", URL, NOT),
    ("weibo", "weibo.com/1234567890/album", S, "album", "", K, SINGLE),
    ("weibo", "m.weibo.cn/u/1234567890", P, "1234567890", "", K, OK),
    ("weibo", "m.weibo.cn/profile/1234567890", P, "1234567890", "", K, OK),
    ("weibo", "m.weibo.cn/detail/4900000000000000", S, "4900000000000000", "", K, SINGLE),
    ("weibo", "m.weibo.cn/status/Nabcdefgh", S, "Nabcdefgh", "", K, SINGLE),
    ("bilibili", "space.bilibili.com/2/dynamic", P, "2", "", K, OK, {"section": "dynamic", "stored": UP}),
    ("bilibili", "space.bilibili.com/2/upload/opus", P, "2", "", K, OK, {"section": "opus", "stored": UP}),
    ("bilibili", "space.bilibili.com/2/article", P, "2", "专栏", K, TAB),
    ("bilibili", "space.bilibili.com/2/upload/article", P, "2", "专栏", K, TAB),
    ("bilibili", "space.bilibili.com/2/audio", P, "2", "音频", K, TAB),
    ("bilibili", "space.bilibili.com/2/upload/audio", P, "2", "音频", K, TAB),
    ("bilibili", "space.bilibili.com/2/bangumi", P, "2", "追番", K, TAB),
    ("bilibili", "space.bilibili.com/2/favlist?fid=opus", C, "2", "图文收藏夹", K, TAB, {"list_id": "fav:opus"}),
    ("bilibili", "space.bilibili.com/2/favlist?fid=12345&ftype=create", C, "2", "", K, OK, {"list_id": "fav:12345"}),
    ("bilibili", "space.bilibili.com/2/upload/video", P, "2", "", K, OK),
    ("bilibili", "space.bilibili.com/2/lists/123?type=season", C, "2", "", K, OK, {"list_id": "season:123"}),
    ("bilibili", f"www.bilibili.com/opus/{OPUS}", S, OPUS, "", K, SINGLE),
    ("bilibili", f"t.bilibili.com/{OPUS}", S, OPUS, "", K, SINGLE),
    ("bilibili", f"m.bilibili.com/opus/{OPUS}", S, OPUS, "", K, SINGLE, {"url": f"https://www.bilibili.com/opus/{OPUS}"}),
    ("bilibili", f"m.bilibili.com/dynamic/{OPUS}", S, OPUS, "", K, SINGLE,
     {"url": f"https://www.bilibili.com/opus/{OPUS}"}),
    ("bilibili", "www.bilibili.com/read/cv12345678", U, "", "", URL, NOT),
    ("bilibili", "www.bilibili.com/read/mobile/12345678", U, "", "", URL, NOT),
    ("bilibili", "www.bilibili.com/read/readlist/rl12345", U, "", "", URL, NOT),
    ("bilibili", "www.bilibili.com/audio/au12345", U, "", "", URL, NOT),
    ("bilibili", "www.bilibili.com/audio/am12345", U, "", "", URL, NOT),
    ("bilibili", "m.bilibili.com/audio/au12345", U, "", "", URL, NOT),
    ("bilibili", "www.bilibili.com/bangumi/play/ep12345", S, "ep12345", "", K, SINGLE),
    ("bilibili", "www.bilibili.com/bangumi/media/md12345", S, "md12345", "", K, SINGLE),
    ("bilibili", "www.bilibili.com/cheese/play/ep12345", U, "", "", URL, NOT),
    ("bilibili", "www.bilibili.com/watchlater", U, "", "", URL, NOT),
    ("bilibili", "www.bilibili.com/list/watchlater", C, "watchlater", "", K, OK),          # (not changed this round)
    ("bilibili", "m.bilibili.com/space/2", P, "2", "", K, OK, {"url": UP}),
    ("bilibili", "m.bilibili.com/video/BV1xx411c7mD", S, "BV1xx411c7mD", "", K, SINGLE),
    ("bilibili", "live.bilibili.com/12345", U, "", "直播", URL, TAB),
    ("douyin", "www.douyin.com/user/MS4wLjABAAAA?showTab=like", P, "MS4wLjABAAAA", "喜欢", K, TAB),
    ("douyin", "www.douyin.com/user/MS4wLjABAAAA?showTab=favorite_collection", P, "MS4wLjABAAAA", "收藏", K, TAB),
    ("douyin", "www.douyin.com/user/self", P, "self", "我的主页", K, TAB),
    ("douyin", "www.douyin.com/user/self?showTab=post", P, "self", "我的主页", K, TAB),
    ("douyin", "www.douyin.com/user/self?showTab=favorite_collection", P, "self", "收藏", K, TAB),
    ("douyin", "www.douyin.com/user/self?showTab=like", P, "self", "喜欢", K, TAB),
    ("douyin", "www.douyin.com/user/self?showTab=record", P, "self", "我的主页", K, TAB),
    ("douyin", f"www.douyin.com/collection/{DY}", C, DY, "", K, OK),
    ("douyin", f"www.douyin.com/music/{DY}", U, "", "", URL, NOT),
    ("douyin", "www.douyin.com/hashtag/1234567890", U, "", "", URL, NOT),
    ("douyin", f"www.douyin.com/series/{DY}", U, "", "", URL, NOT),
    ("douyin", f"www.douyin.com/lvdetail/{DY}", U, "", "", URL, NOT),
    ("douyin", f"www.douyin.com/jingxuan?modal_id={DY}", S, DY, "", K, SINGLE),
    ("douyin", f"www.douyin.com/note/{DY}", S, DY, "", K, SINGLE),
    ("douyin", f"www.douyin.com/follow?modal_id={DY}", S, DY, "", K, SINGLE),
    ("douyin", "live.douyin.com/123456789", U, "", "", URL, NOT),
    ("tiktok", "www.tiktok.com/@nasa/liked", P, "nasa", "喜欢", K, TAB),
    ("tiktok", "www.tiktok.com/@nasa/reposts", P, "nasa", "转发", K, TAB),
    ("tiktok", f"www.tiktok.com/@nasa/collection/Space-{DY}", P, "nasa", "收藏夹", K, TAB),
    ("tiktok", f"www.tiktok.com/@nasa/playlist/Moon-{DY}", P, "nasa", "合集", K, TAB),
    ("tiktok", "www.tiktok.com/@nasa/stories", P, "nasa", "快拍", K, TAB),
    ("tiktok", "www.tiktok.com/@nasa/saved", P, "nasa", "收藏", K, TAB),
    ("tiktok", f"www.tiktok.com/music/Original-sound-{DY}", U, "", "", URL, NOT),
    ("tiktok", "www.tiktok.com/tag/space", U, "", "", URL, NOT),
    ("tiktok", "www.tiktok.com/@nasa/live", P, "nasa", "直播", K, TAB),
    ("tiktok", f"www.tiktok.com/@nasa/photo/{DY}", S, DY, "", K, SINGLE),
    ("xiaohongshu", XHS_U + "?tab=fav", P, XU, "收藏", K, TAB),
    ("xiaohongshu", XHS_U + "?tab=fav&subTab=board", P, XU, "收藏", K, TAB),
    ("xiaohongshu", XHS_U + "?tab=liked", P, XU, "点赞", K, TAB),
    ("xiaohongshu", XHS_U + "?tab=note", P, XU, "", K, OK),
    ("xiaohongshu", "www.xiaohongshu.com/board/5f0000000000000000000002?source=web_user_page", U, "", "专辑", URL,
     TAB),
    ("xiaohongshu", "www.xiaohongshu.com/search_result?keyword=cat", U, "", "", URL, NOT),
    ("xiaohongshu", "www.rednote.com/board/5f0000000000000000000002", U, "", "专辑", URL, TAB),
    ("xiaohongshu", XHS_U + "/5f0000000000000000000003?xsec_token=x", S, "5f0000000000000000000003", "", K, SINGLE),
    ("xiaohongshu", "www.xiaohongshu.com/explore", U, "", "", URL, NOT),
]

# what 69745f2 (v0.12.0) gave for the shapes v0.13 changes; every other field and every other shape is the same
V012 = {
    "x.com/nasa/highlights": {"tab": "", "sub": OK},             # (subscribable: downloaded the whole account)
    "x.com/nasa/articles": {"tab": "", "sub": OK},
    "x.com/nasa/superfollows": {"tab": "", "sub": OK},
    "www.threads.com/@zuck/reposts": {"tab": "", "sub": OK},
    "www.threads.com/@zuck/replies": {"tab": "", "sub": OK},
    "www.tiktok.com/@nasa/live": {"tab": "", "sub": OK},
    "weibo.com/fav": {"tab": "", "sub": OK},                     # (looked up 「fav」 / 「page」 / 「weibo」 as users)
    "weibo.com/u/page/fav/1234567890": {"tab": "", "sub": OK},
    "weibo.com/u/page/like/1234567890": {"tab": "", "sub": OK},
    "s.weibo.com/weibo?q=%E7%8C%AB": {"tab": "", "sub": OK},
    "www.douyin.com/user/self": {"tab": "", "sub": OK},          # (PermanentError in the engine on every run)
    "www.douyin.com/user/self?showTab=post": {"tab": "", "sub": OK},
    "www.douyin.com/user/self?showTab=record": {"tab": "", "sub": OK},
    "space.bilibili.com/2/dynamic": {"tab": "动态", "sub": TAB, "section": ""},
    "space.bilibili.com/2/upload/opus": {"tab": "图文", "sub": TAB, "section": ""},
    "space.bilibili.com/2/favlist?fid=opus": {"tab": "", "sub": OK},       # (a TransientError on every run)
    "live.bilibili.com/12345": {"tab": "", "sub": NOT},                     # (yt-dlp recorded the stream)
    f"m.bilibili.com/opus/{OPUS}": {"url": f"https://m.bilibili.com/opus/{OPUS}"},
    f"m.bilibili.com/dynamic/{OPUS}": {"kind": U, "ident": "", "key": URL, "sub": NOT,
                                       "url": f"https://m.bilibili.com/dynamic/{OPUS}"},
    "m.bilibili.com/space/2": {"kind": U, "ident": "", "key": URL, "sub": NOT, "url": "https://m.bilibili.com/space/2"},
    "www.xiaohongshu.com/board/5f0000000000000000000002?source=web_user_page": {"tab": "", "sub": NOT},
    "www.rednote.com/board/5f0000000000000000000002": {"tab": "", "sub": NOT},
}


def _expect(row, changes: dict | None = None) -> dict:
    """The observed fields of a row (``changes``: the V012 values over it)."""
    platform, link, kind, ident, tab, key, sub = row[:7]
    extras = dict(row[7]) if len(row) > 7 else {}
    e = {"platform": platform, "kind": kind, "ident": ident, "tab": tab, "list_id": extras.get("list_id", ""),
         "section": extras.get("section", ""), "url": extras.get("url", "https://" + link), "key": key, "sub": sub}
    e.update(changes or {})
    if e["key"] == K:
        e["key"] = f"{e['platform']}:{e['kind']}:{e['ident'].lower()}" + (f":{e['list_id']}" if e["list_id"] else "")
    elif e["key"] == URL:
        e["key"] = e["url"].strip().rstrip("/").lower()
    if e["sub"] == TAB:
        e["sub"] = SUB_TAB.format(tab=e["tab"])
    e["refused"] = (REFUSED_NO_LIST.get(e["tab"], REFUSED).format(label=LABEL[platform], tab=e["tab"]) if e["tab"]
                    else None)
    e["stored"] = extras.get("stored", e["url"]) if not e["sub"] else None
    return e


def _observe(url: str) -> dict:
    r = classify(url)
    err = worker.tab_error(r)
    sub = SUBS.subscribe_problem(url)
    return {"platform": r.platform.value, "kind": r.kind.value, "ident": r.ident, "tab": r.tab,
            "list_id": r.list_id, "section": r.section, "url": r.url, "key": r.key(), "sub": sub,
            "refused": str(err) if err is not None else None,
            "stored": SUBS.subscription_url(url) if not sub else None}


def test_the_table_is_the_scouts_112_shapes():
    links = [r[1] for r in ROWS]
    assert len(links) == 112 and len(set(links)) == 112
    assert set(V012) <= set(links) and len(V012) == 22


@pytest.mark.parametrize("row", ROWS, ids=[r[1][:72] for r in ROWS])
def test_link_table(row):
    url = "https://" + row[1]
    want, got = _expect(row), _observe(url)
    assert got == want
    # one identity for subscriptions, the scheduler's duplicate check and the library's 「新」 source
    assert SUBS.sub_key(url) == _url_key(url) == want["key"]
    assert unsupported_tab(url) == want["tab"]
    if want["stored"] is not None:          # a subscription of it: same key, never a tab
        assert SUBS.sub_key(want["stored"]) == want["key"] and SUBS.subscribe_problem(want["stored"]) == ""


# ---------------------------------------------------------------- the same table on 69745f2 itself
_PROBE = r'''
import json, os, socket, sys
from importlib import import_module
tree, src, dst, package = sys.argv[1:5]
sys.path[:0] = [tree]
def _blocked(*a, **k):
    raise OSError("network blocked in the route probe")
socket.socket.connect = socket.create_connection = socket.getaddrinfo = _blocked
product = import_module(package)
S = import_module(f"{package}.core.subscriptions")
classify = import_module(f"{package}.core.router").classify
tab_error = import_module(f"{package}.core.worker").tab_error
here = os.path.dirname(os.path.dirname(os.path.abspath(product.__file__)))
assert os.path.normcase(here) == os.path.normcase(os.path.abspath(tree)), here
out = {}
for u in json.load(open(src, encoding="utf-8")):
    r = classify(u)
    e = tab_error(r)
    out[u] = {"platform": r.platform.value, "kind": r.kind.value, "ident": r.ident, "tab": r.tab,
              "list_id": r.list_id, "section": getattr(r, "section", ""), "url": r.url, "key": r.key(),
              "sub_key": S.sub_key(u), "sub": S.subscribe_problem(u), "refused": None if e is None else str(e)}
json.dump(out, open(dst, "w", encoding="utf-8"), ensure_ascii=False)
'''


def _v012_tree() -> Path:
    tool = Path(__file__).resolve().parent / "tools" / "behaviour_diff.py"
    spec = importlib.util.spec_from_file_location("behaviour_diff_c1", tool)
    bd = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = bd                     # (its dataclasses look their module up)
    spec.loader.exec_module(bd)
    try:
        return bd.tree_for_ref("69745f2")
    except (bd.GateError, OSError) as e:
        pytest.skip(f"69745f2 is not available here ({e})")


def test_only_the_listed_shapes_differ_from_69745f2(og_tmp, child_env):
    tree = _v012_tree()
    src, dst = og_tmp / "links.json", og_tmp / "routes.json"
    src.write_text(json.dumps(["https://" + r[1] for r in ROWS]), "utf-8")
    env = child_env()
    env.pop("PYTHONPATH", None)                     # (the old tree only)
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", _PROBE, str(tree), str(src), str(dst), package_at(tree)],
                       cwd=og_tmp,
                       env=env, capture_output=True, timeout=120)
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")[-3000:]
    old = json.loads(dst.read_text("utf-8"))
    for row in ROWS:
        url = "https://" + row[1]
        want = _expect(row, V012.get(row[1]))
        got = dict(old[url])
        assert got.pop("sub_key") == got["key"], url
        want.pop("stored")
        assert got == want, url


# ---------------------------------------------------------------- the worker refuses before any engine starts
def _run_worker(monkeypatch, url: str) -> list[dict]:
    import cozone.engines as engines

    monkeypatch.setattr(engines, "get_engine", lambda platform: pytest.fail(f"an engine was started for {url}"))
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: pytest.fail("no ffmpeg lookup for a refused link"))
    buf = io.StringIO()
    r = classify(url)                                       # (kind as the main window / --cli pass it)
    worker.run_worker(TaskSpec(url=url, platform=r.platform.value, kind=r.kind.value, out_dir="."), Emitter(buf))
    return [parse_line(line) for line in buf.getvalue().splitlines()]


NEW_REFUSALS = [r for r in ROWS if r[1] in V012 and _expect(r)["tab"]]


@pytest.mark.parametrize("row", NEW_REFUSALS, ids=[r[1][:60] for r in NEW_REFUSALS])
def test_the_worker_refuses_the_new_tabs(monkeypatch, row):
    want = _expect(row)
    evs = _run_worker(monkeypatch, "https://" + row[1])
    err = [e for e in evs if e["t"] == "error"]
    assert len(err) == 1 and err[0]["kind"] == "unsupported" and not err[0]["need_login"]
    assert err[0]["msg"] == want["refused"]
    assert evs[-1] == {"t": "done", "ok": 0, "skip": 0, "fail": 0, "incomplete": False}


def test_new_refusals_cover_every_tab_v013_adds():
    tabs = {(r[0], _expect(r)["tab"]) for r in NEW_REFUSALS}
    assert tabs == {("x", "精选"), ("x", "文章"), ("x", "超级关注"), ("threads", "转发"), ("threads", "回复"),
                    ("tiktok", "直播"), ("weibo", "搜索"), ("weibo", "收藏"), ("weibo", "赞"), ("douyin", "我的主页"),
                    ("bilibili", "图文收藏夹"), ("bilibili", "直播"), ("xiaohongshu", "专辑")}


# ---------------------------------------------------------------- B站: what the engine (G1) gets
@pytest.mark.parametrize("url,kind,ident,section,engine_url", [
    ("https://space.bilibili.com/2", LinkKind.PROFILE, "2", "", "https://space.bilibili.com/2"),
    ("https://space.bilibili.com/2/upload/video", LinkKind.PROFILE, "2", "", "https://space.bilibili.com/2/upload/video"),
    ("https://space.bilibili.com/2/upload/opus", LinkKind.PROFILE, "2", "opus", "https://space.bilibili.com/2/upload/opus"),
    ("https://space.bilibili.com/2/upload/opus?spm_id_from=333", LinkKind.PROFILE, "2", "opus",
     "https://space.bilibili.com/2/upload/opus?spm_id_from=333"),
    ("https://space.bilibili.com/2/dynamic", LinkKind.PROFILE, "2", "dynamic", "https://space.bilibili.com/2/dynamic"),
    ("https://m.bilibili.com/space/2", LinkKind.PROFILE, "2", "", "https://space.bilibili.com/2"),
    ("https://m.bilibili.com/space/2?from=share", LinkKind.PROFILE, "2", "", "https://space.bilibili.com/2"),
    (f"https://www.bilibili.com/opus/{OPUS}", LinkKind.SINGLE, OPUS, "", f"https://www.bilibili.com/opus/{OPUS}"),
    (f"https://t.bilibili.com/{OPUS}", LinkKind.SINGLE, OPUS, "", f"https://t.bilibili.com/{OPUS}"),
    (f"https://m.bilibili.com/opus/{OPUS}?share_source=copy", LinkKind.SINGLE, OPUS, "",
     f"https://www.bilibili.com/opus/{OPUS}"),
    (f"https://m.bilibili.com/dynamic/{OPUS}", LinkKind.SINGLE, OPUS, "", f"https://www.bilibili.com/opus/{OPUS}"),
    # not an id: as before (the www handling of the mobile page)
    ("https://m.bilibili.com/opus/abc", LinkKind.SINGLE, "abc", "", "https://m.bilibili.com/opus/abc"),
    ("https://m.bilibili.com/space/abc", LinkKind.UNKNOWN, "", "", "https://m.bilibili.com/space/abc"),
    ("https://m.bilibili.com/video/BV1xx411c7mD", LinkKind.SINGLE, "BV1xx411c7mD", "",
     "https://m.bilibili.com/video/BV1xx411c7mD"),
])
def test_bili_routes_for_the_engine(monkeypatch, url, kind, ident, section, engine_url):
    """The worker hands the engine ``Route.url`` (``spec.url = route.url``); ``Route.section`` tells the 图文 page
    (a one-off task: only the 图文) from the 动态 page and the works page (videos + 图文); never part of the key."""
    r = classify(url)
    assert (r.platform, r.kind, r.ident, r.section, r.url, r.tab) == (Platform.BILIBILI, kind, ident, section,
                                                                      engine_url, "")
    if kind == LinkKind.PROFILE:
        assert r.key() == "bilibili:profile:2" and classify(engine_url).section == section
    import cozone.engines as engines

    seen = []

    class Engine:
        def run(self, spec, em):
            seen.append((spec.url, spec.kind))

    monkeypatch.setattr(engines, "get_engine", lambda platform: Engine())
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    if kind != LinkKind.UNKNOWN:
        worker.run_worker(TaskSpec(url=url, platform="bilibili", kind=kind.value, out_dir="."), Emitter(io.StringIO()))
        assert seen == [(engine_url, kind.value)]


def test_route_section_is_a_new_field_with_a_default():
    r = Route("https://x.com/a", Platform.X, LinkKind.PROFILE, "a")
    assert (r.tab, r.list_id, r.section) == ("", "", "")
    assert r == Route("https://x.com/a", Platform.X, LinkKind.PROFILE, "a", "", "", "")
    opus = classify("https://space.bilibili.com/2/upload/opus")
    assert opus.key() == opus.legacy_key() == classify("https://space.bilibili.com/2").key()
