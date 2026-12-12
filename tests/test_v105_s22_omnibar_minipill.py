"""TDD regression suite for S22: MiniPill, OmniBar HiDPI/4-theme hardening & motion lifecycle guards."""
from __future__ import annotations

import os
from pathlib import Path
import time
from types import SimpleNamespace

import pytest
import shiboken6

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetrics, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QFrame,
    QLabel,
    QLineEdit,
    QPushButton,
    QWidget,
)

from cozone.core import settings as S
from cozone.core.search_history_store import shared_search_history_store
from cozone.gui.studio import motion as M
from cozone.gui.studio.mini_pill import MiniFloatingPill, QuickHelpOverlay
from cozone.gui.studio.omnibar import IntentPopover, OmniBar, WorkspaceSwitcherPopover
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests import qt_helpers


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


def _rel_luminance(col: QColor) -> float:
    def _lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(col.redF()) + 0.7152 * _lin(col.greenF()) + 0.0722 * _lin(col.blueF())


def _wcag_contrast(fg: QColor, bg: QColor) -> float:
    l1, l2 = _rel_luminance(fg), _rel_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _extract_qss_color(qss: str, prop: str) -> QColor | None:
    import re

    pat = re.compile(rf"(?<![-\w]){re.escape(prop)}\s*:\s*([^;}}]+)")
    matches = pat.findall(qss or "")
    for raw in reversed(matches):
        val = raw.strip()
        if val.startswith("#"):
            c = QColor(val)
            if c.isValid():
                return c
    return None


def _effective_fg_color(widget: QWidget) -> QColor:
    qss_col = _extract_qss_color(widget.styleSheet(), "color")
    if qss_col is not None:
        return qss_col
    role = str(widget.property("role") or "").strip()
    if role == "muted":
        return QColor(studio_theme.token("muted"))
    if role == "subtle":
        return QColor(studio_theme.token("subtle"))
    if role == "heading":
        return QColor(studio_theme.token("subtle"))
    if role in ("err", "danger", "err_strong"):
        return QColor(studio_theme.token("err"))
    if role in ("warn", "warn_strong"):
        return QColor(studio_theme.token("warn"))
    if role == "ok":
        return QColor(studio_theme.token("ok"))
    if isinstance(widget, QPushButton):
        tier = str(widget.property("tier") or "").strip()
        if tier == "primary":
            return QColor("#09090b" if studio_theme.is_dark else "#ffffff")
        if tier == "ghost" or bool(widget.property("pill")):
            return QColor(studio_theme.token("muted"))
    return QColor(studio_theme.token("text"))


def _effective_bg_color(widget: QWidget, default_token: str = "card") -> QColor:
    cur: QWidget | None = widget
    while cur is not None:
        qss_bg = _extract_qss_color(cur.styleSheet(), "background") or _extract_qss_color(
            cur.styleSheet(), "background-color"
        )
        if qss_bg is not None and qss_bg.alpha() >= 200:
            return qss_bg
        if isinstance(cur, QPushButton):
            tier = str(cur.property("tier") or "").strip()
            if tier == "primary":
                return QColor("#ffffff" if studio_theme.is_dark else "#09090b")
            if tier not in ("ghost", "win", "win_close") and not bool(cur.property("pill")) and cur.objectName() not in (
                "studioWorkspaceBtn",
                "studioWorkspaceItem",
                "studioSearchHistoryPickBtn",
                "studioSearchHistoryDelBtn",
                "studioSearchHistoryClearBtn",
            ):
                return QColor(studio_theme.token("card2"))
        if isinstance(cur, QLineEdit):
            return QColor(studio_theme.token("input"))
        if cur.objectName() == "studioTopBar":
            return QColor(studio_theme.token("surface"))
        if cur.objectName() in ("studioPopover", "studioWorkspacePopover", "studioMiniPill", "studioModalCard"):
            return QColor(studio_theme.token("card"))
        if cur.objectName() == "studioHelpContextBox":
            return QColor(studio_theme.token("card2"))
        if cur.objectName() == "studioSearchHistoryChip":
            return QColor(studio_theme.token("card2"))
        cur = cur.parentWidget()
    return QColor(studio_theme.token(default_token))


