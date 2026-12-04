"""v0.48: the baidu pan share protocol against handwritten offline fixtures.

SiteServer answers pan.baidu.com / yun.baidu.com / d.pcs.baidu.com / cdn.baidupcs.com on
127.0.0.1; every test runs inside local_only and asserts the guard stayed clean.  Request
headers are captured by wrapping HTTPAdapter.send *after* rewrite_transport (the server's Hit
records no headers).  Multi-answer sequences are added in reverse: the final-state fixture
first, the earlier one with ``times`` on top (the last added wins ties).  The login is a BDUSS
cookie set into the task session's jar on the test side -- no real credential is involved.
The locatedownload device constants are rebuilt here from byte/digit vectors (never copied as
long hex literals) and asserted against the module's values.
"""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, quote

import pytest
import requests
import requests.adapters

from cozone.core.errors import NeedLoginError, PermanentError, TransientError, UnsupportedError
from cozone.core.events import StopRequested
from cozone.core.legacy_names import LEGACY_TRANSFER_ROOT
from cozone.engines.baidu import (
    APP_ID, LOCATE_DEVICE_ID, LOCATE_DEVUID, LOCATE_PSIGN, LOCATE_RAND, NETDISK_UA,
    TRANSFER_ROOT_NAME, WEB_UA, BaiduResolver, share_id_of,
)
from cozone.engines.netdisk import NetdiskFile, NetdiskHttp, NetdiskPasswordRequired, NetdiskSession
from tests import site_server as SS

PAN, YUN = "pan.baidu.com", "yun.baidu.com"
PCS, CDN = "d.pcs.baidu.com", "cdn.baidupcs.com"
HOSTS = [PAN, YUN, PCS, CDN]
SURL = "abcDEF123"                                   # share id: the /s/ segment minus its leading 1
SHARE_URL = f"https://{PAN}/s/1{SURL}"
PWD = "ab12"
SEKEY = quote("se+key/abc=", safe="")                # randsk comes back URL-encoded; used as-is
SEKEY_DECODED = "se+key/abc="
BDSTOKEN = "bdstoken-xyz"
SHARE_ID, UK = "987654321", "123456789"
FS_ID = "112233445566"
VERIFY_PATH = "/share/verify"
LIST_PATH = "/rest/2.0/xpan/share"
TEMPLATE_PATH = "/api/gettemplatevariable"
DIRECT_CONFIG_PATH = "/share/tplconfig"
DIRECT_DOWNLOAD_PATH = "/api/sharedownload"
QUOTA_PATH = "/api/quota"
CREATE_PATH = "/api/create"
TRANSFER_PATH = "/share/transfer"
LOCATE_PATH = "/rest/2.0/pcs/file"
DELETE_PATH = "/api/filemanager"

# the fixed locatedownload device values, rebuilt programmatically from the protocol facts
RAND_BYTES = (0x5E, 0xD6, 0x06, 0xE9, 0xDA, 0x22, 0x2C, 0xDE, 0x04, 0x74, 0xCD, 0xF7, 0x0E, 0xDA, 0x88, 0x4B)
DEVUID_BYTES = (0x0F, 0x1E, 0x9F, 0xC2, 0xE0, 0x84, 0x47, 0x2D, 0xA5, 0xA6, 0x1C, 0x4C, 0xF4, 0xC7, 0x59, 0xAF)
PSIGN_BYTES = (0x86, 0x0A, 0x07, 0x1F, 0x77, 0xC8, 0x60, 0xE8, 0xCE, 0xA0, 0x6E, 0x4E, 0x54, 0xC5, 0x18, 0xF3)
DEVICE_DIGITS = (3, 4, 8, 6, 4, 2, 6, 3, 7, 9, 6, 7, 3, 7, 5, 0, 1, 3)
EXPECT_RAND = "".join(f"{b:02x}" for b in RAND_BYTES)
EXPECT_DEVUID = "".join(f"{b:02X}" for b in DEVUID_BYTES)
EXPECT_PSIGN = "".join(f"{b:02x}" for b in PSIGN_BYTES)
EXPECT_DEVICE_ID = "".join(str(d) for d in DEVICE_DIGITS)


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


