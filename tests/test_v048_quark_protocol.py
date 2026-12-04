"""v0.48: the quark/UC (QuarkFamily) share protocol against handwritten offline fixtures.

SiteServer answers drive-pc.quark.cn / pc-api.uc.cn / pan.quark.cn / drive.uc.cn / fast.uc.cn /
cdn.quark.cn on 127.0.0.1; every test runs inside local_only and asserts the guard stayed
clean.  Request headers are captured by wrapping HTTPAdapter.send *after* rewrite_transport
(the server's Hit records no headers).  Multi-answer sequences are added in reverse: the
final-state fixture first, the earlier one with ``times`` on top (the last added wins ties).
"""
from __future__ import annotations

import json
from urllib.parse import quote

import pytest
import requests
import requests.adapters

from cozone.core.errors import NeedLoginError, PermanentError, TransientError, UnsupportedError
from cozone.engines.netdisk import NetdiskFile, NetdiskHttp, NetdiskPasswordRequired, NetdiskSession
from cozone.engines.quark import (
    CONFIG_PATH, DELETE_PATH, FILE_PATH, PREVIEW_PATH, SAVE_PATH, SORT_PATH, TASK_PATH,
    TOKEN_PATH, TRANSFER_ROOT_NAME, QuarkFamilyResolver, is_video_name, quark, share_id_of, uc,
)
from tests import site_server as SS

QAPI, UAPI = "drive-pc.quark.cn", "pc-api.uc.cn"
QWEB, UWEB, FAST = "pan.quark.cn", "drive.uc.cn", "fast.uc.cn"
CDN = "cdn.quark.cn"
HOSTS = [QAPI, UAPI, QWEB, UWEB, FAST, CDN]
SHARE = "sHare123abc"
STOKEN = "tok+en/abc="                       # carries +/= : must be URL-encoded in the query
PWD = "ab12"
FID, FTOKEN = "fid-001", "ftok-001"
QDETAIL = "/1/clouddrive/share/sharepage/detail"
UDETAIL = "/1/clouddrive/transfer_share/detail"
DOWNLOAD = "/1/clouddrive/file/download"


@pytest.fixture
def site(monkeypatch):
    with SS.SiteServer() as server:
        SS.rewrite_transport(monkeypatch, server, HOSTS)
        yield server


def capture(monkeypatch):
    """Record (url, headers) of every prepared request (wraps the rewritten transport)."""
    seen = []
    inner = requests.adapters.HTTPAdapter.send

    def send(self, request, *args, **kwargs):
        seen.append((request.url, dict(request.headers)))
        return inner(self, request, *args, **kwargs)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return seen


def resolver_for(config=None, **kw):
    return QuarkFamilyResolver(NetdiskHttp(requests.Session(), ua="engine-ua"), config or quark(), **kw)


def login(resolver, server, host=QAPI, domain=".quark.cn"):
    """A logged-in task session; /config re-issues __puus (the first logged-in call renews)."""
    resolver.http.session.cookies.set("__pus", "pus-val", domain=domain, path="/")
    resolver.http.session.cookies.set("__puus", "puus-old", domain=domain, path="/")
    server.add_json(host, CONFIG_PATH, {"status": 200, "code": 0, "data": {}},
                    headers={"Set-Cookie": "__puus=puus-new; Path=/"})


def opened(platform="quark", pwd=""):
    return NetdiskSession(platform=platform, share_id=SHARE, title="分享标题", pwd=pwd,
                          state={"stoken": STOKEN})


def afile(name="a.bin", fid=FID, token=FTOKEN, size=2048):
    return NetdiskFile(fid=fid, name=name, size=size, token=token)


def add_token(server, host=QAPI, stoken=STOKEN, title="分享标题", status=200, code=0, message="", **kw):
    server.add_json(host, TOKEN_PATH,
                    {"status": status, "code": code, "message": message,
                     "data": {"stoken": stoken, "title": title}}, method="POST", **kw)


def add_download(server, host=QAPI, url=None, name="a.bin", size=2048, headers=None, **kw):
    payload = {"status": 200, "code": 0,
               "data": [{"download_url": url or f"https://{CDN}/file.bin", "file_name": name, "size": size}]}
    server.add_json(host, DOWNLOAD, payload, method="POST", headers=headers, **kw)


