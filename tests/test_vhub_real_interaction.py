"""Real-interaction regression gates for the DbPortal top bar and 聚合视频 (vhub) v0.95.

Covers three gates with zero public network access:
1. Frameless portal top-bar hit-test gate: verifies ``StudioWindow._is_titlebar_drag_point``
   (and Win32 ``WM_NCHITTEST`` when running on the ``windows`` QPA platform) never hijacks
   ``seg_javdb`` / ``seg_comic`` / ``seg_vhub`` / ``exit_btn`` as titlebar caption drag space
   while preserving caption drag on empty ``DbPortalBar`` background (``True`` / ``2``).
2. Full synthetic-mouse interaction gate (``QTest.mouseClick``): drives the 4-click help
   gesture, ``seg_vhub`` switch, ``has_native_surface() is False``, active-only
   ``VhubSourceBar`` (zero dead "停用"/"off" chips, resilient to additional built-in active
   sources), source/category/search/pager clicks, real ``missav_list.html`` fixture cards +
   16:9 card wall + off-thread ``PictureQueue`` cover decoding, click-to-resolve + click-again
   and Esc cancellation without closing portal, native ``JavdbPlayerWindow`` handoff via
   ``VhubPlayerBridge`` with custom ``Referer``/``User-Agent``/``Origin`` headers forwarded
   and zero ``QWebEngineView``, 「源管理」 ``VhubSourceDrawer`` custom MacCMS add/reject/remove,
   and Lite mode simulation (Tier 1 static plays natively while dynamic WebEngine-only source
   degrades cleanly with zero ``QtWebEngine`` import).
3. Isolated subprocess real ``QWebEnginePage`` Tier 2 ad-blocking sniffer & ``VhubGateDialog``
   auto-clear smoke against a local ``127.0.0.1`` HTTP server under a strict non-loopback
   socket guard and ``--proxy-server=http://127.0.0.1:1``.

Import discipline: ``PySide6.QtWebEngineWidgets`` and ``PySide6.QtWebEngineCore`` are never
imported at module top level or anywhere in the main pytest process.
"""
from __future__ import annotations

import ctypes
from dataclasses import replace
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import time
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QPushButton, QWidget

from cozone.core import vhub_missav, vhub_registry
from cozone.core import vhub_resolver as vr
from cozone.core.vhub_models import (
    VhubCatalogPage,
    VhubCategory,
    VhubSiteAdapter,
    VhubStreamResult,
)
from cozone.core.vhub_sites import MacCmsVodAdapter, MissAvAdapter
from cozone.gui.studio import db_portal as db_portal_mod
from cozone.gui.studio import vhub_browser as vb
from cozone.gui.studio import vhub_section as vs
from cozone.gui.studio.db_portal import DbPortalOverlay, close_portal
from cozone.gui.studio.db_section import DbSectionPage, reset_db_sections, section_has_native_surface
from cozone.gui.studio.javdb_player_host import JavdbPlayerHost
from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow

REPO_ROOT = Path(__file__).resolve().parents[1]
MISSAV_LIST_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "vhub" / "missav_list.html"
MISSAV_DETAIL_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "vhub" / "missav_detail.html"

# 1x1 gray PNG for deterministic offline cover decoding
_TINY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108020000009077"
    "53de0000000c4944415408d763f8cfc000000301010018dd8db00000000049"
    "454e44ae426082"
)


class _StubJavdbSection(DbSectionPage):
    """Offline stand-in for JavDB so opening the portal never touches the network."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("dbJavdbSection")
        self.section_key = "javdb"


class _StubVhubSection(DbSectionPage):
    """Offline stand-in for the portal-default 聚合视频 page (no real catalog load)."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("dbVhubSection")
        self.section_key = "vhub"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture
def studio(qapp, tmp_path, monkeypatch):
    from cozone.core import settings
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setattr(settings, "app_dir", lambda: tmp_path)
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])
    monkeypatch.setattr(
        "cozone.gui.studio.javdb_workspace._mount_javdb_section",
        lambda _portal: _StubJavdbSection(),
    )
    # Keep QtWebEngine out of the main pytest process across every fixture consumer
    monkeypatch.setattr(vs, "webengine_available", lambda: False)
    monkeypatch.setattr(vb, "webengine_available", lambda: False)
    monkeypatch.setattr(vr, "webengine_available", lambda: False)
    monkeypatch.setattr(vs, "make_vhub_profile", lambda parent=None: None)
    monkeypatch.setattr(vb, "make_vhub_profile", lambda parent=None: None)

    saved_builtins = dict(vhub_registry._BUILTIN_REGS)
    vhub_registry.reload_registry()
    reset_db_sections()
    db_portal_mod.register_default_db_sections()

    opts = settings.Settings(out_dir=str(tmp_path / "downloads"))
    opts.check_updates = opts.health_probe = False
    window = StudioWindow(opts)
    if getattr(window, "page_cinema", None) is not None:
        window.page_cinema._init_load_timer.stop()
    try:
        yield window
    finally:
        try:
            close_portal(window)
        except Exception:  # noqa: BLE001 - teardown must never mask a failure
            pass
        window.shutdown()
        window.close()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()
        vhub_registry._BUILTIN_REGS.clear()
        vhub_registry._BUILTIN_REGS.update(saved_builtins)
        vhub_registry.reload_registry()
        reset_db_sections()
        db_portal_mod.register_default_db_sections()


def _open_portal_via_help_clicks(window: QWidget, qapp: QApplication) -> DbPortalOverlay:
    help_btn = window.omnibar.help_btn
    for _ in range(4):
        QTest.mouseClick(help_btn, Qt.LeftButton)
    qapp.processEvents()
    portals = window.findChildren(QWidget, "dbPortal")
    assert len(portals) == 1, f"expected 1 dbPortal after 4 help clicks, got {len(portals)}"
    portal = portals[0]
    assert isinstance(portal, DbPortalOverlay)
    assert portal.isVisible()
    return portal


def _send_wm_nchittest(window: QWidget, target: QWidget, local_pt: QPoint | None = None) -> int:
    from ctypes import wintypes

    pt = target.rect().center() if local_pt is None else local_pt
    global_pt = target.mapToGlobal(pt)
    dpr = float(window.devicePixelRatioF() or 1.0)
    sx = int(round(global_pt.x() * dpr))
    sy = int(round(global_pt.y() * dpr))
    lparam = ((sy & 0xFFFF) << 16) | (sx & 0xFFFF)
    send_msg = ctypes.windll.user32.SendMessageW
    send_msg.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    send_msg.restype = ctypes.c_ssize_t
    return int(send_msg(int(window.winId()), 0x0084, 0, lparam))


