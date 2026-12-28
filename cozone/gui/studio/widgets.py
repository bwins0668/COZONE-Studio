"""Reusable COZONE Studio 2.0 UI primitives (cards, badges, drawers with motion, keyboard palette, toast stack)."""
from __future__ import annotations

import math
import weakref
from typing import Callable

try:
    import shiboken6
except ImportError:  # pragma: no cover
    shiboken6 = None  # type: ignore[assignment]

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QFontMetricsF, QIcon, QLinearGradient, QPainter, QPainterPath, QPalette, QPen, QPixmap, QRadialGradient
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QScrollArea,
    QSlider,
    QStyle,
    QStyleOptionSlider,
    QVBoxLayout,
    QWidget,
)

from .motion import (
    MOTION_MICRO,
    MOTION_STANDARD,
    animate_property,
    animate_spring,
    animate_variant,
    attach_console_hover,
    bind_frame_clock,
    motion_enabled,
    spring_curve,
)
from .qt_utils import is_qt_valid as _is_qt_valid, safe_disconnect as _safe_disconnect
from .theme import mono_font, platform_accent, studio_theme


class _DeferredThemeShowFilter(QObject):
    """Tiny per-widget show-event hook installed lazily only when a theme refresh is deferred."""

    def __init__(self, parent: QWidget, flush_cb: Callable[[], None]) -> None:
        super().__init__(parent)
        self._flush_cb = flush_cb

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        _ = obj
        if event is not None and event.type() == QEvent.Type.Show:
            self._flush_cb()
        return False


def attach_elevation(widget: QWidget, *, blur: int = 26, y_offset: int = 6, alpha: int = 95) -> None:
    """Apply crisp painted rim/shadow metadata without expensive QGraphicsDropShadowEffect offscreen blur."""
    if widget.graphicsEffect() is not None:
        widget.setGraphicsEffect(None)
    widget.setProperty("_og_elevation", (int(blur), int(y_offset), int(alpha)))
    return None


def _bind_theme_changed(widget: QWidget, method_name: str) -> None:
    """Safely bind ``studio_theme.theme_changed`` to ``widget.<method_name>`` with weakref, destroyed unbind & hidden-child deferral."""
    ref = weakref.ref(widget)
    bound = [True]
    pending = [False]
    show_filter: list[_DeferredThemeShowFilter | None] = [None]

    def _unbind(*_args) -> None:
        if not bound[0]:
            return
        bound[0] = False
        pending[0] = False
        _safe_disconnect(studio_theme.theme_changed, _on_theme)
        flt = show_filter[0]
        show_filter[0] = None
        w = ref()
        if flt is not None and _is_qt_valid(w) and _is_qt_valid(flt):
            try:
                w.removeEventFilter(flt)
            except RuntimeError:
                pass

    def _invoke(w: QWidget) -> None:
        try:
            fn = getattr(w, method_name, None)
            if callable(fn):
                fn()
        except RuntimeError:
            _unbind()

    def _flush_deferred() -> None:
        if not pending[0]:
            return
        pending[0] = False
        w = ref()
        if not _is_qt_valid(w):
            _unbind()
            return
        assert w is not None
        _invoke(w)

    def _on_theme(_name: str = "") -> None:
        w = ref()
        if not _is_qt_valid(w):
            _unbind()
            return
        assert w is not None
        defer = False
        try:
            if isinstance(w, QWidget) and not w.isVisible():
                win = w.window()
                if win is not None and win is not w and _is_qt_valid(win) and win.isVisible():
                    defer = True
        except RuntimeError:
            _unbind()
            return
        if defer:
            pending[0] = True
            if show_filter[0] is None:
                try:
                    flt = _DeferredThemeShowFilter(w, _flush_deferred)
                    w.installEventFilter(flt)
                    show_filter[0] = flt
                except RuntimeError:
                    pending[0] = False
                    _unbind()
            return
        pending[0] = False
        _invoke(w)

    studio_theme.theme_changed.connect(_on_theme)
    try:
        widget._unbind_theme = _unbind
    except (AttributeError, TypeError):
        pass
    try:
        widget.destroyed.connect(_unbind)
    except (AttributeError, RuntimeError, TypeError):
        pass


