"""Comprehensive tests for OmniGrab v0.61.0 (P0 -> P3 full flagship goal)."""
from __future__ import annotations

import json
from pathlib import Path
import time

import pytest
import requests
from PySide6.QtWidgets import QApplication

from cozone import __version__
from cozone.core.browser_bridge import export_companion_extension
from cozone.core.dedup_scanner import recycle_redundant_duplicates, scan_exact_duplicates
from cozone.core.keyword_watch import KeywordWatchStore, check_keyword_watch
from cozone.core.lan_remote import LanRemoteServer
from cozone.core.netdisk_export import export_netdisk_hits
from cozone.core.netdisk_search_models import NetdiskHit, NetdiskSource
from cozone.core.post_process import (
    apply_episode_renames,
    categorize_takeover_subdir,
    compute_file_sha256,
    plan_episode_renames,
    undo_episode_renames,
)
from cozone.core.settings import Settings, tasks_file
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 4) -> None:
    for _ in range(ticks):
        app_inst.processEvents()


def test_p0_keyword_watch_diff_and_netdisk_exporters(tmp_path: Path):
    assert tuple(int(x) for x in __version__.split(".")[:2]) >= (0, 61)

    # 1. KeywordWatchStore + diff detection
    store = KeywordWatchStore(tmp_path)
    h_old = NetdiskHit(platform="baidu", title="蜡笔小新 2024", url="https://pan.baidu.com/s/1old", password="1111")
    w, created = store.add_keyword("蜡笔小新", initial_hits=[h_old])
    assert created is True and len(w.seen_keys) == 1 and w.unread_count == 0

    src = NetdiskSource(id="ps", name="PS", kind="pansou_api", endpoint="http://127.0.0.1:8888/api/search", enabled=True)
    ps_payload = {
        "code": 0,
        "data": {
            "merged_by_type": {
                "baidu": [{"url": "https://pan.baidu.com/s/1old", "password": "1111", "note": "蜡笔小新 2024"}],
                "ctfile": [{"url": "https://url84.ctfile.com/f/10-20-30?p=free", "password": "free", "note": "蜡笔小新 2026 新剧场版"}],
            }
        },
    }
    updated, added_n = check_keyword_watch(w, [src], fetcher=lambda u, **kw: (200, json.dumps(ps_payload), u))
    assert added_n == 1 and updated.unread_count == 1
    assert updated.new_hits[0]["platform"] == "ctfile"
    store.upsert(updated)
    assert store.load()[0].unread_count == 1
    assert store.mark_read(updated.id) is True
    assert store.load()[0].unread_count == 0

    # 2. Exporters: txt, thunder, markdown
    hits = [h_old, NetdiskHit(platform="ctfile", title="PotPlayer | 便携", url="https://url84.ctfile.com/f/1-2-3", password="mpyit")]
    txt = export_netdisk_hits(hits, "txt")
    assert "提取码: 1111" in txt and "提取码: mpyit" in txt
    th = export_netdisk_hits(hits, "thunder")
    assert all(line.startswith("thunder://") for line in th.splitlines()) and len(th.splitlines()) == 2
    md = export_netdisk_hits(hits, "markdown")
    assert "| 平台 | 资源标题 |" in md and "PotPlayer \\| 便携" in md


def test_p1_p3_extension_v2_post_process_and_exact_dedup_scanner(tmp_path: Path):
    # 1. Companion Extension v2 includes scripting scanner
    ext = export_companion_extension(tmp_path / "ext2", port=19765, token="tok_v061")
    manifest = json.loads((ext / "manifest.json").read_text(encoding="utf-8"))
    assert "scripting" in manifest["permissions"]
    assert "scanPage" in (ext / "popup.html").read_text(encoding="utf-8")

    # 2. Auto-categorization & SHA-256
    assert categorize_takeover_subdir("movie.mkv") == "videos"
    assert categorize_takeover_subdir("PotPlayer.exe") == "software"
    assert categorize_takeover_subdir("pack.7z") == "archives"
    assert categorize_takeover_subdir("book.epub") == "documents"
    assert categorize_takeover_subdir("song.flac") == "audio"

    f_sha = tmp_path / "sample.bin"
    f_sha.write_bytes(b"omnigrab_v061")
    assert len(compute_file_sha256(f_sha)) == 64

    # 3. Episode batch rename plan -> apply -> undo
    ep_dir = tmp_path / "蜡笔小新"
    ep_dir.mkdir()
    e1 = ep_dir / "蜡笔小新 第01集 1080P.mp4"
    e2 = ep_dir / "[Sub] 蜡笔小新 EP02.mkv"
    e1.write_bytes(b"v1")
    e2.write_bytes(b"v2")
    plan = plan_episode_renames(ep_dir)
    assert len(plan) == 2
    assert plan[0][1].name == "蜡笔小新 S01E01.mp4" or plan[1][1].name == "蜡笔小新 S01E01.mp4"
    done = apply_episode_renames(plan)
    assert len(done) == 2 and not e1.exists() and (ep_dir / "蜡笔小新 S01E01.mp4").is_file()
    restored = undo_episode_renames(done)
    assert restored == 2 and e1.is_file() and e2.is_file()

    # 4. Three-stage exact duplicate scanner + safe recycle bin
    droot = tmp_path / "dedup"
    (droot / "a").mkdir(parents=True)
    (droot / "b").mkdir(parents=True)
    same_blob = b"DUPLICATE_DATA_" * 10000  # ~150 KB
    diff_blob = b"DIFFERENT_DATA_" * 10000  # same size!
    f1 = droot / "a" / "copy1.bin"
    f2 = droot / "b" / "copy2.bin"
    f3 = droot / "b" / "unique_same_size.bin"
    f1.write_bytes(same_blob)
    time.sleep(0.02)
    f2.write_bytes(same_blob)
    f3.write_bytes(diff_blob)
    groups = scan_exact_duplicates(droot, min_bytes=1024)
    assert len(groups) == 1
    assert groups[0].files[0] == f2  # newest kept
    assert groups[0].redundant_files == (f1,)
    trashed: list[str] = []
    removed, reclaimed = recycle_redundant_duplicates(groups, trash_fn=lambda p: (trashed.append(p), True)[1])
    assert removed == 1 and reclaimed == len(same_blob) and trashed == [str(f1)]