def _make_stub_host(tmp_path: Path):
    sched = SimpleNamespace(
        paused=False,
        tasks={},
        total_speed=lambda: 0.0,
    )
    settings_obj = S.Settings(out_dir=str(tmp_path / "dl"))

    def analyse_text(raw: str) -> dict:
        low = raw.strip().lower()
        if "pan.quark.cn" in low:
            cand = SimpleNamespace(url="https://pan.quark.cn/s/demo123", raw_url=raw, platform="quark")
            return {
                "count": 1,
                "platforms": ["quark"],
                "candidates": [cand],
                "needs_netdisk_code": True,
                "restored_count": 0,
            }
        if low.startswith(("http://", "https://")):
            cand = SimpleNamespace(url=raw.strip(), raw_url=raw, platform="unknown")
            return {
                "count": 1,
                "platforms": ["unknown"],
                "candidates": [cand],
                "needs_netdisk_code": False,
                "restored_count": 0,
            }
        return {"count": 0, "platforms": [], "candidates": [], "needs_netdisk_code": False}

    return SimpleNamespace(
        s=settings_obj,
        sched=sched,
        analyse_text=analyse_text,
        unread_notice_count=lambda: 0,
    )


@pytest.fixture(autouse=True)
def _restore_theme_and_motion(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    prev_pref = studio_theme.preference
    prev_accent = studio_theme.accent_key
    prev_density = studio_theme.density
    prev_scale = studio_theme.scale_pct
    prev_reduced = studio_theme.reduced_motion
    prev_feel = studio_theme.motion_feel
    prev_font = QFont(qapp.font())
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    try:
        yield
    finally:
        M.set_force_motion_for_tests(False)
        qapp.setFont(prev_font)
        studio_theme.apply(
            prev_pref,
            app=qapp,
            accent=prev_accent,
            density=prev_density,
            scale=prev_scale,
            reduced_motion=prev_reduced,
            motion_feel=prev_feel,
        )
        _flush(qapp)


# ---------------------------------------------------------------------------
# 1. Live 4-Theme Binding & WCAG Contrast >= 4.5:1
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_minipill_quickhelp_omnibar_popovers_wcag_contrast_all_4_themes(
    qapp: QApplication, tmp_path: Path, theme_name: str
) -> None:
    studio_theme.apply(theme_name, app=qapp, accent="cobalt", density="comfortable", scale=100)
    _flush(qapp)

    host_win = QWidget()
    host_win.setObjectName("ogStudioRoot")
    host_win.resize(940, 620)
    host_obj = _make_stub_host(tmp_path)

    bar = OmniBar(host_obj, host_win)
    bar.setGeometry(0, 0, 940, bar.height())
    bar.set_workspace_mode("grab")
    pop = bar.attach_popover(host_win)
    pop.auto_probe = False
    ws_pop = WorkspaceSwitcherPopover(host_win, bar.workspace_btn)
    help_ov = QuickHelpOverlay(host_win)
    pill = MiniFloatingPill(None)

    try:
        # All 5 components MUST implement apply_theme() and bind via _bind_theme_changed
        for comp in (bar, pop, ws_pop, help_ov, pill):
            assert hasattr(comp, "apply_theme") and callable(comp.apply_theme), (
                f"{type(comp).__name__} must expose apply_theme()"
            )
            assert hasattr(comp, "_unbind_theme") and callable(comp._unbind_theme), (
                f"{type(comp).__name__} must bind via _bind_theme_changed"
            )

        host_win.show()
        pill.update_metrics(speed_bps=6_800_000, running=2, queued=3, avg_pct=58.0, paused=False)
        pill.show()

        # Show speed readout in OmniBar too
        host_obj.sched.total_speed = lambda: 4_200_000.0
        host_obj.sched.tasks = {"t1": SimpleNamespace(status="running")}
        bar.refresh_status()

        # Populate search history and show IntentPopover in both history & netdisk link states
        shared_search_history_store().clear("omnibar")
        shared_search_history_store().record("omnibar", "太空漫游纪录片")
        shared_search_history_store().record("omnibar", "无损交响乐合集")
        assert pop.show_recent_history() is True
        ws_pop.popup()
        help_ov.popup()
        _flush(qapp)

        # Verify WCAG contrast >= 4.5:1 for ALL visible text widgets across all 5 components
        for root_name, root_w, def_bg in (
            ("MiniFloatingPill", pill, "card"),
            ("QuickHelpOverlay", help_ov, "card"),
            ("OmniBar", bar, "surface"),
            ("IntentPopover(history)", pop, "card"),
            ("WorkspaceSwitcherPopover", ws_pop, "card"),
        ):
            for w in root_w.findChildren(QWidget):
                if not w.isVisible() or not w.isEnabled():
                    continue
                if not isinstance(w, (QLabel, QPushButton, QLineEdit)):
                    continue
                text = w.text().strip() if hasattr(w, "text") else ""
                if isinstance(w, QLineEdit):
                    text = text or w.placeholderText().strip()
                if not text:
                    continue
                fg = _effective_fg_color(w)
                bg = _effective_bg_color(w, def_bg)
                ratio = _wcag_contrast(fg, bg)
                assert ratio >= 4.5, (
                    f"[{theme_name}] {root_name}.{type(w).__name__}({w.objectName()!r}, {text!r}): "
                    f"fg={fg.name()} bg={bg.name()} contrast={ratio:.2f} < 4.5"
                )

        # Now inspect IntentPopover in netdisk analysis state (Chinese placeholder on pwd_edit + submit_btn)
        pop.show_analysis("https://pan.quark.cn/s/demo123", host_obj.analyse_text("https://pan.quark.cn/s/demo123"), host_obj)
        _flush(qapp)
        assert pop.pwd_edit.isVisible()
        ph_col = pop.pwd_edit.palette().color(pop.pwd_edit.palette().ColorRole.PlaceholderText)
        inp_bg = _effective_bg_color(pop.pwd_edit, "input")
        assert _wcag_contrast(ph_col, inp_bg) >= 4.5, (
            f"[{theme_name}] pwd_edit placeholder contrast {_wcag_contrast(ph_col, inp_bg):.2f} < 4.5"
        )
        sub_fg = _effective_fg_color(pop.submit_btn)
        sub_bg = _effective_bg_color(pop.submit_btn, "card")
        assert _wcag_contrast(sub_fg, sub_bg) >= 4.5

        # Hot-switch theme to another mode and ensure live update fires cleanly
        other_theme = "paper" if theme_name != "paper" else "obsidian"
        studio_theme.apply(other_theme, app=qapp)
        _flush(qapp)
        assert not pill.grab().isNull()
        assert not host_win.grab().isNull()
    finally:
        ws_pop.dismiss()
        pop.dismiss()
        help_ov.dismiss()
        bar.shutdown()
        pill.close()
        pill.deleteLater()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 2. QFontMetrics.boundingRect HiDPI Dynamic Heights & 940x620 Zero Clipping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dpi_scale", [1.0, 1.25, 1.5, 2.0])
def test_hidpi_dynamic_heights_zero_vertical_clipping_and_narrow_940x620(
    qapp: QApplication, tmp_path: Path, dpi_scale: float
) -> None:
    studio_theme.apply("obsidian", app=qapp, accent="cobalt", density="comfortable", scale=100)
    base_font = QFont(qapp.font())
    scaled_font = QFont(base_font)
    scaled_font.setPointSizeF(round(9.5 * dpi_scale, 2))
    qapp.setFont(scaled_font)
    _flush(qapp)

    host_win = QWidget()
    host_win.setObjectName("ogStudioRoot")
    host_win.resize(940, 620)
    host_obj = _make_stub_host(tmp_path)
    host_obj.sched.total_speed = lambda: 12_800_000.0
    host_obj.sched.tasks = {"t1": SimpleNamespace(status="running")}

    bar = OmniBar(host_obj, host_win)
    bar.set_compact(True)
    bar.set_workspace_mode("grab")
    bar.apply_theme()
    bar.setGeometry(0, 0, 940, bar.height())

    pop = bar.attach_popover(host_win)
    pop.auto_probe = False
    ws_pop = WorkspaceSwitcherPopover(host_win, bar.workspace_btn)
    help_ov = QuickHelpOverlay(host_win)
    pill = MiniFloatingPill(None)

    try:
        host_win.show()
        bar.refresh_status()
        pill.update_metrics(speed_bps=12_800_000.0, running=2, queued=5, avg_pct=72.0, paused=False)
        pill.show()
        _flush(qapp)

        # At 100% scale, OmniBar height stays in legacy compact range (48, 52)
        if dpi_scale == 1.0:
            assert bar.height() in (48, 52)

        def _assert_no_vertical_clip(widget: QWidget, sample: str, label: str) -> None:
            fm = QFontMetrics(widget.font())
            br_h = fm.boundingRect(sample).height()
            req_h = max(fm.height(), br_h)
            cr_h = widget.contentsRect().height()
            assert cr_h >= req_h, (
                f"[scale={dpi_scale}] {label} clipped: contentsRect.h={cr_h} < req={req_h} "
                f"(widget.h={widget.height()}, fm.h={fm.height()}, br.h={br_h})"
            )

        # 1) OmniBar: input, workspace title, speed readout
        _assert_no_vertical_clip(bar.input, "粘贴下载链接中文Agqy", "OmniBar.input")
        _assert_no_vertical_clip(bar._brand_title, "电子书", "OmniBar._brand_title")
        _assert_no_vertical_clip(bar.speed_btn, bar.speed_btn.text(), "OmniBar.speed_btn")

        # 940px narrow window: visible OmniBar top-level interactive children must fit inside bar without overlap
        bar_controls = [
            w for w in (bar.rail_btn, bar.workspace_btn, bar.input, bar.speed_btn, bar.mini_btn, bar.help_btn, bar.theme_btn)
            if w.isVisible()
        ]
        for ctrl in bar_controls:
            assert bar.rect().contains(ctrl.geometry()), (
                f"[scale={dpi_scale}] {ctrl.objectName() or type(ctrl).__name__} overflows 940px OmniBar: "
                f"{ctrl.geometry()} not in {bar.rect()}"
            )
        for i, a in enumerate(bar_controls):
            for b in bar_controls[i + 1 :]:
                assert not a.geometry().intersects(b.geometry()), (
                    f"[scale={dpi_scale}] OmniBar controls overlap at 940px: {a.geometry()} vs {b.geometry()}"
                )

        # 2) MiniFloatingPill speed & sub readouts
        _assert_no_vertical_clip(pill.speed_lbl, pill.speed_lbl.text(), "MiniFloatingPill.speed_lbl")
        _assert_no_vertical_clip(pill.sub_lbl, pill.sub_lbl.text(), "MiniFloatingPill.sub_lbl")
        assert pill.height() >= pill.speed_lbl.height() + pill.sub_lbl.height() + 10

        # 3) IntentPopover: Chinese placeholder pwd_edit + submit button + search history chips
        shared_search_history_store().clear("omnibar")
        shared_search_history_store().record("omnibar", "星际穿越原盘")
        shared_search_history_store().record("omnibar", "古典无损音乐")
        assert pop.show_recent_history() is True
        _flush(qapp)
        assert host_win.rect().contains(pop.geometry()), (
            f"[scale={dpi_scale}] IntentPopover(history) overflows 940x620: {pop.geometry()}"
        )
        pick_btns = pop.history_bar.findChildren(QPushButton, "studioSearchHistoryPickBtn")
        assert len(pick_btns) >= 2
        for pb in pick_btns:
            _assert_no_vertical_clip(pb, pb.text(), "SearchHistoryChip.pick_btn")
            assert pb.width() >= QFontMetrics(pb.font()).horizontalAdvance(pb.text()) + 8, (
                f"[scale={dpi_scale}] SearchHistoryChip horizontal clip: w={pb.width()} for {pb.text()!r}"
            )
        for chip in pop.history_bar.findChildren(QFrame, "studioSearchHistoryChip"):
            db = chip.findChild(QPushButton, "studioSearchHistoryDelBtn")
            assert db is not None and chip.rect().contains(db.geometry()), (
                f"[scale={dpi_scale}] SearchHistoryChip del_btn clipped: {db.geometry()} not in {chip.rect()}"
            )
        clr_btn = pop.history_bar.findChild(QPushButton, "studioSearchHistoryClearBtn")
        assert clr_btn is not None
        _assert_no_vertical_clip(clr_btn, clr_btn.text(), "SearchHistoryChip.clear_btn")

        pop.show_analysis("https://pan.quark.cn/s/demo123", host_obj.analyse_text("https://pan.quark.cn/s/demo123"), host_obj)
        _flush(qapp)
        assert host_win.rect().contains(pop.geometry()), (
            f"[scale={dpi_scale}] IntentPopover(analysis) overflows 940x620: {pop.geometry()}"
        )
        _assert_no_vertical_clip(pop.pwd_edit, pop.pwd_edit.placeholderText(), "IntentPopover.pwd_edit")
        _assert_no_vertical_clip(pop.submit_btn, pop.submit_btn.text(), "IntentPopover.submit_btn")

        # 4) WorkspaceSwitcherPopover inside 940x620
        ws_pop.popup()
        _flush(qapp)
        assert host_win.rect().contains(ws_pop.geometry()), (
            f"[scale={dpi_scale}] WorkspaceSwitcherPopover overflows 940x620: {ws_pop.geometry()}"
        )
        for ws_id, btn in ws_pop._item_btns.items():
            for lbl in btn.findChildren(QLabel):
                if lbl.text().strip():
                    _assert_no_vertical_clip(lbl, lbl.text(), f"WorkspaceItem[{ws_id}]")

        # 5) QuickHelpOverlay inside 940x620
        help_ov.popup()
        _flush(qapp)
        assert host_win.rect().contains(help_ov.geometry()), (
            f"[scale={dpi_scale}] QuickHelpOverlay overflows 940x620: {help_ov.geometry()}"
        )
        _assert_no_vertical_clip(help_ov._close_btn, help_ov._close_btn.text(), "QuickHelpOverlay._close_btn")
    finally:
        ws_pop.dismiss()
        pop.dismiss()
        help_ov.dismiss()
        bar.shutdown()
        pill.close()
        pill.deleteLater()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 3. MiniPill Screen availableGeometry Boundary Clamping
# ---------------------------------------------------------------------------


def test_minipill_screen_available_geometry_clamping(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    avail = QRect(48, 40, 1000, 640)
    fake_screen = SimpleNamespace(availableGeometry=lambda: QRect(avail))
    monkeypatch.setattr("cozone.gui.studio.mini_pill.QGuiApplication.screenAt", lambda _pt: fake_screen)
    monkeypatch.setattr("cozone.gui.studio.mini_pill.QGuiApplication.primaryScreen", lambda: fake_screen)

    pill = MiniFloatingPill(None)
    try:
        assert hasattr(pill, "clamp_to_screen") and callable(pill.clamp_to_screen)

        # Far top-left (outside taskbar/dock inset) clamps into availableGeometry + margin
        pill.move(-400, -300)
        pill.show()
        _flush(qapp)
        assert avail.contains(pill.frameGeometry()), f"Pill escaped avail on show: {pill.frameGeometry()} vs {avail}"
        assert pill.x() >= avail.left() + 8
        assert pill.y() >= avail.top() + 8

        # Far bottom-right clamps cleanly inside availableGeometry
        pill.move(9999, 9999)
        pill.clamp_to_screen(margin=8)
        assert avail.contains(pill.frameGeometry())
        assert pill.x() + pill.width() <= avail.right() + 1 - 8
        assert pill.y() + pill.height() <= avail.bottom() + 1 - 8

        # Snap near right edge
        pill.move(avail.right() - pill.width() - 12, avail.top() + 120)
        pill.snap_to_screen_edge(margin=8, threshold=24)
        assert pill.x() == avail.right() + 1 - pill.width() - 8
        assert avail.contains(pill.frameGeometry())

        # Narrow screen smaller than pill + 2*margin must never produce negative/NaN overflow
        tiny_avail = QRect(10, 20, max(200, pill.width() + 4), max(80, pill.height() + 4))
        tiny_screen = SimpleNamespace(availableGeometry=lambda: QRect(tiny_avail))
        monkeypatch.setattr("cozone.gui.studio.mini_pill.QGuiApplication.screenAt", lambda _pt: tiny_screen)
        monkeypatch.setattr("cozone.gui.studio.mini_pill.QGuiApplication.primaryScreen", lambda: tiny_screen)
        pill.move(5000, 5000)
        pill.clamp_to_screen(margin=8)
        assert tiny_avail.contains(pill.frameGeometry())
    finally:
        pill.close()
        pill.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 4. Complete accessibleName & Keyboard Reachability
# ---------------------------------------------------------------------------


def test_complete_accessible_names_and_keyboard_reachability(qapp: QApplication, tmp_path: Path) -> None:
    host_win = QWidget()
    host_win.resize(940, 620)
    host_obj = _make_stub_host(tmp_path)
    bar = OmniBar(host_obj, host_win)
    bar.set_workspace_mode("grab")
    pop = bar.attach_popover(host_win)
    pop.auto_probe = False
    ws_pop = WorkspaceSwitcherPopover(host_win, bar.workspace_btn)
    help_ov = QuickHelpOverlay(host_win)
    pill = MiniFloatingPill(None)

    try:
        # Preserve OmniBar.input copy-guard lock: empty placeholder + non-empty accessibleName
        assert bar.input.placeholderText() == ""
        assert bar.input.accessibleName().strip() != ""
        assert bar.help_btn.accessibleName() == "问号"

        # Every interactive button & input across all 5 widgets must have non-empty accessibleName & TabFocus
        shared_search_history_store().clear("omnibar")
        shared_search_history_store().record("omnibar", "太空漫游")
        shared_search_history_store().record("omnibar", "古典交响")
        assert pop.show_recent_history() is True
        _flush(qapp)

        for comp in (bar, pop, ws_pop, help_ov, pill):
            assert comp.accessibleName().strip() != "", f"{type(comp).__name__} missing accessibleName"
            ctrls = list(comp.findChildren(QPushButton)) + list(comp.findChildren(QLineEdit))
            assert ctrls, f"{type(comp).__name__} expected interactive controls"
            for ctrl in ctrls:
                assert ctrl.accessibleName().strip() != "", (
                    f"{type(comp).__name__}.{type(ctrl).__name__}({ctrl.objectName()!r}, {ctrl.text()!r}) "
                    "missing accessibleName"
                )
                assert bool(ctrl.focusPolicy() & Qt.TabFocus), (
                    f"{type(comp).__name__}.{type(ctrl).__name__}({ctrl.objectName()!r}) not keyboard-reachable"
                )
        pop.dismiss()

        # MiniFloatingPill keyboard shortcuts: Space -> pause toggle, Return -> restore, Esc -> hide
        paused_hits: list[int] = []
        restore_hits: list[int] = []
        pill.toggle_pause_requested.connect(lambda: paused_hits.append(1))
        pill.restore_requested.connect(lambda: restore_hits.append(1))
        pill.show()
        pill.setFocus()
        _flush(qapp)
        QApplication.sendEvent(pill, QKeyEvent(QEvent.KeyPress, Qt.Key_Space, Qt.NoModifier))
        QApplication.sendEvent(pill, QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier))
        assert paused_hits == [1]
        assert restore_hits == [1]
        QApplication.sendEvent(pill, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
        assert not pill.isVisible()

        # QuickHelpOverlay keyboard popup/Escape dismiss
        host_win.show()
        bar.input.setFocus()
        _flush(qapp)
        help_ov.popup()
        _flush(qapp)
        assert help_ov.isVisible()
        QApplication.sendEvent(help_ov, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
        _flush(qapp)
        assert not help_ov.isVisible()

        # WorkspaceSwitcherPopover keyboard Up/Down + Escape
        ws_pop.popup()
        _flush(qapp)
        assert ws_pop.isVisible()
        QApplication.sendEvent(ws_pop, QKeyEvent(QEvent.KeyPress, Qt.Key_Down, Qt.NoModifier))
        QApplication.sendEvent(ws_pop, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
        _flush(qapp)
        assert not ws_pop.isVisible()
    finally:
        bar.shutdown()
        pill.close()
        pill.deleteLater()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 5. motion.py: shiboken6.isValid Lifecycle Guards, stop_animations_for, Reduced Motion
# ---------------------------------------------------------------------------


def test_motion_stop_animations_for_active_teardown(qapp: QApplication) -> None:
    assert hasattr(M, "stop_animations_for") and callable(M.stop_animations_for)

    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")
    host = QWidget()
    host.resize(400, 300)
    child = QWidget(host)
    child.resize(120, 40)
    skel = M.ShimmerSkeleton(host, rows=2, card_height=40)
    clk = M.attach_window_frame_clock(host, allow_offscreen=True)
    hover_ctrl = M.attach_console_hover(child)

    prop_done: list[int] = []
    var_done: list[int] = []
    spring_done: list[int] = []
    delay_done: list[int] = []

    try:
        host.show()
        child.show()
        skel.show()
        _flush(qapp)

        anim_p = M.animate_property(
            child, b"geometry", QRect(0, 0, 120, 40), QRect(40, 40, 120, 40), duration=400, on_finished=lambda: prop_done.append(1)
        )
        anim_v = M.animate_variant(
            child, "alpha", 0.0, 1.0, lambda _v: None, duration=400, on_finished=lambda: var_done.append(1)
        )
        drv = M.animate_spring(
            child, "pos_x", 0.0, 100.0, lambda _v: None, on_finished=lambda: spring_done.append(1)
        )
        assert anim_p is not None and anim_v is not None and drv is not None
        assert clk.diagnostics()["active_subscribers"] >= 1

        if hasattr(M, "schedule_guarded_delay"):
            tmr = M.schedule_guarded_delay(child, 300, lambda: delay_done.append(1), key="d1")
            assert tmr is not None and tmr.isActive()

        hover_ctrl._retarget(1.0)
        assert hover_ctrl.active is True

        stopped = M.stop_animations_for(host)
        assert stopped >= 3
        assert getattr(child, "_og_prop_anims", {}) == {}
        assert getattr(child, "_og_var_anims", {}) == {}
        assert getattr(child, "_og_spring_anims", {}) == {}
        assert getattr(child, "_og_delay_timers", {}) == {}
        assert drv._closed is True
        assert hover_ctrl.active is False
        assert clk.diagnostics()["active_subscribers"] == 0
        assert skel._anim.state() != skel._anim.State.Running

        # Stopped animations must NOT fire on_finished callbacks
        _flush(qapp, 6)
        assert prop_done == []
        assert var_done == []
        assert spring_done == []
        assert delay_done == []

        # Safe no-op on None
        assert M.stop_animations_for(None) == 0
    finally:
        clk.close()
        host.close()
        host.deleteLater()
        _flush(qapp, 6)


def test_motion_shiboken_isvalid_guards_on_deleted_widgets(qapp: QApplication) -> None:
    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    w = QWidget()
    w.resize(200, 100)
    w.show()
    _flush(qapp)

    var_calls: list[float] = []
    spring_calls: list[float] = []
    delay_calls: list[int] = []

    anim_v = M.animate_variant(w, "k", 0.0, 1.0, lambda v: var_calls.append(float(v)), duration=250)
    drv = M.animate_spring(w, "sp", 0.0, 80.0, lambda v: spring_calls.append(float(v)))
    tmr = M.schedule_guarded_delay(w, 25, lambda: delay_calls.append(1), key="late") if hasattr(M, "schedule_guarded_delay") else None
    assert anim_v is not None and drv is not None

    # Destroy the C++ QWidget immediately while animations/timers are live
    shiboken6.delete(w)
    assert not shiboken6.isValid(w)

    # Guarded APIs and late ticks must NEVER raise RuntimeError on deleted C++ wrapper
    assert M.motion_enabled(w) is False
    assert M.stop_animations_for(w) == 0
    assert M.animate_property(w, b"maximumHeight", 0, 100) is None
    assert M.animate_variant(w, "k2", 0.0, 1.0, lambda _v: None) is None
    assert M.animate_spring(w, "sp2", 0.0, 10.0, lambda _v: None) is None

    # Simulate late timer/tick invocation on the spring driver & delay timer
    before_spring = len(spring_calls)
    drv._tick(time.perf_counter())
    assert drv._closed is True
    assert len(spring_calls) == before_spring

    if tmr is not None and shiboken6.isValid(tmr):
        tmr.timeout.emit()
    _flush(qapp, 4)
    assert delay_calls == []


@pytest.mark.parametrize("mode_kind", ["reduced_motion_flag", "motion_feel_reduced"])
def test_motion_reduced_mode_snaps_immediately_with_zero_intermediate_frames_or_timers(
    qapp: QApplication, mode_kind: str
) -> None:
    M.set_force_motion_for_tests(True)
    if mode_kind == "reduced_motion_flag":
        studio_theme.apply("obsidian", app=qapp, reduced_motion=True)
    else:
        # Even if only motion_feel is set to "reduced", reduced behavior MUST hold
        studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")
        studio_theme._motion_feel = "reduced"

    host = QWidget()
    host.resize(300, 200)
    host.show()
    clk = M.attach_window_frame_clock(host, allow_offscreen=True)
    pill = MiniFloatingPill(None)
    pill.show()
    _flush(qapp)

    try:
        assert M.motion_enabled(host) is False
        assert M.motion_scale() == 0.0
        assert M.scaled_duration(240) == 0

        # 1) animate_property snaps immediately, returns None, leaves no running anim
        prop_done: list[int] = []
        res_p = M.animate_property(
            host,
            b"maximumHeight",
            100,
            260,
            duration=240,
            on_finished=lambda: prop_done.append(1),
        )
        assert res_p is None
        assert host.maximumHeight() == 260
        assert prop_done == [1]
        assert getattr(host, "_og_prop_anims", {}) == {}

        # 2) animate_variant skips ALL intermediate frames, snaps to exact end, leaves 0 anims
        var_vals: list[float] = []
        var_done: list[int] = []
        res_v = M.animate_variant(
            host,
            "v_red",
            0.0,
            1.0,
            lambda v: var_vals.append(float(v)),
            duration=240,
            on_finished=lambda: var_done.append(1),
        )
        assert res_v is None
        assert var_vals == [1.0]
        assert var_done == [1]
        assert getattr(host, "_og_var_anims", {}) == {}

        # 3) animate_spring skips ALL intermediate frames, snaps to exact end, leaves 0 active clock subscribers
        sp_vals: list[float] = []
        sp_done: list[int] = []
        res_s = M.animate_spring(
            host,
            "s_red",
            0.0,
            90.0,
            lambda v: sp_vals.append(float(v)),
            on_finished=lambda: sp_done.append(1),
        )
        assert res_s is None
        assert sp_vals == [90.0]
        assert sp_done == [1]
        assert clk.diagnostics()["active_subscribers"] == 0
        assert getattr(host, "_og_spring_anims", {}) == {}

        # 4) schedule_guarded_delay snaps immediately in reduced mode with zero lingering timers
        delay_hits: list[int] = []
        res_d = M.schedule_guarded_delay(host, 200, lambda: delay_hits.append(1), key="red_d")
        assert res_d is None
        assert delay_hits == [1]
        assert getattr(host, "_og_delay_timers", {}) == {}

        # 5) MiniFloatingPill ring gauge snaps immediately in reduced mode with 0 animations
        pill.ring.set_state(77.5, active=True, paused=False)
        assert pill.ring._display_pct == pytest.approx(77.5)
        assert getattr(pill.ring, "_og_var_anims", {}) == {}
    finally:
        clk.close()
        pill.close()
        pill.deleteLater()
        host.close()
        host.deleteLater()
        _flush(qapp, 6)


def test_motion_midflight_reduced_toggle_and_post_delete_theme_safety(qapp: QApplication, tmp_path: Path) -> None:
    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    host = QWidget()
    host.resize(320, 200)
    host.show()
    clk = M.attach_window_frame_clock(host, allow_offscreen=True)
    _flush(qapp)

    seen_sp: list[float] = []
    done_sp: list[int] = []
    try:
        drv = M.animate_spring(
            host, "mid", 0.0, 100.0, lambda v: seen_sp.append(float(v)), on_finished=lambda: done_sp.append(1)
        )
        assert drv is not None
        assert clk.diagnostics()["active_subscribers"] == 1

        # Toggle reduced motion mid-flight -> next tick snaps directly to target & tears down subscriber
        studio_theme.apply("obsidian", app=qapp, motion_feel="reduced")
        drv._tick(time.perf_counter())
        assert drv._closed is True
        assert seen_sp[-1] == pytest.approx(100.0)
        assert done_sp == [1]
        assert clk.diagnostics()["active_subscribers"] == 0
    finally:
        clk.close()
        host.close()
        host.deleteLater()
        _flush(qapp, 6)

    # Deleting MiniFloatingPill & OmniBar and hot-switching all 4 themes must never raise RuntimeError
    host2 = QWidget()
    host2.resize(940, 620)
    bar = OmniBar(_make_stub_host(tmp_path), host2)
    pop = bar.attach_popover(host2)
    ws_pop = WorkspaceSwitcherPopover(host2, bar.workspace_btn)
    help_ov = QuickHelpOverlay(host2)
    pill = MiniFloatingPill(None)
    pill.deleteLater()
    host2.deleteLater()
    _flush(qapp, 6)

    for th in STUDIO_THEMES:
        studio_theme.apply(th, app=qapp, scale=120, density="relaxed")
        _flush(qapp)
    assert not shiboken6.isValid(pill)
    assert not shiboken6.isValid(bar)
    assert not shiboken6.isValid(pop)
    assert not shiboken6.isValid(ws_pop)
    assert not shiboken6.isValid(help_ov)
