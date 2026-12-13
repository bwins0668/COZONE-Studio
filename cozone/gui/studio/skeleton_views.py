"""60fps theme-reactive pure-QPainter skeleton views, dual-wave streaming progress strip & safe layout retirement."""
from __future__ import annotations

import time
import weakref
from typing import Callable

from PySide6.QtCore import (
    QCoreApplication,
    QEasingCurve,
    QEvent,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QTimer,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import QApplication, QLayout, QSizePolicy, QWidget

from .motion import (
    MOTION_MICRO,
    MOTION_STANDARD,
    _ClockBinding,
    _qt_valid,
    animate_property,
    animate_variant,
    bind_frame_clock,
    lerp_color,
    motion_enabled,
    schedule_guarded_delay,
    stop_animations_for,
    window_frame_clock,
)
from .theme import studio_theme

SKELETON_PRESETS: tuple[str, ...] = (
    "poster_grid",
    "book_cards",
    "table_rows",
    "detail_drawer",
)

__all__ = [
    "SKELETON_PRESETS",
    "StudioSkeletonView",
    "WaveProgressStrip",
    "clear_layout_safely",
    "retire_layout_widget",
]


def _rel_luminance(col: QColor) -> float:
    def _lin(ch: float) -> float:
        return ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(col.redF()) + 0.7152 * _lin(col.greenF()) + 0.0722 * _lin(col.blueF())


def _wcag_contrast(fg: QColor, bg: QColor) -> float:
    l1, l2 = _rel_luminance(fg), _rel_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _contrast_color(fg: QColor, bg: QColor, *, min_ratio: float = 4.5, fallback: QColor | None = None) -> QColor:
    if fg.isValid() and bg.isValid() and _wcag_contrast(fg, bg) >= min_ratio:
        return fg
    if fallback is not None and fallback.isValid() and bg.isValid() and _wcag_contrast(fallback, bg) >= min_ratio:
        return fallback
    light = QColor(255, 255, 255)
    dark = QColor(9, 9, 11)
    if not bg.isValid():
        return fg if fg.isValid() else light
    return light if _wcag_contrast(light, bg) >= _wcag_contrast(dark, bg) else dark


def retire_layout_widget(widget: QWidget | None, layout: QLayout | None = None) -> None:
    """Safely retire a child widget from ``layout`` with zero orphan top-level OS popup windows.

    Order of operations:
    1. Stop active Studio animations/timers on ``widget`` and its subtree.
    2. Remove ``widget`` from ``layout`` (if supplied and still valid).
    3. Mark ``WA_DontShowOnScreen = True`` and call ``hide()`` on ``widget`` and any child widgets
       *before* detaching parent ownership, purging queued ``ShowWindowRequest`` events so Qt never
       promotes an unhidden in-flight child into a standalone top-level window.
    4. Detach from parent after hiding and schedule ``deleteLater()``.
    """
    if not _qt_valid(widget):
        return
    assert widget is not None
    stop_animations_for(widget, recursive=True)
    if layout is not None and _qt_valid(layout):
        try:
            layout.removeWidget(widget)
        except RuntimeError:
            pass

    show_req_type = int(getattr(QEvent.Type, "ShowWindowRequest", 73))
    targets: list[QWidget] = [widget]
    try:
        targets.extend(ch for ch in widget.findChildren(QWidget) if _qt_valid(ch))
    except RuntimeError:
        pass

    for w in targets:
        if not _qt_valid(w):
            continue
        try:
            w.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            w.hide()
            QCoreApplication.removePostedEvents(w, show_req_type)
        except RuntimeError:
            pass

    if _qt_valid(widget):
        try:
            if widget.parentWidget() is not None:
                widget.setParent(None)
            QCoreApplication.removePostedEvents(widget, show_req_type)
            widget.deleteLater()
        except RuntimeError:
            pass


def clear_layout_safely(layout: QLayout | None) -> None:
    """Drain all items, sub-layouts, and widgets from ``layout`` using :func:`retire_layout_widget`."""
    if layout is None or not _qt_valid(layout):
        return
    while True:
        try:
            if layout.count() <= 0:
                break
            item = layout.takeAt(0)
        except RuntimeError:
            break
        if item is None:
            continue
        w = item.widget()
        if w is not None:
            retire_layout_widget(w, None)
            continue
        sub_lay = item.layout()
        if sub_lay is not None and _qt_valid(sub_lay):
            clear_layout_safely(sub_lay)
            try:
                sub_lay.deleteLater()
            except RuntimeError:
                pass


class StudioSkeletonView(QWidget):
    """Pure-QPainter zero-pixmap shimmer skeleton supporting 4 layout presets & 4 themes (0% idle CPU)."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        preset: str = "poster_grid",
        count: int = 8,
        period_sec: float = 1.32,
    ) -> None:
        if preset not in SKELETON_PRESETS:
            raise ValueError(f"Unsupported skeleton preset {preset!r}; expected one of {SKELETON_PRESETS}")
        super().__init__(parent)
        self.setObjectName("studioSkeletonView")
        self.setAccessibleName("内容加载占位骨架")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._preset: str = preset
        self._count: int = max(1, int(count))
        self._period_sec: float = max(0.45, float(period_sec))
        self._phase: float = 0.0
        self._t0: float = time.perf_counter()
        self._clock_binding: _ClockBinding | None = None
        self._policy_unbind: Callable[[], None] | None = None

        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self_ref = weakref.ref(self)

        def _weak_timeout() -> None:
            view = self_ref()
            if view is not None and _qt_valid(view):
                view._on_timer_tick()

        self._timer.timeout.connect(_weak_timeout)
        self._unbind_theme = self._bind_theme()
        self._update_minimum_size()

    @property
    def preset(self) -> str:
        return self._preset

    def set_preset(self, preset: str) -> None:
        if preset not in SKELETON_PRESETS:
            raise ValueError(f"Unsupported skeleton preset {preset!r}; expected one of {SKELETON_PRESETS}")
        if preset != self._preset:
            self._preset = preset
            self._update_minimum_size()
            self.updateGeometry()
            self.update()

    @property
    def count(self) -> int:
        return self._count

    def set_count(self, count: int) -> None:
        nxt = max(1, int(count))
        if nxt != self._count:
            self._count = nxt
            self._update_minimum_size()
            self.updateGeometry()
            self.update()

    @property
    def timer(self) -> QTimer:
        return self._timer

    @property
    def is_animating(self) -> bool:
        tmr_on = bool(_qt_valid(self._timer) and self._timer.isActive())
        clk_on = bool(self._clock_binding is not None and self._clock_binding.active)
        return tmr_on or clk_on

    def _update_minimum_size(self) -> None:
        if self._preset == "poster_grid":
            self.setMinimumSize(220, 180)
        elif self._preset == "book_cards":
            self.setMinimumSize(240, 160)
        elif self._preset == "table_rows":
            self.setMinimumSize(240, 140)
        else:
            self.setMinimumSize(260, 220)

    def sizeHint(self) -> QSize:  # noqa: N802
        if self._preset == "poster_grid":
            return QSize(760, 460)
        if self._preset == "book_cards":
            return QSize(760, 420)
        if self._preset == "table_rows":
            return QSize(760, min(520, 44 + self._count * 50))
        return QSize(420, 520)

    def _bind_policy(self, clk) -> None:
        if self._policy_unbind is not None or clk is None:
            return
        policy = getattr(clk, "policy", None)
        sig = getattr(policy, "changed", None)
        if sig is None:
            return
        ref = weakref.ref(self)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            try:
                sig.disconnect(_on_policy)
            except (RuntimeError, TypeError):
                pass

        def _on_policy(*_args) -> None:
            view = ref()
            if view is None or not _qt_valid(view):
                _unbind()
                return
            try:
                view._sync_motion_state()
                view.update()
            except RuntimeError:
                _unbind()

        try:
            sig.connect(_on_policy)
            self._policy_unbind = _unbind
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _bind_theme(self) -> Callable[[], None]:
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
            view = ref()
            if view is None or not _qt_valid(view):
                _unbind()
                return
            try:
                view._sync_motion_state()
                view.update()
            except RuntimeError:
                _unbind()

        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass
        return _unbind

    def _stop_motion(self) -> None:
        if self._clock_binding is not None:
            self._clock_binding.set_active(False)
        if _qt_valid(self._timer) and self._timer.isActive():
            self._timer.stop()

    def _sync_motion_state(self) -> None:
        if not _qt_valid(self):
            return
        clk = window_frame_clock(self)
        if clk is not None:
            self._bind_policy(clk)
        if not self.isVisible() or not motion_enabled(self):
            self._stop_motion()
            return
        if clk is not None:
            if _qt_valid(self._timer) and self._timer.isActive():
                self._timer.stop()
            if self._clock_binding is None:
                self._clock_binding = bind_frame_clock(self, self._on_frame_tick)
            self._clock_binding.set_active(True)
        else:
            if self._clock_binding is not None:
                self._clock_binding.set_active(False)
            if _qt_valid(self._timer) and not self._timer.isActive():
                self._t0 = time.perf_counter() - self._phase * self._period_sec
                self._timer.start()

    def _on_timer_tick(self) -> None:
        if not _qt_valid(self) or not self.isVisible() or not motion_enabled(self):
            self._stop_motion()
            return
        self._phase = ((time.perf_counter() - self._t0) / self._period_sec) % 1.0
        self.update()

    def _on_frame_tick(self, now: float) -> None:
        if not _qt_valid(self) or not self.isVisible() or not motion_enabled(self):
            self._stop_motion()
            return
        self._phase = (now / self._period_sec) % 1.0
        self.update()

    def shutdown(self) -> None:
        self._stop_motion()
        binding = self._clock_binding
        self._clock_binding = None
        if binding is not None:
            try:
                binding.close()
            except Exception:
                pass
        pub = self._policy_unbind
        self._policy_unbind = None
        if callable(pub):
            pub()
        unbind = self._unbind_theme
        self._unbind_theme = None
        if callable(unbind):
            unbind()

    def event(self, ev) -> bool:  # noqa: N802
        if ev is not None:
            etype = ev.type()
            if etype == QEvent.Type.DeferredDelete:
                self.shutdown()
            elif etype == QEvent.Type.HideToParent:
                self._stop_motion()
        return super().event(ev)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_motion_state()
        self.update()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._stop_motion()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._stop_motion()
        super().closeEvent(event)

    def _theme_palette(self) -> tuple[QColor, QColor, QColor, QColor, QColor, QColor]:
        bg_col = studio_theme.color("bg")
        card_col = studio_theme.color("card")
        bone_col = studio_theme.color("card2")
        hover_col = studio_theme.color("hover")
        border_col = studio_theme.color("border")
        accent_col = studio_theme.color("accent")

        if studio_theme.is_dark:
            bone_soft = lerp_color(card_col, hover_col, 0.72)
            sheen_peak = lerp_color(studio_theme.color("text"), accent_col, 0.25)
            sheen_peak.setAlpha(34)
        else:
            bone_soft = lerp_color(bone_col, border_col, 0.32)
            sheen_peak = lerp_color(studio_theme.color("surface"), accent_col, 0.14)
            sheen_peak.setAlpha(138)
        return bg_col, card_col, bone_col, bone_soft, border_col, sheen_peak

    def _paint_bones(
        self,
        p: QPainter,
        bones: list[tuple[QRectF, float]],
        sweep_bounds: QRectF,
        bone_col: QColor,
        bone_soft: QColor,
        sheen_peak: QColor,
        animate: bool,
    ) -> None:
        if not bones:
            return
        p.setPen(Qt.PenStyle.NoPen)
        if not animate:
            # Static gentle tonal pulse in reduced-motion mode (zero timer wakeups)
            pulse_top = lerp_color(bone_col, sheen_peak, 0.18 if studio_theme.is_dark else 0.26)
            pulse_top.setAlpha(255)
            pulse_bot = QColor(bone_soft)
            pulse_bot.setAlpha(255)
            static_grad = QLinearGradient(sweep_bounds.left(), sweep_bounds.top(), sweep_bounds.right(), sweep_bounds.bottom())
            static_grad.setColorAt(0.0, pulse_top)
            static_grad.setColorAt(0.55, bone_col)
            static_grad.setColorAt(1.0, pulse_bot)
            p.setBrush(static_grad)
            for rect, rad in bones:
                p.drawRoundedRect(rect, rad, rad)
            return

        p.setBrush(bone_col)
        for rect, rad in bones:
            p.drawRoundedRect(rect, rad, rad)

        span = max(64.0, sweep_bounds.width() * 0.36)
        cx = sweep_bounds.left() - span * 0.65 + self._phase * (sweep_bounds.width() + span * 1.30)
        grad = QLinearGradient(cx - span, sweep_bounds.top(), cx + span, sweep_bounds.top() + span * 0.28)
        edge = QColor(sheen_peak)
        edge.setAlpha(0)
        mid = QColor(sheen_peak)
        mid.setAlpha(max(10, int(round(sheen_peak.alpha() * 0.52))))
        grad.setColorAt(0.0, edge)
        grad.setColorAt(0.28, mid)
        grad.setColorAt(0.50, sheen_peak)
        grad.setColorAt(0.72, mid)
        grad.setColorAt(1.0, edge)
        p.setBrush(grad)
        for rect, rad in bones:
            if rect.right() >= cx - span and rect.left() <= cx + span:
                p.drawRoundedRect(rect, rad, rad)

    def _paint_poster_grid(
        self,
        p: QPainter,
        w: float,
        h: float,
        card_col: QColor,
        bone_col: QColor,
        bone_soft: QColor,
        border_col: QColor,
        sheen_peak: QColor,
        animate: bool,
    ) -> None:
        pad = 12.0
        gap = 12.0
        avail_w = max(140.0, w - pad * 2.0)
        cols = max(1, min(6, int((avail_w + gap) // 162.0) or 1))
        if cols > self._count:
            cols = max(1, self._count)
        card_w = max(116.0, (avail_w - gap * (cols - 1)) / cols)
        poster_h = max(112.0, min(220.0, round(card_w * 1.34)))
        card_h = poster_h + 52.0

        drawn = 0
        row = 0
        while drawn < self._count:
            top_y = pad + row * (card_h + gap)
            if top_y + card_h * 0.60 > h and row > 0:
                break
            for col in range(cols):
                if drawn >= self._count:
                    break
                left_x = pad + col * (card_w + gap)
                card_r = QRectF(left_x, top_y, card_w, card_h)
                p.setBrush(card_col)
                p.setPen(QPen(border_col, 1.0))
                p.drawRoundedRect(card_r, 12.0, 12.0)

                inner_pad = 8.0
                poster_r = QRectF(left_x + inner_pad, top_y + inner_pad, card_w - inner_pad * 2.0, poster_h - inner_pad)
                t1_ratio = 0.82 - (drawn % 3) * 0.10
                t2_ratio = 0.48 + (drawn % 2) * 0.14
                t1_r = QRectF(poster_r.left(), poster_r.bottom() + 10.0, poster_r.width() * t1_ratio, 11.0)
                t2_r = QRectF(poster_r.left(), t1_r.bottom() + 7.0, poster_r.width() * t2_ratio, 8.5)
                bones: list[tuple[QRectF, float]] = [
                    (poster_r, 8.5),
                    (t1_r, 4.5),
                    (t2_r, 4.0),
                ]
                self._paint_bones(p, bones, card_r, bone_col, bone_soft, sheen_peak, animate)

                # Subtle badge accents inside poster frame
                badge_r = QRectF(poster_r.right() - 38.0, poster_r.top() + 7.0, 31.0, 14.0)
                p.setPen(Qt.PenStyle.NoPen)
                badge_col = QColor(card_col)
                badge_col.setAlpha(185 if studio_theme.is_dark else 210)
                p.setBrush(badge_col)
                p.drawRoundedRect(badge_r, 5.0, 5.0)
                drawn += 1
            row += 1

    def _paint_book_cards(
        self,
        p: QPainter,
        w: float,
        h: float,
        card_col: QColor,
        bone_col: QColor,
        bone_soft: QColor,
        border_col: QColor,
        sheen_peak: QColor,
        animate: bool,
    ) -> None:
        pad = 10.0
        gap = 10.0
        avail_w = max(200.0, w - pad * 2.0)
        cols = 3 if avail_w >= 960.0 else (2 if avail_w >= 500.0 else 1)
        cols = min(cols, max(1, self._count))
        card_w = (avail_w - gap * (cols - 1)) / cols
        card_h = 98.0

        drawn = 0
        row = 0
        while drawn < self._count:
            top_y = pad + row * (card_h + gap)
            if top_y + card_h > h - 4.0 and row > 0:
                break
            for col in range(cols):
                if drawn >= self._count:
                    break
                left_x = pad + col * (card_w + gap)
                card_r = QRectF(left_x, top_y, card_w, card_h)
                p.setBrush(card_col)
                p.setPen(QPen(border_col, 1.0))
                p.drawRoundedRect(card_r, 12.0, 12.0)

                cov_r = QRectF(left_x + 12.0, top_y + 12.0, 62.0, card_h - 24.0)
                tx = cov_r.right() + 13.0
                tw = max(72.0, card_r.right() - 14.0 - tx)
                title_r = QRectF(tx, top_y + 15.0, tw * (0.78 - (drawn % 3) * 0.09), 12.5)
                author_r = QRectF(tx, title_r.bottom() + 8.0, tw * (0.44 + (drawn % 2) * 0.12), 9.5)
                desc_r = QRectF(tx, author_r.bottom() + 9.0, tw * 0.90, 8.5)
                chip1_r = QRectF(tx, card_r.bottom() - 25.0, min(46.0, tw * 0.32), 14.0)
                chip2_r = QRectF(chip1_r.right() + 7.0, card_r.bottom() - 25.0, min(58.0, tw * 0.38), 14.0)
                bones: list[tuple[QRectF, float]] = [
                    (cov_r, 7.0),
                    (title_r, 5.0),
                    (author_r, 4.5),
                    (desc_r, 4.0),
                    (chip1_r, 6.0),
                    (chip2_r, 6.0),
                ]
                self._paint_bones(p, bones, card_r, bone_col, bone_soft, sheen_peak, animate)

                # Subtle book spine crease line
                p.setPen(QPen(border_col, 1.0))
                p.drawLine(QPointF(cov_r.left() + 7.0, cov_r.top() + 4.0), QPointF(cov_r.left() + 7.0, cov_r.bottom() - 4.0))
                drawn += 1
            row += 1

    def _paint_table_rows(
        self,
        p: QPainter,
        w: float,
        h: float,
        card_col: QColor,
        bone_col: QColor,
        bone_soft: QColor,
        border_col: QColor,
        sheen_peak: QColor,
        animate: bool,
    ) -> None:
        pad = 12.0
        avail_w = max(200.0, w - pad * 2.0)
        outer_r = QRectF(pad, pad, avail_w, max(84.0, h - pad * 2.0))
        p.setBrush(card_col)
        p.setPen(QPen(border_col, 1.0))
        p.drawRoundedRect(outer_r, 12.0, 12.0)

        # Header strip bones
        hdr_h = 34.0
        p.setPen(QPen(border_col, 1.0))
        p.drawLine(QPointF(outer_r.left() + 1.0, outer_r.top() + hdr_h), QPointF(outer_r.right() - 1.0, outer_r.top() + hdr_h))

        hdr_bones: list[tuple[QRectF, float]] = [
            (QRectF(outer_r.left() + 16.0, outer_r.top() + 12.0, 26.0, 9.0), 4.0),
            (QRectF(outer_r.left() + 58.0, outer_r.top() + 12.0, min(110.0, avail_w * 0.22), 9.0), 4.0),
        ]
        if avail_w >= 420.0:
            hdr_bones.append((QRectF(outer_r.right() - 196.0, outer_r.top() + 12.0, 56.0, 9.0), 4.0))
        hdr_bones.append((QRectF(outer_r.right() - 88.0, outer_r.top() + 12.0, 64.0, 9.0), 4.0))
        self._paint_bones(p, hdr_bones, QRectF(outer_r.left(), outer_r.top(), avail_w, hdr_h), bone_soft, bone_col, sheen_peak, animate)

        row_h = 48.0
        y = outer_r.top() + hdr_h + 4.0
        for idx in range(self._count):
            if y + row_h > outer_r.bottom() - 4.0 and idx > 0:
                break
            row_r = QRectF(outer_r.left() + 8.0, y, avail_w - 16.0, row_h - 4.0)
            if idx % 2 == 1:
                alt_col = QColor(bone_soft)
                alt_col.setAlpha(46 if studio_theme.is_dark else 70)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(alt_col)
                p.drawRoundedRect(row_r, 8.0, 8.0)

            av_r = QRectF(row_r.left() + 8.0, row_r.center().y() - 13.0, 26.0, 26.0)
            right_reserve = 210.0 if avail_w >= 460.0 else 96.0
            main_span = max(70.0, row_r.width() - 52.0 - right_reserve)
            t1_r = QRectF(av_r.right() + 12.0, row_r.top() + 8.0, main_span * (0.74 - (idx % 3) * 0.11), 11.0)
            t2_r = QRectF(av_r.right() + 12.0, t1_r.bottom() + 6.0, main_span * (0.44 + (idx % 2) * 0.14), 8.5)
            row_bones: list[tuple[QRectF, float]] = [
                (av_r, 7.0),
                (t1_r, 4.5),
                (t2_r, 4.0),
            ]
            if avail_w >= 460.0:
                src_pill = QRectF(row_r.right() - 190.0, row_r.center().y() - 8.5, 58.0, 17.0)
                size_bar = QRectF(row_r.right() - 118.0, row_r.center().y() - 5.0, 34.0, 10.0)
                row_bones.extend([(src_pill, 7.5), (size_bar, 4.5)])
            act_pill = QRectF(row_r.right() - 68.0, row_r.center().y() - 10.5, 56.0, 21.0)
            row_bones.append((act_pill, 8.5))
            self._paint_bones(p, row_bones, row_r, bone_col, bone_soft, sheen_peak, animate)
            y += row_h

    def _paint_detail_drawer(
        self,
        p: QPainter,
        w: float,
        h: float,
        card_col: QColor,
        bone_col: QColor,
        bone_soft: QColor,
        border_col: QColor,
        sheen_peak: QColor,
        animate: bool,
    ) -> None:
        pad = 12.0
        avail_w = max(220.0, w - pad * 2.0)
        panel_r = QRectF(pad, pad, avail_w, max(180.0, h - pad * 2.0))
        p.setBrush(card_col)
        p.setPen(QPen(border_col, 1.0))
        p.drawRoundedRect(panel_r, 14.0, 14.0)

        ix = panel_r.left() + 16.0
        iy = panel_r.top() + 16.0
        iw = max(180.0, panel_r.width() - 32.0)

        # 1. Hero cover + headline + CTA capsules
        cov_w = 96.0 if iw < 380.0 else 112.0
        cov_h = round(cov_w * 1.32)
        cov_r = QRectF(ix, iy, cov_w, cov_h)
        hx = cov_r.right() + 16.0
        hw = max(80.0, panel_r.right() - 16.0 - hx)
        eyebrow_r = QRectF(hx, iy + 4.0, min(72.0, hw * 0.42), 13.0)
        title_r = QRectF(hx, eyebrow_r.bottom() + 10.0, hw * 0.86, 16.0)
        sub_r = QRectF(hx, title_r.bottom() + 9.0, hw * 0.62, 11.0)
        meta_r = QRectF(hx, sub_r.bottom() + 9.0, hw * 0.48, 10.0)
        cta1_w = min(98.0, hw * 0.46)
        cta2_w = min(84.0, hw * 0.38)
        cta1_r = QRectF(hx, cov_r.bottom() - 28.0, cta1_w, 26.0)
        cta2_r = QRectF(cta1_r.right() + 9.0, cov_r.bottom() - 28.0, cta2_w, 26.0)

        bones: list[tuple[QRectF, float]] = [
            (cov_r, 10.0),
            (eyebrow_r, 5.5),
            (title_r, 6.0),
            (sub_r, 4.5),
            (meta_r, 4.5),
            (cta1_r, 8.5),
            (cta2_r, 8.5),
        ]

        # 2. Metric trio tiles
        cur_y = cov_r.bottom() + 16.0
        if cur_y + 52.0 < panel_r.bottom() - 16.0:
            tile_gap = 10.0
            tile_w = (iw - tile_gap * 2.0) / 3.0
            for t_i in range(3):
                tr = QRectF(ix + t_i * (tile_w + tile_gap), cur_y, tile_w, 46.0)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(border_col, 1.0))
                p.drawRoundedRect(tr, 9.0, 9.0)
                bones.append((QRectF(tr.left() + 10.0, tr.top() + 9.0, tile_w * 0.45, 8.5), 4.0))
                bones.append((QRectF(tr.left() + 10.0, tr.top() + 24.0, tile_w * 0.68, 11.5), 4.5))
            cur_y += 60.0

        # 3. Synopsis lines
        for ln_i, ratio in enumerate((0.94, 0.88, 0.64)):
            if cur_y + 14.0 >= panel_r.bottom() - 14.0:
                break
            bones.append((QRectF(ix, cur_y, iw * ratio, 9.5), 4.5))
            cur_y += 16.0

        # 4. Episode / chapter item list
        cur_y += 6.0
        sub_rows = max(1, min(self._count, 5))
        for r_i in range(sub_rows):
            if cur_y + 34.0 > panel_r.bottom() - 12.0:
                break
            rr = QRectF(ix, cur_y, iw, 30.0)
            idx_pill = QRectF(rr.left(), rr.center().y() - 9.0, 34.0, 18.0)
            ep_bar = QRectF(idx_pill.right() + 10.0, rr.center().y() - 5.0, max(60.0, (iw - 114.0) * (0.76 - (r_i % 3) * 0.12)), 10.0)
            ep_act = QRectF(rr.right() - 52.0, rr.center().y() - 9.0, 52.0, 18.0)
            bones.extend([(idx_pill, 6.0), (ep_bar, 4.5), (ep_act, 7.0)])
            cur_y += 35.0

        self._paint_bones(p, bones, panel_r, bone_col, bone_soft, sheen_peak, animate)

    def paintEvent(self, event) -> None:  # noqa: N802
        if not _qt_valid(self):
            return
        animate = motion_enabled(self)
        if not animate:
            self._stop_motion()
        w = float(self.width())
        h = float(self.height())
        if w < 48.0 or h < 36.0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        bg_col, card_col, bone_col, bone_soft, border_col, sheen_peak = self._theme_palette()
        p.fillRect(self.rect(), bg_col)

        if self._preset == "poster_grid":
            self._paint_poster_grid(p, w, h, card_col, bone_col, bone_soft, border_col, sheen_peak, animate)
        elif self._preset == "book_cards":
            self._paint_book_cards(p, w, h, card_col, bone_col, bone_soft, border_col, sheen_peak, animate)
        elif self._preset == "table_rows":
            self._paint_table_rows(p, w, h, card_col, bone_col, bone_soft, border_col, sheen_peak, animate)
        else:
            self._paint_detail_drawer(p, w, h, card_col, bone_col, bone_soft, border_col, sheen_peak, animate)
        p.end()


class WaveProgressStrip(QWidget):
    """2px top streaming shimmer progress line + optional compact status capsule with smooth auto-collapse."""

    LINE_HEIGHT: int = 2

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        show_capsule: bool = True,
        auto_collapse_ms: int = 380,
        period_sec: float = 1.15,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("studioWaveProgressStrip")
        self.setAccessibleName("流式检索进度条")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        self._show_capsule: bool = bool(show_capsule)
        self._auto_collapse_ms: int = max(0, int(auto_collapse_ms))
        self._period_sec: float = max(0.4, float(period_sec))

        self._responded: int = 0
        self._total: int = 0
        self._found: int = 0
        self._elapsed_ms: float = 0.0
        self._status_text: str = ""
        self._phase_state: str = "idle"
        self._target_ratio: float = 0.0
        self._display_ratio: float = 0.0
        self._shimmer_phase: float = 0.0
        self._t0: float = time.perf_counter()
        self._collapsing: bool = False

        self._clock_binding: _ClockBinding | None = None
        self._policy_unbind: Callable[[], None] | None = None
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self_ref = weakref.ref(self)

        def _weak_tick() -> None:
            strip = self_ref()
            if strip is not None and _qt_valid(strip):
                strip._on_timer_tick()

        self._timer.timeout.connect(_weak_tick)
        self._unbind_theme = self._bind_theme()
        self.setMaximumHeight(0)
        self.hide()

    @property
    def timer(self) -> QTimer:
        return self._timer

    @property
    def is_animating(self) -> bool:
        tmr_on = bool(_qt_valid(self._timer) and self._timer.isActive())
        clk_on = bool(self._clock_binding is not None and self._clock_binding.active)
        return tmr_on or clk_on

    @property
    def show_capsule(self) -> bool:
        return self._show_capsule

    def set_capsule_visible(self, visible: bool) -> None:
        want = bool(visible)
        if want == self._show_capsule:
            return
        self._show_capsule = want
        if self.isVisible() and not self._collapsing:
            th = self._expanded_height()
            self.setMinimumHeight(th)
            self.setMaximumHeight(th)
        self.updateGeometry()
        self.update()

    @property
    def status_text(self) -> str:
        return self._status_text

    @property
    def phase_state(self) -> str:
        return self._phase_state

    @property
    def progress_ratio(self) -> float:
        return self._display_ratio

    @property
    def responded(self) -> int:
        return self._responded

    @property
    def total(self) -> int:
        return self._total

    @property
    def found(self) -> int:
        return self._found

    @property
    def elapsed_ms(self) -> float:
        return self._elapsed_ms

    def _capsule_font(self) -> QFont:
        app = QApplication.instance()
        base = QFont(app.font()) if isinstance(app, QApplication) else QFont(self.font())
        pt = base.pointSizeF() if base.pointSizeF() > 0 else 9.5
        base.setPointSizeF(round(max(8.2, pt * 0.88), 2))
        return base

    def _expanded_height(self) -> int:
        if not self._show_capsule:
            return self.LINE_HEIGHT
        fm = QFontMetrics(self._capsule_font())
        text_h = max(fm.height(), fm.boundingRect("首波已出 · 已响应 6/32 源 (0.58s)").height())
        capsule_h = max(20, text_h + 6)
        return self.LINE_HEIGHT + 4 + capsule_h + 2

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(480, self._expanded_height())

    @staticmethod
    def _format_status(responded: int, total: int, found: int, elapsed_ms: float, *, completed: bool) -> str:
        src_part = f"{responded}/{total} 源" if total > 0 else f"{responded} 源"
        time_part = f" ({elapsed_ms / 1000.0:.2f}s)" if elapsed_ms > 0.0 else ""
        if completed:
            head = f"检索完成 · 已响应 {src_part}{time_part}"
            return f"{head} · {found} 条" if found > 0 else head
        if found > 0:
            return f"首波已出 · 已响应 {src_part}{time_part}"
        return f"正在检索 · 已响应 {src_part}{time_part}"

    def set_wave_progress(
        self,
        responded: int,
        total: int,
        found: int,
        elapsed_ms: int | float = 0,
    ) -> None:
        """Update dual-wave streaming progress, reveal strip, and smoothly collapse once all sources respond."""
        if not _qt_valid(self):
            return
        tot = max(0, int(total))
        resp = max(0, min(int(responded), tot) if tot > 0 else int(responded))
        fnd = max(0, int(found))
        ms = max(0.0, float(elapsed_ms or 0.0))
        completed = tot > 0 and resp >= tot

        self._responded = resp
        self._total = tot
        self._found = fnd
        self._elapsed_ms = ms
        self._collapsing = False

        # Cancel any pending auto-collapse timer/animation when a fresh progress update arrives
        stop_animations_for(self, recursive=False)

        if completed:
            self._phase_state = "completed"
            target_r = 1.0
        elif fnd > 0:
            self._phase_state = "first_wave"
            target_r = max(0.12, (resp / tot) if tot > 0 else 0.35)
        else:
            self._phase_state = "searching"
            target_r = max(0.06, (resp / tot) if tot > 0 else 0.14)

        self._target_ratio = max(0.0, min(1.0, float(target_r)))
        self._status_text = self._format_status(resp, tot, fnd, ms, completed=completed)

        target_h = self._expanded_height()
        self.setMinimumHeight(target_h)
        self.setMaximumHeight(target_h)
        if not self.isVisible():
            self.show()

        if motion_enabled(self):
            start_r = self._display_ratio

            def _on_ratio(val) -> None:
                if _qt_valid(self):
                    self._display_ratio = max(0.0, min(1.0, float(val)))
                    self.update()

            animate_variant(
                self,
                "wave_ratio",
                start_r,
                self._target_ratio,
                _on_ratio,
                duration=MOTION_MICRO,
                curve=QEasingCurve.Type.OutCubic,
            )
        else:
            self._display_ratio = self._target_ratio

        if completed:
            self._stop_motion()
            self.update()
            if self._auto_collapse_ms > 0 and motion_enabled(self):
                schedule_guarded_delay(
                    self,
                    self._auto_collapse_ms,
                    lambda: self.collapse(animate=True),
                    key="wave_auto_collapse",
                )
            elif self._auto_collapse_ms == 0:
                self.collapse(animate=False)
            else:
                # Headless / reduced-motion deterministic auto-collapse timer without intermediate frames
                schedule_guarded_delay(
                    self,
                    self._auto_collapse_ms,
                    lambda: self.collapse(animate=False),
                    key="wave_auto_collapse",
                    snap_in_reduced=False,
                )
        else:
            self._sync_motion_state()
            self.update()

    def collapse(self, *, animate: bool = True) -> None:
        """Smoothly collapse the strip to 0px height and hide (0% idle CPU)."""
        if not _qt_valid(self):
            return
        self._stop_motion()
        if not self.isVisible():
            self._collapsing = False
            self.setMinimumHeight(0)
            self.setMaximumHeight(0)
            return
        self._collapsing = True
        self.setMinimumHeight(0)
        cur_h = max(self.LINE_HEIGHT, self.height() or self._expanded_height())

        if not animate or not motion_enabled(self):
            self._collapsing = False
            self.setMaximumHeight(0)
            self.hide()
            return

        def _done() -> None:
            if not _qt_valid(self):
                return
            self._collapsing = False
            self.setMaximumHeight(0)
            self.hide()

        animate_property(
            self,
            b"maximumHeight",
            cur_h,
            0,
            duration=MOTION_STANDARD,
            curve=QEasingCurve.Type.OutCubic,
            on_finished=_done,
        )

    def reset(self) -> None:
        """Immediately clear state, halt timers, and hide without animation."""
        if not _qt_valid(self):
            return
        stop_animations_for(self, recursive=False)
        self._stop_motion()
        self._responded = 0
        self._total = 0
        self._found = 0
        self._elapsed_ms = 0.0
        self._status_text = ""
        self._phase_state = "idle"
        self._target_ratio = 0.0
        self._display_ratio = 0.0
        self._collapsing = False
        self.setMinimumHeight(0)
        self.setMaximumHeight(0)
        self.hide()

    def _bind_policy(self, clk) -> None:
        if self._policy_unbind is not None or clk is None:
            return
        policy = getattr(clk, "policy", None)
        sig = getattr(policy, "changed", None)
        if sig is None:
            return
        ref = weakref.ref(self)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            try:
                sig.disconnect(_on_policy)
            except (RuntimeError, TypeError):
                pass

        def _on_policy(*_args) -> None:
            strip = ref()
            if strip is None or not _qt_valid(strip):
                _unbind()
                return
            try:
                strip._sync_motion_state()
                strip.update()
            except RuntimeError:
                _unbind()

        try:
            sig.connect(_on_policy)
            self._policy_unbind = _unbind
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _bind_theme(self) -> Callable[[], None]:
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
            strip = ref()
            if strip is None or not _qt_valid(strip):
                _unbind()
                return
            try:
                if strip.isVisible() and not strip._collapsing:
                    th = strip._expanded_height()
                    strip.setMinimumHeight(th)
                    strip.setMaximumHeight(th)
                strip._sync_motion_state()
                strip.update()
            except RuntimeError:
                _unbind()

        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass
        return _unbind

    def _stop_motion(self) -> None:
        if self._clock_binding is not None:
            self._clock_binding.set_active(False)
        if _qt_valid(self._timer) and self._timer.isActive():
            self._timer.stop()

    def _sync_motion_state(self) -> None:
        if not _qt_valid(self):
            return
        clk = window_frame_clock(self)
        if clk is not None:
            self._bind_policy(clk)
        if (
            not self.isVisible()
            or self._collapsing
            or self._phase_state in ("idle", "completed")
            or not motion_enabled(self)
        ):
            self._stop_motion()
            return
        if clk is not None:
            if _qt_valid(self._timer) and self._timer.isActive():
                self._timer.stop()
            if self._clock_binding is None:
                self._clock_binding = bind_frame_clock(self, self._on_frame_tick)
            self._clock_binding.set_active(True)
        else:
            if self._clock_binding is not None:
                self._clock_binding.set_active(False)
            if _qt_valid(self._timer) and not self._timer.isActive():
                self._t0 = time.perf_counter() - self._shimmer_phase * self._period_sec
                self._timer.start()

    def _on_timer_tick(self) -> None:
        if (
            not _qt_valid(self)
            or not self.isVisible()
            or self._phase_state in ("idle", "completed")
            or not motion_enabled(self)
        ):
            self._stop_motion()
            return
        self._shimmer_phase = ((time.perf_counter() - self._t0) / self._period_sec) % 1.0
        self.update()

    def _on_frame_tick(self, now: float) -> None:
        if (
            not _qt_valid(self)
            or not self.isVisible()
            or self._phase_state in ("idle", "completed")
            or not motion_enabled(self)
        ):
            self._stop_motion()
            return
        self._shimmer_phase = (now / self._period_sec) % 1.0
        self.update()

    def shutdown(self) -> None:
        stop_animations_for(self, recursive=False)
        self._stop_motion()
        binding = self._clock_binding
        self._clock_binding = None
        if binding is not None:
            try:
                binding.close()
            except Exception:
                pass
        pub = self._policy_unbind
        self._policy_unbind = None
        if callable(pub):
            pub()
        unbind = self._unbind_theme
        self._unbind_theme = None
        if callable(unbind):
            unbind()

    def event(self, ev) -> bool:  # noqa: N802
        if ev is not None:
            etype = ev.type()
            if etype == QEvent.Type.DeferredDelete:
                self.shutdown()
            elif etype == QEvent.Type.HideToParent:
                self._stop_motion()
        return super().event(ev)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_motion_state()
        self.update()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._stop_motion()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._stop_motion()
        super().closeEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        if not _qt_valid(self):
            return
        w = float(self.width())
        h = float(self.height())
        if w <= 2.0 or h < 1.0:
            return

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        accent = studio_theme.color("accent")
        line_h = float(min(h, float(self.LINE_HEIGHT)))
        line_rect = QRectF(0.0, 0.0, w, line_h)

        # 1. 2px top streaming progress line
        track = QColor(accent)
        track.setAlpha(30 if studio_theme.is_dark else 24)
        p.setPen(Qt.PenStyle.NoPen)
        p.fillRect(line_rect, track)

        fill_w = max(0.0, min(w, w * max(0.04, self._display_ratio)))
        if fill_w > 0.5:
            fill_rect = QRectF(0.0, 0.0, fill_w, line_h)
            base_bar = QColor(accent)
            base_bar.setAlpha(210 if studio_theme.is_dark else 200)
            p.fillRect(fill_rect, base_bar)

            if motion_enabled(self) and self._phase_state not in ("idle", "completed"):
                crest_span = max(36.0, fill_w * 0.42)
                cx = -crest_span * 0.5 + self._shimmer_phase * (fill_w + crest_span)
                grad = QLinearGradient(cx - crest_span * 0.5, 0.0, cx + crest_span * 0.5, 0.0)
                c0 = QColor(accent)
                c0.setAlpha(0)
                c1 = studio_theme.color("text") if studio_theme.is_dark else studio_theme.color("surface")
                c1 = lerp_color(accent, c1, 0.45)
                c1.setAlpha(245)
                grad.setColorAt(0.0, c0)
                grad.setColorAt(0.5, c1)
                grad.setColorAt(1.0, c0)
                clip = QPainterPath()
                clip.addRect(fill_rect)
                p.save()
                p.setClipPath(clip)
                p.fillRect(fill_rect, grad)
                p.restore()

        # 2. Optional compact status capsule
        if self._show_capsule and self._status_text and h >= self.LINE_HEIGHT + 14.0:
            font = self._capsule_font()
            p.setFont(font)
            fm = QFontMetrics(font)
            cap_bg = studio_theme.color("card2")
            cap_border = studio_theme.color("border")
            raw_fg = studio_theme.color("text" if self._phase_state == "first_wave" else "muted")
            cap_fg = _contrast_color(raw_fg, cap_bg, min_ratio=4.5, fallback=studio_theme.color("text"))

            text_w = float(fm.horizontalAdvance(self._status_text))
            cap_h = min(h - float(self.LINE_HEIGHT) - 4.0, float(max(18, fm.height() + 6)))
            cap_w = min(w - 8.0, text_w + 28.0)
            cap_y = float(self.LINE_HEIGHT) + 3.0
            cap_rect = QRectF(4.0, cap_y, max(48.0, cap_w), cap_h)
            rad = cap_h * 0.5

            p.setBrush(cap_bg)
            p.setPen(QPen(cap_border, 1.0))
            p.drawRoundedRect(cap_rect, rad, rad)

            dot_col = studio_theme.color("ok" if self._phase_state == "completed" else "accent")
            dot_r = QRectF(cap_rect.left() + 8.5, cap_rect.center().y() - 3.0, 6.0, 6.0)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(dot_col)
            p.drawEllipse(dot_r)

            txt_rect = QRectF(dot_r.right() + 6.0, cap_rect.top(), max(16.0, cap_rect.right() - dot_r.right() - 12.0), cap_h)
            elided = fm.elidedText(self._status_text, Qt.TextElideMode.ElideRight, int(txt_rect.width()))
            p.setPen(cap_fg)
            p.drawText(txt_rect, int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft), elided)

        p.end()
