"""Offline Qt GUI tests for JavDB auth panel, cinema stage, player host & lazy WebEngine bridge."""
from __future__ import annotations

import importlib
import sys

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QRect, Qt
from PySide6.QtGui import QImage, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QStyleOptionViewItem,
    QWidget,
)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _cleanup_widget(widget: QWidget, qapp: QApplication) -> None:
    shutdown = getattr(widget, "shutdown", None)
    if callable(shutdown):
        shutdown()
    widget.close()
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _widget_text(widget: QWidget) -> str:
    if isinstance(widget, QLabel):
        return widget.text()
    parts = [lbl.text() for lbl in widget.findChildren(QLabel) if lbl.text()]
    if parts:
        return " ".join(parts)
    text_fn = getattr(widget, "text", None)
    return str(text_fn()) if callable(text_fn) else ""


def _select_proxy_mode(combo: QComboBox, mode: str) -> int:
    idx = combo.findData(mode)
    if idx < 0:
        aliases = {
            "global": ("global", "全局"),
            "direct": ("direct", "直连"),
            "custom": ("custom", "自定义"),
        }.get(mode, (mode,))
        for i in range(combo.count()):
            label = combo.itemText(i).lower()
            if any(token in label for token in aliases):
                idx = i
                break
    assert idx >= 0, f"Proxy mode {mode!r} not found in javdbProxyMode combo"
    combo.setCurrentIndex(idx)
    return idx


def test_auth_panel_required_controls_and_status_updates(qapp):
    from cozone.gui.studio.javdb_auth_panel import JavdbAuthPanel

    panel = JavdbAuthPanel()
    panel.show()
    qapp.processEvents()
    try:
        required_names = (
            "javdbHome",
            "javdbLoginAccount",
            "javdbLogout",
            "javdbProxyMode",
            "javdbProxyCustom",
            "javdbRefresh",
            "javdbStatus",
            "javdbExternal",
            "javdbSessionHint",
        )
        for name in required_names:
            assert panel.findChild(QWidget, name) is not None, f"Missing child objectName={name!r}"

        # J6 (Wave C)：登录/导入 Cookie 双按钮退役，登录入口换绑 javdbLoginAccount
        assert panel.findChild(QWidget, "javdbLogin") is None
        assert panel.findChild(QWidget, "javdbImportCookies") is None

        status = panel.findChild(QLabel, "javdbStatus")
        assert status is not None
        assert status.text() == "javdb.com"
        assert status.textFormat() == Qt.PlainText

        panel.set_status_text("同步完成 · <b>plain-only</b>")
        assert status.text() == "同步完成 · <b>plain-only</b>"
        assert status.textFormat() == Qt.PlainText

        panel.set_auth_state(True, "alice_demo")
        assert "alice_demo" in status.text()
        assert status.text() != "同步完成 · <b>plain-only</b>"
        assert status.textFormat() == Qt.PlainText

        events: list[str] = []
        panel.home_requested.connect(lambda: events.append("home"))
        panel.login_requested.connect(lambda: events.append("login"))
        panel.logout_requested.connect(lambda: events.append("logout"))
        panel.refresh_requested.connect(lambda: events.append("refresh"))
        panel.external_requested.connect(lambda: events.append("external"))

        panel.findChild(QPushButton, "javdbHome").click()
        panel.findChild(QPushButton, "javdbLoginAccount").click()
        panel.findChild(QPushButton, "javdbLogout").click()
        panel.findChild(QPushButton, "javdbRefresh").click()
        panel.findChild(QPushButton, "javdbExternal").click()
        assert events == ["home", "login", "logout", "refresh", "external"]

        panel.set_auth_state(False, "")
        assert "alice_demo" not in status.text()
        assert status.textFormat() == Qt.PlainText
    finally:
        _cleanup_widget(panel, qapp)


def test_auth_panel_proxy_mode_emits_signal_and_toggles_custom_input(qapp):
    from cozone.gui.studio.javdb_auth_panel import JavdbAuthPanel

    panel = JavdbAuthPanel()
    panel.show()
    qapp.processEvents()
    try:
        mode_combo = panel.findChild(QComboBox, "javdbProxyMode")
        custom_input = panel.findChild(QLineEdit, "javdbProxyCustom")
        assert mode_combo is not None
        assert custom_input is not None
        assert not custom_input.isVisible()

        proxy_events: list[tuple[str, str]] = []
        panel.proxy_changed.connect(lambda mode, custom: proxy_events.append((mode, custom)))

        _select_proxy_mode(mode_combo, "custom")
        qapp.processEvents()
        assert custom_input.isVisible()
        assert proxy_events and proxy_events[-1][0] == "custom"

        custom_input.setText("http://127.0.0.1:7890")
        custom_input.editingFinished.emit()
        qapp.processEvents()

        _select_proxy_mode(mode_combo, "direct")
        qapp.processEvents()
        assert not custom_input.isVisible()
        assert proxy_events[-1][0] == "direct"

        _select_proxy_mode(mode_combo, "custom")
        qapp.processEvents()
        assert custom_input.isVisible()
        assert proxy_events[-1] == ("custom", "http://127.0.0.1:7890")

        _select_proxy_mode(mode_combo, "global")
        qapp.processEvents()
        assert not custom_input.isVisible()
        assert proxy_events[-1][0] == "global"
    finally:
        _cleanup_widget(panel, qapp)


