"""v0.47: the ilanzou (蓝奏优享版) anonymous share protocol against handwritten offline fixtures.

SiteServer answers apis/apix/www/cdn.ilanzou.com on 127.0.0.1; every test runs inside
local_only and asserts the guard stayed clean.  AES parameters are verified by decrypting
them with aes_pure (no hardcoded hex vectors: the write pipeline mangles long hex literals).
"""
from __future__ import annotations

import time

import pytest
import requests

from cozone.core.errors import PermanentError, TransientError, UnsupportedError
from cozone.engines.aes_pure import aes128_decrypt
from cozone.engines.ilanzou import (
    AES_KEY,
    APIX_BASE,
    ILANZOU_UA,
    ILanzouResolver,
    aes_hex,
    is_ilanzou_host,
    query,
)
from cozone.engines.netdisk import NetdiskFile, NetdiskHttp, NetdiskSession, NetdiskVerifyRequired
from tests import site_server as SS

APIS, APIX = "apis.ilanzou.com", "apix.ilanzou.com"
WEB, CDN = "www.ilanzou.com", "cdn.ilanzou.com"
SHARE = "Abc123_-x"
UUID = "device-uuid-0001"
UUID_PATH = "/unproved/getUuid"
LIST_PATH = "/unproved/share/list"
REDIRECT_PATH = "/unproved/file/redirect"


@pytest.fixture
def site(monkeypatch):
    with SS.SiteServer() as server:
        SS.rewrite_transport(monkeypatch, server, [APIS, APIX, WEB, CDN])
        yield server


def make_resolver() -> ILanzouResolver:
    return ILanzouResolver(NetdiskHttp(requests.Session(), ua=ILANZOU_UA))


def session_of(share: str = SHARE) -> NetdiskSession:
    return NetdiskSession(platform="lanzou", share_id=share)


def add_uuid(server, value=UUID):
    server.add_json(APIS, UUID_PATH, {"uuid": value})


def file_entry(ident, name, kib, **extra):
    return {"fileType": 1, "fileId": ident, "fileName": name, "fileSize": kib, **extra}


def folder_entry(ident, name):
    return {"fileType": 2, "folderId": ident, "folderName": name}


def add_list(server, entries, *, total_page=1, share=SHARE, code=200, msg="ok", **query_match):
    server.add_json(APIX, LIST_PATH,
                    {"code": code, "msg": msg, "data": {"list": entries, "totalPage": total_page}},
                    query={"shareId": share, **query_match})


def list_hits(server):
    return [h for h in server.hits if h.host == APIX and h.path == LIST_PATH]


# ---------------------------------------------------------------- host dispatch and helpers
def test_is_ilanzou_host(site):
    with SS.local_only(site) as guard:
        for host in ("www.ilanzou.com", "ilanzou.cn", "ILANZOU.COM", "a.b.ilanzou.org", "ilanzou.net"):
            assert is_ilanzou_host(host), host
        for host in ("lanzou.com", "wwp.lanzoup.com", "ilanzou.com.evil.com", "evililanzou.com", "", None):
            assert not is_ilanzou_host(host), host
        assert guard.count == 0


def test_query_restores_colon_and_aes_hex_roundtrips(site):
    with SS.local_only(site) as guard:
        encoded = query([("shareId", SHARE), ("t", "12:34"), ("name", "a b"), ("empty", "")])
        assert encoded == f"shareId={SHARE}&t=12:34&name=a+b&empty="
        assert "%3A" not in encoded
        ct = aes_hex("1700000000000")
        assert ct == ct.lower() and len(ct) == 32
        assert aes128_decrypt(bytes.fromhex(ct), AES_KEY) == b"1700000000000"
        assert guard.count == 0


# ---------------------------------------------------------------- the device uuid
def test_device_uuid_is_fetched_once_and_cached(site):
    add_uuid(site)
    add_list(site, [])
    resolver = make_resolver()
    with SS.local_only(site) as guard:
        resolver.list(session_of())
        resolver.list(session_of())
        assert site.count(APIS, UUID_PATH) == 1
        assert site.count(APIX, LIST_PATH) == 2
        assert site.count() == 3
        assert guard.count == 0


@pytest.mark.parametrize("bad", ["", "short", "bad uuid!"])
def test_invalid_device_uuid_is_transient(site, bad):
    add_uuid(site, bad)
    add_list(site, [])
    with SS.local_only(site) as guard:
        with pytest.raises(TransientError, match="设备标识"):
            make_resolver().list(session_of())
        assert site.count(APIS, UUID_PATH) == 1
        assert site.count(APIX, LIST_PATH) == 0
        assert guard.count == 0


def test_device_uuid_409_requires_verify(site):
    site.add(APIS, UUID_PATH, b"", status=409)
    with SS.local_only(site) as guard:
        with pytest.raises(NetdiskVerifyRequired, match="访问验证"):
            make_resolver().list(session_of())
        assert site.count() == 1
        assert guard.count == 0


