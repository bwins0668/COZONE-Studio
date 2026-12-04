"""v0.48: the 123 云盘 (pan123) share protocol against handwritten offline fixtures.

SiteServer answers yun.123pan.cn / www.123865.com / www.123pan.com / cdn.123pan.cn on
127.0.0.1; every test runs inside local_only and asserts the guard stayed clean.  Request
headers are captured by wrapping HTTPAdapter.send *after* rewrite_transport (the server's Hit
records no headers).  The sign expectations are recomputed independently with zlib.crc32 and
time.gmtime (never through the engine's own helpers).  auto_redirect probes carry
``Range: bytes=0-0``, so their fixtures answer 206 (a 200 fixture would be sliced to 1 byte).
"""
from __future__ import annotations

import base64
import json
import re
import time
import zlib
from urllib.parse import urlsplit

import pytest
import requests
import requests.adapters

from cozone.core.errors import NeedLoginError, PermanentError, TransientError, UnsupportedError
from cozone.engines import pan123
from cozone.engines.netdisk import NetdiskFile, NetdiskHttp, NetdiskPasswordRequired, NetdiskSession
from cozone.engines.pan123 import (
    DART_UA, DOWNLOAD_PATH, REFERER, SHARE_PATH, WEB_UA, Pan123Resolver, share_id_of, sign,
)
from tests import site_server as SS

API, DL = "yun.123pan.cn", "www.123865.com"
WEB, CDN = "www.123pan.com", "cdn.123pan.cn"
HOSTS = [API, DL, WEB, CDN]
KEY = "Ab12cd-34Ef"
PWD = "ab12"
FID, FLAG, ETAG = "10086", "1816216065-0", "etag-abc"
TOKEN = "jwt-token-xyz"
TABLE = "adefghlmyijnopkqrstubcvwsz"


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


def resolver_for(token=""):
    return Pan123Resolver(NetdiskHttp(requests.Session(), ua="engine-ua"), token=token)


def opened(pwd=""):
    return NetdiskSession(platform="pan123", share_id=KEY, title="分享标题", pwd=pwd, root_id="0")


def afile(token=FLAG):
    return NetdiskFile(fid=FID, name="a.bin", size=2048, token=token)


def entry(fid=FID, name="a.bin", size=2048, kind=0, flag=FLAG, etag=ETAG, updated="2026-01-02"):
    return {"FileId": fid, "FileName": name, "Size": size, "Type": kind, "S3KeyFlag": flag,
            "Etag": etag, "StorageNode": "node1", "UpdateAt": updated}


def add_page(server, entries, nxt="-1", query=None, **kw):
    data = {"code": 0, "data": {"Expired": False, "InfoList": entries, "Next": nxt}}
    server.add_json(API, SHARE_PATH, data, query=query if query is not None else {"shareKey": KEY}, **kw)


def add_download(server, url, **kw):
    server.add_json(DL, DOWNLOAD_PATH, {"code": 0, "data": {"DownloadURL": url}}, method="POST", **kw)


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


def crc(text):
    return format(zlib.crc32(text.encode("utf-8")) & 0xFFFFFFFF, "08x")


def stamp_of(ts):
    return time.strftime("%Y%m%d%H%M", time.gmtime(int(ts) + 57600))


def key_of(ts):
    return crc("".join(TABLE[int(c)] for c in stamp_of(ts)))


# ---------------------------------------------------------------- the signature
def test_sign_known_vector(site):
    ts, rnd, path = 1700000000, 1234567, DOWNLOAD_PATH
    with SS.local_only(site) as guard:
        key, value = sign(path, ts=ts, random=rnd)
        stamp = stamp_of(ts)
        assert len(stamp) == 12 and stamp.isdigit()
        expected_key = crc("".join(TABLE[int(c)] for c in stamp))
        assert key == expected_key
        assert value == f"{ts}-{rnd}-{crc(f'{ts}|{rnd}|{path}|web|3|{expected_key}')}"
        assert re.fullmatch(rf"{ts}-{rnd}-[0-9a-f]{{8}}", value)
        assert sign(path, ts=ts, random=rnd) == (key, value)      # deterministic
        other_key, other_value = sign("/other/path", ts=ts, random=rnd)
        assert other_key == key and other_value != value          # the path only enters auth-value
        assert site.count() == 0
        assert guard.count == 0