def resolver_for():
    return BaiduResolver(NetdiskHttp(requests.Session(), ua="engine-ua"))


def login(resolver):
    resolver.http.session.cookies.set("BDUSS", "bduss-val", domain=".baidu.com", path="/")


def opened(sekey=SEKEY, cached=True):
    state = {"sekey": sekey}
    if cached:
        state.update({"share_id": SHARE_ID, "uk": UK})
    return NetdiskSession(platform="baidu", share_id=SURL, title="百度网盘分享", pwd=PWD, state=state)


def afile(name="a.bin", size=2048):
    return NetdiskFile(fid=FS_ID, name=name, size=size, token=FS_ID)


def hits_of(server, host, path, method=None):
    return [h for h in server.hits
            if h.host == host and h.path == path and (method is None or h.method == method)]


def form_of(hit):
    return parse_qs(hit.body.decode("utf-8"), keep_blank_values=True)


def header_of(headers, name):
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return ""


def cookie_of(headers):
    return header_of(headers, "Cookie")


def req_of(seen, fragment):
    return [(u, h) for u, h in seen if fragment in u]


def add_verify(server, errno=0, randsk=SEKEY, **kw):
    server.add_json(PAN, VERIFY_PATH, {"errno": errno, "randsk": randsk}, method="POST", **kw)


def add_list(server, entries=None, errno=0, query=None, **kw):
    payload = {"errno": errno, "share_id": SHARE_ID, "uk": UK, "title": "分享标题",
               "list": entries if entries is not None else []}
    server.add_json(PAN, LIST_PATH, payload, query=query, **kw)


def add_bdstoken(server, payload=None):
    # Transfer fallback fixtures explicitly reject direct download and provide enough
    # space for both the proactive cleanup check and the final capacity check.
    server.add_json(PAN, DIRECT_CONFIG_PATH, {"errno": -6})
    server.add_json(PAN, QUOTA_PATH, {"errno": 0, "total": 1024**3, "used": 0})
    server.add_json(PAN, TEMPLATE_PATH,
                    payload if payload is not None else {"errno": 0, "result": {"bdstoken": BDSTOKEN}})


def add_create(server, errno=0):
    server.add_json(PAN, CREATE_PATH, {"errno": errno}, method="POST")


def add_transfer(server, errno=0, error_msg=""):
    def answer(hit):
        if errno != 0:
            payload = {"errno": errno, "error_msg": error_msg}
        else:
            base = form_of(hit)["path"][0].rstrip("/")
            payload = {"errno": 0, "extra": {"list": [{"to": base + "/a.bin"}]}}
        return 200, {"Content-Type": "application/json"}, json.dumps(payload, ensure_ascii=False)
    server.add(PAN, TRANSFER_PATH, answer, method="POST")


def add_locate(server, urls=None, errno=0, error_msg="", **kw):
    payload = {"errno": errno, "error_msg": error_msg,
               "urls": urls if urls is not None else [{"url": f"https://{CDN}/plain.bin", "encrypt": 0}]}
    server.add_json(PCS, LOCATE_PATH, payload, method="POST", query={"method": "locatedownload"}, **kw)


def add_delete(server):
    server.add_json(PAN, DELETE_PATH, {"errno": 0}, method="POST", query={"opera": "delete"})


def add_chain(server, locate_urls=None, create_errno=0):
    add_bdstoken(server)
    add_create(server, create_errno)
    add_transfer(server)
    add_locate(server, locate_urls)
    add_delete(server)


def temp_dir_of(server):
    return form_of(hits_of(server, PAN, CREATE_PATH, "POST")[0])["path"][0]


def deleted_paths(server):
    return [json.loads(form_of(h)["filelist"][0]) for h in hits_of(server, PAN, DELETE_PATH, "POST")]


def assert_steps(server, *paths):
    """Assert the whole HTTP flow, including method/host and absence of extra calls."""
    posts = {CREATE_PATH, TRANSFER_PATH, LOCATE_PATH, DELETE_PATH, DIRECT_DOWNLOAD_PATH}
    expected = [(CDN if p.startswith("/direct-") else PCS if p == LOCATE_PATH else PAN,
                 p, "POST" if p in posts else "GET") for p in paths]
    assert [(h.host, h.path, h.method) for h in server.hits] == expected


