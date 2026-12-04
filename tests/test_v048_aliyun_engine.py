"""v0.48 P3d 阿里云盘引擎集成：登录取链下载，本地 fixture（禁网）。"""
from __future__ import annotations

import io

import pytest

from cozone.core.errors import NeedLoginError
from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import aliyun_engine as AE
from tests.site_server import SiteServer, local_only, mp4_bytes, rewrite_transport

API = "api.alipan.com"
CDN = "cdn.alipan.com"
HOSTS = [API, "auth.alipan.com", "www.alipan.com", CDN]
ANON = "/adrive/v3/share_link/get_share_by_anonymous"
TOKEN = "/v2/share_link/get_share_token"
LIST = "/adrive/v3/file/list"
DOWNLOAD = "/v2/file/get_share_link_download_url"
SHARE = "abc123"


@pytest.fixture(scope="module")
def media():
    return mp4_bytes(0.5)


@pytest.fixture
def server(monkeypatch):
    with SiteServer() as value:
        rewrite_transport(monkeypatch, value, HOSTS)
        yield value


def add_chain(server, media):
    server.add_json(API, ANON, {"share_name": "分享标题", "has_pwd": False}, method="POST",
                    query={"share_id": SHARE})
    server.add_json(API, TOKEN, {"share_token": "ST"}, method="POST")
    server.add_json(API, LIST, {"items": [{"file_id": "f1", "name": "文件.mp4", "size": len(media),
                                           "type": "file", "drive_id": "drive1"}], "next_marker": ""},
                    method="POST")
    server.add_json(API, DOWNLOAD, {"download_url": f"https://{CDN}/file.bin"}, method="POST")
    server.add(CDN, "/file.bin", media, content_type="application/octet-stream")


def spec_for(tmp_path, **options):
    return TaskSpec(url=f"https://www.alipan.com/s/{SHARE}", platform="aliyun", kind="single",
                    out_dir=str(tmp_path), options=TaskOptions(timeout=5, file_workers=2, chunks=1, **options))


def downloaded(tmp_path):
    return [f for f in (tmp_path / "aliyun").rglob("*") if f.is_file() and f.suffix != ".txt"]


def test_login_download(server, tmp_path, media, monkeypatch):
    add_chain(server, media)
    monkeypatch.setattr(AE, "read_login_meta", lambda key: {"access_token": "ACCESS", "refresh_token": "REFRESH"})
    em = Emitter(io.StringIO())
    with local_only(server) as guard:
        AE.AliyunEngine().run(spec_for(tmp_path), em)
    assert guard.count == 0
    files = downloaded(tmp_path)
    assert len(files) == 1 and files[0].read_bytes() == media and em.ok == 1


def test_no_token_needs_login(server, tmp_path, media, monkeypatch):
    add_chain(server, media)
    monkeypatch.setattr(AE, "read_login_meta", lambda key: {})
    em = Emitter(io.StringIO())
    with local_only(server):
        with pytest.raises(NeedLoginError):
            AE.AliyunEngine().run(spec_for(tmp_path), em)
    assert not downloaded(tmp_path)


def test_dry_run_writes_nothing(server, tmp_path, media, monkeypatch):
    add_chain(server, media)
    monkeypatch.setattr(AE, "read_login_meta", lambda key: {"access_token": "ACCESS"})
    em = Emitter(io.StringIO())
    with local_only(server):
        AE.AliyunEngine().run(spec_for(tmp_path, dry_run=True), em)
    assert not downloaded(tmp_path) and em.ok == 1
    assert server.count(host=CDN) == 0