"""COZONE Studio v1.7.0 WS-D1 (G01) verification suite:
1. Eager heavy import stripping (zero cozone.engines / yt_dlp on boot) & AES-128/192/256 parity with yt_dlp.aes.
2. ControlCenterPage lazy Tabs 1..3 construction, <45ms cold / <12ms hot switch, async health FnWorkers & 15s TTL.
3. StudioWindow & OmniBar fixes: MusicDownloadHistoryStore.records(), IntentPopover.dismiss() cancel/disconnect/release,
   offer_clipboard_text hasText() + >64KB skip + shutdown guard, claim_media_focus("cinema") delegation.
4. BrowserBridgeServer idle-socket instant shutdown, extension DOM API (&copy/&reg/&times), SSRF rejection & ctrl-char stripping.
5. Static hygiene across all G01-owned files (UTF-8 LF, 0 #RRGGBB hex in studio, tooltips <= 20 chars, privacy_gate 0 hits).
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
import requests

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import browser_bridge as bb_mod
from cozone.core import diagnostics as D
from cozone.core import music_ytdlp_fallback as myf_mod
from cozone.core import settings as _settings_mod
from cozone.core import vhub_p5_client as p5_mod
from cozone.core.settings import Settings
from cozone.engines import aes_pure
from cozone.gui.studio import omnibar as omnibar_mod
from cozone.gui.studio import page_control_center as pcc_mod
from cozone.gui.studio import window as window_mod
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.media_focus import claim_media_focus, release_media_focus
from cozone.gui.studio.omnibar import IntentPopover, OmniBar
from cozone.gui.studio.page_control_center import ControlCenterPage
from cozone.gui.studio.theme import studio_theme
from tests import qt_helpers
from tools import privacy_gate

REPO_ROOT = Path(__file__).resolve().parents[1]

G01_OWNED_FILES: tuple[Path, ...] = (
    REPO_ROOT / "cozone" / "gui" / "studio" / "page_control_center.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "window.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "omnibar.py",
    REPO_ROOT / "cozone" / "core" / "netdisk_search_adapters.py",
    REPO_ROOT / "cozone" / "core" / "vhub_p5_client.py",
    REPO_ROOT / "cozone" / "engines" / "aes_pure.py",
    REPO_ROOT / "cozone" / "core" / "music_ytdlp_fallback.py",
    REPO_ROOT / "cozone" / "core" / "browser_bridge.py",
    Path(__file__).resolve(),
)

G01_STUDIO_FILES: tuple[Path, ...] = (
    REPO_ROOT / "cozone" / "gui" / "studio" / "page_control_center.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "window.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "omnibar.py",
)


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


def _flush(app: QApplication, ticks: int = 5) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


def _wait_until(app: QApplication, predicate, timeout_ms: int = 8000) -> None:
    deadline = time.monotonic() + timeout_ms / 1000.0
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.02)
        app.processEvents()
    assert predicate(), f"Condition did not become True within {timeout_ms}ms"


def _make_isolated_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[StudioHost, Path, Path, Path]:
    app_root = tmp_path / "roaming" / "COZONE"
    cache_root = tmp_path / "local" / "COZONE"
    out_root = tmp_path / "downloads"
    for d in (app_root, cache_root, out_root):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setattr(_settings_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr(_settings_mod, "cache_dir", lambda: cache_root)
    s = Settings(out_dir=str(out_root), auto_update_kernel=False, motion_mode="reduced")
    s.check_updates = False
    s.health_probe = False
    host = StudioHost(s)
    host.set_paused(True)
    return host, app_root, cache_root, out_root


# ======================================================================
# 1. Eager Heavy Import Stripping & AES-128/192/256 Parity
# ======================================================================


def _subprocess_loaded_modules(import_stmt: str) -> set[str]:
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    code = f"import json, sys; {import_stmt}; print(json.dumps(sorted(sys.modules.keys())))"
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    import json

    return set(json.loads(proc.stdout.strip().splitlines()[-1]))


def test_g01_subprocess_import_audit_zero_eager_engines_or_ytdlp() -> None:
    omni_mods = _subprocess_loaded_modules("import cozone.gui.studio.omnibar")
    for forbidden in ("cozone.engines", "cozone.engines.netdisk", "requests", "urllib3", "yt_dlp"):
        assert forbidden not in omni_mods, f"omnibar eagerly imported {forbidden}"

    nd_mods = _subprocess_loaded_modules("import cozone.core.netdisk_search_adapters")
    for forbidden in ("cozone.engines", "cozone.engines.netdisk", "yt_dlp"):
        assert forbidden not in nd_mods, f"netdisk_search_adapters eagerly imported {forbidden}"

    p5_mods = _subprocess_loaded_modules("import cozone.core.vhub_p5_client")
    assert "yt_dlp" not in p5_mods, "vhub_p5_client eagerly imported yt_dlp"
    assert not any(m.startswith("yt_dlp.") for m in p5_mods)

    myf_mods = _subprocess_loaded_modules(
        "import cozone.core.music_ytdlp_fallback as m; assert 'yt_dlp' not in sys.modules; assert type(m.yt_dlp).__name__ == '_LazyYtDlpProxy'"
    )
    assert "yt_dlp" not in myf_mods, "music_ytdlp_fallback eagerly imported yt_dlp"
    assert not any(m.startswith("yt_dlp.") for m in myf_mods)


def test_g01_music_ytdlp_fallback_monkeypatch_and_lazy_import(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_queries: list[str] = []

    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, query, download=False):
            seen_queries.append(query)
            return {"entries": [{"title": "Demo Track", "url": "https://cdn.example.com/a.m4a"}]}

    monkeypatch.setattr(myf_mod, "yt_dlp", SimpleNamespace(YoutubeDL=_FakeYDL))
    entries, had_err = myf_mod._extract_ytdlp_entries("ytsearch1:demo")
    assert had_err is False
    assert seen_queries == ["ytsearch1:demo"]
    assert len(entries) == 1 and entries[0]["title"] == "Demo Track"


def test_g01_aes_pure_128_192_256_byte_parity_with_yt_dlp_aes() -> None:
    from yt_dlp.aes import (
        aes_cbc_decrypt_bytes as ref_decrypt,
        aes_cbc_encrypt_bytes as ref_encrypt,
    )

    iv = bytes(range(0x10, 0x20))
    keys = [
        bytes(range(16)),                      # AES-128
        p5_mod.KEY_DEFAULT,                    # AES-192 (24 bytes, real P5 key)
        bytes(range(0x20, 0x38)),              # AES-192 (24 bytes)
        bytes(range(0x40, 0x60)),              # AES-256 (32 bytes, tests extra SubWord)
    ]
    payloads = [
        b"",
        b"\x00" * 16,
        bytes(range(16)),
        bytes((i * 37 + 13) & 0xFF for i in range(64)),
        b"COZONE-v1.7.0-AES-CBC-PARITY-CHECK-0123456789ABCDEF!"[:48],
    ]

    for key in keys:
        for data in payloads:
            got_ct = aes_pure.aes_cbc_encrypt_bytes(data, key, iv)
            ref_ct = ref_encrypt(data, key, iv)
            assert got_ct == ref_ct, f"Encrypt mismatch for key_len={len(key)}, data_len={len(data)}"
            got_pt = aes_pure.aes_cbc_decrypt_bytes(got_ct, key, iv)
            ref_pt = ref_decrypt(ref_ct, key, iv)
            assert got_pt == data == ref_pt, f"Decrypt mismatch for key_len={len(key)}, data_len={len(data)}"

    # Existing AES-128 PKCS#7 ECB/CBC helpers remain 100% intact
    k16 = bytes(range(16))
    sample = b"hello cozone cloud drive payload!"
    for test_iv in (b"", iv):
        ct = aes_pure.aes128_encrypt(sample, k16, iv=test_iv)
        assert aes_pure.aes128_decrypt(ct, k16, iv=test_iv) == sample

    # VHub P5 roundtrip with default 24-byte AES-192-CBC key
    encoded = p5_mod.p5_encrypt_payload('{"ok": true, "msg": "测试"}')
    assert p5_mod.p5_decrypt_payload(encoded) == '{"ok": true, "msg": "测试"}'


# ======================================================================
# 2. ControlCenterPage Lazy Tabs, Performance & Async Health Workers
# ======================================================================


def test_g01_control_center_lazy_tabs_latency_async_health_and_ttl(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, app_root, _cache_root, _out_root = _make_isolated_host(tmp_path, monkeypatch)
    studio_theme.apply("obsidian", app=qapp, accent="cobalt", reduced_motion=True, motion_feel="reduced")

    # Warm Qt font/style machinery once with a disposable page so timing measures ControlCenterPage itself
    warm = ControlCenterPage(host)
    warm.shutdown()
    warm.close()
    warm.deleteLater()
    _flush(qapp, 3)

    main_tid = threading.main_thread().ident
    probe_tids: dict[str, list[int]] = {"cache": [], "sub": [], "pool": []}

    orig_cache_scan = pcc_mod.scan_disposable_cache_footprint
    orig_sub_health = D.collect_subsystem_health

    def _spy_cache_scan(*args, **kwargs):
        probe_tids["cache"].append(threading.get_ident())
        return orig_cache_scan(*args, **kwargs)

    def _spy_sub_health(*args, **kwargs):
        probe_tids["sub"].append(threading.get_ident())
        return orig_sub_health(*args, **kwargs)

    monkeypatch.setattr(pcc_mod, "scan_disposable_cache_footprint", _spy_cache_scan)
    monkeypatch.setattr(D, "collect_subsystem_health", _spy_sub_health)

    # Cold ControlCenterPage construction: ONLY Tab 0 ("general") built, zero heavy probes
    t0 = time.perf_counter()
    cc = ControlCenterPage(host)
    cold_ms = (time.perf_counter() - t0) * 1000.0
    try:
        assert cc._built_tabs == {"general"}
        assert set(cc._section_pages.keys()) == {"general"}
        assert probe_tids["cache"] == [] and probe_tids["sub"] == []
        assert cold_ms < 45.0, f"Cold ControlCenterPage init took {cold_ms:.1f}ms (budget <45ms)"

        # Calling refresh_health_and_updates(force=False) while on Tab 0 does NOT build health tab
        assert cc.refresh_health_and_updates(force=False) is False
        assert "health" not in cc._built_tabs
        assert probe_tids["cache"] == [] and probe_tids["sub"] == []

        # Lazy build via __getattr__ for Tab 1 ("network") does not build Tab 2/3
        assert cc.proxy_edit is not None
        assert cc._built_tabs == {"general", "network"}
        assert "engines" not in cc._built_tabs and "health" not in cc._built_tabs
        assert cc._dirty is False

        # Lazy build via set_section(2) -> "engines"
        cc.set_section(2)
        assert cc._built_tabs == {"general", "network", "engines"}
        assert "health" not in cc._built_tabs

        # Spy collect_source_pool_health on this instance to prove off-thread execution
        orig_pool = cc.collect_source_pool_health

        def _spy_pool():
            probe_tids["pool"].append(threading.get_ident())
            return orig_pool()

        monkeypatch.setattr(cc, "collect_source_pool_health", _spy_pool)

        # Switching to "health" builds UI without sync main-thread probes, dispatches async FnWorker
        cc.select_tab("health")
        assert "health" in cc._built_tabs
        _wait_until(qapp, lambda: cc._health_worker is None and len(probe_tids["pool"]) >= 1, timeout_ms=30000)
        assert all(tid != main_tid for tid in probe_tids["cache"]), "cache scan ran on main thread"
        assert all(tid != main_tid for tid in probe_tids["sub"]), "subsystem health ran on main thread"
        assert all(tid != main_tid for tid in probe_tids["pool"]), "source pool health ran on main thread"

        # 15s TTL suppresses duplicate refresh_health_and_updates(force=False)
        before_cnt = len(probe_tids["sub"])
        assert cc.refresh_health_and_updates(force=False) is False
        assert len(probe_tids["sub"]) == before_cnt

        # force=True bypasses 15s TTL
        assert cc.refresh_health_and_updates(force=True) is True
        _wait_until(qapp, lambda: cc._health_worker is None and len(probe_tids["sub"]) > before_cnt, timeout_ms=15000)

        # Hot tab switch < 12ms
        cc.select_tab("general")
        t_hot = time.perf_counter()
        cc.select_tab("network")
        cc.select_tab("general")
        hot_ms = (time.perf_counter() - t_hot) * 1000.0 / 2.0
        assert hot_ms < 12.0, f"Hot ControlCenterPage tab switch took {hot_ms:.2f}ms (budget <12ms)"

        # Shutdown cancels and releases all managed workers cleanly
        cc.shutdown()
        assert len(cc._workers) == 0
        assert cc._health_worker is None
    finally:
        cc.shutdown()
        cc.close()
        cc.deleteLater()
        host.shutdown()
        _flush(qapp)


def test_g01_control_center_async_ping_cleanup_and_dup_recycle_workers(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, _app_root, _cache_root, _out_root = _make_isolated_host(tmp_path, monkeypatch)
    toasts: list[str] = []
    host.toast_requested.connect(toasts.append)

    srv = bb_mod.BrowserBridgeServer(port=0, base_dir=tmp_path)
    port = srv.start()
    cc = ControlCenterPage(host)
    try:
        cc.set_bridge_info(port, srv.token)
        cc._ping_browser_bridge()
        _wait_until(qapp, lambda: any("本地桥接正常" in t for t in toasts), timeout_ms=4000)
        assert cc.ping_ext_btn.isEnabled() is True

        # apply_cleanup offloads to FnWorker
        cleanup_tids: list[int] = []
        main_tid = threading.main_thread().ident
        fake_plan = SimpleNamespace(categories=[SimpleNamespace(key="logs", bytes=4096)], total_bytes=4096)
        monkeypatch.setattr(
            pcc_mod.C,
            "apply",
            lambda plan, keys: (cleanup_tids.append(threading.get_ident()) or SimpleNamespace(freed_bytes=4096)),
        )
        cc.select_tab("health")
        _wait_until(qapp, lambda: cc._health_worker is None, timeout_ms=15000)
        cc._cleanup_plan = fake_plan
        cc.apply_cleanup()
        _wait_until(qapp, lambda: len(cleanup_tids) == 1 and "清理完成" in cc.clean_summary_lbl.text(), timeout_ms=4000)
        assert cleanup_tids[0] != main_tid

        # _recycle_duplicate_files offloads to FnWorker
        dup_tids: list[int] = []
        from cozone.core import dedup_scanner

        monkeypatch.setattr(
            dedup_scanner,
            "recycle_redundant_duplicates",
            lambda groups: (dup_tids.append(threading.get_ident()) or (2, 2048)),
        )
        cc._dup_groups = (SimpleNamespace(redundant_files=["a", "b"], reclaimable_bytes=2048),)
        cc._recycle_duplicate_files()
        _wait_until(qapp, lambda: len(dup_tids) == 1 and "已移入回收站 2" in cc.dup_summary_lbl.text(), timeout_ms=4000)
        assert dup_tids[0] != main_tid
    finally:
        cc.shutdown()
        cc.close()
        cc.deleteLater()
        srv.stop()
        host.shutdown()
        _flush(qapp)


# ======================================================================
# 3. StudioWindow & OmniBar Bug Fixes
# ======================================================================


def test_g01_studio_window_music_history_records_clipboard_guards_and_cinema_focus(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setattr(_settings_mod, "app_dir", lambda: tmp_path / "app")
    monkeypatch.setattr(window_mod.StudioWindow, "_setup_tray", lambda _self: None)
    monkeypatch.setattr(window_mod.StudioWindow, "_setup_net_recovery", lambda _self: None)

    s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, motion_mode="reduced")
    s.check_updates = False
    win = window_mod.StudioWindow(s, start_in_tray=False, resume_restored=False)
    try:
        # 3A. MusicDownloadHistoryStore.records() renders recent_title & quality_label on OmniBar & MiniPill
        omni_calls: list[dict] = []
        pill_calls: list[dict] = []
        orig_mini_pill = win._mini_pill
        orig_page_music = win.page_music
        monkeypatch.setattr(win.omnibar, "set_music_download_queue", lambda **kw: omni_calls.append(kw))
        win._mini_pill = SimpleNamespace(set_music_download_hint=lambda **kw: pill_calls.append(kw))
        try:
            win.page_music = SimpleNamespace(
                _history_store=SimpleNamespace(
                    records=lambda: [{"title": "夜曲", "quality_label": "Hi-Res FLAC"}]
                )
            )
            summary = SimpleNamespace(active=1, queued=2, done=3, skipped=0, failed=0, total_speed_bps=512_000.0)
            win._on_music_download_summary_updated(summary)
            assert omni_calls[-1]["recent_title"] == "夜曲"
            assert omni_calls[-1]["quality_label"] == "Hi-Res FLAC"
            assert pill_calls[-1]["recent_title"] == "夜曲"
            assert pill_calls[-1]["quality_label"] == "Hi-Res FLAC"

            # Fallback to legacy .entries() still works
            win.page_music = SimpleNamespace(
                _history_store=SimpleNamespace(
                    entries=lambda: [SimpleNamespace(title="稻香", quality="320K")]
                )
            )
            win._on_music_download_summary_updated(summary)
            assert omni_calls[-1]["recent_title"] == "稻香"
            assert omni_calls[-1]["quality_label"] == "320K"
        finally:
            win._mini_pill = orig_mini_pill
            win.page_music = orig_page_music

        # 3C. offer_clipboard_text: hasText() check & >64KB skip before regex scanning
        analyse_calls: list[str] = []
        orig_analyse = win.host.analyse_text
        monkeypatch.setattr(win.host, "analyse_text", lambda raw: (analyse_calls.append(raw) or orig_analyse(raw)))

        fake_image_mime = SimpleNamespace(hasText=lambda: False, text=lambda: (_ for _ in ()).throw(AssertionError("must not read text")))
        assert win.offer_clipboard_text(fake_image_mime, async_probe=False) is False
        assert analyse_calls == []

        huge_text = "https://pan.quark.cn/s/abc123 " + ("x" * 65_600)
        assert win.offer_clipboard_text(huge_text, async_probe=False) is False
        assert analyse_calls == []

        # Shutdown guard in offer_clipboard_text._done prevents touching dead widget
        gate = threading.Event()

        def _slow_probe(_raw, **_kw):
            gate.wait(timeout=2.0)
            return SimpleNamespace(platform="quark", title="Test", size_text="10MB", tier_reason="", dead_alert=False, access_code="", resolved_url="")

        assert win.offer_clipboard_text("https://pan.quark.cn/s/demo1234", async_probe=True, probe_fn=_slow_probe) is True
        win._shut = True
        gate.set()
        _flush(qapp, 10)
        win._shut = False

        # 3C-2. claim_media_focus("cinema") delegates to _pause_on_media_focus_preempted when present, else pause_if_playing
        preempt_hits: list[str] = []
        fake_cinema = QWidget()
        fake_cinema._pause_on_media_focus_preempted = lambda: preempt_hits.append("preempted")
        fake_cinema.pause_if_playing = lambda: preempt_hits.append("fallback")
        orig_cinema = win.page_cinema
        try:
            win.page_cinema = fake_cinema
            claim_media_focus("cinema", win._pause_cinema_on_media_focus_preempted)
            claim_media_focus("other_owner", lambda: None)
            assert preempt_hits == ["preempted"]

            delattr(fake_cinema, "_pause_on_media_focus_preempted")
            claim_media_focus("cinema", win._pause_cinema_on_media_focus_preempted)
            claim_media_focus("other_owner2", lambda: None)
            assert preempt_hits == ["preempted", "fallback"]
        finally:
            release_media_focus("other_owner2")
            win.page_cinema = orig_cinema
            fake_cinema.deleteLater()

        # 2-bonus: StudioWindow.switch_page("control") on cold creation does NOT run duplicate sync health refresh
        win.switch_page("control")
        _flush(qapp, 3)
        assert win.page_control._built_tabs == {"general"}
    finally:
        win.quit_app(force=True)
        win.deleteLater()
        _flush(qapp)


def test_g01_intent_popover_dismiss_cancels_disconnects_and_releases_once(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui import qthreads

    host_win = QWidget()
    host_win.resize(900, 600)
    host_obj = SimpleNamespace(
        s=Settings(out_dir=str(tmp_path / "dl")),
        sched=SimpleNamespace(paused=False, tasks={}, total_speed=lambda: 0.0),
        analyse_text=lambda _raw: {"count": 0, "platforms": [], "candidates": []},
        unread_notice_count=lambda: 0,
    )
    bar = OmniBar(host_obj, host_win)
    pop = bar.attach_popover(host_win)

    events: list[str] = []

    class _FakeWorker:
        def __init__(self) -> None:
            self.done = object()

        def cancel(self) -> None:
            events.append("cancel")

    fake_pw = _FakeWorker()
    monkeypatch.setattr(qthreads, "disconnect_all", lambda sig: events.append("disconnect"))
    monkeypatch.setattr(qthreads, "release", lambda w: events.append("release"))

    try:
        pop._probe_worker = fake_pw
        pop.dismiss()
        assert pop._probe_worker is None
        assert events == ["cancel", "disconnect", "release"]
    finally:
        pop.close()
        bar.close()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp)


# ======================================================================
# 4. BrowserBridgeServer Exit Hang, Extension DOM API & SSRF Hardening
# ======================================================================


def test_g01_browser_bridge_idle_socket_instant_shutdown_ssrf_ctrl_strip_and_ext_dom(tmp_path: Path) -> None:
    assert bb_mod._BridgeHTTPServer.daemon_threads is True
    assert bb_mod._BridgeHTTPServer.block_on_close is False

    received: list[dict] = []
    srv = bb_mod.BrowserBridgeServer(
        on_takeover=lambda p: received.append(p),
        port=0,
        base_dir=tmp_path,
    )
    port = srv.start()
    idle_sock = None
    try:
        assert srv._server is not None
        assert getattr(srv._server.RequestHandlerClass, "timeout", None) == 5.0

        sess = requests.Session()
        sess.trust_env = False
        hdr = {"Authorization": f"Bearer {srv.token}"}

        # SSRF targets MUST be rejected with 400 and never reach on_takeover
        ssrf_urls = (
            "http://127.0.0.1:8080/secret",
            "http://localhost/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/internal.zip",
            "http://192.168.1.10/router.bin",
            "http://[::1]/loopback",
            "http://0x7f000001/hex-loopback",
            "http://nas.local/file.iso",
        )
        for bad_url in ssrf_urls:
            resp = sess.post(
                f"http://127.0.0.1:{port}/api/v1/takeover",
                headers=hdr,
                json={"url": bad_url},
                timeout=3,
            )
            assert resp.status_code == 400, f"SSRF URL not rejected: {bad_url}"
        assert received == []

        # Control characters [\x00-\x1f\x7f] stripped from referer, cookie, user_agent, page_title
        resp_ok = sess.post(
            f"http://127.0.0.1:{port}/api/v1/takeover",
            headers=hdr,
            json={
                "url": "https://cdn.example.com/archive.zip?a=1&copy=2&reg=us&times=3",
                "filename": "archive.zip",
                "referer": "https://example.com/\r\nX-Injected: 1",
                "cookie": "sid=abc\x00\r\nSet-Cookie: evil=1",
                "user_agent": "Mozilla/5.0\x1b[31m\x7f",
                "page_title": "Test\x00\nTitle\x7f",
            },
            timeout=3,
        )
        assert resp_ok.status_code == 200
        assert len(received) == 1
        got = received[0]
        assert got["url"] == "https://cdn.example.com/archive.zip?a=1&copy=2&reg=us&times=3"
        for field in ("referer", "cookie", "user_agent", "page_title"):
            assert not re.search(r"[\x00-\x1f\x7f]", got[field]), f"Control char remained in {field}: {got[field]!r}"
        assert got["referer"] == "https://example.com/X-Injected: 1"
        assert got["cookie"] == "sid=abcSet-Cookie: evil=1"
        assert got["user_agent"] == "Mozilla/5.0[31m"
        assert got["page_title"] == "TestTitle"

        # Companion extension popup.js uses safe DOM APIs (0 innerHTML -> preserves &copy/&reg/&times & blocks XSS)
        ext_dir = bb_mod.export_companion_extension(tmp_path / "ext", port=port, token=srv.token)
        popup_js = (ext_dir / "popup.js").read_text(encoding="utf-8")
        assert "innerHTML" not in popup_js
        assert "document.createElement('input')" in popup_js
        assert "cb.value = line" in popup_js
        assert "span.textContent" in popup_js

        # Open an idle preconnect TCP socket (sends 0 bytes) and verify srv.stop() returns immediately (<0.5s)
        idle_sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        t_stop = time.perf_counter()
        srv.stop()
        stop_elapsed = time.perf_counter() - t_stop
        assert stop_elapsed < 0.5, f"BrowserBridgeServer.stop() hung with idle socket: {stop_elapsed:.2f}s"
    finally:
        if idle_sock is not None:
            try:
                idle_sock.close()
            except OSError:
                pass
        srv.stop()


# ======================================================================
# 5. Static Hygiene (UTF-8 LF, 0 #RRGGBB in studio, tooltips <= 20, privacy_gate)
# ======================================================================


def test_g01_static_hygiene_utf8_lf_hex_tooltips_and_privacy_gate() -> None:
    needles = privacy_gate.words()
    for path in G01_OWNED_FILES:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {path.name}"
        assert b"\r\n" not in raw and b"\r" not in raw, f"CR/CRLF in {path.name}"
        assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), f"Privacy hit in {path.name}"

    for path in G01_STUDIO_FILES:
        src = path.read_text(encoding="utf-8")
        assert re.findall(r"#[0-9a-fA-F]{3,8}\b", src) == [], f"Hardcoded #hex in {path.name}"
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "setToolTip"
                and node.args
            ):
                arg = node.args[-1]
                cands: list[str] = []
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    cands.append(arg.value)
                elif isinstance(arg, ast.IfExp):
                    for branch in (arg.body, arg.orelse):
                        if isinstance(branch, ast.Constant) and isinstance(branch.value, str):
                            cands.append(branch.value)
                for tip in cands:
                    assert len(re.sub(r"\s+", "", tip)) <= 20, f"Tooltip > 20 chars in {path.name}:L{node.lineno}: {tip!r}"
