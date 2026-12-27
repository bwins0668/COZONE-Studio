"""COZONE Studio v1.5.0 E09: Zero-Reparenting VideoViewportContainer 5-Mode Aspect Ratio & FrameTransform Helper."""
from __future__ import annotations

import ast
import math
import os
from pathlib import Path
import re

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QPointF, QRect, QSize, Qt
from PySide6.QtGui import QColor, QContextMenuEvent, QImage, QMouseEvent, QPalette, QWheelEvent
from PySide6.QtMultimedia import QtVideo
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import QApplication, QStackedWidget, QVBoxLayout, QWidget

from cozone.gui.studio.video_viewport import (
    ASPECT_MODES,
    ASPECT_MODE_LABELS,
    ASPECT_MODE_SPECS,
    ASPECT_RATIOS,
    VideoViewportContainer,
    _VideoViewportContainer,
    apply_frame_transform_to_image,
    aspect_mode_label,
    compute_viewport_child_rect,
    next_aspect_mode,
    normalize_aspect_mode,
    qt_aspect_ratio_mode,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "cozone" / "gui" / "studio" / "video_viewport.py"
_HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def _make_unique_pixel_image(width: int = 6, height: int = 4) -> QImage:
    """Create a non-square image where every pixel (x, y) has a distinct RGB triple."""
    img = QImage(width, height, QImage.Format.Format_ARGB32)
    for y in range(height):
        for x in range(width):
            img.setPixelColor(x, y, QColor(x * 40 + 10, y * 60 + 15, (x + y) * 20 + 5, 255))
    return img


def _expected_transformed_pixel(
    x: int,
    y: int,
    width: int,
    height: int,
    *,
    rotate_deg: int,
    mirror_h: bool,
    mirror_v: bool,
) -> tuple[int, int, int, int]:
    """Return ``(out_x, out_y, out_w, out_h)`` for Qt 6 Display = Mirror(Rotate(Source))."""
    deg = rotate_deg % 360
    if deg == 0:
        rx, ry, rw, rh = x, y, width, height
    elif deg == 90:
        rx, ry, rw, rh = height - 1 - y, x, height, width
    elif deg == 180:
        rx, ry, rw, rh = width - 1 - x, height - 1 - y, width, height
    elif deg == 270:
        rx, ry, rw, rh = y, width - 1 - x, height, width
    else:  # pragma: no cover
        raise AssertionError(f"Unsupported angle: {rotate_deg}")

    mx = (rw - 1 - rx) if mirror_h else rx
    my = (rh - 1 - ry) if mirror_v else ry
    return mx, my, rw, rh


# ---------------------------------------------------------------------------
# 1. Exports, Labels, Mode Cycling & Static Hygiene
# ---------------------------------------------------------------------------
def test_aspect_modes_labels_and_cycle_order() -> None:
    assert ASPECT_MODES == ("fit", "fill", "16:9", "4:3", "21:9")
    assert _VideoViewportContainer is VideoViewportContainer
    assert [ASPECT_MODE_LABELS[m] for m in ASPECT_MODES] == ["适应", "铺满裁切", "16:9", "4:3", "21:9"]
    assert ASPECT_MODE_SPECS == (
        ("fit", "适应"),
        ("fill", "铺满裁切"),
        ("16:9", "16:9"),
        ("4:3", "4:3"),
        ("21:9", "21:9"),
    )

    cur = "fit"
    visited = [cur]
    for _ in range(len(ASPECT_MODES)):
        cur = next_aspect_mode(cur)
        visited.append(cur)
    assert visited == ["fit", "fill", "16:9", "4:3", "21:9", "fit"]

    # Case/whitespace normalization and unknown fallback
    assert normalize_aspect_mode(" FILL ") == "fill"
    assert normalize_aspect_mode("unknown-mode") == "fit"
    assert normalize_aspect_mode(None) == "fit"
    assert aspect_mode_label("fill") == "铺满裁切"
    assert aspect_mode_label("bad") == "适应"
    assert next_aspect_mode("unknown") == "fit"
    assert next_aspect_mode(" 21:9 ") == "fit"

    assert qt_aspect_ratio_mode("fit") == Qt.AspectRatioMode.KeepAspectRatio
    assert qt_aspect_ratio_mode("fill") == Qt.AspectRatioMode.KeepAspectRatioByExpanding
    for fixed in ("16:9", "4:3", "21:9"):
        assert qt_aspect_ratio_mode(fixed) == Qt.AspectRatioMode.IgnoreAspectRatio


def test_video_viewport_module_static_hygiene_zero_hex_lf_no_bare_except() -> None:
    raw = MODULE_PATH.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM is forbidden"
    assert b"\r\n" not in raw, "CRLF line endings are forbidden"

    source = raw.decode("utf-8")
    hex_hits = _HEX_COLOR_RE.findall(source)
    assert hex_hits == [], f"Hardcoded hex literal(s) forbidden in video_viewport.py: {hex_hits}"

    tree = ast.parse(source, filename=str(MODULE_PATH))
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        is_bare = node.type is None
        is_broad = isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException")
        is_pass = len(node.body) == 1 and (
            isinstance(node.body[0], ast.Pass)
            or (
                isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and node.body[0].value.value is Ellipsis
            )
        )
        if is_bare:
            offenders.append(f"L{node.lineno}: bare except")
        elif is_broad and is_pass:
            offenders.append(f"L{node.lineno}: except {node.type.id}: pass")
    assert offenders == [], f"Forbidden except handler(s): {offenders}"


# ---------------------------------------------------------------------------
# 2. Pure Geometry: All 5 Modes on Ultrawide (2560x1080) & Narrow (940x620)
# ---------------------------------------------------------------------------
def test_compute_viewport_child_rect_ultrawide_2560x1080_all_five_modes() -> None:
    w, h = 2560, 1080
    bounds = QRect(0, 0, w, h)

    r_fit = compute_viewport_child_rect(w, h, "fit")
    assert r_fit == QRect(0, 0, 2560, 1080)

    # Ultrawide container (2.37) is wider than 16:9 (1.78) -> vertical overscan filling width
    r_fill = compute_viewport_child_rect(w, h, "fill", source_aspect=16.0 / 9.0)
    assert r_fill == QRect(0, -180, 2560, 1440)
    assert r_fill.contains(bounds)
    assert r_fill.y() < 0 and r_fill.height() > h
    assert abs((r_fill.width() / r_fill.height()) - (16.0 / 9.0)) < 1e-4

    # Fixed ratios must be strictly fitted & centered inside (2560, 1080) (never full-window stretch!)
    r_16_9 = compute_viewport_child_rect(w, h, "16:9")
    assert r_16_9 == QRect(320, 0, 1920, 1080)
    assert bounds.contains(r_16_9)
    assert r_16_9.width() < w
    assert abs((r_16_9.width() / r_16_9.height()) - ASPECT_RATIOS["16:9"]) < 1e-4

    r_4_3 = compute_viewport_child_rect(w, h, "4:3")
    assert r_4_3 == QRect(560, 0, 1440, 1080)
    assert bounds.contains(r_4_3)
    assert abs((r_4_3.width() / r_4_3.height()) - ASPECT_RATIOS["4:3"]) < 1e-4

    r_21_9 = compute_viewport_child_rect(w, h, "21:9")
    assert r_21_9 == QRect(20, 0, 2520, 1080)
    assert bounds.contains(r_21_9)
    assert abs((r_21_9.width() / r_21_9.height()) - ASPECT_RATIOS["21:9"]) < 1e-4


def test_compute_viewport_child_rect_narrow_940x620_all_five_modes() -> None:
    w, h = 940, 620
    bounds = QRect(0, 0, w, h)

    r_fit = compute_viewport_child_rect(w, h, "fit")
    assert r_fit == QRect(0, 0, 940, 620)

    # Narrow container (1.516) is taller than 16:9 (1.778) -> horizontal overscan filling height
    r_fill = compute_viewport_child_rect(w, h, "fill", source_aspect=16.0 / 9.0)
    assert r_fill == QRect(-81, 0, 1102, 620)
    assert r_fill.contains(bounds)
    assert r_fill.x() < 0 and r_fill.width() > w
    assert abs((r_fill.width() / r_fill.height()) - (16.0 / 9.0)) < 2e-3

    # 16:9 letterboxed inside 940x620
    r_16_9 = compute_viewport_child_rect(w, h, "16:9")
    assert r_16_9 == QRect(0, 45, 940, 529)
    assert bounds.contains(r_16_9)
    assert r_16_9.height() < h
    assert abs((r_16_9.width() / r_16_9.height()) - ASPECT_RATIOS["16:9"]) < 2e-3

    # 4:3 pillarboxed inside 940x620 (1.516 > 1.333)
    r_4_3 = compute_viewport_child_rect(w, h, "4:3")
    assert r_4_3 == QRect(56, 0, 827, 620)
    assert bounds.contains(r_4_3)
    assert r_4_3.width() < w
    assert abs((r_4_3.width() / r_4_3.height()) - ASPECT_RATIOS["4:3"]) < 2e-3

    # 21:9 letterboxed inside 940x620
    r_21_9 = compute_viewport_child_rect(w, h, "21:9")
    assert r_21_9 == QRect(0, 108, 940, 403)
    assert bounds.contains(r_21_9)
    assert r_21_9.height() < h
    assert abs((r_21_9.width() / r_21_9.height()) - ASPECT_RATIOS["21:9"]) < 2e-3


def test_compute_viewport_child_rect_edge_cases() -> None:
    assert compute_viewport_child_rect(0, 1080, "16:9") == QRect(0, 0, 0, 0)
    assert compute_viewport_child_rect(1920, 0, "fill") == QRect(0, 0, 0, 0)
    assert compute_viewport_child_rect(-10, -20, "fit") == QRect(0, 0, 0, 0)

    # Exact aspect match in fill produces zero overscan
    assert compute_viewport_child_rect(1920, 1080, "fill", source_aspect=16.0 / 9.0) == QRect(0, 0, 1920, 1080)

    # 4:3 source in 940x620 container overscans vertically in fill mode
    r_43_fill = compute_viewport_child_rect(940, 620, "fill", source_aspect=4.0 / 3.0)
    assert r_43_fill.contains(QRect(0, 0, 940, 620))
    assert r_43_fill.width() == 940 and r_43_fill.height() == 705 and r_43_fill.y() == -43

    # Non-finite / non-positive source_aspect falls back cleanly to 16:9
    for bad in (0.0, -1.5, math.nan, math.inf, -math.inf):
        assert compute_viewport_child_rect(2560, 1080, "fill", source_aspect=bad) == QRect(0, -180, 2560, 1440)


# ---------------------------------------------------------------------------
# 3. Live VideoViewportContainer: Geometry, Black Palette & Zero Reparenting
# ---------------------------------------------------------------------------
class _ParentChangeSpy(QObject):
    def __init__(self) -> None:
        super().__init__()
        self.parent_events: list[QEvent.Type] = []

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        del obj
        if event.type() in (QEvent.Type.ParentAboutToChange, QEvent.Type.ParentChange):
            self.parent_events.append(event.type())
        return False


def test_video_viewport_container_all_modes_and_zero_reparenting(qapp: QApplication) -> None:
    host = QWidget()
    lay = QVBoxLayout(host)
    lay.setContentsMargins(0, 0, 0, 0)
    stack = QStackedWidget(host)
    # Deliberately paint a bright parent stylesheet to prove letterbox stays pure black via Qt.black/QPalette
    stack.setStyleSheet("background: white;")
    lay.addWidget(stack)

    placeholder = QWidget(stack)
    viewport = VideoViewportContainer(stack)
    stack.addWidget(placeholder)
    stack.addWidget(viewport)
    stack.setCurrentWidget(viewport)

    child = viewport.video_widget
    assert isinstance(child, QVideoWidget)
    assert child.parent() is viewport
    assert viewport.autoFillBackground() is True
    assert viewport.palette().color(QPalette.ColorRole.Window) == QColor(Qt.GlobalColor.black)

    parent_spy = _ParentChangeSpy()
    child.installEventFilter(parent_spy)
    emitted_modes: list[str] = []
    viewport.aspect_mode_changed.connect(emitted_modes.append)

    try:
        for size in (QSize(2560, 1080), QSize(940, 620)):
            host.resize(size)
            host.show()
            _flush(qapp)
            assert viewport.size() == size

            for mode in ASPECT_MODES:
                applied = viewport.set_aspect_mode(mode)
                _flush(qapp, 2)
                assert applied == mode
                assert viewport.aspect_mode == mode
                assert viewport.aspect_label == ASPECT_MODE_LABELS[mode]
                expected_rect = compute_viewport_child_rect(size.width(), size.height(), mode)
                assert child.geometry() == expected_rect
                assert viewport.child_rect() == expected_rect
                assert child.aspectRatioMode() == qt_aspect_ratio_mode(mode)
                assert child.parent() is viewport
                assert viewport.video_widget is child

        # Simulate fullscreen/page/hide/show transitions & source aspect changes with ZERO reparenting
        host.showFullScreen()
        _flush(qapp)
        viewport.cycle_aspect_mode()
        viewport.set_source_size(2560, 1080)
        _flush(qapp, 2)
        assert child.parent() is viewport

        stack.setCurrentWidget(placeholder)
        _flush(qapp, 2)
        stack.setCurrentWidget(viewport)
        host.showNormal()
        host.resize(940, 620)
        _flush(qapp)
        assert child.parent() is viewport
        assert viewport.video_widget is child
        assert parent_spy.parent_events == [], f"Unexpected reparent event(s): {parent_spy.parent_events}"

        # Verify pure black pillarbox pixel in 4:3 mode on 940x620 (left bar is x in [0, 56))
        viewport.set_aspect_mode("4:3")
        _flush(qapp)
        grabbed = viewport.grab().toImage()
        assert not grabbed.isNull()
        bar_pixel = grabbed.pixelColor(4, grabbed.height() // 2)
        assert (bar_pixel.red(), bar_pixel.green(), bar_pixel.blue()) == (0, 0, 0)

        assert emitted_modes[0] == "fill"
    finally:
        child.removeEventFilter(parent_spy)
        viewport.shutdown()
        viewport.shutdown()  # idempotent
        host.close()
        host.deleteLater()
        _flush(qapp)


def test_video_viewport_container_constructor_variants_preserve_permanent_child(qapp: QApplication) -> None:
    parent = QWidget()
    injected = QVideoWidget()
    vp = VideoViewportContainer(injected, parent)
    try:
        assert vp.parentWidget() is parent
        assert vp.video_widget is injected
        assert injected.parent() is vp
        assert injected.isVisibleTo(vp)

        vp.resize(940, 620)
        vp.set_aspect_mode("21:9")
        assert injected.geometry() == QRect(0, 108, 940, 403)
        assert injected.aspectRatioMode() == Qt.AspectRatioMode.IgnoreAspectRatio
    finally:
        vp.shutdown()
        parent.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 4. Mouse, Wheel & Context-Menu Event Forwarding (Zero Duplication)
# ---------------------------------------------------------------------------
class _EventRecorder(QObject):
    def __init__(self, *, consume_types: set[QEvent.Type] | None = None) -> None:
        super().__init__()
        self.consume_types = set(consume_types or ())
        self.events: list[tuple[QEvent.Type, tuple[float, float], int]] = []

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        del obj
        et = event.type()
        if et in (
            QEvent.Type.MouseMove,
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseButtonRelease,
            QEvent.Type.MouseButtonDblClick,
        ):
            pos = event.position()
            self.events.append((et, (round(pos.x(), 2), round(pos.y(), 2)), int(event.button().value)))
            if et in self.consume_types:
                event.accept()
                return True
        elif et == QEvent.Type.Wheel:
            pos = event.position()
            self.events.append((et, (round(pos.x(), 2), round(pos.y(), 2)), event.angleDelta().y()))
            if et in self.consume_types:
                event.accept()
                return True
        elif et == QEvent.Type.ContextMenu:
            pos = event.pos()
            self.events.append((et, (float(pos.x()), float(pos.y())), 0))
            if et in self.consume_types:
                event.accept()
                return True
        return False


def test_video_viewport_forwards_mouse_wheel_and_context_events_with_mapped_coords(qapp: QApplication) -> None:
    parent = QWidget()
    parent.resize(2560, 1080)
    parent.setMouseTracking(True)
    vp = VideoViewportContainer(parent)
    vp.setGeometry(0, 0, 2560, 1080)
    vp.set_aspect_mode("16:9")  # child sits at (320, 0, 1920, 1080)
    parent.show()
    _flush(qapp)

    child = vp.video_widget
    assert child is not None
    assert child.geometry() == QRect(320, 0, 1920, 1080)

    vp_rec = _EventRecorder(
        consume_types={
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseButtonRelease,
            QEvent.Type.MouseButtonDblClick,
            QEvent.Type.Wheel,
            QEvent.Type.ContextMenu,
        }
    )
    parent_rec = _EventRecorder()
    vp.installEventFilter(vp_rec)
    parent.installEventFilter(parent_rec)

    try:
        local = QPointF(25.0, 40.0)
        global_pt = QPointF(child.mapToGlobal(QPoint(25, 40)))
        for et, btn in (
            (QEvent.Type.MouseMove, Qt.MouseButton.NoButton),
            (QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton),
            (QEvent.Type.MouseButtonRelease, Qt.MouseButton.LeftButton),
            (QEvent.Type.MouseButtonDblClick, Qt.MouseButton.LeftButton),
        ):
            ev = QMouseEvent(et, local, local, global_pt, btn, btn, Qt.KeyboardModifier.NoModifier)
            QCoreApplication.sendEvent(child, ev)

        wev = QWheelEvent(
            local,
            global_pt,
            QPoint(0, 0),
            QPoint(0, 120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QCoreApplication.sendEvent(child, wev)
        assert wev.isAccepted() is True

        cev = QContextMenuEvent(
            QContextMenuEvent.Reason.Mouse,
            QPoint(25, 40),
            child.mapToGlobal(QPoint(25, 40)),
            Qt.KeyboardModifier.NoModifier,
        )
        QCoreApplication.sendEvent(child, cev)
        assert cev.isAccepted() is True

        # Every event reached viewport exactly ONCE with coordinates offset by child.pos() == (320, 0)
        assert vp_rec.events == [
            (QEvent.Type.MouseMove, (345.0, 40.0), int(Qt.MouseButton.NoButton.value)),
            (QEvent.Type.MouseButtonPress, (345.0, 40.0), int(Qt.MouseButton.LeftButton.value)),
            (QEvent.Type.MouseButtonRelease, (345.0, 40.0), int(Qt.MouseButton.LeftButton.value)),
            (QEvent.Type.MouseButtonDblClick, (345.0, 40.0), int(Qt.MouseButton.LeftButton.value)),
            (QEvent.Type.Wheel, (345.0, 40.0), 120),
            (QEvent.Type.ContextMenu, (345.0, 40.0), 0),
        ]
        # Consumed events did not leak to parent; unconsumed MouseMove bubbled once
        assert parent_rec.events == [
            (QEvent.Type.MouseMove, (345.0, 40.0), int(Qt.MouseButton.NoButton.value)),
        ]

        # Now verify unconsumed Wheel on BOTH child AND black pillarbox bar bubbles cleanly to parent
        vp.removeEventFilter(vp_rec)
        parent_rec.events.clear()
        parent_rec.consume_types.add(QEvent.Type.Wheel)

        wev_child = QWheelEvent(
            QPointF(10.0, 20.0),
            QPointF(child.mapToGlobal(QPoint(10, 20))),
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QCoreApplication.sendEvent(child, wev_child)
        assert wev_child.isAccepted() is True

        wev_bar = QWheelEvent(
            QPointF(5.0, 15.0),
            QPointF(vp.mapToGlobal(QPoint(5, 15))),
            QPoint(0, 0),
            QPoint(0, 240),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QCoreApplication.sendEvent(vp, wev_bar)
        assert wev_bar.isAccepted() is True

        assert parent_rec.events == [
            (QEvent.Type.Wheel, (330.0, 20.0), -120),
            (QEvent.Type.Wheel, (5.0, 15.0), 240),
        ]
    finally:
        parent.removeEventFilter(parent_rec)
        vp.shutdown()
        parent.close()
        parent.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 5. Pixel-Exact apply_frame_transform_to_image Across All 16 Combinations
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("rotate_deg", (0, 90, 180, 270))
@pytest.mark.parametrize("mirror_h", (False, True))
@pytest.mark.parametrize("mirror_v", (False, True))
def test_apply_frame_transform_to_image_pixel_exact_all_16_combos(
    rotate_deg: int,
    mirror_h: bool,
    mirror_v: bool,
) -> None:
    src = _make_unique_pixel_image(6, 4)
    out = apply_frame_transform_to_image(src, rotate_deg=rotate_deg, mirror_h=mirror_h, mirror_v=mirror_v)
    assert not out.isNull()

    expected_w = 4 if rotate_deg in (90, 270) else 6
    expected_h = 6 if rotate_deg in (90, 270) else 4
    assert (out.width(), out.height()) == (expected_w, expected_h)

    for y in range(src.height()):
        for x in range(src.width()):
            ox, oy, ow, oh = _expected_transformed_pixel(
                x,
                y,
                src.width(),
                src.height(),
                rotate_deg=rotate_deg,
                mirror_h=mirror_h,
                mirror_v=mirror_v,
            )
            assert (ow, oh) == (expected_w, expected_h)
            assert out.pixelColor(ox, oy).getRgb() == src.pixelColor(x, y).getRgb()


def test_apply_frame_transform_to_image_edge_cases() -> None:
    # Null / None input -> null QImage
    assert apply_frame_transform_to_image(QImage()).isNull()
    assert apply_frame_transform_to_image(None).isNull()  # type: ignore[arg-type]

    src = _make_unique_pixel_image(5, 3)

    # Identity returns a detached copy with identical pixels
    ident = apply_frame_transform_to_image(src, rotate_deg=0, mirror_h=False, mirror_v=False)
    assert ident.size() == src.size()
    ident.setPixelColor(0, 0, QColor(0, 0, 0))
    assert src.pixelColor(0, 0).getRgb()[:3] == (10, 15, 5)

    # Negative / wrapped angles and QtVideo.Rotation enum normalization
    rot_neg90 = apply_frame_transform_to_image(src, rotate_deg=-90, mirror_h=True)
    rot_270 = apply_frame_transform_to_image(src, rotate_deg=270, mirror_h=True)
    rot_enum = apply_frame_transform_to_image(src, rotate_deg=QtVideo.Rotation.Clockwise270, mirror_h=True)  # type: ignore[arg-type]
    rot_450 = apply_frame_transform_to_image(src, rotate_deg=450)
    rot_90 = apply_frame_transform_to_image(src, rotate_deg=90)
    rot_360 = apply_frame_transform_to_image(src, rotate_deg=360)

    assert rot_neg90 == rot_270 == rot_enum
    assert rot_450 == rot_90
    assert rot_360 == src


def test_e09_owned_files_pass_privacy_gate_zero_hits() -> None:
    from tools import privacy_gate

    needles = privacy_gate.words() or [b"localownercheck"]
    for path in (MODULE_PATH, Path(__file__).resolve()):
        raw = path.name.encode("utf-8") + b"\n" + path.read_bytes()
        assert not privacy_gate.hit(raw, needles), f"privacy_gate hit in {path.relative_to(REPO_ROOT).as_posix()}"

