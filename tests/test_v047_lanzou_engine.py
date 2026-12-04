"""v0.47 LanzouEngine 集成：真实 Emitter / MediaDownloader / user_dir，本地 fixture（禁网）。

引擎把 resolver 的直链+下载头交给既有 MediaDownloader；这里验证整条任务链路：
落盘字节、事件计数、dry-run、上限、取消、错误传播、文案、ilanzou 分派。
"""
from __future__ import annotations

import io
import json

import pytest

from cozone.core.errors import PermanentError, UnsupportedError
from cozone.core.events import PREFIX, STOP_OP, Emitter, StopRequested
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines.lanzou_engine import LanzouEngine
from tests.site_server import SiteServer, local_only, mp4_bytes, rewrite_transport

SHARE = "wwp.lanzoup.com"
NODE = "down.lanzoucdn.com"
APIS = "apis.ilanzou.com"
APIX = "apix.ilanzou.com"
HOSTS = [SHARE, NODE, APIS, APIX]

SINGLE_PAGE = ('<html><head><title>测试包.zip - 蓝奏云</title></head>'
               '<body><iframe src="/fn?x"></iframe></body></html>')
IFRAME_PAGE = '<script>var wp_sign="signabc";var ajaxdata="key1";</script><a href="ajaxm.php?file=123">下载</a>'
PWD_PAGE = ('<html><title>测试包.zip - 蓝奏云</title><div id="pwbox">请输入密码</div>'
            '<iframe src="/fn?x"></iframe></html>')
FOLDER_PAGE = ('<script>var lx="2";var fid="7788";var uid="999";var tval="tvalue";var kval="kvalue";'
               'var data={"t":tval,"k":kval};</script><div class="filemore">filemoreajax</div>')


@pytest.fixture(scope="module")
def media():
    return mp4_bytes(0.5)


@pytest.fixture
def server(monkeypatch):
    with SiteServer() as value:
        rewrite_transport(monkeypatch, value, HOSTS)
        yield value


def add_chain(server, media, page=SINGLE_PAGE):
    server.add(SHARE, "/iAbCd", page)
    server.add(SHARE, "/fn", IFRAME_PAGE, query={"x": ""})
    server.add_json(SHARE, "/ajaxm.php", {"zt": 1, "dom": f"https://{NODE}", "url": "abc", "inf": "测试包.zip"},
                    query={"file": "123"}, method="POST")
    server.add(NODE, "/file/abc", status=302, headers={"Location": f"https://{NODE}/real/xyz"})
    server.add(NODE, "/real/xyz", media, content_type="application/octet-stream")


def spec_for(url, tmp_path, **options):
    return TaskSpec(url=url, platform="lanzou", kind="single", out_dir=str(tmp_path),
                    options=TaskOptions(timeout=5, file_workers=2, chunks=1, **options))


def events(em):
    out = []
    for line in em._stream.getvalue().splitlines():
        if line.startswith(PREFIX):
            line = line[len(PREFIX):]
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def run_engine(spec, em, server):
    with local_only(server) as guard:
        LanzouEngine().run(spec, em)
    assert guard.count == 0
    return guard


def downloaded(tmp_path, suffix=".zip"):
    return [f for f in (tmp_path / "lanzou").rglob(f"*{suffix}") if f.is_file()]


def test_single_file_downloads_with_bytes_and_events(server, tmp_path, media):
    add_chain(server, media)
    em = Emitter(io.StringIO())
    run_engine(spec_for(f"https://{SHARE}/iAbCd", tmp_path), em, server)
    files = downloaded(tmp_path)
    assert len(files) == 1 and files[0].read_bytes() == media
    assert em.ok == 1 and em.fail == 0
    assert any(ev.get("t") == "file" and ev.get("status") == "ok" for ev in events(em))
    assert server.count(host=NODE, path="/real/xyz") >= 1


def test_dry_run_writes_nothing(server, tmp_path, media):
    add_chain(server, media)
    em = Emitter(io.StringIO())
    run_engine(spec_for(f"https://{SHARE}/iAbCd", tmp_path, dry_run=True), em, server)
    assert not (tmp_path / "lanzou").exists() or not downloaded(tmp_path)
    assert em.ok == 1 and em.fail == 0
    assert any(ev.get("dry_run") for ev in events(em) if ev.get("t") == "file")
    assert server.count(host=NODE, path="/real/xyz", method="GET") == 0  # resolution HEADs are allowed


def test_max_items_zero_makes_no_request(server, tmp_path, media):
    add_chain(server, media)
    em = Emitter(io.StringIO())
    run_engine(spec_for(f"https://{SHARE}/iAbCd", tmp_path, max_items=0), em, server)
    assert server.count() == 0 and em.ok == 0 and em.fail == 0


def test_cancel_before_start(server, tmp_path, media):
    add_chain(server, media)
    em = Emitter(io.StringIO())
    em.control.put({"op": STOP_OP, "why": "test"})
    with local_only(server):
        with pytest.raises(StopRequested):
            LanzouEngine().run(spec_for(f"https://{SHARE}/iAbCd", tmp_path), em)
    assert not downloaded(tmp_path)


