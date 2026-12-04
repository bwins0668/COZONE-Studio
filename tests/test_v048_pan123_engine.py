"""v0.48 P3c 123云盘引擎集成：登录取链下载，本地 fixture（禁网）。"""
from __future__ import annotations

import io

import pytest

from cozone.core.errors import NeedLoginError
from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import pan123_engine as PE
from tests.site_server import SiteServer, local_only, mp4_bytes, rewrite_transport

API = "yun.123pan.cn"
DL = "www.123865.com"
CDN = "cdn.123pan.cn"
HOSTS = [API, DL, CDN, "www.123pan.com"]
SHARE = "/b/api/share/get"
DOWNLOAD = "/b/api/share/download/info"
KEY = "abc-def"


@pytest.fixture(scope="module")
def media():
    return mp4_bytes(0.5)


@pytest.fixture
def server(monkeypatch):
    with SiteServer() as value:
        rewrite_transport(monkeypatch, value, HOSTS)
        yield value


def add_chain(server, media):
    server.add_json(API, SHARE, {"code": 0, "data": {"Expired": False, "Next": "-1",
                     "InfoList": [{"FileId": 1, "FileName": "文件.mp4", "Size": len(media),
                                   "Type": 0, "S3KeyFlag": "flag", "Etag": "etag"}]}},
                    query={"shareKey": KEY})
    server.add_json(DL, DOWNLOAD, {"code": 0, "data": {"DownloadURL": f"https://{CDN}/file.bin"}},
                    method="POST")
    server.add(CDN, "/file.bin", media, content_type="application/octet-stream")


def spec_for(tmp_path, **options):
    return TaskSpec(url=f"https://www.123pan.com/s/{KEY}", platform="pan123", kind="single",
                    out_dir=str(tmp_path), options=TaskOptions(timeout=5, file_workers=2, chunks=1, **options))


def downloaded(tmp_path):
    return [f for f in (tmp_path / "pan123").rglob("*") if f.is_file() and f.suffix != ".txt"]


def test_login_download(server, tmp_path, media, monkeypatch):
    add_chain(server, media)
    monkeypatch.setattr(PE, "read_login_meta", lambda key: {"authorToken": "TOKEN"})
    em = Emitter(io.StringIO())
    with local_only(server) as guard:
        PE.Pan123Engine().run(spec_for(tmp_path), em)
    assert guard.count == 0
    files = downloaded(tmp_path)
    assert len(files) == 1 and files[0].read_bytes() == media and em.ok == 1


def test_no_token_needs_login(server, tmp_path, media, monkeypatch):
    add_chain(server, media)
    monkeypatch.setattr(PE, "read_login_meta", lambda key: {})
    em = Emitter(io.StringIO())
    with local_only(server):
        with pytest.raises(NeedLoginError):
            PE.Pan123Engine().run(spec_for(tmp_path), em)
    assert not downloaded(tmp_path)


def test_dry_run_writes_nothing(server, tmp_path, media, monkeypatch):
    add_chain(server, media)
    monkeypatch.setattr(PE, "read_login_meta", lambda key: {"authorToken": "TOKEN"})
    em = Emitter(io.StringIO())
    with local_only(server):
        PE.Pan123Engine().run(spec_for(tmp_path, dry_run=True), em)
    assert not downloaded(tmp_path) and em.ok == 1
    assert server.count(host=CDN) == 0