def test_cinema_stage_mounts_grid_ram_only_cache_and_local_rating_delegate(qapp, tmp_path, monkeypatch):
    from cozone.core import cinema_metadata, settings
    from cozone.core.cinema_models import CinemaItem
    from cozone.gui.studio import cinema_poster_wall
    from cozone.gui.studio.cinema_poster_wall import _AutoHeightPosterListView, _CinemaGridModel
    from cozone.gui.studio.javdb_cinema_stage import JavdbCinemaStage, _JavdbPosterDelegate

    monkeypatch.setattr(settings, "app_dir", lambda: tmp_path)

    def _forbid_metadata_lookup(*_args, **_kwargs):
        raise AssertionError("resolve_rating_badge must never be called by _JavdbPosterDelegate")

    monkeypatch.setattr(cinema_metadata, "resolve_rating_badge", _forbid_metadata_lookup)
    monkeypatch.setattr(cinema_poster_wall, "resolve_rating_badge", _forbid_metadata_lookup)

    stage = JavdbCinemaStage()
    stage.show()
    qapp.processEvents()
    try:
        grid = stage.findChild(_AutoHeightPosterListView, "javdbPosterGrid")
        assert isinstance(grid, _AutoHeightPosterListView)
        model = grid.model()
        assert isinstance(model, _CinemaGridModel)
        delegate = grid.itemDelegate()
        assert isinstance(delegate, _JavdbPosterDelegate)

        for name in (
            "javdbSearchInput",
            "javdbPosterGrid",
            "javdbStageBanner",
            "javdbPrevPage",
            "javdbNextPage",
        ):
            assert stage.findChild(QWidget, name) is not None, f"Missing child objectName={name!r}"
        # v0.90: playback controls moved to the detail panel and the player window
        for name in ("javdbDetailBar", "javdbPlayFull", "javdbPlayPreview"):
            assert stage.findChild(QWidget, name) is None, f"{name!r} must not exist on the wall"

        # Strictly RAM-only poster cache: _disk is None and zero files written to disk
        assert stage._poster_cache._disk is None
        pix = QPixmap(32, 48)
        pix.fill(Qt.black)
        poster_url = "https://c0.jdbstatic.com/covers/demo-ram-only.jpg"
        stage._poster_cache.put(poster_url, pix, raw_bytes=b"\x89PNG\r\n\x1a\nfake-bytes")
        assert stage._poster_cache.get(poster_url) is not None
        assert stage._poster_cache._disk_path(poster_url) is None
        assert list(tmp_path.rglob("*")) == []

        # Local rating extraction from item.remarks without calling resolve_rating_badge
        scored_item = CinemaItem(
            key="javdb:ABC01",
            title="ABC-001 Local Score Fixture",
            source_id="javdb",
            source_name="JavDB",
            remarks="★ 4.5分 · 123人",
        )
        rating = delegate._resolve_rating(scored_item)
        assert rating != ""
        assert float(rating) == pytest.approx(4.5)

        unscored_item = CinemaItem(
            key="javdb:ABC02",
            title="肖申克的救赎",
            source_id="javdb",
            source_name="JavDB",
            remarks="2026-11-29",
        )
        assert delegate._resolve_rating(unscored_item) == ""

        # Painting a card also never triggers resolve_rating_badge or disk writes
        model.set_items([scored_item, unscored_item])
        canvas = QImage(200, 320, QImage.Format_ARGB32)
        canvas.fill(Qt.black)
        painter = QPainter(canvas)
        try:
            opt = QStyleOptionViewItem()
            opt.rect = QRect(0, 0, 180, 294)
            delegate.paint(painter, opt, model.index(0, 0))
            delegate.paint(painter, opt, model.index(1, 0))
        finally:
            painter.end()
        assert list(tmp_path.rglob("*")) == []

        # shutdown() clears RAM poster cache cleanly
        stage.shutdown()
        assert stage._poster_cache.get(poster_url) is None
        assert len(stage._poster_cache._data) == 0
        assert list(tmp_path.rglob("*")) == []
    finally:
        _cleanup_widget(stage, qapp)


def test_cinema_stage_catalog_region_block_and_ok_items(qapp):
    from cozone.core.cinema_models import CinemaItem
    from cozone.core.javdb_models import JavdbCatalogResult, JavdbPageState, state_label
    from cozone.gui.studio.cinema_poster_wall import _AutoHeightPosterListView, _CinemaGridModel
    from cozone.gui.studio.javdb_cinema_stage import JavdbCinemaStage

    stage = JavdbCinemaStage()
    stage.show()
    qapp.processEvents()
    try:
        grid = stage.findChild(_AutoHeightPosterListView, "javdbPosterGrid")
        banner = stage.findChild(QWidget, "javdbStageBanner")
        assert grid is not None and banner is not None
        model = grid.model()
        assert isinstance(model, _CinemaGridModel)

        blocked = JavdbCatalogResult(
            state=JavdbPageState.REGION_BLOCKED,
            items=(),
            message=state_label(JavdbPageState.REGION_BLOCKED),
        )
        stage.apply_catalog_result(blocked)
        qapp.processEvents()

        assert banner.isVisible()
        banner_text = _widget_text(banner)
        assert ("地区" in banner_text) or ("限制" in banner_text)
        assert model.rowCount() == 0

        items = (
            CinemaItem(
                key="javdb:AbC12",
                title="ABC-012 Demo One",
                source_id="javdb",
                source_name="JavDB",
                remarks="★ 4.6分",
                detail_url="https://javdb.com/v/AbC12",
            ),
            CinemaItem(
                key="javdb:DeF34",
                title="DEF-034 Demo Two",
                source_id="javdb",
                source_name="JavDB",
                remarks="★ 4.2分",
                detail_url="https://javdb.com/v/DeF34",
            ),
        )
        stage.apply_catalog_result(
            JavdbCatalogResult(
                state=JavdbPageState.OK,
                items=items,
                authenticated=True,
                account_hint="member1",
                has_next_page=True,
            )
        )
        qapp.processEvents()

        assert model.rowCount() == 2
        assert [it.key for it in model.all_items()] == ["javdb:AbC12", "javdb:DeF34"]

        # Re-applying REGION_BLOCKED clears populated rows and restores geo-block banner
        stage.apply_catalog_result(blocked)
        qapp.processEvents()
        assert banner.isVisible()
        assert model.rowCount() == 0
    finally:
        _cleanup_widget(stage, qapp)