FALLBACK_PREFLIGHT = (TEMPLATE_PATH, DIRECT_CONFIG_PATH, QUOTA_PATH, QUOTA_PATH)
TRANSFER_STEPS = (CREATE_PATH, TRANSFER_PATH, LOCATE_PATH, DELETE_PATH)


# ---------------------------------------------------------------- constants and share id
def test_share_id_and_constants(site):
    with SS.local_only(site) as guard:
        assert share_id_of(SHARE_URL) == SURL
        assert share_id_of(f"https://{YUN}/s/1{SURL}?pwd={PWD}") == SURL
        assert share_id_of(f"https://{PAN}/s/11xyz") == "1xyz"      # only the leading 1 goes
        assert share_id_of(f"https://{PAN}/nothing") == ""
        assert share_id_of("") == ""
        assert "Chrome/124.0.0.0" in WEB_UA and WEB_UA.startswith("Mozilla/5.0 (Windows NT 10.0")
        assert NETDISK_UA == "netdisk;12.24.6;piano;android-android;16;JSbridge4.4.0;jointBridge;1.1.0"
        assert APP_ID == "250528"
        assert LOCATE_RAND == EXPECT_RAND and len(LOCATE_RAND) == 32
        assert LOCATE_DEVUID == EXPECT_DEVUID and len(LOCATE_DEVUID) == 32
        assert LOCATE_PSIGN == EXPECT_PSIGN and len(LOCATE_PSIGN) == 32
        assert LOCATE_DEVICE_ID == EXPECT_DEVICE_ID and len(LOCATE_DEVICE_ID) == 18
        resolver = resolver_for()
        assert resolver.platform == "baidu" and resolver.supports_guest_download is False
        assert site.count() == 0
        assert guard.count == 0


# ---------------------------------------------------------------- opening a share
def test_open_session_verify(site, monkeypatch):
    add_verify(site)
    seen = capture(monkeypatch)
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        session = resolver.open_session(f"{SHARE_URL}?pwd={PWD}")
        assert session.platform == "baidu" and session.share_id == SURL and session.pwd == PWD
        assert session.state["sekey"] == SEKEY                    # the encoded randsk, as-is
        hit = hits_of(site, PAN, VERIFY_PATH, "POST")[0]
        assert hit.query["surl"] == SURL
        form = form_of(hit)
        assert form["pwd"] == [PWD] and form["vcode_str"] == [""] and form["vcode"] == [""]
        url, headers = seen[0]
        assert header_of(headers, "User-Agent") == WEB_UA
        assert header_of(headers, "Referer") == SHARE_URL
        again = resolver.open_session(f"{SHARE_URL}?pwd={PWD}", "zz99")   # explicit code wins
        assert again.pwd == "zz99"
        assert form_of(hits_of(site, PAN, VERIFY_PATH, "POST")[1])["pwd"] == ["zz99"]
        assert site.count() == 2
        assert guard.count == 0


def test_open_session_wrong_code(site):
    add_verify(site, randsk="")                                   # final answer: empty randsk
    add_verify(site, errno=-9, times=1)
    add_verify(site, errno=-12, times=1)
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        with pytest.raises(NetdiskPasswordRequired, match="提取码"):
            resolver.open_session(SHARE_URL, PWD)
        with pytest.raises(NetdiskPasswordRequired, match="提取码"):
            resolver.open_session(SHARE_URL, PWD)
        with pytest.raises(TransientError, match="分享密钥"):
            resolver.open_session(SHARE_URL, PWD)
        assert site.count() == 3
        assert guard.count == 0


def test_open_session_public_and_bad_url(site):
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        session = resolver.open_session(SHARE_URL)                # public share: no verify at all
        assert session.state["sekey"] == "" and session.pwd == ""
        with pytest.raises(PermanentError, match="分享 ID"):
            resolver.open_session(f"https://{PAN}/disk/main")
        assert site.count() == 0
        assert guard.count == 0


