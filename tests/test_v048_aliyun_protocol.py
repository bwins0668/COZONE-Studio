"""v0.48: the 阿里云盘 (aliyun) share protocol against handwritten offline fixtures.

SiteServer answers api.alipan.com / auth.alipan.com / www.alipan.com / cdn.alipan.com on
127.0.0.1; every test runs inside local_only and asserts the guard stayed clean.  Request
headers are captured by wrapping HTTPAdapter.send *after* rewrite_transport (the server's Hit
records no headers).  Multi-answer sequences are added in reverse: the final-state fixture
first, the earlier one with ``times`` on top (the last added wins ties).  Listing is anonymous
(only x-share-token); downloading needs the Bearer access_token; 4011 re-issues the share token
and 4012 renews the access token, each retried exactly once.
"""
from __future__ import annotations

import json

import pytest
import requests
import requests.adapters

from cozone.core.errors import (
    NeedLoginError, PermanentError, RateLimitedError, TransientError, UnsupportedError,
)
from cozone.engines import aliyun
from cozone.engines.aliyun import (
    ANON_PATH, AUTH_TOKEN_PATH, CANARY, DOWNLOAD_PATH, LIST_PATH, TOKEN_PATH, UA, WEB_ORIGIN,
    AliyunResolver, folder_id_of, share_id_of,
)
from cozone.engines.netdisk import NetdiskFile, NetdiskHttp, NetdiskPasswordRequired, NetdiskSession
from tests import site_server as SS

API, AUTH, WEB, CDN = "api.alipan.com", "auth.alipan.com", "www.alipan.com", "cdn.alipan.com"
HOSTS = [API, AUTH, WEB, CDN]
SHARE = "Ab12cdEf"
PWD = "ab12"
FID, DRIVE = "file-001", "drive-77"
SHARE_TOKEN = "share-tok"
ACCESS, REFRESH = "acc-old", "ref-old"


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


def resolver_for(access="", refresh=""):
    return AliyunResolver(NetdiskHttp(requests.Session(), ua="engine-ua"),
                          access_token=access, refresh_token=refresh)


def opened(pwd="", token=SHARE_TOKEN):
    return NetdiskSession(platform="aliyun", share_id=SHARE, title="分享标题", pwd=pwd, root_id="root",
                          state={"share_token": token, "pwd": pwd})


def afile(name="a.bin", fid=FID, drive=DRIVE, size=2048):
    return NetdiskFile(fid=fid, name=name, size=size, token=drive)


def entry(fid=FID, name="a.bin", size=2048, kind="file", drive=DRIVE, updated="2026-01-02"):
    return {"file_id": fid, "name": name, "size": size, "type": kind, "drive_id": drive, "updated_at": updated}


def add_anonymous(server, info=None, share_id=SHARE, **kw):
    body = info if info is not None else {"share_name": "分享标题", "has_pwd": False}
    server.add_json(API, ANON_PATH, body, method="POST", query={"share_id": share_id}, **kw)


def add_token(server, token=SHARE_TOKEN, **kw):
    server.add_json(API, TOKEN_PATH, {"share_token": token}, method="POST", **kw)


def add_list(server, items, next_marker="", **kw):
    server.add_json(API, LIST_PATH, {"items": items, "next_marker": next_marker}, method="POST", **kw)


def add_download(server, url=None, **kw):
    server.add_json(API, DOWNLOAD_PATH, {"download_url": url or f"https://{CDN}/file.bin"}, method="POST", **kw)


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


# ---------------------------------------------------------------- url parsing and constants
def test_share_id_and_folder_id(site):
    with SS.local_only(site) as guard:
        for host in ("www.alipan.com", "alipan.com", "www.aliyundrive.com", "aliyundrive.com"):
            assert share_id_of(f"https://{host}/s/{SHARE}") == SHARE
            assert share_id_of(f"https://{host}/s/{SHARE}?pwd={PWD}") == SHARE
            assert share_id_of(f"https://{host}/s/{SHARE}/folder/{FID}") == SHARE
            assert folder_id_of(f"https://{host}/s/{SHARE}/folder/{FID}") == FID
        assert folder_id_of(f"https://{WEB}/s/{SHARE}") == ""
        assert share_id_of(f"https://{WEB}/nothing") == ""
        assert share_id_of("") == "" and folder_id_of("") == ""
        assert site.count() == 0
        assert guard.count == 0


