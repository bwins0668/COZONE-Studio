"""Record the JSON fixtures used by tests/test_engine_parsers.py (NETWORK; run by hand, never by pytest).

    $env:PYTHONPATH = (Get-Location)
    python -X utf8 tests\fixtures\record_fixtures.py            # all platforms
    python -X utf8 tests\fixtures\record_fixtures.py weibo x    # some

Only *public* content of official accounts (NASA, 央视新闻, ...) is fetched, one item per endpoint,
through the engines' own clients (visitor cookies / fingerprints exactly as a task would).  Before
writing, ``scrub`` removes volatile or personal fields (counters, cursors, tokens, CDN signatures,
viewer-specific flags) so the files stay stable and contain nothing that identifies the recording
machine.  Each fixture carries ``_meta`` (source url, recorded date) at the top.
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
HERE = Path(__file__).resolve().parent

from cozone.core.models import TaskOptions, TaskSpec  # noqa: E402

DROP_KEYS = {
    # counters / engagement
    "like_count", "comment_count", "view_count", "play_count", "fb_like_count", "reshare_count", "quote_count",
    "repost_count", "favorite_count", "retweet_count", "bookmark_count", "reply_count", "digg_count", "share_count",
    "collect_count", "comments_count", "attitudes_count", "reposts_count", "likes", "replies", "retweets", "views",
    "bookmarks", "quotes", "stat", "statistics",
    # viewer / session specific
    "has_liked", "has_viewer_saved", "viewer_can_reshare", "viewer_reshare_count", "like_and_view_counts_disabled",
    "is_following", "is_followed", "following", "follow_me", "favorited", "retweeted", "possibly_sensitive",
    "lsd", "csrf", "fb_dtsg", "end_cursor", "cursor", "max_cursor", "min_cursor", "since_id", "next_cursor",
    "ttwid", "msToken", "X-Bogus", "a_bogus", "device_id", "iid", "webid", "verifyFp", "fp", "s_v_web_id",
    "comments", "preview_comments", "top_comments", "comment_threading_enabled", "sharing_friction_info",
    "edge_media_to_comment", "edge_media_preview_comment", "edge_liked_by", "edge_media_preview_like",
    "location", "lat", "lng", "geo", "coordinates", "place",
    "user_ip", "ip", "ip_location", "region", "accessibility_caption", "ad_id",
    # author profile details that are irrelevant to parsing (bios can contain contact data)
    "sign", "signature", "description", "raw_description", "birthday", "email", "fans", "followers", "friend",
    "attention", "attentions", "level_info", "vip", "pendant", "nameplate", "face", "face_nft", "face_nft_type",
    "avatar_large", "avatar_hd", "profile_image_url", "profile_image_url_https", "avatar_url", "banner_url",
    "user_profile_image_url", "avatar_thumb", "avatar_medium", "profile_pic_url", "profile_image_uri",
    "coauthor_producers", "usertags", "organic_tracking_token", "logging_info_token", "fetched_on",
    "annotations", "rid", "reads_count", "edit_control", "conversation_count", "friendship_status",
    "interop_messaging_user_fbid", "aweme_poi_info", "poi_name", "anchor_info", "mission_id", "honor_reply",
    "staff", "subtitle", "user_garb", "argue_info", "is_senior_member", "status_total_counter", "icon_list",
}
SIG_PARAMS = {"oh", "oe", "_nc_ohc", "_nc_gid", "_nc_sid", "_nc_oc", "_nc_zt", "_nc_cat", "ccb", "sig", "signature",
              "token", "x-expires", "x-signature", "a_bogus", "msToken", "X-Bogus", "Expires", "Signature",
              "KSSID", "ssig", "Key-Pair-Id", "policy", "cv", "br", "bt", "ds", "ft", "logo", "l", "stg",
              "rth", "rtg", "efg_", "_nc_rid"}
ITEM_CAP = 4           # list entries kept (edges / pics / carousel items / thread items ...)
ITEM_LISTS = {"edges", "carousel_media", "thread_items", "items", "candidates", "video_versions", "list",
              "mediaDetails", "all", "variants", "pic_ids", "images", "url_list", "bit_rate", "pages", "entries"}


def scrub(obj, key: str = ""):
    if isinstance(obj, dict):
        return {k: scrub(v, k) for k, v in obj.items() if k not in DROP_KEYS}
    if isinstance(obj, list):
        if key in ITEM_LISTS:
            obj = obj[:ITEM_CAP]
        return [scrub(v, key) for v in obj]
    if isinstance(obj, str) and obj.startswith(("http://", "https://")) and "?" in obj:
        sp = urlsplit(obj)
        q = [(k, "REDACTED" if k in SIG_PARAMS or len(v) > 120 else v) for k, v in parse_qsl(sp.query, keep_blank_values=True)]
        return urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode(q), ""))
    if isinstance(obj, str) and len(obj) > 4000:
        return obj[:4000] + "…"
    return obj


def save(platform: str, name: str, data, source: str) -> None:
    folder = HERE / platform
    folder.mkdir(parents=True, exist_ok=True)
    out = {"_meta": {"source": source, "recorded": time.strftime("%Y-%m-%d"), "note": "scrubbed (record_fixtures.py)"}}
    out.update({"data": scrub(data)})
    path = folder / f"{name}.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1), "utf-8")
    print(f"  wrote {path.relative_to(ROOT)}  ({path.stat().st_size // 1024} KB)")


class Em:
    ok = skip = fail = 0

    def log(self, msg, level="info"):
        print(f"    [{level}] {str(msg)[:120]}")

    def warn(self, msg):
        self.log(msg, "warn")

    def add_total(self, n=1):
        pass

    def file(self, *a, **k):
        pass

    def bytes(self, *a, **k):
        pass


def spec_for(platform: str, url: str, kind: str = "single") -> TaskSpec:
    return TaskSpec(url=url, platform=platform, kind=kind, out_dir=str(HERE / "_tmp"), options=TaskOptions(sleep=0, timeout=25))


# ---------------------------------------------------------------- recorders
def rec_instagram():
    from cozone.engines import ig_api
    from cozone.engines.base import make_session

    s = make_session(spec_for("instagram", "https://www.instagram.com/nasa/"))
    cl = ig_api.IGClient(s, log=Em().log, sleep=0, timeout=25)
    info = cl.user_info("nasa")
    save("instagram", "user_info", info, "IGClient.user_info('nasa')")
    page = cl.page("/nasa/")
    save("instagram", "profile_page_markers", {"profile_id": re.search(r'"profile_id":"(\d+)"', page).group(1) if re.search(r'"profile_id":"(\d+)"', page) else "",
                                               "is_private": '"is_private":true' in page,
                                               "has_lsd": bool(cl.lsd)}, "markers of https://www.instagram.com/nasa/")
    variables = {"additional_media_to_fetch": None, "after": None, "first": 12, "media_id_to_filter": None, "owner_id": str(info["id"])}
    for p in ig_api._TL_PROVIDERS:
        variables[f"__relay_internal__pv__{p}relayprovider"] = False
    data = cl.graphql(ig_api.Q_TIMELINE, variables, "https://www.instagram.com/nasa/")
    save("instagram", "timeline_page1", data, "PolarisOwnerToTimelineMediaLoggedOutQuery_connection (nasa, first page)")
    conn = data.get("xdt_get_owner_to_timeline_media_logged_out") or ig_api._find_conn(data)
    code = (conn["edges"][0]["node"].get("code")) if conn and conn.get("edges") else "DeAYvsnn4la"
    media = cl.post(code)
    save("instagram", "post", media, f"IGClient.post('{code}')")


def rec_threads():
    from cozone.engines import th_api as api
    from cozone.engines.base import make_session

    s = make_session(spec_for("threads", "https://www.threads.com/@nasa"), headers={"Accept-Language": "en-US,en;q=0.9"})
    cl = api.Client(s, 25, Em().log)
    html, final = cl.get_page(f"{api.BASE}/@nasa")
    pre = api.preloader(html, api.Q_PROFILE_DIRECT)
    md = api.find_media_data(api.sjs_blobs(html))
    save("threads", "profile_page", {"final_url": final, "preloader": pre, "mediaData": md,
                                     "is_private": api.is_private(html), "tokens_present": bool(cl.tokens.get("lsd"))},
         "https://www.threads.com/@nasa (embedded preloader + mediaData)")
    if pre and md:
        variables = dict(pre.get("variables") or {})
        variables.update(first=25, after=(md.get("page_info") or {}).get("end_cursor"), before=None, last=None)
        variables.setdefault("allow_page_info_for_lox_user", True)
        try:
            page2 = cl.graphql(api.Client.cached_doc(api.Q_PROFILE_REFETCH), variables, api.Q_PROFILE_REFETCH)
            save("threads", "profile_page2", page2["data"], "BarcelonaProfileThreadsTabRefetchableDirectQuery (nasa, page 2)")
        except Exception as e:  # noqa: BLE001
            print("  page2 failed:", e)
    code = None
    for edge in (md or {}).get("edges") or []:
        for ti in (edge.get("node") or {}).get("thread_items") or []:
            p = ti.get("post") or {}
            if p.get("code") and (p.get("carousel_media") or p.get("video_versions") or p.get("image_versions2")):
                code = p["code"]
                break
        if code:
            break
    code = code or "Ddt7cL5EfUG"
    html, final = cl.get_page(f"{api.BASE}/t/{code}")
    post = api.find_post(api.sjs_blobs(html), code)
    save("threads", "post", {"final_url": final, "code": code, "post": post}, f"https://www.threads.com/t/{code}")


def rec_weibo():
    from cozone.engines.weibo_engine import WeiboEngine
    from cozone.engines.base import make_session

    e = WeiboEngine()
    e.spec, e.em = spec_for("weibo", "https://weibo.com/u/2803301701", "profile"), Em()
    e.sleep = 0.5
    e.s = make_session(e.spec, {"Accept": "application/json, text/plain, */*", "X-Requested-With": "XMLHttpRequest"})
    e.logged_in = False
    e._visitor()
    info = e._api("profile/info", {"uid": "2803301701"})
    save("weibo", "profile_info", info, "weibo.com/ajax/profile/info?uid=2803301701")
    wf = e._api("profile/getWaterFallContent", {"uid": "2803301701"}, "https://weibo.com/u/2803301701?tabtype=newVideo")
    save("weibo", "waterfall_page1", wf, "weibo.com/ajax/profile/getWaterFallContent?uid=2803301701")
    iw = e._api("profile/getImageWall", {"uid": "2803301701", "sinceid": "0"}, "https://weibo.com/u/2803301701?tabtype=album")
    save("weibo", "imagewall_page1", iw, "weibo.com/ajax/profile/getImageWall?uid=2803301701&sinceid=0")
    mid = None
    for st in (wf.get("data") or {}).get("list") or []:
        mid = st.get("mid") or st.get("id")
        if mid:
            break
    if not mid:
        for it in (iw.get("data") or {}).get("list") or []:
            mid = it.get("mid")
            if mid:
                break
    show = e._api("statuses/show", {"id": str(mid or "RpdeudrJo"), "isGetLongText": "true"})
    save("weibo", "status_show", show, f"weibo.com/ajax/statuses/show?id={mid}")


def rec_bilibili():
    from cozone.engines.bilibili_engine import BiliApi

    api = BiliApi(spec_for("bilibili", "https://www.bilibili.com/video/BV1wP4y1P72h"), Em())
    view = api.view(bvid="BV1wP4y1P72h")
    save("bilibili", "view", view, "api.bilibili.com/x/web-interface/view?bvid=BV1wP4y1P72h")
    mid = str((view.get("owner") or {}).get("mid") or "")
    if mid:
        card = api.card(mid)
        save("bilibili", "card", card, f"api.bilibili.com/x/web-interface/card?mid={mid}")
        try:
            page = api.get("/x/series/recArchivesByKeywords", {"mid": mid, "keywords": "", "ps": 5, "pn": 1, "orderby": "pubdate"},
                           referer=f"https://space.bilibili.com/{mid}/upload/video", tries=2)
            save("bilibili", "space_archives_page1", page, f"api.bilibili.com/x/series/recArchivesByKeywords?mid={mid}&ps=5")
        except Exception as ex:  # noqa: BLE001
            print("  space listing failed:", ex)


def rec_x():
    from cozone.engines.base import make_session
    from cozone.engines.x_engine import GOOGLEBOT, syndication_token

    tid = "2116256206922616862"
    s = make_session(spec_for("x", f"https://x.com/NASA/status/{tid}"))
    r = s.get("https://cdn.syndication.twimg.com/tweet-result",
              params={"id": tid, "token": syndication_token(tid), "lang": "en"},
              headers={"User-Agent": GOOGLEBOT}, timeout=25)
    save("x", "syndication_tweet", r.json(), f"cdn.syndication.twimg.com/tweet-result?id={tid}")
    r = s.get(f"https://api.fxtwitter.com/status/{tid}", timeout=25, headers={"User-Agent": "COZONE/1.0 (media downloader)"})
    save("x", "fxtwitter_status", r.json(), f"api.fxtwitter.com/status/{tid}")
    try:
        r = s.get(f"https://api.vxtwitter.com/i/status/{tid}", timeout=25, headers={"User-Agent": "COZONE/1.0 (media downloader)"})
        save("x", "vxtwitter_status", r.json(), f"api.vxtwitter.com/i/status/{tid}")
    except Exception as ex:  # noqa: BLE001
        print("  vxtwitter failed:", ex)


def rec_douyin():
    from cozone.engines.dy_sign import DyClient

    aid = "7082989087535172896"
    cl = DyClient(proxy=None, cookiejar=None, log=Em().log)
    try:
        cl.open(f"https://www.douyin.com/video/{aid}")
        aw = cl.share_detail(aid)
        save("douyin", "aweme_detail", aw, f"iesdouyin.com share page -> aweme detail of {aid}")
    finally:
        cl.close()


def rec_tiktok():
    from cozone.engines.base import make_session

    s = make_session(spec_for("tiktok", "https://www.tiktok.com/@nasa/video/7702504724049743117"))
    r = s.get("https://www.tiktok.com/oembed", params={"url": "https://www.tiktok.com/@nasa/video/7702504724049743117"}, timeout=25)
    save("tiktok", "oembed_item", r.json(), "tiktok.com/oembed (public item metadata)")


def rec_bilibili_opus():
    """v0.13 图文: page 1 of a public UP主's 图文 tab, one detail and one opus page - 6 anonymous requests in all: the
    visitor setup without the home page (finger/spi gives buvid3 too), its activation and ticket, then the three
    answers; no retry.  ``OG_BILI_OPUS_MID`` picks the UP主 (default 528182630), ``OG_BILI_OPUS_ID`` the 图文."""
    import os

    from cozone.engines import bili_opus
    from cozone.engines.bilibili_engine import WEB_ORIGIN, BiliApi

    mid = os.environ.get("OG_BILI_OPUS_MID", "528182630")
    api = BiliApi(spec_for("bilibili", f"https://space.bilibili.com/{mid}/upload/opus", "profile"), Em())
    sent: list[str] = []
    real_get, real_post = api.s.get, api.s.post

    class _Home:                        # (the home page is not fetched: finger/spi gives buvid3 as well)
        status_code, text = 200, ""

    def counted(fn, method):
        def call(url, **kw):
            if method == "GET" and url == WEB_ORIGIN + "/":
                return _Home()
            sent.append(f"{method} {url.split('?', 1)[0]}")
            print(f"    request {len(sent)}: {sent[-1]}")
            if len(sent) > 6:
                raise RuntimeError("request budget (6) used up")
            return fn(url, **kw)
        return call
    api.s.get, api.s.post = counted(real_get, "GET"), counted(real_post, "POST")
    import random

    api.prepare()                       # finger/spi, ExClimbWuzhi, GenWebTicket (WBI keys with it)
    time.sleep(2 + random.random())
    feed = api.opus_feed(mid, tries=1)
    items = feed.get("items") or []
    print(f"  feed: {len(items)} items, has_more={feed.get('has_more')}, offset={feed.get('offset')!r}")
    save("bilibili", "opus_feed_page1", feed,
         f"api.bilibili.com/x/polymer/web-dynamic/v1/opus/feed/space?host_mid={mid} (page 1; scrub keeps its first "
         f"{ITEM_CAP} items, offset is the page's own)")
    oid = os.environ.get("OG_BILI_OPUS_ID") or next((str(it.get("opus_id")) for it in items if it.get("opus_id")), "")
    if not oid:
        raise RuntimeError("the 图文 tab listed nothing: no id for the detail / page")
    time.sleep(2 + random.random())
    detail = api.opus_detail(oid, tries=1)
    save("bilibili", "opus_detail", detail, f"api.bilibili.com/x/polymer/web-dynamic/v1/detail?id={oid}")
    time.sleep(2 + random.random())
    state = bili_opus.page_state(api.opus_page(oid)) or {}
    print(f"  page state keys: {sorted(state)[:30]}")
    save("bilibili", "opus_page_state", {"detail": state.get("detail")}, f"www.bilibili.com/opus/{oid}"
         " (window.__INITIAL_STATE__.detail)")
    print(f"  requests: {len(sent)}")
    raw = os.environ.get("OG_REC_RAW", "")            # (a folder outside the repo: the unscrubbed answers)
    if raw:
        Path(raw).mkdir(parents=True, exist_ok=True)
        for name, data in (("feed", feed), ("detail", detail), ("state_detail", state.get("detail"))):
            (Path(raw) / f"opus_{name}.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")


FORMAT_KEYS = ("format_id", "ext", "width", "height", "vcodec", "acodec", "filesize", "filesize_approx", "tbr", "fps",
               "protocol", "url", "dynamic_range", "quality", "format_note")


def rec_bilibili_formats():
    """yt-dlp's format list of one public video (quality-cap tests: several heights + known filesize)."""
    import yt_dlp

    url = "https://www.bilibili.com/video/BV1wP4y1P72h"
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True,
                           "http_headers": {"Referer": "https://www.bilibili.com/"}}) as ydl:
        info = ydl.extract_info(url, download=False, process=False)
    keep = {k: info.get(k) for k in ("id", "title", "timestamp", "duration", "uploader", "webpage_url", "extractor",
                                     "extractor_key")}
    keep["formats"] = [{k: f.get(k) for k in FORMAT_KEYS if f.get(k) is not None} for f in info.get("formats") or []]
    save("bilibili", "ytdlp_formats", keep, f"yt-dlp extract_info(process=False) of {url} (format fields only)")