# ---------------------------------------------------------------- listing
def test_list_root_params_and_mapping(site, monkeypatch):
    entries = [
        {"fs_id": "555", "path": "/子目录", "server_filename": "子目录", "isdir": 1, "size": 0,
         "server_mtime": 1700000000},
        {"fs_id": FS_ID, "path": "/a.bin", "server_filename": "a.bin", "isdir": 0, "size": 2048,
         "server_mtime": "1700000001"},
    ]
    add_list(site, entries)
    seen = capture(monkeypatch)
    resolver = resolver_for()
    session = opened()
    with SS.local_only(site) as guard:
        files = resolver.list(session)
        assert [f.fid for f in files] == ["/子目录", FS_ID]
        folder, file = files
        assert folder.is_dir and folder.name == "子目录" and folder.token == "555"
        assert folder.modified == "1700000000"
        assert not file.is_dir and file.size == 2048 and file.token == FS_ID
        assert file.name == "a.bin" and file.modified == "1700000001"
        assert session.state["share_id"] == SHARE_ID and session.state["uk"] == UK
        assert session.title == "分享标题"
        query = hits_of(site, PAN, LIST_PATH)[0].query
        assert query["method"] == "list" and query["shorturl"] == SURL
        assert query["page"] == "1" and query["num"] == "100"
        assert query["root"] == "1" and query["dir"] == "/"
        assert query["sekey"] == SEKEY_DECODED                    # decoded once by the server
        url, headers = seen[0]
        assert quote(SEKEY_DECODED, safe="") in url               # sent still URL-encoded
        assert header_of(headers, "User-Agent") == WEB_UA
        assert header_of(headers, "Referer") == SHARE_URL
        assert f"BDCLND={SEKEY}" in cookie_of(headers)            # the share key rides as BDCLND
        assert site.count() == 1
        assert guard.count == 0


def test_list_subdir_root0(site):
    add_list(site, [{"fs_id": FS_ID, "path": "/子目录/a.bin", "server_filename": "a.bin",
                     "isdir": 0, "size": 7}])
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        files = resolver.list(opened(), "/子目录")
        assert len(files) == 1 and files[0].fid == FS_ID and files[0].size == 7
        query = hits_of(site, PAN, LIST_PATH)[0].query
        assert query["root"] == "0" and query["dir"] == "/子目录"
        assert site.count() == 1
        assert guard.count == 0


def test_list_pagination(site):
    full = [{"fs_id": str(i), "path": f"/f{i}.bin", "server_filename": f"f{i}.bin", "isdir": 0, "size": i}
            for i in range(100)]
    add_list(site, [{"fs_id": "last", "path": "/last.bin", "server_filename": "last.bin", "isdir": 0}],
             query={"page": "2"})
    add_list(site, full, query={"page": "1"})
    with SS.local_only(site) as guard:
        files = resolver_for().list(opened())
        assert len(files) == 101 and files[-1].fid == "last"
        assert hits_of(site, PAN, LIST_PATH)[1].query["page"] == "2"
        assert site.count() == 2                                  # a page < 100 ends paging
        assert guard.count == 0


def test_list_errno6(site):
    add_list(site, errno=-6, query={"sekey": SEKEY_DECODED})      # with a key: the login died
    add_list(site, errno=-6)                                      # public: a code is needed
    resolver = resolver_for()
    with SS.local_only(site) as guard:
        with pytest.raises(NetdiskPasswordRequired, match="提取码"):
            resolver.list(opened(sekey=""))
        with pytest.raises(NeedLoginError, match="登录"):
            resolver.list(opened())
        assert site.count() == 2
        assert guard.count == 0


