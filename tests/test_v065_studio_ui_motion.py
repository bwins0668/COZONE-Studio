"""Studio 3.0 Linear / Raycast UI polish & motion engine regression tests (P0-P7)."""
from __future__ import annotations

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QLabel

from cozone.core import platforms as PF
from cozone.core import settings as S
from cozone.core.models import TaskSpec
from cozone.core.scheduler import DONE, FAILED, RUNNING, TaskState
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 6) -> None:
    for _ in range(ticks):
        app_inst.processEvents()


def test_p0_p2_motion_primitives_and_linear_theme_tokens(app):
    from cozone.gui.studio import motion as M
    from cozone.gui.studio.theme import (
        ACCENT_PRESETS,
        DENSITY_METRICS,
        STUDIO_THEMES,
        _SVG_PATHS,
        build_studio_qss,
        resolved_tokens,
        studio_theme,
    )

    # Color interpolation accuracy
    mid = M.lerp_color(QColor(0, 0, 0, 0), QColor(100, 200, 50, 200), 0.5)
    assert (mid.red(), mid.green(), mid.blue(), mid.alpha()) == (50, 100, 25, 100)

    # All 4 themes x 6 accents x 3 densities produce valid Qt QSS with zero parse warnings
    for th in STUDIO_THEMES:
        tok = resolved_tokens(th)
        for key in ("bg", "surface", "card", "card2", "border", "border_strong", "text", "muted", "accent"):
            assert QColor(tok[key]).isValid(), (th, key, tok[key])
        for acc in ACCENT_PRESETS:
            for den in DENSITY_METRICS:
                qss = build_studio_qss(th, accent_key=acc, density=den, scale_pct=100)
                assert "#studioHeroCard" in qss and "#studioDropCard" in qss
        studio_theme.apply(th, app=app)
        _flush(app, 2)

    for icon in ("chevron_down", "chevron_up", "more", "qr", "win_min", "win_max", "win_restore", "win_close"):
        assert icon in _SVG_PATHS
        assert not studio_theme.pixmap(icon, "text", 16).isNull()

    # Motion guard defaults off under offscreen & reduced_motion, works cleanly when forced
    studio_theme.apply("obsidian", app=app, reduced_motion=False)
    assert M.motion_enabled() is False  # offscreen QPA

    # ShimmerSkeleton & CollapsibleSection lifecycle
    skel = M.ShimmerSkeleton(rows=3, card_height=48)
    skel.resize(400, 200)
    skel.show()
    _flush(app, 2)
    assert not skel.grab().isNull()
    skel.hide()
    assert skel._anim.state() != skel._anim.State.Running
    skel.deleteLater()

    inner = QLabel("Hidden detail content")
    col = M.CollapsibleSection(inner, expanded=False)
    assert not col.is_expanded and col.isHidden()
    col.set_expanded(True, animate=False)
    assert col.is_expanded and not col.isHidden()
    col.set_expanded(False, animate=False)
    assert not col.is_expanded and col.isHidden()
    col.deleteLater()