def test_resolver_constants(site):
    with SS.local_only(site) as guard:
        assert aliyun.API_BASE == "https://api.alipan.com"
        assert aliyun.AUTH_BASE + aliyun.AUTH_TOKEN_PATH == "https://auth.alipan.com/v2/account/token"
        assert aliyun.WEB_ORIGIN == "https://www.alipan.com"
        assert aliyun.UA.startswith("Mozilla/5.0") and "Chrome/131.0.0.0" in aliyun.UA
        assert aliyun.CANARY == "client=web,app=share,version=v2.3.1"
        resolver = resolver_for()
        assert resolver.platform == "aliyun" and resolver.supports_guest_download is False
        assert resolver.access_token == "" and resolver.refresh_token == ""
        assert site.count() == 0
        assert guard.count == 0


# ---------------------------------------------------------------- opening a share
def test_open_session_anonymous_token_and_headers(site, monkeypatch):
    add_anonymous(site, {"share_name": "分享标题", "has_pwd": False})
    add_token(site)
    seen = capture(monkeypatch)
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        session = resolver.open_session(f"https://{WEB}/s/{SHARE}")
        assert session.platform == "aliyun" and session.share_id == SHARE
        assert session.title == "分享标题" and session.pwd == "" and session.root_id == "root"
        assert session.state["share_token"] == SHARE_TOKEN
        anon = hits_of(site, API, ANON_PATH, "POST")[0]
        assert anon.query["share_id"] == SHARE and body_of(anon) == {"share_id": SHARE}
        assert body_of(hits_of(site, API, TOKEN_PATH, "POST")[0]) == {"share_id": SHARE, "share_pwd": ""}
        headers = seen[0][1]
        assert header_of(headers, "x-share-token") == ""        # anonymous: no share token
        assert header_of(headers, "Authorization") == ""        # anonymous: no Bearer
        assert header_of(headers, "X-Canary") == CANARY         # but always the client id
        assert header_of(headers, "User-Agent") == UA
        assert header_of(headers, "Origin") == WEB_ORIGIN
        assert header_of(headers, "Referer") == WEB_ORIGIN + "/"
        assert header_of(seen[1][1], "x-share-token") == ""     # get_share_token is anonymous too
        assert site.count() == 2
        assert guard.count == 0


def test_open_session_has_pwd(site):
    add_anonymous(site, {"share_name": "私密分享", "has_pwd": True})
    add_token(site)
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        with pytest.raises(NetdiskPasswordRequired, match="提取码"):
            resolver.open_session(f"https://{WEB}/s/{SHARE}")
        assert site.count(API, TOKEN_PATH) == 0                 # no code -> never asked for a token
        assert site.count() == 1
        session = resolver.open_session(f"https://{WEB}/s/{SHARE}", PWD)
        assert session.pwd == PWD and session.state["share_token"] == SHARE_TOKEN
        assert body_of(hits_of(site, API, TOKEN_PATH, "POST")[0])["share_pwd"] == PWD
        again = resolver.open_session(f"https://{WEB}/s/{SHARE}?pwd={PWD}", "zz99")
        assert again.pwd == "zz99"                              # an explicit code wins over ?pwd=
        assert body_of(hits_of(site, API, TOKEN_PATH, "POST")[1])["share_pwd"] == "zz99"
        assert site.count() == 5
        assert guard.count == 0


def test_open_session_folder_root(site):
    add_anonymous(site)
    add_token(site)
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        session = resolver.open_session(f"https://{WEB}/s/{SHARE}/folder/{FID}")
        assert session.share_id == SHARE and session.root_id == FID
        assert site.count() == 2
        assert guard.count == 0


def test_open_session_title_fallbacks(site):
    add_anonymous(site, {"share_title": "标题二"}, share_id="sTitle")
    add_anonymous(site, {"display_name": "标题三"}, share_id="sDisplay")
    add_anonymous(site, {"has_pwd": False}, share_id="sNone")
    add_token(site)
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        assert resolver.open_session(f"https://{WEB}/s/sTitle").title == "标题二"
        assert resolver.open_session(f"https://{WEB}/s/sDisplay").title == "标题三"
        assert resolver.open_session(f"https://{WEB}/s/sNone").title == "阿里云盘分享"
        assert site.count() == 6
        assert guard.count == 0