def rec_x_video():
    """A public video tweet (syndication tweet-result with mp4 variants of several sizes).

    X lists no timeline anonymously any more, so the tweet id comes from ``OG_X_VIDEO_TID``; the
    checked-in ``x/video_variants.json`` is hand-made in the same shape until one is recorded."""
    import os

    from cozone.engines.base import make_session
    from cozone.engines.x_engine import GOOGLEBOT, syndication_token

    tid = os.environ.get("OG_X_VIDEO_TID", "")
    if not tid.isdigit():
        raise RuntimeError("set OG_X_VIDEO_TID to the id of a public video tweet")
    s = make_session(spec_for("x", f"https://x.com/i/status/{tid}"))
    r = s.get("https://cdn.syndication.twimg.com/tweet-result",
              params={"id": tid, "token": syndication_token(tid), "lang": "en"},
              headers={"User-Agent": GOOGLEBOT}, timeout=25)
    save("x", "syndication_video_tweet", r.json(), f"cdn.syndication.twimg.com/tweet-result?id={tid}")


RECORDERS = {"instagram": rec_instagram, "threads": rec_threads, "weibo": rec_weibo, "bilibili": rec_bilibili,
             "x": rec_x, "douyin": rec_douyin, "tiktok": rec_tiktok,
             # v0.8 quality-cap fixtures (run on their own: ``record_fixtures.py bilibili_formats x_video``)
             "bilibili_formats": rec_bilibili_formats, "x_video": rec_x_video,
             # v0.13 图文 (``record_fixtures.py bilibili_opus``)
             "bilibili_opus": rec_bilibili_opus}

def rescrub() -> None:
    """Offline: re-apply ``scrub`` to every recorded fixture (after extending DROP_KEYS)."""
    for path in sorted(HERE.glob("*/*.json")):
        d = json.loads(path.read_text("utf-8"))
        d["data"] = scrub(d["data"])
        path.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")
        print(f"  rescrubbed {path.relative_to(ROOT)}  ({path.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    if sys.argv[1:] == ["--rescrub"]:
        rescrub()
        sys.exit(0)
    want = sys.argv[1:] or list(RECORDERS)
    failed = []
    for name in want:
        print(f"== {name}")
        try:
            RECORDERS[name]()
        except Exception as e:  # noqa: BLE001
            print(f"  FAILED: {type(e).__name__}: {e}")
            failed.append(name)
    import shutil
    shutil.rmtree(HERE / "_tmp", ignore_errors=True)
    print("failed:", failed or "none")
    sys.exit(1 if failed else 0)