def test_cinema_stage_detail_distinguishes_preview_only_vs_full_stream(qapp):
    from cozone.core.cinema_models import CinemaItem
    from cozone.core.javdb_models import (
        JavdbDetailResult,
        JavdbPageState,
        JavdbStreamCandidate,
        candidates_to_routes,
    )
    from cozone.gui.studio.javdb_cinema_stage import JavdbCinemaStage

    stage = JavdbCinemaStage()
    stage.show()
    qapp.processEvents()
    try:
        preview_cand = JavdbStreamCandidate(
            url="https://cdn.example/preview/demo.mp4",
            label="预告片",
            kind="preview",
            mime="video/mp4",
            quality="预告",
        )
        preview_item = CinemaItem(
            key="javdb:Prev1",
            title="PREV-001 Trailer Only",
            source_id="javdb",
            source_name="JavDB",
            detail_url="https://javdb.com/v/Prev1",
            routes=candidates_to_routes([preview_cand], include_preview=True),
        )
        stage.apply_detail_result(
            JavdbDetailResult(
                state=JavdbPageState.NO_ONLINE_SOURCE,
                item=preview_item,
                streams=(preview_cand,),
                has_full_stream=False,
                has_preview_only=True,
                message="仅发现预告片，暂无正片在线源",
            )
        )
        qapp.processEvents()

        assert stage.detail_has_full is False
        assert stage.detail_has_preview is True
        assert stage._selected_item.key == "javdb:Prev1"

        full_cand = JavdbStreamCandidate(
            url="https://cdn.example/stream/full.m3u8",
            label="正片 HLS",
            kind="full",
            mime="application/vnd.apple.mpegurl",
            quality="1080P",
        )
        full_item = CinemaItem(
            key="javdb:Full1",
            title="FULL-001 Authenticated Stream",
            source_id="javdb",
            source_name="JavDB",
            detail_url="https://javdb.com/v/Full1",
            routes=candidates_to_routes([full_cand, preview_cand], include_preview=True),
        )
        stage.apply_detail_result(
            JavdbDetailResult(
                state=JavdbPageState.OK,
                item=full_item,
                streams=(full_cand, preview_cand),
                has_full_stream=True,
                has_preview_only=False,
            )
        )
        qapp.processEvents()

        assert stage.detail_has_full is True
        assert stage.detail_has_preview is True
        assert stage._selected_item.key == "javdb:Full1"
    finally:
        _cleanup_widget(stage, qapp)


def test_player_host_isolation_drm_classification_evidence_and_shutdown(qapp, tmp_path, monkeypatch):
    from cozone.core import settings
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget
    from cozone.gui.studio.javdb_player_host import JavdbPlayerHost, PlaybackEvidenceSnapshot

    monkeypatch.setattr(settings, "app_dir", lambda: tmp_path)

    active_proxy = ["http://127.0.0.1:7890"]
    host = JavdbPlayerHost(lambda: active_proxy[0])
    try:
        assert isinstance(host.player, CinemaPlayerWidget)
        assert host.player._prefs_dir is None
        assert host.player._host.s.proxy_for("sites") == "http://127.0.0.1:7890"

        active_proxy[0] = "socks5://127.0.0.1:1080"
        assert host.player._host.s.proxy_for("sites") == "socks5://127.0.0.1:1080"

        active_proxy[0] = ""
        assert host.player._host.s.proxy_for("sites") == ""

        classified: list[tuple[str, str]] = []
        host.playback_error_classified.connect(lambda code, msg: classified.append((code, msg)))

        raw_err = (
            "HTTP 422 Widevine DRM rejected manifest "
            "https://cdn.example/video.m3u8?token=SECRET_TOK_98765 "
            "Cookie: _jdb_session=SUPER_SECRET_SESSION"
        )
        host.player.playback_failed.emit(raw_err)
        qapp.processEvents()

        assert len(classified) == 1
        err_code, err_msg = classified[0]
        assert err_code == "unsupported_drm_or_codec"
        assert "SECRET_TOK_98765" not in err_msg
        assert "SUPER_SECRET_SESSION" not in err_msg

        snap = host.evidence_snapshot()
        assert isinstance(snap, PlaybackEvidenceSnapshot)
        assert snap.media_backend == "ffmpeg"
        assert snap.started is False
        assert snap.first_frame_observed is False
        assert "SECRET_TOK_98765" not in snap.last_error
        assert "SUPER_SECRET_SESSION" not in snap.last_error

        bound_port = host.player._proxy.start()
        assert bound_port > 0
        assert host.player._proxy.port == bound_port
        host.shutdown()
        assert host.player._proxy.port == 0
    finally:
        _cleanup_widget(host, qapp)


def test_web_bridge_lazy_import_and_degradation_without_webengine(qapp, monkeypatch):
    monkeypatch.delitem(sys.modules, "cozone.gui.studio.javdb_web_bridge", raising=False)
    monkeypatch.setitem(sys.modules, "PySide6.QtWebEngineCore", None)

    mod = importlib.import_module("cozone.gui.studio.javdb_web_bridge")
    assert mod.webengine_available() is False

    from cozone.core.javdb_session import JavdbSessionStore

    session_store = JavdbSessionStore()
    bridge = mod.JavdbWebBridge(session_store)
    try:
        assert bridge.is_available is False
        assert bridge.view_widget() is None
        assert bridge.page_action("back") is None
        bridge.open_login()
        bridge.open_home()
        bridge.open_url("https://javdb.com/")
        bridge.request_html(1)
    finally:
        bridge.shutdown()


