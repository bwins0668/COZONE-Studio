"""v0.48 P3a 夸克/UC 引擎集成：真实 Emitter/MediaDownloader，本地 fixture（禁网）。

游客 __pugs 绑定、登录免转存、夸克转存兜底+清理、UC 视频原画、dry-run/上限/取消。
"""
from __future__ import annotations

import io
import json

import pytest

from cozone.core.errors import NeedLoginError, UnsupportedError
from cozone.core.events import STOP_OP, Emitter, StopRequested
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines.quark_engine import QuarkEngine, UcEngine
from tests.site_server import SiteServer, local_only, mp4_bytes, rewrite_transport

QUARK = "drive-pc.quark.cn"
UC = "pc-api.uc.cn"
CDN = "cdn.quark.cn"
HOSTS = [QUARK, UC, "pan.quark.cn", "drive.uc.cn", "fast.uc.cn", CDN]
TOKEN = "/1/clouddrive/share/sharepage/token"
DETAIL = "/1/clouddrive/share/sharepage/detail"
UC_DETAIL = "/1/clouddrive/transfer_share/detail"
DOWNLOAD = "/1/clouddrive/file/download"
SORT = "/1/clouddrive/file/sort"
FILE = "/1/clouddrive/file"
SAVE = "/1/clouddrive/share/sharepage/save"
TASK = "/1/clouddrive/task"
DELETE = "/1/clouddrive/file/delete"
PREVIEW = "/1/clouddrive/share/sharepage/video_preview"


@pytest.fixture(scope="module")
def media():
    return mp4_bytes(0.5)


@pytest.fixture
def server(monkeypatch):
    with SiteServer() as value:
        rewrite_transport(monkeypatch, value, HOSTS)
        yield value


def ok(data):
    return {"status": 200, "code": 0, "data": data}


def add_share(server, host=QUARK, detail=DETAIL, name="文件.mp4", fid="F1"):
    server.add_json(host, TOKEN, ok({"stoken": "ST", "title": "测试分享"}), method="POST")
    server.add_json(host, detail, ok({"list": [{"fid": fid, "file_name": name, "size": 1000,
                                                "dir": False, "share_fid_token": "TK", "pdir_fid": "0"}]}))


def add_download(server, media, *, pugs=True, host=QUARK):
    def reply(hit):
        headers = {"Set-Cookie": "__pugs=GV; Path=/"} if pugs else {}
        return 200, headers, json.dumps(ok([{"download_url": f"https://{CDN}/real",
                                             "file_name": "文件.mp4", "size": len(media)}])).encode()
    server.add(host, DOWNLOAD, reply, method="POST")
    server.add(CDN, "/real", media, content_type="application/octet-stream")


def spec_for(url, tmp_path, platform="quark", cookies=None, **options):
    return TaskSpec(url=url, platform=platform, kind="single", out_dir=str(tmp_path), cookies=cookies,
                    options=TaskOptions(timeout=5, file_workers=2, chunks=1, **options))


def login_cookies(tmp_path, domain=".quark.cn"):
    path = tmp_path / "cookies.txt"
    path.write_text("# Netscape HTTP Cookie File\n"
                    f"{domain}\tTRUE\t/\tFALSE\t0\t__pus\tLOGINVAL\n", encoding="utf-8")
    return {"file": str(path)}


def events(em):
    out = []
    for line in em._stream.getvalue().splitlines():
        from cozone.core.events import PREFIX
        if line.startswith(PREFIX):
            line = line[len(PREFIX):]
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def downloaded(tmp_path, platform="quark"):
    return [f for f in (tmp_path / platform).rglob("*") if f.is_file() and f.suffix != ".txt"]


def test_guest_download_binds_pugs(server, tmp_path, media):
    add_share(server)
    add_download(server, media)
    em = Emitter(io.StringIO())
    with local_only(server) as guard:
        QuarkEngine().run(spec_for("https://pan.quark.cn/s/abc", tmp_path), em)
    assert guard.count == 0
    files = downloaded(tmp_path)
    assert len(files) == 1 and files[0].read_bytes() == media and em.ok == 1
    dl = next(h for h in server.hits if h.path == DOWNLOAD)
    assert "__pus" not in dl.body.decode()  # guest payload carries no login cookie
    real = next(h for h in server.hits if h.host == CDN and h.path == "/real")
    assert real.method == "GET"