def paint_checkbox_indicator(
    painter: QPainter,
    rect: QRectF,
    *,
    checked: bool,
    hovered: bool = False,
    dark_backdrop: bool = False,
) -> None:
    """Render a crisp Studio checkbox square used across delegate cards and grids."""
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    if checked:
        painter.setBrush(QColor(studio_theme.token("accent")))
        painter.setPen(QPen(QColor(studio_theme.token("accent")), 1.2))
        painter.drawRoundedRect(rect, 5.0, 5.0)
        pen = QPen(QColor(studio_theme.token("accent_fg")), 1.9, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        painter.setPen(pen)
        cx, cy = rect.center().x(), rect.center().y()
        w, h = rect.width(), rect.height()
        painter.drawLine(QPoint(int(cx - w * 0.24), int(cy + h * 0.02)), QPoint(int(cx - w * 0.05), int(cy + h * 0.22)))
        painter.drawLine(QPoint(int(cx - w * 0.05), int(cy + h * 0.22)), QPoint(int(cx + w * 0.26), int(cy - h * 0.20)))
    else:
        bg = QColor(0, 0, 0, 145) if dark_backdrop else QColor(studio_theme.token("input"))
        edge = studio_theme.token("accent" if hovered else "border_strong")
        painter.setBrush(bg)
        painter.setPen(QPen(QColor(edge), 1.4))
        painter.drawRoundedRect(rect, 5.0, 5.0)
    painter.restore()


def paint_close_icon_button(painter: QPainter, rect: QRectF, *, hovered: bool = False) -> None:
    """Render a compact subtle delete/remove '×' button on list row cards."""
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    bg_tok = "err_bg" if hovered else "card2"
    fg_tok = "err" if hovered else "muted"
    border_tok = "err" if hovered else "border"
    painter.setBrush(QColor(studio_theme.token(bg_tok)))
    painter.setPen(QPen(QColor(studio_theme.token(border_tok)), 1.0))
    painter.drawRoundedRect(rect, 7.0, 7.0)
    cx, cy = rect.center().x(), rect.center().y()
    d = max(3.5, min(rect.width(), rect.height()) * 0.19)
    painter.setPen(QPen(QColor(studio_theme.token(fg_tok)), 1.6, Qt.SolidLine, Qt.RoundCap))
    painter.drawLine(int(round(cx - d)), int(round(cy - d)), int(round(cx + d)), int(round(cy + d)))
    painter.drawLine(int(round(cx + d)), int(round(cy - d)), int(round(cx - d)), int(round(cy + d)))
    painter.restore()


class StudioCard(QFrame):
    """Calm tonal surface card with clean rounded geometry and opt-in interactive hover lighting."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        padding: tuple[int, int, int, int] = (16, 14, 16, 14),
        spacing: int = 10,
        interactive: bool = False,
    ):
        super().__init__(parent)
        self.setObjectName("studioCard")
        self.setProperty("card", True)
        self._interactive = bool(interactive)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(*padding)
        lay.setSpacing(spacing)
        self._layout = lay
        self._console_hover = attach_console_hover(self, radius=12.0) if self._interactive else None

    def body_layout(self) -> QVBoxLayout:
        return self._layout

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        w, h = float(self.width()), float(self.height())
        if w < 40.0 or h < 24.0:
            return
        is_hero = self.objectName() == "studioHeroCard"
        ch = getattr(self, "_console_hover", None)
        has_hover_fx = ch is not None and (ch.hover_t > 0.005 or ch.pressed or ch.focused)
        want_specular = self._interactive and studio_theme.is_dark
        if not want_specular and not is_hero and not has_hover_fx:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        if is_hero:
            clip = QPainterPath()
            clip.addRoundedRect(QRectF(1.0, 1.0, w - 2.0, h - 2.0), 11.0, 11.0)
            p.setClipPath(clip)
            acc = QColor(studio_theme.token("accent"))
            rg = QRadialGradient(QPointF(w * 0.5, -18.0), max(220.0, w * 0.48))
            c0 = QColor(acc)
            c0.setAlpha(22 if studio_theme.is_dark else 12)
            c1 = QColor(acc)
            c1.setAlpha(0)
            rg.setColorAt(0.0, c0)
            rg.setColorAt(1.0, c1)
            p.setPen(Qt.NoPen)
            p.setBrush(rg)
            p.drawRect(QRectF(0.0, 0.0, w, min(140.0, h)))
            p.setClipping(False)
        if want_specular:
            hi_g = QLinearGradient(16.0, 0.0, w - 16.0, 0.0)
            edge_a = 28 if is_hero else 18
            hi_g.setColorAt(0.0, QColor(255, 255, 255, 0))
            hi_g.setColorAt(0.5, QColor(255, 255, 255, edge_a))
            hi_g.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.setPen(QPen(hi_g, 1.0))
            p.drawLine(QPointF(14.0, 1.0), QPointF(w - 14.0, 1.0))
        if has_hover_fx:
            card_r = float(studio_theme.metric("card_r"))
            ch.paint(p, QRectF(0.0, 0.0, w, h), radius=card_r)
        p.end()


class PillSegment(QFrame):
    """Modern segmented control pill bar with smooth gliding active capsule."""

    changed = Signal(str)

    def __init__(self, items: list[tuple[str, str]], parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("studioSegmentBox")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(3, 3, 3, 3)
        lay.setSpacing(2)
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: dict[str, QPushButton] = {}
        self._current = ""
        self._pill_rect = QRectF()
        self._icon_map: dict[str, str] = {}
        self._icon_size: int = 14
        self._icon_theme_bound: bool = False
        for idx, (key, label) in enumerate(items):
            btn = QPushButton(label, self)
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setMinimumHeight(28)
            btn.setIconSize(QSize(14, 14))
            btn.setObjectName(f"seg_{key}")
            self._group.addButton(btn)
            btn.clicked.connect(lambda _c=False, k=key: self.set_current(k, emit=True))
            lay.addWidget(btn)
            self._buttons[key] = btn
            if idx == 0:
                self._current = key
                btn.setChecked(True)
        self._console_hover = attach_console_hover(self, radius=8.0)

    @property
    def current(self) -> str:
        return self._current

    def _bind_icon_theme(self) -> None:
        if self._icon_theme_bound:
            return
        self._icon_theme_bound = True
        ref = weakref.ref(self)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            try:
                studio_theme.theme_changed.disconnect(_on_theme)
            except (RuntimeError, TypeError):
                pass

        def _on_theme(_name: str = "") -> None:
            w = ref()
            if w is None:
                _unbind()
                return
            try:
                _ = w.objectName()
                w._refresh_icons()
            except RuntimeError:
                _unbind()

        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _refresh_icons(self) -> None:
        if not self._icon_map:
            return
        for key, icon_name in self._icon_map.items():
            btn = self._buttons.get(key)
            if btn is None:
                continue
            checked = key == self._current or btn.isChecked()
            btn.setIcon(studio_theme.icon(icon_name, "text" if checked else "muted", self._icon_size))

    def _schedule_sync_pill(self) -> None:
        ref = weakref.ref(self)

        def _sync_later() -> None:
            w = ref()
            if w is None or (shiboken6 is not None and not shiboken6.isValid(w)):
                return
            try:
                w._sync_pill(animate=False)
            except RuntimeError:
                pass

        QTimer.singleShot(0, self, _sync_later)

    def set_icons(self, icon_map: dict[str, str], size: int = 14) -> None:
        """Bind monochrome Studio SVG icons onto matching segment buttons with active/muted contrast."""
        icon_sz = max(10, int(size or 14))
        self._icon_size = icon_sz
        self._icon_map = {str(k): str(v).strip() for k, v in (icon_map or {}).items() if str(v or "").strip()}
        qsz = QSize(icon_sz, icon_sz)
        for key, btn in self._buttons.items():
            btn.setIconSize(qsz)
            if key not in self._icon_map:
                btn.setIcon(QIcon())
        if self._icon_map:
            self._bind_icon_theme()
            self._refresh_icons()
        self._schedule_sync_pill()

    def _stop_pill_spring(self, *, snap: bool = False) -> None:
        store = getattr(self, "_og_spring_anims", None)
        if isinstance(store, dict):
            drv = store.pop("pill_slide", None)
            if drv is not None:
                drv.stop(invoke_finished=snap)

    def _sync_pill(self, *, animate: bool = False) -> None:
        btn = self._buttons.get(self._current)
        if btn is None:
            return
        target = QRectF(btn.geometry())
        if target.width() <= 2 or target.height() <= 2:
            return
        if not animate or self._pill_rect.isEmpty() or not motion_enabled(self):
            self._stop_pill_spring(snap=False)
            self._pill_rect = target
            self.update()
            return
        start = QRectF(self._pill_rect)

        def _on_val(v) -> None:
            self._pill_rect = QRectF(v)
            self.update()

        animate_spring(self, "pill_slide", start, target, _on_val, stiffness=420.0, damping=36.0)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_pill(animate=False)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._stop_pill_spring(snap=True)
        ch = getattr(self, "_console_hover", None)
        if ch is not None:
            ch.deactivate()
        super().hideEvent(event)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_pill(animate=False)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if self._pill_rect.isEmpty():
            btn = self._buttons.get(self._current)
            if btn is not None and btn.width() > 2:
                self._pill_rect = QRectF(btn.geometry())
        if self._pill_rect.isEmpty():
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        fill = QColor(studio_theme.token("card2" if studio_theme.is_dark else "card"))
        p.setBrush(fill)
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(self._pill_rect, 6.0, 6.0)
        ch = getattr(self, "_console_hover", None)
        if ch is not None and (ch.hover_t > 0.005 or ch.pressed or ch.focused):
            ch.paint(p, QRectF(self.rect()), radius=8.0)
        p.end()

    def set_current(self, key: str, *, emit: bool = False) -> None:
        if key not in self._buttons:
            return
        changed = key != self._current
        self._current = key
        self._buttons[key].setChecked(True)
        if self._icon_map:
            self._refresh_icons()
        self._sync_pill(animate=changed)
        if emit and changed:
            self.changed.emit(key)

    def set_label(self, key: str, text: str) -> None:
        btn = self._buttons.get(key)
        if btn is not None:
            btn.setText(text)
            self._schedule_sync_pill()


_NAV_TIERS: tuple[str, ...] = ("primary", "secondary", "utility")


class AnimatedNavRail(QFrame):
    """Left navigation rail with a single continuous gliding active accent bar."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("studioNavRail")
        self._active_btn: QWidget | None = None
        self._bar_y: float = -1.0
        _bind_theme_changed(self, "update")

    def _stop_bar_spring(self, *, snap: bool = False) -> None:
        store = getattr(self, "_og_spring_anims", None)
        if isinstance(store, dict):
            drv = store.pop("rail_bar", None)
            if drv is not None:
                drv.stop(invoke_finished=snap)

    def _bar_metrics_for(self, btn: QWidget | None) -> tuple[float, float]:
        tier = str(getattr(btn, "nav_tier", "") or "").lower()
        if tier == "primary":
            return (3.0, 18.0)
        if tier == "secondary":
            return (2.5, 14.0)
        if tier == "utility":
            return (2.2, 12.0)
        return (2.5, 16.0)

    def _button_bar_y(self, btn: QWidget) -> float:
        _bar_w, bar_h = self._bar_metrics_for(btn)
        return float(btn.mapTo(self, btn.rect().center()).y()) - (bar_h / 2.0)

    def _button_visible_in_rail(self, btn: QWidget) -> bool:
        if not btn.isVisible():
            return False
        anc = btn.parentWidget()
        while anc is not None and anc is not self:
            if isinstance(anc, QScrollArea):
                vp = anc.viewport()
                c_vp = btn.mapTo(vp, btn.rect().center())
                return vp.rect().contains(c_vp)
            anc = anc.parentWidget()
        return True

    def set_active_button(self, btn: QWidget | None, *, animate: bool = True) -> None:
        self._active_btn = btn
        if btn is None or not btn.isVisible():
            self._stop_bar_spring(snap=False)
            self.update()
            return
        target_y = self._button_bar_y(btn)
        if self._bar_y < 0 or not animate or not motion_enabled(self):
            self._stop_bar_spring(snap=False)
            self._bar_y = target_y
            self.update()
            return

        def _tick(val) -> None:
            self._bar_y = float(val)
            self.update()

        animate_spring(self, "rail_bar", self._bar_y, target_y, _tick, stiffness=420.0, damping=36.0)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._stop_bar_spring(snap=True)
        super().hideEvent(event)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._active_btn is not None and self._active_btn.isVisible():
            self._stop_bar_spring(snap=False)
            self._bar_y = self._button_bar_y(self._active_btn)
            self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if self._active_btn is None or not self._button_visible_in_rail(self._active_btn):
            return
        bar_w, bar_h = self._bar_metrics_for(self._active_btn)
        y = self._bar_y if self._bar_y >= 0 else self._button_bar_y(self._active_btn)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        acc = QColor(studio_theme.token("accent"))
        p.setPen(Qt.NoPen)
        p.setBrush(acc)
        p.drawRoundedRect(QRectF(2.0, y, bar_w, bar_h), bar_w / 2.0, bar_w / 2.0)
        p.end()


class NavRailButton(QPushButton):
    """Two-tier navigation rail button supporting 68px slim dock and 208px expanded rail modes."""

    def __init__(self, text: str = "", parent: QWidget | None = None):
        self._full_label: str = str(text or "").strip()
        self._short_label: str = ""
        super().__init__(text, parent)
        self._badge_count: int = 0
        self._badge_role: str = "accent"
        self._collapsed: bool = False
        self._hover_t: float = 0.0
        self._nav_tier: str = "secondary"
        self._live_playing: bool = False
        self.setProperty("nav", True)
        self.setProperty("nav_tier", self._nav_tier)
        self.setProperty("live_playing", False)
        self._sync_accessible_name()
        self._console_hover = attach_console_hover(
            self,
            radius=8.0,
            on_update=lambda t: setattr(self, "_hover_t", float(t)),
        )
        _bind_theme_changed(self, "update")

    @property
    def badge_count(self) -> int:
        return self._badge_count

    @property
    def nav_tier(self) -> str:
        return self._nav_tier

    def set_nav_tier(self, tier: str) -> None:
        norm = str(tier or "").strip().lower()
        if norm not in _NAV_TIERS:
            raise ValueError(f"Unsupported nav_tier {tier!r}; expected one of {_NAV_TIERS}")
        if norm != self._nav_tier:
            self._nav_tier = norm
            self.setProperty("nav_tier", norm)
            self.updateGeometry()
            self.update()

    @property
    def live_playing(self) -> bool:
        return self._live_playing

    def set_live_playing(self, active: bool) -> None:
        want = bool(active)
        if want != self._live_playing:
            self._live_playing = want
            self.setProperty("live_playing", want)
            self.update()

    def expanded_left_indent(self) -> int:
        """Extra left content indent (px) applied in expanded 208px rail mode."""
        return 8 if self._nav_tier == "secondary" else 0

    def dock_icon_size(self, avail_h: float | None = None, text_h: float | None = None) -> int:
        """Logical icon dimension (px) in slim 68px dock mode."""
        if self._nav_tier == "primary":
            if avail_h is not None and text_h is not None:
                if avail_h >= (19.0 + 1.0 + text_h + 2.0):
                    return 19
                max_fit = int(math.floor(avail_h - text_h - 3.0))
                return max(16, min(19, max_fit))
            return 19
        return 16

    def live_indicator_rect(self) -> QRectF:
        """Return exact 6x6 logical rect for the active playback status dot."""
        if self._collapsed or self.width() <= 80:
            dy = 17.0 if self._badge_count > 0 else 6.0
            return QRectF(max(2.0, float(self.width()) - 12.0), dy, 6.0, 6.0)
        cy = (float(self.height()) - 6.0) / 2.0
        if self._badge_count > 0:
            txt = "99+" if self._badge_count > 99 else str(self._badge_count)
            fm = QFontMetrics(mono_font(8.0, bold=True))
            bw = max(20.0, float(fm.horizontalAdvance(txt) + 12))
            return QRectF(max(4.0, float(self.width()) - bw - 18.0), cy, 6.0, 6.0)
        return QRectF(max(4.0, float(self.width()) - 16.0), cy, 6.0, 6.0)

    def _sync_accessible_name(self) -> None:
        full = getattr(self, "_full_label", "") or self.text().strip()
        tip = self.toolTip().strip()
        short = getattr(self, "_short_label", "")
        name = full or tip or short
        if name:
            self.setAccessibleName(name)

    def setText(self, text: str) -> None:  # noqa: N802
        stripped = str(text or "").strip()
        if stripped:
            self._full_label = stripped
        super().setText(text)
        self._sync_accessible_name()

    def setToolTip(self, tip: str) -> None:  # noqa: N802
        super().setToolTip(tip)
        self._sync_accessible_name()

    def set_short_label(self, short_label: str) -> None:
        self._short_label = str(short_label or "")
        self._sync_accessible_name()
        self.update()

    def minimum_rail_height(self, *, collapsed: bool) -> int:
        if collapsed and self._short_label:
            f = QFont(self.font())
            f.setPointSizeF(8.0)
            f.setWeight(QFont.Bold if self._nav_tier == "primary" else QFont.DemiBold)
            text_h = int(math.ceil(QFontMetricsF(f).height()))
            base_icon = 19 if self._nav_tier == "primary" else 16
            return max(34, base_icon + 1 + text_h + 4)
        fm = self.fontMetrics()
        icon_h = max(16, int(self.iconSize().height() or 18))
        return max(28, max(int(fm.height()), icon_h) + 8)

    def focusInEvent(self, event) -> None:  # noqa: N802
        super().focusInEvent(event)
        anc = self.parentWidget()
        while anc is not None:
            if isinstance(anc, QScrollArea):
                anc.ensureWidgetVisible(self, 0, 4)
                break
            anc = anc.parentWidget()

    def set_badge(self, count: int, role: str = "accent") -> None:
        c = max(0, int(count or 0))
        if c != self._badge_count or role != self._badge_role:
            self._badge_count = c
            self._badge_role = role
            self.update()

    def set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = bool(collapsed)
        self.update()

    def enterEvent(self, event) -> None:  # noqa: N802
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        super().leaveEvent(event)

    def _label_text_color(self) -> QColor:
        if self.isChecked() or self._hover_t > 0.4:
            return studio_theme.color("text")
        if self._nav_tier == "primary":
            c = studio_theme.color("text")
            c.setAlpha(232)
            return c
        if self._nav_tier == "utility":
            return studio_theme.color("subtle")
        return studio_theme.color("muted")

    def _scaled_icon_pixmap(self, icon_px: int) -> QPixmap:
        ic = self.icon()
        if ic.isNull():
            return QPixmap()
        pm = ic.pixmap(icon_px, icon_px)
        if pm.isNull():
            return pm
        dpr = max(1.0, float(pm.devicePixelRatio() or 1.0))
        indep_w = float(pm.width()) / dpr
        if int(round(indep_w)) != icon_px:
            icon_name = str(self.property("_icon_name") or "").strip()
            if icon_name:
                if self.isChecked():
                    role = "accent" if self._nav_tier == "primary" else "text"
                elif self._hover_t > 0.4:
                    role = "text"
                elif self._nav_tier == "utility":
                    role = "subtle"
                else:
                    role = "muted"
                pm = studio_theme.pixmap(icon_name, role=role, size=icon_px)
            else:
                target_px = max(1, int(round(float(icon_px) * dpr)))
                pm = pm.scaled(target_px, target_px, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
                pm.setDevicePixelRatio(dpr)
        return pm

    def paintEvent(self, event) -> None:  # noqa: N802
        tier = self._nav_tier
        checked = self.isChecked()
        is_dark = bool(studio_theme.is_dark)
        r = QRectF(self.rect())

        p_bg = QPainter(self)
        p_bg.setRenderHint(QPainter.Antialiasing, True)
        p_bg.setPen(Qt.NoPen)
        if checked:
            if tier == "primary":
                cap_r = r.adjusted(0.5, 0.5, -0.5, -0.5)
                fill = QColor(studio_theme.token("card2"))
                fill.setAlpha(248 if is_dark else 252)
                rim = QColor(studio_theme.token("border_strong"))
                rim.setAlpha(205 if is_dark else 175)
                p_bg.setBrush(fill)
                p_bg.setPen(QPen(rim, 1.0))
                p_bg.drawRoundedRect(cap_r, 9.0, 9.0)
                tint = QColor(studio_theme.token("accent"))
                tint.setAlpha(14 if is_dark else 8)
                p_bg.setPen(Qt.NoPen)
                p_bg.setBrush(tint)
                p_bg.drawRoundedRect(cap_r.adjusted(0.5, 0.5, -0.5, -0.5), 8.5, 8.5)
                if is_dark and cap_r.width() > 18.0:
                    p_bg.setPen(QPen(QColor(255, 255, 255, 26), 1.0))
                    p_bg.drawLine(QPointF(cap_r.left() + 8.0, cap_r.top() + 0.8), QPointF(cap_r.right() - 8.0, cap_r.top() + 0.8))
            elif tier == "secondary":
                pill_r = r.adjusted(4.0, 1.0, -1.0, -1.0) if not self._collapsed else r.adjusted(2.0, 1.0, -2.0, -1.0)
                sel = QColor(studio_theme.token("sel"))
                sel.setAlpha(224 if is_dark else 238)
                p_bg.setBrush(sel)
                p_bg.drawRoundedRect(pill_r, 8.0, 8.0)
            else:
                util_r = r.adjusted(2.0, 1.0, -2.0, -1.0)
                sel = QColor(studio_theme.token("sel"))
                sel.setAlpha(185 if is_dark else 210)
                p_bg.setBrush(sel)
                p_bg.drawRoundedRect(util_r, 8.0, 8.0)
        elif self._hover_t > 0.01:
            hov = QColor(studio_theme.token("hover"))
            hov.setAlpha(int(round((220 if tier == "primary" else 185) * self._hover_t)))
            hov_r = r.adjusted(4.0, 1.0, -1.0, -1.0) if (tier == "secondary" and not self._collapsed) else r.adjusted(0.5, 0.5, -0.5, -0.5)
            p_bg.setBrush(hov)
            p_bg.drawRoundedRect(hov_r, 9.0 if tier == "primary" else 8.0, 9.0 if tier == "primary" else 8.0)
        ch = getattr(self, "_console_hover", None)
        if ch is not None and (ch.hover_t > 0.005 or ch.pressed or ch.focused):
            ch.paint(p_bg, QRectF(self.rect()), radius=9.0 if tier == "primary" else 8.0)
        p_bg.end()

        # In slim 68px dock mode: derive vertical icon/caption layout from actual font metrics and tier.
        if self._collapsed and self._short_label:
            p_dock = QPainter(self)
            p_dock.setRenderHint(QPainter.Antialiasing, True)
            f = QFont(self.font())
            f.setPointSizeF(8.0)
            if tier == "primary":
                f.setWeight(QFont.Bold if checked else (QFont.DemiBold if self._hover_t > 0.4 else QFont.Medium))
            else:
                f.setWeight(QFont.DemiBold if checked else QFont.Normal)
            p_dock.setFont(f)
            fm = QFontMetricsF(f)
            text_h = float(math.ceil(fm.height()))
            avail_h = float(self.height())
            icon_px = self.dock_icon_size(avail_h, text_h)
            has_icon = not self.icon().isNull()
            gap = 2.0 if avail_h >= (icon_px + text_h + 6.0) else 1.0
            show_text = avail_h >= ((icon_px + gap + text_h + 2.0) if has_icon else (text_h + 2.0))
            if has_icon and show_text:
                total_h = float(icon_px) + gap + text_h
            elif has_icon:
                total_h = float(icon_px)
            elif show_text:
                total_h = text_h
            else:
                total_h = 0.0
            top_y = max(1.0, float(math.floor((avail_h - total_h) / 2.0)))
            if has_icon:
                pm = self._scaled_icon_pixmap(icon_px)
                ix = int(round((self.width() - icon_px) / 2.0))
                iy = int(round(top_y if show_text else max(0.0, (avail_h - icon_px) / 2.0)))
                p_dock.drawPixmap(ix, iy, pm)
            if show_text:
                p_dock.setPen(self._label_text_color())
                ty = (top_y + float(icon_px) + gap) if has_icon else top_y
                th = min(text_h, max(0.0, avail_h - ty - 1.0))
                p_dock.drawText(
                    QRectF(2.0, ty, max(4.0, float(self.width()) - 4.0), th),
                    Qt.AlignHCenter | Qt.AlignVCenter,
                    self._short_label,
                )
            p_dock.end()
        elif self._collapsed:
            # Collapsed without short label: center tier-sized icon cleanly.
            if not self.icon().isNull():
                p_ic = QPainter(self)
                p_ic.setRenderHint(QPainter.Antialiasing, True)
                icon_px = self.dock_icon_size()
                pm = self._scaled_icon_pixmap(icon_px)
                ix = int(round((self.width() - icon_px) / 2.0))
                iy = int(round((self.height() - icon_px) / 2.0))
                p_ic.drawPixmap(ix, iy, pm)
                p_ic.end()
        else:
            # Expanded 208px rail mode: crisp tier-indented icon + label with WCAG-safe typography.
            p_exp = QPainter(self)
            p_exp.setRenderHint(QPainter.Antialiasing, True)
            left_x = float(11 + self.expanded_left_indent())
            icon_px = 18 if tier == "primary" else 16
            x_cur = left_x
            if not self.icon().isNull():
                pm = self._scaled_icon_pixmap(icon_px)
                iy = int(round((self.height() - icon_px) / 2.0))
                p_exp.drawPixmap(int(round(x_cur)), iy, pm)
                x_cur += float(icon_px) + 9.0
            label_txt = self.text().lstrip()
            if label_txt:
                f = QFont(self.font())
                if tier == "primary":
                    f.setWeight(QFont.Bold if checked else QFont.DemiBold)
                else:
                    f.setWeight(QFont.DemiBold if checked else QFont.Normal)
                p_exp.setFont(f)
                p_exp.setPen(self._label_text_color())
                right_pad = 10.0
                if self._badge_count > 0:
                    b_txt = "99+" if self._badge_count > 99 else str(self._badge_count)
                    bw = max(20.0, float(QFontMetrics(mono_font(8.0, bold=True)).horizontalAdvance(b_txt) + 12))
                    right_pad = bw + (24.0 if self._live_playing else 14.0)
                elif self._live_playing:
                    right_pad = 22.0
                avail_w = max(4.0, float(self.width()) - x_cur - right_pad)
                shown = QFontMetricsF(f).elidedText(label_txt, Qt.ElideRight, avail_w)
                p_exp.drawText(
                    QRectF(x_cur, 0.0, avail_w, float(self.height())),
                    Qt.AlignLeft | Qt.AlignVCenter,
                    shown,
                )
            p_exp.end()

        if self._live_playing:
            p_live = QPainter(self)
            p_live.setRenderHint(QPainter.Antialiasing, True)
            dot_r = self.live_indicator_rect()
            live_col = QColor(studio_theme.token("ok"))
            halo = QColor(live_col)
            halo.setAlpha(54 if is_dark else 42)
            p_live.setPen(Qt.NoPen)
            p_live.setBrush(halo)
            p_live.drawEllipse(dot_r.adjusted(-1.5, -1.5, 1.5, 1.5))
            p_live.setBrush(live_col)
            p_live.setPen(QPen(QColor(studio_theme.token("surface")), 1.0))
            p_live.drawEllipse(dot_r)
            p_live.end()

        if self._badge_count <= 0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        fg_tok = {"ok": "ok", "warn": "warn", "err": "err", "accent": "accent"}.get(self._badge_role, "accent")
        bg_tok = {"ok": "ok_bg", "warn": "warn_bg", "err": "err_bg", "accent": "accent_bg"}.get(self._badge_role, "accent_bg")
        fg = QColor(studio_theme.token(fg_tok))
        bg = QColor(studio_theme.token(bg_tok))

        if self._collapsed or self.width() <= 80:
            dot_r = QRectF(self.width() - 14.0, 6.0, 8.0, 8.0)
            p.setBrush(fg)
            p.setPen(QPen(QColor(studio_theme.token("surface")), 1.5))
            p.drawEllipse(dot_r)
        else:
            txt = "99+" if self._badge_count > 99 else str(self._badge_count)
            f = mono_font(8.0, bold=True)
            p.setFont(f)
            fm = QFontMetrics(f)
            bw = max(20.0, float(fm.horizontalAdvance(txt) + 12))
            bh = 18.0
            br = QRectF(self.width() - bw - 8.0, (self.height() - bh) / 2.0, bw, bh)
            p.setBrush(bg)
            p.setPen(QPen(fg, 0.9))
            p.drawRoundedRect(br, 9.0, 9.0)
            p.setPen(fg)
            p.drawText(br, Qt.AlignCenter, txt)
        p.end()


class NavSectionHeader(QLabel):
    """Left-rail section header: subtle muted group label (expanded) or centered 22x2 capsule divider (collapsed)."""

    _DIVIDER_W: float = 22.0
    _DIVIDER_H: float = 2.0

    def __init__(self, text: str = "", parent: QWidget | None = None):
        self._full_text: str = str(text or "").strip()
        self._collapsed: bool = False
        super().__init__(self._full_text, parent)
        self.setObjectName("studioNavSectionHeader")
        self.setProperty("role", "muted")
        self.setProperty("collapsed", False)
        self.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.NoFocus)
        if self._full_text:
            self.setAccessibleName(self._full_text)
        self._apply_theme_style()
        _bind_theme_changed(self, "_on_theme_changed")

    @property
    def collapsed(self) -> bool:
        return self._collapsed

    @property
    def section_title(self) -> str:
        return self._full_text

    def setText(self, text: str) -> None:  # noqa: N802
        self._full_text = str(text or "").strip()
        if self._full_text:
            self.setAccessibleName(self._full_text)
        super().setText("" if self._collapsed else self._full_text)
        self._sync_metrics()
        self.update()

    def set_collapsed(self, collapsed: bool) -> None:
        want = bool(collapsed)
        self._collapsed = want
        self.setProperty("collapsed", want)
        super().setText("" if want else self._full_text)
        self._sync_metrics()
        self.update()

    def divider_rect(self) -> QRectF:
        """Return centered 22px x 2px rounded capsule divider geometry for collapsed 68px dock mode."""
        return QRectF(
            (float(self.width()) - self._DIVIDER_W) / 2.0,
            (float(self.height()) - self._DIVIDER_H) / 2.0,
            self._DIVIDER_W,
            self._DIVIDER_H,
        )

    def _apply_theme_style(self) -> None:
        scale = max(85, min(130, int(getattr(studio_theme, "scale_pct", 100) or 100)))
        f = QFont(self.font())
        f.setPointSizeF(round(8.2 * scale / 100.0, 2))
        f.setWeight(QFont.DemiBold)
        self.setFont(f)
        pal = self.palette()
        pal.setColor(QPalette.ColorRole.WindowText, studio_theme.color("muted"))
        self.setPalette(pal)
        self._sync_metrics()

    def _sync_metrics(self) -> None:
        if self._collapsed:
            self.setContentsMargins(0, 0, 0, 0)
            self.setFixedHeight(10)
        else:
            self.setContentsMargins(11, 4, 8, 2)
            fm = QFontMetrics(self.font())
            self.setFixedHeight(max(22, int(fm.height()) + 6))
        self.updateGeometry()

    def _on_theme_changed(self) -> None:
        self._apply_theme_style()
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        if self._collapsed:
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing, True)
            cap = QColor(studio_theme.token("muted"))
            cap.setAlpha(165 if studio_theme.is_dark else 150)
            p.setPen(Qt.NoPen)
            p.setBrush(cap)
            p.drawRoundedRect(self.divider_rect(), 1.0, 1.0)
            p.end()
            return
        super().paintEvent(event)


