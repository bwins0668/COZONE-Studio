"""Regression suite for COZONE v1.5.0 E07 canonical ClickJumpSlider & install_click_jump_behavior."""
from __future__ import annotations

import ast
import gc
import re
import subprocess
import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QKeyEvent, QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication, QSlider, QWidget

from cozone.gui.studio.theme import resolved_tokens, studio_theme, wcag_contrast_ratio
from cozone.gui.studio.widgets import ClickJumpSlider, install_click_jump_behavior

REPO_ROOT = Path(__file__).resolve().parent.parent
WIDGETS_PY = REPO_ROOT / "cozone" / "gui" / "studio" / "widgets.py"
HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{6}\b")


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _send_mouse(
    widget: QWidget,
    event_type: QEvent.Type,
    pos: QPointF,
    *,
    button: Qt.MouseButton = Qt.LeftButton,
    buttons: Qt.MouseButtons | None = None,
) -> QMouseEvent:
    if buttons is None:
        buttons = button if event_type in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove) else Qt.NoButton
    gpos = QPointF(widget.mapToGlobal(pos.toPoint()))
    ev = QMouseEvent(event_type, pos, pos, gpos, button, buttons, Qt.NoModifier)
    QApplication.sendEvent(widget, ev)
    return ev


def _click_at_ratio(slider: QSlider, ratio: float) -> None:
    if slider.orientation() == Qt.Horizontal:
        x = max(0.0, min(float(slider.width() - 1), ratio * float(slider.width() - 1)))
        pos = QPointF(x, float(slider.height()) / 2.0)
    else:
        y = max(0.0, min(float(slider.height() - 1), ratio * float(slider.height() - 1)))
        pos = QPointF(float(slider.width()) / 2.0, y)
    _send_mouse(slider, QEvent.Type.MouseButtonPress, pos, button=Qt.LeftButton, buttons=Qt.LeftButton)
    _send_mouse(slider, QEvent.Type.MouseButtonRelease, pos, button=Qt.LeftButton, buttons=Qt.NoButton)


def _send_wheel(
    slider: QSlider,
    delta_y: int = 120,
    delta_x: int = 0,
    *,
    inverted: bool = False,
) -> QWheelEvent:
    pos = QPointF(float(slider.width()) / 2.0, float(slider.height()) / 2.0)
    gpos = QPointF(slider.mapToGlobal(pos.toPoint()))
    ev = QWheelEvent(
        pos,
        gpos,
        QPoint(0, 0),
        QPoint(int(delta_x), int(delta_y)),
        Qt.NoButton,
        Qt.NoModifier,
        Qt.NoScrollPhase,
        bool(inverted),
    )
    QApplication.sendEvent(slider, ev)
    return ev


def _send_key(slider: QSlider, key: Qt.Key) -> None:
    ev = QKeyEvent(QEvent.Type.KeyPress, key, Qt.NoModifier)
    QApplication.sendEvent(slider, ev)


def _make_slider(qapp, kind: str, *, orientation: Qt.Orientation = Qt.Horizontal, width: int = 260, height: int = 24) -> QSlider:
    if kind == "subclass":
        slider: QSlider = ClickJumpSlider(orientation)
    else:
        slider = QSlider(orientation)
        install_click_jump_behavior(slider)
    slider.setRange(0, 100)
    slider.setPageStep(10)
    slider.setSingleStep(1)
    slider.setValue(0)
    slider.resize(width, height)
    slider.show()
    qapp.processEvents()
    return slider


def test_constructor_overloads_and_idempotent_installer(qapp) -> None:
    host = QWidget()
    try:
        s_default = ClickJumpSlider()
        assert s_default.orientation() == Qt.Horizontal
        assert s_default.parent() is None
        assert s_default.property("_og_click_jump") is True

        s_parent_only = ClickJumpSlider(host)
        assert s_parent_only.orientation() == Qt.Horizontal
        assert s_parent_only.parent() is host

        s_vert = ClickJumpSlider(Qt.Vertical, host, wheel_step=4)
        assert s_vert.orientation() == Qt.Vertical
        assert s_vert.parent() is host
        assert s_vert.wheel_step == 4
        assert s_vert.effective_wheel_step() == 4

        s_kw = ClickJumpSlider(parent=host, wheel_step=0)
        assert s_kw.orientation() == Qt.Horizontal
        assert s_kw.parent() is host
        assert s_kw.wheel_step is None
        assert s_kw.effective_wheel_step() == 1

        # Calling installer on ClickJumpSlider updates wheel_step without adding a filter
        assert install_click_jump_behavior(s_default, wheel_step=3) is s_default
        assert s_default.wheel_step == 3
        assert getattr(s_default, "_og_click_jump_filter", None) is None

        # Calling installer repeatedly on plain QSlider is idempotent
        plain = QSlider(Qt.Horizontal, host)
        assert install_click_jump_behavior(plain, wheel_step=2) is plain
        flt1 = getattr(plain, "_og_click_jump_filter", None)
        assert flt1 is not None
        assert install_click_jump_behavior(plain, wheel_step=5) is plain
        assert getattr(plain, "_og_click_jump_filter", None) is flt1
        assert flt1.wheel_step == 5

        with pytest.raises(TypeError):
            install_click_jump_behavior(host)  # type: ignore[arg-type]

        s_default.close()
        s_default.deleteLater()
    finally:
        host.close()
        host.deleteLater()
        qapp.processEvents()


