"""v0.48 P3b 百度网盘引擎集成：登录转存→明文直链→即时清理，本地 fixture（禁网）。"""
from __future__ import annotations

import io
import json

import pytest

from cozone.core.errors import NeedLoginError, UnsupportedError
from cozone.core.events import STOP_OP, Emitter, StopRequested
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines.baidu_engine import BaiduEngine
from tests.site_server import SiteServer, local_only, mp4_bytes, rewrite_transport

PAN = "pan.baidu.com"
PCS = "d.pcs.baidu.com"
CDN = "cdn.baidupcs.com"
HOSTS = [PAN, "yun.baidu.com", PCS, CDN]
LIST = "/rest/2.0/xpan/share"
BDSTOKEN = "/api/gettemplatevariable"
CREATE = "/api/create"
TRANSFER = "/share/transfer"
LOCATE = "/rest/2.0/pcs/file"
DELETE = "/api/filemanager"


@pytest.fixture(scope="module")
def media():
    return mp4_bytes(0.5)


@pytest.fixture
def server(monkeypatch):
    with SiteServer() as value:
        rewrite_transport(monkeypatch, value, HOSTS)
        yield value


def login_cookies(tmp_path):
    path = tmp_path / "baidu_cookies.txt"
    path.write_text("# Netscape HTTP Cookie File\n"
                    ".baidu.com\tTRUE\t/\tFALSE\t0\tBDUSS\tTESTBDUSS\n", encoding="utf-8")
    return {"file": str(path)}


def add_chain(server, media, *, name="文件.mp4"):
    server.add_json(PAN, LIST, {"errno": 0, "share_id": "SID", "uk": "UK", "title": "分享",
                                "list": [{"fs_id": 123, "server_filename": name, "size": len(media),
                                          "isdir": 0, "path": f"/{name}"}]}, query={"root": "1"})
    server.add_json(PAN, BDSTOKEN, {"errno": 0, "result": {"bdstoken": "BD"}})
    server.add_json(PAN, CREATE, {"errno": 0}, method="POST")
    server.add_json(PAN, TRANSFER, {"errno": 0, "extra": {"list": [{"to": f"/COZONE临时转存/tr_x/{name}"}]}},
                    method="POST")
    server.add_json(PCS, LOCATE, {"errno": 0, "urls": [{"url": f"https://{CDN}/real", "encrypt": 0}]},
                    method="POST")
    server.add_json(PAN, DELETE, {"errno": 0}, method="POST")
    server.add(CDN, "/real", media, content_type="application/octet-stream")


def spec_for(url, tmp_path, cookies=None, **options):
    return TaskSpec(url=url, platform="baidu", kind="single", out_dir=str(tmp_path), cookies=cookies,
                    options=TaskOptions(timeout=5, file_workers=2, chunks=1, **options))


def downloaded(tmp_path):
    return [f for f in (tmp_path / "baidu").rglob("*") if f.is_file() and f.suffix != ".txt"]


def test_login_transfer_download_and_immediate_cleanup(server, tmp_path, media):
    add_chain(server, media)
    em = Emitter(io.StringIO())
    spec = spec_for("https://pan.baidu.com/s/1abc", tmp_path, cookies=login_cookies(tmp_path))
    with local_only(server) as guard:
        BaiduEngine().run(spec, em)
    assert guard.count == 0
    files = downloaded(tmp_path)
    assert len(files) == 1 and files[0].read_bytes() == media and em.ok == 1
    delete = next(h for h in server.hits if h.path == DELETE)
    from urllib.parse import parse_qs
    filelist = json.loads(parse_qs(delete.body.decode())["filelist"][0])
    assert "COZONE临时转存" in filelist[0]  # temp copy deleted right after the link
    locate = next(h for h in server.hits if h.path == LOCATE)
    assert locate.body == b"0"


def test_no_login_needs_login(server, tmp_path, media):
    add_chain(server, media)
    em = Emitter(io.StringIO())
    with local_only(server):
        with pytest.raises(NeedLoginError):
            BaiduEngine().run(spec_for("https://pan.baidu.com/s/1abc", tmp_path), em)
    assert not downloaded(tmp_path)


def test_dry_run_writes_nothing(server, tmp_path, media):
    add_chain(server, media)
    em = Emitter(io.StringIO())
    spec = spec_for("https://pan.baidu.com/s/1abc", tmp_path, cookies=login_cookies(tmp_path), dry_run=True)
    with local_only(server):
        BaiduEngine().run(spec, em)
    assert not downloaded(tmp_path) and em.ok == 1
    assert server.count(host=CDN) == 0


def test_cancel_before_start(server, tmp_path, media):
    add_chain(server, media)
    em = Emitter(io.StringIO())
    em.control.put({"op": STOP_OP, "why": "test"})
    spec = spec_for("https://pan.baidu.com/s/1abc", tmp_path, cookies=login_cookies(tmp_path))
    with local_only(server):
        with pytest.raises(StopRequested):
            BaiduEngine().run(spec, em)
    assert not downloaded(tmp_path)


def test_wrong_platform_and_bad_url(server, tmp_path):
    em = Emitter(io.StringIO())
    spec = spec_for("https://pan.baidu.com/s/1abc", tmp_path)
    spec.platform = "quark"
    with pytest.raises(UnsupportedError):
        BaiduEngine().run(spec, em)
    with pytest.raises(UnsupportedError):
        BaiduEngine().run(spec_for("https://pan.baidu.com/notshare", tmp_path), em)
    assert server.count() == 0


def test_folder_expands_subdirectory(server, tmp_path, media):
    server.add_json(PAN, LIST, {"errno": 0, "share_id": "SID", "uk": "UK",
                                "list": [{"fs_id": 9, "server_filename": "子目录", "size": 0,
                                          "isdir": 1, "path": "/子目录"}]}, query={"root": "1"})
    server.add_json(PAN, LIST, {"errno": 0, "list": [{"fs_id": 123, "server_filename": "文件.mp4",
                                                      "size": len(media), "isdir": 0, "path": "/子目录/文件.mp4"}]},
                    query={"root": "0"})
    server.add_json(PAN, BDSTOKEN, {"errno": 0, "result": {"bdstoken": "BD"}})
    server.add_json(PAN, CREATE, {"errno": 0}, method="POST")
    server.add_json(PAN, TRANSFER, {"errno": 0, "extra": {"list": [{"to": "/tmp/文件.mp4"}]}}, method="POST")
    server.add_json(PCS, LOCATE, {"errno": 0, "urls": [{"url": f"https://{CDN}/real", "encrypt": 0}]},
                    method="POST")
    server.add_json(PAN, DELETE, {"errno": 0}, method="POST")
    server.add(CDN, "/real", media, content_type="application/octet-stream")
    em = Emitter(io.StringIO())
    spec = spec_for("https://pan.baidu.com/s/1abc", tmp_path, cookies=login_cookies(tmp_path))
    with local_only(server) as guard:
        BaiduEngine().run(spec, em)
    assert guard.count == 0
    assert len(downloaded(tmp_path)) == 1 and em.ok == 1