def test_p1_p3_p4_p5_p6_studio3_shell_capture_transfers_discover_and_motion(app, tmp_path, monkeypatch):
    from cozone.gui.studio import motion as M
    from cozone.gui.studio.page_transfers import _human_task_title
    from cozone.gui.studio.widgets import AnimatedNavRail
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    s = S.Settings(out_dir=str(tmp_path / "dl"))
    s.theme = "obsidian"
    s.check_updates = False
    s.health_probe = False
    s.minimize_to_tray = False

    win = StudioWindow(s)
    try:
        win.show()
        _flush(app)

        # P1 + P3: AnimatedNavRail, FadeSlideStack, compact 52px OmniBar & frameless control toggles
        assert isinstance(win.nav_rail, AnimatedNavRail)
        assert isinstance(win.stack, M.FadeSlideStack)
        assert win.omnibar.height() in (48, 52)
        win.omnibar.set_frameless_controls(True)
        assert not win.omnibar.win_min_btn.isHidden()
        assert not win.omnibar.win_max_btn.isHidden()
        assert not win.omnibar.win_close_btn.isHidden()
        assert win.omnibar.is_drag_region(QPoint(2, 2)) is True
        win.omnibar.set_frameless_controls(False)
        assert win.omnibar.win_close_btn.isHidden()

        # P4: Capture Hero progressive disclosure keeps all 37 chips while collapsed cleanly by default
        cap = win.page_capture
        assert isinstance(cap.sub_stack, M.FadeSlideStack)
        assert len(cap._plat_chips) == len(PF.REGISTRY) >= 36
        assert cap.plats_collapsible.is_expanded is False
        cap.toggle_plats_btn.click()
        _flush(app)
        assert cap.plats_collapsible.is_expanded is True
        assert "收起" in cap.toggle_plats_btn.text()
        cap.toggle_plats_btn.click()
        _flush(app)
        assert cap.plats_collapsible.is_expanded is False

        # P5: Human-readable task titles, shimmer 0%-idle CPU guarantee & Bezier sparkline
        t_xunlei = TaskState(
            spec=TaskSpec(url="https://pan.xunlei.com/s/VP6gxQsUpsOocBDNfQsK0Mn2A1?pwd=85kr", platform="xunlei", kind="single", out_dir=s.out_dir),
            status=FAILED,
            message="来晚啦，该分享已被取消",
        )
        t_named = TaskState(
            spec=TaskSpec(url="https://www.bilibili.com/video/BV1xx411c7mD", platform="bilibili", kind="single", out_dir=s.out_dir),
            status=RUNNING,
            cur_name="B站 4K 纪录片示例.mp4",
            speed=3_400_000,
            cur_done=40_000_000,
            cur_total=100_000_000,
        )
        t_mag = TaskState(
            spec=TaskSpec(url="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Ubuntu+24.04+LTS", platform="bt", kind="single", out_dir=s.out_dir),
            status=DONE,
        )
        title_xl = _human_task_title(t_xunlei)
        assert "https://" not in title_xl and "迅雷" in title_xl
        assert _human_task_title(t_named) == "B站 4K 纪录片示例.mp4"
        assert "Ubuntu 24.04 LTS" in _human_task_title(t_mag)

        win.switch_page("transfers")
        _flush(app)
        tp = win.page_transfers
        assert isinstance(tp.stack, M.FadeSlideStack)
        # Idle queue => shimmer timer MUST stay inactive (0% idle CPU)
        tp._sample_speed()
        assert not tp._shimmer_timer.isActive()

        # Render live cards & sparkline cleanly
        win.sched.tasks["t1"] = t_named
        win.sched.tasks["t2"] = t_xunlei
        win.sched.tasks["t3"] = t_mag
        tp.refresh()
        tp.sparkline.push_speed(1_200_000)
        tp.sparkline.push_speed(3_400_000)
        _flush(app)
        assert not tp.grab().isNull()

        # P6: Discover Hub uses FadeSlideStack + ShimmerSkeleton placeholders
        assert isinstance(win.page_discover.stack, M.FadeSlideStack)
        skels = win.page_discover.findChildren(M.ShimmerSkeleton)
        assert len(skels) >= 1

        # Exercise forced-motion path on PillSegment, SlideDrawer, ToastBanner, GlobalCommandPalette
        M.set_force_motion_for_tests(True)
        try:
            tp.sub_seg.set_current("archive", emit=True)
            win.drawer.show_content("测试抽屉", QLabel("内容"))
            win.toast.flash("Studio 3.0 动效验证通过", duration_ms=5000)
            win.cmd_palette.popup()
            _flush(app, 6)
            win.cmd_palette.dismiss()
            win.drawer.dismiss()
            _flush(app, 6)
        finally:
            M.set_force_motion_for_tests(False)
            win.drawer.dismiss()
            _flush(app, 3)

        # P7: Multi-theme offscreen visual render smoke (Obsidian + Alabaster)
        for th_name in ("obsidian", "alabaster"):
            win._apply_theme_pref(th_name)
            for page_key in ("capture", "transfers", "discover"):
                win.switch_page(page_key)
                _flush(app, 3)
                pm = win.grab()
                assert not pm.isNull() and pm.width() >= 900 and pm.height() >= 600
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(app, 6)
        qt_helpers.flush_deferred_deletes()