def hits_of(server, host, path, method=None):
    return [h for h in server.hits
            if h.host == host and h.path == path and (method is None or h.method == method)]


def body_of(hit):
    return json.loads(hit.body.decode("utf-8"))


def header_of(headers, name):
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return ""


def cookie_of(headers):
    return header_of(headers, "Cookie")


def json_answer(payload):
    def answer(hit):
        return 200, {"Content-Type": "application/json"}, json.dumps(payload, ensure_ascii=False)
    return answer


# ---------------------------------------------------------------- configuration
def test_config_differences(site):
    q, u = quark(), uc()
    with SS.local_only(site) as guard:
        assert (q.platform, q.label) == ("quark", "夸克")
        assert (u.platform, u.label) == ("uc", "UC")
        assert q.api_base == "https://drive-pc.quark.cn" and u.api_base == "https://pc-api.uc.cn"
        assert q.pr_query == "pr=ucpro&fr=pc" and u.pr_query == "pr=UCBrowser&fr=pc"
        assert "quark-cloud-drive/2.5.20" in q.api_ua and q.guest_ua == q.api_ua
        assert "Chrome/120.0.0.0" in u.api_ua and "uc-cloud-drive/2.5.20" in u.guest_ua
        assert q.guest_sec_ch_ua is None
        assert u.guest_sec_ch_ua == '"Not=A?Brand";v="99", "Chromium";v="100", "Google Chrome";v="100"'
        assert q.web_origin == "https://pan.quark.cn" and u.web_origin == "https://drive.uc.cn"
        assert (q.list_origin, q.list_referer) == ("https://pan.quark.cn", "https://pan.quark.cn/")
        assert (u.list_origin, u.list_referer) == ("https://fast.uc.cn", "https://fast.uc.cn/")
        assert q.token_extra == {"support_visit_limit_private_share": True}
        assert u.token_extra == {"share_for_transfer": True}
        assert q.listing_path == QDETAIL and u.listing_path == UDETAIL
        assert (q.page_size, u.page_size) == (100, 50)
        assert q.download_url == ("https://drive-pc.quark.cn/1/clouddrive/file/download"
                                  "?pr=ucpro&fr=pc&sys=win32&ve=3.23.2")
        assert u.download_url == "https://pc-api.uc.cn/1/clouddrive/file/download?entry=ft&fr=pc&pr=UCBrowser"
        assert q.download_extra == {"speedup_session": "", "token": ""} and u.download_extra == {}
        assert q.download_origin is False and u.download_origin is True
        assert q.transfer_fallback is True and u.transfer_fallback is False
        assert (q.cookie_domain, u.cookie_domain) == ("quark.cn", "uc.cn")
        assert share_id_of(f"https://{QWEB}/s/{SHARE}?pwd={PWD}") == SHARE
        assert share_id_of(f"https://{FAST}/s/{SHARE}") == SHARE
        assert share_id_of(f"https://{QWEB}/nothing") == ""
        assert is_video_name("A.MP4") and is_video_name("x.m2ts")
        assert not is_video_name("x.zip") and not is_video_name("mp4")
        assert site.count() == 0
        assert guard.count == 0


# ---------------------------------------------------------------- opening a share
@pytest.mark.parametrize("factory,host", [(quark, QAPI), (uc, UAPI)])
def test_open_session_token_and_extraction(site, monkeypatch, factory, host):
    cfg = factory()
    add_token(site, host)
    seen = capture(monkeypatch)
    resolver = resolver_for(cfg)
    with SS.local_only(site) as guard:
        session = resolver.open_session(f"https://{cfg.web_origin}/s/{SHARE}?pwd={PWD}")
        assert session.platform == cfg.platform and session.share_id == SHARE
        assert session.title == "分享标题" and session.pwd == PWD
        assert session.state["stoken"] == STOKEN
        hit = hits_of(site, host, TOKEN_PATH, "POST")[0]
        body = body_of(hit)
        assert body["pwd_id"] == SHARE and body["passcode"] == PWD
        assert body[next(iter(cfg.token_extra))] is True
        pr = dict(p.split("=", 1) for p in cfg.pr_query.split("&"))
        assert hit.query["pr"] == pr["pr"] and hit.query["fr"] == "pc"
        assert header_of(seen[0][1], "User-Agent") == cfg.api_ua
        # an explicit code wins over the URL's ?pwd=
        again = resolver.open_session(f"https://{cfg.web_origin}/s/{SHARE}?pwd={PWD}", "zz99")
        assert again.pwd == "zz99"
        assert body_of(hits_of(site, host, TOKEN_PATH, "POST")[1])["passcode"] == "zz99"
        assert site.count() == 2
        assert guard.count == 0


