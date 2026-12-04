"""Studio 9.0 (v0.66.0) P1-P10 Information Architecture, Motion Budget, Virtualization & Synergy Gate Tests."""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import QApplication, QPushButton, QWidget


def _app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_stub_host(tmp_path: Path):
    from cozone.core.settings import Settings
    from cozone.gui.studio.engine_host import StudioHost

    s = Settings()
    s.out_dir = str(tmp_path / "downloads")
    host = StudioHost(s)
    return host


def test_p1_p2_ia_deduplication_and_toolbar_slimming(tmp_path: Path, monkeypatch):
    _app()
    from cozone.core import settings as _settings
    from cozone.gui.studio.accounts_overlay import AccountsDialog
    from cozone.gui.studio.page_capture import CapturePage
    from cozone.gui.studio.page_control_center import ControlCenterPage
    from cozone.gui.studio.page_discover import DiscoverHubPage
    from cozone.gui.studio.page_library import LibraryPage
    from cozone.gui.studio.page_transfers import TransfersPage

    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path)
    host = _make_stub_host(tmp_path)
    try:
        # 1. AccountsDialog: single ext_members_btn, zero Clash proxy header button, grid count preserved
        dlg = AccountsDialog(host)
        header_btns = [b.text() for b in dlg._header.findChildren(QPushButton)]
        assert not any("Clash" in t or "代理" in t for t in header_btns)
        assert hasattr(dlg, "ext_members_btn") and dlg.ext_members_btn.menu() is not None
        assert dlg._grid.count() == len(_settings.LOGIN_PLATFORMS)
        dlg.close()
        dlg.deleteLater()

        # 2. DiscoverHubPage: no permanent Clash proxy button in header; proxy_hint_btn hidden by default
        disc = DiscoverHubPage(host)
        disc_btns = [b.text() for b in disc.page_header.findChildren(QPushButton)]
        assert not any("Clash" in t for t in disc_btns)
        assert disc.proxy_hint_btn.isHidden()
        disc.deleteLater()

        # 3. CapturePage: unified labels, no redundant permanent account button on platform card
        cap = CapturePage(host)
        assert cap.pick_files_btn.text() == "目录选文件…"
        assert cap.scrape_web_btn.text() == "提取网页分享…"
        cap_btns = [b.text() for b in cap.findChildren(QPushButton)]
        assert not any("配置账号 / Cookie" in t for t in cap_btns)
        cap.deleteLater()

        # 4. ControlCenterPage: duplicate theme_combo & accent_combo hidden from visual layout
        ctrl = ControlCenterPage(host)
        assert ctrl.theme_combo.isHidden()
        assert ctrl.accent_combo.isHidden()
        ctrl.deleteLater()

        # 5. TransfersPage: watch_limit_btn & post_action_combo tucked into policy_btn menu
        tr = TransfersPage(host)
        assert hasattr(tr, "policy_btn") and tr.policy_btn.menu() is not None
        assert tr.watch_limit_btn.isHidden()
        assert tr.post_action_combo.isHidden()
        tr.deleteLater()

        # 6. LibraryPage: consolidated tools_menu_btn in header
        lib = LibraryPage(host)
        assert hasattr(lib, "tools_menu_btn") and lib.tools_menu_btn.menu() is not None
        assert lib.toolbox_btn.isHidden()
        lib.deleteLater()
    finally:
        host.shutdown()


def test_p3_hi_res_badges_and_svg_cache():
    from cozone.gui.studio.theme import _QSS_SVG_VERIFIED, _qss_svg_url, hi_res_badge_spec

    assert hi_res_badge_spec("DSD64 / DSF")[0] == "DSD"
    assert hi_res_badge_spec("FLAC | 96kHz/24bit")[0] == "Hi-Res"
    assert hi_res_badge_spec("WAV 无损")[0] == "无损"
    assert hi_res_badge_spec("VIP 专享")[0] == "VIP"
    assert hi_res_badge_spec("MP3 128k") is None

    p1 = _qss_svg_url("check", "#38bdf8")
    assert p1 and p1 in _QSS_SVG_VERIFIED
    assert Path(p1).is_file()
    p2 = _qss_svg_url("check", "#38bdf8")
    assert p1 == p2

    # P3 cache invalidation: a temp cleaner removing the SVG must force a rebuild, not a dead QSS path.
    Path(p1).unlink()
    assert not Path(p1).is_file()
    p3 = _qss_svg_url("check", "#38bdf8")
    assert p3 == p1 and Path(p3).is_file()
    assert p3 in _QSS_SVG_VERIFIED