def test_plain_qslider_baseline_steps_by_pagestep_unlike_click_jump(qapp) -> None:
    """Confirm standard QSlider steps by pageStep=10 while ClickJumpSlider jumps to ~70%."""
    plain = QSlider(Qt.Horizontal)
    plain.setRange(0, 100)
    plain.setPageStep(10)
    plain.setValue(0)
    plain.resize(260, 24)
    plain.show()
    qapp.processEvents()
    try:
        _click_at_ratio(plain, 0.70)
        assert plain.value() == 10

        install_click_jump_behavior(plain)
        plain.setValue(0)
        _click_at_ratio(plain, 0.70)
        assert abs(plain.value() - 70) <= 3
    finally:
        plain.close()
        plain.deleteLater()
        qapp.processEvents()


@pytest.mark.parametrize("kind", ["subclass", "installed"])
@pytest.mark.parametrize("theme_name", ["obsidian", "alabaster"])
@pytest.mark.parametrize(
    ("ratio", "expected"),
    [
        (0.0, 0),
        (0.25, 25),
        (0.70, 70),
        (1.0, 100),
    ],
)
def test_left_click_jump_exact_ratios_within_3_percent(qapp, kind: str, theme_name: str, ratio: float, expected: int) -> None:
    prev_pref = studio_theme.preference
    slider = None
    try:
        studio_theme.apply(theme_name, app=qapp)
        slider = _make_slider(qapp, kind, width=260, height=24)
        slider.setValue(50 if expected == 0 else 0)
        _click_at_ratio(slider, ratio)
        assert abs(slider.value() - expected) <= 3, (
            f"kind={kind} theme={theme_name} ratio={ratio}: got {slider.value()}, expected {expected}±3"
        )
        assert not slider.isSliderDown()
    finally:
        if slider is not None:
            slider.close()
            slider.deleteLater()
        studio_theme.apply(prev_pref, app=qapp)
        qapp.processEvents()


@pytest.mark.parametrize("kind", ["subclass", "installed"])
def test_click_and_smooth_live_drag_signal_lifecycle(qapp, kind: str) -> None:
    slider = _make_slider(qapp, kind, width=300, height=24)
    events: list[tuple] = []
    slider.sliderPressed.connect(lambda: events.append(("pressed", slider.isSliderDown())))
    slider.sliderMoved.connect(lambda v: events.append(("moved", v, slider.isSliderDown())))
    slider.valueChanged.connect(lambda v: events.append(("valueChanged", v, slider.isSliderDown())))
    slider.sliderReleased.connect(lambda: events.append(("released", slider.value(), slider.isSliderDown())))
    try:
        # 1. Press at 25% -> sliderDown=True, pressed, moved, valueChanged
        p25 = QPointF(0.25 * (slider.width() - 1), 12.0)
        _send_mouse(slider, QEvent.Type.MouseButtonPress, p25, button=Qt.LeftButton, buttons=Qt.LeftButton)
        assert slider.isSliderDown() is True
        v25 = slider.value()
        assert abs(v25 - 25) <= 3
        assert events[0] == ("pressed", True)
        assert any(e[0] == "moved" and e[1] == v25 and e[2] is True for e in events)
        assert any(e[0] == "valueChanged" and e[1] == v25 and e[2] is True for e in events)

        # 2. Drag to 70% -> moved + valueChanged while still down
        p70 = QPointF(0.70 * (slider.width() - 1), 12.0)
        _send_mouse(slider, QEvent.Type.MouseMove, p70, button=Qt.NoButton, buttons=Qt.LeftButton)
        assert slider.isSliderDown() is True
        v70 = slider.value()
        assert abs(v70 - 70) <= 3
        assert any(e[0] == "moved" and e[1] == v70 and e[2] is True for e in events)
        assert any(e[0] == "valueChanged" and e[1] == v70 and e[2] is True for e in events)

        # 3. Drag past right edge clamps cleanly to maximum (100)
        p_over = QPointF(float(slider.width() + 40), 12.0)
        _send_mouse(slider, QEvent.Type.MouseMove, p_over, button=Qt.NoButton, buttons=Qt.LeftButton)
        assert slider.value() == 100

        # 4. Release at 100% -> sliderDown=False and sliderReleased emitted once
        _send_mouse(slider, QEvent.Type.MouseButtonRelease, p_over, button=Qt.LeftButton, buttons=Qt.NoButton)
        assert slider.isSliderDown() is False
        released_events = [e for e in events if e[0] == "released"]
        assert released_events == [("released", 100, False)]
        pressed_events = [e for e in events if e[0] == "pressed"]
        assert len(pressed_events) == 1

        # 5. Clicking at current position (100%) still emits pressed, moved(100), released without spurious valueChanged
        events.clear()
        p100 = QPointF(float(slider.width() - 1), 12.0)
        _send_mouse(slider, QEvent.Type.MouseButtonPress, p100, button=Qt.LeftButton, buttons=Qt.LeftButton)
        _send_mouse(slider, QEvent.Type.MouseButtonRelease, p100, button=Qt.LeftButton, buttons=Qt.NoButton)
        assert ("pressed", True) in events
        assert ("moved", 100, True) in events
        assert ("released", 100, False) in events
        assert not any(e[0] == "valueChanged" for e in events)
    finally:
        slider.close()
        slider.deleteLater()
        qapp.processEvents()