def test_p3_lan_remote_server_pin_auth_search_and_admit():
    admitted: list[str] = []
    paused_state = [False]

    def _toggle():
        paused_state[0] = not paused_state[0]
        return paused_state[0]

    srv = LanRemoteServer(
        on_admit=lambda txt: admitted.append(txt),
        on_toggle_pause=_toggle,
        status_provider=lambda: {"running": 1, "queued": 2, "done": 3, "paused": paused_state[0], "speed_text": "5 MB/s"},
        search_provider=lambda kw: [{"platform": "ctfile", "platform_label": "城通网盘", "title": kw, "password": "free", "source_name": "mpyit", "admit_line": "https://url84.ctfile.com/f/1-2-3"}],
        port=0,
        bind_host="127.0.0.1",
    )
    url, pin = srv.start()
    assert srv.running and len(pin) == 6 and pin in url
    try:
        sess = requests.Session()
        sess.trust_env = False
        base = f"http://127.0.0.1:{srv.port}"

        # Mobile HTML page served
        r_html = sess.get(f"{base}/", timeout=3)
        assert r_html.status_code == 200 and "手机遥控" in r_html.text

        # Wrong PIN rejected with 401
        assert sess.get(f"{base}/api/status", headers={"X-OmniGrab-Pin": "000000"}, timeout=3).status_code == 401

        # Valid PIN works for status, admit, search, pause
        hdr = {"X-OmniGrab-Pin": pin}
        st = sess.get(f"{base}/api/status", headers=hdr, timeout=3).json()
        assert st["ok"] is True and st["running"] == 1
        assert sess.post(f"{base}/api/admit", headers=hdr, json={"text": "https://wwm.lanzn.com/iPhone1"}, timeout=3).json()["ok"] is True
        assert admitted == ["https://wwm.lanzn.com/iPhone1"]
        sr = sess.post(f"{base}/api/search", headers=hdr, json={"keyword": "potplayer"}, timeout=3).json()
        assert sr["ok"] is True and len(sr["hits"]) == 1
        pr = sess.post(f"{base}/api/pause", headers=hdr, json={}, timeout=3).json()
        assert pr["ok"] is True and pr["paused"] is True
    finally:
        srv.stop()
        assert not srv.running


def test_v061_studio_ui_wiring_smoke(app, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("OG_BRIDGE_PORT", "0")
    monkeypatch.setenv("OG_LAN_PORT", "0")
    monkeypatch.setenv("OG_LAN_BIND", "127.0.0.1")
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
        # 1. OmniBar companion bridge indicator instantiated (permanently hidden on slim v0.86+ bar)
        assert hasattr(w.omnibar, "bridge_btn") and w.omnibar.bridge_btn.isHidden()

        # 2. Netdisk keyword watch button & Subscriptions keyword tab
        w.switch_page("discover")
        w.page_discover.ensure_tab("netdisk")
        _flush(app)
        ndw = w.page_discover._widgets["netdisk"]
        ndw.keyword.setText("蜡笔小新")
        ndw._add_keyword_watch()
        w.switch_page("subscriptions")
        w.page_subscriptions.mode_seg.set_current("keywords", emit=True)
        _flush(app)
        assert w.page_subscriptions.mode_stack.currentIndex() == 1
        assert len(w.page_subscriptions._kw_store.load()) == 1

        # 3. LAN Phone Remote opt-in toggle starts server & renders QR code, then turns off cleanly
        w.switch_page("control")
        w.page_control.select_tab("general")
        _flush(app)
        w.page_control.lan_toggle_btn.setChecked(True)
        _flush(app)
        assert getattr(w, "_lan_remote", None) is not None and w._lan_remote.running
        assert not w.page_control.lan_qr_lbl.isHidden()
        w.page_control.lan_toggle_btn.setChecked(False)
        _flush(app)
        assert getattr(w, "_lan_remote", None) is None
    finally:
        w.shutdown()
        w.close()
        w.deleteLater()
        _flush(app, 6)
        qt_helpers.flush_deferred_deletes()