# ---------------------------------------------------------------- download: login gate
def test_download_requires_login_after_direct_unavailable(site, monkeypatch):
    add_chain(site)
    resolver = resolver_for()
    foreign = resolver_for()
    foreign.http.session.cookies.set("BDUSS", "elsewhere", domain=".example.com", path="/")
    seen = capture(monkeypatch)
    with SS.local_only(site) as guard:
        with pytest.raises(NeedLoginError, match="请先登录百度账号后转存下载"):
            resolver.download_link(opened(), afile())
        with pytest.raises(NeedLoginError, match="请先登录百度账号后转存下载"):
            foreign.download_link(opened(), afile())
        login(resolver)
        with pytest.raises(UnsupportedError, match="文件夹"):
            resolver.download_link(opened(), NetdiskFile(fid="/d", name="d", is_dir=True))
        # Anonymous users can attempt a public direct link; transfer/quota/mutations
        # remain behind the Baidu login gate, and unrelated cookies never authorize it.
        assert_steps(site, DIRECT_CONFIG_PATH, DIRECT_CONFIG_PATH)
        assert all("BDUSS=" not in cookie_of(headers) for _, headers in seen)
        assert guard.count == 0


@pytest.mark.parametrize("logged_in", [False, True])
def test_public_direct_download_skips_transfer_and_quota(site, monkeypatch, logged_in):
    add_bdstoken(site)
    # Even a full account can use the public direct path without cloud-space checks.
    site.add_json(PAN, QUOTA_PATH, {"errno": 0, "total": 100, "used": 100})
    site.add_json(PAN, DIRECT_CONFIG_PATH,
                  {"errno": 0, "data": {"sign": "fixture-sign", "timestamp": 123456}})
    direct_url = f"https://{CDN}/direct-public.bin"
    site.add_json(PAN, DIRECT_DOWNLOAD_PATH,
                  {"errno": 0, "list": [{"dlink": direct_url, "server_filename": "public.bin", "size": 4}]},
                  method="POST")
    site.add(CDN, "/direct-public.bin", b"data")
    seen = capture(monkeypatch)
    resolver = resolver_for()
    if logged_in:
        login(resolver)
    with SS.local_only(site) as guard:
        link = resolver.download_link(opened(), afile())
        assert (link.url, link.name, link.size, link.cleanup) == (direct_url, "public.bin", 4, "")
        assert link.headers["User-Agent"] == "LogStatistic"
        expected = (TEMPLATE_PATH,) if logged_in else ()
        assert_steps(site, *expected, DIRECT_CONFIG_PATH, DIRECT_DOWNLOAD_PATH, "/direct-public.bin")
        download = hits_of(site, PAN, DIRECT_DOWNLOAD_PATH, "POST")[0]
        assert download.query["sign"] == "fixture-sign" and download.query["timestamp"] == "123456"
        assert download.query.get("bdstoken", "") == (BDSTOKEN if logged_in else "")
        form = form_of(download)
        assert form["fid_list"] == [json.dumps([int(FS_ID)])]
        assert form["uk"] == [UK] and form["primaryid"] == [SHARE_ID]
        assert json.loads(form["extra"][0]) == {"sekey": SEKEY_DECODED}
        probe_headers = req_of(seen, "/direct-public.bin")[0][1]
        assert header_of(probe_headers, "Range") == "bytes=0-0"
        assert header_of(probe_headers, "User-Agent") == "LogStatistic"
        assert guard.count == 0


def test_full_quota_is_rechecked_after_cleanup_before_transfer(site):
    add_chain(site)
    site.add_json(PAN, QUOTA_PATH, {"errno": 0, "total": 100, "used": 100})
    resolver = resolver_for()
    login(resolver)
    with SS.local_only(site) as guard:
        with pytest.raises(PermanentError, match="剩余约 0 MB"):
            resolver.download_link(opened(), afile())
        # the purge removes the current and the legacy temporary-transfer roots, then
        # the quota is re-checked before the transfer is refused
        assert_steps(site, TEMPLATE_PATH, DIRECT_CONFIG_PATH, QUOTA_PATH, DELETE_PATH, DELETE_PATH, QUOTA_PATH)
        assert deleted_paths(site) == [["/" + TRANSFER_ROOT_NAME], ["/" + LEGACY_TRANSFER_ROOT]]
        assert guard.count == 0