def test_expired_direct_link_is_renewed_and_commits_one_file(server, tmp_path, media):
    add_share(server)
    server.add_json(QUARK, DOWNLOAD, ok([{"download_url": f"https://{CDN}/renewed",
                                          "file_name": "文件.mp4", "size": len(media)}]), method="POST")
    server.add_json(QUARK, DOWNLOAD, ok([{"download_url": f"https://{CDN}/expired",
                                          "file_name": "文件.mp4", "size": len(media)}]), method="POST", times=1)
    server.add(CDN, "/expired", b"expired", status=403)
    server.add(CDN, "/renewed", media)
    spec = spec_for("https://pan.quark.cn/s/abc", tmp_path, cookies=login_cookies(tmp_path))
    em = Emitter(io.StringIO())
    with local_only(server) as guard:
        QuarkEngine().run(spec, em)

    assert guard.count == 0
    hops = [hit.path for hit in server.hits if hit.path == DOWNLOAD or hit.host == CDN]
    assert hops == [DOWNLOAD, "/expired", DOWNLOAD, "/renewed"]
    saved, = downloaded(tmp_path)
    assert saved.name == "文件.mp4" and saved.read_bytes() == media and em.ok == 1


def test_guest_over_limit_needs_login(server, tmp_path, media):
    add_share(server)
    server.add_json(QUARK, DOWNLOAD, {"status": 400, "code": 23018, "message": "超出游客上限"}, method="POST")
    em = Emitter(io.StringIO())
    with local_only(server):
        with pytest.raises(NeedLoginError):
            QuarkEngine().run(spec_for("https://pan.quark.cn/s/abc", tmp_path), em)
    assert not downloaded(tmp_path)


def test_login_direct_download_carries_cookie(server, tmp_path, media):
    add_share(server)
    add_download(server, media, pugs=False)
    em = Emitter(io.StringIO())
    spec = spec_for("https://pan.quark.cn/s/abc", tmp_path, cookies=login_cookies(tmp_path))
    with local_only(server) as guard:
        QuarkEngine().run(spec, em)
    assert guard.count == 0
    assert len(downloaded(tmp_path)) == 1 and em.ok == 1


def test_quark_transfer_fallback_and_cleanup(server, tmp_path, media):
    add_share(server)
    # download: first call refuses (generic), second (after transfer) succeeds — reverse fixture order
    server.add(QUARK, DOWNLOAD, lambda hit: (200, {}, json.dumps(
        ok([{"download_url": f"https://{CDN}/real", "file_name": "文件.mp4", "size": len(media)}])).encode()),
        method="POST")
    server.add_json(QUARK, DOWNLOAD, {"status": 400, "code": 99999, "message": "需要先转存"},
                    method="POST", times=1)
    server.add(CDN, "/real", media, content_type="application/octet-stream")
    server.add_json(QUARK, SORT, ok({"list": []}))
    mkdir_calls = []

    def mkdir(hit):
        mkdir_calls.append(json.loads(hit.body))
        fid = "ROOT" if len(mkdir_calls) == 1 else "SUB"
        return 200, {}, json.dumps(ok({"fid": fid})).encode()

    server.add(QUARK, FILE, mkdir, method="POST")
    server.add_json(QUARK, SAVE, ok({"task_id": "T1"}), method="POST")
    server.add_json(QUARK, TASK, ok({"finished_at": 1, "save_as": {"save_as_top_fids": ["SAVED"]}}))
    server.add_json(QUARK, DELETE, ok({}), method="POST")
    em = Emitter(io.StringIO())
    spec = spec_for("https://pan.quark.cn/s/abc", tmp_path, cookies=login_cookies(tmp_path))
    with local_only(server) as guard:
        QuarkEngine().run(spec, em)
    assert guard.count == 0
    assert len(downloaded(tmp_path)) == 1 and em.ok == 1
    assert mkdir_calls[0]["file_name"] == "COZONE临时转存"
    assert mkdir_calls[1]["pdir_fid"] == "ROOT"
    save = next(h for h in server.hits if h.path == SAVE)
    assert json.loads(save.body)["to_pdir_fid"] == "SUB"
    delete = next(h for h in server.hits if h.path == DELETE)
    assert json.loads(delete.body)["filelist"] == ["SUB"]  # temp copy cleaned after download