def test_open_session_errors(site):
    add_token(site, stoken="")                                            # final answer: empty stoken
    add_token(site, status=400, code=14001, message="提取码错误", times=1)  # first answer
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        with pytest.raises(NetdiskPasswordRequired, match="提取码"):
            resolver.open_session(f"https://{QWEB}/s/{SHARE}")
        with pytest.raises(TransientError, match="分享凭证"):
            resolver.open_session(f"https://{QWEB}/s/{SHARE}")
        with pytest.raises(PermanentError, match="分享 ID"):
            resolver.open_session(f"https://{QWEB}/nothing")
        assert site.count() == 2
        assert guard.count == 0


# ---------------------------------------------------------------- listing
def test_quark_listing_params_and_mapping(site, monkeypatch):
    entries = [
        {"fid": "d1", "file_name": "子目录", "dir": True, "pdir_fid": "0",
         "share_fid_token": "dt", "updated_at": 1700000000},
        {"fid": FID, "fname": "a.bin", "size": 2048, "isdir": 0, "pdir_fid": "0",
         "share_fid_token": FTOKEN, "updated_at": "2026-01-02"},
        {"fid": "d2", "file_name": "目录2", "isdir": 1},
    ]
    site.add_json(QAPI, QDETAIL, {"status": 200, "code": 0, "data": {"list": entries}})
    site.add_json(QAPI, QDETAIL, {"status": 200, "data": {"list": []}}, query={"pdir_fid": "d1"})
    seen = capture(monkeypatch)
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        files = resolver.list(opened())
        assert [f.fid for f in files] == ["d1", FID, "d2"]
        folder, file, folder2 = files
        assert folder.is_dir and folder.name == "子目录" and folder.token == "dt"
        assert folder.modified == "1700000000"
        assert not file.is_dir and file.name == "a.bin" and file.size == 2048
        assert file.token == FTOKEN and file.modified == "2026-01-02"
        assert folder2.is_dir and folder2.size == 0
        query = hits_of(site, QAPI, QDETAIL)[0].query
        assert query["pwd_id"] == SHARE and query["stoken"] == STOKEN and query["pdir_fid"] == "0"
        assert query["ver"] == "2" and query["force"] == "0"
        assert query["_page"] == "1" and query["_size"] == "100"
        assert query["_fetch_banner"] == "0" and query["_fetch_share"] == "0"
        assert query["fetch_relate_conversation"] == "0" and query["_fetch_total"] == "1"
        assert query["_sort"] == "file_type:asc,file_name:asc"
        assert query["pr"] == "ucpro" and query["fr"] == "pc"
        url, headers = seen[0]
        assert quote(STOKEN, safe="") in url
        assert header_of(headers, "User-Agent") == quark().api_ua
        assert header_of(headers, "Origin") == "https://pan.quark.cn"
        assert header_of(headers, "Referer") == "https://pan.quark.cn/"
        assert resolver.list(opened(), "d1") == []
        assert hits_of(site, QAPI, QDETAIL)[1].query["pdir_fid"] == "d1"
        assert site.count() == 2
        assert guard.count == 0


def test_quark_listing_pagination(site):
    full = [{"fid": f"f{i}", "file_name": f"n{i}.bin", "size": i, "share_fid_token": f"t{i}"}
            for i in range(100)]
    site.add_json(QAPI, QDETAIL, {"status": 200, "data": {"list": [{"fid": "last", "file_name": "last.bin"}]}},
                  query={"_page": "2"})
    site.add_json(QAPI, QDETAIL, {"status": 200, "data": {"list": full}}, query={"_page": "1"})
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        files = resolver.list(opened())
        assert len(files) == 101 and files[-1].fid == "last"
        assert site.count(QAPI, QDETAIL) == 2                 # a page < 100 ends paging
        assert hits_of(site, QAPI, QDETAIL)[1].query["_page"] == "2"
        assert site.count() == 2
        assert guard.count == 0