# ---------------------------------------------------------------- download: the full chain
def test_download_full_chain(site, monkeypatch):
    add_chain(site)
    seen = capture(monkeypatch)
    resolver = resolver_for()
    login(resolver)
    with SS.local_only(site) as guard:
        link = resolver.download_link(opened(), afile())
        assert link.url == f"https://{CDN}/plain.bin"
        assert link.name == "a.bin" and link.size == 2048 and link.cleanup == ""
        assert link.headers["User-Agent"] == NETDISK_UA
        assert "BDUSS=bduss-val" in link.headers["Cookie"]
        # 1. bdstoken
        tpl = hits_of(site, PAN, TEMPLATE_PATH)[0]
        assert tpl.query["fields"] == '["bdstoken"]' and tpl.query["app_id"] == APP_ID
        assert tpl.query["clienttype"] == "0" and tpl.query["web"] == "1"
        assert header_of(req_of(seen, TEMPLATE_PATH)[0][1], "User-Agent") == WEB_UA
        assert "BDUSS=bduss-val" in cookie_of(req_of(seen, TEMPLATE_PATH)[0][1])
        # 2. create: a fresh temp dir under the transfer root
        create = hits_of(site, PAN, CREATE_PATH, "POST")[0]
        form = form_of(create)
        temp_dir = form["path"][0]
        assert re.fullmatch(r"/" + TRANSFER_ROOT_NAME + r"/tr_\d{13}_\d{4}", temp_dir)
        assert 1000 <= int(temp_dir.rsplit("_", 1)[1]) <= 9999
        assert form["isdir"] == ["1"] and form["block_list"] == ["[]"]
        assert form["method"] == ["post"] and form["dataType"] == ["json"]
        assert create.query["a"] == "commit" and create.query["bdstoken"] == BDSTOKEN
        create_headers = req_of(seen, CREATE_PATH)[0][1]
        assert header_of(create_headers, "User-Agent") == NETDISK_UA
        assert header_of(create_headers, "Referer") == f"https://{YUN}/disk/main"
        # 3. transfer
        transfer = hits_of(site, PAN, TRANSFER_PATH, "POST")[0]
        assert transfer.query["shareid"] == SHARE_ID and transfer.query["from"] == UK
        assert transfer.query["sekey"] == SEKEY_DECODED and transfer.query["ondup"] == "newcopy"
        assert transfer.query["bdstoken"] == BDSTOKEN and transfer.query["clienttype"] == "0"
        tform = form_of(transfer)
        assert tform["fsidlist"] == [json.dumps([FS_ID])] and tform["path"] == [temp_dir]
        transfer_headers = req_of(seen, TRANSFER_PATH)[0][1]
        assert header_of(transfer_headers, "User-Agent") == WEB_UA
        assert header_of(transfer_headers, "Origin") == f"https://{PAN}"
        assert header_of(transfer_headers, "Referer") == f"https://{PAN}/s/"
        assert f"BDCLND={SEKEY}" in cookie_of(transfer_headers)
        # 4. locatedownload: body "0", netdisk UA, every fixed parameter present
        locate = hits_of(site, PCS, LOCATE_PATH, "POST")[0]
        assert locate.body == b"0"
        q = locate.query
        assert q["path"] == temp_dir + "/a.bin" and q["time"].isdigit()
        assert q["app_id"] == APP_ID and q["clienttype"] == "17" and q["ver"] == "4.0"
        assert q["ant"] == "1" and q["check_blue"] == "1" and q["es"] == "1" and q["esl"] == "1"
        assert q["apn_id"] == "1_-1" and q["freeisp"] == "0" and q["queryfree"] == "0"
        assert q["use"] == "1" and q["dtype"] == "1" and q["eck"] == "1" and q["ehps"] == "1"
        assert q["err_ver"] == "1.0" and q["network_type"] == "WIFI" and q["channel"] == "0"
        assert q["rand"] == EXPECT_RAND and q["devuid"] == EXPECT_DEVUID
        assert q["cuid"] == EXPECT_DEVUID and q["deviceid"] == EXPECT_DEVICE_ID
        assert q["psign"] == EXPECT_PSIGN
        assert q["version"] == "2.2.111.34" and q["version_app"] == "12.24.6" and q["vip"] == "0"
        locate_headers = req_of(seen, LOCATE_PATH)[0][1]
        assert header_of(locate_headers, "User-Agent") == NETDISK_UA
        assert header_of(locate_headers, "Content-Type") == "application/x-www-form-urlencoded"
        assert "BDUSS=bduss-val" in cookie_of(locate_headers)
        # 5. the temp dir is deleted immediately, after the link was taken
        delete = hits_of(site, PAN, DELETE_PATH, "POST")[0]
        assert deleted_paths(site) == [[temp_dir]]
        assert delete.query["opera"] == "delete" and delete.query["async"] == "2"
        assert delete.query["onnest"] == "fail" and delete.query["newVerify"] == "1"
        assert delete.query["bdstoken"] == BDSTOKEN and delete.query["web"] == "1"
        assert header_of(req_of(seen, DELETE_PATH)[0][1], "User-Agent") == NETDISK_UA
        assert site.hits.index(locate) < site.hits.index(delete)
        assert_steps(site, *FALLBACK_PREFLIGHT, *TRANSFER_STEPS)
        direct = hits_of(site, PAN, DIRECT_CONFIG_PATH)[0]
        assert direct.query["surl"] == "1" + SURL and direct.query["fields"] == "sign,timestamp"
        for quota in hits_of(site, PAN, QUOTA_PATH):
            assert quota.query == {"checkfree": "1", "checkexpire": "1"}
        assert all(header_of(h, "User-Agent") == WEB_UA for _, h in req_of(seen, QUOTA_PATH))
        # a second download reuses the cached bdstoken (no extra gettemplatevariable)
        again = resolver.download_link(opened(), afile())
        assert again.url == f"https://{CDN}/plain.bin" and again.cleanup == ""
        assert site.count(PAN, TEMPLATE_PATH) == 1
        assert len(deleted_paths(site)) == 2 and deleted_paths(site)[1] != [temp_dir]
        assert_steps(site, *FALLBACK_PREFLIGHT, *TRANSFER_STEPS,
                     *FALLBACK_PREFLIGHT[1:], *TRANSFER_STEPS)
        assert guard.count == 0