def test_uc_video_preview_original_quality(server, tmp_path, media):
    add_share(server, host=UC, detail=UC_DETAIL, name="视频.mp4")
    server.add_json(UC, PREVIEW, ok({"play_info": {"url": f"https://{CDN}/preview", "size": len(media)}}))
    server.add(CDN, "/preview", media, content_type="application/octet-stream")
    em = Emitter(io.StringIO())
    spec = spec_for("https://drive.uc.cn/s/abc", tmp_path, platform="uc",
                    cookies=login_cookies(tmp_path, ".uc.cn"))
    with local_only(server) as guard:
        UcEngine().run(spec, em)
    assert guard.count == 0
    files = downloaded(tmp_path, "uc")
    assert len(files) == 1 and files[0].read_bytes() == media
    assert server.count(host=UC, path=PREVIEW) == 1
    assert server.count(host=UC, path=DOWNLOAD) == 0  # preview replaced the ordinary endpoint


def test_dry_run_writes_nothing(server, tmp_path, media):
    add_share(server)
    add_download(server, media)
    em = Emitter(io.StringIO())
    with local_only(server):
        QuarkEngine().run(spec_for("https://pan.quark.cn/s/abc", tmp_path, dry_run=True), em)
    assert not downloaded(tmp_path) and em.ok == 1
    assert server.count(host=CDN) == 0


def test_max_items_zero_no_request(server, tmp_path):
    em = Emitter(io.StringIO())
    QuarkEngine().run(spec_for("https://pan.quark.cn/s/abc", tmp_path, max_items=0), em)
    assert server.count() == 0


def test_cancel_before_start(server, tmp_path, media):
    add_share(server)
    add_download(server, media)
    em = Emitter(io.StringIO())
    em.control.put({"op": STOP_OP, "why": "test"})
    with local_only(server):
        with pytest.raises(StopRequested):
            QuarkEngine().run(spec_for("https://pan.quark.cn/s/abc", tmp_path), em)
    assert not downloaded(tmp_path)


def test_wrong_platform_and_bad_url(server, tmp_path):
    em = Emitter(io.StringIO())
    with pytest.raises(UnsupportedError):
        UcEngine().run(spec_for("https://pan.quark.cn/s/abc", tmp_path, platform="quark"), em)
    with pytest.raises(UnsupportedError):
        QuarkEngine().run(spec_for("https://pan.quark.cn/notshare", tmp_path), em)
    assert server.count() == 0


def test_folder_expands_subdirectory(server, tmp_path, media):
    server.add_json(QUARK, TOKEN, ok({"stoken": "ST", "title": "文件夹"}), method="POST")
    server.add_json(QUARK, DETAIL, ok({"list": [{"fid": "D1", "file_name": "子目录", "size": 0,
                                                 "dir": True, "share_fid_token": "DT", "pdir_fid": "0"}]}),
                    query={"pdir_fid": "0"})
    server.add_json(QUARK, DETAIL, ok({"list": [{"fid": "F1", "file_name": "文件.mp4", "size": 1000,
                                                 "dir": False, "share_fid_token": "TK", "pdir_fid": "D1"}]}),
                    query={"pdir_fid": "D1"})
    add_download(server, media)
    em = Emitter(io.StringIO())
    with local_only(server) as guard:
        QuarkEngine().run(spec_for("https://pan.quark.cn/s/abc", tmp_path), em)
    assert guard.count == 0
    assert len(downloaded(tmp_path)) == 1 and em.ok == 1