@pytest.mark.parametrize("kind", ["subclass", "installed"])
def test_non_tracking_drag_commits_value_on_release(qapp, kind: str) -> None:
    slider = _make_slider(qapp, kind, width=260, height=24)
    slider.setTracking(False)
    moved_vals: list[int] = []
    changed_vals: list[int] = []
    released: list[int] = []
    slider.sliderMoved.connect(moved_vals.append)
    slider.valueChanged.connect(changed_vals.append)
    slider.sliderReleased.connect(lambda: released.append(slider.sliderPosition()))
    try:
        p70 = QPointF(0.70 * (slider.width() - 1), 12.0)
        _send_mouse(slider, QEvent.Type.MouseButtonPress, p70, button=Qt.LeftButton, buttons=Qt.LeftButton)
        assert slider.isSliderDown() is True
        assert abs(slider.sliderPosition() - 70) <= 3
        assert slider.value() == 0
        assert changed_vals == []
        assert len(moved_vals) == 1

        _send_mouse(slider, QEvent.Type.MouseButtonRelease, p70, button=Qt.LeftButton, buttons=Qt.NoButton)
        assert slider.isSliderDown() is False
        assert abs(slider.value() - 70) <= 3
        assert changed_vals == [slider.value()]
        assert len(released) == 1
    finally:
        slider.close()
        slider.deleteLater()
        qapp.processEvents()


@pytest.mark.parametrize("kind", ["subclass", "installed"])
def test_wheel_fine_step_respects_single_step_and_custom_wheel_step(qapp, kind: str) -> None:
    slider = _make_slider(qapp, kind, width=240, height=24)
    try:
        # Default wheel_step=None respects singleStep() (1 notch = 1 * singleStep, not 3x)
        slider.setSingleStep(1)
        slider.setValue(50)
        ev_up = _send_wheel(slider, delta_y=120)
        assert ev_up.isAccepted()
        assert slider.value() == 51

        ev_down = _send_wheel(slider, delta_y=-120)
        assert ev_down.isAccepted()
        assert slider.value() == 50

        # Changing singleStep dynamically changes default fine-step
        slider.setSingleStep(4)
        _send_wheel(slider, delta_y=120)
        assert slider.value() == 54
        _send_wheel(slider, delta_y=-240)  # 2 notches down
        assert slider.value() == 46

        # Explicit wheel_step overrides singleStep
        if isinstance(slider, ClickJumpSlider):
            slider.set_wheel_step(7)
        else:
            install_click_jump_behavior(slider, wheel_step=7)
        _send_wheel(slider, delta_y=120)
        assert slider.value() == 53
        _send_wheel(slider, delta_y=-120)
        assert slider.value() == 46

        # Horizontal trackpad wheel delta fallback
        _send_wheel(slider, delta_y=0, delta_x=120)
        assert slider.value() == 53

        # Inverted controls & natural-scroll inverted flag
        slider.setInvertedControls(True)
        _send_wheel(slider, delta_y=120)
        assert slider.value() == 46
        slider.setInvertedControls(False)
        _send_wheel(slider, delta_y=120, inverted=True)
        assert slider.value() == 39

        # Clamping at bounds
        slider.setValue(98)
        _send_wheel(slider, delta_y=120)
        assert slider.value() == 100
        slider.setValue(2)
        _send_wheel(slider, delta_y=-120)
        assert slider.value() == 0
    finally:
        slider.close()
        slider.deleteLater()
        qapp.processEvents()