def test_locate_url_selection(site):
    mixed = [
        {"url": f"https://{CDN}/enc.bin", "encrypt": 1},
        {"url": "https://d2-ant.pcs.baidu.com/file/x", "encrypt": 0},   # encrypted channel host
        {"url": f"http://{CDN}/plain-http.bin", "encrypt": 0},
        {"url": f"https://{CDN}/plain.bin", "encrypt": 0},
    ]
    add_chain(site, locate_urls=mixed)
    add_locate(site, urls=[{"url": f"https://{CDN}/only-enc.bin", "encrypt": 1}], times=1)
    resolver = resolver_for()
    login(resolver)
    with SS.local_only(site) as guard:
        with pytest.raises(TransientError, match="未返回下载链接"):
            resolver.download_link(opened(), afile())           # all-encrypted: refused, still cleaned
        assert deleted_paths(site) == [[temp_dir_of(site)]]
        link = resolver.download_link(opened(), afile())
        assert link.url == f"https://{CDN}/plain.bin"           # encrypt=0 https wins over http/encrypt=1
        assert_steps(site, *FALLBACK_PREFLIGHT, *TRANSFER_STEPS,
                     *FALLBACK_PREFLIGHT[1:], *TRANSFER_STEPS)
        assert guard.count == 0


def test_create_fallback_root(site):
    add_chain(site, create_errno=2)
    resolver = resolver_for()
    login(resolver)
    with SS.local_only(site) as guard:
        link = resolver.download_link(opened(), afile())
        assert link.url == f"https://{CDN}/plain.bin" and link.cleanup == ""
        assert form_of(hits_of(site, PAN, TRANSFER_PATH, "POST")[0])["path"] == ["/"]
        assert hits_of(site, PCS, LOCATE_PATH, "POST")[0].query["path"] == "/a.bin"
        assert deleted_paths(site) == [["/a.bin"]]              # the saved file itself is deleted
        assert_steps(site, *FALLBACK_PREFLIGHT, *TRANSFER_STEPS)
        assert guard.count == 0