def test_quark_listing_detail_info_fallback(site):
    site.add_json(QAPI, QDETAIL, {"status": 200, "data": {"detail_info": {"list": [
        {"fid": FID, "file_name": "a.bin", "size": 7, "share_fid_token": FTOKEN}]}}})
    with SS.local_only(site) as guard:
        files = resolver_for().list(opened())
        assert len(files) == 1 and files[0].size == 7 and files[0].token == FTOKEN
        assert site.count() == 1
        assert guard.count == 0


def test_uc_listing_path_origin_and_params(site, monkeypatch):
    site.add_json(UAPI, UDETAIL, {"status": 200, "data": {"list": [
        {"fid": FID, "file_name": "a.bin", "size": 9, "dir": False, "share_fid_token": FTOKEN}]}})
    seen = capture(monkeypatch)
    resolver = resolver_for(uc())
    with SS.local_only(site) as guard:
        files = resolver.list(opened("uc", pwd=PWD))
        assert len(files) == 1 and files[0].size == 9 and files[0].token == FTOKEN
        query = hits_of(site, UAPI, UDETAIL)[0].query
        assert query["entry"] == "ft" and query["pwd_id"] == SHARE and query["pdir_fid"] == "0"
        assert query["fetch_file_list"] == "1" and query["passcode"] == PWD
        assert query["_page"] == "1" and query["_size"] == "50"
        assert query["_fetch_total"] == "1" and query["_fetch_task"] == "1" and query["_fetch_share"] == "1"
        assert query["_sort"] == "" and query["stoken"] == STOKEN
        assert query["pr"] == "UCBrowser" and query["fr"] == "pc"
        url, headers = seen[0]
        assert quote(STOKEN, safe="") in url
        assert header_of(headers, "Origin") == "https://fast.uc.cn"
        assert header_of(headers, "Referer") == "https://fast.uc.cn/"
        assert header_of(headers, "User-Agent") == uc().api_ua
        assert site.count() == 1
        assert guard.count == 0


# ---------------------------------------------------------------- guest downloads
def test_guest_download_quark(site, monkeypatch):
    add_download(site, headers={"Set-Cookie": "__pugs=pugs-one; Path=/"})
    seen = capture(monkeypatch)
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        link = resolver.download_link(opened(), afile())
        assert link.url == f"https://{CDN}/file.bin"
        assert link.name == "a.bin" and link.size == 2048 and link.cleanup == ""
        assert link.headers["User-Agent"] == quark().guest_ua
        assert link.headers["Referer"] == "https://pan.quark.cn/"
        assert "__pugs=pugs-one" in link.headers["Cookie"]
        assert "Origin" not in link.headers
        hit = hits_of(site, QAPI, DOWNLOAD, "POST")[0]
        body = body_of(hit)
        assert body["fids"] == [FID] and body["fids_token"] == [FTOKEN]
        assert body["pwd_id"] == SHARE and body["stoken"] == STOKEN
        assert body["speedup_session"] == "" and body["token"] == ""
        assert hit.query["sys"] == "win32" and hit.query["ve"] == "3.23.2"
        assert header_of(seen[0][1], "User-Agent") == quark().guest_ua
        assert cookie_of(seen[0][1]) == ""                    # first guest request carries no cookie
        link2 = resolver.download_link(opened(), afile())
        assert "__pugs=pugs-one" in cookie_of(seen[1][1])     # the cached visitor cookie rides along
        assert "__pugs=pugs-one" in link2.headers["Cookie"]
        assert site.count() == 2
        assert guard.count == 0


def test_guest_download_uc_headers(site, monkeypatch):
    add_download(site, UAPI, headers={"Set-Cookie": "__pugs=pugs-uc; Path=/"})
    seen = capture(monkeypatch)
    resolver = resolver_for(uc())
    with SS.local_only(site) as guard:
        link = resolver.download_link(opened("uc"), afile())
        assert link.headers["User-Agent"] == uc().guest_ua
        assert link.headers["Sec-Ch-Ua"] == uc().guest_sec_ch_ua
        assert link.headers["Origin"] == "https://drive.uc.cn"
        assert link.headers["Referer"] == "https://drive.uc.cn/"
        assert "__pugs=pugs-uc" in link.headers["Cookie"]
        headers = seen[0][1]
        assert header_of(headers, "Sec-Ch-Ua") == uc().guest_sec_ch_ua
        assert header_of(headers, "Origin") == "https://drive.uc.cn"
        assert header_of(headers, "User-Agent") == uc().guest_ua
        body = body_of(hits_of(site, UAPI, DOWNLOAD, "POST")[0])
        assert body["fids"] == [FID] and body["fids_token"] == [FTOKEN]
        assert "speedup_session" not in body and "token" not in body
        assert site.count() == 1
        assert guard.count == 0