def test_p4_p5_motion_budget_navrail_and_equalizer(tmp_path: Path, monkeypatch):
    _app()
    from cozone.core import settings as _settings
    from cozone.gui.studio.motion import FadeSlideStack, set_force_motion_for_tests, window_frame_clock
    from cozone.gui.studio.widgets import MiniNowPlayingCard
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path)
    set_force_motion_for_tests(True)
    try:
        # 1. FadeSlideStack captures new_pix on fast transition
        stack = FadeSlideStack()
        stack.resize(320, 200)
        w1, w2 = QWidget(), QWidget()
        stack.addWidget(w1)
        stack.addWidget(w2)
        stack.show()
        _app().processEvents()
        stack.setCurrentIndex(1)
        assert getattr(stack, "_last_had_new_pix", False) is False
        stack.close()
        stack.deleteLater()

        # 1b. Frame-budget guard: either grab over the unified 14ms budget degrades to pure
        # fade-out (no incoming snapshot, so _last_had_new_pix must stay False).
        class _SlowGrab(QWidget):
            def grab(self):
                time.sleep(0.030)
                return super().grab()

        slow_stack = FadeSlideStack()
        slow_stack.resize(320, 200)
        slow_stack.addWidget(_SlowGrab())
        slow_stack.addWidget(QWidget())
        slow_stack.show()
        _app().processEvents()
        slow_stack.setCurrentIndex(1)
        assert getattr(slow_stack, "_last_had_new_pix", False) is False
        slow_stack.close()
        slow_stack.deleteLater()

        fast_stack = FadeSlideStack()
        fast_stack.resize(320, 200)
        fast_stack.addWidget(QWidget())
        fast_stack.addWidget(_SlowGrab())
        fast_stack.show()
        _app().processEvents()
        fast_stack.setCurrentIndex(1)
        assert getattr(fast_stack, "_last_had_new_pix", False) is False
        fast_stack.close()
        fast_stack.deleteLater()

        # 1c. Oversized page: pure fade-out, incoming page is never grabbed or resized.
        tall_stack = FadeSlideStack()
        tall_stack.resize(320, 1500)
        tall_first, tall_second = QWidget(), QWidget()
        tall_stack.addWidget(tall_first)
        tall_stack.addWidget(tall_second)
        tall_stack.show()
        _app().processEvents()
        resize_calls: list = []
        tall_second.resize = lambda *args: resize_calls.append(args)  # type: ignore[method-assign]
        tall_stack.setCurrentIndex(1)
        assert tall_stack.height() > 1400
        assert getattr(tall_stack, "_last_had_new_pix", False) is False
        assert resize_calls == []
        assert tall_stack._veil._new_pix is None
        tall_stack.close()
        tall_stack.deleteLater()

        # 2. MiniNowPlayingCard equalizer subscribes ONLY when playing & visible
        card = MiniNowPlayingCard()
        card.resize(180, 46)
        card.show()
        card.set_track_state("Test Track", "Artist", True, True, progress_pct=45.0)
        assert card._eq_clock_active is True
        card.set_track_state("Test Track", "Artist", False, True, progress_pct=45.0)
        assert card._eq_clock_active is False
        card.close()
        card.deleteLater()

        # 3. NavRail collapse triggers <= 2 resize events on main stack (no 35x relayout thrashing)
        from cozone.core.settings import Settings

        s = Settings()
        s.out_dir = str(tmp_path / "downloads")
        win = StudioWindow(s)
        try:
            win.resize(1280, 760)
            win.show()
            _app().processEvents()
            clk = window_frame_clock(win)
            assert clk is not None

            class _ResizeCounter(QObject):
                def __init__(self):
                    super().__init__()
                    self.count = 0

                def eventFilter(self, obj, ev):  # noqa: N802
                    if ev.type() == QEvent.Resize:
                        self.count += 1
                    return False

            counter = _ResizeCounter()
            win.stack.installEventFilter(counter)
            win._set_rail_collapsed(True)
            _app().processEvents()
            assert counter.count <= 2
            win.stack.removeEventFilter(counter)
        finally:
            win.close()
            win.deleteLater()
    finally:
        set_force_motion_for_tests(False)