class StatusBadge(QLabel):
    """Soft-tinted semantic pill badge rendered cleanly via QPainter (zero per-widget setStyleSheet)."""

    def __init__(self, text: str = "", role: str = "accent", parent: QWidget | None = None):
        super().__init__(text, parent)
        self._role = role
        self.setAlignment(Qt.AlignCenter)
        self.setAttribute(Qt.WA_StyledBackground, False)
        f = self.font()
        f.setPointSize(9)
        f.setWeight(QFont.DemiBold)
        self.setFont(f)
        _bind_theme_changed(self, "_apply")
        self._apply()

    def set_badge(self, text: str, role: str | None = None) -> None:
        self.setText(text)
        if role is not None:
            self._role = role
        self._apply()

    def sizeHint(self) -> QSize:  # noqa: N802
        fm = self.fontMetrics()
        w = fm.horizontalAdvance(self.text()) + 20
        h = max(21, fm.height() + 6)
        return QSize(max(26, w), h)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self.sizeHint()

    def _apply(self, *_args) -> None:
        self.updateGeometry()
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        fg_map = {"ok": "ok", "warn": "warn", "err": "err", "accent": "accent", "muted": "muted"}
        bg_map = {"ok": "ok_bg", "warn": "warn_bg", "err": "err_bg", "accent": "accent_bg", "muted": "card2"}
        fg = QColor(studio_theme.token(fg_map.get(self._role, "accent")))
        bg = QColor(studio_theme.token(bg_map.get(self._role, "accent_bg")))
        border = QColor(fg.red(), fg.green(), fg.blue(), 46 if studio_theme.is_dark else 34)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(QPen(border, 0.9))
        p.setBrush(bg)
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 10.0, 10.0)
        p.setPen(fg)
        p.setFont(self.font())
        p.drawText(self.rect(), Qt.AlignCenter, self.text())
        p.end()


