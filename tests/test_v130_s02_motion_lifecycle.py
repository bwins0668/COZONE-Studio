"""v1.30 S02 TDD suite: qt_utils lifecycle helpers, motion.py AST hardening,
dead QWidget teardown, deterministic FrameClock hide/minimize pause & resume,
and reduced-motion zero-leak instant snap.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import time

import pytest
import shiboken6

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import (
    QAbstractAnimation,
    QCoreApplication,
    QEvent,
    QRect,
    Qt,
    QTimer,
    QVariantAnimation,
)
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

from cozone.gui.studio import motion as M
from cozone.gui.studio import qt_utils as QU
from cozone.gui.studio.theme import studio_theme
from tools import privacy_gate

REPO_ROOT = Path(__file__).resolve().parents[1]
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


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


# ---------------------------------------------------------------------------
# 1. qt_utils fast reusable lifecycle helpers
# ---------------------------------------------------------------------------


def test_qt_utils_lifecycle_helpers_preserve_api_and_handle_dead_qobjects(qapp: QApplication) -> None:
    # Existing API preserved
    assert QU.is_qt_valid(None) is False
    assert QU.is_qt_valid(object()) is True

    # is_alive_qobject strictly requires a live QObject
    assert QU.is_alive_qobject(None) is False
    assert QU.is_alive_qobject(object()) is False
    assert QU.is_alive_qobject(42) is False
    assert QU.is_alive_qobject("widget") is False

    w = QWidget()
    assert QU.is_alive_qobject(w) is True
    assert QU.is_qt_valid(w) is True

    # safe_disconnect handles live signal, double disconnect, None, and dead signal
    assert QU.safe_disconnect(None) is False
    hits: list[str] = []
    slot = lambda name: hits.append(name)  # noqa: E731
    w.objectNameChanged.connect(slot)
    assert QU.safe_disconnect(w.objectNameChanged, slot) is True
    assert QU.safe_disconnect(w.objectNameChanged, slot) is False
    w.setObjectName("after")
    assert hits == []

    sig_before_delete = w.objectNameChanged
    shiboken6.delete(w)
    assert QU.is_alive_qobject(w) is False
    assert QU.is_qt_valid(w) is False
    assert QU.safe_disconnect(sig_before_delete, slot) is False

    # safe_stop_timer handles None, inactive, active, cancel_attr, delete_later, and dead timer
    assert QU.safe_stop_timer(None) is False
    tmr = QTimer()
    assert QU.safe_stop_timer(tmr) is False  # not active
    tmr.start(500)
    assert tmr.isActive() is True
    assert QU.safe_stop_timer(tmr, cancel_attr="_og_cancelled") is True
    assert tmr.isActive() is False
    assert getattr(tmr, "_og_cancelled", False) is True
    assert QU.safe_stop_timer(tmr) is False  # already stopped
    shiboken6.delete(tmr)
    assert QU.safe_stop_timer(tmr, delete_later=True) is False

    # safe_stop_animation handles None, stopped, running, paused, cancel_attr, and dead anim
    assert QU.safe_stop_animation(None) is False
    anim = QVariantAnimation()
    anim.setDuration(400)
    anim.setStartValue(0.0)
    anim.setEndValue(1.0)
    assert QU.safe_stop_animation(anim) is False  # stopped
    anim.start()
    assert anim.state() == QAbstractAnimation.State.Running
    assert QU.safe_stop_animation(anim, cancel_attr="_og_cancelled") is True
    assert anim.state() == QAbstractAnimation.State.Stopped
    assert getattr(anim, "_og_cancelled", False) is True

    anim.start()
    anim.pause()
    assert anim.state() == QAbstractAnimation.State.Paused
    assert QU.safe_stop_animation(anim, delete_later=True) is True
    assert anim.state() == QAbstractAnimation.State.Stopped
    _flush(qapp)
    assert QU.is_alive_qobject(anim) is False
    assert QU.safe_stop_animation(anim) is False


# ---------------------------------------------------------------------------
# 2. Dead QWidget teardown under active animations, veils, stacks & clock
# ---------------------------------------------------------------------------


def test_dead_qwidget_teardown_under_active_animations_and_timers(qapp: QApplication) -> None:
    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    host = QWidget()
    host.resize(400, 300)
    child = QWidget(host)
    child.resize(120, 48)
    clk = M.attach_window_frame_clock(host, allow_offscreen=True)

    prop_done: list[int] = []
    var_vals: list[float] = []
    spring_vals: list[float] = []
    delay_hits: list[int] = []
    clock_ticks: list[float] = []
    hover_vals: list[float] = []

    try:
        host.show()
        child.show()
        _flush(qapp)

        anim_p = M.animate_property(
            child,
            b"geometry",
            QRect(0, 0, 120, 48),
            QRect(30, 30, 120, 48),
            duration=400,
            on_finished=lambda: prop_done.append(1),
        )
        anim_v = M.animate_variant(
            child,
            "fade",
            0.0,
            1.0,
            lambda v: var_vals.append(float(v)),
            duration=400,
        )
        drv = M.animate_spring(
            child,
            "slide_x",
            0.0,
            100.0,
            lambda v: spring_vals.append(float(v)),
        )
        tmr = M.schedule_guarded_delay(child, 80, lambda: delay_hits.append(1), key="dead_delay")
        binding = M.bind_frame_clock(child, clock_ticks.append)
        binding.set_active(True)
        hover = M.attach_console_hover(child, on_update=hover_vals.append)
        hover._retarget(1.0)

        assert anim_p is not None and anim_v is not None and drv is not None and tmr is not None
        assert clk.diagnostics()["active_subscribers"] >= 2
        assert clk._timer.isActive() is True

        # Abruptly destroy the C++ QWidget while every animation primitive is live
        shiboken6.delete(child)
        assert not shiboken6.isValid(child)
        assert QU.is_alive_qobject(child) is False
        _flush(qapp, 3)

        # Late ticks / teardown / policy sync must NEVER raise RuntimeError
        before_sp = len(spring_vals)
        before_tk = len(clock_ticks)
        drv._tick(time.perf_counter())
        binding._dispatch_tick(time.perf_counter())
        hover._on_frame_tick(time.perf_counter())
        hover.deactivate()
        M.sync_window_motion_policy(child)
        assert M.window_frame_clock(child) is None
        assert M.stop_animations_for(child) == 0
        assert M.animate_property(child, b"maximumHeight", 0, 100) is None
        assert M.animate_variant(child, "v2", 0.0, 1.0, lambda _v: None) is None
        assert M.animate_spring(child, "s2", 0.0, 50.0, lambda _v: None) is None
        assert M.schedule_guarded_delay(child, 50, lambda: delay_hits.append(99)) is None

        assert drv._closed is True
        assert binding._closed is True
        assert hover._closed is True
        assert len(spring_vals) == before_sp
        assert len(clock_ticks) == before_tk
        assert prop_done == []
        assert delay_hits == []
        assert clk.diagnostics()["active_subscribers"] == 0
        assert clk._timer.isActive() is False
    finally:
        clk.close()
        host.close()
        host.deleteLater()
        _flush(qapp, 6)


def test_dead_qwidget_teardown_under_veils_stack_shimmer_and_clock(qapp: QApplication) -> None:
    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    # 1) WindowThemeVeil deleted mid-switch and mid-animation
    host = QWidget()
    host.resize(320, 220)
    veil = M.WindowThemeVeil(host)
    switched: list[int] = []
    try:
        host.show()
        _flush(qapp)

        def _delete_veil_during_switch() -> None:
            switched.append(1)
            shiboken6.delete(veil)

        veil.capture_and_run(_delete_veil_during_switch, duration=180)
        assert switched == [1]
        assert QU.is_alive_qobject(veil) is False

        # Calling capture_and_run on an already-deleted veil still invokes switch_fn safely
        veil.capture_and_run(lambda: switched.append(2), duration=180)
        assert switched == [1, 2]

        # New veil deleted mid-animation
        veil2 = M.WindowThemeVeil(host)
        veil2.capture_and_run(lambda: switched.append(3), duration=300)
        assert switched == [1, 2, 3]
        assert veil2.isVisible() is True
        shiboken6.delete(veil2)
        _flush(qapp, 3)
    finally:
        host.close()
        host.deleteLater()
        _flush(qapp, 4)

    # 2) FadeSlideStack teardown under active veil transition & deleted veil
    stack = M.FadeSlideStack()
    stack.resize(300, 200)
    p0 = QLabel("page-0", stack)
    p1 = QLabel("page-1", stack)
    stack.addWidget(p0)
    stack.addWidget(p1)
    try:
        stack.show()
        _flush(qapp)
        stack.setCurrentIndex(1)
        assert stack.currentIndex() == 1
        assert stack._veil.isVisible() is True

        # Delete internal veil while transition is running, then switch pages again
        shiboken6.delete(stack._veil)
        stack.setCurrentIndex(0)
        assert stack.currentIndex() == 0
        stack.resize(340, 220)
        _flush(qapp)

        # Delete entire stack mid-flight
        shiboken6.delete(stack)
        assert QU.is_alive_qobject(stack) is False
        stack.setCurrentIndex(1)
        stack.setCurrentWidget(p1)
    finally:
        if QU.is_alive_qobject(stack):
            stack.close()
            stack.deleteLater()
        _flush(qapp, 4)

    # 3) ShimmerSkeleton, LoadingPulseBar & _StudioFrameClock host teardown
    win = QWidget()
    win.resize(360, 240)
    lay = QVBoxLayout(win)
    clk = M.attach_window_frame_clock(win, allow_offscreen=True)
    shimmer = M.ShimmerSkeleton(win, rows=2, card_height=40)
    pulse = M.LoadingPulseBar(win)
    lay.addWidget(pulse)
    lay.addWidget(shimmer)
    win.show()
    _flush(qapp, 3)
    assert shimmer.is_animating() is True
    assert pulse.is_animating is True
    assert clk._timer.isActive() is True

    # Delete host window directly -> FrameClock closes cleanly and stops its timer
    shiboken6.delete(win)
    _flush(qapp, 3)
    assert clk._closed is True
    clk.close()  # idempotent even after C++ deletion


# ---------------------------------------------------------------------------
# 3. Deterministic FrameClock pause on hide/minimize & clean resume on show
# ---------------------------------------------------------------------------


def test_shared_frame_clock_deterministic_hide_minimize_pause_and_resume(qapp: QApplication) -> None:
    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    win = QWidget()
    win.resize(400, 280)
    child = QWidget(win)
    shimmer = M.ShimmerSkeleton(win, rows=2, card_height=38)
    pulse = M.LoadingPulseBar(win)
    clk = M.attach_window_frame_clock(win, allow_offscreen=True)

    direct_ticks: list[float] = []
    child_ticks: list[float] = []
    tok = clk.subscribe(direct_ticks.append, active=True)
    binding = M.bind_frame_clock(child, child_ticks.append)

    try:
        # Before window is shown -> 0% idle CPU (timer inactive)
        assert clk._timer.isActive() is False
        assert clk.diagnostics()["timer_active"] is False

        win.show()
        child.show()
        shimmer.show()
        pulse.show()
        binding.set_active(True)
        _flush(qapp, 3)

        assert clk._timer.isActive() is True
        assert clk.diagnostics()["timer_active"] is True
        assert clk.diagnostics()["reason"] == "active"
        assert binding.active is True
        assert shimmer.is_animating() is True
        assert pulse.is_animating is True

        # 1) Hide host window -> timer deterministically stops
        win.hide()
        _flush(qapp, 2)
        assert clk._timer.isActive() is False
        assert clk.diagnostics()["timer_active"] is False
        assert clk.diagnostics()["reason"] == "hidden"
        assert binding.active is False
        assert shimmer.is_animating() is False
        assert pulse.is_animating is False

        # Even if a new subscriber registers while hidden, timer stays inactive
        tok2 = clk.subscribe(lambda _t: None, active=True)
        clk._synchronize()
        assert clk._timer.isActive() is False
        clk.unsubscribe(tok2)

        # Re-show host window -> cleanly resumes
        win.show()
        _flush(qapp, 2)
        assert clk._timer.isActive() is True
        assert clk.diagnostics()["timer_active"] is True
        assert clk.diagnostics()["reason"] == "active"
        assert binding.active is True
        assert shimmer.is_animating() is True
        assert pulse.is_animating is True

        # 2) Minimize via showMinimized() -> timer stops; showNormal() -> resumes
        win.showMinimized()
        _flush(qapp, 2)
        assert clk._timer.isActive() is False
        assert clk.diagnostics()["timer_active"] is False
        assert binding.active is False
        assert shimmer.is_animating() is False
        assert pulse.is_animating is False

        win.showNormal()
        _flush(qapp, 2)
        assert clk._timer.isActive() is True
        assert clk.diagnostics()["timer_active"] is True
        assert binding.active is True
        assert shimmer.is_animating() is True
        assert pulse.is_animating is True

        # 3) Deactivate + WindowMinimized via setWindowState -> pauses; WindowNoState -> resumes cleanly
        QApplication.sendEvent(win, QEvent(QEvent.Type.WindowDeactivate))
        win.setWindowState(Qt.WindowState.WindowMinimized)
        _flush(qapp, 2)
        assert clk._timer.isActive() is False
        assert clk.diagnostics()["timer_active"] is False

        win.setWindowState(Qt.WindowState.WindowNoState)
        _flush(qapp, 2)
        assert clk._timer.isActive() is True
        assert clk.diagnostics()["timer_active"] is True
        assert binding.active is True

        # 4) Synthetic Hide/Show events also deterministically pause & resume
        QApplication.sendEvent(win, QEvent(QEvent.Type.Hide))
        assert clk._timer.isActive() is False
        assert clk.diagnostics()["reason"] == "hidden"
        QApplication.sendEvent(win, QEvent(QEvent.Type.Show))
        assert clk._timer.isActive() is True
        assert clk.diagnostics()["reason"] == "active"

        # 5) Deactivating all subscribers -> 0% idle CPU
        binding.set_active(False)
        shimmer.hide()
        pulse.hide()
        clk.unsubscribe(tok)
        _flush(qapp, 2)
        assert clk.diagnostics()["active_subscribers"] == 0
        assert clk._timer.isActive() is False
    finally:
        shimmer.shutdown()
        pulse.shutdown()
        binding.close()
        clk.close()
        win.close()
        win.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 4. Reduced motion mode instant snap with zero leaked timers or wrappers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode_kind", ["reduced_motion_flag", "motion_feel_reduced"])
def test_reduced_motion_snaps_all_transitions_without_leaking_timers_or_wrappers(
    qapp: QApplication, mode_kind: str
) -> None:
    M.set_force_motion_for_tests(True)
    if mode_kind == "reduced_motion_flag":
        studio_theme.apply("obsidian", app=qapp, reduced_motion=True, motion_feel="fluid")
    else:
        studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")
        studio_theme._motion_feel = "reduced"

    host = QWidget()
    host.resize(360, 260)
    clk = M.attach_window_frame_clock(host, allow_offscreen=True)
    stack = M.FadeSlideStack(host)
    stack.resize(320, 200)
    stack.addWidget(QLabel("A", stack))
    stack.addWidget(QLabel("B", stack))
    veil = M.WindowThemeVeil(host)
    content = QLabel("Collapsible body")
    section = M.CollapsibleSection(content, host, expanded=False)
    shimmer = M.ShimmerSkeleton(host, rows=2, card_height=38)
    pulse = M.LoadingPulseBar(host)
    hover = M.attach_console_hover(host)
    dlg = QWidget()
    M.attach_dialog_motion(dlg, reveal_ms=165)

    try:
        host.show()
        stack.show()
        shimmer.show()
        pulse.show()
        dlg.show()
        _flush(qapp, 2)

        assert M.motion_enabled(host) is False
        assert M.motion_scale() == 0.0
        assert M.scaled_duration(190) == 0

        # Property, variant, spring, and delay snap immediately with 0 stored timers/anims
        p_done: list[int] = []
        assert M.animate_property(host, b"maximumHeight", 100, 320, on_finished=lambda: p_done.append(1)) is None
        assert host.maximumHeight() == 320
        assert p_done == [1]

        v_vals: list[float] = []
        v_done: list[int] = []
        assert M.animate_variant(host, "v1", 0.0, 1.0, v_vals.append, on_finished=lambda: v_done.append(1)) is None
        assert v_vals == [1.0] and v_done == [1]

        s_vals: list[float] = []
        s_done: list[int] = []
        assert M.animate_spring(host, "s1", 0.0, 80.0, s_vals.append, on_finished=lambda: s_done.append(1)) is None
        assert s_vals == [80.0] and s_done == [1]

        d_hits: list[int] = []
        assert M.schedule_guarded_delay(host, 200, lambda: d_hits.append(1), key="d1") is None
        assert d_hits == [1]

        # FadeSlideStack snaps directly to page 1 without showing veil or spawning anims
        stack.setCurrentIndex(1)
        assert stack.currentIndex() == 1
        assert stack._veil.isVisible() is False
        assert stack._last_used_surface_veil is False
        assert getattr(stack._veil, "_og_var_anims", {}) == {}

        # WindowThemeVeil executes switch_fn without grabbing or animating
        ran: list[int] = []
        veil.capture_and_run(lambda: ran.append(1), duration=215)
        assert ran == [1]
        assert veil.isVisible() is False
        assert getattr(veil, "_og_var_anims", {}) == {}

        # CollapsibleSection snaps expand/collapse cleanly without creating property animations
        section.set_expanded(True, animate=True)
        assert section.is_expanded is True
        assert section.isHidden() is False
        assert getattr(section, "_og_prop_anims", {}) == {}
        section.set_expanded(False, animate=True)
        assert section.is_expanded is False
        assert section.isHidden() is True
        assert getattr(section, "_og_prop_anims", {}) == {}

        # DialogRevealFilter stays at full opacity with 0 animations
        assert dlg.windowOpacity() == pytest.approx(1.0)
        assert getattr(dlg, "_og_prop_anims", {}) == {}

        # ConsoleHoverController snaps hover_t immediately with 0 active bindings
        hover._retarget(1.0)
        assert hover.hover_t == pytest.approx(1.0)
        assert hover.active is False

        # ShimmerSkeleton & LoadingPulseBar stay idle
        assert shimmer.is_animating() is False
        assert pulse.is_animating is False

        # Shared FrameClock stays completely idle (0 active subscribers, timer inactive)
        assert clk.diagnostics()["active_subscribers"] == 0
        assert clk._timer.isActive() is False
        assert getattr(host, "_og_prop_anims", {}) == {}
        assert getattr(host, "_og_var_anims", {}) == {}
        assert getattr(host, "_og_spring_anims", {}) == {}
        assert getattr(host, "_og_delay_timers", {}) == {}
    finally:
        hover.close()
        shimmer.shutdown()
        pulse.shutdown()
        clk.close()
        dlg.close()
        dlg.deleteLater()
        host.close()
        host.deleteLater()
        _flush(qapp, 6)


def test_midflight_switch_to_reduced_motion_snaps_active_property_variant_spring_and_delay(
    qapp: QApplication,
) -> None:
    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    host = QWidget()
    host.resize(320, 200)
    clk = M.attach_window_frame_clock(host, allow_offscreen=True)
    host.show()
    _flush(qapp, 2)

    p_done: list[int] = []
    v_vals: list[float] = []
    v_done: list[int] = []
    s_vals: list[float] = []
    s_done: list[int] = []
    d_hits: list[int] = []

    try:
        anim_p = M.animate_property(
            host, b"maximumHeight", 200, 420, duration=400, on_finished=lambda: p_done.append(1)
        )
        anim_v = M.animate_variant(
            host, "mv", 0.0, 1.0, v_vals.append, duration=400, on_finished=lambda: v_done.append(1)
        )
        drv = M.animate_spring(host, "ms", 0.0, 90.0, s_vals.append, on_finished=lambda: s_done.append(1))
        tmr = M.schedule_guarded_delay(host, 400, lambda: d_hits.append(1), key="md")

        assert anim_p is not None and anim_v is not None and drv is not None and tmr is not None
        assert clk._timer.isActive() is True

        # Switch to reduced motion mid-flight and sync policy -> everything snaps cleanly
        studio_theme.apply("obsidian", app=qapp, reduced_motion=True, motion_feel="reduced")
        M.sync_window_motion_policy(host)
        _flush(qapp, 3)

        assert host.maximumHeight() == 420
        assert p_done == [1]
        assert v_vals[-1] == pytest.approx(1.0) and v_done == [1]
        assert s_vals[-1] == pytest.approx(90.0) and s_done == [1]
        assert d_hits == [1]
        assert drv._closed is True
        assert getattr(host, "_og_prop_anims", {}) == {}
        assert getattr(host, "_og_var_anims", {}) == {}
        assert getattr(host, "_og_spring_anims", {}) == {}
        assert getattr(host, "_og_delay_timers", {}) == {}
        assert clk.diagnostics()["active_subscribers"] == 0
        assert clk._timer.isActive() is False
    finally:
        clk.close()
        host.close()
        host.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 5. AST assertion: 0 `except Exception: pass` in motion.py + studio hygiene
# ---------------------------------------------------------------------------


def test_motion_ast_zero_except_exception_pass_and_studio_hygiene() -> None:
    motion_path = REPO_ROOT / "cozone" / "gui" / "studio" / "motion.py"
    qt_utils_path = REPO_ROOT / "cozone" / "gui" / "studio" / "qt_utils.py"
    test_path = Path(__file__).resolve()

    motion_src = motion_path.read_text(encoding="utf-8")
    tree = ast.parse(motion_src, filename=str(motion_path))

    except_exception_pass: list[int] = []
    broad_excepts: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        exc_label = ast.unparse(node.type) if node.type is not None else "BARE"
        if exc_label in ("Exception", "BaseException", "BARE"):
            broad_excepts.append((node.lineno, exc_label))
            if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                except_exception_pass.append(node.lineno)

    assert except_exception_pass == [], (
        f"motion.py must have 0 `except Exception: pass` blocks, found at lines: {except_exception_pass}"
    )
    assert broad_excepts == [], (
        f"motion.py must have 0 broad `except Exception` / bare `except:` blocks, found: {broad_excepts}"
    )

    # Confirm qt_utils helpers are exported and wired into motion.py
    for helper_name in ("is_alive_qobject", "safe_disconnect", "safe_stop_timer", "safe_stop_animation"):
        assert helper_name in QU.__all__
        assert callable(getattr(QU, helper_name))
        assert helper_name in motion_src

    # Zero hardcoded hex literals, pure LF, no BOM, and zero privacy-gate hits
    needles = privacy_gate.words()
    for p in (motion_path, qt_utils_path, test_path):
        raw = p.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {p.name}"
        assert b"\r\n" not in raw, f"CRLF in {p.name}"
        if p in (motion_path, qt_utils_path):
            text = raw.decode("utf-8")
            assert _HEX_RE.findall(text) == [], f"Hardcoded hex literal in {p.name}"
        if needles:
            assert not privacy_gate.hit(p.name.encode("utf-8") + b"\n" + raw, needles), (
                f"privacy_gate hit in {p.name}"
            )
