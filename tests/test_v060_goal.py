"""Comprehensive tests for OmniGrab v0.60.0 (P0 -> P2 flagship milestone)."""
from __future__ import annotations

import json
from pathlib import Path
import time
import zipfile

import pytest
import requests
from PySide6.QtWidgets import QApplication

from cozone import __version__
from cozone.core.archive_extract import find_extractable_archive, find_local_duplicates
from cozone.core.browser_bridge import BrowserBridgeServer, export_companion_extension
from cozone.core.config_backup import export_config_bundle, import_config_bundle
from cozone.core.models import TaskSpec
from cozone.core.netdisk_search_models import NetdiskHit, NetdiskSource
from cozone.core.netdisk_source_health import (
    NetdiskSourceHealth,
    group_netdisk_hits,
    sync_remote_netdisk_feed,
)
from cozone.core.scheduler import FAILED, QUEUED, RUNNING, TaskState
from cozone.core.settings import Settings, tasks_file
from cozone.gui.studio.page_transfers import _channel_badge_text
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 4) -> None:
    for _ in range(ticks):
        app_inst.processEvents()


def test_p0_browser_bridge_rpc_security_and_mv3_extension_export(tmp_path: Path):
    assert tuple(int(x) for x in __version__.split(".")[:2]) >= (0, 60)

    received_takeover: list[dict] = []
    received_admit: list[tuple[str, str]] = []
    srv = BrowserBridgeServer(
        on_takeover=lambda p: received_takeover.append(p),
        on_admit=lambda txt, pwd: received_admit.append((txt, pwd)),
        port=0,
        base_dir=tmp_path,
    )
    port = srv.start()
    assert srv.running and port > 0
    try:
        sess = requests.Session()
        sess.trust_env = False

        # Ping succeeds without token
        r_ping = sess.get(f"http://127.0.0.1:{port}/api/v1/ping", timeout=3)
        assert r_ping.status_code == 200 and r_ping.json()["ok"] is True

        # Missing or wrong Bearer token rejected with 401
        r_unauth = sess.post(f"http://127.0.0.1:{port}/api/v1/takeover", json={"url": "https://a.example/x.zip"}, timeout=3)
        assert r_unauth.status_code == 401

        # Authorized takeover & admit succeed
        hdr = {"Authorization": f"Bearer {srv.token}"}
        r_ok = sess.post(
            f"http://127.0.0.1:{port}/api/v1/takeover",
            headers=hdr,
            json={
                "url": "https://cdn.example.com/pkg.zip",
                "filename": "pkg.zip",
                "cookie": "BDUSS=secret_tok",
                "referer": "https://pan.baidu.com/s/1abc",
            },
            timeout=3,
        )
        assert r_ok.status_code == 200 and len(received_takeover) == 1
        assert received_takeover[0]["cookie"] == "BDUSS=secret_tok"

        r_admit = sess.post(
            f"http://127.0.0.1:{port}/api/v1/admit",
            headers=hdr,
            json={"url": "https://wwm.lanzn.com/iBridge1", "password": "abcd"},
            timeout=3,
        )
        assert r_admit.status_code == 200 and received_admit == [("https://wwm.lanzn.com/iBridge1", "abcd")]

        # Export Manifest V3 companion extension bound to current port & token
        ext_dir = export_companion_extension(tmp_path / "ext", port=port, token=srv.token)
        manifest = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["manifest_version"] == 3
        assert str(port) in (ext_dir / "background.js").read_text(encoding="utf-8")
        assert (ext_dir / "popup.html").is_file() and (ext_dir / "popup.js").is_file()
    finally:
        srv.stop()
        assert not srv.running