# ---------------------------------------------------------------- listing
def test_list_carries_the_common_parameters(site):
    add_uuid(site)
    add_list(site, [file_entry("101", "a.zip", 2)])
    with SS.local_only(site) as guard:
        make_resolver().list(session_of())
        q = list_hits(site)[0].query
        assert q["uuid"] == UUID and q["devCode"] == UUID
        assert q["devType"] == "6" and q["devModel"] == "Chrome"
        assert q["devVersion"] == "125" and q["appVersion"] == ""
        assert q["extra"] == "2" and q["shareId"] == SHARE
        assert q["offset"] == "1" and q["limit"] == "60"
        ts = int(aes128_decrypt(bytes.fromhex(q["timestamp"]), AES_KEY))
        assert abs(time.time() * 1000 - ts) < 60_000
        uuid_query = next(h for h in site.hits if h.path == UUID_PATH).query
        assert uuid_query["uuid"] == "" and uuid_query["devModel"] == "chrome"
        assert uuid_query["extra"] == "2" and uuid_query["devType"] == "6"
        assert guard.count == 0


def test_list_maps_files_folders_kib_dedupe_and_modified(site):
    add_uuid(site)
    add_list(site, [
        folder_entry("77", "子目录"),
        file_entry("101", "a.zip", 3, updTime="2026-01-02 03:04:05", addTime="2026-01-01 00:00:00"),
        file_entry("101", "a.zip", 3),                      # duplicate fid: kept once
        file_entry("0", "ghost.bin", 1),                    # id "0": skipped
        folder_entry("", "no-id"),                          # empty id: skipped
        file_entry("102", "b.bin", 1, addTime="2025-12-31 23:59:59"),
    ])
    with SS.local_only(site) as guard:
        files = make_resolver().list(session_of())
        assert [f.fid for f in files] == ["d:77", "f:101", "f:102"]
        folder, first, second = files
        assert folder.is_dir and folder.name == "子目录" and folder.size == 0
        assert not first.is_dir and first.size == 3 * 1024   # KiB -> bytes
        assert first.modified == "2026-01-02 03:04:05"       # updTime wins over addTime
        assert second.modified == "2025-12-31 23:59:59"
        assert guard.count == 0


def test_list_folder_id_parameter(site):
    add_uuid(site)
    add_list(site, [])
    resolver = make_resolver()
    with SS.local_only(site) as guard:
        resolver.list(session_of(), "d:77")
        resolver.list(session_of(), "d:0")
        resolver.list(session_of(), "0")
        resolver.list(session_of(), "")
        hits = list_hits(site)
        assert hits[0].query["folderId"] == "77"
        for hit in hits[1:]:
            assert "folderId" not in hit.query
        assert site.count(APIS, UUID_PATH) == 1
        assert guard.count == 0


def test_list_pages_until_total_page_and_short_page(site):
    add_uuid(site)
    add_list(site, [file_entry("1", "p1.bin", 1)], total_page=2, offset="1")
    add_list(site, [file_entry("2", "p2.bin", 1)], total_page=2, offset="2")
    add_list(site, [file_entry("3", "short.bin", 1)], total_page=0, share="short-share")
    resolver = make_resolver()
    with SS.local_only(site) as guard:
        files = resolver.list(session_of())
        assert [f.name for f in files] == ["p1.bin", "p2.bin"]
        assert site.count(APIX, LIST_PATH) == 2
        short = resolver.list(session_of("short-share"))
        assert [f.name for f in short] == ["short.bin"]
        assert site.count(APIX, LIST_PATH) == 3              # a page < 60 ends paging at once
        assert site.count() == 4                             # one getUuid + three pages, nothing else
        assert guard.count == 0


def test_list_error_code_raises_with_msg(site):
    add_uuid(site)
    add_list(site, [], code=500, msg="分享已失效")
    with SS.local_only(site) as guard:
        with pytest.raises(TransientError, match="分享已失效"):
            make_resolver().list(session_of())
        assert guard.count == 0


def test_list_409_requires_verify(site):
    add_uuid(site)
    site.add(APIX, LIST_PATH, b"", status=409)
    with SS.local_only(site) as guard:
        with pytest.raises(NetdiskVerifyRequired, match="访问验证"):
            make_resolver().list(session_of())
        assert guard.count == 0


# ---------------------------------------------------------------- the download redirect
def test_redirect_location_absolute_and_relative(site):
    add_uuid(site)
    absolute = f"https://{CDN}/file/abc.bin?token=1"
    site.add(APIX, REDIRECT_PATH, b"", status=302, headers={"Location": absolute}, query={"shareId": SHARE})
    site.add(APIX, REDIRECT_PATH, b"", status=302, headers={"Location": "/down/rel.bin"},
             query={"shareId": "rel-share"})
    resolver = make_resolver()
    file = NetdiskFile(fid="f:101", name="a.zip", size=3072)
    with SS.local_only(site) as guard:
        link = resolver.download_link(session_of(), file)
        assert link.url == absolute
        assert link.name == "a.zip" and link.size == 0
        assert link.headers == {"User-Agent": ILANZOU_UA, "Referer": "https://www.ilanzou.com/"}
        rel = resolver.download_link(session_of("rel-share"), file)
        assert rel.url == APIX_BASE + "/down/rel.bin"
        assert rel.headers == link.headers
        assert site.count(APIX, REDIRECT_PATH) == 2
        assert site.count() == 3
        assert guard.count == 0