@pytest.mark.parametrize("kind", ["subclass", "installed"])
def test_keyboard_navigation_preserved(qapp, kind: str) -> None:
    slider = _make_slider(qapp, kind, width=240, height=24)
    slider.setRange(0, 100)
    slider.setSingleStep(2)
    slider.setPageStep(15)
    slider.setValue(50)
    try:
        _send_key(slider, Qt.Key_Right)
        assert slider.value() == 52
        _send_key(slider, Qt.Key_Left)
        assert slider.value() == 50
        _send_key(slider, Qt.Key_Up)
        assert slider.value() == 52
        _send_key(slider, Qt.Key_Down)
        assert slider.value() == 50
        _send_key(slider, Qt.Key_PageUp)
        assert slider.value() == 65
        _send_key(slider, Qt.Key_PageDown)
        assert slider.value() == 50
        _send_key(slider, Qt.Key_Home)
        assert slider.value() == 0
        _send_key(slider, Qt.Key_End)
        assert slider.value() == 100
    finally:
        slider.close()
        slider.deleteLater()
        qapp.processEvents()


@pytest.mark.parametrize("kind", ["subclass", "installed"])
@pytest.mark.parametrize(
    ("lo", "hi"),
    [
        (-50, 50),
        (100, 500),
        (0, 10_000),
    ],
)
def test_custom_ranges_and_inverted_appearance(qapp, kind: str, lo: int, hi: int) -> None:
    slider = _make_slider(qapp, kind, width=300, height=24)
    slider.setRange(lo, hi)
    span = hi - lo
    tol = max(1, int(round(span * 0.03)))
    try:
        # Normal orientation
        for ratio in (0.0, 0.25, 0.70, 1.0):
            expected = int(round(lo + ratio * span))
            slider.setValue(hi if ratio == 0.0 else lo)
            _click_at_ratio(slider, ratio)
            assert abs(slider.value() - expected) <= tol, f"range=({lo},{hi}) ratio={ratio}: got {slider.value()} expected {expected}±{tol}"

        # Inverted appearance: left (0%) -> hi, 25% -> 75%, 70% -> 30%, right (100%) -> lo
        slider.setInvertedAppearance(True)
        qapp.processEvents()
        for ratio in (0.0, 0.25, 0.70, 1.0):
            expected = int(round(hi - ratio * span))
            slider.setValue(lo if ratio == 0.0 else hi)
            _click_at_ratio(slider, ratio)
            assert abs(slider.value() - expected) <= tol, f"inverted range=({lo},{hi}) ratio={ratio}: got {slider.value()} expected {expected}±{tol}"
    finally:
        slider.close()
        slider.deleteLater()
        qapp.processEvents()


def test_rtl_and_vertical_orientation_click_jump(qapp) -> None:
    # Right-to-left horizontal slider flips direction via opt.upsideDown
    rtl = _make_slider(qapp, "subclass", width=280, height=24)
    rtl.setLayoutDirection(Qt.RightToLeft)
    qapp.processEvents()
    try:
        _click_at_ratio(rtl, 0.0)
        assert rtl.value() == 100
        _click_at_ratio(rtl, 0.70)
        assert abs(rtl.value() - 30) <= 3
        _click_at_ratio(rtl, 1.0)
        assert rtl.value() == 0
    finally:
        rtl.close()
        rtl.deleteLater()

    # Vertical slider: top (0%) -> max (100), bottom (100%) -> min (0)
    vert = _make_slider(qapp, "installed", orientation=Qt.Vertical, width=24, height=260)
    try:
        _click_at_ratio(vert, 0.0)
        assert vert.value() == 100
        _click_at_ratio(vert, 0.70)
        assert abs(vert.value() - 30) <= 3
        _click_at_ratio(vert, 1.0)
        assert vert.value() == 0
    finally:
        vert.close()
        vert.deleteLater()
        qapp.processEvents()