def test_open_session_empty_token(site):
    add_anonymous(site)
    add_token(site, token="")
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        with pytest.raises(TransientError, match="分享令牌"):
            resolver.open_session(f"https://{WEB}/s/{SHARE}")
        assert site.count() == 2
        assert guard.count == 0


def test_open_session_bad_url(site):
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        with pytest.raises(PermanentError, match="分享 ID"):
            resolver.open_session(f"https://{WEB}/nothing")
        assert site.count() == 0
        assert guard.count == 0


# ---------------------------------------------------------------- listing
def test_list_params_mapping_headers(site, monkeypatch):
    add_list(site, [entry(fid="d1", name="子目录", size=0, kind="folder", drive="drv-d", updated="2026-01-01"),
                    entry()])
    seen = capture(monkeypatch)
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        files = resolver.list(opened())
        assert [f.fid for f in files] == ["d1", FID]
        folder, file = files
        assert folder.is_dir and folder.name == "子目录" and folder.size == 0 and folder.token == "drv-d"
        assert folder.modified == "2026-01-01"
        assert not file.is_dir and file.name == "a.bin" and file.size == 2048
        assert file.token == DRIVE and file.modified == "2026-01-02"   # drive_id rides as the token
        assert body_of(hits_of(site, API, LIST_PATH, "POST")[0]) == {
            "share_id": SHARE, "parent_file_id": "root", "limit": 100,
            "order_by": "name", "order_direction": "ASC", "marker": ""}
        headers = seen[0][1]
        assert header_of(headers, "x-share-token") == SHARE_TOKEN
        assert header_of(headers, "X-Canary") == CANARY
        assert header_of(headers, "User-Agent") == UA
        assert header_of(headers, "Authorization") == ""        # listing stays anonymous
        assert site.count() == 1
        assert guard.count == 0


def test_list_pagination(site):
    add_list(site, [entry(fid="f2", name="n2.bin")], next_marker="")             # final page
    add_list(site, [entry(fid="f1", name="n1.bin")], next_marker="m2", times=1)   # first page
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        files = resolver.list(opened())
        assert [f.fid for f in files] == ["f1", "f2"]
        assert body_of(hits_of(site, API, LIST_PATH, "POST")[1])["marker"] == "m2"
        assert site.count() == 2                                # an empty next_marker ends paging
        assert guard.count == 0


def test_list_subdir(site):
    add_list(site, [])
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        assert resolver.list(opened(), "d1") == []
        assert body_of(hits_of(site, API, LIST_PATH, "POST")[0])["parent_file_id"] == "d1"
        assert site.count() == 1
        assert guard.count == 0


# ---------------------------------------------------------------- download needs a login
def test_download_requires_login(site):
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        with pytest.raises(NeedLoginError, match="需要登录"):
            resolver.download_link(opened(), afile())
        with pytest.raises(UnsupportedError, match="文件夹"):
            resolver.download_link(opened(), NetdiskFile(fid="d", name="dir", is_dir=True))
        assert site.count() == 0                                # both refusals cost no request
        assert guard.count == 0


# ---------------------------------------------------------------- logged-in download
def test_login_download_protocol(site, monkeypatch):
    add_download(site)
    seen = capture(monkeypatch)
    resolver = resolver_for(ACCESS, REFRESH)
    with SS.local_only(site) as guard:
        link = resolver.download_link(opened(), afile())
        assert link.url == f"https://{CDN}/file.bin"
        assert link.name == "a.bin" and link.size == 2048 and link.cleanup == ""
        assert link.headers == {"User-Agent": UA, "Referer": WEB_ORIGIN + "/"}
        assert body_of(hits_of(site, API, DOWNLOAD_PATH, "POST")[0]) == {
            "drive_id": DRIVE, "file_id": FID, "expire_sec": 600, "share_id": SHARE}
        headers = seen[0][1]
        assert header_of(headers, "Authorization") == f"Bearer {ACCESS}"
        assert header_of(headers, "x-share-token") == SHARE_TOKEN
        assert header_of(headers, "X-Canary") == CANARY
        assert header_of(headers, "User-Agent") == UA
        assert site.count() == 1
        assert guard.count == 0