def _pump_until(qapp: QApplication, pred, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.025)
    qapp.processEvents()
    return bool(pred())


# --------------------------------------------------------------------------- Gate 1


def test_portal_topbar_vhub_not_hijacked_by_titlebar_drag(studio, qapp, monkeypatch) -> None:
    """Frameless StudioWindow in cinema workspace must not hijack portal top-bar buttons."""
    from cozone.gui.studio import vhub_section as _vhub_section

    # 只验顶栏几何/拖动仲裁：默认落点 聚合视频 用离线桩，别起真目录加载
    monkeypatch.setattr(
        _vhub_section, "mount_vhub_section", lambda _portal: _StubVhubSection()
    )
    assert studio._current_workspace == "cinema"
    assert studio.omnibar.input.isHidden()

    studio._frameless = True
    studio.omnibar.set_frameless_controls(True)
    studio.resize(1260, 830)
    studio.show()
    qapp.processEvents()

    portal = _open_portal_via_help_clicks(studio, qapp)
    bar = portal.portal_bar
    buttons = bar.segment._buttons
    # v1.1.3: JavDB 板块封存（无 nav 药丸），默认落点 聚合视频
    assert {"comic", "vhub", "p5vod"}.issubset(buttons.keys())
    assert "javdb" not in buttons

    interactive = [
        ("seg_comic", buttons["comic"]),
        ("seg_vhub", buttons["vhub"]),
        ("seg_p5vod", buttons["p5vod"]),
        ("exit_btn", bar.exit_btn),
    ]
    for name, btn in interactive:
        rect = btn.rect()
        assert btn.isVisible(), f"{name} should be visible"
        assert rect.width() > 6 and rect.height() > 6, f"{name} rect too small: {rect}"
        cy = rect.center().y()
        samples = (
            ("left", QPoint(rect.left() + 3, cy)),
            ("center", rect.center()),
            ("right", QPoint(rect.right() - 3, cy)),
        )
        for label, local_pt in samples:
            studio_pt = btn.mapTo(studio, local_pt)
            assert studio._is_titlebar_drag_point(studio_pt) is False, (
                f"{name} ({label} @ {studio_pt.x()},{studio_pt.y()}) was hijacked as titlebar drag"
            )

    seg_geom = bar.segment.geometry()
    exit_geom = bar.exit_btn.geometry()
    assert exit_geom.left() > seg_geom.right() + 20, "expected empty drag space between segment and exit_btn"
    empty_bar_pt = QPoint((seg_geom.right() + exit_geom.left()) // 2, bar.rect().center().y())
    empty_studio_pt = bar.mapTo(studio, empty_bar_pt)
    assert studio._is_titlebar_drag_point(empty_studio_pt) is True

    if sys.platform == "win32" and QGuiApplication.platformName().lower() == "windows":
        for name, btn in interactive:
            hit = _send_wm_nchittest(studio, btn)
            assert hit == 1, f"{name}: Win32 WM_NCHITTEST returned {hit}, expected 1 (HTCLIENT)"
        empty_hit = _send_wm_nchittest(studio, bar, empty_bar_pt)
        assert empty_hit == 2, f"empty DbPortalBar: Win32 WM_NCHITTEST returned {empty_hit}, expected 2 (HTCAPTION)"


# --------------------------------------------------------------------------- Gate 2


def test_vhub_real_mouse_click_flow_offline(studio, qapp, monkeypatch) -> None:
    """Drive the full v0.95 聚合视频 user flow via synthetic QTest.mouseClick events offline."""
    cat_calls: list[dict[str, Any]] = []
    cat_seq = [0]
    stream_calls: list[dict[str, Any]] = []
    stream_cancelled: list[str] = []
    stream_seq = [0]
    cover_requests: list[tuple[str, dict[str, str] | None]] = []
    recorded_plays: list[dict[str, Any]] = []

    # Simulate Full-build availability WITHOUT importing PySide6.QtWebEngine*
    monkeypatch.setattr(vs, "webengine_available", lambda: True)
    monkeypatch.setattr(vb, "webengine_available", lambda: True)
    monkeypatch.setattr(vr, "webengine_available", lambda: True)
    monkeypatch.setattr(vs, "make_vhub_profile", lambda parent=None: None)
    monkeypatch.setattr(vb, "make_vhub_profile", lambda parent=None: None)

    def _fake_cat_load(self, adapter, *, category="", page=1, query="", profile=None, cookies=None) -> str:
        cat_seq[0] += 1
        req_id = f"cat-gate2-{cat_seq[0]}"
        self._active_id = req_id
        cat_calls.append(
            {
                "req_id": req_id,
                "key": adapter.key,
                "category": category,
                "page": page,
                "query": query,
            }
        )
        return req_id

    def _fake_cat_cancel(self, request_id: str = "") -> None:
        if not request_id or request_id == self._active_id:
            self._active_id = ""

    def _fake_stream_resolve(self, item, *, adapter=None, profile=None, cookies=None) -> str:
        stream_seq[0] += 1
        req_id = f"stream-gate2-{stream_seq[0]}"
        self._active_id = req_id
        stream_calls.append(
            {
                "req_id": req_id,
                "item": item,
                "adapter_key": adapter.key if adapter is not None else "",
            }
        )
        return req_id

    def _fake_stream_cancel(self, request_id: str = "") -> None:
        stream_cancelled.append(request_id)
        if not request_id or request_id == self._active_id:
            self._active_id = ""

    def _fake_fetch_cover(url: str, headers=None, stop=None, **_kw) -> bytes:
        cover_requests.append((url, dict(headers) if headers else None))
        return _TINY_PNG

    def _fake_play_candidate(
        self,
        item,
        candidate=None,
        episode=None,
        *,
        route=None,
        headers=None,
        is_preview=False,
        resume_ms=0,
    ) -> bool:
        recorded_plays.append(
            {
                "item": item,
                "candidate": candidate,
                "headers": dict(headers or {}),
                "is_preview": is_preview,
                "resume_ms": resume_ms,
            }
        )
        return True

    monkeypatch.setattr(vr.VhubCatalogLoader, "load_async", _fake_cat_load)
    monkeypatch.setattr(vr.VhubCatalogLoader, "cancel", _fake_cat_cancel)
    monkeypatch.setattr(vr.VhubStreamResolver, "resolve_async", _fake_stream_resolve)
    monkeypatch.setattr(vr.VhubStreamResolver, "cancel", _fake_stream_cancel)
    monkeypatch.setattr(vhub_registry, "fetch_cover_bytes", _fake_fetch_cover)
    monkeypatch.setattr(JavdbPlayerHost, "play_candidate", _fake_play_candidate)
    monkeypatch.setattr(JavdbPlayerHost, "stop_playback", lambda self: None)

    studio.resize(1260, 830)
    studio.show()
    qapp.processEvents()

    # 1. Open DbPortalOverlay via 4 clicks on help_btn -> click seg_vhub
    portal = _open_portal_via_help_clicks(studio, qapp)
    QTest.mouseClick(portal.portal_bar.segment._buttons["vhub"], Qt.LeftButton)
    qapp.processEvents()

    assert portal.active_section_key() == "vhub"
    vhub = portal.section_stack.currentWidget()
    assert isinstance(vhub, vs.VhubSection)
    assert vhub.has_native_surface() is False
    assert section_has_native_surface(vhub) is False

    # 2. Verify VhubSourceBar shows active playable sources only (resilient to Wave 2b additions)
    initial_keys = vhub.source_bar.source_keys()
    assert len(initial_keys) >= 1, "expected >= 1 active playable source in VhubSourceBar"
    assert "missav" in initial_keys
    assert all(getattr(src, "enabled", False) and getattr(src, "kind", "") != "archived_legacy" for src in vhub._sources)
    for key in initial_keys:
        btn = vhub.source_bar.button_for(key)
        assert isinstance(btn, QPushButton) and btn.isCheckable()
        txt = btn.text().strip()
        assert "停用" not in txt and "off" not in txt.lower(), f"dead chip leaked into VhubSourceBar: {key!r} ({txt!r})"

    # 3. Open 「源管理」 drawer via clicking vhubSourceManageBtn -> validate rejections + add custom MacCMS
    manage_btn = vhub.findChild(QPushButton, "vhubSourceManageBtn")
    assert manage_btn is vhub.source_bar.manage_button
    QTest.mouseClick(manage_btn, Qt.LeftButton)
    qapp.processEvents()

    drawer = vhub._source_drawer
    assert drawer is not None and drawer.isVisible()

    for bad_url in (
        "https://instagram.com/x",
        "https://cg51.example/a",
        "http://127.0.0.1/api",
        "javascript:alert(1)",
    ):
        drawer.name_edit.setText("非法测试源")
        drawer.url_edit.setText(bad_url)
        QTest.mouseClick(drawer.add_btn, Qt.LeftButton)
        qapp.processEvents()
        assert drawer.error_lbl.isVisible(), f"expected rejection error for forbidden URL: {bad_url}"
        assert drawer.error_lbl.text().strip()
        assert vhub.source_bar.source_keys() == initial_keys

    # Add valid custom MacCMS VOD JSON source -> appears in VhubSourceBar
    drawer.name_edit.setText("离线点播")
    drawer.url_edit.setText("https://vod.example.org/api.php/provide/vod/")
    QTest.mouseClick(drawer.add_btn, Qt.LeftButton)
    qapp.processEvents()
    assert drawer.error_lbl.isHidden(), f"unexpected add error: {drawer.error_lbl.text()}"

    keys_after_add = vhub.source_bar.source_keys()
    added_keys = [k for k in keys_after_add if k not in initial_keys]
    assert len(added_keys) == 1
    custom_key = added_keys[0]
    assert vhub.source_bar.button_for(custom_key) is not None

    QTest.mouseClick(drawer.close_btn, Qt.LeftButton)
    qapp.processEvents()
    assert not drawer.isVisible()

    # 4. Switch sources via mouse click on VhubSourceBar
    cat_calls.clear()
    vhub.source_bar._strip._ensure_key_visible(custom_key, animate=False)
    qapp.processEvents()
    QTest.mouseClick(vhub.source_bar.button_for(custom_key), Qt.LeftButton)
    qapp.processEvents()
    assert vhub.current_source_key == custom_key
    assert len(cat_calls) >= 1 and cat_calls[-1]["key"] == custom_key

    vhub.source_bar._strip._ensure_key_visible("missav", animate=False)
    qapp.processEvents()
    QTest.mouseClick(vhub.source_bar.button_for("missav"), Qt.LeftButton)
    qapp.processEvents()
    assert vhub.current_source_key == "missav"
    assert cat_calls[-1]["key"] == "missav"

    # 5. Switch categories via mouse click on PillSegment
    assert vhub._seg is not None
    cat_keys = list(vhub._seg._buttons.keys())
    assert len(cat_keys) >= 2
    other_cat = next(k for k in cat_keys if k != vhub._category)
    QTest.mouseClick(vhub._seg._buttons[other_cat], Qt.LeftButton)
    qapp.processEvents()
    assert cat_calls[-1]["category"] == other_cat
    assert cat_calls[-1]["page"] == 1

    # 6. Enter search text & click Search
    vhub.search_edit.clear()
    vhub.search_edit.setFocus()
    qapp.processEvents()
    QTest.keyClicks(vhub.search_edit, "HMN-916")
    qapp.processEvents()
    assert vhub.search_edit.text() == "HMN-916"
    QTest.mouseClick(vhub.search_btn, Qt.LeftButton)
    qapp.processEvents()
    assert cat_calls[-1]["query"] == "HMN-916"
    assert cat_calls[-1]["page"] == 1

    # 7. Inject real fixture cards (tests/fixtures/vhub/missav_list.html via MissAvAdapter / vhub_missav)
    assert MISSAV_LIST_FIXTURE.is_file(), f"missing fixture: {MISSAV_LIST_FIXTURE}"
    raw_list_html = MISSAV_LIST_FIXTURE.read_text(encoding="utf-8")
    legacy_cards = vhub_missav.parse_cards_html(raw_list_html)
    parsed_page = MissAvAdapter().parse_catalog_html(raw_list_html, page=1)
    assert len(legacy_cards) >= 6 and len(parsed_page.items) >= 6
    sample_items = parsed_page.items[:8]

    vhub.catalog_loader.loaded.emit(
        cat_calls[-1]["req_id"],
        VhubCatalogPage(
            site_key="missav",
            items=sample_items,
            page=1,
            has_next=True,
            categories=parsed_page.categories,
        ),
    )
    qapp.processEvents()

    assert vhub.body_stack.currentWidget() is vhub.card_view
    assert vhub.card_view.objectName() == "vhubCardView"
    assert vhub.card_model.rowCount() == len(sample_items)

    # Verify 16:9 card aspect ratio on vhubCardView
    card_w = vhub.card_delegate._card_w
    cover_h = vhub.card_delegate._cover_h
    assert abs((card_w / float(cover_h)) - (16.0 / 9.0)) < 0.08, f"expected 16:9 cover, got {card_w}x{cover_h}"
    rect0 = vhub.card_view.visualRect(vhub.card_model.index(0, 0))
    assert not rect0.isEmpty() and rect0.width() >= 200 and rect0.height() >= 170

    # 8. Click Pager Next / Prev via QTest.mouseClick
    assert vhub.pager.isVisible() and vhub.pager.next.isEnabled()
    QTest.mouseClick(vhub.pager.next, Qt.LeftButton)
    qapp.processEvents()
    assert cat_calls[-1]["page"] == 2

    vhub.catalog_loader.loaded.emit(
        cat_calls[-1]["req_id"],
        VhubCatalogPage(site_key="missav", items=sample_items, page=2, has_next=True, categories=parsed_page.categories),
    )
    qapp.processEvents()
    assert vhub.pager.prev.isEnabled()

    QTest.mouseClick(vhub.pager.prev, Qt.LeftButton)
    qapp.processEvents()
    assert cat_calls[-1]["page"] == 1

    vhub.catalog_loader.loaded.emit(
        cat_calls[-1]["req_id"],
        VhubCatalogPage(site_key="missav", items=sample_items, page=1, has_next=True, categories=parsed_page.categories),
    )
    qapp.processEvents()

    # 9. Verify off-thread PictureQueue decodes covers cleanly
    first_item = sample_items[0]
    first_cover_key = vhub._cover_key_for(first_item)
    assert first_cover_key is not None
    ok_cover = _pump_until(
        qapp,
        lambda: (
            vhub.card_model.cover_image(first_item.cover_url) is not None
            and vhub.covers.image(first_cover_key) is not None
        ),
        timeout_s=5.0,
    )
    assert ok_cover, "off-thread PictureQueue did not decode cover within 5s"
    assert cover_requests, "expected offline cover fetch callback to run"

    # 10. Click card 0 -> in-place resolving state -> click again cancels -> click again -> Esc cancels
    rect0 = vhub.card_view.visualRect(vhub.card_model.index(0, 0))
    assert not rect0.isEmpty()
    QTest.mouseClick(vhub.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, rect0.center())
    qapp.processEvents()
    assert vhub.card_model.is_resolving(0) is True
    assert len(stream_calls) == 1
    req_first = stream_calls[-1]["req_id"]
    assert stream_calls[-1]["item"] == first_item

    # Rapid double-click (< 450ms) on the same resolving card does NOT self-cancel
    QTest.mouseClick(vhub.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, rect0.center())
    qapp.processEvents()
    assert vhub.card_model.is_resolving(0) is True
    assert req_first not in stream_cancelled
    assert portal.isVisible()

    # Deliberate second click (>= 450ms) on the same resolving card cancels cleanly
    vhub._resolving_started_at -= 0.5
    QTest.mouseClick(vhub.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, rect0.center())
    qapp.processEvents()
    assert vhub.card_model.is_resolving(0) is False
    assert req_first in stream_cancelled
    assert portal.isVisible()

    # Click card 0 again, then press Esc -> cancels resolution without closing portal
    QTest.mouseClick(vhub.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, rect0.center())
    qapp.processEvents()
    assert vhub.card_model.is_resolving(0) is True
    req_esc = stream_calls[-1]["req_id"]

    QTest.keyClick(portal, Qt.Key_Escape)
    qapp.processEvents()
    assert vhub.card_model.is_resolving(0) is False
    assert req_esc in stream_cancelled
    assert portal.isVisible()
    assert studio.findChild(QWidget, "dbPortal") is portal

    # 11. Click card 0 again -> emit VhubStreamResult with custom Referer/UA/Origin -> native JavdbPlayerWindow
    QTest.mouseClick(vhub.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, rect0.center())
    qapp.processEvents()
    assert vhub.card_model.is_resolving(0) is True
    req_play = stream_calls[-1]["req_id"]

    assert MISSAV_DETAIL_FIXTURE.is_file(), f"missing fixture: {MISSAV_DETAIL_FIXTURE}"
    unpacked = MissAvAdapter().parse_stream_html(MISSAV_DETAIL_FIXTURE.read_text(encoding="utf-8"), first_item)
    assert unpacked is not None and unpacked.is_hls and ".m3u8" in unpacked.url
    custom_headers = {
        "User-Agent": "COZONE-Gate2-Desktop/134.0",
        "Referer": "https://missav.ws/dm278/gate2-custom-ref",
        "Origin": "https://missav.ws",
    }
    emitted_stream = replace(unpacked, headers=custom_headers)
    vhub.stream_resolver.resolved.emit(req_play, emitted_stream)
    qapp.processEvents()

    assert vhub.card_model.is_resolving(0) is False
    assert isinstance(vhub.player_bridge.player_window, JavdbPlayerWindow)
    assert vhub.player_bridge.current_item == first_item
    assert len(recorded_plays) == 1
    fwd_headers = recorded_plays[0]["headers"]
    assert fwd_headers["User-Agent"] == "COZONE-Gate2-Desktop/134.0"
    assert fwd_headers["Referer"] == "https://missav.ws/dm278/gate2-custom-ref"
    assert fwd_headers["Origin"] == "https://missav.ws"
    assert recorded_plays[0]["candidate"].url == unpacked.url
    assert "PySide6.QtWebEngineWidgets" not in sys.modules
    assert "PySide6.QtWebEngineCore" not in sys.modules

    # 12. Re-open 「源管理」 -> disable & remove custom source -> verify VhubSourceBar updates
    QTest.mouseClick(vhub.source_bar.manage_button, Qt.LeftButton)
    qapp.processEvents()
    assert drawer.isVisible()

    toggle_chk = drawer.findChild(QCheckBox, f"vhubToggle_{custom_key}")
    assert toggle_chk is not None and toggle_chk.isChecked()
    drawer._scroll.ensureWidgetVisible(toggle_chk)
    qapp.processEvents()
    toggle_chk.setChecked(False)
    qapp.processEvents()
    assert custom_key not in vhub.source_bar.source_keys()

    del_btn = drawer.findChild(QPushButton, f"vhubDeleteBtn_{custom_key}")
    assert del_btn is not None
    drawer._scroll.ensureWidgetVisible(del_btn)
    qapp.processEvents()
    QTest.mouseClick(del_btn, Qt.LeftButton)
    qapp.processEvents()
    assert custom_key not in vhub.source_bar.source_keys()
    assert vhub_registry.get_adapter(custom_key) is None

    QTest.mouseClick(drawer.close_btn, Qt.LeftButton)
    qapp.processEvents()
    assert not drawer.isVisible()
    assert "PySide6.QtWebEngineWidgets" not in sys.modules
    assert "PySide6.QtWebEngineCore" not in sys.modules


def test_vhub_lite_mode_static_plays_dynamic_degrades_offline(studio, qapp, monkeypatch) -> None:
    """In Lite mode (webengine_available=False), Tier 1 static plays natively while dynamic degrades cleanly."""
    import requests

    recorded_plays: list[dict[str, Any]] = []

    # Strictly enforce Lite mode & hard-block any accidental public HTTP requests
    monkeypatch.setattr(vs, "webengine_available", lambda: False)
    monkeypatch.setattr(vb, "webengine_available", lambda: False)
    monkeypatch.setattr(vr, "webengine_available", lambda: False)
    monkeypatch.setattr(vs, "make_vhub_profile", lambda parent=None: None)
    monkeypatch.setattr(vb, "make_vhub_profile", lambda parent=None: None)
    monkeypatch.setattr(vhub_registry, "fetch_cover_bytes", lambda url, headers=None, stop=None, **_kw: _TINY_PNG)
    monkeypatch.setattr(JavdbPlayerHost, "stop_playback", lambda self: None)
    monkeypatch.setattr(
        requests.Session,
        "get",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected public HTTP request in offline Lite test")),
    )

    def _fake_play_candidate(self, item, candidate=None, episode=None, *, route=None, headers=None, **_kw) -> bool:
        recorded_plays.append({"item": item, "candidate": candidate, "headers": dict(headers or {})})
        return True

    monkeypatch.setattr(JavdbPlayerHost, "play_candidate", _fake_play_candidate)

    # Register an offline Tier 1 MacCMS VOD JSON source (works on Full & Lite)
    maccms_payload = json.dumps(
        {
            "code": 1,
            "page": 1,
            "pagecount": 2,
            "limit": "12",
            "class": [
                {"type_id": 1, "type_name": "精选"},
                {"type_id": 2, "type_name": "纪录"},
            ],
            "list": [
                {
                    "vod_id": 1001,
                    "vod_name": "LITE-101 静态 MacCMS 离线影片演示",
                    "vod_pic": "https://cdn.example.org/lite/1001.jpg",
                    "vod_remarks": "4K",
                    "vod_duration": "3812",
                    "vod_play_from": "m3u8",
                    "vod_play_url": "正片$https://stream.example.org/lite/1001/index.m3u8",
                },
                {
                    "vod_id": 1002,
                    "vod_name": "LITE-102 静态备用影片演示",
                    "vod_pic": "https://cdn.example.org/lite/1002.jpg",
                    "vod_remarks": "中文字幕",
                    "vod_duration": "2405",
                    "vod_play_from": "m3u8",
                    "vod_play_url": "正片$https://stream.example.org/lite/1002/index.m3u8",
                },
            ],
        },
        ensure_ascii=False,
    )
    # Guard default _http_get_text for any built-in static source that might auto-select on initial enter
    monkeypatch.setattr(VhubSiteAdapter, "_http_get_text", lambda self, url, **_kw: ("", url))
    monkeypatch.setattr(
        MacCmsVodAdapter,
        "_http_get_text",
        lambda self, url, **_kw: (maccms_payload, url),
    )

    class _DynamicWebEngineAdapter(VhubSiteAdapter):
        key = "dyn_we_test"
        title = "动态引擎源"
        mirrors = ("https://dyn.example.org",)
        requires_webengine_catalog = True
        requires_webengine_stream = True

        def categories(self) -> list[VhubCategory]:
            return [VhubCategory("all", "全部")]

    vhub_registry.register_builtin_adapter(_DynamicWebEngineAdapter(), default_enabled=True, reason="测试用动态源")
    entry = vhub_registry.add_custom_source(
        "静态点播",
        "https://litevod.example.org/api.php/provide/vod/",
        key="lite_vod",
    )
    assert entry.requires_webengine is False

    studio.resize(1260, 830)
    studio.show()
    qapp.processEvents()

    portal = _open_portal_via_help_clicks(studio, qapp)
    QTest.mouseClick(portal.portal_bar.segment._buttons["vhub"], Qt.LeftButton)
    qapp.processEvents()
    vhub = portal.section_stack.currentWidget()
    assert isinstance(vhub, vs.VhubSection)

    # Select the Tier 1 MacCMS source via mouse click (real VhubCatalogLoader + real VhubStreamResolver!)
    if vhub.current_source_key != "lite_vod":
        vhub.source_bar._strip._ensure_key_visible("lite_vod", animate=False)
        QTest.mouseClick(vhub.source_bar.button_for("lite_vod"), Qt.LeftButton)
        qapp.processEvents()

    ok_loaded = _pump_until(
        qapp,
        lambda: vhub.body_stack.currentWidget() is vhub.card_view and vhub.card_model.rowCount() == 2,
        timeout_s=5.0,
    )
    assert ok_loaded, f"Tier 1 MacCMS catalog did not load in Lite mode (state={vhub.state.label.text()!r})"

    rect0 = vhub.card_view.visualRect(vhub.card_model.index(0, 0))
    assert not rect0.isEmpty()
    QTest.mouseClick(vhub.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, rect0.center())
    ok_played = _pump_until(qapp, lambda: len(recorded_plays) == 1, timeout_s=5.0)
    assert ok_played, f"Tier 1 MacCMS stream did not launch native player in Lite mode (state={vhub.state.label.text()!r})"
    assert isinstance(vhub.player_bridge.player_window, JavdbPlayerWindow)
    assert recorded_plays[0]["candidate"].url == "https://stream.example.org/lite/1001/index.m3u8"

    # Also verify Tier 1 static HTML unpacker (MissAvAdapter) resolves missav_detail.html natively in Lite mode
    assert MISSAV_DETAIL_FIXTURE.is_file()
    detail_html = MISSAV_DETAIL_FIXTURE.read_text(encoding="utf-8")
    missav_adapter = MissAvAdapter()
    monkeypatch.setattr(missav_adapter, "_http_get_text", lambda url, **_kw: (detail_html, url))
    first_missav = missav_adapter.parse_catalog_html(MISSAV_LIST_FIXTURE.read_text(encoding="utf-8")).items[0]
    static_resolved: list[VhubStreamResult] = []
    lite_resolver = vr.VhubStreamResolver()
    lite_resolver.resolved.connect(lambda _rid, res: static_resolved.append(res))
    try:
        lite_resolver.resolve_async(first_missav, adapter=missav_adapter)
        assert _pump_until(qapp, lambda: len(static_resolved) == 1, timeout_s=5.0)
        assert static_resolved[0].is_hls and ".m3u8" in static_resolved[0].url
        assert "Referer" in static_resolved[0].headers and "Origin" in static_resolved[0].headers
    finally:
        lite_resolver.shutdown()

    # Dynamic WebEngine-only source degrades cleanly with clear notice in Lite mode
    vhub.source_bar._strip._ensure_key_visible("dyn_we_test", animate=False)
    QTest.mouseClick(vhub.source_bar.button_for("dyn_we_test"), Qt.LeftButton)
    qapp.processEvents()
    assert vhub.current_source_key == "dyn_we_test"
    assert vhub.body_stack.currentWidget() is vhub.empty_state
    assert "完整版" in vhub.empty_state.title_lbl.text()
    assert "Lite" in vhub.empty_state.sub_lbl.text()

    assert "PySide6.QtWebEngineWidgets" not in sys.modules
    assert "PySide6.QtWebEngineCore" not in sys.modules


# --------------------------------------------------------------------------- Gate 3


_WEBENGINE_TIER2_AND_GATE_SCRIPT = textwrap.dedent(
    """
    from __future__ import annotations

    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import ipaddress
    import os
    from pathlib import Path
    import socket
    import sys
    import threading
    import time

    # 1. Strict zero-public-network socket guard (non-loopback blocked & recorded)
    _LOOPBACK_NAMES = {"", "localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}
    blocked_attempts: list[str] = []

    def _is_loopback(host) -> bool:
        if host is None:
            return True
        if isinstance(host, (bytes, bytearray)):
            host = bytes(host).decode("ascii", "replace")
        h = str(host).strip().strip("[]").lower().rstrip(".")
        if h in _LOOPBACK_NAMES or h.endswith(".localhost"):
            return True
        try:
            ip = ipaddress.ip_address(h.split("%", 1)[0])
        except ValueError:
            return False
        return ip.is_loopback or ip.is_unspecified

    _real_connect = socket.socket.connect
    _real_connect_ex = socket.socket.connect_ex
    _real_create_connection = socket.create_connection
    _real_getaddrinfo = socket.getaddrinfo
    _real_ghbn = socket.gethostbyname
    _real_ghbn_ex = socket.gethostbyname_ex

    def _guarded_connect(self, address):
        host = address[0] if isinstance(address, tuple) and address else None
        if host is not None and not _is_loopback(host):
            blocked_attempts.append(f"connect:{address!r}")
            raise ConnectionRefusedError(10061, f"blocked non-loopback connect: {address!r}")
        return _real_connect(self, address)

    def _guarded_connect_ex(self, address):
        host = address[0] if isinstance(address, tuple) and address else None
        if host is not None and not _is_loopback(host):
            blocked_attempts.append(f"connect_ex:{address!r}")
            return 10061
        return _real_connect_ex(self, address)

    def _guarded_create_connection(address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) and address else None
        if host is not None and not _is_loopback(host):
            blocked_attempts.append(f"create_connection:{address!r}")
            raise ConnectionRefusedError(10061, f"blocked non-loopback create_connection: {address!r}")
        return _real_create_connection(address, *args, **kwargs)

    def _guarded_getaddrinfo(host, *args, **kwargs):
        if not _is_loopback(host):
            blocked_attempts.append(f"dns:{host!r}")
            raise socket.gaierror(socket.EAI_NONAME, f"blocked non-loopback dns: {host!r}")
        return _real_getaddrinfo(host, *args, **kwargs)

    def _guarded_ghbn(host):
        if not _is_loopback(host):
            blocked_attempts.append(f"ghbn:{host!r}")
            raise socket.gaierror(socket.EAI_NONAME, f"blocked non-loopback dns: {host!r}")
        return _real_ghbn(host)

    def _guarded_ghbn_ex(host):
        if not _is_loopback(host):
            blocked_attempts.append(f"ghbn_ex:{host!r}")
            raise socket.gaierror(socket.EAI_NONAME, f"blocked non-loopback dns: {host!r}")
        return _real_ghbn_ex(host)

    socket.socket.connect = _guarded_connect
    socket.socket.connect_ex = _guarded_connect_ex
    socket.create_connection = _guarded_create_connection
    socket.getaddrinfo = _guarded_getaddrinfo
    socket.gethostbyname = _guarded_ghbn
    socket.gethostbyname_ex = _guarded_ghbn_ex

    # 2. Import QtWebEngineWidgets BEFORE creating QApplication (matching cozone/gui/app.py)
    import PySide6.QtWebEngineWidgets  # noqa: F401
    from PySide6.QtCore import QCoreApplication, QEvent, Qt
    from PySide6.QtWebEngineCore import QWebEnginePage
    from PySide6.QtWidgets import QApplication
    import shiboken6

    QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    app = QApplication([])

    from cozone.core import settings
    from cozone.core import vhub_resolver as vr
    from cozone.core.vhub_models import VhubSiteAdapter, VhubStreamResult, VhubVideoItem
    from cozone.gui.studio.vhub_browser import VhubGateDialog, make_vhub_profile

    app_data_dir = Path(os.environ["VHUB_SMOKE_APP_DIR"])
    settings.app_dir = lambda: app_data_dir

    # 3. Start tiny loopback-only HTTP server serving detail.html, stream.m3u8, and gate.html
    server_hits: list[str] = []

    _DETAIL_HTML = (
        "<!doctype html><html><head><meta charset='utf-8'><title>Local Detail Video</title>"
        "<script async src='https://googletagmanager.com/gtm.js?id=TEST-SMOKE'></script>"
        "<script async src='https://creative.myavlive.com/cam/banner.js'></script>"
        "<script async src='https://ads.exoclick.com/ad-provider.js'></script>"
        "</head><body><h1>Local Detail</h1><script>"
        "fetch('https://googletagmanager.com/gtm.js?id=FETCH').catch(() => {});"
        "fetch('https://creative.myavlive.com/cam/live.js').catch(() => {});"
        "fetch('https://ads.exoclick.com/splash.js').catch(() => {});"
        "setTimeout(() => {"
        "  const p = '/hls/' + 'stream' + '.m3u8';"
        "  fetch(p).catch(() => {});"
        "}, 350);"
        "</script></body></html>"
    ).encode("utf-8")

    _PLAYLIST_M3U8 = b"#EXTM3U\\n#EXT-X-VERSION:3\\n#EXT-X-TARGETDURATION:6\\n#EXT-X-ENDLIST\\n"

    _GATE_HTML = (
        "<!doctype html><html><head><meta charset='utf-8'><title>Just a moment...</title></head>"
        "<body><div id='challenge-running'>Checking if the site connection is secure...</div>"
        "<script>"
        "setTimeout(() => {"
        "  document.title = '视频目录 - 本地验证通过';"
        "  let links = '';"
        "  for (let i = 1; i <= 10; i++) { links += '<a href=/item/' + i + '>视频条目 ' + i + ' 高清完整版</a> '; }"
        "  document.body.innerHTML = '<main><h1>验证完成</h1><p>' + '正常站点目录内容已解锁加载完成。'.repeat(6) + '</p>' + links + '</main>';"
        "}, 750);"
        "</script></body></html>"
    ).encode("utf-8")

    class _LocalHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            server_hits.append(self.path)
            if self.path.startswith("/detail.html"):
                body = _DETAIL_HTML
                ctype = "text/html; charset=utf-8"
            elif self.path.startswith("/hls/stream.m3u8"):
                body = _PLAYLIST_M3U8
                ctype = "application/vnd.apple.mpegurl"
            elif self.path.startswith("/gate.html"):
                body = _GATE_HTML
                ctype = "text/html; charset=utf-8"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _fmt, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _LocalHandler)
    port = int(server.server_address[1])
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    print(f"WEBENGINE_READY port={port}", flush=True)

    def pump_until(pred, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            app.processEvents()
            if pred():
                return True
            time.sleep(0.03)
        app.processEvents()
        return bool(pred())

    profile = make_vhub_profile(app)
    assert profile is not None, "make_vhub_profile returned None in WebEngine subprocess"

    # 4(a). VhubStreamResolver Tier 2 ad-blocking sniffer & immediate QWebEnginePage teardown
    for req_dom in ("googletagmanager.com", "myavlive.com", "exoclick.com"):
        assert req_dom in vr.AD_AND_POPUP_DOMAIN_BLOCKLIST, f"missing ad domain in blocklist: {req_dom}"

    ad_lock = threading.Lock()
    blocked_ad_urls: list[str] = []
    orig_is_blocked = vr.is_blocked_ad_url

    def _spy_is_blocked(url: str) -> bool:
        res = orig_is_blocked(url)
        if res:
            with ad_lock:
                blocked_ad_urls.append(str(url))
        return res

    vr.is_blocked_ad_url = _spy_is_blocked

    created_pages: list[QWebEnginePage] = []
    destroyed_count = [0]
    popup_result: list[object] = []
    orig_create_hidden = vr._create_hidden_webengine_page

    def _spy_create_hidden(*args, **kwargs):
        page, interceptor = orig_create_hidden(*args, **kwargs)
        created_pages.append(page)
        assert page.isAudioMuted() is True, "hidden Tier 2 page must be muted"
        popup_result.append(page.createWindow(QWebEnginePage.WebBrowserTab))
        page.destroyed.connect(lambda *_a: destroyed_count.__setitem__(0, destroyed_count[0] + 1))
        return page, interceptor

    vr._create_hidden_webengine_page = _spy_create_hidden

    class _Tier2LocalAdapter(VhubSiteAdapter):
        key = "local_t2"
        title = "Local Tier2"
        mirrors = (f"http://127.0.0.1:{port}",)
        requires_webengine_stream = True
        _allow_loopback_for_tests = True

        def resolve_stream_static(self, item, **_kw):
            # Force Tier 2 silent WebEngine sniffer
            return None

    detail_url = f"http://127.0.0.1:{port}/detail.html"
    expected_m3u8 = f"http://127.0.0.1:{port}/hls/stream.m3u8"
    item = VhubVideoItem(
        site_key="local_t2",
        video_id="smoke-1",
        title="Local Tier 2 Smoke",
        url=detail_url,
        cover_url="",
    )

    resolver = vr.VhubStreamResolver(app)
    resolved_hits: list[tuple[str, VhubStreamResult]] = []
    failed_hits: list[tuple[str, str]] = []
    resolver.resolved.connect(lambda rid, res: resolved_hits.append((rid, res)))
    resolver.failed.connect(lambda rid, msg: failed_hits.append((rid, msg)))

    req_id = resolver.resolve_async(item, adapter=_Tier2LocalAdapter(), profile=profile)
    ok_res = pump_until(lambda: bool(resolved_hits) or bool(failed_hits), 20.0)
    assert ok_res and not failed_hits, f"Tier 2 resolve failed: hits={resolved_hits} failed={failed_hits}"
    assert resolved_hits[0][0] == req_id
    stream = resolved_hits[0][1]
    assert stream.url == expected_m3u8, f"expected sniffed {expected_m3u8}, got {stream.url!r}"
    assert stream.is_hls is True

    # Verify popup creation was blocked and ad domains were intercepted & blocked
    assert len(created_pages) == 1
    assert popup_result == [None], f"createWindow should return None, got {popup_result!r}"
    with ad_lock:
        seen_blocked = list(blocked_ad_urls)
    for host_marker in ("googletagmanager.com", "creative.myavlive.com", "ads.exoclick.com"):
        assert any(host_marker in u for u in seen_blocked), (
            f"expected {host_marker} to be blocked by interceptRequest, got {seen_blocked!r}"
        )

    # Verify hidden QWebEnginePage was torn down & destroyed immediately upon resolution
    assert resolver._page is None, "resolver._page was not cleared immediately"
    assert resolver._interceptor is None, "resolver._interceptor was not cleared immediately"
    assert resolver._poll.isActive() is False, "resolver._poll stayed active after resolution"
    ok_destroyed = pump_until(
        lambda: destroyed_count[0] >= 1 or not shiboken6.isValid(created_pages[0]),
        5.0,
    )
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()
    assert ok_destroyed, "hidden QWebEnginePage was not destroyed after resolution"
    print("TIER2_SNIFFER_OK", flush=True)

    # 4(b). VhubGateDialog challenge -> normal title auto-verify & clean close
    gate_url = f"http://127.0.0.1:{port}/gate.html"
    dlg = VhubGateDialog(gate_url, kind="cloudflare", profile=profile, site_title="本地测试")
    verified_urls: list[str] = []
    cancelled_events: list[bool] = []
    dlg.verified.connect(verified_urls.append)
    dlg.cancelled.connect(lambda: cancelled_events.append(True))
    dlg.show()
    app.processEvents()

    # Must not prematurely verify while challenge title ("Just a moment...") is displayed
    assert verified_urls == [] and dlg.isVisible()

    ok_verified = pump_until(lambda: len(verified_urls) == 1 and not dlg.isVisible(), 20.0)
    assert ok_verified, (
        f"VhubGateDialog did not auto-verify & close (verified={verified_urls!r}, visible={dlg.isVisible()})"
    )
    assert verified_urls == [gate_url]
    assert cancelled_events == []
    assert dlg._poll_timer.isActive() is False
    print("GATE_DIALOG_OK", flush=True)

    # 5. Teardown & strict zero-non-loopback verification
    resolver.shutdown()
    dlg.shutdown()
    dlg.deleteLater()
    server.shutdown()
    server.server_close()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()

    assert blocked_attempts == [], f"unexpected non-loopback network attempts: {blocked_attempts}"
    print("VHUB-WEBENGINE-SMOKE-OK", flush=True)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)
    """
).lstrip()


def _run_webengine_smoke_subprocess(
    tmp_path: Path,
    *,
    qpa_platform: str,
    disable_sandbox: bool,
) -> subprocess.CompletedProcess[bytes]:
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    tempdir = tmp_path / "temp"
    home = tmp_path / "home"
    for d in (appdata, localappdata, tempdir, home):
        d.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["APPDATA"] = str(appdata)
    env["LOCALAPPDATA"] = str(localappdata)
    env["TEMP"] = str(tempdir)
    env["TMP"] = str(tempdir)
    env["TMPDIR"] = str(tempdir)
    env["USERPROFILE"] = str(home)
    env["HOME"] = str(home)
    env["OG_DISABLE_BRIDGE"] = "1"
    env["OG_SKIP_ONBOARDING"] = "1"
    env["OG_SKIP_UPDATE_CHECK"] = "1"
    env["OG_VISITOR"] = "0"
    env["OG_XHS_BROWSER"] = "0"
    env["OG_INTENT_PROBE"] = "0"
    env["QT_QPA_PLATFORM"] = qpa_platform
    # Route any non-loopback Chromium traffic into dead local port 1 while allowing loopback test server
    env["QTWEBENGINE_CHROMIUM_FLAGS"] = "--proxy-server=http://127.0.0.1:1"
    if disable_sandbox:
        env["QTWEBENGINE_DISABLE_SANDBOX"] = "1"
    else:
        env.pop("QTWEBENGINE_DISABLE_SANDBOX", None)
    env["VHUB_SMOKE_APP_DIR"] = str(appdata)

    return subprocess.run(
        [sys.executable, "-X", "utf8", "-c", _WEBENGINE_TIER2_AND_GATE_SCRIPT],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        timeout=90,
    )


def test_vhub_webengine_tier2_sniffer_and_gate_dialog_smoke(tmp_path: Path) -> None:
    """Isolated subprocess smoke: Tier 2 ad-blocking sniffer + immediate page teardown + VhubGateDialog."""
    if importlib.util.find_spec("PySide6.QtWebEngineWidgets") is None:
        pytest.skip("PySide6.QtWebEngineWidgets unavailable (Lite environment)")

    if sys.platform == "win32":
        proc = _run_webengine_smoke_subprocess(
            tmp_path / "win",
            qpa_platform="windows",
            disable_sandbox=False,
        )
        out = proc.stdout.decode("utf-8", "replace")
        err = proc.stderr.decode("utf-8", "replace")
        if proc.returncode != 0 and "WEBENGINE_READY" not in out:
            proc = _run_webengine_smoke_subprocess(
                tmp_path / "offscreen",
                qpa_platform="offscreen",
                disable_sandbox=True,
            )
            out = proc.stdout.decode("utf-8", "replace")
            err = proc.stderr.decode("utf-8", "replace")
    else:
        proc = _run_webengine_smoke_subprocess(
            tmp_path / "offscreen",
            qpa_platform="offscreen",
            disable_sandbox=True,
        )
        out = proc.stdout.decode("utf-8", "replace")
        err = proc.stderr.decode("utf-8", "replace")

    assert proc.returncode == 0, (
        f"WebEngine Tier 2 / GateDialog smoke failed (rc={proc.returncode}):\n"
        f"--- stdout ---\n{out}\n--- stderr ---\n{err}"
    )
    assert "TIER2_SNIFFER_OK" in out, f"missing TIER2_SNIFFER_OK:\n--- stdout ---\n{out}\n--- stderr ---\n{err}"
    assert "GATE_DIALOG_OK" in out, f"missing GATE_DIALOG_OK:\n--- stdout ---\n{out}\n--- stderr ---\n{err}"
    assert "VHUB-WEBENGINE-SMOKE-OK" in out, (
        f"missing VHUB-WEBENGINE-SMOKE-OK:\n--- stdout ---\n{out}\n--- stderr ---\n{err}"
    )


def test_main_process_never_imported_webengine() -> None:
    """Guard: main pytest process must never load PySide6.QtWebEngineWidgets or QtWebEngineCore."""
    assert "PySide6.QtWebEngineWidgets" not in sys.modules
    assert "PySide6.QtWebEngineCore" not in sys.modules