def test_guest_pugs_updated_per_response(site, monkeypatch):
    add_download(site, headers={"Set-Cookie": "__pugs=v2; Path=/"})            # later answer
    add_download(site, headers={"Set-Cookie": "__pugs=v1; Path=/"}, times=1)   # first answer
    seen = capture(monkeypatch)
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        link1 = resolver.download_link(opened(), afile())
        assert "__pugs=v1" in link1.headers["Cookie"]
        link2 = resolver.download_link(opened(), afile())
        assert "__pugs=v1" in cookie_of(seen[1][1])           # request 2 carries response 1's value
        assert "__pugs=v2" in link2.headers["Cookie"]         # link 2 binds to response 2's value
        assert site.count() == 2
        assert guard.count == 0


@pytest.mark.parametrize("code,message,exc,pattern", [
    (23018, "文件过大", NeedLoginError, "游客可下载大小上限"),
    (31001, "未登录", NeedLoginError, "登录态已失效"),
    (14001, "分享已失效", PermanentError, "分享失效或提取码错误"),
    (14001, "提取码错误", NetdiskPasswordRequired, "提取码"),
    (41020, "令牌过期", TransientError, "文件令牌已过期"),
    (50001, "系统繁忙", TransientError, "系统繁忙"),
])
def test_download_error_codes(site, code, message, exc, pattern):
    site.add_json(QAPI, DOWNLOAD, {"status": 400, "code": code, "message": message}, method="POST")
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        with pytest.raises(exc, match=pattern):
            resolver.download_link(opened(), afile())
        assert site.count() == 1
        assert guard.count == 0


# ---------------------------------------------------------------- logged-in downloads
@pytest.mark.parametrize("factory,host,domain", [(quark, QAPI, ".quark.cn"), (uc, UAPI, ".uc.cn")])
def test_login_download(site, monkeypatch, factory, host, domain):
    cfg = factory()
    add_download(site, host)
    resolver = resolver_for(cfg)
    login(resolver, site, host, domain)
    seen = capture(monkeypatch)
    with SS.local_only(site) as guard:
        link = resolver.download_link(opened(cfg.platform), afile())
        assert link.url == f"https://{CDN}/file.bin"
        assert "__pus=pus-val" in link.headers["Cookie"]
        assert "__puus=puus-new" in link.headers["Cookie"]    # renewed before the download
        assert link.headers["User-Agent"] == cfg.api_ua
        assert link.headers["Referer"] == cfg.web_origin + "/"
        if cfg.download_origin:
            assert link.headers["Origin"] == cfg.web_origin
        else:
            assert "Origin" not in link.headers
        requests_seen = [(u, h) for u, h in seen if DOWNLOAD in u]
        assert len(requests_seen) == 1
        assert "__pus=pus-val" in cookie_of(requests_seen[0][1])   # the jar rode the task session
        assert header_of(requests_seen[0][1], "User-Agent") == cfg.api_ua
        assert site.count(host, DOWNLOAD) == 1
        assert site.count(host, CONFIG_PATH) == 1
        assert guard.count == 0