def test_transfer_failure_cleans(site):
    add_bdstoken(site)
    add_create(site)
    add_transfer(site, errno=123, error_msg="转存出错了")
    add_delete(site)
    resolver = resolver_for()
    login(resolver)
    with SS.local_only(site) as guard:
        with pytest.raises(TransientError, match="转存出错了"):
            resolver.download_link(opened(), afile())
        assert deleted_paths(site) == [[temp_dir_of(site)]]     # the empty temp dir goes too
        assert_steps(site, *FALLBACK_PREFLIGHT, CREATE_PATH, TRANSFER_PATH, DELETE_PATH)
        assert guard.count == 0


def test_locate_failure_cleans(site):
    add_bdstoken(site)
    add_create(site)
    add_transfer(site)
    add_locate(site, errno=31023, error_msg="取链失败")
    add_delete(site)
    resolver = resolver_for()
    login(resolver)
    with SS.local_only(site) as guard:
        with pytest.raises(TransientError, match="取链失败"):
            resolver.download_link(opened(), afile())
        assert deleted_paths(site) == [[temp_dir_of(site)]]
        assert_steps(site, *FALLBACK_PREFLIGHT, *TRANSFER_STEPS)
        assert guard.count == 0


def test_cancel_cleans(site):
    add_chain(site)
    resolver = resolver_for()
    login(resolver)

    def check():
        if site.count(PCS, LOCATE_PATH) > 0:                    # stop once locatedownload answered
            raise StopRequested("stop")

    resolver.http.check = check
    with SS.local_only(site) as guard:
        with pytest.raises(StopRequested):
            resolver.download_link(opened(), afile())
        assert deleted_paths(site) == [[temp_dir_of(site)]]     # cleanup ran despite the cancel
        assert_steps(site, *FALLBACK_PREFLIGHT, *TRANSFER_STEPS)
        assert guard.count == 0


@pytest.mark.parametrize("payload", [
    {"errno": 0, "result": {}},
    {"errno": -6},
])
def test_bdstoken_missing(site, payload):
    add_bdstoken(site, payload)
    resolver = resolver_for()
    login(resolver)
    with SS.local_only(site) as guard:
        with pytest.raises(NeedLoginError, match="登录已失效"):
            resolver.download_link(opened(), afile())
        assert site.count() == 1                                # nothing beyond the token probe
        assert guard.count == 0


@pytest.mark.parametrize("errno,message,exc,pattern", [
    (-6, "", NeedLoginError, "登录已失效"),
    (111, "", NeedLoginError, "登录已失效"),
    (400, "分享已失效", TransientError, "分享已失效"),
])
def test_transfer_error_codes(site, errno, message, exc, pattern):
    add_bdstoken(site)
    add_create(site)
    add_transfer(site, errno=errno, error_msg=message)
    add_delete(site)
    resolver = resolver_for()
    login(resolver)
    with SS.local_only(site) as guard:
        with pytest.raises(exc, match=pattern):
            resolver.download_link(opened(), afile())
        assert deleted_paths(site) == [[temp_dir_of(site)]]
        assert_steps(site, *FALLBACK_PREFLIGHT, CREATE_PATH, TRANSFER_PATH, DELETE_PATH)
        assert guard.count == 0


def test_share_info_listing_when_uncached(site):
    add_list(site, [{"fs_id": FS_ID, "path": "/a.bin", "server_filename": "a.bin", "isdir": 0,
                     "size": 2048}])
    add_chain(site)
    resolver = resolver_for()
    login(resolver)
    session = opened(cached=False)
    with SS.local_only(site) as guard:
        link = resolver.download_link(session, afile())
        assert link.url == f"https://{CDN}/plain.bin"
        assert session.state["share_id"] == SHARE_ID and session.state["uk"] == UK
        listing = hits_of(site, PAN, LIST_PATH)[0]
        assert listing.query["root"] == "1" and listing.query["page"] == "1"
        assert transfer_query_shareid(site) == SHARE_ID
        assert_steps(site, LIST_PATH, *FALLBACK_PREFLIGHT, *TRANSFER_STEPS)
        assert guard.count == 0


def transfer_query_shareid(server):
    return hits_of(server, PAN, TRANSFER_PATH, "POST")[0].query["shareid"]
