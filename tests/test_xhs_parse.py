"""小红书 (v0.9): routing and page parsing, offline (tests/fixtures/xiaohongshu/*.json, recorded 2026-11-02 from
public notes and trimmed / anonymised -- see each file's ``_meta``).

Covered: router kinds (explore / discovery/item / user/profile[/note] / xhslink.com|cn short links / rednote.com),
``__INITIAL_STATE__`` extraction with JS ``undefined``, H5 and desktop note shapes (images = originals from the
``fileId`` token, 实况图 streams, video streams + the uploaded original), quality-cap choice, caption cleaning,
redirect / error classification, profile cards (masked ids for anonymous visitors), image type sniffing, the a1
device id format, and that the short-link resolver stops at the note URL (offline, requests mocked).
"""
from __future__ import annotations

import json
import re
import zlib
from pathlib import Path

import pytest

from cozone.core.models import LinkKind, Platform
from cozone.core.router import classify, extract_urls
from cozone.engines import xiaohongshu_parse as X

FIX = Path(__file__).resolve().parent / "fixtures" / "xiaohongshu"


def load(name: str) -> dict:
    return json.loads((FIX / f"{name}.json").read_text("utf-8"))["data"]


def page(state: dict) -> str:
    """A page carrying ``state`` the way the site writes it (a JS literal: ``undefined`` instead of null)."""
    js = re.sub(r":\s*null\b", ":undefined", json.dumps(state, ensure_ascii=False))
    return (f"<html><head></head><body><script>window.__INITIAL_STATE__={js}</script>"
            "<script>var a=1;</script></body></html>")


# ====================================================================== routing
@pytest.mark.parametrize("url,kind,ident", [
    ("https://www.xiaohongshu.com/explore/6ae715930000000025019d76?xsec_token=CBx=&xsec_source=app_share",
     LinkKind.SINGLE, "6ae715930000000025019d76"),
    ("https://www.xiaohongshu.com/discovery/item/6a9e234f00000000250363b5?app_platform=android&xsec_token=CB%3D",
     LinkKind.SINGLE, "6a9e234f00000000250363b5"),
    ("https://www.xiaohongshu.com/user/profile/6537bf67000000000400a948/6ae715930000000025019d76?xsec_token=AB=",
     LinkKind.SINGLE, "6ae715930000000025019d76"),
    ("https://www.xiaohongshu.com/user/profile/6537bf67000000000400a948?xsec_token=AB=&xsec_source=pc_note",
     LinkKind.PROFILE, "6537bf67000000000400a948"),
    ("https://xiaohongshu.com/user/profile/6537bf67000000000400a948", LinkKind.PROFILE, "6537bf67000000000400a948"),
    ("https://www.rednote.com/explore/69ce30d3000000002100791c?xsec_token=ABQ=", LinkKind.SINGLE,
     "69ce30d3000000002100791c"),
    ("http://xhslink.com/o/8wvDcEylIRP", LinkKind.SHORT, ""),
    ("https://xhslink.cn/o/198ItN4kuCe", LinkKind.SHORT, ""),
    ("http://xhslink.com/m/Ap1vXtgAixh", LinkKind.SHORT, ""),
    ("https://www.xiaohongshu.com/explore", LinkKind.UNKNOWN, ""),
    ("https://www.xiaohongshu.com/explore/not-a-note-id", LinkKind.UNKNOWN, ""),
    ("https://www.xiaohongshu.com/search_result?keyword=cat", LinkKind.UNKNOWN, ""),
])
def test_router_kinds(url, kind, ident):
    r = classify(url)
    assert r.platform == Platform.XIAOHONGSHU and r.kind == kind and r.ident == ident, r


def test_router_host_boundaries_and_share_text():
    assert classify("https://notxiaohongshu.com/explore/6ae715930000000025019d76").platform == Platform.UNKNOWN
    assert classify("https://evilxhslink.com/o/abc").platform == Platform.UNKNOWN
    text = ("秋天的上海很舒适 上海很时尚 https://xhslink.cn/o/198ItN4kuCe 复制后前往【小红书】，好内容不容错过！\n"
            "66 某某发布了一篇小红书笔记，快来看吧！ 😆 V9xyUgcgqGpDXSQ 😆 http://xhslink.com/o/6oKW7wkJf09，复制本条信息")
    assert extract_urls(text) == ["https://xhslink.cn/o/198ItN4kuCe", "http://xhslink.com/o/6oKW7wkJf09"]