def test_sign_defaults_and_table(site):
    with SS.local_only(site) as guard:
        assert pan123.SIGN_TABLE == TABLE and len(TABLE) == 26
        key, value = sign("/p")
        ts_s, rnd_s, crc_s = value.split("-")
        assert abs(int(ts_s) - time.time()) < 5                   # ts defaults to now
        assert 0 <= int(rnd_s) <= 9999999                         # random defaults to 0..9999999
        assert re.fullmatch(r"[0-9a-f]{8}", key) and re.fullmatch(r"[0-9a-f]{8}", crc_s)
        assert key == key_of(ts_s)                                # the table mapping, digit by digit
        assert crc_s == crc(f"{ts_s}|{rnd_s}|/p|web|3|{key}")
        assert site.count() == 0
        assert guard.count == 0


def test_share_id_of(site):
    with SS.local_only(site) as guard:
        for host in ("www.123pan.com", "123pan.cn", "www.123684.com", "www.123865.com"):
            assert share_id_of(f"https://{host}/s/{KEY}?pwd={PWD}") == KEY
            assert share_id_of(f"https://{host}/s/{KEY}/") == KEY
        assert share_id_of(f"https://share.123pan.cn/123pan/{KEY}") == KEY
        assert share_id_of(f"https://{WEB}/nothing") == ""
        assert share_id_of(f"https://{WEB}/s/nodash") == ""
        assert share_id_of("") == ""
        assert site.count() == 0
        assert guard.count == 0


# ---------------------------------------------------------------- opening a share (anonymous)
def test_open_session_anonymous_headers_and_params(site, monkeypatch):
    add_page(site, [entry()])
    seen = capture(monkeypatch)
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        assert resolver.platform == "pan123" and resolver.supports_guest_download is False
        session = resolver.open_session(f"https://{WEB}/s/{KEY}")
        assert session.platform == "pan123" and session.share_id == KEY
        assert session.title == "a.bin" and session.pwd == "" and session.root_id == "0"
        query = hits_of(site, API, SHARE_PATH)[0].query
        assert query["limit"] == "100" and query["next"] == "0"
        assert query["orderBy"] == "file_name" and query["orderDirection"] == "asc"
        assert query["shareKey"] == KEY and query["ParentFileId"] == "0" and query["Page"] == "1"
        assert "SharePwd" not in query                            # 无码不能传空 SharePwd
        headers = seen[0][1]
        assert header_of(headers, "User-Agent") == DART_UA        # the anonymous Dart UA
        assert header_of(headers, "auth-key") == ""               # no signature, no Bearer
        assert header_of(headers, "authorization") == ""
        assert header_of(headers, "platform") == ""
        assert site.count() == 1
        assert guard.count == 0


def test_open_session_pwd_and_title(site):
    add_page(site, [entry(), entry(fid="d1", name="子目录", kind=1)])          # 2 entries: generic title
    add_page(site, [entry()], query={"shareKey": KEY, "SharePwd": PWD})
    add_page(site, [entry(name="b.bin")], query={"shareKey": KEY, "SharePwd": "zz99"})
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        plain = resolver.open_session(f"https://{WEB}/s/{KEY}")
        assert plain.title == "123 云盘分享" and plain.pwd == ""
        coded = resolver.open_session(f"https://{WEB}/s/{KEY}?pwd={PWD}")
        assert coded.pwd == PWD and coded.title == "a.bin"
        assert hits_of(site, API, SHARE_PATH)[1].query["SharePwd"] == PWD
        explicit = resolver.open_session(f"https://{WEB}/s/{KEY}?pwd={PWD}", "zz99")
        assert explicit.pwd == "zz99"                             # an explicit code wins
        assert hits_of(site, API, SHARE_PATH)[2].query["SharePwd"] == "zz99"
        assert site.count() == 3
        assert guard.count == 0


# ---------------------------------------------------------------- listing
def test_listing_mapping_and_subdir(site):
    add_page(site, [entry(fid="d1", name="子目录", size=0, kind=1, flag="", etag="", updated="2026-01-01"),
                    entry()], query={"shareKey": KEY, "ParentFileId": "0"})
    add_page(site, [], query={"shareKey": KEY, "ParentFileId": "d1"})
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        files = resolver.list(opened())
        assert [f.fid for f in files] == ["d1", FID]
        folder, file = files
        assert folder.is_dir and folder.name == "子目录" and folder.size == 0 and folder.token == ""
        assert folder.modified == "2026-01-01"
        assert not file.is_dir and file.name == "a.bin" and file.size == 2048
        assert file.token == FLAG and file.modified == "2026-01-02"   # token keeps S3KeyFlag
        assert resolver.list(opened(), "d1") == []
        assert hits_of(site, API, SHARE_PATH)[1].query["ParentFileId"] == "d1"
        assert site.count() == 2
        assert guard.count == 0