def test_player_host_collapsible_stage_lifecycle_and_proxy_teardown(qapp, tmp_path, monkeypatch):
    from cozone.core import settings
    from cozone.core.cinema_models import CinemaItem
    from cozone.core.javdb_models import JavdbStreamCandidate
    from cozone.gui.studio.javdb_player_host import JavdbPlayerHost

    monkeypatch.setattr(settings, "app_dir", lambda: tmp_path)

    host = JavdbPlayerHost(lambda: "")
    host.show()
    qapp.processEvents()
    try:
        # 1. Starts collapsed to eliminate idle black box
        assert not host.is_expanded
        assert host.maximumHeight() <= 44
        assert host._compact_bar.isVisible()
        assert not host._theater_container.isVisible()

        expanded_events: list[bool] = []
        host.stage_expanded_changed.connect(expanded_events.append)

        # Idempotent collapse when already collapsed emits nothing
        host.collapse_stage()
        assert expanded_events == []

        # Stub underlying QtMultimedia play_episode so test remains strictly offline
        play_calls: list[tuple[object, object, object]] = []

        def _fake_play_episode(item, route, episode, *, resume_ms=0, headers=None):
            play_calls.append((item, route, episode))
            return True

        monkeypatch.setattr(host.player, "play_episode", _fake_play_episode)

        item = CinemaItem(
            key="javdb:Stage77",
            title="ABC-777 Collapsible Stage Fixture",
            source_id="javdb",
            source_name="JavDB",
            detail_url="https://javdb.com/v/Stage77",
        )
        cand = JavdbStreamCandidate(
            url="https://cdn.example/hls/stage77.m3u8",
            label="正片 1080P",
            kind="full",
            mime="application/vnd.apple.mpegurl",
            quality="1080P",
        )

        # 2. play_candidate(...) auto-expands and emits stage_expanded_changed(True)
        started = host.play_candidate(item, cand)
        qapp.processEvents()
        assert started is True
        assert len(play_calls) == 1
        assert host.is_expanded is True
        assert expanded_events == [True]
        assert host.maximumHeight() > 44
        assert host._theater_container.isVisible()
        assert not host._compact_bar.isVisible()
        assert "ABC-777" in host.now_playing_lbl.text()

        # 3. collapse_stage() collapses cleanly back and emits stage_expanded_changed(False)
        host.collapse_stage()
        qapp.processEvents()
        assert not host.is_expanded
        assert host.maximumHeight() <= 44
        assert expanded_events == [True, False]
        assert host._compact_bar.isVisible()
        assert not host._theater_container.isVisible()

        # Compact/header buttons toggle expand/collapse cleanly
        host._expand_btn.click()
        qapp.processEvents()
        assert host.is_expanded is True
        assert expanded_events == [True, False, True]
        host._collapse_btn.click()
        qapp.processEvents()
        assert not host.is_expanded
        assert expanded_events == [True, False, True, False]

        # 4. stop_playback() and shutdown() both tear down the local HLS proxy cleanly
        bound_port = host.player._proxy.start()
        assert bound_port > 0
        assert host.player._proxy.port == bound_port
        host.stop_playback()
        assert host.player._proxy.port == 0
        assert host.status_badge.text() == "待机"

        rebound_port = host.player._proxy.start()
        assert rebound_port > 0
        host.shutdown()
        assert host.player._proxy.port == 0
    finally:
        _cleanup_widget(host, qapp)


def test_cinema_stage_empty_state_ctas_poster_wall_switch_and_stale_generation_guard(qapp):
    from cozone.core.cinema_models import CinemaItem
    from cozone.core.javdb_models import JavdbCatalogResult, JavdbPageState, state_label
    from cozone.gui.studio.javdb_cinema_stage import JavdbCinemaStage

    stage = JavdbCinemaStage()
    stage.show()
    qapp.processEvents()
    try:
        assert stage.stage_body_stack.currentWidget() is stage.empty_state

        login_clicks: list[bool] = []
        retry_clicks: list[bool] = []
        stage.login_requested.connect(lambda: login_clicks.append(True))
        stage.retry_requested.connect(lambda: retry_clicks.append(True))

        # 1. Unauthenticated -> EmptyState with login primary CTA + retry secondary CTA
        gen1 = stage.next_request_generation()
        assert stage._req_gen == gen1
        applied_unauth = stage.apply_catalog_result(
            JavdbCatalogResult(
                state=JavdbPageState.UNAUTHENTICATED,
                items=(),
                message=state_label(JavdbPageState.UNAUTHENTICATED),
            ),
            generation=gen1,
        )
        qapp.processEvents()
        assert applied_unauth is True
        assert stage.stage_body_stack.currentWidget() is stage.empty_state
        assert stage.empty_state.action_btn is not None
        assert stage.empty_state.secondary_btn is not None
        stage.empty_state.action_btn.click()
        stage.empty_state.secondary_btn.click()
        assert len(login_clicks) == 1
        assert len(retry_clicks) == 1

        # 2. Region-blocked -> EmptyState with login + retry CTAs
        gen2 = stage.next_request_generation()
        applied_blocked = stage.apply_catalog_result(
            JavdbCatalogResult(
                state=JavdbPageState.REGION_BLOCKED,
                items=(),
                message=state_label(JavdbPageState.REGION_BLOCKED),
            ),
            generation=gen2,
        )
        qapp.processEvents()
        assert applied_blocked is True
        assert stage.stage_body_stack.currentWidget() is stage.empty_state
        stage.empty_state.action_btn.click()
        stage.empty_state.secondary_btn.click()
        assert len(login_clicks) == 2
        assert len(retry_clicks) == 2

        # 3. Empty OK catalog -> EmptyState with retry primary CTA
        gen3 = stage.next_request_generation()
        applied_empty = stage.apply_catalog_result(
            JavdbCatalogResult(state=JavdbPageState.OK, items=(), message=""),
            generation=gen3,
        )
        qapp.processEvents()
        assert applied_empty is True
        assert stage.stage_body_stack.currentWidget() is stage.empty_state
        stage.empty_state.action_btn.click()
        assert len(login_clicks) == 2
        assert len(retry_clicks) == 3

        # 4. Non-empty OK catalog switches stack to poster wall
        gen4 = stage.next_request_generation()
        items = (
            CinemaItem(
                key="javdb:Wall1",
                title="WALL-001 Poster Wall Item",
                source_id="javdb",
                source_name="JavDB",
                remarks="★ 4.7分",
                detail_url="https://javdb.com/v/Wall1",
            ),
            CinemaItem(
                key="javdb:Wall2",
                title="WALL-002 Poster Wall Item",
                source_id="javdb",
                source_name="JavDB",
                remarks="★ 4.3分",
                detail_url="https://javdb.com/v/Wall2",
            ),
        )
        applied_ok = stage.apply_catalog_result(
            JavdbCatalogResult(
                state=JavdbPageState.OK,
                items=items,
                authenticated=True,
                has_next_page=True,
            ),
            page=2,
            generation=gen4,
        )
        qapp.processEvents()
        assert applied_ok is True
        assert stage.stage_body_stack.currentWidget() is not stage.empty_state
        assert stage.stage_body_stack.currentIndex() == 1
        assert stage.grid_view.isVisible()
        assert stage.grid_model.rowCount() == 2
        assert stage.page_lbl.text() == "第 2 页"

        # 5. Stale catalog response with old_gen != stage._req_gen is dropped cleanly
        old_gen = gen3
        assert old_gen != stage._req_gen
        assert stage.is_current_generation(old_gen) is False
        assert stage.is_current_generation(gen4) is True
        dropped = stage.apply_catalog_result(
            JavdbCatalogResult(
                state=JavdbPageState.REGION_BLOCKED,
                items=(),
                message="stale region block",
            ),
            generation=old_gen,
        )
        qapp.processEvents()
        assert dropped is False
        assert stage.stage_body_stack.currentIndex() == 1
        assert stage.grid_model.rowCount() == 2
    finally:
        _cleanup_widget(stage, qapp)