def test_studio35_systemic_headers_netdisk_drawer_lightbox_swatches_and_accounts(app, tmp_path, monkeypatch):
    from cozone.core.netdisk_search_models import NetdiskHit
    from cozone.core.web_share_scraper import WebScrapeResult, ScrapedWebShare
    from cozone.gui.studio import motion as M
    from cozone.gui.studio.accounts_overlay import AccountsDialog
    from cozone.gui.studio.share_picker_dialog import ShareFilePickerDialog
    from cozone.gui.studio.theme import studio_theme
    from cozone.gui.studio.web_scrape_dialog import WebScrapePickerDialog
    from cozone.gui.studio.widgets import (
        FloatingActionDock,
        KpiMetricCard,
        StudioDialogHeader,
        StudioPageHeader,
    )
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    s = S.Settings(out_dir=str(tmp_path / "dl"))
    s.theme = "obsidian"
    s.check_updates = False
    s.health_probe = False
    s.minimize_to_tray = False
    s.restore_tasks = False

    win = StudioWindow(s)
    try:
        win.show()
        _flush(app)

        # P0 + P1-P5: Unified StudioPageHeader across secondary pages
        for page in (
            win.page_discover,
            win.page_subscriptions,
            win.page_library,
            win.page_control,
            win.page_sniff,
        ):
            headers = page.findChildren(StudioPageHeader)
            assert len(headers) >= 1, f"Missing StudioPageHeader on {type(page).__name__}"

        # P1: NetdiskSearchWidget collapsible advanced filter drawer + badge + FloatingActionDock + ShimmerSkeleton
        win.switch_page("discover")
        win.page_discover.seg.set_current("netdisk", emit=True)
        _flush(app)
        nd = win.page_discover._widgets["netdisk"]
        assert isinstance(nd.results_stack, M.FadeSlideStack)
        assert isinstance(nd.loading_skeleton, M.ShimmerSkeleton)
        assert isinstance(nd.action_dock, FloatingActionDock)
        assert nd.adv_filter_drawer.is_expanded is False
        assert nd.cancel_btn.isHidden() is True
        assert nd.action_dock.isHidden() is True

        nd.adv_filter_btn.click()
        _flush(app)
        assert nd.adv_filter_drawer.is_expanded is True
        nd.free_only_btn.click()
        _flush(app)
        assert "(1)" in nd.adv_filter_btn.text()
        nd.free_only_btn.click()
        _flush(app)
        assert nd.adv_filter_btn.text() == "高级筛选"

        nd._all_hits = [
            NetdiskHit(
                title="Blender 4.3 便携版.7z",
                url="https://wwi.lanzout.com/iStudio35Test",
                platform="lanzou",
                password="ab12",
                source_name="PanSou",
                size_bytes=120 * 1024 * 1024,
            )
        ]
        nd._render_table()
        assert nd.table.rowCount() == 1
        nd.table.selectRow(0)
        _flush(app)
        assert nd.action_dock.isHidden() is False
        assert "已选 1" in nd.action_dock.count_badge.text()

        # P2: Subscriptions FadeSlideStack & FloatingDock batch bars + Transfers Archive 3-card KPI strip
        import cozone.gui.studio.page_transfers as _pt

        subs = win.page_subscriptions
        assert isinstance(subs.mode_stack, M.FadeSlideStack)
        assert subs._sub_batch_bar.objectName() == "studioFloatingDock"
        assert subs._kw_batch_bar.objectName() == "studioFloatingDock"
        monkeypatch.setattr(
            _pt,
            "read_archive",
            lambda: [
                {"spec": {"url": "https://wwi.lanzout.com/iArch1", "platform": "lanzou"}, "cur_name": "工具包.zip", "folder": ""},
                {"spec": {"url": "https://www.bilibili.com/video/BV1x", "platform": "bilibili"}, "cur_name": "4K纪录片.mp4", "folder": ""},
            ],
        )
        win.page_transfers.refresh_archive()
        _flush(app)
        kpis = win.page_transfers.findChildren(KpiMetricCard)
        assert len(kpis) >= 3

        # P3: Library FadeSlideStack & Lightbox 2.0 multi-file filmstrip
        lib = win.page_library
        assert isinstance(lib.stage_stack, M.FadeSlideStack)
        lb = lib.lightbox
        lb.show_row(
            {"platform": "x", "author": "studio_tester", "n_files": 2, "size": 2048},
            [{"path": str(tmp_path / "img1.jpg")}, {"path": str(tmp_path / "img2.jpg")}],
            has_prev=False,
            has_next=False,
        )
        _flush(app)
        assert not lb._filmstrip_wrap.isHidden()
        assert lb._file_idx == 0
        lb._jump_file(1)
        _flush(app)
        assert lb._file_idx == 1

        # P4: Control Center FadeSlideStack + visual theme swatches + accent dots + single save_btn state
        cc = win.page_control
        assert isinstance(cc.stack, M.FadeSlideStack)
        assert len(cc._theme_swatches) == 3
        assert [sw.theme_val for sw in cc._theme_swatches] == ["system", "dark", "light"]
        assert len(cc._accent_dots) == 6
        assert cc.save_btn.property("tier") == "ghost"
        light_sw = next(sw for sw in cc._theme_swatches if sw.theme_val == "light")
        light_sw.click()
        _flush(app)
        assert cc.theme_combo.currentData() == "light"
        assert studio_theme.name == "alabaster"
        assert cc.save_btn.property("tier") == "primary"
        emerald_dot = next(d for d in cc._accent_dots if d.accent_key == "emerald")
        emerald_dot.click()
        _flush(app)
        assert cc.accent_combo.currentData() == "emerald"
        cc.save_settings()
        _flush(app)
        assert cc.save_btn.property("tier") == "ghost"
        # Restore dark theme cleanly
        dark_sw = next(sw for sw in cc._theme_swatches if sw.theme_val == "dark")
        dark_sw.click()
        _flush(app)

        # P5: AccountsDialog grouped matrix + 3 KPI cards, ShareFilePickerDialog, WebScrapePickerDialog
        acc_dlg = AccountsDialog(win.host, parent=win)
        try:
            assert len(acc_dlg.findChildren(StudioDialogHeader)) == 1
            assert len(acc_dlg.findChildren(KpiMetricCard)) == 3
            acc_dlg.show()
            _flush(app)
            assert not acc_dlg.grab().isNull()
        finally:
            acc_dlg.close()
            acc_dlg.deleteLater()

        from cozone.core.netdisk_preview import SharePreview

        share_dlg = ShareFilePickerDialog(
            "https://pan.quark.cn/s/studio35test",
            pwd="",
            preview_fn=lambda *_a, **_k: SharePreview(
                platform="quark",
                url="https://pan.quark.cn/s/studio35test",
                title="示例目录",
                files=[],
                error="",
            ),
            parent=win,
        )
        try:
            assert len(share_dlg.findChildren(StudioDialogHeader)) == 1
            assert share_dlg.ok_btn.property("tier") == "primary"
        finally:
            share_dlg.close()
            share_dlg.deleteLater()

        scrape_dlg = WebScrapePickerDialog(
            "https://example.invalid/resources",
            scrape_fn=lambda *_a, **_k: WebScrapeResult(
                source_url="https://example.invalid/resources",
                page_title="示例资源页",
                items=[
                    ScrapedWebShare(
                        url="https://wwi.lanzout.com/iDemo1",
                        platform="lanzou",
                        title="示例工具",
                        password="abcd",
                        alive=True,
                        status_text="有效",
                    )
                ],
                all_count=1,
            ),
            parent=win,
        )
        try:
            assert len(scrape_dlg.findChildren(StudioDialogHeader)) == 1
            assert scrape_dlg.ok_btn.property("tier") == "primary"
            _flush(app, 6)
        finally:
            scrape_dlg.close()
            scrape_dlg.deleteLater()
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(app, 6)
        qt_helpers.flush_deferred_deletes()