def test_download_url_fallback(site):
    site.add_json(API, DOWNLOAD_PATH, {"url": f"https://{CDN}/x.bin"}, method="POST")
    resolver = resolver_for(ACCESS, REFRESH)
    with SS.local_only(site) as guard:
        link = resolver.download_link(opened(), afile())
        assert link.url == f"https://{CDN}/x.bin"               # download_url absent -> url
        assert site.count() == 1
        assert guard.count == 0


# ---------------------------------------------------------------- token renewal
def test_share_token_expired_retry(site, monkeypatch):
    add_anonymous(site)
    add_token(site, token="tok-2")                              # the re-issued token
    add_token(site, token="tok-1", times=1)                     # open_session's token
    add_list(site, [entry()])                                   # the retry succeeds
    site.add_json(API, LIST_PATH, {"code": 4011, "message": "分享令牌已过期"}, method="POST", times=1)
    seen = capture(monkeypatch)
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        session = resolver.open_session(f"https://{WEB}/s/{SHARE}", PWD)
        files = resolver.list(session)
        assert [f.fid for f in files] == [FID]
        assert site.count(API, TOKEN_PATH) == 2                 # opened once, re-issued once
        assert site.count(API, LIST_PATH) == 2
        list_reqs = [(u, h) for u, h in seen if LIST_PATH in u]
        assert header_of(list_reqs[0][1], "x-share-token") == "tok-1"
        assert header_of(list_reqs[1][1], "x-share-token") == "tok-2"
        assert body_of(hits_of(site, API, TOKEN_PATH, "POST")[1])["share_pwd"] == PWD
        assert session.state["share_token"] == "tok-2"
        assert site.count() == 5
        assert guard.count == 0


def test_access_expired_renew(site, monkeypatch):
    add_download(site)                                          # the retry succeeds
    site.add_json(API, DOWNLOAD_PATH, {"code": 4012, "message": "登录已失效"}, method="POST", times=1)
    site.add_json(AUTH, AUTH_TOKEN_PATH,
                  {"access_token": "acc-new", "refresh_token": "ref-new", "expires_in": 7200}, method="POST")
    seen = capture(monkeypatch)
    resolver = resolver_for(ACCESS, REFRESH)
    with SS.local_only(site) as guard:
        link = resolver.download_link(opened(), afile())
        assert link.url == f"https://{CDN}/file.bin"
        assert resolver.access_token == "acc-new" and resolver.refresh_token == "ref-new"
        assert body_of(hits_of(site, AUTH, AUTH_TOKEN_PATH, "POST")[0]) == {
            "refresh_token": REFRESH, "grant_type": "refresh_token"}
        dl_reqs = [(u, h) for u, h in seen if DOWNLOAD_PATH in u]
        assert header_of(dl_reqs[0][1], "Authorization") == f"Bearer {ACCESS}"
        assert header_of(dl_reqs[1][1], "Authorization") == "Bearer acc-new"
        auth_req = [(u, h) for u, h in seen if AUTH_TOKEN_PATH in u][0]
        assert header_of(auth_req[1], "X-Canary") == CANARY     # every request carries the client id
        assert site.count(API, DOWNLOAD_PATH) == 2
        assert site.count(AUTH, AUTH_TOKEN_PATH) == 1
        assert site.count() == 3
        assert guard.count == 0


def test_access_expired_no_refresh(site):
    site.add_json(API, DOWNLOAD_PATH, {"code": 4012, "message": "登录已失效"}, method="POST")
    resolver = resolver_for(ACCESS, "")
    with SS.local_only(site) as guard:
        with pytest.raises(NeedLoginError, match="登录已失效"):
            resolver.download_link(opened(), afile())
        assert site.count(AUTH) == 0                            # no refresh token -> no renew attempt
        assert site.count(API, DOWNLOAD_PATH) == 1
        assert site.count() == 1
        assert guard.count == 0


# ---------------------------------------------------------------- error-code mapping
@pytest.mark.parametrize("code,exc,pattern", [
    ("SharePwdIncorrect", NetdiskPasswordRequired, "提取码"),
    ("ShareLink.Expired", PermanentError, "过期"),
    ("TooManyRequests", RateLimitedError, "频繁"),
    ("NotFound.ShareLink", PermanentError, "不存在"),
])
def test_error_codes(site, code, exc, pattern):
    site.add_json(API, LIST_PATH, {"code": code, "message": "服务端拒绝"}, method="POST")
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        with pytest.raises(exc, match=pattern):
            resolver.list(opened())
        assert site.count() == 1
        assert guard.count == 0