def test_p0_netdisk_health_breaker_grouping_and_remote_feed_sync(tmp_path: Path):
    # 1. 30-min circuit breaker + stats
    h = NetdiskSourceHealth(tmp_path, fail_threshold=3, cooldown_seconds=1800)
    t0 = 2000.0
    h.record_ok("s_fast", latency_ms=420, now=t0)
    assert "成功率 100%" in h.summary_text("s_fast", now=t0)
    assert h.record_error("s_bad", "HTTP 400", now=t0) is False
    assert h.record_error("s_bad", "HTTP 400", now=t0 + 1) is False
    assert h.record_error("s_bad", "HTTP 400", now=t0 + 2) is True
    assert h.is_cooled_down("s_bad", now=t0 + 10) is True
    assert "熔断冷却中" in h.summary_text("s_bad", now=t0 + 10)

    s_fast = NetdiskSource(id="s_fast", name="Fast", kind="pansearch_web", enabled=True)
    s_bad = NetdiskSource(id="s_bad", name="Bad", kind="pansou_api", enabled=True)
    filtered, skipped = h.filter_active([s_fast, s_bad], now=t0 + 10)
    assert skipped == 1 and {s.id: s.enabled for s in filtered} == {"s_fast": True, "s_bad": False}

    # 2. Title mirror grouping (login-free first)
    hits = [
        NetdiskHit(platform="baidu", title="PotPlayer 绿色版", url="https://pan.baidu.com/s/1p1", password="1111"),
        NetdiskHit(platform="quark", title="PotPlayer 绿色版", url="https://pan.quark.cn/s/p2"),
        NetdiskHit(platform="ctfile", title="PotPlayer 绿色版", url="https://url84.ctfile.com/f/1-2-3", password="mpyit"),
        NetdiskHit(platform="aliyun", title="蜡笔小新剧场版", url="https://www.alipan.com/s/a1"),
    ]
    groups = group_netdisk_hits(hits)
    assert len(groups) == 2
    assert groups[0].has_login_free is True
    assert groups[0].best_hit.platform == "ctfile"
    assert set(groups[0].platforms) == {"ctfile", "baidu", "quark"}

    # 3. Remote feed sync merges valid public sources & skips loopback/invalid
    feed_json = json.dumps(
        {
            "sources": [
                {"id": "remote_ok", "name": "社区免代理源", "kind": "wp_json", "endpoint": "https://blog.example/wp-json/wp/v2/posts"},
                {"id": "remote_evil", "name": "Loopback", "kind": "pansou_api", "endpoint": "http://127.0.0.1:9999/api"},
            ]
        }
    )
    merged, added = sync_remote_netdisk_feed(
        "https://feed.example/sources.json",
        [s_fast],
        fetcher=lambda url, **kw: (200, feed_json, url),
    )
    assert added == 1 and any(s.id == "remote_ok" for s in merged) and not any(s.id == "remote_evil" for s in merged)


def test_p1_p2_local_dups_archive_detection_and_redacted_config_backup(tmp_path: Path):
    # 1. Local duplicate detection & multi-format archive finder
    sub = tmp_path / "dl" / "lanzou"
    sub.mkdir(parents=True)
    f_7z = sub / "PotPlayer_v1.7z"
    f_7z.write_bytes(b"7z")
    assert find_extractable_archive(sub) == f_7z
    dups = find_local_duplicates(tmp_path / "dl", ["PotPlayer_v1.7z", "missing.zip"])
    assert len(dups) == 1 and dups[0].name == "PotPlayer_v1.7z"

    # 2. Redacted config backup & restore (never leaks tokens/cookies)
    src_cfg = tmp_path / "cfg_src"
    src_cfg.mkdir()
    (src_cfg / "settings.json").write_text(
        json.dumps({"theme": "dark", "max_tasks": 5, "proxy": "http://user:secret@127.0.0.1:7890", "cookie_token": "leak"}),
        encoding="utf-8",
    )
    (src_cfg / "netdisk_sources.json").write_text(
        json.dumps({"schema": 3, "sources": [{"id": "s1", "name": "S1", "kind": "pansou_api", "token": "secret_bearer"}]}),
        encoding="utf-8",
    )
    bundle = export_config_bundle(src_cfg, include_sensitive=False)
    assert "proxy" not in bundle["files"]["settings.json"]
    assert "cookie_token" not in bundle["files"]["settings.json"]
    assert bundle["files"]["netdisk_sources.json"]["sources"][0]["token"] == ""

    dst_cfg = tmp_path / "cfg_dst"
    dst_cfg.mkdir()
    (dst_cfg / "settings.json").write_text(json.dumps({"out_dir": "D:\\KeepMe"}), encoding="utf-8")
    restored = import_config_bundle(bundle, dst_cfg)
    assert "settings.json" in restored and "netdisk_sources.json" in restored
    merged_settings = json.loads((dst_cfg / "settings.json").read_text(encoding="utf-8"))
    assert merged_settings["out_dir"] == "D:\\KeepMe" and merged_settings["max_tasks"] == 5


