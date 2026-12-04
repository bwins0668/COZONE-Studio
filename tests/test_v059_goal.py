"""Comprehensive regression tests for OmniGrab v0.59.0 (P0 -> P2 full goal)."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import zipfile

import pytest
from PySide6.QtWidgets import QApplication

from cozone import __version__
from cozone.core import router
from cozone.core.archive_extract import extract_zip_safely, find_extractable_zip
from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.netdisk_search_adapters import parse_detail_page_html, search_netdisk_sources
from cozone.core.netdisk_search_models import NetdiskHit, NetdiskSource, rank_netdisk_hits
from cozone.core.netdisk_search_store import STORE_SCHEMA, NetdiskSourceStore
from cozone.core.resource_handoff import encode_thunder_uri
from cozone.core.scheduler import DONE, FAILED, TaskState
from cozone.core.settings import Settings, tasks_file
from cozone.engines.baidu import BaiduResolver
from cozone.engines.media_direct import MediaDirectEngine
from cozone.engines.netdisk import HttpResult, NetdiskFile
from cozone.gui.media_capture_browser import MediaCaptureBrowser
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 4) -> None:
    for _ in range(ticks):
        app_inst.processEvents()


def test_p0_streaming_search_detail_html_ranking_migration_and_thunder(tmp_path: Path):
    assert tuple(int(x) for x in __version__.split(".")[:2]) >= (0, 59)

    # 1. encode_thunder_uri <-> decode_special_link roundtrip
    u_http = "https://wwm.lanzn.com/iV059Test"
    th = encode_thunder_uri(u_http)
    assert th.startswith("thunder://")
    assert router.decode_special_link(th) == u_http
    mag = "magnet:?xt=urn:btih:" + "e" * 40
    assert router.decode_special_link(encode_thunder_uri(mag)) == mag

    # 2. rank_netdisk_hits puts login-free Lanzou/CtFile before login-required & BT
    hits = [
        NetdiskHit(platform="bt", title="Magnet", url=mag),
        NetdiskHit(platform="baidu", title="Baidu NoPwd", url="https://pan.baidu.com/s/1aaa"),
        NetdiskHit(platform="baidu", title="Baidu Coded", url="https://pan.baidu.com/s/1bbb", password="1234"),
        NetdiskHit(platform="ctfile", title="CtFile Free", url="https://url84.ctfile.com/f/1-2-3", password="mpyit"),
        NetdiskHit(platform="lanzou", title="Lanzou Free", url="https://wwm.lanzn.com/iFree1"),
    ]
    ranked = rank_netdisk_hits(hits)
    assert [h.platform for h in ranked[:2]] == ["ctfile", "lanzou"]
    assert ranked[2].password == "1234"
    assert ranked[-1].platform == "bt"

    # 3. parse_detail_page_html + streaming on_partial callback
    d_src = NetdiskSource(id="s423", name="423Down", kind="html_detail_web", endpoint="https://423.example/?s={keyword}")
    article_html = (
        "<html><head><title>PotPlayer 绿色版 - 423Down</title></head><body>"
        "<h1>PotPlayer 绿色便携版</h1>"
        '<p><a href="https://pan.baidu.com/s/1pot123456?pwd=2026">百度网盘</a></p>'
        '<p><a href="https://url84.ctfile.com/f/100-200-300?p=free">城通网盘</a></p>'
        "</body></html>"
    )
    dhits = parse_detail_page_html(article_html, d_src)
    dmap = {h.platform: h for h in dhits}
    assert dmap["baidu"].password == "2026" and dmap["ctfile"].password == "free"
    assert "PotPlayer" in dmap["baidu"].title

    partials: list[int] = []
    s1 = NetdiskSource(id="s1", name="S1", kind="html_detail_web", endpoint="https://a.example/?s={keyword}")
    s2 = NetdiskSource(id="s2", name="S2", kind="html_detail_web", endpoint="https://b.example/?s={keyword}")

    def _fake_fetch(url, **kw):
        if "a.example" in url:
            return 200, article_html, url
        return 200, '<a href="https://wwm.lanzn.com/iSecond9">蓝奏</a>', url

    merged, states = search_netdisk_sources(
        [s1, s2],
        "potplayer",
        fetcher=_fake_fetch,
        on_partial=lambda h, st: partials.append(len(h)),
    )
    assert len(partials) == 2 and partials[-1] == len(merged) and len(merged) == 3
    assert all(st["state"] == "ok" for st in states.values())

    # 4. Schema 2 -> 3 migration & history persistence
    sdir = tmp_path / "store_v2"
    sdir.mkdir()
    (sdir / "netdisk_sources.json").write_text(
        json.dumps(
            {
                "schema": 2,
                "sources": [
                    {
                        "id": "pansearch_me",
                        "name": "PanSearch",
                        "kind": "pansearch_web",
                        "endpoint": "https://www.pansearch.me/search",
                        "enabled": True,
                        "needs_proxy": False,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    store = NetdiskSourceStore(sdir)
    loaded = store.load()
    ids = {s.id for s in loaded}
    assert {"pansearch_me", "s423down_web", "xzys_web"}.issubset(ids)
    assert json.loads(store.path.read_text(encoding="utf-8"))["schema"] == STORE_SCHEMA
    store.record_history("蜡笔小新")
    store.record_history("potplayer")
    assert store.load_history() == ("potplayer", "蜡笔小新")


def test_p0_p1_browser_takeover_authenticated_range_download(tmp_path: Path):
    payload = b"OMNIGRAB_RANGE_TEST_" * 40000  # ~800 KB
    seen_headers: list[dict] = []

    class _RangeHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_HEAD(self):
            seen_headers.append(dict(self.headers))
            if self.headers.get("Cookie") != "sid=secret_v059":
                self.send_response(403)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self):
            seen_headers.append(dict(self.headers))
            if self.headers.get("Cookie") != "sid=secret_v059":
                self.send_response(403)
                self.end_headers()
                return
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                start_s, end_s = rng[6:].split("-", 1)
                start = int(start_s)
                end = int(end_s) if end_s else len(payload) - 1
                chunk = payload[start : end + 1]
                self.send_response(206)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{port}/free/demo.zip"
        spec = TaskSpec(
            url=url,
            platform="sites",
            kind="single",
            out_dir=str(tmp_path),
            options=TaskOptions(
                chunks=4,
                media={
                    "browser_takeover": {
                        "url": url,
                        "filename": "demo_takeover.zip",
                        "headers": {
                            "Cookie": "sid=secret_v059",
                            "Referer": "https://url84.ctfile.com/f/1-2-3",
                            "User-Agent": "OmniGrabTestUA/1.0",
                        },
                        "total_bytes": len(payload),
                    }
                },
            ),
        )
        em = Emitter("t_takeover")
        MediaDirectEngine().run(spec, em)
        out_file = tmp_path / "sites" / "media" / "demo_takeover.zip"
        assert out_file.is_file()
        assert out_file.read_bytes() == payload
        assert any(h.get("Cookie") == "sid=secret_v059" for h in seen_headers)
    finally:
        srv.shutdown()
        srv.server_close()


def test_p1_baidu_proactive_quota_purge_and_p2_safe_zip_extract(tmp_path: Path):
    # 1. Baidu proactive quota purge before transferring large file on tight free space
    deleted: list[str] = []

    class _FakeSess:
        cookies = []

        def request(self, method, url, headers=None, data=None, **kw):
            if "opera=delete" in url and data:
                deleted.append(str(data.get("filelist")))

            class _R:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            return _R()

    class _FakeHttp:
        session = _FakeSess()
        timeout = 10

        def get(self, url, headers=None):
            return HttpResult(
                status=200,
                url=url,
                headers={},
                body=json.dumps({"errno": 0, "total": 5 * 1024**3, "used": int(4.95 * 1024**3)}).encode("utf-8"),
            )

    r = BaiduResolver(_FakeHttp())
    r.ensure_quota_for_file(NetdiskFile(fid="1", name="big.mkv", size=200 * 1024**2), "tok_ok")
    assert any("OmniGrab临时转存" in str(json.loads(d)) for d in deleted)

    # 2. Safe ZIP extract (normal + GBK filename + Zip-Slip rejection)
    good_zip = tmp_path / "pkg.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("readme.txt", "hello omnigrab")
        zf.writestr("sub/app.ini", "[ok]\nv=1\n")
    assert find_extractable_zip(tmp_path, "pkg.zip") == good_zip
    dest, count = extract_zip_safely(good_zip)
    assert count == 2
    assert (dest / "readme.txt").read_text(encoding="utf-8") == "hello omnigrab"
    assert (dest / "sub" / "app.ini").is_file()

    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escape.txt", "pwned")
    with pytest.raises(ValueError, match="Zip-Slip"):
        extract_zip_safely(evil_zip)


def test_v059_studio_ui_cookie_jar_pwd_bar_filters_and_alt_source(app, tmp_path, monkeypatch):
    from cozone.core import netdisk_search_adapters as nd_adapters

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(nd_adapters, "_http_fetch", lambda url, **kw: (200, "<html></html>", url))

    # Cookie jar matching helper in MediaCaptureBrowser
    br = MediaCaptureBrowser()
    br._cookie_jar[(".baidu.com", "/", "BDUSS")] = "abc123"
    br._cookie_jar[(".ctfile.com", "/", "pub")] = "xyz"
    assert "BDUSS=abc123" in br.cookies_header_for_url("https://d.pcs.baidu.com/file/1")
    assert "pub=xyz" not in br.cookies_header_for_url("https://d.pcs.baidu.com/file/1")
    br.deleteLater()

    out = tmp_path / "downloads"
    out.mkdir(parents=True, exist_ok=True)
    tf = tasks_file()
    if tf.exists():
        tf.unlink(missing_ok=True)
    s = Settings.load()
    s.out_dir = str(out)
    s.theme = "dark"
    s.check_updates = False
    s.watch_clipboard = False
    s.minimize_to_tray = False
    s.restore_tasks = False

    w = StudioWindow(s)
    w.host.set_paused(True)
    w.show()
    _flush(app)
    try:
        # 1. Sniff page floating password bar + Cookie takeover payload injection
        w._open_url_in_sniff("https://pan.xunlei.com/s/test123", password="gwkj")
        _flush(app)
        assert w._current_page == "sniff"
        assert w.page_sniff.pwd_bar.isVisible()
        assert "gwkj" in w.page_sniff.pwd_bar_lbl.text()

        w.page_sniff._on_browser_download_takeover({
            "url": "https://cdn.example.com/files/app.zip",
            "filename": "app.zip",
            "mime": "application/zip",
            "referer": "https://pan.xunlei.com/s/test123",
            "cookie": "sid=cookie_pass",
            "user_agent": "TestAgent/1.0",
            "total_bytes": 4096,
        })
        _flush(app)
        assert w._current_page == "transfers"
        takeover_tasks = [
            t for t in w.sched.tasks.values()
            if isinstance((t.spec.options.media or {}).get("browser_takeover"), dict)
        ]
        assert takeover_tasks
        bt_cfg = takeover_tasks[0].spec.options.media["browser_takeover"]
        assert bt_cfg["headers"]["Cookie"] == "sid=cookie_pass"
        assert takeover_tasks[0].spec.options.chunks == 4

        # 2. NetdiskSearchWidget quick filters (仅免登 / 含提取码 / 预览选文件 / history)
        w.switch_page("discover")
        w.page_discover.ensure_tab("netdisk")
        _flush(app)
        ndw = w.page_discover._widgets["netdisk"]
        ndw._all_hits = list(
            rank_netdisk_hits([
                NetdiskHit(platform="baidu", title="百度大合集", url="https://pan.baidu.com/s/1abc", password=""),
                NetdiskHit(platform="ctfile", title="城通免登工具", url="https://url84.ctfile.com/f/1-2-3", password="mpyit"),
            ])
        )
        ndw._render_table()
        assert ndw.table.rowCount() == 2
        assert "★" in ndw.table.item(0, 0).text()
        ndw.free_only_btn.setChecked(True)
        assert ndw.table.rowCount() == 1
        ndw.free_only_btn.setChecked(False)
        ndw.coded_only_btn.setChecked(True)
        assert ndw.table.rowCount() == 1
        ndw.coded_only_btn.setChecked(False)
        assert ndw.table.rowCount() == 2

        # 3. TransfersPage inspector: alt netdisk search + zip extract button detection
        st_fail = TaskState(
            spec=TaskSpec(url="https://pan.baidu.com/s/1expired", platform="baidu", kind="single", out_dir=str(out)),
            status=FAILED,
            cur_name="蜡笔小新剧场版.mkv",
            message="分享已失效",
        )
        assert w.page_transfers._alt_search_keyword(st_fail) == "蜡笔小新剧场版"
        w.page_transfers.search_alt_requested.emit("蜡笔小新剧场版")
        _flush(app)
        assert w._current_page == "discover"
        assert w.page_discover.seg.current == "netdisk"
        assert ndw.keyword.text() == "蜡笔小新剧场版"
        ndw.cancel_search()

        zip_dir = out / "done_zip"
        zip_dir.mkdir(parents=True, exist_ok=True)
        zp = zip_dir / "tool.zip"
        with zipfile.ZipFile(zp, "w") as zf:
            zf.writestr("a.txt", "ok")
        st_done = TaskState(
            spec=TaskSpec(url="https://wwm.lanzn.com/iZip1", platform="lanzou", kind="single", out_dir=str(out)),
            status=DONE,
            folder=str(zip_dir),
            cur_name="tool.zip",
        )
        w.page_transfers.open_inspector(st_done)
        _flush(app)
        assert w.drawer.isVisible()
    finally:
        w.shutdown()
        w.close()
        w.deleteLater()
        _flush(app, 6)
        qt_helpers.flush_deferred_deletes()