def test_targets_and_page_urls():
    u = ("https://www.xiaohongshu.com/discovery/item/6a9e234f00000000250363b5?app_platform=android"
         "&xsec_source=app_share&type=video&xsec_token=CBpK%3D&shareRedId=abc&appuid=6abfeb69000000000301cbad")
    assert X.note_target(u) == "6a9e234f00000000250363b5" and X.profile_target(u) == ""
    q = X.query_params(u)
    assert q["xsec_token"] == "CBpK=" and q["xsec_source"] == "app_share"
    # only the access parameters travel on: the share-tracking ones (appuid, shareRedId ...) are dropped
    assert X.note_page_url("6a9e234f00000000250363b5", q["xsec_token"], q["xsec_source"], h5=True) == \
        "https://www.xiaohongshu.com/discovery/item/6a9e234f00000000250363b5?xsec_token=CBpK%3D&xsec_source=app_share"
    assert X.note_page_url("6a9e234f00000000250363b5") == "https://www.xiaohongshu.com/explore/6a9e234f00000000250363b5"
    assert X.profile_target("https://www.xiaohongshu.com/user/profile/6537bf67000000000400a948?x=1") == \
        "6537bf67000000000400a948"
    assert X.profile_target("https://www.xiaohongshu.com/user/profile/6537bf67000000000400a948/"
                            "6ae715930000000025019d76") == ""
    assert X.note_target("https://www.xiaohongshu.com/user/profile/6537bf67000000000400a948/"
                         "6ae715930000000025019d76?xsec_token=AB=") == "6ae715930000000025019d76"
    assert X.profile_page_url("6537bf67000000000400a948", "AB=", "pc_note").endswith(
        "?xsec_token=AB%3D&xsec_source=pc_note")


# ====================================================================== __INITIAL_STATE__
def test_js_to_json_replaces_bare_undefined_only():
    js = '{"a":undefined,"b":[undefined,1],"c":"undefined text","d":"x\\"undefined\\"","e":{"f":undefined}}'
    assert json.loads(X.js_to_json(js)) == {"a": None, "b": [None, 1], "c": "undefined text", "d": 'x"undefined"',
                                            "e": {"f": None}}
    assert X.js_to_json('{"undefinedKey":1,"x":undefinedness}') == '{"undefinedKey":1,"x":undefinedness}'


def test_extract_state_from_page():
    st = load("h5_note_images")
    assert X.extract_state(page(st)) == json.loads(json.dumps(st))
    assert X.extract_state("<html>no state</html>") is None
    assert X.extract_state("<script>window.__INITIAL_STATE__={broken</script>") is None


# ====================================================================== notes
def test_h5_image_note():
    n = X.note_from_raw(X.raw_note(X.extract_state(page(load("h5_note_images")))))
    assert (n.note_id, n.type, n.title, n.nickname, n.user_id) == (
        "6ae715930000000025019d76", "normal", "咪秋日常🍂", "呆猫八条", "6537bf67000000000400a948")
    assert n.time_ms == 1793529236000 and n.video is None
    assert n.tags[:2] == ["呆猫八条", "淑熊"]
    assert [i.token for i in n.images] == ["notes_pre_post/1040g3k03271bisd76g205p9nntjh1aa8ndc6f5o",
                                           "notes_pre_post/1040g3k03271bisd76g2g5p9nntjh1aa84job9b8"]
    # the original on every image host, ci.xiaohongshu.com first (not the page's 1080 / webp renditions)
    assert n.images[0].urls == ["https://ci.xiaohongshu.com/notes_pre_post/1040g3k03271bisd76g205p9nntjh1aa8ndc6f5o",
                                "https://sns-img-bd.xhscdn.com/notes_pre_post/1040g3k03271bisd76g205p9nntjh1aa8ndc6f5o"]
    assert (n.images[0].width, n.images[0].height) == (2500, 1837) and not n.images[0].live
    assert X.clean_desc(n.desc) == "11月壁纸请享用~\n\n#呆猫八条 #淑熊 #萌物 #壁纸"


def test_h5_live_photo_note():
    n = X.note_from_raw(X.raw_note(load("h5_note_live")))
    assert n.nickname == "测试作者" and len(n.images) == 2
    for img in n.images:
        assert img.token.startswith("note_pre_post_uhdr/") and img.live, img
        s = img.live[0]
        assert s.codec == "h264" and s.size and min(s.width, s.height) == 1080
        # https first (the CDN serves the same object), the page's http address kept as a last resort
        assert all(u.startswith("https://") for u in s.urls[:2]) and s.urls[-1].startswith("http://")
        assert any("sns-bak-v10.xhscdn.com" in u for u in s.urls)
    ch = X.live_choice(n.images[0].live, 0)
    assert ch["q"] == ch["best_q"] == 1080 and ch["size"] == n.images[0].live[0].size


