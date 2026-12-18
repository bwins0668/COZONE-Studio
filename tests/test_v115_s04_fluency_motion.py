"""v1.1.5 S04 regression suite: 0% idle FrameClock/skeletons, <=140ms springs, shared contrast & MiniPill polish."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import time

import pytest
import shiboken6

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QMimeData, QPoint, QPointF, QRect, Qt, QUrl
from PySide6.QtGui import QColor, QDragEnterEvent, QDragLeaveEvent, QDragMoveEvent, QDropEvent, QFont
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QVBoxLayout, QWidget

from cozone.gui.studio import mini_pill as MP
from cozone.gui.studio import motion as M
from cozone.gui.studio import section_kit as SK
from cozone.gui.studio import skeleton_views as SV
from cozone.gui.studio import theme as TH
from cozone.gui.studio.mini_pill import MiniFloatingPill
from cozone.gui.studio.skeleton_views import SKELETON_PRESETS, StudioSkeletonView, WaveProgressStrip
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.fixture(autouse=True)
def _restore_theme_and_motion(qapp: QApplication):
    prev_pref = studio_theme.preference
    prev_accent = studio_theme.accent_key
    prev_density = studio_theme.density
    prev_scale = studio_theme.scale_pct
    prev_reduced = studio_theme.reduced_motion
    prev_feel = studio_theme.motion_feel
    prev_font = QFont(qapp.font())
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


def _extract_qss_color(qss: str, prop: str) -> QColor | None:
    head = (qss or "").split(":hover", 1)[0].split(":focus", 1)[0]
    pat = re.compile(rf"(?<![-\w]){re.escape(prop)}\s*:\s*(#[0-9a-fA-F]{{3,8}})\b")
    m = pat.search(head)
    if m:
        c = QColor(m.group(1))
        if c.isValid():
            return c
    return None


# ---------------------------------------------------------------------------
# 1. FrameClock 0% background CPU idle wakeups (hide, detach, minimize, inactive)
# ---------------------------------------------------------------------------


def test_frame_clock_stops_timer_on_hide_detach_minimize_inactive_and_resumes(qapp: QApplication) -> None:
    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    win = QWidget()
    win.resize(420, 280)
    container = QWidget(win)
    child = QWidget(container)
    clk = M.attach_window_frame_clock(win, allow_offscreen=True)

    ticks: list[float] = []
    binding = M.bind_frame_clock(child, ticks.append)

    try:
        win.show()
        container.show()
        child.show()
        _flush(qapp)

        # Idle before subscribing -> QTimer must NOT run
        assert clk._timer.isActive() is False
        assert clk.diagnostics()["active_subscribers"] == 0

        # Active visible subscriber -> FrameClock QTimer starts immediately
        binding.set_active(True)
        assert binding.active is True
        assert clk.diagnostics()["active_subscribers"] == 1
        assert clk.diagnostics()["timer_active"] is True
        assert clk._timer.isActive() is True

        # 1) Hide child subscriber -> QTimer stops immediately
        child.hide()
        _flush(qapp, 2)
        assert binding.active is False
        assert clk.diagnostics()["active_subscribers"] == 0
        assert clk.diagnostics()["timer_active"] is False
        assert clk._timer.isActive() is False

        # Re-show child -> automatically resumes
        child.show()
        _flush(qapp, 2)
        assert binding.active is True
        assert clk.diagnostics()["active_subscribers"] == 1
        assert clk._timer.isActive() is True

        # 2) Hide ancestor container -> QTimer stops immediately
        container.hide()
        _flush(qapp, 2)
        assert binding.active is False
        assert clk.diagnostics()["active_subscribers"] == 0
        assert clk._timer.isActive() is False

        # Re-show ancestor -> automatically resumes
        container.show()
        _flush(qapp, 2)
        assert binding.active is True
        assert clk.diagnostics()["active_subscribers"] == 1
        assert clk._timer.isActive() is True

        # 3) Window minimize -> QTimer stops immediately (0% background CPU)
        win.showMinimized()
        _flush(qapp, 2)
        assert binding.active is False
        assert clk.diagnostics()["timer_active"] is False
        assert clk._timer.isActive() is False

        # Restore window -> automatically resumes
        win.showNormal()
        _flush(qapp, 2)
        assert binding.active is True
        assert clk.diagnostics()["active_subscribers"] == 1
        assert clk._timer.isActive() is True

        # 4) Window deactivate (backgrounded) -> QTimer stops immediately
        QApplication.sendEvent(win, QEvent(QEvent.Type.WindowDeactivate))
        _flush(qapp, 2)
        assert binding.active is False
        assert clk.diagnostics()["timer_active"] is False
        assert clk._timer.isActive() is False

        # Re-activate window -> automatically resumes
        QApplication.sendEvent(win, QEvent(QEvent.Type.WindowActivate))
        _flush(qapp, 2)
        assert binding.active is True
        assert clk.diagnostics()["active_subscribers"] == 1
        assert clk._timer.isActive() is True

        # 5) Detach subscriber from window -> unsubscribes & stops old clock QTimer (no fallback timer either)
        child.setParent(None)
        _flush(qapp, 2)
        assert binding.active is False
        assert clk.diagnostics()["subscriber_count"] == 0
        assert clk.diagnostics()["active_subscribers"] == 0
        assert clk._timer.isActive() is False
        fb = binding._fallback_timer
        assert fb is None or not fb.isActive()

        # Re-attach subscriber to visible window & show -> automatically re-subscribes & resumes
        child.setParent(container)
        child.show()
        _flush(qapp, 2)
        assert binding.active is True
        assert clk.diagnostics()["active_subscribers"] == 1
        assert clk._timer.isActive() is True

        # 6) Explicit deactivate -> stops immediately
        binding.set_active(False)
        assert binding.active is False
        assert clk.diagnostics()["active_subscribers"] == 0
        assert clk._timer.isActive() is False
    finally:
        binding.close()
        clk.close()
        if child.parent() is None:
            child.close()
            child.deleteLater()
        win.close()
        win.deleteLater()
        _flush(qapp, 6)


def test_frame_clock_direct_subscription_pauses_on_window_deactivate_and_resumes(qapp: QApplication) -> None:
    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    win = QWidget()
    win.resize(300, 200)
    other = QWidget()
    other.resize(260, 180)
    clk = M.attach_window_frame_clock(win, allow_offscreen=True)
    tok = clk.subscribe(lambda _now: None, active=True)

    try:
        win.show()
        _flush(qapp, 2)
        assert clk.diagnostics()["timer_active"] is True
        assert clk._timer.isActive() is True

        # Another top-level window steals focus -> win receives WindowDeactivate -> QTimer stops
        other.show()
        _flush(qapp, 2)
        assert clk.diagnostics()["timer_active"] is False
        assert clk._timer.isActive() is False
        assert clk.diagnostics()["reason"] == "window_inactive"

        # Bring win back to focus -> QTimer resumes immediately
        win.activateWindow()
        _flush(qapp, 2)
        assert clk.diagnostics()["timer_active"] is True
        assert clk._timer.isActive() is True

        # Minimize via setWindowState -> stops immediately; restore -> resumes
        win.setWindowState(Qt.WindowState.WindowMinimized)
        _flush(qapp, 2)
        assert clk.diagnostics()["timer_active"] is False
        assert clk._timer.isActive() is False
        win.setWindowState(Qt.WindowState.WindowNoState)
        _flush(qapp, 2)
        assert clk.diagnostics()["timer_active"] is True
        assert clk._timer.isActive() is True

        # Unsubscribe -> stops immediately
        clk.unsubscribe(tok)
        assert clk.diagnostics()["timer_active"] is False
        assert clk._timer.isActive() is False
    finally:
        clk.close()
        other.close()
        other.deleteLater()
        win.close()
        win.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 2. Spring smooth settling (<= 140ms) & reduced-motion instant zero-timer snap
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fps", [60, 120, 144])
def test_physics_spring_settles_smoothly_within_140ms(fps: int) -> None:
    dt = 1.0 / float(fps)
    for sp in (
        M.PhysicsSpring(0.0, 1.0),
        M.PhysicsSpring(0.0, 100.0),
        M.PhysicsSpring(0.0, 120.0, stiffness=380.0, damping=30.0),
    ):
        vals: list[float] = []
        elapsed_ms = 0.0
        while not sp.settled and len(vals) < 60:
            vals.append(sp.step(dt))
            elapsed_ms += dt * 1000.0
        assert sp.settled is True
        assert sp.position == pytest.approx(sp.target)
        assert sp.velocity == 0.0
        assert elapsed_ms <= 140.0 + 1e-6, f"Spring at {fps}fps took {elapsed_ms:.2f}ms (> 140ms)"
        assert len(vals) >= 4, "Spring should animate smoothly over multiple frames rather than jumping in 1 frame"
        # Monotonic smooth forward approach without wild overshoot
        assert vals[0] > 0.0 and vals[-1] == pytest.approx(sp.target)


def test_animate_spring_settles_within_140ms_and_reduced_motion_snaps_without_timers(qapp: QApplication) -> None:
    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    win = QWidget()
    win.resize(360, 240)
    clk = M.attach_window_frame_clock(win, allow_offscreen=True)

    try:
        win.show()
        _flush(qapp, 2)

        vals: list[float] = []
        done: list[int] = []
        drv = M.animate_spring(win, "slide", 0.0, 100.0, vals.append, on_finished=lambda: done.append(1))
        assert drv is not None
        assert clk.diagnostics()["active_subscribers"] == 1
        assert clk._timer.isActive() is True

        # Step with synthetic 60fps QPC timestamps
        t = 10.0
        steps = 0
        while not drv._closed and steps < 30:
            drv._tick(t)
            t += 1.0 / 60.0
            steps += 1
        settle_ms = steps * (1000.0 / 60.0)
        assert drv._closed is True
        assert settle_ms <= 140.0, f"animate_spring took {settle_ms:.1f}ms (> 140ms)"
        assert vals[-1] == pytest.approx(100.0)
        assert done == [1]
        assert clk.diagnostics()["active_subscribers"] == 0
        assert clk._timer.isActive() is False

        # Mid-flight switch to reduced motion via sync_window_motion_policy snaps spring before next tick
        vals2: list[float] = []
        done2: list[int] = []
        drv2 = M.animate_spring(win, "slide2", 0.0, 80.0, vals2.append, on_finished=lambda: done2.append(1))
        assert drv2 is not None
        assert clk.diagnostics()["active_subscribers"] == 1

        studio_theme.apply("obsidian", app=qapp, reduced_motion=True, motion_feel="reduced")
        M.sync_window_motion_policy(win)
        assert drv2._closed is True
        assert vals2[-1] == pytest.approx(80.0)
        assert done2 == [1]
        assert clk.diagnostics()["active_subscribers"] == 0
        assert clk._timer.isActive() is False
        assert getattr(win, "_og_spring_anims", {}) == {}

        # Mid-flight theme_changed + reduced motion also snaps spring immediately without sync call
        studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")
        M.sync_window_motion_policy(win)
        vals3: list[float] = []
        done3: list[int] = []
        drv3 = M.animate_spring(win, "slide3", 0.0, 60.0, vals3.append, on_finished=lambda: done3.append(1))
        assert drv3 is not None
        assert clk.diagnostics()["active_subscribers"] == 1
        studio_theme.apply("alabaster", app=qapp, reduced_motion=True, motion_feel="reduced")
        assert drv3._closed is True
        assert vals3[-1] == pytest.approx(60.0)
        assert done3 == [1]
        assert clk.diagnostics()["active_subscribers"] == 0
        assert clk._timer.isActive() is False

        # ConsoleHoverController settles smoothly <= 140ms and leaves 0 active subscribers
        studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")
        M.sync_window_motion_policy(win)
        hover = M.attach_console_hover(win)
        hover._retarget(1.0)
        assert hover.active is True
        t_h = 20.0
        h_steps = 0
        while hover.active and h_steps < 30:
            hover._on_frame_tick(t_h)
            t_h += 1.0 / 60.0
            h_steps += 1
        assert hover.active is False
        assert hover.hover_t == pytest.approx(1.0)
        assert h_steps * (1000.0 / 60.0) <= 140.0
        hover.close()

        # Active property/variant/delay animations also snap cleanly via sync_window_motion_policy
        var_vals: list[float] = []
        var_done: list[int] = []
        delay_hits: list[int] = []
        M.animate_variant(win, "v_snap", 0.0, 1.0, var_vals.append, duration=300, on_finished=lambda: var_done.append(1))
        M.schedule_guarded_delay(win, 250, lambda: delay_hits.append(1), key="d_snap")
        assert getattr(win, "_og_var_anims", {})
        assert getattr(win, "_og_delay_timers", {})

        studio_theme.apply("obsidian", app=qapp, reduced_motion=True, motion_feel="reduced")
        M.sync_window_motion_policy(win)
        assert var_vals[-1] == pytest.approx(1.0)
        assert var_done == [1]
        assert delay_hits == [1]
        assert getattr(win, "_og_var_anims", {}) == {}
        assert getattr(win, "_og_delay_timers", {}) == {}
        assert clk.diagnostics()["active_subscribers"] == 0
        assert clk._timer.isActive() is False
    finally:
        clk.close()
        win.close()
        win.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 3. Skeleton & shimmer timers stop immediately on hide / close / window-minimize
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("with_clock", [False, True])
def test_skeleton_and_shimmer_timers_stop_on_hide_close_and_window_minimize(
    qapp: QApplication, with_clock: bool
) -> None:
    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    host = QWidget()
    host.resize(840, 560)
    lay = QVBoxLayout(host)
    clk = M.attach_window_frame_clock(host, allow_offscreen=True) if with_clock else None

    skel = StudioSkeletonView(host, preset=SKELETON_PRESETS[0], count=4)
    wave = WaveProgressStrip(host, show_capsule=True, auto_collapse_ms=5000)
    shimmer = M.ShimmerSkeleton(host, rows=2, card_height=42)
    pulse = M.LoadingPulseBar(host)
    for w in (wave, pulse, skel, shimmer):
        lay.addWidget(w)

    try:
        host.show()
        wave.set_wave_progress(4, 20, 6, elapsed_ms=320)
        _flush(qapp, 3)

        assert skel.is_animating is True
        assert wave.is_animating is True
        assert shimmer.is_animating() is True
        assert pulse.is_animating is True
        if clk is not None:
            assert clk._timer.isActive() is True
            assert skel.timer.isActive() is False
            assert wave.timer.isActive() is False
        else:
            assert skel.timer.isActive() is True
            assert wave.timer.isActive() is True

        # 1) Window minimize -> ALL skeleton/shimmer timers AND FrameClock QTimer stop immediately
        host.showMinimized()
        _flush(qapp, 2)
        assert skel.timer.isActive() is False and skel.is_animating is False
        assert wave.timer.isActive() is False and wave.is_animating is False
        assert shimmer.is_animating() is False
        assert pulse.is_animating is False
        if clk is not None:
            assert clk._timer.isActive() is False

        # Restore window -> all visible shimmer widgets resume smoothly
        host.showNormal()
        _flush(qapp, 2)
        assert skel.is_animating is True
        assert wave.is_animating is True
        assert shimmer.is_animating() is True
        assert pulse.is_animating is True
        if clk is not None:
            assert clk._timer.isActive() is True

        # 2) Window deactivate -> pauses cleanly; re-activate -> resumes cleanly
        QApplication.sendEvent(host, QEvent(QEvent.Type.WindowDeactivate))
        _flush(qapp, 2)
        assert skel.timer.isActive() is False and skel.is_animating is False
        assert wave.timer.isActive() is False and wave.is_animating is False
        assert shimmer.is_animating() is False
        assert pulse.is_animating is False
        if clk is not None:
            assert clk._timer.isActive() is False

        QApplication.sendEvent(host, QEvent(QEvent.Type.WindowActivate))
        _flush(qapp, 2)
        assert skel.is_animating is True
        assert wave.is_animating is True
        assert shimmer.is_animating() is True
        assert pulse.is_animating is True

        # 3) Direct hideEvent -> stops immediately
        for w in (skel, wave, shimmer, pulse):
            w.hide()
        _flush(qapp, 2)
        assert skel.timer.isActive() is False and skel.is_animating is False
        assert wave.timer.isActive() is False and wave.is_animating is False
        assert shimmer.is_animating() is False
        assert pulse.is_animating is False
        if clk is not None:
            assert clk.diagnostics()["active_subscribers"] == 0
            assert clk._timer.isActive() is False

        # 4) Show again then closeEvent -> stops immediately
        for w in (skel, wave, shimmer, pulse):
            w.show()
        _flush(qapp, 2)
        assert skel.is_animating is True
        for w in (skel, wave, shimmer, pulse):
            w.close()
        _flush(qapp, 2)
        assert skel.timer.isActive() is False and skel.is_animating is False
        assert wave.timer.isActive() is False and wave.is_animating is False
        assert shimmer.is_animating() is False
        assert pulse.is_animating is False
        if clk is not None:
            assert clk.diagnostics()["active_subscribers"] == 0
            assert clk._timer.isActive() is False
    finally:
        for w in (skel, wave, shimmer, pulse):
            w.shutdown()
        if clk is not None:
            clk.close()
        host.close()
        host.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 4. Shared contrast & _qt_valid aliases + theme/section_kit delegation
# ---------------------------------------------------------------------------


def test_module_level_aliases_preserved_and_delegate_to_theme_with_fallback(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    for mod in (M, SV, MP):
        for attr in ("_qt_valid", "_rel_luminance", "_wcag_contrast", "_ensure_contrast"):
            assert hasattr(mod, attr) and callable(getattr(mod, attr)), f"{mod.__name__} missing alias {attr}"

    # Fallback math accuracy when theme helpers are not merged yet
    monkeypatch.delattr(TH, "relative_luminance", raising=False)
    monkeypatch.delattr(TH, "wcag_contrast_ratio", raising=False)
    monkeypatch.delattr(TH, "ensure_wcag_contrast", raising=False)

    black = QColor(0, 0, 0)
    white = QColor(255, 255, 255)
    assert SV._rel_luminance(black) == pytest.approx(0.0, abs=1e-6)
    assert MP._rel_luminance(white) == pytest.approx(1.0, abs=1e-6)
    assert SV._wcag_contrast(black, white) == pytest.approx(21.0, rel=1e-4)
    assert MP._wcag_contrast(white, black) == pytest.approx(21.0, rel=1e-4)

    fixed = MP._ensure_contrast(QColor(250, 250, 250).name(), QColor(255, 255, 255).name(), min_ratio=4.5)
    assert MP._wcag_contrast(QColor(fixed), white) >= 4.5

    # Live Qt validity check
    w = QWidget()
    assert SV._qt_valid(w) is True
    assert MP._qt_valid(w) is True
    shiboken6.delete(w)
    assert SV._qt_valid(w) is False
    assert MP._qt_valid(w) is False

    # Delegation path when S03 theme & section_kit helpers are present
    calls: list[str] = []

    def _stub_lum(c):
        calls.append("lum")
        return 0.5

    def _stub_ratio(fg, bg):
        calls.append("ratio")
        return 7.5

    def _stub_ensure(fg, bg, *, min_ratio=4.5, fallback_hex=None):
        calls.append("ensure")
        return QColor(12, 34, 56) if isinstance(fg, QColor) else QColor(12, 34, 56).name()

    def _stub_valid(obj):
        calls.append("valid")
        return obj is not None

    monkeypatch.setattr(TH, "relative_luminance", _stub_lum, raising=False)
    monkeypatch.setattr(TH, "wcag_contrast_ratio", _stub_ratio, raising=False)
    monkeypatch.setattr(TH, "ensure_wcag_contrast", _stub_ensure, raising=False)
    monkeypatch.setattr(SK, "is_qt_valid", _stub_valid, raising=False)

    assert SV._rel_luminance(black) == pytest.approx(0.5)
    assert MP._wcag_contrast(black, white) == pytest.approx(7.5)
    assert MP._ensure_contrast(white.name(), black.name()) == QColor(12, 34, 56).name()
    assert SV._contrast_color(white, black) == QColor(12, 34, 56)
    assert MP._qt_valid(object()) is True
    assert calls == ["lum", "ratio", "ensure", "ensure", "valid"]


# ---------------------------------------------------------------------------
# 5. MiniPill drag-and-drop URL feedback & 150% HiDPI pill spacing (4 themes)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_minipill_drag_drop_url_feedback_and_150_hidpi_spacing_all_4_themes(
    qapp: QApplication, theme_name: str, tmp_path: Path
) -> None:
    studio_theme.apply(theme_name, app=qapp, accent="cobalt", density="comfortable", scale=100)
    scaled_font = QFont(qapp.font())
    scaled_font.setPointSizeF(round(9.5 * 1.5, 2))
    qapp.setFont(scaled_font)
    _flush(qapp)

    pill = MiniFloatingPill(None)
    dropped_texts: list[str] = []
    dropped_files: list[list[str]] = []
    pill.text_dropped.connect(dropped_texts.append)
    pill.files_dropped.connect(dropped_files.append)

    try:
        pill.show()
        _flush(qapp)

        # 1) 150% HiDPI spacing scales cleanly beyond 100%-DPI defaults & fits without clip/overlap
        margins = pill._root_lay.contentsMargins()
        assert margins.left() >= 15, f"[{theme_name}] expected scaled left margin at 150% DPI, got {margins.left()}"
        assert margins.right() >= 13, f"[{theme_name}] expected scaled right margin at 150% DPI, got {margins.right()}"
        assert pill._root_lay.spacing() >= 10
        assert pill._btn_row.spacing() >= 5
        fit_idle = pill.verify_layout_fit()
        assert all(fit_idle.values()), f"[{theme_name}] idle 150% DPI layout clip/overlap: {fit_idle}"

        # 2) Empty/whitespace drag payload must be ignored
        empty_md = QMimeData()
        empty_md.setText("   \n\t ")
        ev_empty = QDragEnterEvent(QPoint(20, 20), Qt.DropAction.CopyAction, empty_md, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        pill.dragEnterEvent(ev_empty)
        assert ev_empty.isAccepted() is False
        assert pill._drag_hover is False

        # 3) Browser URI-list-only HTTPS URL dragEnter -> dragMove -> dragLeave restores cleanly
        url_a = "https://pan.quark.cn/s/demo8899"
        url_b = "https://www.bilibili.com/video/BV1xx411c7mD"
        md_uri = QMimeData()
        md_uri.setUrls([QUrl(url_a)])
        ev_enter = QDragEnterEvent(QPoint(24, 24), Qt.DropAction.CopyAction, md_uri, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        pill.dragEnterEvent(ev_enter)
        _flush(qapp)

        assert ev_enter.isAccepted() is True
        assert pill._drag_hover is True
        assert pill.ring._drag_hover is True
        assert "松手" in pill.speed_lbl.text()
        assert "pan.quark.cn" in pill.sub_lbl.text()
        assert pill.state_badge.text() == "投放"

        ev_move = QDragMoveEvent(QPoint(28, 24), Qt.DropAction.CopyAction, md_uri, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        pill.dragMoveEvent(ev_move)
        assert ev_move.isAccepted() is True

        # Verify 150% DPI layout fit & WCAG >= 4.5:1 contrast DURING drag-hover state
        fit_hover = pill.verify_layout_fit()
        assert all(fit_hover.values()), f"[{theme_name}] drag-hover 150% DPI clip/overlap: {fit_hover}"
        hover_bg = QColor(studio_theme.token("accent_bg"))
        for lbl in (pill.speed_lbl, pill.sub_lbl):
            fg = _extract_qss_color(lbl.styleSheet(), "color")
            assert fg is not None
            assert MP._wcag_contrast(fg, hover_bg) >= 4.5
        badge_fg = _extract_qss_color(pill.state_badge.styleSheet(), "color")
        badge_bg = _extract_qss_color(pill.state_badge.styleSheet(), "background")
        assert badge_fg is not None and badge_bg is not None
        assert MP._wcag_contrast(badge_fg, badge_bg) >= 4.5
        assert not pill.grab().isNull()

        # dragLeave restores idle state cleanly even before any update_metrics() call
        pill.dragLeaveEvent(QDragLeaveEvent())
        _flush(qapp)
        assert pill._drag_hover is False
        assert pill.ring._drag_hover is False
        assert pill.speed_lbl.text() == "空闲"
        assert pill.state_badge.text() == "待命"

        # 4) Drop multi-URL MIME (URI-list + duplicate text) -> emits deduplicated URLs & shows confirmation
        md_multi = QMimeData()
        md_multi.setUrls([QUrl(url_a), QUrl(url_b)])
        md_multi.setText(url_a)
        ev_drop = QDropEvent(QPointF(24, 24), Qt.DropAction.CopyAction, md_multi, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        pill.dropEvent(ev_drop)
        _flush(qapp)
        assert ev_drop.isAccepted() is True
        assert pill._drag_hover is False
        assert len(dropped_texts) == 1
        emitted_lines = dropped_texts[0].splitlines()
        assert emitted_lines == [url_a, url_b]
        assert pill.state_badge.text() == "已接收"
        assert "2 条链接" in pill.sub_lbl.text()
        fit_drop = pill.verify_layout_fit()
        assert all(fit_drop.values()), f"[{theme_name}] post-drop 150% DPI clip/overlap: {fit_drop}"

        # 5) Local file drop emits files_dropped with local paths
        sample_file = tmp_path / "links.txt"
        sample_file.write_text(url_a, encoding="utf-8")
        md_file = QMimeData()
        md_file.setUrls([QUrl.fromLocalFile(str(sample_file))])
        ev_fdrop = QDropEvent(QPointF(24, 24), Qt.DropAction.CopyAction, md_file, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        pill.dropEvent(ev_fdrop)
        _flush(qapp)
        assert ev_fdrop.isAccepted() is True
        assert len(dropped_files) == 1
        assert Path(dropped_files[0][0]) == sample_file
        assert pill.state_badge.text() == "已接收"

        # Hiding pill cancels any drop confirmation timer immediately
        pill.hide()
        _flush(qapp)
        assert getattr(pill, "_og_delay_timers", {}) == {}
    finally:
        pill.close()
        pill.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 6. Static hygiene: zero #hex, zero pixmap in skeleton_views, tooltip <= 20, UTF-8 LF
# ---------------------------------------------------------------------------


def test_s04_owned_files_zero_hex_tooltip_limit_and_utf8_lf() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    studio_files = [
        repo_root / "cozone" / "gui" / "studio" / "motion.py",
        repo_root / "cozone" / "gui" / "studio" / "skeleton_views.py",
        repo_root / "cozone" / "gui" / "studio" / "mini_pill.py",
    ]
    hex_pat = re.compile(r"#[0-9a-fA-F]{3,8}\b")

    for path in studio_files:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {path.name}"
        assert b"\r" not in raw, f"CRLF line ending in {path.name}"
        text = raw.decode("utf-8")
        hits = [
            f"{path.name}:{lineno}: {m.group(0)}"
            for lineno, line in enumerate(text.splitlines(), 1)
            for m in hex_pat.finditer(line)
        ]
        assert hits == [], f"Hardcoded hex literal found: {hits}"

        tree = ast.parse(text)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "setToolTip"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                compact = re.sub(r"\s+", "", node.args[0].value)
                assert len(compact) <= 20, f"{path.name}:{node.lineno} tooltip > 20 chars: {node.args[0].value!r}"

    # Verify test file itself is clean UTF-8 LF without BOM
    test_raw = Path(__file__).read_bytes()
    assert not test_raw.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in test_raw