def test_wrong_platform_and_foreign_url_refused(server, tmp_path):
    em = Emitter(io.StringIO())
    spec = spec_for(f"https://{SHARE}/iAbCd", tmp_path)
    spec.platform = "sites"
    with pytest.raises(UnsupportedError):
        LanzouEngine().run(spec, em)
    with pytest.raises(UnsupportedError):
        LanzouEngine().run(spec_for("https://example.com/x", tmp_path), em)
    assert server.count() == 0


def test_folder_downloads_every_file(server, tmp_path, media):
    server.add(SHARE, "/fold", FOLDER_PAGE)
    server.add_json(SHARE, "/filemoreajax.php", {"zt": 2}, method="POST")
    server.add_json(SHARE, "/filemoreajax.php",
                    {"zt": 1, "text": [{"id": "a1", "name_all": "包一.zip", "size": str(len(media))},
                                        {"id": "a2", "name_all": "包二.zip", "size": str(len(media))}]},
                    method="POST", times=1)
    for ident in ("a1", "a2"):
        server.add(SHARE, f"/{ident}", SINGLE_PAGE)
    server.add(SHARE, "/fn", IFRAME_PAGE, query={"x": ""})
    server.add_json(SHARE, "/ajaxm.php", {"zt": 1, "dom": f"https://{NODE}", "url": "abc"},
                    query={"file": "123"}, method="POST")
    server.add(NODE, "/file/abc", status=302, headers={"Location": f"https://{NODE}/real/xyz"})
    server.add(NODE, "/real/xyz", media, content_type="application/octet-stream")
    em = Emitter(io.StringIO())
    run_engine(spec_for(f"https://{SHARE}/fold", tmp_path), em, server)
    files = downloaded(tmp_path)
    assert len(files) == 2 and all(f.read_bytes() == media for f in files)
    assert em.ok == 2 and em.fail == 0


def test_password_from_url_query(server, tmp_path, media):
    add_chain(server, media, page=PWD_PAGE)
    em = Emitter(io.StringIO())
    run_engine(spec_for(f"https://{SHARE}/iAbCd?pwd=ab12", tmp_path), em, server)
    assert len(downloaded(tmp_path)) == 1 and em.ok == 1
    form = server.hits[[h.path for h in server.hits].index("/ajaxm.php")].body.decode("utf-8")
    assert "p=ab12" in form and "kd=1" in form


def test_missing_password_is_permanent_with_guidance(server, tmp_path, media):
    add_chain(server, media, page=PWD_PAGE)
    em = Emitter(io.StringIO())
    with local_only(server):
        with pytest.raises(PermanentError, match="提取码"):
            LanzouEngine().run(spec_for(f"https://{SHARE}/iAbCd", tmp_path), em)
    assert not downloaded(tmp_path)


def test_cancelled_share_propagates(server, tmp_path, media):
    server.add(SHARE, "/iAbCd", "<html>文件取消分享了</html>")
    em = Emitter(io.StringIO())
    with local_only(server):
        with pytest.raises(PermanentError):
            LanzouEngine().run(spec_for(f"https://{SHARE}/iAbCd", tmp_path), em)


def test_existing_file_is_skipped(server, tmp_path, media):
    add_chain(server, media)
    target = tmp_path / "lanzou" / "测试包.zip" / "测试包.zip"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing")
    em = Emitter(io.StringIO())
    run_engine(spec_for(f"https://{SHARE}/iAbCd", tmp_path), em, server)
    assert target.read_bytes() == b"existing"
    assert em.skip == 1 and em.ok == 0
    assert server.count(host=NODE, path="/real/xyz", method="GET") == 0  # probe HEADs are legitimate


def test_captions_written_when_enabled(server, tmp_path, media):
    add_chain(server, media)
    em = Emitter(io.StringIO())
    run_engine(spec_for(f"https://{SHARE}/iAbCd", tmp_path, captions=True), em, server)
    assert len(downloaded(tmp_path)) == 1
    assert len(downloaded(tmp_path, ".txt")) == 1


def test_ilanzou_dispatch_downloads(server, tmp_path, media):
    server.add_json(APIS, "/unproved/getUuid", {"uuid": "testuuid12345"})
    server.add_json(APIX, "/unproved/share/list",
                    {"code": 200, "list": [{"fileType": 1, "fileId": "f1", "fileName": "优享.mp4",
                                             "fileSize": (len(media) + 1023) // 1024}], "totalPage": 1})
    server.add(APIX, "/unproved/file/redirect", status=302,
               headers={"Location": f"https://{NODE}/real/xyz"})
    server.add(NODE, "/real/xyz", media, content_type="application/octet-stream")
    em = Emitter(io.StringIO())
    run_engine(spec_for("https://www.ilanzou.com/s/abc", tmp_path), em, server)
    files = downloaded(tmp_path, ".mp4")
    assert len(files) == 1 and files[0].read_bytes() == media
    assert em.ok == 1 and em.fail == 0
    assert server.count(host=APIS, path="/unproved/getUuid") == 1
    assert server.count(host=APIX, path="/unproved/file/redirect") == 1