def test_h5_video_note_original_and_cap():
    n = X.note_from_raw(X.raw_note(load("h5_note_video")))
    v = n.video
    assert n.type == "video" and v is not None
    assert v.origin_key == "spectrum/1040g0jg324q3tl27hg005qktb7t4oe05b2m184o"
    assert (v.origin_width, v.origin_height) == (1056, 1880)
    assert sorted((s.codec, s.q, s.size) for s in v.streams) == [("h264", 720, 13924573), ("h265", 720, 10066543)]
    best = X.video_choice(v, 0)
    assert best["origin"] and best["q"] == best["best_q"] == 1056 and best["size"] is None
    assert best["urls"][0] == "https://sns-video-bd.xhscdn.com/spectrum/1040g0jg324q3tl27hg005qktb7t4oe05b2m184o"
    assert len(best["urls"]) == 3 and all(v.origin_key in u for u in best["urls"])
    assert best["fallback"]["q"] == 720 and "_259.mp4" in best["fallback"]["urls"][0]      # H.264 stream
    assert X.video_choice(v, 1080)["origin"]                                   # 1056 <= 1080: still the original
    capped = X.video_choice(v, 720)
    assert not capped["origin"] and capped["q"] == 720 and capped["best_q"] == 1056
    assert capped["size"] == 13924573 and "_259.mp4" in capped["urls"][0]       # equal quality: H.264 over H.265
    low = X.video_choice(v, 360)                                                # nothing fits: the smallest
    assert low["q"] == 720 and not low["origin"]


def test_video_choice_unknown_original_size_only_without_cap():
    v = X.Video(streams=[X.Stream(urls=["https://a/1.mp4"], width=720, height=1280, size=5)],
                origin_key="spectrum/abcdefghijklmnopqrstuvwxyz")
    assert X.video_choice(v, 0)["origin"] and X.video_choice(v, 0)["fallback"]["q"] == 720
    ch = X.video_choice(v, 1080)
    assert not ch["origin"] and ch["urls"] == ["https://a/1.mp4"]
    assert X.video_choice(None, 0)["urls"] == [] and X.video_choice(X.Video(), 720)["urls"] == []


def test_desktop_video_note_has_no_original():
    st = load("web_note_video")
    n = X.note_from_raw(X.raw_note(st, "6a9e234f00000000250363b5"))
    assert n.nickname == "测试作者" and n.user_token == "ABfixtureUserToken=" and n.xsec_token
    assert n.video.origin_key == "" and [s.q for s in n.video.streams] == [720]
    ch = X.video_choice(n.video, 0)
    assert not ch["origin"] and ch["size"] == 21088322
    assert X.server_issue(st) is None


def test_token_from_page_urls():
    assert X.token_from_url("http://sns-webpic-qc.xhscdn.com/202611021538/5361168fcef30afa6830d2ec795651f0/"
                            "spectrum/1040g34o324q3tm4j1g105qktb7t4oe05a7vmev0!nd_dft_wlteh_webp_3") == \
        "spectrum/1040g34o324q3tm4j1g105qktb7t4oe05a7vmev0"
    assert X.token_from_url("http://sns-webpic-qc.xhscdn.com/202403211626/c4fcab7b0d0f0a3a7ba8f42d1d3e9fe8/"
                            "1040g008310cs1hii6g6g5ngacg208q5rlf1gld8!nd_dft_wlteh_webp_3") == \
        "1040g008310cs1hii6g6g5ngacg208q5rlf1gld8"
    cover = "//sns-na-i6.xhscdn.com/d6370e56-4e05-f866-7075-18689684176f?imageView2%2F2%2Fw%2F1080"
    assert X.token_from_url(cover) == "d6370e56-4e05-f866-7075-18689684176f"
    assert X.token_from_url("https://example.com/a!b") == ""
    # no fileId: the token comes from urlDefault (desktop shape)
    img = {"urlDefault": "http://sns-webpic-qc.xhscdn.com/202611021538/5361168fcef30afa6830d2ec795651f0/"
                         "spectrum/1040g34o324q3tm4j1g105qktb7t4oe05a7vmev0!nd_dft_wlteh_webp_3", "fileId": ""}
    assert X.image_token(img) == "spectrum/1040g34o324q3tm4j1g105qktb7t4oe05a7vmev0"
    n = X.note_from_raw({"noteId": "6ae715930000000025019d76", "imageList": [
        img, {"infoList": [{"imageScene": "WB_DFT", "url": "http://x.example/!a"}]}]})
    assert n.images[0].urls[0] == "https://ci.xiaohongshu.com/spectrum/1040g34o324q3tm4j1g105qktb7t4oe05a7vmev0"
    assert n.images[1].urls == ["https://x.example/!a", "http://x.example/!a"]   # the page's own address as is