def test_v060_studio_ui_end_to_end(app, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("OG_BRIDGE_PORT", "0")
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
        # 1. Localhost browser bridge auto-started and Control Center updated
        assert w._bridge_server is not None and w._bridge_server.running
        assert str(w._bridge_server.port) in w.page_control.ext_status_lbl.text()

        # 2. CapturePage multi-mirror smart login-free pruning
        w.page_capture.link_edit.setPlainText(
            "百度：https://pan.baidu.com/s/1abc123456 提取码：1111\n"
            "城通：https://url84.ctfile.com/f/12345-67890-abcdef?p=mpyit\n"
        )
        w.page_capture._refresh_analysis()
        assert not w.page_capture.keep_free_btn.isHidden()
        w.page_capture._keep_only_login_free_links()
        pruned = w.page_capture.link_edit.toPlainText()
        assert "ctfile.com" in pruned and "pan.baidu.com" not in pruned

        # 3. NetdiskSearchWidget grouped view toggle collapses duplicate titles
        w.switch_page("discover")
        w.page_discover.ensure_tab("netdisk")
        _flush(app)
        ndw = w.page_discover._widgets["netdisk"]
        ndw._all_hits = [
            NetdiskHit(platform="ctfile", title="绿色工具箱", url="https://url84.ctfile.com/f/1-2-3", password="free"),
            NetdiskHit(platform="baidu", title="绿色工具箱", url="https://pan.baidu.com/s/1tool", password="2222"),
            NetdiskHit(platform="quark", title="另一资源", url="https://pan.quark.cn/s/other"),
        ]
        ndw._render_table()
        assert ndw.table.rowCount() == 3
        ndw.grouped_view_btn.setChecked(True)
        assert ndw.table.rowCount() == 2
        assert "2 链" in ndw.table.item(0, 0).text()

        # 4. TransfersPage watch-mode speed limit toggle, channel badge, & network recovery auto-resume
        w.page_transfers.watch_limit_btn.setChecked(True)
        assert w.host.s.global_download_kb == 2048
        w.page_transfers.watch_limit_btn.setChecked(False)
        assert w.host.s.global_download_kb == 0

        st_ct = TaskState(spec=TaskSpec(url="https://url84.ctfile.com/f/1-2-3", platform="ctfile", kind="single", out_dir=str(out)))
        assert "免登直下" in _channel_badge_text(st_ct)

        st_net = TaskState(
            spec=TaskSpec(url="https://wwm.lanzn.com/iNetRec1", platform="lanzou", kind="single", out_dir=str(out)),
            status=FAILED,
            message="网络不可用：Connection reset",
        )
        w.sched.tasks[st_net.id] = st_net
        w.host.set_paused(False)
        resumed = w._check_network_recovery(probe_fn=lambda: True)
        assert resumed == 1
        assert w.sched.tasks[st_net.id].status in (QUEUED, RUNNING)
        w.host.set_paused(True)

        # 5. Post-queue auto-extract zip action
        zdir = out / "auto_zip"
        zdir.mkdir()
        zp = zdir / "auto.zip"
        with zipfile.ZipFile(zp, "w") as zf:
            zf.writestr("hello.txt", "world")
        idx_z = w.page_transfers.post_action_combo.findData("extract_zip")
        w.page_transfers.post_action_combo.setCurrentIndex(idx_z)
        st_done = TaskState(
            spec=TaskSpec(url="https://wwm.lanzn.com/iAutoZip", platform="lanzou", kind="single", out_dir=str(out)),
            status=TaskState(spec=st_ct.spec).status,
            folder=str(zdir),
            cur_name="auto.zip",
        )
        st_done.status = "done"
        w.page_transfers._run_post_queue_action([st_done])
        assert (zdir / "auto" / "hello.txt").read_text(encoding="utf-8") == "world"
        time.sleep(0.01)
    finally:
        w.shutdown()
        w.close()
        w.deleteLater()
        _flush(app, 6)
        qt_helpers.flush_deferred_deletes()