def test_auth_panel_canonical_redaction_badge_and_32px_studio_controls(qapp):
    from cozone.core.javdb_models import JavdbPageState, access_state_ui_spec
    from cozone.core.javdb_session import redact_sensitive_text as canonical_redact
    from cozone.gui.studio import javdb_auth_panel
    from cozone.gui.studio.javdb_auth_panel import JavdbAuthPanel
    from cozone.gui.studio.widgets import StatusBadge

    # Canonical redaction single source of truth; zero duplicated local regex patterns
    assert javdb_auth_panel.redact_sensitive_text is canonical_redact
    assert not any(name.startswith("_SENSITIVE_") for name in vars(javdb_auth_panel))
    for forbidden_attr in (
        "_HEADER_SECRET_RE",
        "_INLINE_COOKIE_RE",
        "_QUERY_SECRET_RE",
        "_URL_CRED_RE",
        "_redact_text",
    ):
        assert not hasattr(javdb_auth_panel, forbidden_attr), f"Duplicated local helper remains: {forbidden_attr}"

    panel = JavdbAuthPanel()
    panel.resize(1024, 60)
    panel.show()
    qapp.processEvents()
    try:
        # Exposes StatusBadge and unified 32px interactive controls
        assert isinstance(panel.status_badge, StatusBadge)
        assert panel.findChild(StatusBadge, "javdbStatusBadge") is panel.status_badge
        for ctrl in (
            panel.login_account_btn,
            panel.logout_btn,
            panel.proxy_mode_combo,
            panel.home_btn,
            panel.refresh_btn,
            panel.external_btn,
        ):
            assert ctrl.height() == 32, f"Expected 32px height for {ctrl.objectName()}, got {ctrl.height()}"
        assert panel.home_btn.width() == 32
        assert panel.external_btn.width() == 32

        _select_proxy_mode(panel.proxy_mode_combo, "custom")
        qapp.processEvents()
        assert panel._proxy_custom_box.isVisible()
        assert panel._proxy_custom_box.height() == 32

        # Redacts secrets across status, access-state, auth-hint, and busy messages
        panel.set_status_text(
            "Cookie: _jdb_session=SUPER_SECRET_123 "
            "Authorization: Bearer BEARER_TOK_999 "
            "https://cdn.example/play.m3u8?token=QUERY_TOK_777 "
            "https://alice:pwSecret@proxy.example:8080"
        )
        status_text = panel.status_label.text()
        assert panel.status_label.textFormat() == Qt.PlainText
        for secret in ("SUPER_SECRET_123", "BEARER_TOK_999", "QUERY_TOK_777", "pwSecret"):
            assert secret not in status_text
        assert "[REDACTED]" in status_text

        expected_label, expected_tone, _icon, _sub = access_state_ui_spec(JavdbPageState.REGION_BLOCKED)
        panel.set_access_state(
            JavdbPageState.REGION_BLOCKED,
            "blocked Cookie: _jdb_session=STATE_SECRET_42",
        )
        assert panel.status_badge.text() == expected_label
        assert panel.status_badge._role == expected_tone
        assert "STATE_SECRET_42" not in panel.status_label.text()

        panel.set_auth_state(True, "alice?token=HINT_SECRET_88")
        assert "HINT_SECRET_88" not in panel.status_label.text()
        assert panel.status_badge.text() == "已登录"

        panel.set_busy(True, "同步中 https://u:passSecret9@127.0.0.1:7890")
        assert "passSecret9" not in panel.status_label.text()
        assert not panel.refresh_btn.isEnabled()
        panel.set_busy(False)
        assert panel.refresh_btn.isEnabled()
    finally:
        _cleanup_widget(panel, qapp)