def test_clean_desc():
    assert X.clean_desc("#佳能[话题]# #佳能r8单机[话题]# #佳能发布会[话题]#") == "#佳能 #佳能r8单机 #佳能发布会"
    assert X.clean_desc("好看[赞R]\n#壁纸[话题]#") == "好看[赞R]\n#壁纸"
    assert X.clean_desc("") == "" and X.clean_desc(None) == ""


# ====================================================================== redirects / errors
@pytest.mark.parametrize("url,kind,code", [
    ("https://www.xiaohongshu.com/404?source=/404/sec_OHjfoMaZ?redirectPath=https%3A%2F%2Fwww.xiaohongshu.com"
     "%2Fexplore%2F6411cf99000000001300b6d9&error_code=300031&error_msg=%E5%BD%93%E5%89%8D%E7%AC%94%E8%AE%B0%E6"
     "%9A%82%E6%97%B6%E6%97%A0%E6%B3%95%E6%B5%8F%E8%A7%88&uuid=4d5&verifyMsg=", "unavailable", "300031"),
    ("https://www.xiaohongshu.com/404/sec_yaaDTlFk?source=xhs_sec_server&originalUrl=http%3A%2F%2Fwww."
     "xiaohongshu.com%2Fdiscovery%2Fitem%2F6a6075370000000011011d01", "unavailable", "sec"),
    ("https://www.xiaohongshu.com/website-login/captcha?redirectPath=x&verifyUuid=7&verifyType=217&verifyBiz=461"
     "&verifyMsg=null", "captcha", "461"),
    ("https://www.xiaohongshu.com/login?redirectPath=http%3A%2F%2Fwww.xiaohongshu.com%2Fexplore", "login", ""),
    ("https://www.xiaohongshu.com/website-login/error?error_code=300012&error_msg=%E5%BD%93%E5%89%8DIP%E5%AD%98"
     "%E5%9C%A8%E9%A3%8E%E9%99%A9", "risk", "300012"),
    ("https://www.xiaohongshu.com/404?error_code=300013&error_msg=%E8%AE%BF%E9%97%AE%E9%A2%91%E6%AC%A1%E5%BC%82"
     "%E5%B8%B8", "risk", "300013"),
])
def test_classify_final_url(url, kind, code):
    i = X.classify_final_url(url)
    assert i is not None and (i.kind, i.code) == (kind, code), i


def test_ordinary_pages_and_statuses():
    item = "https://www.xiaohongshu.com/discovery/item/6ac36e1d000000001802d834?xsec_token=a"
    assert X.classify_final_url(item) is None
    assert X.classify_final_url("https://www.xiaohongshu.com/user/profile/6537bf67000000000400a948") is None
    assert X.issue_from_status(461).kind == X.issue_from_status(471).kind == X.issue_from_status(429).kind == "rate"
    assert X.issue_from_status(404).kind == "not_found" and X.issue_from_status(502).kind == "server"
    assert X.issue_from_status(200) is None
    st = {"note": {"noteDetailMap": {}, "serverRequestInfo": {"state": "fail", "errorCode": -510001,
                                                               "errMsg": "笔记不存在"}}}
    assert X.raw_note(st) is None and X.server_issue(st).kind == "unavailable"
    st["note"]["serverRequestInfo"] = {"state": "fail", "errorCode": 300013, "errMsg": "访问频次异常"}
    assert X.server_issue(st).kind == "risk"
    # an H5 error page (security 404) carries an empty noteData: no note
    assert X.raw_note({"noteData": {"data": {}}, "notFoundPage": {"noteType": "video"}}) is None