class PlatformAvatar(QWidget):
    """Tinted 36x36 rounded emblem representing a platform without garish full-row color blocks."""

    def __init__(self, platform: str = "unknown", badge_text: str = "?", parent: QWidget | None = None, size: int = 36):
        super().__init__(parent)
        self._platform = platform
        self._badge = badge_text
        self._sz = size
        self.setFixedSize(size, size)

    def set_platform(self, platform: str, badge_text: str) -> None:
        self._platform = platform
        self._badge = badge_text
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        hex_col = platform_accent(self._platform, studio_theme.name)
        fill = QColor(hex_col)
        fill.setAlpha(34)
        edge = QColor(hex_col)
        edge.setAlpha(95)
        r = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        p.setBrush(fill)
        p.setPen(QPen(edge, 1.0))
        p.drawRoundedRect(r, 10.0, 10.0)
        f = QFont(self.font())
        f.setPointSizeF(9.0)
        f.setWeight(QFont.Weight.DemiBold)
        p.setFont(f)
        p.setPen(QColor(hex_col))
        p.drawText(r, Qt.AlignCenter, (self._badge or "?")[:2])
        p.end()


class FlowLayout(QLayout):
    """Responsive wrapping layout for platform pills and filter chips."""

    def __init__(self, parent: QWidget | None = None, margin: int = 0, spacing: int = 6):
        super().__init__(parent)
        self._items: list = []
        self._spacing = spacing
        self.setContentsMargins(margin, margin, margin, margin)

    def __del__(self):
        while self._items:
            self.takeAt(0)

    def addItem(self, item) -> None:  # noqa: N802
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):  # noqa: N802
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int):  # noqa: N802
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientation:  # noqa: N802
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        return self._do_layout(QRect(0, 0, width, 0), apply=False)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802
        super().setGeometry(rect)
        self._do_layout(rect, apply=True)

    def sizeHint(self) -> QSize:  # noqa: N802
        return self.minimumSize()

    def minimumSize(self) -> QSize:  # noqa: N802
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        return size + QSize(m.left() + m.right(), m.top() + m.bottom())

    def _do_layout(self, rect: QRect, *, apply: bool) -> int:
        m = self.contentsMargins()
        eff = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x, y, row_h = eff.x(), eff.y(), 0
        for item in self._items:
            w = item.sizeHint().width()
            h = item.sizeHint().height()
            if x > eff.x() and x + w > eff.right() + 1:
                x = eff.x()
                y += row_h + self._spacing
                row_h = 0
            if apply:
                item.setGeometry(QRect(QPoint(x, y), QSize(w, h)))
            x += w + self._spacing
            row_h = max(row_h, h)
        return (y + row_h - rect.y()) + m.bottom()


class _BackdropScrim(QWidget):
    """Subtle translucent click-to-dismiss backdrop with smooth alpha fade."""

    clicked = Signal()

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self._alpha_t: float = 0.0
        self.hide()
        _bind_theme_changed(self, "_restyle")

    def _restyle(self, *_args) -> None:
        self.update()

    def fade_in(self) -> None:
        self.show()
        self.raise_()
        animate_variant(
            self,
            "scrim",
            self._alpha_t,
            1.0,
            lambda v: (setattr(self, "_alpha_t", float(v)), self.update()),
            duration=160,
            curve=QEasingCurve.OutQuad,
        )

    def fade_out(self) -> None:
        if not motion_enabled(self) or not self.isVisible():
            self._alpha_t = 0.0
            self.hide()
            return
        animate_variant(
            self,
            "scrim",
            self._alpha_t,
            0.0,
            lambda v: (setattr(self, "_alpha_t", float(v)), self.update()),
            duration=140,
            curve=QEasingCurve.OutQuad,
            on_finished=lambda: self.hide() if self._alpha_t <= 0.02 else None,
        )

    def hideEvent(self, event) -> None:  # noqa: N802
        store = getattr(self, "_og_var_anims", None)
        if isinstance(store, dict):
            anim = store.pop("scrim", None)
            if anim is not None:
                try:
                    anim.stop()
                    anim.deleteLater()
                except Exception:
                    pass
        self._alpha_t = 0.0
        super().hideEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        max_a = 138 if studio_theme.is_dark else 72
        a = int(round(max_a * max(0.0, min(1.0, self._alpha_t if self._alpha_t > 0 else 1.0))))
        col = QColor(6, 6, 8, a) if studio_theme.is_dark else QColor(9, 9, 11, a)
        p.fillRect(self.rect(), col)
        p.end()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self.clicked.emit()
        event.accept()


class SlideDrawer(QFrame):
    """Contextual right slide-out drawer with backdrop scrim, elevation metadata, and OutCubic slide motion."""

    closed = Signal()

    def __init__(self, parent: QWidget | None = None, *, width: int = 360):
        super().__init__(parent)
        self.setObjectName("studioDrawer")
        self.setFixedWidth(width)
        self._scrim: _BackdropScrim | None = None
        if parent is not None:
            self._scrim = _BackdropScrim(parent)
            self._scrim.clicked.connect(self.dismiss)
        self._anim: QPropertyAnimation | None = None
        attach_elevation(self, blur=30, y_offset=0, alpha=110)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        head = QFrame(self)
        head_lay = QHBoxLayout(head)
        head_lay.setContentsMargins(16, 12, 12, 12)
        self._title = QLabel("检视详情", head)
        self._title.setProperty("role", "section")
        self._close_btn = QPushButton("关闭", head)
        self._close_btn.setProperty("tier", "ghost")
        self._close_btn.setCursor(Qt.PointingHandCursor)
        self._close_btn.clicked.connect(self.dismiss)
        head_lay.addWidget(self._title, 1)
        head_lay.addWidget(self._close_btn)
        root.addWidget(head)

        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._container = QWidget()
        self._body = QVBoxLayout(self._container)
        self._body.setContentsMargins(16, 8, 16, 16)
        self._body.setSpacing(12)
        self._scroll.setWidget(self._container)
        root.addWidget(self._scroll, 1)
        self.hide()

    def _target_rect(self) -> QRect:
        p = self.parentWidget()
        if p is None:
            return QRect(0, 0, self.width(), 400)
        top = 52 if p.height() > 140 else 0
        return QRect(max(0, p.width() - self.width()), top, self.width(), max(120, p.height() - top))

    def place(self) -> None:
        p = self.parentWidget()
        if p is None:
            return
        top = 52 if p.height() > 140 else 0
        if self._scrim is not None:
            self._scrim.setGeometry(0, top, p.width(), max(120, p.height() - top))
        self.setGeometry(self._target_rect())

    def show_content(self, title: str, widget: QWidget) -> None:
        self._title.setText(title)
        self.clear_body()
        self._body.addWidget(widget)
        widget.show()
        self._body.addStretch(1)
        target = self._target_rect()
        if self._scrim is not None:
            p = self.parentWidget()
            if p is not None:
                top = 52 if p.height() > 140 else 0
                self._scrim.setGeometry(0, top, p.width(), max(120, p.height() - top))
            self._scrim.fade_in()
        if self._anim is not None:
            self._anim.stop()
        if not motion_enabled(self.parentWidget()):
            self.setGeometry(target)
            self.show()
            self.raise_()
            return
        start = QRect(target.right(), target.top(), target.width(), target.height())
        self.setGeometry(start)
        self.show()
        self.raise_()
        self._anim = animate_property(self, b"geometry", start, target, duration=MOTION_STANDARD, curve=QEasingCurve.OutCubic)

    def clear_body(self) -> None:
        while self._body.count():
            item = self._body.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def dismiss(self) -> None:
        if self._anim is not None:
            try:
                self._anim.stop()
            except Exception:
                pass
            self._anim = None
        if self._scrim is not None:
            self._scrim.fade_out()
        if not motion_enabled(self) or not self.isVisible():
            self.hide()
            self.closed.emit()
            return
        cur = self.geometry()
        end = QRect(cur.right() + 4, cur.top(), cur.width(), cur.height())

        def _done() -> None:
            self.hide()
            self.closed.emit()

        self._anim = animate_property(self, b"geometry", cur, end, duration=165, curve=QEasingCurve.OutCubic, on_finished=_done)


class _ToastItem(QFrame):
    """Single semantic toast card with clean icon, hover-pause & optional action button."""

    dismissed = Signal(object)

    def __init__(
        self,
        parent: QWidget,
        message: str,
        *,
        level: str = "info",
        duration_ms: int = 3000,
        action_text: str = "",
        on_action: Callable[[], None] | None = None,
    ):
        super().__init__(parent)
        norm_level = level if level in ("ok", "warn", "err", "info") else "info"
        self._level = norm_level
        self._duration_ms = max(0, int(duration_ms))
        self._progress: float = 1.0
        self._paused: bool = False
        self.setObjectName("studioToastCard")
        self.setProperty("level", norm_level)
        attach_elevation(self, blur=20, y_offset=4, alpha=85)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 9, 10, 9)
        lay.setSpacing(8)

        icon_map = {"ok": ("check", "ok"), "warn": ("alert", "warn"), "err": ("alert", "err"), "info": ("info", "accent")}
        iname, irole = icon_map[norm_level]
        ico = QLabel(self)
        ico.setPixmap(studio_theme.pixmap(iname, irole, 15))
        ico.setFixedSize(16, 16)
        lay.addWidget(ico)

        self.label = QLabel(str(message or ""), self)
        self.label.setTextFormat(Qt.PlainText)
        self.label.setWordWrap(True)
        lay.addWidget(self.label, 1)

        if action_text and callable(on_action):
            ab = QPushButton(action_text, self)
            ab.setProperty("pill", True)
            ab.setCursor(Qt.PointingHandCursor)
            ab.clicked.connect(lambda: (on_action(), self._close()))
            lay.addWidget(ab)

        close_b = QPushButton("", self)
        close_b.setProperty("chrome", "tool")
        close_b.setIcon(studio_theme.icon("x", "muted", 13))
        close_b.setIconSize(QSize(13, 13))
        close_b.setFixedSize(24, 24)
        close_b.setCursor(Qt.PointingHandCursor)
        close_b.setToolTip("关闭")
        close_b.clicked.connect(self._close)
        lay.addWidget(close_b)
        self._close_btn = close_b

        self._timer = QTimer(self, singleShot=True, timeout=self._close)
        self._remaining_ms = self._duration_ms
        if self._duration_ms > 0:
            self._timer.start(self._duration_ms)

    def wants_bar_tick(self) -> bool:
        return False

    def step_bar(self) -> bool:
        return False

    def enterEvent(self, event) -> None:  # noqa: N802
        super().enterEvent(event)
        if self._timer.isActive():
            self._remaining_ms = max(400, self._timer.remainingTime())
            self._timer.stop()
            self._paused = True
            parent = self.parentWidget()
            if hasattr(parent, "_sync_bar_clock"):
                parent._sync_bar_clock()

    def leaveEvent(self, event) -> None:  # noqa: N802
        super().leaveEvent(event)
        if self._paused and self._remaining_ms > 0:
            self._paused = False
            self._timer.start(self._remaining_ms)
            parent = self.parentWidget()
            if hasattr(parent, "_sync_bar_clock"):
                parent._sync_bar_clock()

    def hideEvent(self, event) -> None:  # noqa: N802
        if hasattr(self, "_timer") and self._timer is not None:
            self._timer.stop()
        super().hideEvent(event)

    def _close(self) -> None:
        self._timer.stop()
        self.dismissed.emit(self)