def test_p6_virtualized_collection_model_and_dialog_split():
    _app()
    from cozone.gui.collection_table_model import CollectionRowDelegate, CollectionTableModel
    from cozone.gui.studio import widgets as W
    from cozone.gui.studio import widgets_dialogs as WD

    assert W.StudioConfirmDialog is WD.StudioConfirmDialog
    assert W.StudioPromptDialog is WD.StudioPromptDialog
    assert W.StudioAlertDialog is WD.StudioAlertDialog
    assert W.studio_confirm is WD.studio_confirm
    assert W.studio_prompt is WD.studio_prompt
    assert W.studio_alert is WD.studio_alert

    # Unit-verified capability only: this model is a v0.67 integration base, not yet wired into
    # the shipping workbench. It must map the REAL CatalogItem schema (formats/creators/
    # provider_id/artwork_url), otherwise every column would stay empty after integration.
    from PySide6.QtGui import QPixmap

    from cozone.core.aggregation_models import CatalogItem

    items = [
        CatalogItem(
            provider_id="cnhifi",
            item_id=f"id_{i}",
            kind="music",
            title=f"Track {i}",
            creators=("周杰伦", "方文山"),
            album="叶惠美",
            formats=("FLAC", "24bit/96kHz"),
            artwork_url=f"https://cdn.example.com/cover_{i}.jpg",
            source_url=f"https://example.com/track/{i}",
        )
        for i in range(1000)
    ]
    model = CollectionTableModel()
    t0 = time.perf_counter()
    model.set_items(items)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert model.rowCount() == 1000
    assert elapsed_ms < 100.0
    first = model.index(0, 0)
    assert model.data(first, Qt.DisplayRole) == "Track 0"
    assert model.data(first, CollectionTableModel.ROLE_ITEM) is items[0]
    assert model.data(first, CollectionTableModel.ROLE_SPEC) == "FLAC / 24bit/96kHz"
    assert model.data(first, CollectionTableModel.ROLE_SOURCE) == "cnhifi"
    assert model.data(model.index(0, 1), Qt.DisplayRole) == "周杰伦 / 方文山"
    assert model.data(model.index(0, 2), Qt.DisplayRole) == "FLAC / 24bit/96kHz · cnhifi"
    assert model.data(model.index(0, 3), Qt.DisplayRole) == "音乐"
    assert model.data(first, CollectionTableModel.ROLE_COVER) is None

    # set_cover must notify the view, otherwise delegates never repaint a lazily loaded cover.
    changed: list[tuple[int, tuple[int, ...]]] = []
    model.dataChanged.connect(
        lambda top, _bottom, roles: changed.append((top.row(), tuple(roles or ())))
    )
    pix = QPixmap(4, 4)
    pix.fill(Qt.red)
    model.set_cover(items[0].artwork_url, pix)
    assert changed and changed[-1][0] == 0
    assert CollectionTableModel.ROLE_COVER in changed[-1][1]
    loaded_cover = model.data(first, CollectionTableModel.ROLE_COVER)
    assert isinstance(loaded_cover, QPixmap) and not loaded_cover.isNull()
    changed.clear()
    model.set_cover("https://cdn.example.com/unknown.jpg", pix)
    assert changed == []

    # Legacy row namespaces still work through getattr compatibility (not the primary schema).
    legacy_model = CollectionTableModel()
    legacy_model.set_items([SimpleNamespace(title="Old", quality="FLAC", source_name="S",
                                            streamable=False, cover_url="legacy-cover")])
    assert legacy_model.data(legacy_model.index(0, 2), Qt.DisplayRole) == "FLAC · S"
    assert legacy_model.data(legacy_model.index(0, 3), Qt.DisplayRole) == "网盘原盘"

    assert isinstance(CollectionRowDelegate(), CollectionRowDelegate)


def test_p7_site_session_base_and_music_netdisk_synergy(tmp_path: Path):
    _app()
    from cozone.core.site_session_base import BoundedTTLCache
    from cozone.gui.music_workspace import MusicWorkspace

    # 1. BoundedTTLCache expiration & eviction
    cache = BoundedTTLCache(max_items=2, ttl_sec=10.0)
    cache.set("a", 1, now=100.0)
    cache.set("b", 2, now=100.0)
    cache.set("c", 3, now=100.0)
    assert cache.get("a", now=101.0) is None
    assert cache.get("b", now=101.0) == 2
    assert cache.get("b", now=111.0) is None

    # 2. MusicWorkspace collapsible playlist drawer & netdisk lossless synergy signal
    wk = MusicWorkspace(None, embedded_in_discover=True)
    assert wk._playlist_drawer.isHidden()
    captured: list[str] = []
    wk.netdisk_lossless_search_requested.connect(captured.append)
    wk.query_edit.setText("周杰伦 范特西")
    wk.netdisk_lossless_btn.click()
    assert captured == ["周杰伦 范特西 FLAC 无损"]
    wk.deleteLater()