# ====================================================================== profiles
def test_anonymous_profile_cards_are_masked():
    p = X.profile_from_state(X.extract_state(page(load("web_profile_masked"))), "6537bf67000000000400a948")
    assert p is not None and (p.nickname, p.posted, p.has_more) == ("呆猫八条", 302, True)
    assert len(p.cards) == 4 and p.masked == 4 and p.usable == []
    assert p.cards[0].sticky and p.cards[0].time_ms > 0 and p.cards[0].title
    # a note page is not a profile, an H5 note page neither
    assert X.profile_from_state(load("web_note_video")) is None
    assert X.profile_from_state({"profile": {"userInfo": {"nickname": ""}, "noteData": []}}) is None


def test_profile_cards_with_ids_and_h5_shape():
    st = load("web_profile_masked")
    cards = st["user"]["notes"][0]
    for i, c in enumerate(cards):
        c["noteCard"]["noteId"] = f"6ae71593000000002501{i:04x}"
        c["xsecToken"] = f"ABtok{i}="
    p = X.profile_from_state(st, "u")
    assert p.masked == 0 and [c.note_id for c in p.usable] == [f"6ae71593000000002501{i:04x}" for i in range(4)]
    assert p.usable[1].token == "ABtok1="
    h5 = {"profile": {"userInfo": {"nickname": "某人", "redId": "123"}, "noteData": [
        {"id": "4fe02c7d991447bda9da0796caec45f7", "title": "a", "type": "video", "sticky": False},
        {"id": "6ae715930000000025019d76", "title": "b", "type": "normal", "sticky": True, "xsecToken": "CB="}]}}
    p = X.profile_from_state(h5, "u")
    assert p.nickname == "某人" and p.masked == 1 and p.usable[0].note_id == "6ae715930000000025019d76"
    assert p.usable[0].sticky and p.posted is None


# ====================================================================== misc
@pytest.mark.parametrize("head,ext", [
    (b"\xff\xd8\xff\xe0\x00\x10JFIF\x00", ".jpg"), (b"\x89PNG\r\n\x1a\n\x00\x00", ".png"),
    (b"RIFF\x10\x00\x00\x00WEBPVP8 ", ".webp"), (b"GIF89a\x01\x00", ".gif"),
    (b"\x00\x00\x00\x18ftypheic\x00\x00", ".heic"), (b"\x00\x00\x00\x1cftypavif\x00\x00", ".avif"),
    (b"<html>", None),
])
def test_sniff_ext(head, ext):
    assert X.sniff_ext(head) == ext


def test_a1_format():
    a1 = X.make_a1(1793605917274, "abcdefghij0123456789klmnopqrst")
    assert len(a1) == 52 and re.fullmatch(r"[0-9a-z]+", a1)
    prefix = format(1793605917274, "x") + "abcdefghij0123456789klmnopqrst" + "50000"
    assert a1 == (prefix + str(zlib.crc32(prefix.encode())))[:52]
    assert len(X.make_a1(1793605917274, "UPPER")) == 52                    # bad input still gives a usable id


def test_resolve_short_stops_at_the_note(monkeypatch):
    """xhslink -> /discovery/item/<id>?xsec_token=… is where resolving stops: following on would land on /login
    (a plain request) and lose the note id; a security page naming the original link is unwrapped."""
    import requests

    from cozone.core import router

    item = ("https://www.xiaohongshu.com/discovery/item/6a9e234f00000000250363b5?app_platform=android"
            "&xsec_source=app_share&type=video&xsec_token=CBpK%3D")
    hops = {"http://xhslink.com/o/8wvDcEylIRP": item,
            item: "https://www.xiaohongshu.com/login?redirectPath=x",
            "https://xhslink.cn/o/sec": "https://www.xiaohongshu.com/404/sec_x?source=xhs_sec_server&originalUrl="
                                        "http%3A%2F%2Fwww.xiaohongshu.com%2Fdiscovery%2Fitem%2F6a6075370000000011011d01"}
    seen = []

    class R:
        def __init__(self, url):
            self.status_code = 302 if url in hops else 200
            self.headers = {"Location": hops[url]} if url in hops else {}

        def close(self):
            pass

    def fake_get(url, **kw):
        assert kw.get("allow_redirects") is False
        seen.append(url)
        return R(url)

    monkeypatch.setattr(requests, "get", fake_get)
    assert router.resolve_short("http://xhslink.com/o/8wvDcEylIRP") == item
    assert seen == ["http://xhslink.com/o/8wvDcEylIRP"]                       # the note page itself is not fetched
    assert router.resolve_short("https://xhslink.cn/o/sec") == \
        "http://www.xiaohongshu.com/discovery/item/6a6075370000000011011d01"