class ToastBanner(QWidget):
    """Semantic multi-toast stack manager (up to 3 simultaneous non-blocking toasts, backwards-compatible API)."""

    MAX_VISIBLE = 3

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        self._items: list[_ToastItem] = []
        self._last_message = ""
        self._bar_clock = bind_frame_clock(self, self._on_bar_frame)
        self.hide()

    def _sync_bar_clock(self) -> None:
        active = (
            bool(self._items)
            and not self.isHidden()
            and motion_enabled(self.parentWidget())
            and any(
                (it.wants_bar_tick() or (it._duration_ms > 0 and not it._paused))
                for it in self._items
            )
        )
        self._bar_clock.set_active(active)

    def _on_bar_frame(self, _now: float) -> None:
        if (
            not self.isVisible()
            or not self._items
            or not any(
                (it.wants_bar_tick() or (it._duration_ms > 0 and not it._paused))
                for it in self._items
            )
        ):
            self._bar_clock.set_active(False)
            return
        for it in list(self._items):
            it.step_bar()

    @property
    def active_count(self) -> int:
        return len(self._items)

    def _infer_level(self, message: str, explicit: str | None) -> str:
        if explicit in ("ok", "warn", "err", "info"):
            return explicit
        m = str(message or "")
        if any(k in m for k in ("失败", "错误", "异常", "无法", "损坏", "不可达")):
            return "err"
        if any(k in m for k in ("警告", "冷却", "限速", "提示", "已存在", "暂停", "为空")):
            return "warn"
        if any(k in m for k in ("已添加", "完成", "已保存", "已复制", "已导出", "已开启", "已加入", "已释放", "恢复")):
            return "ok"
        return "info"

    def flash(
        self,
        message: str,
        duration_ms: int = 2800,
        *,
        level: str | None = None,
        action_text: str = "",
        on_action: Callable[[], None] | None = None,
    ) -> None:
        text = str(message or "").strip()
        if not text:
            return
        self._last_message = text
        lvl = self._infer_level(text, level)
        item = _ToastItem(
            self,
            text,
            level=lvl,
            duration_ms=duration_ms,
            action_text=action_text,
            on_action=on_action,
        )
        item.dismissed.connect(self._remove_item)
        self._items.append(item)
        while len(self._items) > self.MAX_VISIBLE:
            oldest = self._items.pop(0)
            oldest._timer.stop()
            oldest.hide()
            oldest.deleteLater()
        item.show()
        self.place(animate_new=item)
        self.show()
        self.raise_()
        self._sync_bar_clock()

    def _remove_item(self, item: _ToastItem) -> None:
        if item in self._items:
            self._items.remove(item)
        self._sync_bar_clock()
        p = self.parentWidget()
        if motion_enabled(p) and item.isVisible():
            cur = item.geometry()
            end_r = QRect(cur.x() + 36, cur.y(), cur.width(), cur.height())

            def _cleanup() -> None:
                item.hide()
                item.deleteLater()
                if not self._items:
                    self.hide()

            animate_property(item, b"geometry", cur, end_r, duration=135, curve=QEasingCurve.InCubic, on_finished=_cleanup)
            if self._items:
                self.place(animate_restack=True)
        else:
            item.hide()
            item.deleteLater()
            if not self._items:
                self.hide()
            else:
                self.place(animate_restack=True)

    def place(self, *, animate_new: _ToastItem | None = None, animate_restack: bool = False) -> None:
        p = self.parentWidget()
        if p is None or not self._items:
            return
        max_w = min(440, max(280, p.width() - 48))
        spacing = 8
        total_h = 0
        heights: list[int] = []
        for it in self._items:
            it.setFixedWidth(max_w)
            it.adjustSize()
            h = max(40, it.sizeHint().height())
            heights.append(h)
            total_h += h
        total_h += spacing * max(0, len(self._items) - 1)
        x = max(16, p.width() - max_w - 20)
        y = max(62, p.height() - total_h - 20)
        self.setGeometry(x, y, max_w, total_h)
        cy = 0
        for it, h in zip(self._items, heights):
            end_r = QRect(0, cy, max_w, h)
            if it is animate_new and motion_enabled(p):
                start_r = QRect(28, cy, max_w, h)
                it.setGeometry(start_r)
                animate_property(it, b"geometry", start_r, end_r, duration=185, curve=QEasingCurve.OutCubic)
            elif animate_restack and motion_enabled(p) and not it.geometry().isEmpty():
                animate_property(it, b"geometry", it.geometry(), end_r, duration=150, curve=QEasingCurve.OutCubic)
            else:
                it.setGeometry(end_r)
            cy += h + spacing

    def clear(self) -> None:
        """Stop all active toast timers and frame clock, remove and hide all active toasts."""
        if hasattr(self, "_bar_clock") and self._bar_clock is not None:
            self._bar_clock.set_active(False)
        items = list(self._items)
        self._items.clear()
        for it in items:
            try:
                it._timer.stop()
            except RuntimeError:
                pass
            try:
                it.hide()
                it.deleteLater()
            except RuntimeError:
                pass
        self.hide()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_bar_clock()

    def hideEvent(self, event) -> None:  # noqa: N802
        if hasattr(self, "_bar_clock") and self._bar_clock is not None:
            self._bar_clock.set_active(False)
        for it in list(self._items):
            try:
                it._timer.stop()
            except RuntimeError:
                pass
        super().hideEvent(event)




class EmptyState(QFrame):
    """Unified calm empty / guidance state card with crisp SVG emblem and 1-2 CTA buttons."""

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        *,
        icon_name: str = "inbox",
        action_text: str = "",
        on_action: Callable[[], None] | None = None,
        secondary_text: str = "",
        on_secondary: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("studioEmptyState")
        self._icon_name = icon_name
        self._on_action = on_action
        self._on_secondary = on_secondary

        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 32, 28, 32)
        lay.setSpacing(10)
        lay.setAlignment(Qt.AlignCenter)
        self._layout = lay

        self.icon_badge = QLabel(self)
        self.icon_badge.setFixedSize(40, 40)
        self.icon_badge.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.icon_badge, 0, Qt.AlignCenter)

        self.title_lbl = QLabel(title, self)
        self.title_lbl.setProperty("role", "section")
        self.title_lbl.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.title_lbl)

        self.sub_lbl = QLabel(subtitle, self)
        self.sub_lbl.setProperty("role", "muted")
        self.sub_lbl.setWordWrap(True)
        self.sub_lbl.setAlignment(Qt.AlignCenter)
        self.sub_lbl.setVisible(bool(subtitle))
        lay.addWidget(self.sub_lbl)

        self._btn_wrap: QWidget | None = None
        self._btn_row: QHBoxLayout | None = None
        self.action_btn: QPushButton | None = None
        self.secondary_btn: QPushButton | None = None
        if action_text:
            btn = self._ensure_action_btn()
            btn.setText(action_text)
        if secondary_text:
            btn2 = self._ensure_secondary_btn()
            btn2.setText(secondary_text)
        self._sync_btn_row_visibility()

        self._bind_theme()
        self._restyle()

    def _bind_theme(self) -> None:
        ref = weakref.ref(self)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            try:
                studio_theme.theme_changed.disconnect(_on_theme)
            except (RuntimeError, TypeError):
                pass

        def _on_theme(_name: str = "") -> None:
            w = ref()
            if w is None:
                _unbind()
                return
            try:
                _ = w.objectName()
                w._restyle()
            except RuntimeError:
                _unbind()

        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _ensure_btn_row(self) -> QHBoxLayout:
        if self._btn_row is not None:
            return self._btn_row
        wrap = QWidget(self)
        row = QHBoxLayout(wrap)
        row.setContentsMargins(0, 2, 0, 0)
        row.setSpacing(8)
        row.addStretch(1)
        row.addStretch(1)
        self._layout.addWidget(wrap)
        self._btn_wrap = wrap
        self._btn_row = row
        return row

    def _ensure_action_btn(self) -> QPushButton:
        if self.action_btn is not None:
            return self.action_btn
        row = self._ensure_btn_row()
        btn = QPushButton("", self._btn_wrap)
        btn.setProperty("tier", "primary")
        btn.setCursor(Qt.PointingHandCursor)
        if callable(self._on_action):
            btn.clicked.connect(self._on_action)
        row.insertWidget(1, btn)
        self.action_btn = btn
        return btn

    def _ensure_secondary_btn(self) -> QPushButton:
        if self.secondary_btn is not None:
            return self.secondary_btn
        row = self._ensure_btn_row()
        btn2 = QPushButton("", self._btn_wrap)
        btn2.setCursor(Qt.PointingHandCursor)
        if callable(self._on_secondary):
            btn2.clicked.connect(self._on_secondary)
        row.insertWidget(max(1, row.count() - 1), btn2)
        self.secondary_btn = btn2
        return btn2

    def _sync_btn_row_visibility(self) -> None:
        if self._btn_wrap is None:
            return
        has_act = self.action_btn is not None and not self.action_btn.isHidden()
        has_sec = self.secondary_btn is not None and not self.secondary_btn.isHidden()
        self._btn_wrap.setVisible(has_act or has_sec)

    def set_content(
        self,
        title: str,
        subtitle: str = "",
        *,
        icon_name: str | None = None,
        action_text: str | None = None,
        secondary_text: str | None = None,
    ) -> None:
        self.title_lbl.setText(title)
        self.sub_lbl.setText(subtitle)
        self.sub_lbl.setVisible(bool(subtitle))
        if icon_name:
            self._icon_name = icon_name
            self._restyle()
        if action_text is not None:
            clean_act = str(action_text).strip()
            if clean_act:
                btn = self._ensure_action_btn()
                btn.setText(clean_act)
                btn.setVisible(True)
            elif self.action_btn is not None:
                self.action_btn.setVisible(False)
        if secondary_text is not None:
            clean_sec = str(secondary_text).strip()
            if clean_sec:
                btn2 = self._ensure_secondary_btn()
                btn2.setText(clean_sec)
                btn2.setVisible(True)
            elif self.secondary_btn is not None:
                self.secondary_btn.setVisible(False)
        self._sync_btn_row_visibility()

    def _restyle(self, *_args) -> None:
        try:
            self.icon_badge.setPixmap(studio_theme.pixmap(self._icon_name, "muted", 24))
            self.icon_badge.setStyleSheet("background: transparent; border: none;")
        except RuntimeError:
            pass