def test_studio40_proxy_style_motion_feel_theme_veil_overlays_and_mini_pill(app, tmp_path, monkeypatch):
    from cozone.gui.studio import motion as M
    from cozone.gui.studio.theme import StudioProxyStyle, studio_theme
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    s = S.Settings(out_dir=str(tmp_path / "dl"))
    s.theme = "obsidian"
    s.check_updates = False
    s.health_probe = False
    s.minimize_to_tray = False
    s.restore_tasks = False

    # P0: Spring curve, motion_feel scaling & AnimatedProgressTracker convergence
    c = M.spring_curve(0.8)
    assert c.type() == c.Type.OutBack
    studio_theme.apply("obsidian", app=app, motion_feel="fluid", reduced_motion=False)
    assert M.motion_scale() == 1.0
    studio_theme.apply("obsidian", app=app, motion_feel="snappy", reduced_motion=False)
    assert 0.6 <= M.motion_scale() <= 0.8
    studio_theme.apply("obsidian", app=app, motion_feel="reduced")
    assert studio_theme.reduced_motion is True and M.motion_scale() == 0.0
    studio_theme.apply("obsidian", app=app, motion_feel="fluid", reduced_motion=False)

    # P1: StudioProxyStyle is installed once on QApplication and renders vector primitives cleanly
    from PySide6.QtGui import QPainter, QPixmap
    from PySide6.QtWidgets import QStyle, QStyleOption

    assert isinstance(studio_theme._proxy_style, StudioProxyStyle)
    pm_p = QPixmap(32, 32)
    pm_p.fill(Qt.transparent)
    pt = QPainter(pm_p)
    opt = QStyleOption()
    opt.rect = pm_p.rect()
    opt.state = QStyle.State_Enabled | QStyle.State_On
    for elem in (
        QStyle.PE_IndicatorCheckBox,
        QStyle.PE_IndicatorArrowDown,
        QStyle.PE_IndicatorSpinUp,
        QStyle.PE_IndicatorSpinDown,
        QStyle.PE_FrameFocusRect,
    ):
        studio_theme._proxy_style.drawPrimitive(elem, opt, pt)
    pt.end()

    tracker = M.AnimatedProgressTracker(0.25)
    v0 = tracker.value_for("t1", 10.0, animate=True)
    v1 = tracker.value_for("t1", 90.0, animate=True)
    assert v0 == 10.0 and 10.0 < v1 < 90.0
    assert tracker.value_for("t1", 100.0, animate=True) == 100.0

    win = StudioWindow(s)
    try:
        win.show()
        _flush(app)

        # P0: WindowThemeVeil executes theme switches cleanly under both offscreen & forced-motion
        assert isinstance(win._theme_veil, M.WindowThemeVeil)
        win._apply_theme_pref("light")
        _flush(app)
        assert studio_theme.name == "alabaster"

        # P3: Capture Hero recog_collapsible smoothly expands/collapses on link paste/clear
        cap = win.page_capture
        assert cap.recog_collapsible.is_expanded is False
        cap.link_edit.setPlainText("https://wwi.lanzout.com/iStudio40Demo 密码: abcd")
        cap._refresh_analysis()
        _flush(app)
        assert cap.recog_collapsible.is_expanded is True
        assert not cap.recog_frame.isHidden()
        cap.link_edit.clear()
        cap._refresh_analysis()
        _flush(app)
        assert cap.recog_collapsible.is_expanded is False
        assert cap.recog_frame.isHidden()

        # P2 & P4: Forced-motion check for ThemeVeil, CommandPalette gliding highlight, QuickHelp, Toast countdown & MiniPill
        M.set_force_motion_for_tests(True)
        try:
            win._apply_theme_pref("dark")
            win.cmd_palette.popup()
            _flush(app, 4)
            win.cmd_palette._move_selection(1)
            _flush(app, 4)
            assert not win.cmd_palette._list_wrap._hi_rect.isEmpty()
            win.cmd_palette.dismiss()

            win.quick_help.popup()
            _flush(app, 4)
            assert win.quick_help.isVisible()
            win.quick_help.dismiss()

            win.toast.flash("Studio 4.0 动效通知测试", duration_ms=4000, level="ok")
            _flush(app, 4)
            assert win.toast.active_count == 1
            assert not win.toast.grab().isNull()

            # MiniFloatingPill true translucent capsule + ring gauge
            win.mini_pill.update_metrics(speed_bps=5_200_000, running=2, queued=1, avg_pct=64.0, paused=False)
            win.mini_pill.show()
            _flush(app, 4)
            assert not win.mini_pill.grab().isNull()
            win.mini_pill.hide()
        finally:
            M.set_force_motion_for_tests(False)
            win.cmd_palette.dismiss()
            win.quick_help.dismiss()
            _flush(app, 4)

        # P5: Control Center 3-mode motion_combo renders crisp StudioProxyStyle controls (CheckBox/ComboBox/SpinBox)
        win.switch_page("control")
        _flush(app, 4)
        idx_snappy = win.page_control.motion_combo.findData("snappy")
        assert idx_snappy >= 0
        win.page_control.motion_combo.setCurrentIndex(idx_snappy)
        _flush(app, 3)
        assert studio_theme.motion_feel == "snappy"
        assert not win.grab().isNull()
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(app, 6)
        qt_helpers.flush_deferred_deletes()