def test_listing_pagination_next_cursor(site):
    add_page(site, [entry(fid="f1", name="n1.bin")], nxt="100", query={"shareKey": KEY, "Page": "1"})
    add_page(site, [entry(fid="f2", name="n2.bin")], nxt="-1",
             query={"shareKey": KEY, "Page": "2", "next": "100"})
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        files = resolver.list(opened())
        assert [f.fid for f in files] == ["f1", "f2"]
        second = hits_of(site, API, SHARE_PATH)[1].query
        assert second["next"] == "100" and second["Page"] == "2"   # Next rides as the next cursor
        assert site.count() == 2
        assert guard.count == 0


def test_listing_expired_permanent(site):
    site.add_json(API, SHARE_PATH, {"code": 0, "data": {"Expired": True, "InfoList": []}},
                  query={"shareKey": KEY})
    with SS.local_only(site) as guard:
        with pytest.raises(PermanentError, match="失效"):
            resolver_for().list(opened())
        assert site.count() == 1
        assert guard.count == 0


@pytest.mark.parametrize("kind", ["html", "code", "login", "pwd"])
def test_listing_errors(site, kind):
    if kind == "html":
        site.add(API, SHARE_PATH, "<html>not json</html>", content_type="text/html", query={"shareKey": KEY})
        exc, pattern = TransientError, "解析失败"
    elif kind == "code":
        site.add_json(API, SHARE_PATH, {"code": 500, "message": "系统繁忙"}, query={"shareKey": KEY})
        exc, pattern = TransientError, "系统繁忙"
    elif kind == "login":
        site.add_json(API, SHARE_PATH, {"code": 401, "message": "未登录"}, query={"shareKey": KEY})
        exc, pattern = NeedLoginError, "登录已失效"
    else:
        site.add_json(API, SHARE_PATH, {"code": 400, "message": "分享密码错误"}, query={"shareKey": KEY})
        exc, pattern = NetdiskPasswordRequired, "提取码"
    with SS.local_only(site) as guard:
        with pytest.raises(exc, match=pattern):
            resolver_for().list(opened())
        assert site.count() == 1
        assert guard.count == 0


# ---------------------------------------------------------------- download needs a login
def test_download_requires_login(site):
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        with pytest.raises(NeedLoginError, match="123 云盘下载需要登录"):
            resolver.download_link(opened(), afile())
        with pytest.raises(UnsupportedError, match="文件夹"):
            resolver.download_link(opened(), NetdiskFile(fid="d", name="dir", is_dir=True))
        assert resolver_for(token='"Bearer jwt-abc"').token == "jwt-abc"   # quotes/prefix cleaned
        assert resolver_for(token="  ").token == ""
        assert site.count() == 0                                # both refusals cost no request
        assert guard.count == 0


# ---------------------------------------------------------------- logged-in download
def test_login_download_protocol(site, monkeypatch):
    add_page(site, [entry()])
    add_download(site, f"https://{CDN}/file.bin")
    seen = capture(monkeypatch)
    resolver = resolver_for(TOKEN)
    with SS.local_only(site) as guard:
        file = resolver.list(opened())[0]                       # the listing remembers the Etag
        link = resolver.download_link(opened(), file)
        assert link.url == f"https://{CDN}/file.bin"
        assert link.name == "a.bin" and link.size == 2048 and link.cleanup == ""
        assert link.headers == {"User-Agent": DART_UA, "Referer": REFERER}
        body = body_of(hits_of(site, DL, DOWNLOAD_PATH, "POST")[0])
        assert body == {"ShareKey": KEY, "FileID": FID, "S3KeyFlag": FLAG, "Size": 2048, "Etag": ETAG}
        posts = [(u, h) for u, h in seen if DOWNLOAD_PATH in u]
        url, headers = posts[0]
        path = urlsplit(url).path
        assert path == DOWNLOAD_PATH                            # the signed path is the request path
        assert header_of(headers, "platform") == "android"
        assert header_of(headers, "app-version") == "39"
        assert header_of(headers, "authorization") == f"Bearer {TOKEN}"
        assert header_of(headers, "User-Agent") == WEB_UA
        assert header_of(headers, "Accept") == "application/json, text/plain, */*"
        uuid = header_of(headers, "loginuuid")
        assert re.fullmatch(r"[0-9a-f]{32}", uuid)
        ts_s, rnd_s, crc_s = header_of(headers, "auth-value").split("-")
        expected_key = key_of(ts_s)
        assert header_of(headers, "auth-key") == expected_key
        assert crc_s == crc(f"{ts_s}|{rnd_s}|{path}|web|3|{expected_key}")   # signed web/3 inside
        link2 = resolver.download_link(opened(), file)
        assert link2.url == link.url
        posts2 = [(u, h) for u, h in seen if DOWNLOAD_PATH in u]
        assert len(posts2) == 2
        assert header_of(posts2[1][1], "loginuuid") == uuid     # stable within the process
        assert site.count(API, SHARE_PATH) == 1
        assert site.count(DL, DOWNLOAD_PATH, "POST") == 2
        assert site.count() == 3
        assert guard.count == 0


