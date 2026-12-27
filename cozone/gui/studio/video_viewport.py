"""Zero-reparenting 5-mode video viewport container and native-frame transform helper.

Provides:
- ``ASPECT_MODES`` and Chinese display labels for the 5 aspect ratio modes
  (``fit``, ``fill``, ``16:9``, ``4:3``, ``21:9``) plus ``next_aspect_mode()``.
- ``compute_viewport_child_rect()`` computing deterministic child geometry for
  each mode without distorting fixed aspect ratios to the full window.
- ``VideoViewportContainer`` (aliased as ``_VideoViewportContainer``): pure-black
  viewport using ``Qt.black`` / ``QPalette`` (zero hardcoded hex literals) that
  permanently hosts a child ``QVideoWidget`` with zero reparenting across aspect
  mode changes, resizes, and fullscreen transitions, while forwarding mouse,
  wheel, and context-menu events cleanly.
- ``apply_frame_transform_to_image()`` applying pixel-exact ``QTransform``
  clockwise rotation (0/90/180/270) and horizontal/vertical mirror for native
  frame screenshots matching Qt 6 ``QVideoFrame`` display order.
"""
from __future__ import annotations

import logging
import math
from typing import Any

from PySide6.QtCore import (
    QCoreApplication,
    QEvent,
    QPoint,
    QPointF,
    QRect,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QContextMenuEvent,
    QImage,
    QMouseEvent,
    QPainter,
    QPalette,
    QTransform,
    QWheelEvent,
)
from PySide6.QtWidgets import QSizePolicy, QWidget

_log = logging.getLogger("cozone.video_viewport")

try:
    from .motion import _qt_valid as _qt_valid
except ImportError:  # pragma: no cover - standalone fallback
    def _qt_valid(obj: object) -> bool:
        if obj is None:
            return False
        try:
            from shiboken6 import isValid

            return bool(isValid(obj))
        except (ImportError, TypeError):
            return True


ASPECT_MODES: tuple[str, ...] = ("fit", "fill", "16:9", "4:3", "21:9")

ASPECT_MODE_LABELS: dict[str, str] = {
    "fit": "适应",
    "fill": "铺满裁切",
    "16:9": "16:9",
    "4:3": "4:3",
    "21:9": "21:9",
}
ASPECT_LABELS: dict[str, str] = ASPECT_MODE_LABELS

ASPECT_MODE_SPECS: tuple[tuple[str, str], ...] = tuple(
    (mode, ASPECT_MODE_LABELS[mode]) for mode in ASPECT_MODES
)

ASPECT_RATIOS: dict[str, float] = {
    "16:9": 16.0 / 9.0,
    "4:3": 4.0 / 3.0,
    "21:9": 21.0 / 9.0,
}

DEFAULT_SOURCE_ASPECT: float = 16.0 / 9.0
_QWIDGETSIZE_MAX: int = 16_777_215

_FORWARDED_MOUSE_TYPES: frozenset[QEvent.Type] = frozenset(
    {
        QEvent.Type.MouseButtonPress,
        QEvent.Type.MouseButtonRelease,
        QEvent.Type.MouseButtonDblClick,
        QEvent.Type.MouseMove,
    }
)


def normalize_aspect_mode(mode: str | None) -> str:
    """Return a canonical mode token from ``ASPECT_MODES``, defaulting to ``'fit'``."""
    clean = str(mode or "").strip().lower()
    if clean in ASPECT_MODE_LABELS:
        return clean
    return ASPECT_MODES[0]


def aspect_mode_label(mode: str | None) -> str:
    """Return the Chinese/short display label for ``mode``."""
    return ASPECT_MODE_LABELS[normalize_aspect_mode(mode)]


def next_aspect_mode(current: str | None) -> str:
    """Advance ``current`` cyclically through ``ASPECT_MODES`` (unknown resets to ``'fit'``)."""
    clean = str(current or "").strip().lower()
    if clean not in ASPECT_MODE_LABELS:
        return ASPECT_MODES[0]
    idx = ASPECT_MODES.index(clean)
    return ASPECT_MODES[(idx + 1) % len(ASPECT_MODES)]