class DropZoneOverlay(QFrame):
    """Translucent veil + centered Linear glowing drop card shown while dragging files or links over the window."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("studioDropOverlay")
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._veil_t: float = 0.0
        outer = QVBoxLayout(self)
        outer.setAlignment(Qt.AlignCenter)

        card = QFrame(self)
        card.setObjectName("studioDropCard")
        card.setFixedWidth(440)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(32, 30, 32, 30)
        lay.setAlignment(Qt.AlignCenter)
        lay.setSpacing(10)

        self._icon = QLabel(card)
        self._icon.setFixedSize(54, 54)
        self._icon.setAlignment(Qt.AlignCenter)
        lay.addWidget(self._icon, 0, Qt.AlignCenter)

        self._title = QLabel("松手导入", card)
        self._title.setProperty("role", "title")
        self._title.setAlignment(Qt.AlignCenter)
        lay.addWidget(self._title)

        self._sub = QLabel("支持链接、二维码、种子和批量清单", card)
        self._sub.setProperty("role", "muted")
        self._sub.setWordWrap(True)
        self._sub.setAlignment(Qt.AlignCenter)
        lay.addWidget(self._sub)
        outer.addWidget(card)

        _bind_theme_changed(self, "_restyle")
        self._restyle()
        self.hide()

    def _restyle(self, *_args) -> None:
        self._icon.setPixmap(studio_theme.pixmap("download", "accent", 26))
        self._icon.setStyleSheet(
            f"background: {studio_theme.token('card2')}; border: 1px solid {studio_theme.token('qss_border')}; border-radius: 12px;"
        )

    def show_over(self) -> None:
        p = self.parentWidget()
        if p is not None:
            end_r = QRect(0, 52, max(200, p.width()), max(140, p.height() - 52))
            self.setGeometry(end_r)
        self.show()
        self.raise_()
        if motion_enabled(p):
            self._veil_t = 0.0
            animate_variant(self, "drop_in", 0.0, 1.0, lambda v: (setattr(self, "_veil_t", float(v)), self.update()), duration=140, curve=QEasingCurve.OutCubic)
        else:
            self._veil_t = 1.0

    def paintEvent(self, event) -> None:  # noqa: N802
        alpha = max(0.0, min(1.0, float(getattr(self, "_veil_t", 1.0))))
        p = QPainter(self)
        bg = QColor(studio_theme.token("bg"))
        bg.setAlpha(int(185 * alpha))
        p.fillRect(self.rect(), bg)
        p.end()

    def dismiss(self) -> None:
        self.hide()


class ClipboardBar(QFrame):
    """Non-intrusive floating bottom bar offering one-click download or file-pick for copied links."""

    download_clicked = Signal(str)
    pick_clicked = Signal(str)

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("studioToast")
        attach_elevation(self, blur=24, y_offset=6, alpha=95)
        self._raw = ""
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 8, 12, 8)
        lay.setSpacing(8)

        self.msg_lbl = QLabel("", self)
        self.msg_lbl.setWordWrap(False)
        lay.addWidget(self.msg_lbl, 1)

        self.pick_btn = QPushButton("选文件", self)
        self.pick_btn.setProperty("pill", True)
        self.pick_btn.setCursor(Qt.PointingHandCursor)
        self.pick_btn.clicked.connect(self._on_pick)
        lay.addWidget(self.pick_btn)

        self.dl_btn = QPushButton("立即下载", self)
        self.dl_btn.setProperty("tier", "primary")
        self.dl_btn.setCursor(Qt.PointingHandCursor)
        self.dl_btn.clicked.connect(self._on_download)
        lay.addWidget(self.dl_btn)

        close_btn = QPushButton("忽略", self)
        close_btn.setProperty("tier", "ghost")
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.clicked.connect(self.dismiss)
        lay.addWidget(close_btn)

        self._timer = QTimer(self, singleShot=True, timeout=self.dismiss)
        self.hide()

    def offer(self, raw_text: str, summary: str, *, can_pick: bool = False, duration_ms: int = 10000) -> None:
        self._raw = (raw_text or "").strip()
        if not self._raw:
            return
        was_visible = self.isVisible()
        self.msg_lbl.setText(summary)
        self.pick_btn.setVisible(bool(can_pick))
        self.place()
        if not was_visible and motion_enabled(self.parentWidget()):
            end_r = self.geometry()
            start_r = QRect(end_r.x(), end_r.y() + 18, end_r.width(), end_r.height())
            self.setGeometry(start_r)
            self.show()
            self.raise_()
            animate_property(self, b"geometry", start_r, end_r, duration=185, curve=QEasingCurve.OutCubic)
        else:
            self.show()
            self.raise_()
        self._timer.start(max(3000, int(duration_ms)))

    def dismiss(self) -> None:
        self._timer.stop()
        if motion_enabled(self) and self.isVisible():
            cur = self.geometry()
            end_r = QRect(cur.x(), cur.y() + 18, cur.width(), cur.height())
            animate_property(self, b"geometry", cur, end_r, duration=120, curve=QEasingCurve.InCubic, on_finished=self.hide)
        else:
            self.hide()

    def hideEvent(self, event) -> None:  # noqa: N802
        if hasattr(self, "_timer") and self._timer is not None:
            self._timer.stop()
        super().hideEvent(event)

    def _on_download(self) -> None:
        raw = self._raw
        self.dismiss()
        if raw:
            self.download_clicked.emit(raw)

    def _on_pick(self) -> None:
        raw = self._raw
        self.dismiss()
        if raw:
            self.pick_clicked.emit(raw)

    def place(self) -> None:
        p = self.parentWidget()
        if p is None:
            return
        w = min(640, max(380, p.width() - 80))
        h = 46
        self.setGeometry((p.width() - w) // 2, max(64, p.height() - h - 22), w, h)


class StudioPageHeader(QWidget):
    """Unified Studio 3.5 page header standardizing title, eyebrow, subtitle, segment & right actions."""

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        *,
        eyebrow: str = "",
        badge: StatusBadge | None = None,
        segment: PillSegment | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12)

        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(3)
        if eyebrow:
            eb = QLabel(eyebrow, self)
            eb.setProperty("role", "eyebrow")
            left.addWidget(eb)
            self.eyebrow_lbl: QLabel | None = eb
        else:
            self.eyebrow_lbl = None

        trow = QHBoxLayout()
        trow.setContentsMargins(0, 0, 0, 0)
        trow.setSpacing(10)
        self.title_lbl = QLabel(title, self)
        self.title_lbl.setProperty("role", "title")
        trow.addWidget(self.title_lbl)
        if badge is not None:
            trow.addWidget(badge)
        if segment is not None:
            trow.addWidget(segment)
        trow.addStretch(1)
        left.addLayout(trow)

        if subtitle:
            self.sub_lbl: QLabel | None = QLabel(subtitle, self)
            self.sub_lbl.setProperty("role", "muted")
            left.addWidget(self.sub_lbl)
        else:
            self.sub_lbl = None

        outer.addLayout(left, 1)

        self._actions_lay = QHBoxLayout()
        self._actions_lay.setContentsMargins(0, 0, 0, 0)
        self._actions_lay.setSpacing(8)
        outer.addLayout(self._actions_lay, 0)

    def add_action(self, widget: QWidget) -> None:
        self._actions_lay.addWidget(widget)


class FloatingActionDock(QFrame):
    """Unified Studio 3.5 floating selection/action dock with count pill and smooth entrance."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("studioFloatingDock")
        attach_elevation(self, blur=22, y_offset=4, alpha=85)
        self._lay = QHBoxLayout(self)
        self._lay.setContentsMargins(14, 8, 12, 8)
        self._lay.setSpacing(8)
        self.count_badge = StatusBadge("已选 0 项", "accent", self)
        self._lay.addWidget(self.count_badge)
        self._lay.addStretch(1)
        self.hide()

    def add_widget(self, w: QWidget) -> None:
        self._lay.addWidget(w)

    def add_stretch(self) -> None:
        self._lay.addStretch(1)

    def set_count_text(self, text: str, *, visible: bool) -> None:
        self.count_badge.set_badge(text, "accent")
        want = bool(visible)
        was_hidden = self.isHidden()
        self._want_visible = want
        if want:
            self.setVisible(True)
            if (was_hidden or getattr(self, "_hiding_anim", False)) and motion_enabled(self.parentWidget()):
                self._hiding_anim = False

                def _animate_in() -> None:
                    try:
                        if not getattr(self, "_want_visible", True) or self.isHidden():
                            return
                        end_r = self.geometry()
                        if end_r.width() > 20 and end_r.height() > 10:
                            start_r = QRect(end_r.x(), end_r.y() + 14, end_r.width(), end_r.height())
                            animate_property(
                                self,
                                b"geometry",
                                start_r,
                                end_r,
                                duration=180,
                                curve=spring_curve(0.65),
                            )
                    except RuntimeError:
                        return

                QTimer.singleShot(0, self, _animate_in)
        else:
            if not was_hidden and motion_enabled(self.parentWidget()) and self.width() > 20 and self.height() > 10:
                self._hiding_anim = True
                cur = self.geometry()
                end_r = QRect(cur.x(), cur.y() + 14, cur.width(), cur.height())

                def _finish_hide() -> None:
                    self._hiding_anim = False
                    if not getattr(self, "_want_visible", False):
                        self.hide()

                animate_property(
                    self,
                    b"geometry",
                    cur,
                    end_r,
                    duration=145,
                    curve=QEasingCurve.InCubic,
                    on_finished=_finish_hide,
                )
            else:
                self._hiding_anim = False
                self.hide()


class KpiMetricCard(QFrame):
    """Compact Linear-style KPI metric tile with hover border highlight & dark specular edge."""

    clicked = Signal()

    def __init__(
        self,
        label: str,
        value: str,
        note: str = "",
        *,
        role: str = "text",
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("studioKpiCard")
        self._role = role
        self._hover_t: float = 0.0
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(3)

        self.label_lbl = QLabel(label, self)
        self.label_lbl.setProperty("role", "subtle")
        lay.addWidget(self.label_lbl)

        self.value_lbl = QLabel(value, self)
        self.value_lbl.setFont(mono_font(13.5, bold=True))
        lay.addWidget(self.value_lbl)

        self.note_lbl = QLabel(note, self)
        self.note_lbl.setProperty("role", "muted")
        self.note_lbl.setVisible(bool(note))
        lay.addWidget(self.note_lbl)

        _bind_theme_changed(self, "_restyle")
        self._restyle()

    def set_value(self, value: str, note: str | None = None, *, role: str | None = None) -> None:
        self.value_lbl.setText(str(value))
        if note is not None:
            self.note_lbl.setText(note)
            self.note_lbl.setVisible(bool(note))
        if role is not None and role != self._role:
            self._role = role
            self._restyle()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self.rect().contains(event.pos()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def enterEvent(self, event) -> None:  # noqa: N802
        super().enterEvent(event)
        animate_variant(self, "kpi_hov", self._hover_t, 1.0, lambda v: (setattr(self, "_hover_t", float(v)), self.update()), duration=MOTION_MICRO, curve=QEasingCurve.OutQuad)

    def leaveEvent(self, event) -> None:  # noqa: N802
        super().leaveEvent(event)
        animate_variant(self, "kpi_hov", self._hover_t, 0.0, lambda v: (setattr(self, "_hover_t", float(v)), self.update()), duration=MOTION_MICRO, curve=QEasingCurve.OutQuad)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        w, h = float(self.width()), float(self.height())
        if w < 30.0 or h < 20.0 or self._hover_t <= 0.01:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        edge = QColor(studio_theme.token("accent"))
        edge.setAlpha(int(round(110 * self._hover_t)))
        p.setPen(QPen(edge, 1.2))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(0.6, 0.6, w - 1.2, h - 1.2), 12.0, 12.0)
        p.end()

    def _restyle(self, *_args) -> None:
        col = studio_theme.token(self._role if self._role in ("ok", "warn", "err", "accent") else "text")
        pal = self.value_lbl.palette()
        pal.setColor(pal.ColorRole.WindowText, QColor(col))
        self.value_lbl.setPalette(pal)
        self.value_lbl.setForegroundRole(pal.ColorRole.WindowText)
        f = self.value_lbl.font()
        f.setBold(True)
        self.value_lbl.setFont(f)


class StudioDialogHeader(QWidget):
    """Unified header + subtle divider bar shared across Studio modal dialogs."""

    def __init__(self, title: str, subtitle: str = "", parent: QWidget | None = None):
        super().__init__(parent)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        words = QVBoxLayout()
        words.setContentsMargins(0, 0, 0, 0)
        words.setSpacing(2)
        self.title_lbl = QLabel(title, self)
        self.title_lbl.setTextFormat(Qt.PlainText)
        self.title_lbl.setProperty("role", "title")
        words.addWidget(self.title_lbl)
        self.sub_lbl = QLabel(subtitle, self)
        self.sub_lbl.setTextFormat(Qt.PlainText)
        self.sub_lbl.setProperty("role", "muted")
        self.sub_lbl.setWordWrap(True)
        self.sub_lbl.setVisible(bool(subtitle))
        words.addWidget(self.sub_lbl)
        row.addLayout(words, 1)

        self._right = QHBoxLayout()
        self._right.setContentsMargins(0, 0, 0, 0)
        self._right.setSpacing(8)
        row.addLayout(self._right, 0)
        outer.addLayout(row)

        div = QFrame(self)
        div.setObjectName("studioDialogDivider")
        div.setFixedHeight(1)
        outer.addWidget(div)

    def add_action(self, widget: QWidget) -> None:
        self._right.addWidget(widget)


class ThemeSwatchButton(QPushButton):
    """Visual mini-UI preview card button for selecting Studio themes interactively."""

    def __init__(self, theme_val: str, preview_key: str, label: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.theme_val = theme_val
        self.preview_key = preview_key
        self._label = label
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(134, 74)
        self.setToolTip(label)

    def paintEvent(self, event) -> None:  # noqa: N802
        from .theme import resolved_tokens

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        tok = resolved_tokens(self.preview_key, studio_theme.accent_key)
        r = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
        edge = QColor(studio_theme.token("accent") if self.isChecked() else studio_theme.token("border_strong"))
        p.setBrush(QColor(tok["bg"]))
        p.setPen(QPen(edge, 2.0 if self.isChecked() else 1.0))
        p.drawRoundedRect(r, 10.0, 10.0)

        # Mini rail + mini card silhouette
        if self.theme_val == "system":
            # Split preview: Dark rail on left, Soft Sand card on right
            dtok = resolved_tokens("obsidian", studio_theme.accent_key)
            ltok = resolved_tokens("alabaster", studio_theme.accent_key)
            rail = QRectF(r.left() + 5, r.top() + 5, 24, r.height() - 28)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(dtok["surface"]))
            p.drawRoundedRect(rail, 4.0, 4.0)
            p.setBrush(QColor(dtok["accent"]))
            p.drawRoundedRect(QRectF(rail.left() + 3, rail.top() + 6, 3, 10), 1.5, 1.5)

            card = QRectF(rail.right() + 5, r.top() + 5, r.width() - 40, r.height() - 28)
            p.setBrush(QColor(ltok["card"]))
            p.setPen(QPen(QColor(ltok["border"]), 0.8))
            p.drawRoundedRect(card, 5.0, 5.0)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(ltok["text"]))
            p.drawRoundedRect(QRectF(card.left() + 6, card.top() + 7, card.width() * 0.48, 4.0), 2.0, 2.0)
            p.setBrush(QColor(ltok["muted"]))
            p.drawRoundedRect(QRectF(card.left() + 6, card.top() + 15, card.width() * 0.68, 3.0), 1.5, 1.5)
            p.setBrush(QColor(ltok["accent"]))
            p.drawRoundedRect(QRectF(card.right() - 22, card.bottom() - 10, 16, 5.5), 2.5, 2.5)
        else:
            rail = QRectF(r.left() + 5, r.top() + 5, 24, r.height() - 28)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(tok["surface"]))
            p.drawRoundedRect(rail, 4.0, 4.0)
            p.setBrush(QColor(tok["accent"]))
            p.drawRoundedRect(QRectF(rail.left() + 3, rail.top() + 6, 3, 10), 1.5, 1.5)

            card = QRectF(rail.right() + 5, r.top() + 5, r.width() - 40, r.height() - 28)
            p.setBrush(QColor(tok["card"]))
            p.setPen(QPen(QColor(tok["border"]), 0.8))
            p.drawRoundedRect(card, 5.0, 5.0)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(tok["text"]))
            p.drawRoundedRect(QRectF(card.left() + 6, card.top() + 7, card.width() * 0.48, 4.0), 2.0, 2.0)
            p.setBrush(QColor(tok["muted"]))
            p.drawRoundedRect(QRectF(card.left() + 6, card.top() + 15, card.width() * 0.68, 3.0), 1.5, 1.5)
            p.setBrush(QColor(tok["accent"]))
            p.drawRoundedRect(QRectF(card.right() - 22, card.bottom() - 10, 16, 5.5), 2.5, 2.5)

        # Caption label at bottom
        f = QFont(self.font())
        f.setPointSizeF(8.3)
        f.setWeight(QFont.Weight.DemiBold if self.isChecked() else QFont.Weight.Medium)
        p.setFont(f)
        p.setPen(QColor(tok["text"]))
        p.drawText(QRectF(r.left() + 6, r.bottom() - 20, r.width() - 12, 16), Qt.AlignCenter, self._label)
        p.end()