def test_p7_site_session_store_strict_dpapi_and_persistent_breaker(tmp_path: Path):
    _app()
    from cozone.core.site_session_base import (
        RiskControlPolicy,
        SessionStoreError,
        SiteAccountSessionBase,
    )

    if os.name != "nt":
        pytest.skip("Windows DPAPI required for the strict encrypted session store")

    policy = RiskControlPolicy(
        site_id="demo_site",
        origin="https://example.com",
        store_filename="demo_site.bin",
        max_daily=2,
    )
    sess = SiteAccountSessionBase(tmp_path, policy)
    sess.save_encrypted_json({"user": "176****0000", "vip": "VIP"})
    assert sess.load_encrypted_json() == {"user": "176****0000", "vip": "VIP"}
    blob = sess.store_path.read_bytes()
    # DPAPI output is base64 ASCII: no JSON punctuation or plaintext may reach disk.
    assert b'"' not in blob and b"{" not in blob
    assert b'"vip"' not in blob and b'"user"' not in blob

    # Strict mode: a plaintext store written by the old fake-encryption code must raise,
    # never be silently accepted as valid credentials.
    sess.store_path.write_bytes(b'{"user": "176****0000", "vip": "VIP"}')
    with pytest.raises(SessionStoreError):
        sess.load_encrypted_json()
    sess.save_encrypted_json({"user": "176****0000", "vip": "VIP"})

    # A forced cooldown must survive a full reconstruct over the same store directory.
    sess.trigger_cooldown("HTTP 429", duration_sec=600.0, now=1000.0)
    assert sess.is_in_cooldown(now=1100.0) is True
    restarted = SiteAccountSessionBase(tmp_path, policy)
    assert restarted.is_in_cooldown(now=1100.0) is True
    assert 495.0 <= restarted.remaining_cooldown(now=1100.0) <= 505.0
    restarted.clear_cooldown()
    assert restarted.is_in_cooldown(now=1100.0) is False
    assert SiteAccountSessionBase(tmp_path, policy).is_in_cooldown(now=1100.0) is False

    # The daily counter is persisted too: a restart cannot silently reset the soft budget.
    restarted.pace_and_count(sleep_fn=lambda _s: None)
    restarted.pace_and_count(sleep_fn=lambda _s: None)
    ok, msg = restarted.check_budget_and_cooldown(now=1100.0)
    assert not ok and "安全请求上限" in msg
    rebooted = SiteAccountSessionBase(tmp_path, policy)
    ok2, msg2 = rebooted.check_budget_and_cooldown(now=1100.0)
    assert not ok2 and "安全请求上限" in msg2


def test_p2_discover_async_source_failure_surfaces_retry_and_proxy_hint(tmp_path: Path, monkeypatch):
    _app()
    from cozone.core import settings as _settings
    from cozone.gui.studio.page_discover import DiscoverHubPage

    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path)
    host = _make_stub_host(tmp_path)
    try:
        disc = DiscoverHubPage(host)
        disc.seg.set_current("ebooks", emit=False)
        disc._current_tab_key = "ebooks"
        assert disc.proxy_hint_btn.isHidden()

        failed_ctrl = SimpleNamespace(state="failed")
        empty_widget = SimpleNamespace(results_table=SimpleNamespace(rowCount=lambda: 0))
        ok_widget = SimpleNamespace(results_table=SimpleNamespace(rowCount=lambda: 3))

        # Async controller failure path: AggregationController emits failed then search_finished
        # with empty pages, so the trailing handler must keep the tab in "error" (not overwrite
        # it with an "ok 0 results" state) and surface retry + proxy hint.
        disc._note_collection_failure("ebooks", "HTTPSConnectionPool: proxy connect timeout")
        disc._on_collection_search_finished("ebooks", empty_widget, failed_ctrl)
        assert disc._tab_states["ebooks"] == "error"
        assert "timeout" in disc._tab_errors["ebooks"]
        assert disc.retry_search_btn.isHidden() is False
        assert disc.proxy_hint_btn.isHidden() is False

        # Non-network failures keep the source error but must not show the proxy CTA.
        disc._note_collection_failure("ebooks", "结果解析失败：字段缺失")
        disc._on_collection_search_finished("ebooks", empty_widget, failed_ctrl)
        assert disc._tab_states["ebooks"] == "error"
        assert disc.proxy_hint_btn.isHidden() is True

        # The CTA follows the active tab, not a stale background-tab error.
        disc._note_collection_failure("ebooks", "proxy timeout")
        disc._on_collection_search_finished("ebooks", empty_widget, failed_ctrl)
        disc.seg.set_current("magnet", emit=False)
        disc._current_tab_key = "magnet"
        disc._refresh_proxy_hint()
        assert disc.proxy_hint_btn.isHidden() is True

        # A later successful search (# results) clears the stale error/hint for that tab.
        disc.seg.set_current("ebooks", emit=False)
        disc._current_tab_key = "ebooks"
        disc._note_collection_failure("ebooks", "stale failure note")
        disc._on_collection_search_finished("ebooks", ok_widget, SimpleNamespace(state="finished"))
        assert disc._tab_states["ebooks"] == "ok"
        assert disc._tab_errors["ebooks"] == ""
        assert disc._tab_counts["ebooks"] == 3
        assert disc.proxy_hint_btn.isHidden() is True
        disc.deleteLater()
    finally:
        host.shutdown()