def test_redirect_json_url_and_data_url(site):
    add_uuid(site)
    site.add_json(APIX, REDIRECT_PATH, {"code": 200, "url": f"https://{CDN}/top.bin"},
                  query={"shareId": SHARE})
    site.add_json(APIX, REDIRECT_PATH, {"code": 200, "data": {"url": f"https://{CDN}/nested.bin"}},
                  query={"shareId": "nested"})
    resolver = make_resolver()
    file = NetdiskFile(fid="f:101", name="a.zip")
    with SS.local_only(site) as guard:
        assert resolver.download_link(session_of(), file).url == f"https://{CDN}/top.bin"
        assert resolver.download_link(session_of("nested"), file).url == f"https://{CDN}/nested.bin"
        assert guard.count == 0


def test_redirect_empty_url_reports_msg_or_default(site):
    add_uuid(site)
    site.add_json(APIX, REDIRECT_PATH, {"code": 200, "msg": "文件权限不足", "url": ""},
                  query={"shareId": SHARE})
    site.add_json(APIX, REDIRECT_PATH, {"code": 200}, query={"shareId": "bare"})
    resolver = make_resolver()
    file = NetdiskFile(fid="f:101", name="a.zip")
    with SS.local_only(site) as guard:
        with pytest.raises(TransientError, match="文件权限不足"):
            resolver.download_link(session_of(), file)
        with pytest.raises(TransientError, match="请检查文件权限"):
            resolver.download_link(session_of("bare"), file)
        assert guard.count == 0


def test_redirect_minimal_params_and_aes_roundtrip(site):
    add_uuid(site)
    site.add(APIX, REDIRECT_PATH, b"", status=302, headers={"Location": f"https://{CDN}/x.bin"})
    file = NetdiskFile(fid="f:101", name="a.zip")
    with SS.local_only(site) as guard:
        make_resolver().download_link(session_of(), file)
        q = next(h for h in site.hits if h.path == REDIRECT_PATH).query
        assert set(q) == {"downloadId", "enable", "devType", "uuid", "timestamp", "auth", "shareId"}
        assert q["enable"] == "1" and q["devType"] == "6"
        assert q["uuid"] == UUID and q["shareId"] == SHARE
        ts = aes128_decrypt(bytes.fromhex(q["timestamp"]), AES_KEY).decode()
        assert aes128_decrypt(bytes.fromhex(q["downloadId"]), AES_KEY).decode() == "101|"
        assert aes128_decrypt(bytes.fromhex(q["auth"]), AES_KEY).decode() == f"101|{ts}"
        assert ts.isdigit() and abs(time.time() * 1000 - int(ts)) < 60_000
        assert guard.count == 0


def test_download_link_refuses_folders_without_requests(site):
    folder = NetdiskFile(fid="d:77", name="dir", is_dir=True)
    with SS.local_only(site) as guard:
        with pytest.raises(UnsupportedError, match="文件夹无法直接下载"):
            make_resolver().download_link(session_of(), folder)
        assert site.count() == 0
        assert guard.count == 0


# ---------------------------------------------------------------- opening a share
def test_open_session_titles_and_request_budget(site):
    add_uuid(site)
    add_list(site, [file_entry("101", "唯一文件.zip", 2)], share="single")
    add_list(site, [file_entry("101", "a.zip", 2), folder_entry("77", "dir")], share="multi")
    resolver = make_resolver()
    with SS.local_only(site) as guard:
        single = resolver.open_session(f"https://{WEB}/s/single")
        assert single.title == "唯一文件.zip"
        assert single.platform == "lanzou" and single.share_id == "single" and single.root_id == ""
        multi = resolver.open_session(f"https://{WEB}/s/multi")
        assert multi.title == "蓝奏云优享版分享"
        assert site.count(APIS, UUID_PATH) == 1
        assert site.count(APIX, LIST_PATH) == 2
        assert site.count() == 3
        assert guard.count == 0


def test_open_session_invalid_share_and_bad_url(site):
    add_uuid(site)
    add_list(site, [], code=404, msg="分享不存在或已删除")
    with SS.local_only(site) as guard:
        with pytest.raises(TransientError, match="分享不存在"):
            make_resolver().open_session(f"https://{WEB}/s/{SHARE}")
        with pytest.raises(PermanentError):
            make_resolver().open_session(f"https://{WEB}/nothing")
        assert site.count() == 2                             # one getUuid + one list, the bad URL costs none
        assert guard.count == 0