def test_web_bridge_lite_empty_state_ctas_and_signals(qapp, monkeypatch):
    monkeypatch.delitem(sys.modules, "cozone.gui.studio.javdb_web_bridge", raising=False)
    monkeypatch.setitem(sys.modules, "PySide6.QtWebEngineCore", None)

    mod = importlib.import_module("cozone.gui.studio.javdb_web_bridge")
    from cozone.core.javdb_session import JavdbSessionStore
    from cozone.gui.studio.widgets import EmptyState

    bridge = mod.JavdbWebBridge(JavdbSessionStore())
    bridge.show()
    qapp.processEvents()
    try:
        assert bridge.is_available is False
        assert bridge.toolbar_widget() is None
        assert bridge.latest_media_url() is None
        assert isinstance(bridge.lite_empty_state, EmptyState)
        assert "精简版无内置浏览器" in bridge.lite_empty_state.title_lbl.text()

        events: list[str] = []
        bridge.import_cookies_requested.connect(lambda: events.append("import"))
        bridge.open_external_requested.connect(lambda: events.append("external"))

        assert bridge.lite_empty_state.action_btn is not None
        assert bridge.lite_empty_state.secondary_btn is not None
        assert bridge.lite_empty_state.action_btn.height() == 32
        assert bridge.lite_empty_state.secondary_btn.height() == 32

        bridge.lite_empty_state.action_btn.click()
        bridge.lite_empty_state.secondary_btn.click()
        assert events == ["import", "external"]
    finally:
        _cleanup_widget(bridge, qapp)


def test_web_bridge_studio_toolbar_handoff_and_address_guard(qapp, monkeypatch):
    engine = pytest.importorskip("PySide6.QtWebEngineWidgets")
    loaded: list[str] = []
    monkeypatch.setattr(engine.QWebEngineView, "load", lambda _self, url: loaded.append(url.toString()))

    from cozone.core.javdb_session import JavdbSessionStore
    from cozone.gui.studio.javdb_web_bridge import JavdbWebBridge

    bridge = JavdbWebBridge(JavdbSessionStore())
    bridge.show()
    qapp.processEvents()
    try:
        assert bridge.is_available is True
        assert bridge.toolbar_widget() is bridge.toolbar
        assert bridge.toolbar is not None

        for nav_btn in (bridge.back_btn, bridge.forward_btn, bridge.reload_btn, bridge.home_btn):
            assert nav_btn is not None
            assert nav_btn.width() == 32 and nav_btn.height() == 32
        assert bridge.address_box is not None and bridge.address_box.height() == 32
        assert bridge.sync_btn is not None and bridge.sync_btn.height() == 32
        assert bridge.handoff_btn is not None and bridge.handoff_btn.height() == 32
        assert not bridge.handoff_btn.isEnabled()

        sync_hits: list[bool] = []
        handoff_hits: list[tuple[str, bool]] = []
        bridge.sync_requested.connect(lambda: sync_hits.append(True))
        bridge.media_handoff_requested.connect(lambda url, is_prev: handoff_hits.append((url, is_prev)))

        bridge.sync_btn.click()
        assert sync_hits == [True]

        # Observing a preview stream enables handoff; observing a full stream supersedes preview
        bridge.media_url_observed.emit("https://cdn.example/video/preview.mp4", True)
        qapp.processEvents()
        assert bridge.handoff_btn.isEnabled()
        assert bridge.latest_media_url() == ("https://cdn.example/video/preview.mp4", True)

        bridge.media_url_observed.emit("https://cdn.example/video/full.m3u8", False)
        qapp.processEvents()
        assert bridge.latest_media_url() == ("https://cdn.example/video/full.m3u8", False)
        bridge.handoff_btn.click()
        assert handoff_hits == [("https://cdn.example/video/full.m3u8", False)]

        # Address bar rejects non-official domains and allows official javdb.com paths
        assert bridge.url_input is not None
        bridge.url_input.setText("https://outside.example/phish")
        bridge.url_input.returnPressed.emit()
        assert loaded == []

        bridge.url_input.setText("https://javdb.com/v/AbC12?token=SECRET_URL_TOK")
        bridge.url_input.returnPressed.emit()
        assert len(loaded) == 1
        assert "SECRET_URL_TOK" not in bridge.url_input.text()
    finally:
        _cleanup_widget(bridge, qapp)