def test_uc_video_preview_used(site, monkeypatch):
    play_url = f"https://{CDN}/play.mp4"
    site.add_json(UAPI, PREVIEW_PATH,
                  {"status": 200, "code": 0, "data": {"play_info": {"url": play_url, "size": 999}}})
    site.add_json(UAPI, PREVIEW_PATH, {"code": 0, "data": {"play_info": {"url": play_url, "size": 0}}},
                  query={"fid": "fid-small"})
    add_download(site, UAPI)
    resolver = resolver_for(uc())
    login(resolver, site, UAPI, ".uc.cn")
    seen = capture(monkeypatch)
    with SS.local_only(site) as guard:
        link = resolver.download_link(opened("uc"), afile("movie.mp4", size=111))
        assert link.url == play_url and link.size == 999 and link.name == "movie.mp4"
        assert link.headers["Origin"] == "https://drive.uc.cn"
        assert "__pus=pus-val" in link.headers["Cookie"]
        query = hits_of(site, UAPI, PREVIEW_PATH)[0].query
        assert query["pr"] == "UCBrowser" and query["fr"] == "h5"
        assert query["pwd_id"] == SHARE and query["stoken"] == STOKEN
        assert query["fid"] == FID and query["fid_token"] == FTOKEN
        preview = [(u, h) for u, h in seen if PREVIEW_PATH in u][0]
        assert header_of(preview[1], "Origin") == "https://drive.uc.cn"
        assert header_of(preview[1], "Referer") == "https://drive.uc.cn/"
        assert header_of(preview[1], "User-Agent") == uc().api_ua
        # play_info.size 0 falls back to the listing size; code==0 alone is a success too
        small = resolver.download_link(opened("uc"), afile("clip.mkv", fid="fid-small", size=555))
        assert small.url == play_url and small.size == 555
        assert site.count(UAPI, DOWNLOAD) == 0
        assert site.count(UAPI, PREVIEW_PATH) == 2
        assert guard.count == 0


def test_uc_video_preview_fallback_and_non_video(site):
    site.add_json(UAPI, PREVIEW_PATH, {"status": 400, "code": 41020, "message": "预览失败"})
    add_download(site, UAPI, url=f"https://{CDN}/normal.bin")
    resolver = resolver_for(uc())
    login(resolver, site, UAPI, ".uc.cn")
    with SS.local_only(site) as guard:
        link = resolver.download_link(opened("uc"), afile("movie.mp4"))
        assert link.url == f"https://{CDN}/normal.bin"        # preview refusal fell back
        assert site.count(UAPI, PREVIEW_PATH) == 1 and site.count(UAPI, DOWNLOAD) == 1
        again = resolver.download_link(opened("uc"), afile("pack.zip"))
        assert again.url == f"https://{CDN}/normal.bin"
        assert site.count(UAPI, PREVIEW_PATH) == 1            # a non-video never previews
        assert site.count(UAPI, DOWNLOAD) == 2
        assert guard.count == 0