@pytest.mark.parametrize("kind", ["subclass", "installed"])
def test_non_left_click_disabled_zero_span_and_mid_drag_hide_safety(qapp, kind: str) -> None:
    slider = _make_slider(qapp, kind, width=240, height=24)
    slider.setValue(20)
    released: list[bool] = []
    slider.sliderReleased.connect(lambda: released.append(True))
    try:
        # Right-click must not jump
        p70 = QPointF(0.70 * (slider.width() - 1), 12.0)
        _send_mouse(slider, QEvent.Type.MouseButtonPress, p70, button=Qt.RightButton, buttons=Qt.RightButton)
        _send_mouse(slider, QEvent.Type.MouseButtonRelease, p70, button=Qt.RightButton, buttons=Qt.NoButton)
        assert slider.value() == 20

        # Disabled slider must not change value on click or wheel
        slider.setEnabled(False)
        _click_at_ratio(slider, 0.70)
        _send_wheel(slider, delta_y=120)
        assert slider.value() == 20
        slider.setEnabled(True)

        # Enabled zero-delta wheel is ignored without altering value
        ev_zero = _send_wheel(slider, delta_y=0, delta_x=0)
        assert not ev_zero.isAccepted()
        assert slider.value() == 20

        # Zero-span range stays safe and ignores wheel
        slider.setRange(42, 42)
        _click_at_ratio(slider, 0.70)
        ev_zero_span = _send_wheel(slider, delta_y=120)
        assert not ev_zero_span.isAccepted()
        assert slider.value() == 42
        slider.setRange(0, 100)
        slider.setValue(0)

        # Hiding slider mid-drag cancels drag cleanly and emits sliderReleased
        _send_mouse(slider, QEvent.Type.MouseButtonPress, p70, button=Qt.LeftButton, buttons=Qt.LeftButton)
        assert slider.isSliderDown() is True
        slider.hide()
        qapp.processEvents()
        assert slider.isSliderDown() is False
        assert len(released) == 1
    finally:
        slider.close()
        slider.deleteLater()
        qapp.processEvents()


def test_widgets_py_zero_hex_no_raw_qslider_and_wcag_contrast(qapp) -> None:
    src = WIDGETS_PY.read_text(encoding="utf-8")
    tree = ast.parse(src)

    # 1. Zero hardcoded #RRGGBB hex literals in widgets.py
    hex_hits = HEX_LITERAL_RE.findall(src)
    assert hex_hits == [], f"Forbidden #RRGGBB hex literals in widgets.py: {hex_hits}"

    # 2. No direct QSlider(...) instantiations inside widgets.py
    raw_qslider_calls = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "QSlider")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "QSlider")
        )
    ]
    assert raw_qslider_calls == [], f"Raw QSlider() instantiation found in widgets.py lines: {raw_qslider_calls}"

    # 3. >= 4.5:1 WCAG contrast in obsidian & alabaster for slider active/handle accent over backgrounds & track
    for theme_name in ("obsidian", "alabaster"):
        tok = resolved_tokens(theme_name)
        for bg_role in ("bg", "surface", "card", "track"):
            ratio = wcag_contrast_ratio(tok["accent"], tok[bg_role])
            assert ratio >= 4.5, f"{theme_name}: accent vs {bg_role} contrast {ratio:.2f} < 4.5"

    # 4. Rendering & theme-switch lifecycle smoke test in obsidian and alabaster
    prev_pref = studio_theme.preference
    slider: ClickJumpSlider | None = None
    try:
        slider = ClickJumpSlider(Qt.Horizontal)
        slider.setRange(0, 100)
        slider.setValue(65)
        slider.resize(240, 24)
        slider.show()
        slider.setFocus(Qt.TabFocusReason)
        for theme_name in ("obsidian", "alabaster"):
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            pm = slider.grab()
            assert not pm.isNull()
            assert pm.width() >= 240 and pm.height() >= 24
        slider.close()
        slider.deleteLater()
        slider = None
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()
        gc.collect()
        studio_theme.apply("obsidian", app=qapp)
        qapp.processEvents()
    finally:
        if slider is not None:
            slider.close()
            slider.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        studio_theme.apply(prev_pref, app=qapp)
        qapp.processEvents()


def test_e07_owned_files_pass_privacy_gate_zero_hits(tmp_path: Path) -> None:
    from tools import privacy_gate

    owned = [
        WIDGETS_PY,
        Path(__file__).resolve(),
    ]
    staged = tmp_path / "e07_stage"
    staged.mkdir(parents=True, exist_ok=True)
    needles = privacy_gate.words()
    for fp in owned:
        raw = fp.read_bytes()
        assert not privacy_gate.hit(fp.name.encode("utf-8") + b"\n" + raw, needles), f"privacy hit in {fp.name}"
        (staged / fp.name).write_bytes(raw)
    assert privacy_gate.scan_tree(staged, needles) == []
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(REPO_ROOT / "tools" / "privacy_gate.py"), "--tree", str(staged)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"privacy_gate failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "0 hits" in proc.stdout