def test_workspace_section_page_layout_collapsed_player_and_cleanup(qapp, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QTabWidget

    from cozone.core import settings
    from cozone.gui.studio.javdb_workspace import JavdbSectionPage, _mount_javdb_section

    monkeypatch.setattr(settings, "app_dir", lambda: tmp_path)
    try:
        from PySide6 import QtWebEngineWidgets

        monkeypatch.setattr(QtWebEngineWidgets.QWebEngineView, "load", lambda *_args, **_kwargs: None)
    except (ImportError, OSError):
        pass

    # J1: 顶层 Dialog 壳退役 —— 板块页经模块级 factory 接缝直构（无 portal 时 host=None）
    page = _mount_javdb_section(None)
    assert isinstance(page, JavdbSectionPage)
    page.show()
    qapp.processEvents()
    try:
        # 1. J1/J6: section page replaces the retired Dialog shell & mode machinery
        assert page.objectName() == "dbJavdbSection"
        assert page.findChild(QTabWidget, "javdbModeTabs") is None
        assert page.findChild(QWidget, "javdbModeBar") is None
        assert page.findChild(QWidget, "javdbTakeoverBar") is None
        ctrl = page._controller
        assert ctrl.surface is page  # J2: explicit surface host

        # 2. J6 login rebind: javdbLoginAccount present, retired buttons absent
        assert page.findChild(QPushButton, "javdbLoginAccount") is not None
        assert page.findChild(QPushButton, "javdbLogin") is None
        assert page.findChild(QPushButton, "javdbImportCookies") is None

        # 3. v0.90: the player lives in its own top-level window, hidden until something plays
        assert page.player_host.window() is page.player_window
        assert page.player_window.isWindow()
        assert not page.player_window.isVisible()
        assert page.player_host not in page.findChildren(QWidget)

        # 4. Deterministic cleanup on page.shutdown() (proxy, session, poster cache & child shutdowns)
        page.session_store.set_cookie(name="_jdb_session", value="dialog-close-token", domain="javdb.com")
        assert page.session_store.has_session_cookie()

        pix = QPixmap(16, 16)
        pix.fill(Qt.black)
        page.cinema_stage._poster_cache.put("https://c0.jdbstatic.com/covers/dialog-close.jpg", pix)
        assert len(page.cinema_stage._poster_cache._data) == 1

        bound_port = page.player_host.player._proxy.start()
        assert bound_port > 0

        teardown_calls: list[str] = []
        orig_auth_shutdown = page.auth_panel.shutdown
        orig_transport_close = page.transport.close

        def _spy_auth_shutdown() -> None:
            teardown_calls.append("auth")
            orig_auth_shutdown()

        def _spy_transport_close() -> None:
            teardown_calls.append("transport")
            orig_transport_close()

        monkeypatch.setattr(page.auth_panel, "shutdown", _spy_auth_shutdown)
        monkeypatch.setattr(page.transport, "close", _spy_transport_close)

        page.shutdown()  # J5: page.shutdown() → controller.shutdown()
        qapp.processEvents()
        page.shutdown()  # idempotent second call (db_section protocol guard)
        qapp.processEvents()

        assert page._controller._closed is True
        assert page.player_host._shut is True
        assert page.cinema_stage._shut is True
        assert page.web_bridge._shut is True
        assert teardown_calls.count("auth") == 1
        assert teardown_calls.count("transport") == 1
        assert page.player_host.player._proxy.port == 0
        assert not page.session_store.has_session_cookie()
        assert len(page.cinema_stage._poster_cache._data) == 0
    finally:
        page.player_host.player._proxy.stop()
        page.close()
        page.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


# ------------------------------------------------------------------ v0.90: narrow wall, current title, anchor


def _wall_items(count=48):
    from cozone.core.cinema_models import CinemaItem

    return tuple(
        CinemaItem(key=f"javdb:m{i}", title=f"ABC-{i:03d} 示例", source_id="javdb", source_name="JavDB",
                   vod_id=f"m{i}", detail_url=f"https://javdb.com/v/m{i}")
        for i in range(count)
    )


def _ok_page(count=48, **kw):
    from cozone.core.javdb_models import JavdbCatalogResult, JavdbPageState

    return JavdbCatalogResult(state=JavdbPageState.OK, items=_wall_items(count), **kw)


def _settle(qapp, seconds=0.25):
    import time

    end = time.monotonic() + seconds
    while time.monotonic() < end:
        qapp.processEvents()
        time.sleep(0.005)


@pytest.fixture
def wall(qapp):
    from cozone.gui.studio.javdb_cinema_stage import JavdbCinemaStage

    stage = JavdbCinemaStage()
    stage.resize(1260, 700)
    stage.show()
    stage.apply_catalog_result(_ok_page(has_next_page=True))
    _settle(qapp)
    yield stage
    _cleanup_widget(stage, qapp)


def _assert_children_fit(root):
    """Every visible control lies inside each of its ancestors (scroll contents excepted)."""
    from PySide6.QtWidgets import QAbstractScrollArea

    for child in root.findChildren(QWidget):
        if not child.isVisible() or child.width() == 0:
            continue
        node = child
        while node is not root:
            parent = node.parentWidget()
            if isinstance(parent, QAbstractScrollArea) or isinstance(node.parentWidget().parentWidget(), QAbstractScrollArea):
                break
            assert node.geometry().left() >= 0 and node.geometry().right() <= parent.width(), (
                f"{node.objectName() or type(node).__name__} {node.geometry()} outside "
                f"{parent.objectName() or type(parent).__name__} width {parent.width()}"
            )
            node = parent


def _row_top(stage, row):
    return stage._row_rect_in_content(row).top() - stage._scroll.verticalScrollBar().value()


def _columns(stage):
    top = stage._row_rect_in_content(0).top()
    return sum(1 for r in range(stage.grid_model.rowCount()) if stage._row_rect_in_content(r).top() == top)


@pytest.mark.parametrize("width", [420, 700, 1260])
def test_wall_fits_its_width(qapp, wall, width):
    assert wall.minimumSizeHint().width() <= 420
    wall.resize(width, 700)
    _settle(qapp)
    assert wall.width() == width
    _assert_children_fit(wall)
    assert _columns(wall) >= 2
    last = wall._row_rect_in_content(wall.grid_model.rowCount() - 1)
    # v1.4.0 D04: native QListView viewport virtualization scrolls vertically while fitting horizontally.
    assert last.right() <= wall.grid_view.viewport().width()
    assert wall.grid_view.verticalScrollBar().maximum() >= 0


def test_wall_search_and_pills_are_usable_when_narrow(qapp, wall):
    wall.resize(420, 700)
    _settle(qapp)
    for btn in wall._category_buttons.values():
        assert btn.isVisible() and btn.width() >= btn.sizeHint().width()
    assert wall._search_box.geometry().top() >= wall._pills.geometry().bottom()
    got = []
    wall.search_submitted.connect(got.append)
    wall.search_input.setText("ABC-001")
    wall._search_btn.click()
    assert got == ["ABC-001"]
    wall.resize(1260, 700)
    _settle(qapp)
    assert wall._search_box.geometry().top() <= wall._pills.geometry().bottom()


def test_wall_shrinks_inside_a_splitter(qapp, wall):
    from PySide6.QtWidgets import QSplitter

    sp = QSplitter()
    sp.addWidget(wall)
    sp.addWidget(QLabel("panel"))
    sp.resize(1000, 700)
    sp.show()
    sp.setSizes([420, 580])
    _settle(qapp)
    try:
        assert wall.width() <= 430
        _assert_children_fit(wall)
    finally:
        wall.setParent(None)
        _cleanup_widget(sp, qapp)


@pytest.mark.parametrize("mode", ["global", "custom"])
@pytest.mark.parametrize("width", [420, 640, 800, 1260])
def test_auth_panel_fits_and_keeps_login_reachable(qapp, width, mode):
    from cozone.gui.studio.javdb_auth_panel import JavdbAuthPanel

    panel = JavdbAuthPanel()
    try:
        assert panel.minimumSizeHint().width() <= 420
        panel.resize(1260, 100)
        panel.show()
        panel.set_auth_state(True, "a-rather-long-account-name@example.test")
        _select_proxy_mode(panel.proxy_mode_combo, mode)
        for step in (1260, 420, width):  # shrinking and growing both end in the same layout
            panel.resize(step, panel.sizeHint().height())
            _settle(qapp, 0.05)
        _assert_children_fit(panel)
        for btn in (panel.login_account_btn, panel.logout_btn):
            assert btn.isVisible() and btn.width() >= 32
        assert panel.logout_btn.accessibleName() == "退出登录"
        assert panel.proxy_custom_edit.isVisible() is (mode == "custom")
        assert panel.session_hint_lbl.isVisible() is (width >= 900)
        assert panel.refresh_btn.text() == ("刷新" if width >= 720 else "")
    finally:
        _cleanup_widget(panel, qapp)


def test_current_title_is_painted_and_cleared(qapp, wall):
    def _shot():
        _settle(qapp, 0.05)
        return wall.grid_view.viewport().grab(wall.grid_view.visualRect(wall.grid_model.index(1, 0))).toImage()

    plain = _shot()
    wall.set_current_item("m1")
    marked = _shot()
    assert wall.grid_delegate.current_id == "m1"
    assert marked != plain
    wall.set_current_item("")
    assert wall.grid_delegate.current_id == ""
    assert not wall.grid_view.currentIndex().isValid()


def test_neighbor_edges_and_loading(qapp, wall):
    assert wall.item_count() == 48
    assert (wall.current_page, wall.has_next_page) == (1, True)
    assert wall.neighbor("m1", 1).vod_id == "m2"
    assert wall.neighbor("m1", -1).vod_id == "m0"
    assert wall.neighbor("m0", -1) is None
    assert wall.neighbor("m47", 1) is None
    assert wall.neighbor("nope", 1) is None
    wall.set_loading(True)
    assert wall.neighbor("m1", 1) is None


def test_skeletons_are_not_items(qapp, wall):
    wall.grid_model.set_skeletons(5)
    assert wall.item_count() == 0
    got = []
    wall.item_selected.connect(got.append)
    wall._on_grid_clicked(wall.grid_model.index(0, 0))
    assert got == []


def test_highlight_is_off_while_loading_and_survives_only_when_still_listed(qapp, wall):
    wall.set_current_item("m3")
    wall.set_loading(True)
    assert wall.grid_delegate.current_id == ""
    wall.apply_catalog_result(_ok_page())  # a refresh that still lists it
    assert wall.grid_delegate.current_id == "m3"
    wall.set_loading(True)
    wall.apply_catalog_result(_ok_page(2))  # a page without it
    assert wall.grid_delegate.current_id == ""
    assert not wall.grid_view.currentIndex().isValid()


def test_keyboard_moves_and_opens(qapp, wall):
    from PySide6.QtTest import QTest

    got = []
    wall.item_selected.connect(lambda it: got.append(it.vod_id))
    wall.activateWindow()
    wall.grid_view.setFocus()
    wall.set_current_item("m0")
    QTest.keyClick(wall.grid_view, Qt.Key_Right)
    QTest.keyClick(wall.grid_view, Qt.Key_Return)
    assert got == ["m1"]
    QTest.keyClick(wall.grid_view, Qt.Key_Down)
    QTest.keyClick(wall.grid_view, Qt.Key_Enter)
    assert got == ["m1", f"m{1 + _columns(wall)}"]


def test_mouse_click_opens_exactly_once(qapp, wall):
    from PySide6.QtTest import QTest

    got = []
    wall.item_selected.connect(lambda it: got.append(it.vod_id))
    rect = wall.grid_view.visualRect(wall.grid_model.index(2, 0))
    QTest.mouseClick(wall.grid_view.viewport(), Qt.LeftButton, Qt.NoModifier, rect.center())
    assert got == ["m2"]


def test_ensure_visible_scrolls_the_outer_area(qapp, wall):
    assert wall.ensure_visible("m47")
    _settle(qapp, 0.05)
    top = _row_top(wall, 47)
    assert 0 <= top and top + 294 <= wall._scroll.viewport().height() + 6
    assert wall.ensure_visible("m0")
    assert _row_top(wall, 0) >= 0
    assert wall.ensure_visible("missing") is False


def test_width_change_keeps_the_current_title_in_place(qapp, wall):
    wall.ensure_visible("m30")
    wall.set_current_item("m30")
    _settle(qapp)
    before = _row_top(wall, 30)
    for width in (700, 420, 1260):
        wall.resize(width, 700)
        _settle(qapp)
        # a shorter viewport (stacked search row) may push the card up, never out of view
        top = _row_top(wall, 30)
        assert -1 <= top and top + 294 <= wall._scroll.viewport().height() + 8, (width, top)
    assert abs(_row_top(wall, 30) - before) <= 12


def test_width_change_without_current_keeps_the_first_visible_title(qapp, wall):
    wall._scroll.verticalScrollBar().setValue(wall._row_rect_in_content(24).top())
    _settle(qapp)
    for width in (700, 520, 1260):
        wall.resize(width, 700)
        _settle(qapp)
        top = _row_top(wall, 24)
        assert -12 <= top <= 12, (width, top)


def test_user_scroll_picks_a_new_anchor(qapp, wall):
    wall._scroll.verticalScrollBar().setValue(wall._row_rect_in_content(24).top())
    wall.resize(700, 700)
    _settle(qapp)
    wall._scroll.verticalScrollBar().setValue(wall._row_rect_in_content(40).top())
    _settle(qapp, 0.05)
    wall.resize(1260, 700)
    _settle(qapp)
    top = _row_top(wall, 40)
    assert 0 <= top + 294 and top < wall._scroll.viewport().height()


def test_narrow_empty_state_fits(qapp, wall):
    from cozone.core.javdb_models import JavdbCatalogResult, JavdbPageState

    wall.resize(420, 700)
    wall.apply_catalog_result(JavdbCatalogResult(state=JavdbPageState.UNAUTHENTICATED, message="请登录帐号"))
    _settle(qapp)
    _assert_children_fit(wall)
    assert wall.empty_state.action_btn.isVisible()