def test_download_base64_whole(site):
    final = f"https://{CDN}/file.bin"
    raw = base64.b64encode(final.encode("utf-8")).decode("ascii")
    add_download(site, raw)
    add_download(site, raw.rstrip("="), times=1)                # padding may be missing
    resolver = resolver_for(TOKEN)
    with SS.local_only(site) as guard:
        assert resolver.download_link(opened(), afile()).url == final
        assert resolver.download_link(opened(), afile()).url == final
        assert site.count() == 2
        assert guard.count == 0


def test_download_v2_params(site):
    final = f"https://{CDN}/file.bin"
    param = base64.urlsafe_b64encode(final.encode("utf-8")).decode("ascii").rstrip("=")
    add_download(site, f"https://{WEB}/download-v2?params={param}&x=1")
    resolver = resolver_for(TOKEN)
    with SS.local_only(site) as guard:
        assert resolver.download_link(opened(), afile()).url == final
        assert site.count() == 1
        assert guard.count == 0


def test_download_auto_redirect_chain(site, monkeypatch):
    initial = f"https://{CDN}/file.bin?auto_redirect=0"
    step2 = f"https://{CDN}/step2?auto_redirect=0"
    final = f"https://{CDN}/final.bin"
    site.add_json(CDN, "/file.bin", {"data": {"redirect_url": step2}}, status=206)
    site.add_json(CDN, "/step2", {"data": {"redirect_url": final}}, status=206)
    add_download(site, initial)
    seen = capture(monkeypatch)
    resolver = resolver_for(TOKEN)
    with SS.local_only(site) as guard:
        link = resolver.download_link(opened(), afile())
        assert link.url == final
        probes = [(u, h) for u, h in seen if urlsplit(u).hostname == CDN]
        assert len(probes) == 2
        for _, headers in probes:
            assert header_of(headers, "Range") == "bytes=0-0"   # 1-byte probe, never the file
            assert header_of(headers, "User-Agent") == DART_UA
            assert header_of(headers, "Referer") == REFERER
        assert site.count(CDN) == 2
        assert site.count() == 3
        assert guard.count == 0


def test_download_auto_redirect_cap(site):
    hops = [f"https://{CDN}/h{i}?auto_redirect=0" for i in range(1, 7)]
    for i in range(5):                                          # h1 -> h2 -> ... -> h6
        site.add_json(CDN, f"/h{i + 1}", {"data": {"redirect_url": hops[i + 1]}}, status=206)
    add_download(site, hops[0])
    resolver = resolver_for(TOKEN)
    with SS.local_only(site) as guard:
        link = resolver.download_link(opened(), afile())
        assert link.url == hops[5]                              # stops after 5 probes
        assert site.count(CDN) == 5
        assert site.count() == 6
        assert guard.count == 0


@pytest.mark.parametrize("kind", ["login", "empty", "html"])
def test_download_errors(site, kind):
    if kind == "login":
        site.add_json(DL, DOWNLOAD_PATH, {"code": 401, "message": "未登录"}, method="POST")
        exc, pattern = NeedLoginError, "登录已失效"
    elif kind == "empty":
        add_download(site, "")
        exc, pattern = TransientError, "未返回下载链接"
    else:
        site.add(DL, DOWNLOAD_PATH, "<html>", method="POST", content_type="text/html")
        exc, pattern = TransientError, "解析失败"
    resolver = resolver_for(TOKEN)
    with SS.local_only(site) as guard:
        with pytest.raises(exc, match=pattern):
            resolver.download_link(opened(), afile())
        assert site.count() == 1
        assert guard.count == 0