# ---------------------------------------------------------------- quark's transfer fallback
def test_quark_transfer_fallback(site, monkeypatch):
    sleeps = []
    monkeypatch.setattr(NetdiskHttp, "sleep", lambda self, seconds: sleeps.append(seconds))
    site.add_json(QAPI, QDETAIL, {"status": 200, "data": {"list": [
        {"fid": FID, "file_name": "a.bin", "size": 2048, "pdir_fid": "dir-77", "share_fid_token": FTOKEN}]}})
    saved_bodies = []

    def saved_answer(hit):
        saved_bodies.append(body_of(hit))
        return json_answer({"status": 200, "data": [{"download_url": f"https://{CDN}/saved.bin",
                                                     "file_name": "a.bin", "size": 2048}]})(hit)

    site.add(QAPI, DOWNLOAD, saved_answer, method="POST")                       # the saved copy's link
    site.add_json(QAPI, DOWNLOAD, {"status": 400, "code": 99999, "message": "暂不支持直接下载"},
                  method="POST", times=1)                                       # the direct refusal
    site.add_json(QAPI, SORT_PATH, {"status": 200, "data": {"list": [
        {"fid": "other", "file_name": "别的目录", "dir": True}]}})               # root absent -> create
    mkdir_bodies = []

    def mkdir_answer(hit):
        body = body_of(hit)
        mkdir_bodies.append(body)
        fid = "root-fid" if body["file_name"] == TRANSFER_ROOT_NAME else "sub-fid"
        return json_answer({"status": 200, "data": {"fid": fid}})(hit)

    site.add(QAPI, FILE_PATH, mkdir_answer, method="POST")
    site.add_json(QAPI, SAVE_PATH, {"status": 200, "data": {"task_id": "task-1"}}, method="POST")
    site.add_json(QAPI, TASK_PATH, {"status": 200, "data": {
        "finished_at": 1700000001, "status": 2, "save_as": {"save_as_top_fids": ["saved-fid"]}}})
    site.add_json(QAPI, TASK_PATH, {"status": 200, "data": {"finished_at": 0, "status": 1}}, times=1)
    site.add_json(QAPI, DELETE_PATH, {"status": 200, "data": {}}, method="POST")
    resolver = resolver_for()
    login(resolver, site)
    with SS.local_only(site) as guard:
        files = resolver.list(opened())                     # remembers the file's source directory
        link = resolver.download_link(opened(), files[0])
        assert link.url == f"https://{CDN}/saved.bin" and link.cleanup == "sub-fid"
        assert "__pus=pus-val" in link.headers["Cookie"]
        save = body_of(hits_of(site, QAPI, SAVE_PATH, "POST")[0])
        assert save["pwd_id"] == SHARE and save["stoken"] == STOKEN
        assert save["pdir_fid"] == "dir-77" and save["to_pdir_fid"] == "sub-fid"
        assert save["fid_list"] == [FID] and save["fid_token_list"] == [FTOKEN] and save["scene"] == "link"
        assert mkdir_bodies[0] == {"pdir_fid": "0", "file_name": TRANSFER_ROOT_NAME,
                                   "dir_path": "", "dir_init_lock": False}
        assert mkdir_bodies[1]["pdir_fid"] == "root-fid"
        parts = mkdir_bodies[1]["file_name"].split("_")
        assert len(parts) == 3 and parts[0] == "tr" and parts[1].isdigit() and parts[2].isdigit()
        assert 0 <= int(parts[2]) <= 999999
        assert saved_bodies == [{"fids": ["saved-fid"]}]    # the saved copy: fids only
        sort_query = hits_of(site, QAPI, SORT_PATH)[0].query
        assert sort_query["pdir_fid"] == "0" and sort_query["_size"] == "100"
        assert sort_query["_fetch_sub_dirs"] == "0" and sort_query["_fetch_total"] == "1"
        assert sort_query["_sort"] == "file_type:asc,updated_at:desc" and sort_query["uc_param_str"] == ""
        task_hits = hits_of(site, QAPI, TASK_PATH)
        assert len(task_hits) == 2                          # pending once, finished once
        assert task_hits[0].query["task_id"] == "task-1" and task_hits[0].query["retry_index"] == "0"
        assert sleeps == [1.0]
        resolver.cleanup(link.cleanup)
        delete_hit = hits_of(site, QAPI, DELETE_PATH, "POST")[0]
        assert body_of(delete_hit) == {"action_type": 2, "filelist": ["sub-fid"], "exclude_fids": []}
        assert delete_hit.query["uc_param_str"] == ""
        assert site.count() == 11
        assert guard.count == 0


def test_transfer_existing_root_and_uc_without_fallback(site, monkeypatch):
    monkeypatch.setattr(NetdiskHttp, "sleep", lambda self, seconds: None)
    site.add_json(QAPI, SORT_PATH, {"status": 200, "data": {"list": [
        {"fid": "root-existing", "file_name": TRANSFER_ROOT_NAME, "isdir": 1}]}})
    mkdir_bodies = []

    def mkdir_answer(hit):
        mkdir_bodies.append(body_of(hit))
        return json_answer({"status": 200, "data": {"fid": "sub2"}})(hit)

    site.add(QAPI, FILE_PATH, mkdir_answer, method="POST")
    site.add_json(QAPI, SAVE_PATH, {"status": 200, "data": {"task_id": "t2"}}, method="POST")
    site.add_json(QAPI, TASK_PATH, {"status": 200, "data": {
        "task_status": 2, "save_as": {"save_as_top_fids": ["saved2"]}}})
    site.add(QAPI, DOWNLOAD, json_answer({"status": 200, "data": [
        {"download_url": f"https://{CDN}/s2.bin"}]}), method="POST")
    site.add_json(QAPI, DOWNLOAD, {"status": 400, "code": 99999, "message": "拒绝"}, method="POST", times=1)
    resolver = resolver_for()
    login(resolver, site)
    with SS.local_only(site) as guard:
        link = resolver.download_link(opened(), afile())    # never listed: source dir falls back to "0"
        assert link.url == f"https://{CDN}/s2.bin" and link.cleanup == "sub2"
        assert len(mkdir_bodies) == 1 and mkdir_bodies[0]["pdir_fid"] == "root-existing"
        assert mkdir_bodies[0]["file_name"].startswith("tr_")
        assert body_of(hits_of(site, QAPI, SAVE_PATH, "POST")[0])["pdir_fid"] == "0"
        assert site.count(QAPI, FILE_PATH) == 1             # the existing root was not re-created
        # UC has no transfer fallback: the direct refusal surfaces untouched
        site.add_json(UAPI, DOWNLOAD, {"status": 400, "code": 99999, "message": "拒绝"}, method="POST")
        uc_resolver = resolver_for(uc())
        login(uc_resolver, site, UAPI, ".uc.cn")
        with pytest.raises(TransientError, match="拒绝"):
            uc_resolver.download_link(opened("uc"), afile())
        assert site.count(UAPI, SAVE_PATH) == 0 and site.count(UAPI, SORT_PATH) == 0
        assert guard.count == 0