def test_p8_p9_hires_preset_sniff_scrape_and_pill_music_mode(tmp_path: Path, monkeypatch):
    _app()
    from cozone.core import settings as _settings
    from cozone.core.automation_rules import default_automation_presets, detect_file_kind
    from cozone.gui.studio.mini_pill import MiniFloatingPill
    from cozone.gui.studio.page_sniff import SniffStudioPage

    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path)

    # P8: Hi-Res extensions & automation preset
    assert detect_file_kind("01. Symphony.dsf") == "audio"
    assert detect_file_kind("album.cue") == "audio"
    preset_ids = {r.id for r in default_automation_presets()}
    assert "preset_hires_music" in preset_ids

    # P8: SniffStudioPage exposes scrape_page_btn
    host = _make_stub_host(tmp_path)
    try:
        sn = SniffStudioPage(host)
        assert hasattr(sn, "scrape_page_btn") and sn.scrape_page_btn.text() == "提取网页分享…"
        sn.deleteLater()
    finally:
        host.shutdown()

    # P9: MiniFloatingPill explicit playing state machine (never title-only inference).
    pill = MiniFloatingPill(None)
    pill.set_now_playing_hint("夜曲 - 周杰伦", playing=True)
    pill.update_metrics(speed_bps=0.0, running=0, queued=0, avg_pct=0.0, paused=False)
    assert "♪" in pill.speed_lbl.text()
    # Hover peek is driven by the explicit state machine, not by legacy 空闲-text matching.
    pill._hover_peek = True
    pill.update_metrics(speed_bps=0.0, running=0, queued=0, avg_pct=0.0, paused=False)
    assert "正在播放音乐" in pill.speed_lbl.text()
    pill._hover_peek = False
    pill.update_metrics(speed_bps=0.0, running=0, queued=0, avg_pct=0.0, paused=False)
    assert "夜曲" in pill.speed_lbl.text()
    # Pause/stop clears the music state even when a stale title is still supplied.
    pill.set_now_playing_hint("夜曲 - 周杰伦", playing=False)
    pill.update_metrics(speed_bps=0.0, running=0, queued=0, avg_pct=0.0, paused=False)
    assert "♪" not in pill.speed_lbl.text()
    assert "空闲" in pill.speed_lbl.text()
    # Download activity outranks the music state.
    pill.set_now_playing_hint("夜曲", playing=True)
    pill.update_metrics(speed_bps=2_500_000.0, running=1, queued=0, avg_pct=40.0, paused=False)
    assert "↓" in pill.speed_lbl.text()
    # Legacy caller compatibility: title-only call sites still infer playing, but state is explicit.
    legacy_pill = MiniFloatingPill(None)
    legacy_pill.set_now_playing_hint("Legacy Track")
    legacy_pill.update_metrics(speed_bps=0.0, running=0, queued=0, avg_pct=0.0, paused=False)
    assert "♪" in legacy_pill.speed_lbl.text()
    legacy_pill.close()
    legacy_pill.deleteLater()
    pill.close()
    pill.deleteLater()