def qt_aspect_ratio_mode(mode: str | None) -> Qt.AspectRatioMode:
    """Return the ``Qt.AspectRatioMode`` applied to the hosted child ``QVideoWidget``."""
    norm = normalize_aspect_mode(mode)
    if norm == "fit":
        return Qt.AspectRatioMode.KeepAspectRatio
    if norm == "fill":
        return Qt.AspectRatioMode.KeepAspectRatioByExpanding
    return Qt.AspectRatioMode.IgnoreAspectRatio


def _sanitize_source_aspect(source_aspect: object) -> float:
    if isinstance(source_aspect, QSize):
        w, h = source_aspect.width(), source_aspect.height()
        if w > 0 and h > 0:
            return float(w) / float(h)
        return DEFAULT_SOURCE_ASPECT
    if isinstance(source_aspect, (tuple, list)) and len(source_aspect) == 2:
        try:
            w_f = float(source_aspect[0])
            h_f = float(source_aspect[1])
        except (TypeError, ValueError):
            return DEFAULT_SOURCE_ASPECT
        if math.isfinite(w_f) and math.isfinite(h_f) and w_f > 0.0 and h_f > 0.0:
            return w_f / h_f
        return DEFAULT_SOURCE_ASPECT
    try:
        val = float(source_aspect)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_SOURCE_ASPECT
    if math.isfinite(val) and val > 0.0:
        return val
    return DEFAULT_SOURCE_ASPECT