class AccentDotButton(QPushButton):
    """Circular tactile color dot button for selecting brand accent presets."""

    def __init__(self, accent_key: str, label: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.accent_key = accent_key
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(30, 30)
        self.setToolTip(label)

    def paintEvent(self, event) -> None:  # noqa: N802
        from .theme import ACCENT_PRESETS

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        mode = "dark" if studio_theme.is_dark else "light"
        col = QColor(ACCENT_PRESETS[self.accent_key][mode]["accent"])
        cx, cy = self.width() / 2.0, self.height() / 2.0
        if self.isChecked():
            p.setPen(QPen(col, 2.0))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QRectF(cx - 13.0, cy - 13.0, 26.0, 26.0))
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        p.drawEllipse(QRectF(cx - 9.0, cy - 9.0, 18.0, 18.0))
        if self.isChecked():
            p.setBrush(QColor(studio_theme.token("accent_fg")))
            p.drawEllipse(QRectF(cx - 2.6, cy - 2.6, 5.2, 5.2))
        p.end()


def apply_studio_chrome(widget: QWidget, *, animate: bool = True) -> None:
    """Apply Studio modal property, Windows 11 DWM titlebar styling, and non-blocking dialog reveal motion."""
    if widget is None or (shiboken6 is not None and isinstance(widget, QObject) and not shiboken6.isValid(widget)):
        return
    from . import theme as _theme
    from .motion import attach_dialog_motion

    widget.setProperty("studioModal", True)
    if not widget.objectName():
        widget.setObjectName("ogStudioModal")

    if not widget.property("_og_chrome_repolish_pending"):
        widget.setProperty("_og_chrome_repolish_pending", True)
        repolish_ref = weakref.ref(widget)

        def _repolish() -> None:
            w = repolish_ref()
            if w is None or (shiboken6 is not None and not shiboken6.isValid(w)):
                return
            try:
                w.setProperty("_og_chrome_repolish_pending", False)
                style = w.style()
                if style is not None and (shiboken6 is None or shiboken6.isValid(style)):
                    style.unpolish(w)
                    style.polish(w)
            except RuntimeError:
                pass

        QTimer.singleShot(0, widget, _repolish)

    if animate:
        attach_dialog_motion(widget)
    _theme.apply_windows_titlebar(widget)

    if not widget.property("_og_dwm_theme_bound"):
        widget.setProperty("_og_dwm_theme_bound", True)
        ref = weakref.ref(widget)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            try:
                studio_theme.theme_changed.disconnect(_on_theme_changed)
            except (RuntimeError, TypeError):
                pass

        def _on_theme_changed(_name: str = "") -> None:
            w = ref()
            if w is None:
                _unbind()
                return
            try:
                _ = w.objectName()
                _theme.apply_windows_titlebar(w)
            except RuntimeError:
                _unbind()

        studio_theme.theme_changed.connect(_on_theme_changed)
        try:
            widget.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass


def style_dialog_buttons(
    *,
    primary: tuple[QPushButton, ...] = (),
    pill: tuple[QPushButton, ...] = (),
    danger: tuple[QPushButton, ...] = (),
    ghost: tuple[QPushButton, ...] = (),
) -> None:
    """Apply consistent Studio button tiers and pointing cursor across modal dialog button bars."""
    groups = (("primary", False, primary), ("", True, pill), ("danger", False, danger), ("ghost", False, ghost))
    for tier, is_pill, btns in groups:
        for btn in btns:
            if btn is None:
                continue
            if tier:
                btn.setProperty("tier", tier)
            if is_pill:
                btn.setProperty("pill", True)
            btn.setCursor(Qt.PointingHandCursor)


def polish_studio_dialog(
    dialog: QWidget,
    layout: QVBoxLayout,
    title: str,
    subtitle: str = "",
    *,
    margins: tuple[int, int, int, int] = (18, 16, 18, 16),
    spacing: int = 10,
    animate: bool = True,
) -> StudioDialogHeader:
    """Apply Studio spacing, DWM chrome, reveal motion, and insert a unified StudioDialogHeader at index 0."""
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    header = StudioDialogHeader(title, subtitle, dialog)
    layout.insertWidget(0, header)
    apply_studio_chrome(dialog, animate=animate)
    return header


class MiniNowPlayingCard(QFrame):
    """Compact persistent music transport strip docked in the NavRail when playing outside Discover Music."""

    play_clicked = Signal()
    next_clicked = Signal()
    jump_requested = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("studioSurfaceCard")
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("返回音乐")
        self._playing = False
        self._collapsed = False
        self._track_pct: float = 0.0
        self._eq_phase: float = 0.0
        self._eq_clock_active: bool = False

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 8, 9, 8)
        lay.setSpacing(7)
        self._console_hover = attach_console_hover(self, radius=12.0)

        self._ico = QLabel(self)
        self._ico.setFixedSize(18, 18)
        self._ico.setAlignment(Qt.AlignCenter)
        lay.addWidget(self._ico, 0, Qt.AlignVCenter)

        self._words = QWidget(self)
        wl = QVBoxLayout(self._words)
        wl.setContentsMargins(0, 0, 0, 0)
        wl.setSpacing(1)
        self.title_lbl = QLabel("未播放", self._words)
        self.title_lbl.setTextFormat(Qt.PlainText)
        tf = QFont(self.title_lbl.font())
        tf.setPointSizeF(max(8.8, tf.pointSizeF() - 0.5))
        tf.setWeight(QFont.Weight.DemiBold)
        self.title_lbl.setFont(tf)
        self.sub_lbl = QLabel("", self._words)
        self.sub_lbl.setTextFormat(Qt.PlainText)
        self.sub_lbl.setProperty("role", "muted")
        sf = QFont(self.sub_lbl.font())
        sf.setPointSizeF(max(8.0, sf.pointSizeF() - 1.4))
        self.sub_lbl.setFont(sf)
        wl.addWidget(self.title_lbl)
        wl.addWidget(self.sub_lbl)
        lay.addWidget(self._words, 1)

        self.btn_play = QPushButton("", self)
        self.btn_play.setProperty("tier", "primary")
        self.btn_play.setProperty("roundIcon", True)
        self.btn_play.setFixedSize(26, 26)
        self.btn_play.setIconSize(QSize(13, 13))
        self.btn_play.setCursor(Qt.PointingHandCursor)
        self.btn_play.setToolTip("播放 / 暂停")
        self.btn_play.clicked.connect(self.play_clicked)
        lay.addWidget(self.btn_play, 0, Qt.AlignVCenter)

        self.btn_next = QPushButton("", self)
        self.btn_next.setProperty("pill", True)
        self.btn_next.setFixedSize(24, 24)
        self.btn_next.setIconSize(QSize(12, 12))
        self.btn_next.setCursor(Qt.PointingHandCursor)
        self.btn_next.setToolTip("下一首")
        self.btn_next.clicked.connect(self.next_clicked)
        lay.addWidget(self.btn_next, 0, Qt.AlignVCenter)

        self.refresh_icons()
        self.hide()

    def refresh_icons(self) -> None:
        self._ico.setPixmap(studio_theme.pixmap("music", "accent", 14))
        self.btn_play.setIcon(studio_theme.icon("pause" if self._playing else "play", "accent_fg", 13))
        self.btn_next.setIcon(studio_theme.icon("skip_forward", "text", 12))

    def set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = bool(collapsed)
        self._ico.setVisible(not self._collapsed and not self._playing)
        self._words.setVisible(not self._collapsed)
        self.btn_next.setVisible(not self._collapsed)
        lay = self.layout()
        if isinstance(lay, QHBoxLayout):
            lay.setContentsMargins(6 if self._collapsed else 9, 6 if self._collapsed else 7, 6 if self._collapsed else 8, 6 if self._collapsed else 7)

    def set_progress_pct(self, pct: float) -> None:
        val = max(0.0, min(100.0, float(pct or 0.0)))
        if abs(val - self._track_pct) >= 0.4:
            self._track_pct = val
            self.update()

    def set_track_state(
        self,
        title: str,
        subtitle: str,
        playing: bool,
        visible: bool,
        *,
        progress_pct: float | None = None,
    ) -> None:
        self._playing = bool(playing)
        if progress_pct is not None:
            self._track_pct = max(0.0, min(100.0, float(progress_pct or 0.0)))
        elif not visible:
            self._track_pct = 0.0
        clean_title = str(title or "").strip() or "音乐"
        clean_sub = str(subtitle or "").strip()
        fm_t = QFontMetrics(self.title_lbl.font())
        fm_s = QFontMetrics(self.sub_lbl.font())
        self.title_lbl.setText(fm_t.elidedText(clean_title, Qt.ElideRight, 96))
        self.sub_lbl.setText(fm_s.elidedText(clean_sub, Qt.ElideRight, 96))
        self.btn_play.setToolTip("暂停" if self._playing else "继续播放")
        self.setToolTip("返回音乐")
        self.refresh_icons()
        self._ico.setVisible(not self._collapsed and not self._playing)
        self.setVisible(bool(visible))
        self._sync_eq_clock()
        self.update()

    def _sync_eq_clock(self) -> None:
        want = bool(self._playing and self.isVisible() and motion_enabled(self))
        if want and not self._eq_clock_active:
            if not hasattr(self, "_eq_binding") or self._eq_binding is None:
                self._eq_binding = bind_frame_clock(self, self._on_eq_tick)
            self._eq_clock_active = True
            self._eq_binding.set_active(True)
        elif not want:
            self._eq_clock_active = False
            binding = getattr(self, "_eq_binding", None)
            if binding is not None:
                binding.set_active(False)

    def _on_eq_tick(self, dt: float) -> None:
        if not self._playing or not self.isVisible() or not motion_enabled(self):
            self._sync_eq_clock()
            return
        self._eq_phase = (self._eq_phase + max(0.008, min(0.06, float(dt))) * 5.2) % 62.8318
        self.update(QRect(0, 0, 32, self.height()))

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_eq_clock()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._eq_clock_active = False
        binding = getattr(self, "_eq_binding", None)
        if binding is not None:
            binding.set_active(False)
        ch = getattr(self, "_console_hover", None)
        if ch is not None:
            ch.deactivate()
        super().hideEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        if studio_theme.is_dark:
            hi = QLinearGradient(10.0, 0.0, max(20.0, float(self.width()) - 10.0), 0.0)
            hi.setColorAt(0.0, QColor(255, 255, 255, 0))
            hi.setColorAt(0.5, QColor(244, 244, 246, 22))
            hi.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.setPen(QPen(hi, 1.0))
            p.drawLine(QPointF(10.0, 1.0), QPointF(max(12.0, float(self.width()) - 10.0), 1.0))
        if self._playing and not self._collapsed:
            # 4-bar acoustic QPC equalizer drawn directly over the icon slot (0% idle CPU)
            import math
            col_eq = QColor(studio_theme.token("accent"))
            p.setPen(Qt.NoPen)
            p.setBrush(col_eq)
            bx = 10.0
            base_y = self.height() * 0.5 + 6.5
            for idx, speed in enumerate((1.0, 1.45, 0.85, 1.25)):
                h = 3.0 + 9.0 * (0.5 + 0.5 * math.sin(self._eq_phase * speed + idx * 1.35))
                p.drawRoundedRect(QRectF(bx + idx * 4.2, base_y - h, 2.6, h), 1.2, 1.2)
        if self._track_pct > 0.2:
            fill_w = max(4.0, (self.width() - 12.0) * (self._track_pct / 100.0))
            col = QColor(studio_theme.token("accent"))
            col.setAlpha(210 if self._playing else 130)
            p.setPen(Qt.NoPen)
            p.setBrush(col)
            p.drawRoundedRect(QRectF(6.0, self.height() - 3.0, fill_w, 2.2), 1.1, 1.1)
        ch = getattr(self, "_console_hover", None)
        if ch is not None and (ch.hover_t > 0.005 or ch.pressed or ch.focused):
            ch.paint(p, QRectF(self.rect()), radius=12.0)
        p.end()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            child = self.childAt(event.pos())
            if child not in (self.btn_play, self.btn_next):
                self.jump_requested.emit()
        super().mouseReleaseEvent(event)


