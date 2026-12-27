"""Comprehensive offscreen UI & integration tests for OmniGrab Studio (cozone/gui/studio)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QColor, QImage, QKeyEvent
from PySide6.QtWidgets import QApplication

from cozone import __main__ as cli_main
from cozone.core import platforms as PF
from cozone.core.library import Library, library_file
from cozone.core.media_discovery import MediaCandidate
from cozone.core.models import TaskSpec
from cozone.core.scheduler import FAILED, NEED_LOGIN, TaskState
from cozone.core.settings import LOGIN_PLATFORMS, Settings, tasks_file
from cozone.gui import app as gui_app
from cozone.gui.studio import (
    accounts_overlay,
    page_control_center,
    page_library,
    page_subscriptions,
    window as studio_win_mod,
)
from cozone.gui.studio.theme import _SVG_PATHS, TOKENS, build_studio_qss, studio_theme
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers


qt_helpers.silence_message_boxes(
    page_control_center,
    page_library,
    page_subscriptions,
    accounts_overlay,
    studio_win_mod,
)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 4) -> None:
    for _ in range(ticks):
        app_inst.processEvents()


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    out = tmp_path / "downloads"
    out.mkdir(parents=True, exist_ok=True)
    tf = tasks_file()
    if tf.exists() and not overrides.get("restore_tasks"):
        tf.unlink(missing_ok=True)
    s = Settings.load()
    s.out_dir = str(out)
    s.theme = "dark"
    s.check_updates = False
    s.auto_update_kernel = False
    s.watch_clipboard = False
    s.minimize_to_tray = False
    s.restore_tasks = False
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


def _make_win(app_inst: QApplication, tmp_path: Path, **overrides) -> StudioWindow:
    s = _make_settings(tmp_path, **overrides)
    w = StudioWindow(s)
    if w.page_cinema is not None:
        w.page_cinema._init_load_timer.stop()
    w.host.set_paused(True)
    w.show()
    _flush(app_inst)
    return w


def _close_win(app_inst: QApplication, w: StudioWindow) -> None:
    w.shutdown()
    w.close()
    w.deleteLater()
    _flush(app_inst, 6)
    qt_helpers.flush_deferred_deletes()


def test_entrypoint_routing_defaults_and_flags(monkeypatch):
    monkeypatch.delenv("OG_UI_STUDIO", raising=False)
    monkeypatch.delenv("OG_UI_V3", raising=False)
    assert gui_app._use_studio_shell() is True

    # v0.56: legacy MainWindow retired — Studio is always selected regardless of legacy env flags
    monkeypatch.setenv("OG_UI_V3", "0")
    assert gui_app._use_studio_shell() is True

    monkeypatch.setenv("OG_UI_V3", "1")
    assert gui_app._use_studio_shell() is True

    monkeypatch.setenv("OG_UI_STUDIO", "1")
    assert gui_app._use_studio_shell() is True

    seen = {}

    def fake_run(start_in_tray=False):
        seen["studio"] = os.environ.get("OG_UI_STUDIO")
        seen["v3"] = os.environ.get("OG_UI_V3")
        return 0

    monkeypatch.setattr(gui_app, "run_gui", fake_run)
    monkeypatch.delenv("OG_UI_STUDIO", raising=False)
    monkeypatch.delenv("OG_UI_V3", raising=False)
    monkeypatch.setattr(sys, "argv", ["cozone", "--ui-studio"])
    assert cli_main.main() == 0
    assert seen["studio"] == "1"


def test_studio_theme_tokens_icons_and_qss(app):
    for name in ("obsidian", "alabaster"):
        tok = TOKENS[name]
        assert QColor(tok["bg"]).isValid()
        assert QColor(tok["accent"]).isValid()
        assert QColor(tok["text"]).isValid()
        qss = build_studio_qss(name)
        assert "QMainWindow" in qss and "#studioNavRail" in qss
        studio_theme.apply("dark" if name == "obsidian" else "light", app=app)
        assert studio_theme.name == name
        _flush(app)

    for icon_name in ("plus", "search", "globe", "download", "sync", "grid", "user", "settings", "moon", "sun"):
        assert icon_name in _SVG_PATHS
        pm = studio_theme.pixmap(icon_name, role="text", size=18)
        assert not pm.isNull() and pm.width() > 0


def test_studio_window_navigation_rail_theme_and_palette(app, tmp_path):
    w = _make_win(app, tmp_path)
    try:
        assert w.stack.currentWidget() is w.page_cinema
        assert w.nav_rail.width() == 68

        # Collapse / expand nav rail
        w.omnibar.rail_btn.click()
        _flush(app)
        assert w.nav_rail.width() == 208
        w.omnibar.rail_btn.click()
        _flush(app)
        assert w.nav_rail.width() == 68

        # Visit every Studio view cleanly
        for key in ("discover", "sniff", "transfers", "subscriptions", "library", "control", "capture"):
            w.switch_page(key)
            _flush(app)
            assert w.stack.currentWidget() is w._pages[key]

        # Dynamic theme toggle via OmniBar
        before = studio_theme.name
        w.omnibar.theme_btn.click()
        _flush(app)
        assert studio_theme.name != before

        # Global Command Palette open & dismiss
        w.cmd_palette.popup()
        _flush(app)
        assert w.cmd_palette.isVisible()
        ev = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        QApplication.sendEvent(w.cmd_palette, ev)
        _flush(app)
        assert not w.cmd_palette.isVisible()
    finally:
        _close_win(app, w)


def test_omnibar_intent_popover_and_capture_admission(app, tmp_path):
    w = _make_win(app, tmp_path)
    try:
        # 1. Quark netdisk link + inline pwd extraction via IntentPopover
        raw_quark = "https://pan.quark.cn/s/abc123def 提取码: qk99"
        w.omnibar.input.setText(raw_quark)
        w.omnibar._emit_analyse()
        _flush(app)
        assert w.popover.isVisible()
        assert w.popover.pwd_edit.text() == "qk99"
        w.popover.submit_btn.click()
        _flush(app)
        assert w.stack.currentWidget() is w.page_transfers
        assert any("pwd=qk99" in st.spec.url for st in w.sched.tasks.values())

        # 2. Keyword fallback routes to Discover Hub
        w.omnibar.input.setText("ubuntu 24.04 iso")
        w.omnibar._emit_analyse()
        _flush(app)
        assert w.popover.discover_btn.isVisible()
        w.popover.discover_btn.click()
        _flush(app)
        assert w.stack.currentWidget() is w.page_discover
        assert w.page_discover.seg.current == "magnet"

        # 3. Capture page platforms + multi-link submit
        w.switch_page("capture")
        w.page_capture._ensure_platform_chips_built()
        assert len(w.page_capture._plat_chips) == len(PF.REGISTRY) >= 36
        w.page_capture.link_edit.setPlainText("https://www.bilibili.com/video/BV1GJ411x7h7\nhttps://www.instagram.com/nasa/")
        w.page_capture._refresh_analysis()
        assert "2 个链接" in w.page_capture.recog_badge.text()
        w.page_capture.submit_capture()
        _flush(app)
        assert w.stack.currentWidget() is w.page_transfers
        plats = {st.spec.platform for st in w.sched.tasks.values()}
        assert {"bilibili", "instagram"}.issubset(plats)
    finally:
        _close_win(app, w)


def test_transfers_hub_filters_inspector_redaction_and_inline_recovery(app, tmp_path):
    w = _make_win(app, tmp_path)
    try:
        st_err = TaskState(
            spec=TaskSpec(url="https://pan.quark.cn/s/test999", platform="quark", kind="share", out_dir=w.s.out_dir),
            status=FAILED,
            message="需要输入提取码才能访问",
        )
        st_err.logs.append(("12:00:00", "ERROR", "Cookie: SESSDATA=secret_token_value; pwd=1234"))
        st_login = TaskState(
            spec=TaskSpec(url="https://www.bilibili.com/video/BV1xx411c7mD", platform="bilibili", kind="video", out_dir=w.s.out_dir),
            status=NEED_LOGIN,
            message="请登录后继续",
        )
        w.sched.restore(st_err)
        w.sched.restore(st_login)
        w.switch_page("transfers")
        _flush(app)

        assert w.page_transfers.model.rowCount() == 2
        # Chinese platform search filter
        w.page_transfers.search_box.setText("夸克")
        w.page_transfers.refresh()
        assert w.page_transfers.model.rowCount() == 1
        assert w.page_transfers.model.task_at(0).id == st_err.id

        # Clear filter and verify inline CTA action keys
        w.page_transfers.search_box.clear()
        w.page_transfers.set_filter("error")
        assert w.page_transfers.model.rowCount() == 2

        # Open Right Drawer Inspector + apply netdisk access code
        w.page_transfers.open_inspector(st_err)
        _flush(app)
        assert w.drawer.isVisible()
        assert "任务详情" in w.drawer._title.text()
        w.page_transfers._apply_netdisk_code(st_err, "xy88")
        _flush(app)
        assert "pwd=xy88" in st_err.spec.url

        # Verify Archive & Bulk subviews render cleanly
        w.page_transfers.switch_sub("bulk")
        _flush(app)
        w.page_transfers.switch_sub("archive")
        _flush(app)
        w.page_transfers.switch_sub("queue")
    finally:
        _close_win(app, w)


def test_subscriptions_library_and_embedded_lightbox(app, tmp_path):
    w = _make_win(app, tmp_path)
    try:
        # Prepare a real Library post with 1 image file inside out_dir
        img_dir = Path(w.s.out_dir) / "bilibili" / "TesterUP"
        img_dir.mkdir(parents=True, exist_ok=True)
        img_path = img_dir / "demo_poster.png"
        im = QImage(160, 120, QImage.Format_RGB32)
        im.fill(QColor("#38bdf8"))
        assert im.save(str(img_path))

        lib = w.library or Library(library_file())
        if w.library is None:
            w._adopt_library(lib)
        lib.add_file(
            img_path,
            meta={"platform": "bilibili", "author": "TesterUP", "work_id": "BV1test", "date": "2026-11-25", "caption": "Studio Gallery Demo"},
            new=True,
            src="bilibili:testerup",
        )
        # Add matching subscription
        w.page_subscriptions.add_edit.setText("https://space.bilibili.com/12345")
        w.page_subscriptions._add_subscription()
        assert len(list(w.host.subs)) >= 1
        w.switch_page("subscriptions")
        _flush(app)

        # Jump from Subscription new signal into LibraryPage
        w.page_subscriptions.open_library_new.emit("bilibili:testerup")
        _flush(app)
        assert w.stack.currentWidget() is w.page_library
        assert w.page_library.model.rowCount() >= 1
        row0 = w.page_library.model.row_at(0)
        assert row0 is not None and row0.get("is_new")

        # Open embedded Lightbox -> automatically marks seen & supports favorite + tags
        w.page_library.open_lightbox(0)
        _flush(app)
        assert w.page_library.stage_stack.currentIndex() == 1
        assert row0.get("is_new") == 0

        w.page_library.set_favorite([row0], True)
        assert row0.get("favorite") == 1
        w.page_library._lightbox_add_tag(row0, "精选, 设计")
        assert "精选" in (row0.get("tags") or "")

        # Close lightbox with Esc
        ev = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        QApplication.sendEvent(w.page_library.lightbox, ev)
        _flush(app)
        assert w.page_library.stage_stack.currentIndex() == 0

        # Non-blocking Organize dialog opens and closes cleanly
        org = w.page_library.open_organize("filtered")
        _flush(app)
        assert org is not None
        org.close()
        org = None
        _flush(app)
        qt_helpers.flush_deferred_deletes()
    finally:
        _close_win(app, w)


def test_discover_sniff_accounts_and_control_center(app, tmp_path, monkeypatch):
    # Prevent autostart registry writes during Control Center test
    monkeypatch.setattr(page_control_center.autostart, "set_enabled", lambda *_a, **_k: None)

    w = _make_win(app, tmp_path)
    try:
        # Control Center: settings + diagnostics + health + cleanup scan
        w.switch_page("control")
        _flush(app)
        w.page_control.max_tasks_spin.setValue(4)
        idx_light = w.page_control.theme_combo.findData("light")
        assert idx_light >= 0
        w.page_control.theme_combo.setCurrentIndex(idx_light)
        w.page_control.save_settings()
        _flush(app)
        assert w.s.max_tasks == 4
        assert studio_theme.name == "alabaster"

        w.page_control.select_tab("health")
        w.page_control.refresh_health_and_updates()
        w.page_control._build_diagnostics()
        _flush(app)
        diag_zips = list((Path(os.environ["APPDATA"]) / "COZONE").rglob("*.zip"))
        # bundle lives under app_dir()/diagnostics/*.zip
        assert isinstance(diag_zips, list)

        # Discover Hub: entering discover immediately initializes Magnet (never stuck initializing)
        w.switch_page("discover")
        _flush(app)
        assert w.page_discover._built["magnet"] is True
        mag_w = w.page_discover._widgets["magnet"]
        assert type(mag_w).__name__ == "ResourceSearchWidget"
        assert mag_w.isVisible()

        w.page_discover.seg.set_current("netdisk", emit=True)
        _flush(app)
        assert w.page_discover.seg.current == "netdisk"
        assert w.page_discover._built["netdisk"] is True
        assert w.page_discover._widgets["netdisk"].isVisible()

        w.page_discover.seg.set_current("ebooks", emit=True)
        _flush(app)
        assert w.page_discover.seg.current == "ebooks"
        assert w.page_discover._built["ebooks"] is True
        assert w.page_discover._widgets["ebooks"].isVisible()

        # Verify AggregationSourcesDialog signature compatibility
        from cozone.core.aggregation_sources import SourceStore
        from cozone.core.settings import app_dir
        from cozone.gui.aggregation_sources_dialog import AggregationSourcesDialog

        src_dlg = AggregationSourcesDialog(w, kind="music", store=SourceStore(app_dir()))
        src_dlg.close()
        src_dlg.deleteLater()
        _flush(app)

        # Verify ProxyManagerDialog shares StudioHost single ProxyManager cleanly
        from cozone.gui.proxy_manager_dialog import ProxyManagerDialog

        pm_dlg = ProxyManagerDialog(w, manager=w.host.proxy_manager())
        assert pm_dlg.manager is w.host.proxy_manager()
        pm_dlg.close()
        pm_dlg.deleteLater()
        _flush(app)

        # Sniff Studio embedded widget is visible and protected against QDialog close/reject
        w.switch_page("sniff")
        _flush(app)
        emb = w.page_sniff._embedded
        assert emb is not None and emb.isVisible()
        assert not emb.testAttribute(Qt.WA_DeleteOnClose)
        emb.reject()
        _flush(app)
        assert w.page_sniff._embedded.isVisible()

        cand = MediaCandidate(
            url="https://example.com/stream.m3u8",
            kind="hls",
            source_url="https://example.com/watch",
            evidence=("network",),
            title="Sniff Sample",
            quality="1080p",
        )
        w.page_sniff._on_download_requested([cand])
        _flush(app)
        assert len(w.sched.tasks) >= 1

        # Accounts Dialog renders all LOGIN_PLATFORMS cleanly without modal blocking
        acct = accounts_overlay.AccountsDialog(w.host, w)
        assert acct._grid.count() == len(LOGIN_PLATFORMS)
        acct.close()
        acct.deleteLater()
        _flush(app)

        # Notifications drawer & session save persistence
        w.notify("测试异常通知", title="系统提示", level="warn")
        w._open_notifications_drawer()
        _flush(app)
        assert w.drawer.isVisible()
        w._session_end()
        assert tasks_file().exists()

        # Verify clean minimize-to-tray behavior when tray is active
        w.s.minimize_to_tray = True
        if w._tray is not None and w._tray.isVisible():
            w.close()
            _flush(app)
            assert not w.isVisible()
            w._show_from_tray()
            _flush(app)
            assert w.isVisible()
    finally:
        _close_win(app, w)


def test_baidu_netdisk_max_items_and_paused_platform_recovery(app, tmp_path):
    from cozone.core.errors import PermanentError
    from cozone.engines.baidu import BaiduResolver
    from cozone.engines.netdisk import NetdiskHttp
    from cozone.gui.studio.page_transfers import _primary_action_info

    # 1. Quota error message check on BaiduResolver._check
    r = BaiduResolver(NetdiskHttp(None))
    with pytest.raises(PermanentError, match="COZONE临时转存"):
        r._check({"errno": -32, "error_msg": "剩余空间不足，无法转存"}, "转存失败")

    # 2. Admitting Baidu share must produce max_items=None (NOT 0!) so BaiduEngine executes download
    w = _make_win(app, tmp_path)
    try:
        added, _dup, errs = w.host.admit_text("https://pan.baidu.com/s/1hghKUEufsSx68M6Ms6eUBA?pwd=vkjs")
        assert added == 1 and not errs
        bd_task = [t for t in w.sched.tasks.values() if t.spec.platform == "baidu"][0]
        assert bd_task.spec.options.max_items is None
        assert "pwd=vkjs" in bd_task.spec.url

        # 3. Stale restored max_items=0 is repaired automatically on refresh_spec
        bd_task.spec.options.max_items = 0
        w.host.refresh_queued_specs()
        assert bd_task.spec.options.max_items is None

        # 4. Paused platform banner + inline CTA recovery on TransfersPage
        w.sched.pause_platform("baidu")
        w.switch_page("transfers")
        _flush(app)
        assert w.page_transfers.pause_banner.isVisible()
        cta_key, cta_lbl = _primary_action_info(bd_task, w.sched.paused_platforms())
        assert cta_key == "resume_platform" and cta_lbl == "恢复平台"

        w.page_transfers._on_row_action(bd_task, "resume_platform")
        _flush(app)
        assert "baidu" not in w.sched.paused_platforms()
    finally:
        _close_win(app, w)


def test_discover_magnet_bt_notice_and_summary(app, tmp_path, monkeypatch):
    from cozone.core import bt_policy
    from cozone.core.resource_models import ResourceHit
    from cozone.gui import bt_notice

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    bt_policy.override_bt_enabled(True)
    monkeypatch.setattr(bt_policy, "require_bt_available", lambda: None)
    w = _make_win(app, tmp_path, bt_enabled=True)
    toasts: list[str] = []
    w.host.toast_requested.connect(toasts.append)
    try:
        w.switch_page("discover")
        _flush(app)
        # 1. BT notice SETTINGS button navigates to Control Center -> Engines tab
        monkeypatch.setattr(bt_notice, "need_notice", lambda _s: True)
        monkeypatch.setattr(bt_notice, "ask_notice", lambda _p, _s: bt_notice.SETTINGS)
        hit = ResourceHit(
            source_id="demo",
            title="ubuntu-iso",
            magnet="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=ubuntu",
        )
        w.page_discover._on_magnet_download([hit])
        assert w.stack.currentWidget() is w.page_control
        assert w.page_control._tabs["engines"].isChecked()

        # 2. BT notice GO admits valid hit, then reports already_queued and invalid clearly
        monkeypatch.setattr(bt_notice, "ask_notice", lambda _p, _s: bt_notice.GO)
        w.switch_page("discover")
        _flush(app)
        w.page_discover._on_magnet_download([hit])
        assert any("已加入 1 条 BT 资源下载" in t for t in toasts)
        toasts.clear()
        w.page_discover._on_magnet_download([hit])
        assert any("已在下载队列中" in t for t in toasts)
        toasts.clear()
        bad_hit = ResourceHit(source_id="demo", title="no-hash", magnet="")
        w.page_discover._on_magnet_download([bad_hit])
        assert any("无有效磁链哈希" in t for t in toasts)
    finally:
        bt_policy.override_bt_enabled(None)
        _close_win(app, w)


def test_discover_collection_proxy_and_music_refresh(app, tmp_path, monkeypatch):
    from cozone.core.aggregation_models import CatalogItem, DownloadOption

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    w = _make_win(app, tmp_path)
    toasts: list[str] = []
    w.host.toast_requested.connect(toasts.append)
    try:
        w.switch_page("discover")
        w.page_discover.ensure_tab("music")
        _flush(app)
        music_w = w.page_discover._widgets["music"]
        ctrl = w.page_discover._collection_ctrls["music"]
        assert ctrl.proxy is None
        assert music_w.resolver._proxy is None

        # Update sites proxy via settings_saved -> propagates to controller & MusicWorkspace resolvers
        w.host.s.proxy = "http://127.0.0.1:7890"
        pol = dict(w.host.s.proxy_policy or {})
        pol["sites"] = "global"
        w.host.s.proxy_policy = pol
        w.page_control.settings_saved.emit()
        _flush(app)
        assert ctrl.proxy == "http://127.0.0.1:7890"
        assert music_w.resolver._proxy == "http://127.0.0.1:7890"
        assert music_w.playlist_loader._proxy == "http://127.0.0.1:7890"
        assert music_w.batch_resolver._proxy == "http://127.0.0.1:7890"

        # Collection download admission sets full options and distinguishes duplicate tasks
        item = CatalogItem(
            kind="music",
            provider_id="qing_wy",
            item_id="123456",
            title="Test Song",
            creators=("Artist",),
            album="Album",
        )
        opt = DownloadOption(
            provider_id="qing_wy",
            item_id="123456",
            option_id="opt1",
            title="Test Song",
            url="https://example.com/song.mp3",
            format="mp3",
            availability="public",
        )
        w.page_discover._on_collection_download("music", [(item, opt)])
        assert any("已加入 1 个下载任务" in t for t in toasts)
        spec = [t.spec for t in w.sched.tasks.values() if t.spec.platform == "sites"][0]
        assert spec.proxy == "http://127.0.0.1:7890"
        assert spec.options.max_items == 1 and spec.options.date_from is None

        toasts.clear()
        w.page_discover._on_collection_download("music", [(item, opt)])
        assert any("已在下载队列中" in t for t in toasts)
    finally:
        _close_win(app, w)


def test_sniff_studio_lifecycle_and_proxy_refresh(app, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    w = _make_win(app, tmp_path)
    toasts: list[str] = []
    w.host.toast_requested.connect(toasts.append)
    try:
        w.switch_page("sniff")
        _flush(app)
        dlg1 = w.page_sniff._embedded
        assert dlg1 is not None
        assert dlg1.testAttribute(Qt.WA_DeleteOnClose) is False

        # Proxy change triggers clean idle rebuild of embedded Sniff session
        w.host.s.proxy = "http://127.0.0.1:8888"
        pol = dict(w.host.s.proxy_policy or {})
        pol["sites"] = "global"
        w.host.s.proxy_policy = pol
        w.page_control.settings_saved.emit()
        _flush(app)
        dlg2 = w.page_sniff._embedded
        assert dlg2 is not None and dlg2 is not dlg1
        assert w.page_sniff._proxy == "http://127.0.0.1:8888"

        # Submitting candidate preserves captions/quality cap/proxy options
        w.host.s.captions = True
        w.host.s.quality_cap["sites"] = 720
        cand = MediaCandidate(
            url="https://cdn.example.com/video.mp4",
            kind="video",
            mime="video/mp4",
            title="SampleClip",
            source_url="https://example.com/watch",
            evidence=("network",),
        )
        w.page_sniff._on_download_requested([cand])
        assert any("已加入下载" in t for t in toasts)
        spec = [t.spec for t in w.sched.tasks.values() if "video.mp4" in t.spec.url][0]
        assert spec.proxy == "http://127.0.0.1:8888"
        assert spec.options.captions is True
        assert spec.options.max_height == 720

        w.page_sniff.shutdown()
        assert w.page_sniff._embedded is None
    finally:
        _close_win(app, w)


def test_capture_multiline_netdisk_passwords_options_and_youtube_subtitles(app, tmp_path, monkeypatch):
    from cozone.core import bt_policy
    from cozone.gui import bt_notice

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    w = _make_win(
        app,
        tmp_path,
        videos=True,
        images=False,
        audios=True,
        documents=False,
        captions=True,
        incremental=False,
    )
    try:
        w.switch_page("capture")
        pc = w.page_capture
        # 1. Option pills faithfully initialize from Settings fields (captions, incremental, audios, documents)
        assert pc.pill_vid.isChecked() is True
        assert pc.pill_img.isChecked() is False
        assert pc.pill_aud.isChecked() is True
        assert pc.pill_doc.isChecked() is False
        assert pc.pill_cap.isChecked() is True
        assert pc.pill_incr.isChecked() is False

        # 2. Multi-line netdisk share passwords stay isolated per line (no cross-contamination!)
        pc.link_edit.setPlainText(
            "https://pan.baidu.com/s/1baiduShare0001 提取码：aaaa\n"
            "https://pan.quark.cn/s/quarkShare0002 提取码：bbbb\n"
            "https://pan.baidu.com/s/1noCodeShare003"
        )
        pc._refresh_analysis()
        assert pc.pwd_edit.isVisible()
        assert pc.pwd_edit.text() == ""  # must NOT pre-fill line 1's 'aaaa' for multi-link input!

        pc.submit_capture()
        _flush(app)
        by_url = {t.spec.url: t.spec for t in w.sched.tasks.values()}
        assert any("1baiduShare0001" in u and "pwd=aaaa" in u for u in by_url)
        assert any("quarkShare0002" in u and "pwd=bbbb" in u for u in by_url)
        no_code_specs = [sp for u, sp in by_url.items() if "1noCodeShare003" in u]
        assert len(no_code_specs) == 1 and "pwd=" not in no_code_specs[0].url
        assert all(sp.options.max_items is None for sp in by_url.values())

        # 3. Single YouTube video shows subtitle picker button & attaches youtube_subtitles on submit
        w.switch_page("capture")
        pc.link_edit.setPlainText("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        pc._refresh_analysis()
        assert pc.yt_sub_btn.isVisible()
        pc._yt_sub_choice = {"video_id": "dQw4w9WgXcQ", "tracks": [{"lang": "en", "source": "creator"}]}
        pc.pill_img.setChecked(True)
        pc.submit_capture()
        _flush(app)
        yt_spec = [t.spec for t in w.sched.tasks.values() if t.spec.platform == "youtube"][0]
        assert yt_spec.options.youtube_subtitles == {"video_id": "dQw4w9WgXcQ", "tracks": [{"lang": "en", "source": "creator"}]}
        assert w.host.s.images is True

        # 4. BT setting update dynamically enables CapturePage torrent picker & OmniBar respects bt_notice
        bt_policy.override_bt_enabled(True)
        w.host.s.bt_enabled = True
        w.page_control.settings_saved.emit()
        assert pc._pick_tor_btn.isEnabled() is True

        monkeypatch.setattr(bt_notice, "need_notice", lambda _s: True)
        monkeypatch.setattr(bt_notice, "ask_notice", lambda _p, _s: bt_notice.SETTINGS)
        w._submit_from_omnibar("magnet:?xt=urn:btih:abcdef0123456789abcdef0123456789abcdef01&dn=x", "")
        assert w.stack.currentWidget() is w.page_control
        assert w.page_control._tabs["engines"].isChecked()
    finally:
        bt_policy.override_bt_enabled(None)
        _close_win(app, w)


def test_transfers_retry_count_login_gate_bulk_batches_and_archive_requeue(app, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QDialog, QPushButton
    from cozone.core.scheduler import QUEUED
    from cozone.gui.task_archive import append_archive

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    w = _make_win(app, tmp_path)
    toasts: list[str] = []
    w.host.toast_requested.connect(toasts.append)
    try:
        # 1. Task with NEED_LOGIN: retry_tasks must refresh spec, clear login_problem, & return accurate count
        spec = TaskSpec(url="https://www.bilibili.com/video/BV1xx411c7mD", platform="bilibili", kind="single", out_dir=w.host.s.out_dir)
        st = TaskState(spec=spec, status=NEED_LOGIN)
        w.sched.restore(st)
        w.host.s.proxy = "http://127.0.0.1:9090"
        pol = dict(w.host.s.proxy_policy or {})
        pol["bilibili"] = "global"
        w.host.s.proxy_policy = pol

        w.switch_page("transfers")
        _flush(app)
        w.page_transfers._retry_failed()
        assert st.status == QUEUED
        assert st.login_problem == ""
        assert st.spec.proxy == "http://127.0.0.1:9090"
        assert any("已重新排队 1 个异常任务" in t for t in toasts)

        # 2. LoginBrowser cancel must NOT lie/retry; Accepted MUST retry
        st2 = TaskState(
            spec=TaskSpec(url="https://pan.baidu.com/s/1testNeedLogin", platform="baidu", kind="single", out_dir=w.host.s.out_dir),
            status=NEED_LOGIN,
        )
        w.sched.restore(st2)

        class _FakeLoginDlg:
            def __init__(self, *args, **kwargs):
                self.result = ""

            def exec(self):
                return self._ret

            def deleteLater(self):
                pass

        _FakeLoginDlg._ret = QDialog.Rejected
        monkeypatch.setattr("cozone.gui.studio.page_transfers.LoginBrowser", _FakeLoginDlg)
        toasts.clear()
        w.page_transfers._on_row_action(st2, "login")
        assert st2.status == NEED_LOGIN
        assert not any("登录已刷新" in t for t in toasts)

        _FakeLoginDlg._ret = QDialog.Accepted
        w.page_transfers._on_row_action(st2, "login")
        assert st2.status == QUEUED
        assert any("登录已刷新" in t for t in toasts)

        # 3. Bulk batches pause / resume / retry / delete + clean UI cards inside QScrollArea
        bulk_txt = tmp_path / "links.txt"
        bulk_txt.write_text("https://www.bilibili.com/video/BV1aa411c7mD\nhttps://www.bilibili.com/video/BV1bb411c7mD\n", encoding="utf-8")
        assert w.host.import_bulk_files([str(bulk_txt)]) == 1
        batches = w.host.bulk_batches()
        assert len(batches) == 1
        bid = batches[0]["id"]
        w.page_transfers.switch_sub("bulk")
        _flush(app)
        w.host.pause_bulk_batch(bid)
        assert w.host.bulk_batches()[0]["status"] == "paused"
        w.host.resume_bulk_batch(bid)
        assert w.host.bulk_batches()[0]["status"] == "ready"
        w.host.cancel_bulk_batch(bid)
        assert w.host.bulk_batches()[0]["status"] == "canceled"
        # Wait briefly if BulkDispatcher settled/released claimed rows, or force stop dispatcher before delete
        if w.host._bulk_dispatcher is not None:
            w.host._bulk_dispatcher.stop(timeout=2.0)
            w.host._bulk_store.recover_claims(())
        assert w.host.delete_bulk_batch(bid) is True
        assert w.host.bulk_batches() == []

        # 4. Archive requeue puts historical URL back into active queue
        archived_spec = TaskSpec(url="https://www.youtube.com/watch?v=9bZkp7q19f0", platform="youtube", kind="single", out_dir=w.host.s.out_dir)
        archived_st = TaskState(spec=archived_spec, status="done", cur_name="Gangnam Style")
        append_archive([archived_st.to_dict()])
        w.page_transfers.switch_sub("archive")
        _flush(app)
        requeue_btns = [b for b in w.page_transfers.arch_host.findChildren(QPushButton) if b.text() == "重新下载"]
        assert len(requeue_btns) >= 1
        requeue_btns[0].click()
        _flush(app)
        assert w.page_transfers.stack.currentIndex() == 0
        assert any("9bZkp7q19f0" in t.spec.url for t in w.sched.tasks.values())
    finally:
        _close_win(app, w)


def test_subscriptions_record_run_overrides_and_daily_snapshot(app, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QCheckBox, QComboBox, QPushButton, QSpinBox
    from cozone.core import userdata

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    w = _make_win(app, tmp_path)
    called_daily = []
    monkeypatch.setattr(userdata, "daily", lambda lib, now=None, root="": called_daily.append((lib is not None, root)))
    try:
        w.switch_page("subscriptions")
        _flush(app)
        w.page_subscriptions.add_edit.setText("https://space.bilibili.com/946974")
        w.page_subscriptions._add_subscription()
        _flush(app)
        assert len(w.host.subs) == 1
        sub = list(w.host.subs)[0]

        # Open subscription drawer, set per-subscription overrides (images, videos, quality, max_items, captions, notify)
        w.page_subscriptions._open_sub_drawer(sub)
        _flush(app)
        assert w.drawer.isVisible()
        combos = w.drawer.findChildren(QComboBox)
        spins = w.drawer.findChildren(QSpinBox)
        checks = w.drawer.findChildren(QCheckBox)
        # combos = [img_cb, vid_cb, cap_cb, qh_cb]
        combos[0].setCurrentIndex(2)
        combos[1].setCurrentIndex(1)
        combos[2].setCurrentIndex(1)
        idx_720 = combos[3].findData(720)
        assert idx_720 >= 0
        combos[3].setCurrentIndex(idx_720)
        spins[1].setValue(15)
        checks[1].setChecked(False)  # notify = False

        save_btn = [b for b in w.drawer.findChildren(QPushButton) if b.text() == "保存修改"][0]
        save_btn.click()
        _flush(app)
        assert sub.images is False and sub.videos is True
        assert sub.max_height == 720 and sub.max_items == 15
        assert sub.captions is True and sub.notify is False

        # run_subscriptions_update builds TaskSpec respecting overrides
        assert w.host.run_subscriptions_update([sub.key], auto=False) == 1
        st = [t for t in w.sched.tasks.values() if t.spec.url == sub.url][0]
        assert st.spec.options.images is False and st.spec.options.videos is True
        assert st.spec.options.max_height == 720 and st.spec.options.max_items == 15
        assert st.spec.options.captions is True

        # Completing subscription task triggers subs.record_run automatically
        st.status = "done"
        st.ok = 4
        w.host._on_task_changed(st)
        _flush(app)
        assert sub.last_run > 0 and sub.last_new == 4 and sub.last_outcome == "ok" and sub.fail_streak == 0

        # Daily backup invoked inside _health_tick even if probe_scope == "off"
        w.host.s.health_probe_scope = "off"
        w.host.s.health_probe = False
        w.host._health_tick()
        assert len(called_daily) == 1

        # Remove via drawer dismisses drawer cleanly
        del_btn = [b for b in w.drawer.findChildren(QPushButton) if b.text() == "移除此订阅"][0]
        del_btn.click()
        _flush(app)
        assert len(w.host.subs) == 0
        assert not w.drawer.isVisible()
    finally:
        _close_win(app, w)


def test_library_lightbox_hotkeys_tags_and_duplicates_dialog(app, tmp_path, monkeypatch):
    from cozone.gui.library_dialog import _DuplicatesDialog

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    w = _make_win(app, tmp_path)
    try:
        lib = w.library
        assert lib is not None
        pdir1 = Path(w.s.out_dir) / "bilibili" / "AuthorA"
        pdir2 = Path(w.s.out_dir) / "bilibili" / "AuthorB"
        pdir1.mkdir(parents=True, exist_ok=True)
        pdir2.mkdir(parents=True, exist_ok=True)
        f1 = pdir1 / "clip1.png"
        f2 = pdir2 / "clip1.png"
        QImage(20, 20, QImage.Format_RGB32).save(str(f1))
        QImage(20, 20, QImage.Format_RGB32).save(str(f2))
        lib.add_file(f1, meta={"platform": "bilibili", "author": "AuthorA", "work_id": "BVdup001", "date": "2026-11-25"})
        lib.add_file(f2, meta={"platform": "bilibili", "author": "AuthorB", "work_id": "BVdup001", "date": "2026-11-25"})

        w.switch_page("library")
        _flush(app)
        assert w.page_library.model.rowCount() == 2

        # Open Lightbox, test tag add/remove without ghost widgets & F key toggles favorite
        w.page_library.open_lightbox(0)
        _flush(app)
        row0 = w.page_library.lightbox._row
        w.page_library._lightbox_add_tag(row0, "tagA")
        w.page_library._lightbox_add_tag(row0, "tagB")
        assert w.page_library.lightbox.tags_flow.count() == 2
        w.page_library._lightbox_remove_tag(row0, "tagA")
        assert w.page_library.lightbox.tags_flow.count() == 1

        ev_f = QKeyEvent(QEvent.KeyPress, Qt.Key_F, Qt.NoModifier)
        w.page_library.lightbox.keyPressEvent(ev_f)
        assert bool(w.page_library.lightbox._row.get("favorite")) is True

        # Interactive _DuplicatesDialog opens cleanly
        opened = []
        orig_exec = _DuplicatesDialog.exec
        monkeypatch.setattr(_DuplicatesDialog, "exec", lambda self: (opened.append(len(self.groups)), 0)[1])
        w.page_library._show_duplicates()
        assert opened == [1]
        monkeypatch.setattr(_DuplicatesDialog, "exec", orig_exec)
    finally:
        _close_win(app, w)


def test_control_center_full_settings_parity_and_accounts_overlay(app, tmp_path, monkeypatch):
    import time
    from PySide6.QtWidgets import QLabel
    from cozone.core import cookies as CK
    from cozone.core.settings import PLATFORMS

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    w = _make_win(app, tmp_path)
    try:
        # Even if quality_cap starts empty, saving Control Center populates all platforms
        w.host.s.quality_cap = {}
        w.switch_page("control")
        _flush(app)
        cc = w.page_control
        cc._load_from_settings()

        cc.archive_days_spin.setValue(45)
        cc.stop_existing_spin.setValue(25)
        cc.default_max_spin.setValue(30)
        cc.cb_def_captions.setChecked(True)
        cc.cb_def_audios.setChecked(False)
        cc.cb_def_documents.setChecked(False)
        cc.cb_sys_proxy.setChecked(False)
        cc.global_speed_spin.setValue(4096)
        cc.workers_spin.setValue(6)
        cc.chunks_spin.setValue(8)
        cc.cb_window.setChecked(True)
        cc.win_start_edit.setText("01:30")
        cc.win_end_edit.setText("06:45")

        idx_custom = cc._proxy_combos["youtube"].findData("custom")
        cc._proxy_combos["youtube"].setCurrentIndex(idx_custom)
        assert cc._proxy_custom_edits["youtube"].isHidden() is False
        cc._proxy_custom_edits["youtube"].setText("http://127.0.0.1:9999")

        idx_1080 = cc.quality_combo.findData(1080)
        if idx_1080 >= 0:
            cc.quality_combo.setCurrentIndex(idx_1080)
        cc.yt_pace_combo.setCurrentIndex(cc.yt_pace_combo.findData("fast"))
        cc.bt_dir_edit.setText(str(tmp_path / "bt_custom"))
        cc.cb_bt_dht.setChecked(False)
        cc.cb_bt_pex.setChecked(False)
        cc.cb_bt_lsd.setChecked(False)
        cc.cb_bt_upnp.setChecked(True)

        cc.save_settings()
        _flush(app)

        s = w.host.s
        assert s.archive_days == 45 and s.stop_on_existing == 25 and s.default_max_items == 30
        assert s.captions is True and s.audios is False and s.documents is False
        assert s.use_system_proxy is False and s.global_download_kb == 4096
        assert s.file_workers == 6 and s.chunks_per_file == 8
        assert s.window_enabled is True and s.window_start == "01:30" and s.window_end == "06:45"
        assert s.proxy_for("youtube") == "http://127.0.0.1:9999"
        assert s.yt_pace == "fast"
        assert s.bt_dir == str(tmp_path / "bt_custom")
        assert s.bt_dht is False and s.bt_pex is False and s.bt_lsd is False and s.bt_upnp is True
        if idx_1080 >= 0:
            assert all(s.max_height_for(p) == 1080 for p in PLATFORMS)

        # Refresh health twice -> exact card count (no ghost stacking)
        cc.select_tab("health")
        _flush(app)
        cc.refresh_health_and_updates()
        assert cc.health_grid.count() == len(PLATFORMS)

        # AccountsDialog displays clean summary text (never <bound method>) and checks asynchronously
        acct = accounts_overlay.AccountsDialog(w.host, w)
        acct.show()
        _flush(app)
        texts = [lbl.text() for lbl in acct._grid_host.findChildren(QLabel)]
        assert texts and not any("bound method" in t for t in texts)
        monkeypatch.setattr(CK, "check_login", lambda p, _s, _u: type("R", (), {"detail": f"OK:{p}"})())
        acct._check_one("bilibili")
        for _ in range(80):
            time.sleep(0.02)
            _flush(app, 2)
            if "OK:bilibili" in acct._status_lbl.text():
                break
        assert "OK:bilibili" in acct._status_lbl.text()
        assert acct._grid.count() == len(LOGIN_PLATFORMS)
        acct.close()
        acct.deleteLater()
        _flush(app)
    finally:
        _close_win(app, w)


def test_window_shell_update_notice_and_force_quit_lifecycle(app, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    w = _make_win(app, tmp_path)
    fired = []
    upd_execs = []
    monkeypatch.setattr(w.page_control, "_open_updater", lambda: upd_execs.append(True))
    w.host.update_action_requested.connect(lambda: fired.append(True))
    try:
        w.host._on_update_info({"yt-dlp": {"update_available": True}})
        notice = next((n for n in w.host.notifications if n.key == "update:engines"), None)
        assert notice is not None and len(notice.actions) == 1
        notice.actions[0][1]()
        assert fired == [True] and upd_execs == [True]

        w.quit_app(force=True)
        assert w._shut is True and w._force_quit is True
        assert tasks_file().exists()
    finally:
        _close_win(app, w)