# ---------------------------------------------------------------- __puus renewal
def test_refresh_renews_and_coalesces(site, monkeypatch):
    add_download(site)
    resolver = resolver_for(refresh_interval=0.0)
    resolver.http.session.cookies.set("__pus", "pus-val", domain=".quark.cn", path="/")
    resolver.http.session.cookies.set("__puus", "puus-old", domain=".quark.cn", path="/")
    site.add_json(QAPI, CONFIG_PATH, {"status": 200, "data": {}},
                  headers={"Set-Cookie": "__puus=puus-new; Path=/"})
    seen = capture(monkeypatch)
    with SS.local_only(site) as guard:
        resolver.download_link(opened(), afile())
        assert site.count(QAPI, CONFIG_PATH) == 1
        config_req = [(u, h) for u, h in seen if CONFIG_PATH in u][0]
        cookie = cookie_of(config_req[1])
        assert "__pus=pus-val" in cookie and "__puus" not in cookie   # dropped before /config
        assert header_of(config_req[1], "User-Agent") == quark().api_ua
        assert header_of(config_req[1], "Referer") == "https://pan.quark.cn/"
        jar = {c.name: c.value for c in resolver.http.session.cookies}
        assert jar["__puus"] == "puus-new" and jar["__pus"] == "pus-val"
        resolver.download_link(opened(), afile())                     # interval 0: renew again
        assert site.count(QAPI, CONFIG_PATH) == 2
        # the default interval: the first logged-in call renews once, later calls skip
        steady = resolver_for()
        steady.http.session.cookies.set("__pus", "pus-val", domain=".quark.cn", path="/")
        before = site.count(QAPI, CONFIG_PATH)
        steady.download_link(opened(), afile())
        steady.download_link(opened(), afile())
        assert site.count(QAPI, CONFIG_PATH) == before + 1
        # a guest never renews
        guest = resolver_for()
        guest.download_link(opened(), afile())
        assert site.count(QAPI, CONFIG_PATH) == before + 1
        assert guard.count == 0


# ---------------------------------------------------------------- login detection and no-request paths
def test_guest_when_no_pus_and_cheap_refusals(site, monkeypatch):
    add_download(site, headers={"Set-Cookie": "__pugs=p; Path=/"})
    site.add_json(QAPI, DELETE_PATH, {"status": 500, "message": "拒绝"}, method="POST", status=500)
    seen = capture(monkeypatch)
    puus_only = resolver_for()
    puus_only.http.session.cookies.set("__puus", "only-puus", domain=".quark.cn", path="/")
    foreign = resolver_for()
    foreign.http.session.cookies.set("__pus", "foreign", domain=".example.com", path="/")
    with SS.local_only(site) as guard:
        link = puus_only.download_link(opened(), afile())
        assert link.headers["User-Agent"] == quark().guest_ua
        assert cookie_of(seen[0][1]) == ""                  # no login cookie on the bare session
        link2 = foreign.download_link(opened(), afile())    # __pus of a foreign domain is no login
        assert link2.headers["User-Agent"] == quark().guest_ua
        assert "__pus" not in cookie_of(seen[1][1])
        assert site.count(QAPI, CONFIG_PATH) == 0
        before = site.count()
        with pytest.raises(UnsupportedError, match="文件夹"):
            puus_only.download_link(opened(), NetdiskFile(fid="d", name="dir", is_dir=True))
        puus_only.cleanup("")
        assert site.count() == before                       # both cost no request
        puus_only.cleanup("junk-fid")                       # a failing delete stays silent
        assert body_of(hits_of(site, QAPI, DELETE_PATH, "POST")[0])["filelist"] == ["junk-fid"]
        assert guard.count == 0