def _normalize_wheel_step(step: int | None) -> int | None:
    if step is None:
        return None
    val = int(step)
    return val if val > 0 else None


def _effective_slider_wheel_step(slider: QSlider, wheel_step: int | None) -> int:
    if wheel_step is not None and wheel_step > 0:
        return int(wheel_step)
    return max(1, int(slider.singleStep()))


def _slider_value_for_pos(slider: QSlider, pos: QPoint | QPointF) -> int:
    """Map a local widget point onto the exact proportional QSlider value using groove/handle geometry."""
    lo, hi = int(slider.minimum()), int(slider.maximum())
    if hi <= lo:
        return lo
    opt = QStyleOptionSlider()
    slider.initStyleOption(opt)
    style = slider.style()
    groove = style.subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, slider)
    handle = style.subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, slider)
    if slider.orientation() == Qt.Horizontal:
        if groove.width() > max(2, handle.width()):
            span_min = float(groove.x()) + handle.width() / 2.0
            span_len = max(1, groove.width() - handle.width())
        else:
            span_min = 0.0
            span_len = max(1, slider.width() - 1)
        rel = max(0, min(span_len, int(round(float(pos.x()) - span_min))))
    else:
        if groove.height() > max(2, handle.height()):
            span_min = float(groove.y()) + handle.height() / 2.0
            span_len = max(1, groove.height() - handle.height())
        else:
            span_min = 0.0
            span_len = max(1, slider.height() - 1)
        rel = max(0, min(span_len, int(round(float(pos.y()) - span_min))))
    return int(QStyle.sliderValueFromPosition(lo, hi, rel, span_len, bool(opt.upsideDown)))


def _event_local_pos(event) -> QPointF:
    if hasattr(event, "position"):
        return QPointF(event.position())
    return QPointF(event.pos())


def _apply_click_jump_wheel(slider: QSlider, event, wheel_step: int | None) -> bool:
    if not slider.isEnabled() or slider.maximum() <= slider.minimum():
        event.ignore()
        return False
    ad = event.angleDelta()
    delta = ad.y() if ad.y() != 0 else ad.x()
    if delta == 0:
        pd = event.pixelDelta()
        delta = pd.y() if pd.y() != 0 else pd.x()
    if delta == 0:
        event.ignore()
        return False
    notches = int(delta / 120) if abs(delta) >= 120 else (1 if delta > 0 else -1)
    if slider.invertedControls():
        notches = -notches
    if hasattr(event, "inverted") and event.inverted():
        notches = -notches
    step = _effective_slider_wheel_step(slider, wheel_step)
    lo, hi = int(slider.minimum()), int(slider.maximum())
    target = max(lo, min(hi, int(slider.value()) + notches * step))
    if target != slider.sliderPosition():
        slider.setSliderPosition(target)
    if target != slider.value():
        slider.setValue(target)
    event.accept()
    return True


class _ClickJumpSliderFilter(QObject):
    """Idempotent event filter adding click-to-jump, live drag & wheel fine-step to any QSlider."""

    def __init__(self, slider: QSlider, *, wheel_step: int | None = None) -> None:
        super().__init__(slider)
        self._slider_ref = weakref.ref(slider)
        self._wheel_step: int | None = _normalize_wheel_step(wheel_step)
        self._press_dragging: bool = False

    @property
    def wheel_step(self) -> int | None:
        return self._wheel_step

    def set_wheel_step(self, step: int | None) -> None:
        self._wheel_step = _normalize_wheel_step(step)

    def _cancel_drag(self, slider: QSlider) -> None:
        if not self._press_dragging:
            return
        self._press_dragging = False
        if slider.isSliderDown():
            slider.setSliderDown(False)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        slider = self._slider_ref()
        if slider is None or obj is not slider or not _is_qt_valid(slider) or event is None:
            return False
        etype = event.type()
        if etype == QEvent.Type.MouseButtonPress:
            if (
                slider.isEnabled()
                and event.button() == Qt.LeftButton
                and slider.maximum() > slider.minimum()
            ):
                if slider.focusPolicy() & Qt.ClickFocus:
                    slider.setFocus(Qt.MouseFocusReason)
                val = _slider_value_for_pos(slider, _event_local_pos(event))
                prev_pos = slider.sliderPosition()
                self._press_dragging = True
                slider.setSliderDown(True)
                slider.setSliderPosition(val)
                if val == prev_pos:
                    slider.sliderMoved.emit(val)
                event.accept()
                return True
            return False
        if etype == QEvent.Type.MouseMove:
            if self._press_dragging:
                if not slider.isEnabled() or slider.maximum() <= slider.minimum():
                    self._cancel_drag(slider)
                    return False
                val = _slider_value_for_pos(slider, _event_local_pos(event))
                if val != slider.sliderPosition():
                    slider.setSliderPosition(val)
                event.accept()
                return True
            return False
        if etype == QEvent.Type.MouseButtonRelease:
            if self._press_dragging and event.button() == Qt.LeftButton:
                self._press_dragging = False
                if slider.isEnabled() and slider.maximum() > slider.minimum():
                    val = _slider_value_for_pos(slider, _event_local_pos(event))
                    if val != slider.sliderPosition():
                        slider.setSliderPosition(val)
                slider.setSliderDown(False)
                event.accept()
                return True
            return False
        if etype == QEvent.Type.Wheel:
            if not slider.isEnabled():
                return False
            return _apply_click_jump_wheel(slider, event, self._wheel_step)
        if etype == QEvent.Type.Hide:
            self._cancel_drag(slider)
            return False
        if etype == QEvent.Type.EnabledChange and not slider.isEnabled():
            self._cancel_drag(slider)
            return False
        return False


class ClickJumpSlider(QSlider):
    """Canonical zero-hex QSlider with direct click-to-jump, live dragging, wheel fine-step & full keyboard nav."""

    def __init__(
        self,
        orientation: Qt.Orientation | QWidget | None = Qt.Horizontal,
        parent: QWidget | None = None,
        *,
        wheel_step: int | None = None,
    ) -> None:
        if isinstance(orientation, QWidget):
            parent = orientation
            orientation = Qt.Horizontal
        elif orientation is None:
            orientation = Qt.Horizontal
        super().__init__(orientation, parent)
        self._wheel_step: int | None = _normalize_wheel_step(wheel_step)
        self._press_dragging: bool = False
        self.setProperty("_og_click_jump", True)
        self.setCursor(Qt.PointingHandCursor)

    @property
    def wheel_step(self) -> int | None:
        return self._wheel_step

    def set_wheel_step(self, step: int | None) -> None:
        self._wheel_step = _normalize_wheel_step(step)

    def effective_wheel_step(self) -> int:
        return _effective_slider_wheel_step(self, self._wheel_step)

    def value_for_position(self, pos: QPoint | QPointF) -> int:
        return _slider_value_for_pos(self, pos)

    def value_for_x(self, x: float) -> int:
        return _slider_value_for_pos(self, QPointF(float(x), float(self.height()) / 2.0))

    def _cancel_drag(self) -> None:
        if not self._press_dragging:
            return
        self._press_dragging = False
        if self.isSliderDown():
            self.setSliderDown(False)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if (
            self.isEnabled()
            and event.button() == Qt.LeftButton
            and self.maximum() > self.minimum()
        ):
            if self.focusPolicy() & Qt.ClickFocus:
                self.setFocus(Qt.MouseFocusReason)
            val = _slider_value_for_pos(self, _event_local_pos(event))
            prev_pos = self.sliderPosition()
            self._press_dragging = True
            self.setSliderDown(True)
            self.setSliderPosition(val)
            if val == prev_pos:
                self.sliderMoved.emit(val)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._press_dragging:
            if not self.isEnabled() or self.maximum() <= self.minimum():
                self._cancel_drag()
                super().mouseMoveEvent(event)
                return
            val = _slider_value_for_pos(self, _event_local_pos(event))
            if val != self.sliderPosition():
                self.setSliderPosition(val)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._press_dragging and event.button() == Qt.LeftButton:
            self._press_dragging = False
            if self.isEnabled() and self.maximum() > self.minimum():
                val = _slider_value_for_pos(self, _event_local_pos(event))
                if val != self.sliderPosition():
                    self.setSliderPosition(val)
            self.setSliderDown(False)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802
        _apply_click_jump_wheel(self, event, self._wheel_step)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._cancel_drag()
        super().hideEvent(event)

    def changeEvent(self, event) -> None:  # noqa: N802
        if event is not None and event.type() == QEvent.Type.EnabledChange and not self.isEnabled():
            self._cancel_drag()
        super().changeEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if not self.hasFocus() or not self.isEnabled():
            return
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        handle = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self)
        if handle.isEmpty():
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        ring = QColor(studio_theme.token("accent"))
        ring.setAlpha(150 if studio_theme.is_dark else 165)
        p.setPen(QPen(ring, 1.5))
        p.setBrush(Qt.NoBrush)
        bounds = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
        r = QRectF(handle).adjusted(-2.0, -2.0, 2.0, 2.0).intersected(bounds)
        if r.width() >= 4.0 and r.height() >= 4.0:
            rad = min(r.width(), r.height()) / 2.0
            p.drawRoundedRect(r, rad, rad)
        p.end()


def install_click_jump_behavior(
    slider: QSlider,
    *,
    wheel_step: int | None = None,
) -> QSlider:
    """Install direct click-to-jump, smooth drag & wheel fine-step onto any QSlider (idempotent)."""
    if not isinstance(slider, QSlider):
        raise TypeError(f"Expected QSlider instance, got {type(slider).__name__}")
    if isinstance(slider, ClickJumpSlider):
        if wheel_step is not None:
            slider.set_wheel_step(wheel_step)
        slider.setProperty("_og_click_jump", True)
        return slider
    existing = getattr(slider, "_og_click_jump_filter", None)
    if isinstance(existing, _ClickJumpSliderFilter) and _is_qt_valid(existing):
        if wheel_step is not None:
            existing.set_wheel_step(wheel_step)
        slider.setProperty("_og_click_jump", True)
        return slider
    flt = _ClickJumpSliderFilter(slider, wheel_step=wheel_step)
    slider.installEventFilter(flt)
    slider._og_click_jump_filter = flt
    slider.setProperty("_og_click_jump", True)
    slider.setCursor(Qt.PointingHandCursor)
    return slider


# Re-export Studio modal dialogs extracted to widgets_dialogs.py (Studio 9.0 P6)
from .widgets_dialogs import (  # noqa: E402, F401
    StudioAlertDialog,
    StudioConfirmDialog,
    StudioPromptDialog,
    _attach_studio_modal_body,
    studio_alert,
    studio_confirm,
    studio_prompt,
)

_LAZY_PALETTE_EXPORTS = frozenset({"GlobalCommandPalette", "_CommandListHost"})


def __getattr__(name: str):
    if name in _LAZY_PALETTE_EXPORTS:
        from . import widgets_palette as _widgets_palette

        val = getattr(_widgets_palette, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
