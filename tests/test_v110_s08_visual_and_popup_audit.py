"""v1.1.0 S08 Visual Audit Engine 2.0, UnauthorizedPopupSpy & Control Center Source Pool Health tests."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import types

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QImage
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from tests import qt_helpers
from tools.release_gate import FORBIDDEN_DISCLOSURE_RE

REPO_ROOT = Path(__file__).resolve().parents[1]
PCC_PATH = REPO_ROOT / "cozone" / "gui" / "studio" / "page_control_center.py"
AUDIT_PATH = REPO_ROOT / "tools" / "studio_visual_audit.py"
VERIFY_SCREENS_DIR = Path(r"D:\cozone-build\verify-110\screens")


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _flush(qapp: QApplication, ticks: int = 5) -> None:
    for _ in range(ticks):
        qapp.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def _import_audit_module():
    tools_dir = str(REPO_ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import studio_visual_audit  # type: ignore[import-not-found]

    return studio_visual_audit


# ---------------------------------------------------------------------------
# 1. Positive & Negative verification of UnauthorizedPopupSpy
# ---------------------------------------------------------------------------
def test_unauthorized_popup_spy_captures_orphan_setparent_none_and_ignores_safe_widgets(app):
    mod = _import_audit_module()

    class EbookCatalogCard(QFrame):
        """Synthetic catalog card matching real card detachment race conditions."""

    host = QWidget()
    host.setObjectName("authorizedHostWin")
    host.resize(420, 260)
    lay = QVBoxLayout(host)

    # Normal visible child widgets (negative: must NEVER trigger rogue popup)
    normal_lbl = QLabel("Normal Child Label", host)
    normal_lbl.setObjectName("normalChildLbl")
    lay.addWidget(normal_lbl)

    safe_btn = QPushButton("Safe Detach Button", host)
    safe_btn.setObjectName("safeDetachBtn")
    lay.addWidget(safe_btn)

    # Positive 1: shown child detached with setParent(None) + queued ShowWindowRequest
    orphan_card = EbookCatalogCard(host)
    orphan_card.setObjectName("orphanEbookCard")
    orphan_card.setWindowTitle("Orphan Catalog Card")
    lay.addWidget(orphan_card)

    # Positive 2: shown child detached with setParent(None) + explicit Show / ShowWindowRequest
    orphan_btn = QPushButton("Orphan Action", host)
    orphan_btn.setObjectName("orphanPushBtn")
    orphan_btn.setWindowTitle("Rogue Button Window")
    lay.addWidget(orphan_btn)

    with mod.UnauthorizedPopupSpy(app) as spy:
        spy.allow_window(host)
        spy.set_context(
            view="ebook_discover",
            theme="obsidian",
            theme_mode="hot_switch",
            size="1260x830",
            dpi_scale=1.0,
        )
        host.show()
        _flush(app)

        # Negative check 1: showing authorized host + its child widgets yields 0 violations
        assert spy.count == 0

        # Negative check 2: safe hide() -> setParent(None) -> deleteLater() yields 0 violations
        safe_btn.hide()
        safe_btn.setParent(None)
        safe_btn.deleteLater()
        _flush(app)
        assert spy.count == 0

        # Negative check 3: whitelisted QMenu popup yields 0 violations
        menu = QMenu()
        menu.addAction("Authorized Menu Item")
        menu.show()
        _flush(app, 2)
        menu.hide()
        menu.deleteLater()
        _flush(app, 2)
        assert spy.count == 0

        # Positive check 1: setParent(None) + ShowWindowRequest (exact race condition!)
        orphan_card.setParent(None)
        QCoreApplication.postEvent(orphan_card, QEvent(QEvent.Type.ShowWindowRequest))
        _flush(app)

        assert spy.count == 1
        v_card = spy.violations[0]
        assert v_card["kind"] == "rogue_popup"
        assert v_card["widget_class"] == "EbookCatalogCard"
        assert v_card["objectName"] == "orphanEbookCard"
        assert v_card["window_title"] == "Orphan Catalog Card"
        assert v_card["view"] == "ebook_discover"

        # Positive check 2: setParent(None) + show() (QEvent.Type.Show on orphan top-level QPushButton)
        spy.set_context(view="transfers")
        orphan_btn.setParent(None)
        orphan_btn.show()
        _flush(app)

        assert spy.count == 2
        v_btn = spy.violations[1]
        assert v_btn["widget_class"] == "QPushButton"
        assert v_btn["objectName"] == "orphanPushBtn"
        assert v_btn["window_title"] == "Rogue Button Window"
        assert v_btn["view"] == "transfers"
        assert v_btn["event"] == "Show"

        # Positive check 3: unshown parent layout posts ShowWindowRequest before setParent(None) race
        spy.set_context(view="cinema")
        unshown_parent = QWidget()
        u_lay = QVBoxLayout(unshown_parent)
        race_card = EbookCatalogCard(unshown_parent)
        race_card.setObjectName("unshownLayoutRaceCard")
        u_lay.addWidget(race_card)
        race_card.setParent(None)
        QCoreApplication.sendEvent(race_card, QEvent(QEvent.Type.ShowWindowRequest))
        _flush(app)

        captured_names = {item["objectName"] for item in spy.violations}
        assert "unshownLayoutRaceCard" in captured_names

        spy.close_captured_popups()

    for w in (orphan_card, orphan_btn, race_card, unshown_parent, host):
        try:
            w.hide()
            w.close()
            w.deleteLater()
        except RuntimeError:
            pass
    _flush(app)


# ---------------------------------------------------------------------------
# 2. Static hygiene: 0 hardcoded hex colors, 0 forbidden disclosure, <=20 char tooltips, pure LF
# ---------------------------------------------------------------------------
def test_control_center_and_audit_static_hygiene():
    for path in (PCC_PATH, AUDIT_PATH):
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {path.name}"
        assert b"\r\n" not in raw, f"CRLF line endings forbidden in {path.name}"
        text = raw.decode("utf-8")
        assert FORBIDDEN_DISCLOSURE_RE.findall(text) == [], f"Forbidden disclosure in {path.name}"

    pcc_src = PCC_PATH.read_text(encoding="utf-8")
    hex_literals = re.findall(r"#[0-9a-fA-F]{3,8}\b", pcc_src)
    assert hex_literals == [], f"Residual hardcoded hex color(s) in page_control_center.py: {hex_literals}"


# ---------------------------------------------------------------------------
# 3. Real PageControlCenter 4-theme contrast >= 4.5:1, 0 forbidden disclosure, screenshots
# ---------------------------------------------------------------------------
def test_real_control_center_four_theme_contrast_disclosure_and_screenshots(app, tmp_path, monkeypatch):
    mod = _import_audit_module()
    from cozone.gui.studio.theme import studio_theme

    sb_app = tmp_path / "sandbox" / "appdata"
    sb_loc = tmp_path / "sandbox" / "localappdata"
    sb_dl = tmp_path / "sandbox" / "downloads"
    for d in (sb_app, sb_loc, sb_dl):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(sb_app))
    monkeypatch.setenv("LOCALAPPDATA", str(sb_loc))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    with mod.UnauthorizedPopupSpy(app) as spy:
        win = mod._create_studio_window(app, theme="obsidian", sandbox_downloads=sb_dl)
        spy.allow_window(win)
        try:
            win.resize(1260, 830)
            _flush(app, 6)
            mod._navigate_to_page(win, app, "control_health")
            cc = win.page_control

            # Verify 6 canonical domains rendered with 0 forbidden disclosure
            snap = cc.refresh_source_pool_health()
            _flush(app, 4)
            labels = [d["label"] for d in snap["domains"]]
            assert labels == ["影院", "直播", "音乐", "电子书", "网盘", "扩展媒体源"]
            assert all(int(d["enabled"]) > 0 and int(d["total"]) >= int(d["enabled"]) for d in snap["domains"])
            assert cc.reset_breaker_btn.text() == "重置熔断缓存"

            # Runtime UI disclosure scan across every child widget of ControlCenterPage
            for w in [cc, *cc.findChildren(QWidget)]:
                for getter in ("text", "toolTip", "accessibleName", "windowTitle", "placeholderText"):
                    fn = getattr(w, getter, None)
                    if callable(fn):
                        val = str(fn() or "")
                        assert not FORBIDDEN_DISCLOSURE_RE.search(val), (
                            f"Forbidden disclosure in {type(w).__name__}.{getter}: {val!r}"
                        )

            shot_targets: dict[str, Path] = {}
            for theme_name in ("obsidian", "midnight", "alabaster", "paper"):
                spy.set_context(view="control:health", theme=theme_name)
                studio_theme.apply(theme_name, reduced_motion=True, motion_feel="reduced", app=app)
                cc.select_tab("health")
                _flush(app, 6)

                res = mod.audit_widget_tree(
                    win,
                    page="control:health",
                    theme=theme_name,
                    theme_mode="hot_switch",
                    size_label="1260x830",
                    dpi_scale=1.0,
                )
                assert res["inspected_text_widgets"] >= 30
                assert res["contrast_violations"] == [], (
                    f"Contrast < 4.5:1 on {theme_name}: {res['contrast_violations']}"
                )
                assert res["overlap_violations"] == [], (
                    f"Overlap on {theme_name}: {res['overlap_violations']}"
                )
                assert res["clip_violations"] == [], (
                    f"Clip on {theme_name}: {res['clip_violations']}"
                )

                if theme_name in ("obsidian", "alabaster"):
                    local_png = tmp_path / f"S08_control_center_{theme_name}.png"
                    assert mod._capture_screenshot(win, local_png)
                    img = QImage(str(local_png))
                    assert not img.isNull() and img.width() == 1260 and img.height() == 830
                    shot_targets[theme_name] = local_png
                    if VERIFY_SCREENS_DIR.parent.exists():
                        VERIFY_SCREENS_DIR.mkdir(parents=True, exist_ok=True)
                        dest_png = VERIFY_SCREENS_DIR / f"S08_control_center_{theme_name}.png"
                        dest_png.write_bytes(local_png.read_bytes())

            assert set(shot_targets.keys()) == {"obsidian", "alabaster"}
            assert spy.count == 0, f"Unexpected rogue popups during ControlCenter audit: {spy.violations}"
        finally:
            mod._shutdown_studio_window(app, win)


# ---------------------------------------------------------------------------
# 4. Soft-import source_health_router + idempotent circuit-breaker reset
# ---------------------------------------------------------------------------
def test_source_health_router_soft_import_and_idempotent_breaker_reset(app, tmp_path, monkeypatch):
    mod = _import_audit_module()
    from cozone.core import bt_source_health, netdisk_search_store, netdisk_source_health, vhub_registry

    sb_app = tmp_path / "sandbox_breaker" / "appdata"
    sb_loc = tmp_path / "sandbox_breaker" / "localappdata"
    sb_dl = tmp_path / "sandbox_breaker" / "downloads"
    for d in (sb_app, sb_loc, sb_dl):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(sb_app))
    monkeypatch.setenv("LOCALAPPDATA", str(sb_loc))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    win = mod._create_studio_window(app, theme="obsidian", sandbox_downloads=sb_dl)
    try:
        mod._navigate_to_page(win, app, "control_health")
        cc = win.page_control
        base = sb_app / "COZONE"
        base.mkdir(parents=True, exist_ok=True)

        # Trip real cooldowns across Netdisk, BT, and Extension Media (VHub) trackers
        nd_sources = netdisk_search_store.NetdiskSourceStore(base).load()
        target_nd_id = next(s.id for s in nd_sources if s.enabled)
        nd_health = netdisk_source_health.NetdiskSourceHealth(base, fail_threshold=2)
        nd_health.record_error(target_nd_id, "timeout")
        assert nd_health.record_error(target_nd_id, "timeout") is True
        assert nd_health.is_cooled_down(target_nd_id) is True

        bt_cb = bt_source_health.SourceCircuitBreaker(base, fail_threshold=2)
        bt_cb.record_failure("bt_demo_node", "HTTP 503")
        assert bt_cb.record_failure("bt_demo_node", "HTTP 503") is True
        assert bt_cb.is_cooled_down("bt_demo_node") is True

        vh_active = vhub_registry.active_sources()
        ht = vhub_registry.health_tracker()
        ht.reset()
        vh_mirror = ""
        if vh_active:
            adp0 = vhub_registry.get_adapter(vh_active[0].key)
            mirrors0 = tuple(getattr(adp0, "mirrors", ()) or ())
            vh_mirror = mirrors0[0] if mirrors0 else str(getattr(vh_active[0], "entry_url", "") or "")
            if vh_mirror:
                for _ in range(3):
                    ht.record_failure(vh_active[0].key, vh_mirror)
                assert ht.is_in_cooldown(vh_active[0].key, vh_mirror) is True

        snap_tripped = cc.refresh_source_pool_health()
        _flush(app, 3)
        assert snap_tripped["total_cooldown"] >= 1

        # First click on "重置熔断缓存": recovers all cooled-down nodes
        res1 = cc.reset_source_circuit_breakers()
        _flush(app, 3)
        assert res1["ok"] is True
        assert res1["recovered"] >= 2
        assert netdisk_source_health.NetdiskSourceHealth(base).is_cooled_down(target_nd_id) is False
        assert bt_source_health.SourceCircuitBreaker(base).is_cooled_down("bt_demo_node") is False
        if vh_active and vh_mirror:
            assert ht.is_in_cooldown(vh_active[0].key, vh_mirror) is False
        assert cc.collect_source_pool_health()["total_cooldown"] == 0

        # Second & third calls: strictly idempotent (0 errors, 0 recovered, 0 cooldown)
        res2 = cc.reset_source_circuit_breakers()
        res3 = cc.reset_source_circuit_breakers()
        assert res2["ok"] is True and res2["recovered"] == 0
        assert res3["ok"] is True and res3["recovered"] == 0

        # Soft-import verification when cozone.core.source_health_router is merged/present
        reset_calls: list[str] = []
        fake_router = types.ModuleType("cozone.core.source_health_router")
        fake_router.collect_source_pool_health = lambda base_dir=None: {  # type: ignore[attr-defined]
            "cinema": {"enabled": 28, "total": 32, "avg_latency_ms": 115, "cooldown_count": 1},
            "live": {"enabled": 20, "total": 20, "avg_latency_ms": 92, "cooldown_count": 0},
            "music": {"enabled": 12, "total": 12, "avg_latency_ms": 134, "cooldown_count": 0},
            "ebook": {"enabled": 59, "total": 59, "avg_latency_ms": 168, "cooldown_count": 0},
            "netdisk": {"enabled": 8, "total": 11, "avg_latency_ms": 210, "cooldown_count": 2},
            "portal": {"enabled": 34, "total": 44, "avg_latency_ms": 240, "cooldown_count": 0},
        }
        fake_router.reset_all_breakers = lambda base_dir=None: (reset_calls.append("reset"), 3)[1]  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "cozone.core.source_health_router", fake_router)

        snap_router = cc.refresh_source_pool_health()
        _flush(app, 3)
        assert snap_router["router_active"] is True
        assert snap_router["total_cooldown"] == 3
        by_key = {d["key"]: d for d in snap_router["domains"]}
        assert by_key["cinema"]["enabled"] == 28 and by_key["cinema"]["avg_ms"] == 115
        assert by_key["portal"]["label"] == "扩展媒体源" and by_key["portal"]["avg_ms"] == 240

        for w in cc.source_pool_card.findChildren(QWidget):
            txt = getattr(w, "text", lambda: "")() or ""
            assert not FORBIDDEN_DISCLOSURE_RE.search(str(txt))

        res_router = cc.reset_source_circuit_breakers()
        assert res_router["router_used"] is True
        assert res_router["recovered"] >= 3
        assert reset_calls == ["reset"]
    finally:
        mod._shutdown_studio_window(app, win)


# ---------------------------------------------------------------------------
# 5. Audit Engine 2.0 Transfers + CinemaPlayerWindow + Report Schema 2.0
# ---------------------------------------------------------------------------
def test_visual_audit_2_0_transfers_and_cinema_player_window_schema(app, tmp_path, monkeypatch):
    mod = _import_audit_module()

    parser = mod._build_arg_parser()
    parsed = parser.parse_args(["--out-dir", str(tmp_path), "--fail-on-rogue-popups"])
    assert parsed.fail_on_rogue_popups is True

    sb_app = tmp_path / "sandbox_e2e" / "appdata"
    sb_loc = tmp_path / "sandbox_e2e" / "localappdata"
    out_dir = tmp_path / "audit_v2_out"
    sb_app.mkdir(parents=True, exist_ok=True)
    sb_loc.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(sb_app))
    monkeypatch.setenv("LOCALAPPDATA", str(sb_loc))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    report = mod.run_visual_audit(
        out_dir=out_dir,
        themes=("obsidian", "midnight", "alabaster", "paper"),
        sizes=("1260x830",),
        dpi_scales=(1.0,),
        pages=("transfers", "control"),
        run_dpi_subprocesses=False,
        audit_secondary_windows=True,
        fail_on_rogue_popups=True,
        app=app,
    )

    loaded = json.loads((out_dir / "visual-audit-report.json").read_text(encoding="utf-8"))
    assert loaded["contrast_violations"] == 0
    assert loaded["overlap_violations"] == 0
    assert loaded["clip_violations"] == 0
    assert loaded["rogue_popup_violations"] == []
    assert loaded["summary"]["rogue_popups"] == 0
    assert "CinemaPlayerWindow" in loaded["secondary_windows"]
    cpw_info = loaded["secondary_windows"]["CinemaPlayerWindow"]
    assert cpw_info["instantiated"] is True
    assert set(cpw_info["themes_audited"]) == {"obsidian", "midnight", "alabaster", "paper"}
    assert cpw_info["contrast_violations"] == 0
    assert report["summary"]["rogue_popups"] == 0

    # Verify CLI --fail-on-rogue-popups returns 1 when rogue_popups > 0 and 0 when rogue_popups == 0
    fake_clean = {
        "themes": ["obsidian"],
        "sizes": ["1260x830"],
        "dpi_scales": [1.0],
        "pages_audited": ["transfers"],
        "contrast_violations": 0,
        "overlap_violations": 0,
        "clip_violations": 0,
        "disabled_contrast_count": 0,
        "screenshots": [],
        "elapsed_seconds": 0.1,
        "summary": {"rogue_popups": 0},
    }
    fake_dirty = {**fake_clean, "summary": {"rogue_popups": 1}}

    monkeypatch.setattr(mod, "run_visual_audit", lambda **_kw: fake_clean)
    assert mod.main(["--out-dir", str(out_dir), "--fail-on-rogue-popups"]) == 0

    monkeypatch.setattr(mod, "run_visual_audit", lambda **_kw: fake_dirty)
    assert mod.main(["--out-dir", str(out_dir), "--fail-on-rogue-popups"]) == 1
    assert mod.main(["--out-dir", str(out_dir)]) == 0