def compute_viewport_child_rect(
    container_w: int,
    container_h: int,
    mode: str,
    source_aspect: float = DEFAULT_SOURCE_ASPECT,
) -> QRect:
    """Compute the child ``QVideoWidget`` geometry inside a ``(container_w, container_h)`` viewport.

    - ``"fit"``: exact full container ``(0, 0, w, h)`` (child keeps native aspect ratio).
    - ``"fill"``: centered overscan rectangle matching ``source_aspect`` that fully covers
      ``(0, 0, w, h)`` so the parent viewport clips excess edges cleanly.
    - ``"16:9"``, ``"4:3"``, ``"21:9"``: centered target box strictly fitted inside ``(w, h)``
      with exact target aspect geometry; the child uses ``Qt.IgnoreAspectRatio`` only within
      that fitted box.
    """
    w = max(0, int(container_w))
    h = max(0, int(container_h))
    if w <= 0 or h <= 0:
        return QRect(0, 0, 0, 0)

    norm = normalize_aspect_mode(mode)
    if norm == "fit":
        return QRect(0, 0, w, h)

    container_aspect = float(w) / float(h)

    if norm == "fill":
        src = _sanitize_source_aspect(source_aspect)
        if abs(container_aspect - src) <= 1e-9:
            return QRect(0, 0, w, h)
        if container_aspect > src:
            child_w = w
            child_h = max(h, int(round(float(w) / src)))
            return QRect(0, (h - child_h) // 2, child_w, child_h)
        child_h = h
        child_w = max(w, int(round(float(h) * src)))
        return QRect((w - child_w) // 2, 0, child_w, child_h)

    target = ASPECT_RATIOS[norm]
    if container_aspect > target:
        box_h = h
        box_w = max(1, min(w, int(round(float(h) * target))))
    else:
        box_w = w
        box_h = max(1, min(h, int(round(float(w) / target))))
    x = (w - box_w) // 2
    y = (h - box_h) // 2
    return QRect(x, y, box_w, box_h)


def _normalize_rotation_deg(rotate_deg: object) -> int:
    raw = getattr(rotate_deg, "value", rotate_deg)
    try:
        angle = int(round(float(raw)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return angle % 360


def apply_frame_transform_to_image(
    image: QImage,
    *,
    rotate_deg: int = 0,
    mirror_h: bool = False,
    mirror_v: bool = False,
) -> QImage:
    """Apply clockwise rotation (0/90/180/270) and optional horizontal/vertical mirror via ``QTransform``.

    Follows Qt 6 ``QVideoFrame`` display semantics: clockwise rotation is applied first,
    and mirroring is applied second in the rotated display coordinate space. Uses lossless
    ``FastTransformation`` for right-angle rotations and mirrors.
    """
    if image is None or not isinstance(image, QImage) or image.isNull():
        return QImage()

    deg = _normalize_rotation_deg(rotate_deg)
    flip_h = bool(mirror_h)
    flip_v = bool(mirror_v)
    if deg == 0 and not flip_h and not flip_v:
        return image.copy()

    # Qt row-vector convention pre-multiplies transforms: scale() then rotate() evaluates
    # p' = (p * R) * S, i.e., clockwise rotation first followed by display-space mirror.
    xf = QTransform()
    if flip_h or flip_v:
        xf.scale(-1.0 if flip_h else 1.0, -1.0 if flip_v else 1.0)
    if deg:
        xf.rotate(float(deg))

    xf_mode = (
        Qt.TransformationMode.FastTransformation
        if (deg % 90 == 0)
        else Qt.TransformationMode.SmoothTransformation
    )
    return image.transformed(xf, xf_mode)


def _looks_like_video_widget(obj: object) -> bool:
    if obj is None or isinstance(obj, VideoViewportContainer):
        return False
    return callable(getattr(obj, "setAspectRatioMode", None))


def _create_default_video_widget(parent: QWidget) -> QWidget | None:
    try:
        from PySide6.QtMultimediaWidgets import QVideoWidget

        return QVideoWidget(parent)
    except Exception as exc:
        _log.warning("[E_VIEWPORT_VIDEO_WIDGET] failed to create QVideoWidget: %s", exc)
        return None


class VideoViewportContainer(QWidget):
    """Pure-black clipping viewport permanently hosting a child ``QVideoWidget`` without reparenting."""

    aspect_mode_changed = Signal(str)

    def __init__(
        self,
        parent: QWidget | None = None,
        video_widget: QWidget | None = None,
        *,
        aspect_mode: str = "fit",
        source_aspect: float = DEFAULT_SOURCE_ASPECT,
        auto_create_video_widget: bool = True,
    ) -> None:
        # Support both QWidget-style (parent, video_widget) and wrapper-style (video_widget, parent).
        resolved_parent: QWidget | None = parent
        resolved_child: QWidget | None = video_widget
        if resolved_child is None and _looks_like_video_widget(resolved_parent):
            resolved_child = resolved_parent
            resolved_parent = None
        elif (
            resolved_child is not None
            and resolved_parent is not None
            and _looks_like_video_widget(resolved_parent)
            and not _looks_like_video_widget(resolved_child)
        ):
            resolved_parent, resolved_child = resolved_child, resolved_parent

        super().__init__(resolved_parent)
        self.setObjectName("studioVideoViewport")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

        self._applying_black_palette: bool = False
        self._apply_black_palette()

        self._aspect_mode: str = normalize_aspect_mode(aspect_mode)
        self._source_aspect: float = _sanitize_source_aspect(source_aspect)
        self._forwarding_child_event: bool = False
        self._forwarding_wheel_up: bool = False
        self._shut: bool = False
        self._child_rect: QRect = QRect(0, 0, 0, 0)
        self._video_widget: QWidget | None = None

        child = resolved_child
        if child is None and auto_create_video_widget:
            child = _create_default_video_widget(self)
        if child is not None:
            self._bind_permanent_child(child)

        self.update_video_geometry()

    def _apply_black_palette(self) -> None:
        if self._applying_black_palette:
            return
        self._applying_black_palette = True
        try:
            black = QColor(Qt.GlobalColor.black)
            pal = self.palette()
            pal.setColor(QPalette.ColorRole.Window, black)
            pal.setColor(QPalette.ColorRole.Base, black)
            self.setPalette(pal)
            self.setAutoFillBackground(True)
        finally:
            self._applying_black_palette = False

    def _bind_permanent_child(self, child: QWidget) -> None:
        """Bind the child video widget ONCE at construction so it is never reparented later."""
        if child.parent() is not self:
            child.setParent(self)
            child.show()
        child.setMinimumSize(0, 0)
        child.setMaximumSize(_QWIDGETSIZE_MAX, _QWIDGETSIZE_MAX)
        child.setMouseTracking(True)
        child.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        child.installEventFilter(self)
        self._video_widget = child

    def set_video_widget(self, child: QWidget) -> None:
        """Attach a child video widget permanently without reparenting when already owned."""
        self._bind_permanent_child(child)
        self.update_video_geometry()

    @property
    def video_widget(self) -> QWidget | None:
        return self._video_widget if _qt_valid(self._video_widget) else None

    @property
    def aspect_mode(self) -> str:
        return self._aspect_mode

    @property
    def aspect_label(self) -> str:
        return aspect_mode_label(self._aspect_mode)

    @property
    def source_aspect(self) -> float:
        return self._source_aspect

    def child_rect(self) -> QRect:
        return QRect(self._child_rect)

    def videoSink(self) -> Any:  # noqa: N802 - QtMultimedia API mirror
        child = self.video_widget
        if child is None:
            return None
        sink_fn = getattr(child, "videoSink", None)
        return sink_fn() if callable(sink_fn) else None

    def set_aspect_mode(self, mode: str) -> str:
        norm = normalize_aspect_mode(mode)
        changed = norm != self._aspect_mode
        self._aspect_mode = norm
        self.update_video_geometry()
        if changed and not self._shut and _qt_valid(self):
            self.aspect_mode_changed.emit(norm)
        return norm

    def cycle_aspect_mode(self) -> str:
        return self.set_aspect_mode(next_aspect_mode(self._aspect_mode))

    def set_source_aspect(self, aspect: float | tuple[int, int] | QSize) -> float:
        sanitized = _sanitize_source_aspect(aspect)
        if abs(sanitized - self._source_aspect) > 1e-6:
            self._source_aspect = sanitized
            self.update_video_geometry()
        return self._source_aspect

    def set_source_size(self, width: int, height: int) -> float:
        if int(width or 0) > 0 and int(height or 0) > 0:
            return self.set_source_aspect(float(width) / float(height))
        return self._source_aspect

    def update_video_geometry(self) -> QRect:
        """Recompute and apply child geometry and Qt aspect mode without touching parenting."""
        rect = compute_viewport_child_rect(
            self.width(),
            self.height(),
            self._aspect_mode,
            self._source_aspect,
        )
        self._child_rect = QRect(rect)
        child = self.video_widget
        if child is not None:
            set_ar = getattr(child, "setAspectRatioMode", None)
            if callable(set_ar):
                try:
                    set_ar(qt_aspect_ratio_mode(self._aspect_mode))
                except Exception as exc:
                    _log.debug("[E_VIEWPORT_ASPECT] setAspectRatioMode failed: %s", exc)
            if child.geometry() != rect:
                child.setGeometry(rect)
        return QRect(rect)

    def unsetCursor(self) -> None:  # noqa: N802 - QWidget override
        super().unsetCursor()
        child = self.video_widget
        if child is not None:
            child.unsetCursor()

    def paintEvent(self, event) -> None:  # noqa: N802 - QWidget override
        painter = QPainter(self)
        painter.fillRect(event.rect(), Qt.GlobalColor.black)
        painter.end()

    def resizeEvent(self, event) -> None:  # noqa: N802 - QWidget override
        super().resizeEvent(event)
        self.update_video_geometry()

    def showEvent(self, event) -> None:  # noqa: N802 - QWidget override
        super().showEvent(event)
        self._apply_black_palette()
        self.update_video_geometry()

    def event(self, event) -> bool:  # noqa: N802 - QWidget override
        handled = super().event(event)
        if event.type() == QEvent.Type.Polish:
            self._apply_black_palette()
        return handled

    def changeEvent(self, event) -> None:  # noqa: N802 - QWidget override
        super().changeEvent(event)
        if event.type() in (
            QEvent.Type.StyleChange,
            QEvent.Type.PaletteChange,
            QEvent.Type.ParentChange,
        ):
            self._apply_black_palette()

    def _clone_child_mouse_event(self, child: QWidget, event: QMouseEvent) -> QMouseEvent:
        pos = event.position()
        local_pos = QPointF(pos.x() + float(child.x()), pos.y() + float(child.y()))
        return QMouseEvent(
            event.type(),
            local_pos,
            event.scenePosition(),
            event.globalPosition(),
            event.button(),
            event.buttons(),
            event.modifiers(),
        )

    def _clone_child_wheel_event(self, child: QWidget, event: QWheelEvent) -> QWheelEvent:
        pos = event.position()
        local_pos = QPointF(pos.x() + float(child.x()), pos.y() + float(child.y()))
        return QWheelEvent(
            local_pos,
            event.globalPosition(),
            event.pixelDelta(),
            event.angleDelta(),
            event.buttons(),
            event.modifiers(),
            event.phase(),
            event.inverted(),
            event.source(),
        )

    def _clone_child_context_menu_event(
        self, child: QWidget, event: QContextMenuEvent
    ) -> QContextMenuEvent:
        local_pos = child.mapToParent(event.pos())
        return QContextMenuEvent(
            event.reason(),
            QPoint(local_pos),
            event.globalPos(),
            event.modifiers(),
        )

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - QObject override
        if self._shut or self._forwarding_child_event:
            return False
        child = self.video_widget
        if child is None or obj is not child:
            return False

        etype = event.type()
        forwarded: QEvent | None = None
        if etype in _FORWARDED_MOUSE_TYPES and isinstance(event, QMouseEvent):
            forwarded = self._clone_child_mouse_event(child, event)
        elif etype == QEvent.Type.Wheel and isinstance(event, QWheelEvent):
            forwarded = self._clone_child_wheel_event(child, event)
        elif etype == QEvent.Type.ContextMenu and isinstance(event, QContextMenuEvent):
            forwarded = self._clone_child_context_menu_event(child, event)

        if forwarded is None:
            return False

        self._forwarding_child_event = True
        try:
            QCoreApplication.sendEvent(self, forwarded)
        finally:
            self._forwarding_child_event = False
        if etype == QEvent.Type.Wheel:
            event.setAccepted(forwarded.isAccepted())
        else:
            # QApplication.notify climbs parents whenever a QMouseEvent/QContextMenuEvent
            # remains unaccepted, even after eventFilter returns True; mark the child event
            # accepted so the already-forwarded event is never delivered to self a second time.
            event.accept()
        return True

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 - QWidget override
        event.ignore()
        if self._shut or self._forwarding_wheel_up:
            return
        parent = self.parentWidget()
        if parent is None or not _qt_valid(parent):
            return
        pos = event.position()
        parent_pos = QPointF(pos.x() + float(self.x()), pos.y() + float(self.y()))
        forwarded = QWheelEvent(
            parent_pos,
            event.globalPosition(),
            event.pixelDelta(),
            event.angleDelta(),
            event.buttons(),
            event.modifiers(),
            event.phase(),
            event.inverted(),
            event.source(),
        )
        self._forwarding_wheel_up = True
        try:
            QCoreApplication.sendEvent(parent, forwarded)
        finally:
            self._forwarding_wheel_up = False
        event.setAccepted(forwarded.isAccepted())

    def shutdown(self) -> None:
        """Idempotently detach child event filtering without reparenting the video widget."""
        if self._shut:
            return
        self._shut = True
        child = self.video_widget
        if child is not None:
            try:
                child.removeEventFilter(self)
            except RuntimeError as exc:
                _log.debug("[E_VIEWPORT_SHUTDOWN] removeEventFilter skipped: %s", exc)


_VideoViewportContainer = VideoViewportContainer

__all__ = [
    "ASPECT_LABELS",
    "ASPECT_MODES",
    "ASPECT_MODE_LABELS",
    "ASPECT_MODE_SPECS",
    "ASPECT_RATIOS",
    "DEFAULT_SOURCE_ASPECT",
    "VideoViewportContainer",
    "_VideoViewportContainer",
    "apply_frame_transform_to_image",
    "aspect_mode_label",
    "compute_viewport_child_rect",
    "next_aspect_mode",
    "normalize_aspect_mode",
    "qt_aspect_ratio_mode",
]