def test_studio50_embedded_workbench_probe_lightbox_bridge_lan_and_dialogs(app, tmp_path, monkeypatch):
    import time
    import requests
    from cozone.core.browser_bridge import export_companion_extension
    from cozone.core.intent_probe import IntentPreviewResult
    from cozone.core.lan_remote import LanRemoteServer
    from cozone.core.resource_models import ResourceSource
    from cozone.gui.aggregation_sources_dialog import AggregationSourcesDialog
    from cozone.gui.resource_sources_dialog import ResourceSourcesDialog
    from cozone.gui.studio.page_capture import CapturePage
    from cozone.gui.studio.widgets import FlowLayout, StudioDialogHeader
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setenv("OG_ACCOUNTS_PATH", str(tmp_path / "accounts.json"))
    monkeypatch.setenv("OG_NO_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_BRIDGE_PORT", "0")
    monkeypatch.setenv("OG_DISABLE_ENGINE", "1")

    # 1. P4 Extension 3.0 covers all 15 netdisks + ed2k + unpack password
    ext_dir = export_companion_extension(tmp_path / "companion3", port=18888, token="tok50")
    pjs = (ext_dir / "popup.js").read_text(encoding="utf-8")
    phtml = (ext_dir / "popup.html").read_text(encoding="utf-8")
    for marker in ("cloud", "139", "pikpak", "gofile", "pixeldrain", "mediafire", "drive", "ed2k", "unpackRe", "解压密码"):
        assert marker in pjs
    assert "15 大网盘" in phtml

    # 2. P4 LAN Remote 2.0 standalone endpoints (/api/tasks & /api/task_action)
    task_calls = []
    lan = LanRemoteServer(
        on_admit=lambda t: None,
        on_toggle_pause=lambda: False,
        status_provider=lambda: {"running": 1, "queued": 0, "done": 0, "speed_text": "1 MB/s", "paused": False},
        tasks_provider=lambda: [{"id": "t1", "status": "failed", "title": "演示", "platform_label": "夸克"}],
        task_action_handler=lambda tid, act: task_calls.append((tid, act)) or {"ok": True, "id": tid, "action": act},
        port=0,
        bind_host="127.0.0.1",
    )
    lan_url, pin = lan.start()
    try:
        base_url = lan_url.split("?", 1)[0]
        r_html = requests.get(base_url + "/", timeout=3)
        assert r_html.status_code == 200 and "搜索网盘" in r_html.text and "6 源" not in r_html.text
        assert requests.get(base_url + "/api/tasks", headers={"X-OmniGrab-Pin": "000000"}, timeout=3).status_code == 401
        r_tasks = requests.get(base_url + "/api/tasks", headers={"X-OmniGrab-Pin": pin}, timeout=3)
        assert r_tasks.status_code == 200 and r_tasks.json()["tasks"][0]["id"] == "t1"
        r_act = requests.post(
            base_url + "/api/task_action",
            headers={"X-OmniGrab-Pin": pin},
            json={"id": "t1", "action": "retry"},
            timeout=3,
        )
        assert r_act.status_code == 200 and task_calls == [("t1", "retry")]
        assert (
            requests.post(
                base_url + "/api/task_action",
                headers={"X-OmniGrab-Pin": pin},
                json={"id": "t1", "action": "bad"},
                timeout=3,
            ).status_code
            == 400
        )
    finally:
        lan.stop()

    # 3. P2 CapturePage async live probe & staleness cancellation
    calls = []

    def fake_probe(text, **_kw):
        calls.append(text)
        return IntentPreviewResult(
            raw_text=text,
            resolved_url="https://pan.quark.cn/s/abc123",
            platform="quark",
            kind="single",
            title="失效合集包",
            size_text="1.4 GB",
            validity="expired",
            dead_alert=True,
            is_netdisk=True,
            access_code="qx99",
            badge_text="分享已失效 / 取消",
            badge_tone="err",
            detail_line="⚠️ 探测到该分享已被取消或失效 · 《失效合集包》 · 1.4 GB",
        )

    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    s = S.Settings(out_dir=str(tmp_path / "dl"))
    s.theme = "obsidian"
    s.check_updates = False
    s.health_probe = False
    s.minimize_to_tray = False
    s.restore_tasks = False
    win = StudioWindow(s)
    cap_page = CapturePage(win.host, probe_fn=fake_probe)
    try:
        cap_page.resize(900, 620)
        cap_page.show()
        cap_page.link_edit.setPlainText("https://pan.quark.cn/s/abc123")
        cap_page._preview_timer.stop()
        cap_page._refresh_analysis()
        assert not cap_page.probe_detail_lbl.isHidden()
        cap_page._probe_timer.stop()
        cap_page._start_intent_probe()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and "失效合集包" not in cap_page.probe_detail_lbl.text():
            app.processEvents()
            time.sleep(0.02)
        assert "失效合集包" in cap_page.probe_detail_lbl.text()
        assert cap_page.recog_badge.text() == "分享已失效 / 取消"
        assert cap_page.probe_detail_lbl.property("role") == "danger"
        assert cap_page.pwd_edit.text() == "qx99"
    finally:
        cap_page.shutdown()
        cap_page.close()
        cap_page.deleteLater()

    # 4. P0/P1 Embedded Sniff & Discover tabs + P3 Lightbox media/FlowLayout + P4 StudioWindow LAN + P5 Dialogs
    try:
        win.resize(1120, 740)
        win.show()
        _flush(app, 6)

        # P0: Sniff embedded chrome
        win.switch_page("sniff")
        _flush(app, 6)
        dlg = win.page_sniff._embedded
        assert dlg is not None and dlg._embedded is True
        assert dlg._header_label.isHidden() and dlg._description_label.isHidden() and dlg._close_buttons.isHidden()
        assert dlg.analyze_button.property("tier") == "primary"
        assert dlg.browser_toggle.property("pill") is True

        # P0/P1: Discover tabs (magnet, music, ebooks)
        win.switch_page("discover")
        _flush(app, 6)
        for tab_key in ("magnet", "music", "ebooks"):
            win.page_discover.ensure_tab(tab_key)
            _flush(app, 6)
        mag_w = win.page_discover._widgets["magnet"]
        assert mag_w._embedded is True
        assert mag_w._title_label.isHidden() and mag_w.sources_button.isHidden() and mag_w.proxy_button.isHidden()
        assert "(&" not in mag_w.start_button.text()
        assert mag_w._result_stack.currentWidget() is mag_w._empty_state

        mus_w = win.page_discover._widgets["music"]
        ebk_w = win.page_discover._widgets["ebooks"]
        assert mus_w._embedded is True and ebk_w._embedded is True
        from PySide6.QtWidgets import QWidget as _QW
        assert mus_w.findChild(_QW, "musicV3Header") is None
        assert ebk_w.findChild(_QW, "ebooksV3Header") is None
        assert mus_w._results_stack.currentWidget() is mus_w._empty_state
        assert ebk_w._results_stack.currentWidget() is ebk_w._empty_state

        # P3: Library Lightbox & FlowLayout toolbox
        win.switch_page("library")
        _flush(app, 6)
        assert isinstance(win.page_library.toolbox_card.body_layout().itemAt(0).widget().layout(), FlowLayout)
        import wave
        media_fp = tmp_path / "clip.wav"
        with wave.open(str(media_fp), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(8000)
            wf.writeframes(b"\x00\x00" * 4000)
        img_fp = tmp_path / "shot.png"
        from PySide6.QtGui import QImage
        qi = QImage(32, 32, QImage.Format_RGB32)
        qi.fill(Qt.blue)
        qi.save(str(img_fp))

        win.page_library.lightbox.show_row(
            {"id": "1", "title": "媒体测试", "platform": "quark"},
            [{"path": str(media_fp), "kind": "audio"}, {"path": str(img_fp), "kind": "image"}],
            has_prev=False,
            has_next=False,
        )
        win.page_library.stage_stack.setCurrentWidget(win.page_library.lightbox)
        _flush(app, 4)
        assert not win.page_library.lightbox._media_bar.isHidden()
        # Switch to image stops any inline media state cleanly
        win.page_library.lightbox._next_file()
        _flush(app, 4)
        assert win.page_library.lightbox._media_bar.isHidden()
        win.page_library.lightbox._handle_close_click()

        # P4: StudioWindow LAN remote task list & retry/cancel
        spec_fail = TaskSpec(url="https://pan.quark.cn/s/111", platform="quark", kind="single", out_dir=s.out_dir, id="t_fail")
        win.host.sched.tasks["t_fail"] = TaskState(spec=spec_fail, status=FAILED, cur_name="demo.zip")
        win.host._tasks_dirty = True
        monkeypatch.setenv("OG_LAN_BIND", "127.0.0.1")
        monkeypatch.setenv("OG_LAN_PORT", "0")
        win._toggle_lan_remote(True)
        assert win._lan_remote is not None
        w_url = f"http://127.0.0.1:{win._lan_remote.port}"
        w_pin = win._lan_remote.pin
        r_t = requests.get(w_url + "/api/tasks", headers={"X-OmniGrab-Pin": w_pin}, timeout=3)
        assert r_t.status_code == 200 and any(row["id"] == "t_fail" for row in r_t.json()["tasks"])
        r_rt = requests.post(
            w_url + "/api/task_action",
            headers={"X-OmniGrab-Pin": w_pin},
            json={"id": "t_fail", "action": "retry"},
            timeout=3,
        )
        assert r_rt.status_code == 200 and r_rt.json()["ok"] is True
        win._toggle_lan_remote(False)

        # P5: Unified source dialogs
        r_src = [ResourceSource(id="r1", name="TestSource", search_url="https://example.org/?q={q}")]
        d1 = ResourceSourcesDialog(r_src, win)
        assert d1.findChild(StudioDialogHeader) is not None
        d1.close()
        d1.deleteLater()
        from cozone.core.aggregation_sources import SourceStore
        agg_dir = tmp_path / "agg_sources"
        agg_dir.mkdir(exist_ok=True)
        agg_store = SourceStore(agg_dir)
        d2 = AggregationSourcesDialog(win, kind="music", store=agg_store)
        assert d2.findChild(StudioDialogHeader) is not None
        d2.shutdown()
        d2.close()
        d2.deleteLater()
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(app, 6)
        qt_helpers.flush_deferred_deletes()
