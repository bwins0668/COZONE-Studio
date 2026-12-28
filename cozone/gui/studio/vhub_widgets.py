"""Reusable UI primitives for the 聚合视频 (vhub) portal section (v0.95).

Components:
* :class:`VhubSourceBar` — single-row horizontal scrollable active source bar
  with spring-driven active capsule, smooth wheel horizontal scroll, subtle
  overflow edge fades, latency badges, and pinned 「源管理」 trigger.
* :class:`VhubSourceDrawer` — source management dialog (enable/disable toggles,
  concurrent off-thread latency probe, collapsible archived legacy section with
  revival binding, and custom MacCMS VOD JSON / public web URL form).
* :class:`VhubCardModel`, :class:`VhubCardDelegate`, :class:`VhubCardView` —
  responsive 16:9 HiDPI supersampled anti-burr video card wall with 150ms cover
  fade-in, hover micro-lift + hairline glow, bottom scrim/duration/badge pills,
  QTextLayout 2-line titles, and in-place cancellable stream resolving state.
* :class:`VhubGridSkeleton` — 16:9 loading grid skeleton bound to FrameClock
  strictly while visible (0% idle CPU when hidden or settled).

Zero top-level QtWebEngine imports — 100% Lite-safe.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Sequence
import logging
import math
import os
import threading
import time
from typing import Any
import weakref

from PySide6.QtCore import (
    QAbstractListModel,
    QCoreApplication,
    QEvent,
    QModelIndex,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QUrl,
    SIGNAL,
    Signal,
)
import shiboken6
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QFontMetricsF,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QTextLayout,
    QTextOption,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..qthreads import FnWorker, disconnect_all, release
from .motion import (
    PhysicsSpring,
    bind_frame_clock,
    lerp_color,
    motion_enabled,
    scaled_duration,
)
from .theme import mono_font, studio_theme
from .section_kit import ElidedLabel
from .vhub_browser import _ensure_wcag_contrast, _is_valid_qobject, redact_log_text
from .widgets import StudioCard, _bind_theme_changed, apply_studio_chrome

try:
    from .section_kit import safe_disconnect as _safe_disconnect
except ImportError:  # fallback before canonical section_kit safe_disconnect is present
    from .vhub_browser import _safe_disconnect

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- shared grid metrics

_CARD_MIN_W = 260
_CARD_MAX_W = 340
_CARD_IDEAL_W = 296
_CELL_PAD_X = 6   # 12px horizontal gutter between cards
_CELL_PAD_TOP = 6  # includes room for -2px hover micro-lift without clipping
_CELL_PAD_BOT = 8
_COVER_RADIUS = 10.0

#: Dwell time before muted in-place hover preview activates on a video card.
HOVER_PREVIEW_DELAY_MS = 450

_UNSET = object()


def compute_vhub_grid_metrics(
    viewport_width: int,
    font_metrics: QFontMetricsF | QFontMetrics | None = None,
) -> tuple[int, int, int, int, int, int]:
    """Return ``(cols, card_w, cover_h, footer_h, cell_w, cell_h)`` for a 16:9 responsive grid.

    Columns span the viewport evenly without ragged right gaps; ``cover_h`` is
    strictly 16:9 and ``footer_h`` always fits 2 lines of CJK+Latin text plus
    descent padding at 100%..200% DPI.
    """
    avail = max(240, int(viewport_width) - 8)
    min_cell = _CARD_MIN_W + _CELL_PAD_X * 2
    max_cell = _CARD_MAX_W + _CELL_PAD_X * 2
    ideal_cell = _CARD_IDEAL_W + _CELL_PAD_X * 2

    cols = max(1, int(round(avail / float(ideal_cell))))
    while cols > 1 and (avail // cols) < min_cell:
        cols -= 1
    while (avail // cols) > max_cell and (avail // (cols + 1)) >= min_cell:
        cols += 1

    cell_w = max(216, avail // cols)
    card_w = max(204, cell_w - _CELL_PAD_X * 2)
    cover_h = max(114, int(round(card_w * 9.0 / 16.0)))

    if font_metrics is not None:
        line_h = float(font_metrics.lineSpacing())
        descent = float(font_metrics.descent())
        footer_h = max(56, int(math.ceil(line_h * 2.0 + descent + 18.0)))
    else:
        footer_h = 58

    card_h = cover_h + footer_h
    cell_h = card_h + _CELL_PAD_TOP + _CELL_PAD_BOT
    return cols, card_w, cover_h, footer_h, cell_w, cell_h


def _is_archived_entry(entry: Any) -> bool:
    kind = str(getattr(entry, "kind", "") or "").strip().lower()
    return kind in ("archived", "archived_legacy", "legacy", "off")


def _is_custom_entry(entry: Any) -> bool:
    kind = str(getattr(entry, "kind", "") or "").strip().lower()
    key = str(getattr(entry, "key", "") or "").strip().lower()
    return kind.startswith("custom") or key.startswith("custom_")


def _kind_badge_label(entry: Any) -> str:
    kind = str(getattr(entry, "kind", "") or "").strip().lower()
    entry_url = str(getattr(entry, "entry_url", "") or "").strip().lower()
    is_xml = "/at/xml" in entry_url or entry_url.endswith(".xml")
    if _is_custom_entry(entry):
        if "maccms" in kind or "json" in kind or "xml" in kind or "vod" in kind:
            return "自定义 XML" if is_xml else "自定义 JSON"
        return "自定义网页"
    if "maccms" in kind or "json" in kind or "xml" in kind or "vod" in kind:
        return "直连 XML" if is_xml else "直连 JSON"
    if getattr(entry, "requires_webengine", False) or "webengine" in kind:
        return "动态页"
    if _is_archived_entry(entry):
        return "归档"
    return "直连网页"


def _latency_color(ok: bool, ms: int | None, *, bg: QColor | None = None) -> QColor:
    bg_col = bg if bg is not None else studio_theme.color("input")
    if not ok or ms is None or ms < 0:
        raw = studio_theme.color("err")
    elif ms < 400:
        raw = studio_theme.color("ok")
    elif ms < 2500:
        raw = studio_theme.color("warn")
    else:
        raw = studio_theme.color("muted")
    return _ensure_wcag_contrast(raw, bg_col, 4.5)


def _pill_text_color(*, checked: bool, hovered: bool, bg: QColor | None = None) -> QColor:
    if bg is None:
        if checked:
            bg = studio_theme.color("card2" if studio_theme.is_dark else "card")
        else:
            bg = studio_theme.color("hover" if hovered else "input")
    raw = studio_theme.color("text" if (checked or hovered) else "muted")
    return _ensure_wcag_contrast(raw, bg, 4.5)


def _scrim_colors() -> tuple[QColor, QColor, QColor, QColor]:
    """Return ``(scrim_bg, strong_scrim_bg, fg_primary, fg_warm)`` derived strictly from studio_theme."""
    ink = studio_theme.color("bg") if studio_theme.is_dark else studio_theme.color("text")
    fg_base = studio_theme.color("text") if studio_theme.is_dark else studio_theme.color("surface")
    fg = _ensure_wcag_contrast(fg_base, ink, 7.0)
    warm_mix = (
        lerp_color(fg, studio_theme.color("warn"), 0.30)
        if studio_theme.is_dark
        else lerp_color(fg, studio_theme.color("card2"), 0.25)
    )
    warm = _ensure_wcag_contrast(warm_mix, ink, 7.0)
    scrim = QColor(ink.red(), ink.green(), ink.blue(), 184)
    strong = QColor(ink.red(), ink.green(), ink.blue(), 202)
    return scrim, strong, fg, warm


def _latency_role(ok: bool, ms: int | None) -> str:
    if not ok or ms is None or ms < 0:
        return "err"
    if ms < 400:
        return "ok"
    if ms < 2500:
        return "warn"
    return "muted"


# --------------------------------------------------------------------------- VhubSourceBar


class _SourcePillButton(QPushButton):
    """Uniform 32px pill button painted cleanly over VhubSourceBar's gliding active capsule."""

    PILL_HEIGHT = 32
    PAD_X = 13

    def __init__(self, key: str, title: str, parent: QWidget | None = None):
        super().__init__(title, parent)
        self.source_key = key
        self._latency_ok: bool | None = None
        self._latency_ms: int | None = None
        self._hovered = False
        self.setObjectName(f"vhubSrc_{key}")
        self.setCheckable(True)
        self.setAutoDefault(False)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(self.PILL_HEIGHT)
        self.setAccessibleName(title)
        self.setAttribute(Qt.WA_Hover, True)
        self.setStyleSheet("QPushButton { background: transparent; border: none; padding: 0px; }")

    def set_latency(self, ok: bool, ms: int | None) -> None:
        self._latency_ok = bool(ok)
        self._latency_ms = int(ms) if (ok and ms is not None and ms >= 0) else None
        self.updateGeometry()
        self.update()

    def _latency_text(self) -> str:
        if self._latency_ok is None:
            return ""
        if self._latency_ok and self._latency_ms is not None:
            return f"{self._latency_ms}ms"
        return "超时"

    def preferred_width(self) -> int:
        f = QFont(self.font())
        f.setWeight(QFont.Weight.DemiBold)
        fm = QFontMetricsF(f)
        tw = math.ceil(fm.horizontalAdvance(self.text()))
        extra = 0
        lat = self._latency_text()
        if lat:
            mf = mono_font(7.8, bold=True)
            mfm = QFontMetricsF(mf)
            extra = 6 + 6 + 4 + math.ceil(mfm.horizontalAdvance(lat))
        return max(58, tw + self.PAD_X * 2 + extra)

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(self.preferred_width(), self.PILL_HEIGHT)

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing, True)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        checked = self.isChecked()

        if checked:
            pill_bg = studio_theme.color("card2" if studio_theme.is_dark else "card")
        elif self._hovered:
            pill_bg = studio_theme.color("hover")
        else:
            pill_bg = studio_theme.color("input")

        if not checked and self._hovered:
            hov = studio_theme.color("hover")
            hov.setAlpha(175 if studio_theme.is_dark else 200)
            p.setPen(Qt.NoPen)
            p.setBrush(hov)
            p.drawRoundedRect(r, 8.0, 8.0)

        f = QFont(self.font())
        f.setWeight(QFont.Weight.DemiBold if checked else QFont.Weight.Medium)
        p.setFont(f)
        fg = _pill_text_color(checked=checked, hovered=self._hovered, bg=pill_bg)
        p.setPen(fg)

        lat = self._latency_text()
        if not lat:
            p.drawText(r, Qt.AlignCenter | Qt.TextSingleLine, self.text())
            p.end()
            return

        fm = QFontMetricsF(f)
        mf = mono_font(7.8, bold=True)
        mfm = QFontMetricsF(mf)
        tw = fm.horizontalAdvance(self.text())
        lw = mfm.horizontalAdvance(lat)
        dot_d = 5.5
        total_w = tw + 6.0 + dot_d + 4.0 + lw
        x = r.left() + max(float(self.PAD_X), (r.width() - total_w) * 0.5)
        cy = r.center().y()

        title_rect = QRectF(x, r.top(), tw + 2.0, r.height())
        p.drawText(title_rect, Qt.AlignVCenter | Qt.AlignLeft | Qt.TextSingleLine, self.text())

        dot_x = x + tw + 6.0
        dot_col = _latency_color(bool(self._latency_ok), self._latency_ms, bg=pill_bg)
        p.setPen(Qt.NoPen)
        p.setBrush(dot_col)
        p.drawEllipse(QRectF(dot_x, cy - dot_d * 0.5, dot_d, dot_d))

        p.setFont(mf)
        lat_fg = dot_col if not self._latency_ok else _ensure_wcag_contrast(studio_theme.color("muted"), pill_bg, 4.5)
        p.setPen(lat_fg)
        lat_rect = QRectF(dot_x + dot_d + 4.0, r.top(), lw + 4.0, r.height())
        p.drawText(lat_rect, Qt.AlignVCenter | Qt.AlignLeft | Qt.TextSingleLine, lat)
        p.end()


class _EdgeFadeOverlay(QWidget):
    """Transparent overlay painting soft horizontal edge fade masks when the source strip overflows."""

    FADE_W = 28.0

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self._left_alpha = 0.0
        self._right_alpha = 0.0

    def set_fades(self, left_alpha: float, right_alpha: float) -> None:
        la = max(0.0, min(1.0, float(left_alpha)))
        ra = max(0.0, min(1.0, float(right_alpha)))
        if abs(la - self._left_alpha) > 0.01 or abs(ra - self._right_alpha) > 0.01:
            self._left_alpha = la
            self._right_alpha = ra
            self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        if self._left_alpha <= 0.01 and self._right_alpha <= 0.01:
            return
        w = float(self.width())
        h = float(self.height())
        if w <= 12.0 or h <= 4.0:
            return
        p = QPainter(self)
        bg = studio_theme.color("input")
        fw = min(self.FADE_W, w * 0.25)

        if self._left_alpha > 0.01:
            g = QLinearGradient(0.0, 0.0, fw, 0.0)
            c0 = QColor(bg)
            c0.setAlpha(int(round(240 * self._left_alpha)))
            c1 = QColor(bg)
            c1.setAlpha(0)
            g.setColorAt(0.0, c0)
            g.setColorAt(1.0, c1)
            p.fillRect(QRectF(1.0, 1.0, fw, max(1.0, h - 2.0)), g)

        if self._right_alpha > 0.01:
            g = QLinearGradient(w - fw, 0.0, w, 0.0)
            c0 = QColor(bg)
            c0.setAlpha(0)
            c1 = QColor(bg)
            c1.setAlpha(int(round(240 * self._right_alpha)))
            g.setColorAt(0.0, c0)
            g.setColorAt(1.0, c1)
            p.fillRect(QRectF(w - fw - 1.0, 1.0, fw, max(1.0, h - 2.0)), g)

        p.end()


class _SourceStripViewport(QWidget):
    """Scrollable single-row source pill track with PhysicsSpring active capsule and wheel scroll."""

    PAD = 4
    GAP = 4

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedHeight(_SourcePillButton.PILL_HEIGHT + self.PAD * 2)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._buttons: dict[str, _SourcePillButton] = {}
        self._order: list[str] = []
        self._base_geoms: dict[str, tuple[int, int]] = {}  # key -> (x, w) in content coords
        self._content_w: int = 0
        self._current_key: str = ""
        self._on_click_cb: Callable[[str], None] | None = None

        self._cap_x = PhysicsSpring(0.0, 0.0, stiffness=420.0, damping=36.0, epsilon=0.2, vel_epsilon=1.2)
        self._cap_w = PhysicsSpring(0.0, 0.0, stiffness=420.0, damping=36.0, epsilon=0.2, vel_epsilon=1.2)
        self._scroll = PhysicsSpring(0.0, 0.0, stiffness=320.0, damping=34.0, epsilon=0.25, vel_epsilon=1.5)
        self._has_capsule = False
        self._last_ts: float | None = None
        self._clock = bind_frame_clock(self, self._on_frame_tick)

        self._fade = _EdgeFadeOverlay(self)
        self._fade.setGeometry(self.rect())

    def set_click_handler(self, cb: Callable[[str], None]) -> None:
        self._on_click_cb = cb

    def is_animating(self) -> bool:
        return bool(self._clock._active)

    def max_scroll(self) -> float:
        return max(0.0, float(self._content_w - self.width()))

    def set_items(self, items: Sequence[tuple[str, str, int | None]], current_key: str = "") -> None:
        for btn in self._buttons.values():
            btn.hide()
            btn.setParent(None)
            btn.deleteLater()
        self._buttons.clear()
        self._order.clear()
        self._base_geoms.clear()

        for key, title, lat_ms in items:
            btn = _SourcePillButton(key, title, self)
            if lat_ms is not None:
                btn.set_latency(lat_ms >= 0, lat_ms if lat_ms >= 0 else None)
            btn.clicked.connect(lambda _c=False, k=key: self._handle_click(k))
            btn.show()
            self._buttons[key] = btn
            self._order.append(key)

        self._fade.raise_()
        self._relayout_content()

        if current_key and current_key in self._buttons:
            self._current_key = current_key
        elif self._order:
            self._current_key = self._order[0]
        else:
            self._current_key = ""

        for k, btn in self._buttons.items():
            btn.setChecked(k == self._current_key)

        self._snap_capsule_to_current()
        self._clamp_scroll(animate=False)
        self._reposition_buttons()
        self.update()

    def _handle_click(self, key: str) -> None:
        if callable(self._on_click_cb):
            self._on_click_cb(key)

    def _relayout_content(self) -> None:
        x = self.PAD
        for key in self._order:
            btn = self._buttons[key]
            w = btn.preferred_width()
            self._base_geoms[key] = (x, w)
            x += w + self.GAP
        self._content_w = (x - self.GAP + self.PAD) if self._order else 0

    def _reposition_buttons(self) -> None:
        sx = int(round(self._scroll.position))
        y = self.PAD
        h = _SourcePillButton.PILL_HEIGHT
        for key in self._order:
            bx, bw = self._base_geoms.get(key, (self.PAD, 64))
            self._buttons[key].setGeometry(bx - sx, y, bw, h)
        ms = self.max_scroll()
        if ms <= 1.0:
            self._fade.set_fades(0.0, 0.0)
        else:
            left_a = min(1.0, max(0.0, self._scroll.position / 18.0))
            right_a = min(1.0, max(0.0, (ms - self._scroll.position) / 18.0))
            self._fade.set_fades(left_a, right_a)

    def _snap_capsule_to_current(self) -> None:
        geom = self._base_geoms.get(self._current_key)
        if geom is None:
            self._has_capsule = False
            return
        x, w = float(geom[0]), float(geom[1])
        self._cap_x.position = self._cap_x.target = x
        self._cap_x.velocity = 0.0
        self._cap_x.settled = True
        self._cap_w.position = self._cap_w.target = w
        self._cap_w.velocity = 0.0
        self._cap_w.settled = True
        self._has_capsule = True

    def _clamp_scroll(self, *, animate: bool = False) -> None:
        ms = self.max_scroll()
        target = max(0.0, min(ms, self._scroll.target))
        if not animate or not motion_enabled(self):
            self._scroll.position = self._scroll.target = target
            self._scroll.velocity = 0.0
            self._scroll.settled = True
        else:
            self._scroll.retarget(target)
            self._sync_clock()

    def _ensure_key_visible(self, key: str, *, animate: bool = True) -> None:
        geom = self._base_geoms.get(key)
        if geom is None:
            return
        bx, bw = float(geom[0]), float(geom[1])
        vw = float(self.width())
        ms = self.max_scroll()
        if ms <= 0.5 or vw <= 40.0:
            self._set_scroll_target(0.0, animate=animate)
            return
        cur = self._scroll.target
        margin = 18.0
        if bx - margin < cur:
            target = max(0.0, bx - margin)
        elif bx + bw + margin > cur + vw:
            target = min(ms, bx + bw + margin - vw)
        else:
            return
        self._set_scroll_target(target, animate=animate)

    def _set_scroll_target(self, target: float, *, animate: bool = True) -> None:
        clamped = max(0.0, min(self.max_scroll(), float(target)))
        if not animate or not motion_enabled(self):
            self._scroll.position = self._scroll.target = clamped
            self._scroll.velocity = 0.0
            self._scroll.settled = True
            self._reposition_buttons()
            self.update()
            self._sync_clock()
            return
        self._scroll.retarget(clamped)
        self._last_ts = None
        self._sync_clock()

    def select(self, key: str, *, animate: bool = True) -> bool:
        if key not in self._buttons:
            return False
        self._current_key = key
        for k, btn in self._buttons.items():
            btn.setChecked(k == key)
        geom = self._base_geoms.get(key)
        if geom is not None:
            tx, tw = float(geom[0]), float(geom[1])
            if not self._has_capsule or not animate or not motion_enabled(self):
                self._snap_capsule_to_current()
            else:
                feel = str(getattr(studio_theme, "motion_feel", "fluid") or "fluid").lower()
                k_val, c_val = (420.0 * 1.45, 36.0 * 1.24) if feel == "snappy" else (420.0, 36.0)
                self._cap_x.retarget(tx, stiffness=k_val, damping=c_val)
                self._cap_w.retarget(tw, stiffness=k_val, damping=c_val)
                self._last_ts = None
        self._ensure_key_visible(key, animate=animate)
        self._reposition_buttons()
        self._sync_clock()
        self.update()
        return True

    def set_latency(self, key: str, ok: bool, ms: int | None) -> None:
        btn = self._buttons.get(key)
        if btn is None:
            return
        btn.set_latency(ok, ms)
        self._relayout_content()
        self._snap_capsule_to_current()
        self._clamp_scroll(animate=False)
        self._reposition_buttons()
        self.update()

    def button_for(self, key: str) -> QPushButton | None:
        return self._buttons.get(key)

    def rect_for(self, key: str) -> QRect:
        btn = self._buttons.get(key)
        return btn.geometry() if btn is not None else QRect()

    def _all_settled(self) -> bool:
        return self._cap_x.settled and self._cap_w.settled and self._scroll.settled

    def _sync_clock(self) -> None:
        if self._all_settled() or not self.isVisible() or not motion_enabled(self):
            self._clock.set_active(False)
        else:
            self._clock.set_active(True)

    def _on_frame_tick(self, now: float) -> None:
        if not self.isVisible():
            self._clock.set_active(False)
            return
        dt = (1.0 / 60.0) if self._last_ts is None else max(1.0 / 240.0, min(0.05, now - self._last_ts))
        self._last_ts = now
        self._cap_x.step(dt)
        self._cap_w.step(dt)
        self._scroll.step(dt)
        self._reposition_buttons()
        self.update()
        if self._all_settled():
            self._last_ts = None
            self._clock.set_active(False)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        ms = self.max_scroll()
        if ms <= 0.5:
            event.ignore()
            return
        delta = event.angleDelta()
        dy = delta.x() if abs(delta.x()) > abs(delta.y()) else delta.y()
        if dy == 0:
            event.ignore()
            return
        step = -float(dy) * 0.75
        self._set_scroll_target(self._scroll.target + step, animate=True)
        event.accept()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fade.setGeometry(self.rect())
        self._clamp_scroll(animate=False)
        self._reposition_buttons()
        self.update()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._snap_capsule_to_current()
        self._clamp_scroll(animate=False)
        self._clock.set_active(False)
        super().hideEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def shutdown(self) -> None:
        self._clock.close()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform, True)
        track_r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        track_edge = QColor(studio_theme.color("text"))
        track_edge.setAlpha(18)
        p.setBrush(studio_theme.color("input"))
        p.setPen(QPen(track_edge, 1.0))
        p.drawRoundedRect(track_r, 10.0, 10.0)

        if self._has_capsule and self._cap_w.position > 4.0:
            clip = QPainterPath()
            clip.addRoundedRect(track_r.adjusted(1.0, 1.0, -1.0, -1.0), 9.0, 9.0)
            p.setClipPath(clip)
            cap_x = self._cap_x.position - self._scroll.position
            cap_r = QRectF(cap_x, float(self.PAD), self._cap_w.position, float(_SourcePillButton.PILL_HEIGHT)).adjusted(
                0.5, 0.5, -0.5, -0.5
            )
            fill = studio_theme.color("card2" if studio_theme.is_dark else "card")
            edge = QColor(studio_theme.color("text"))
            edge.setAlpha(24 if studio_theme.is_dark else 16)
            p.setBrush(fill)
            p.setPen(QPen(edge, 1.0))
            p.drawRoundedRect(cap_r, 8.0, 8.0)

        p.end()


class VhubSourceBar(QWidget):
    """Single-row active source selector strip with smooth scroll, gliding capsule & 「源管理」 trigger."""

    source_selected = Signal(str)
    manage_requested = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("vhubSourceBar")
        self.setFixedHeight(42)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 1, 0, 1)
        lay.setSpacing(8)

        self._strip = _SourceStripViewport(self)
        self._strip.set_click_handler(self._on_pill_clicked)
        lay.addWidget(self._strip, 1)

        self.manage_button = QPushButton("源管理", self)
        self.manage_button.setObjectName("vhubSourceManageBtn")
        self.manage_button.setProperty("tier", "subtle")
        self.manage_button.setCursor(Qt.PointingHandCursor)
        self.manage_button.setAutoDefault(False)
        self.manage_button.setFixedHeight(32)
        self.manage_button.setIconSize(QSize(14, 14))
        self.manage_button.setToolTip("管理视频源与测速")
        self.manage_button.setAccessibleName("视频源管理")
        self.manage_button.clicked.connect(self.manage_requested)
        lay.addWidget(self.manage_button, 0, Qt.AlignVCenter)

        self._unbind_theme: Callable[[], None] | None = None
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def apply_theme(self) -> None:
        self.manage_button.setIcon(studio_theme.icon("sliders", "muted", 14))
        self._strip.update()
        self._strip._fade.update()
        for btn in self._strip._buttons.values():
            btn.update()

    _restyle = apply_theme

    def _on_pill_clicked(self, key: str) -> None:
        self.select(key, emit=True, animate=True)

    def set_sources(self, sources: Sequence[Any], current_key: str = "") -> None:
        """Populate strictly with active enabled sources (zero dead/archived chips)."""
        items: list[tuple[str, str, int | None]] = []
        for entry in sources or ():
            if _is_archived_entry(entry) or not getattr(entry, "enabled", True):
                continue
            key = str(getattr(entry, "key", "") or "").strip()
            title = str(getattr(entry, "title", "") or key).strip()
            if not key:
                continue
            lat = getattr(entry, "latency_ms", None)
            items.append((key, title, int(lat) if isinstance(lat, (int, float)) else None))
        self._strip.set_items(items, current_key=current_key)

    def source_keys(self) -> list[str]:
        return list(self._strip._order)

    def fastest_maccms_key(self, entries: Sequence[Any] | None = None) -> str:
        """Return the lowest-latency enabled MacCMS key available on this source bar."""
        keys = set(self._strip._order)
        if not keys:
            return ""
        try:
            from ...core import vhub_registry as reg

            best = reg.fastest_maccms_source(sources=entries)
            if best is not None and best.key in keys:
                return str(best.key)
        except Exception:  # noqa: BLE001
            pass
        for entry in entries or ():
            k = str(getattr(entry, "key", "") or "").strip()
            kind = str(getattr(entry, "kind", "") or "").strip().lower()
            if k in keys and ("maccms" in kind or not getattr(entry, "requires_webengine", False)):
                return k
        return ""

    def current_key(self) -> str:
        return self._strip._current_key

    def select(self, key: str, *, emit: bool = False, animate: bool = True) -> bool:
        prev = self._strip._current_key
        ok = self._strip.select(key, animate=animate)
        if ok and emit and key != prev:
            self.source_selected.emit(key)
        return ok

    def button_for(self, key: str) -> QPushButton | None:
        return self._strip.button_for(key)

    def rect_for(self, key: str) -> QRect:
        r = self._strip.rect_for(key)
        if r.isEmpty():
            return QRect()
        tl = self._strip.mapTo(self, r.topLeft())
        return QRect(tl, r.size())

    def set_latency(
        self,
        key: str,
        ok: bool | int | float | None,
        ms: int | float | None | object = _UNSET,
    ) -> None:
        if ms is _UNSET:
            if isinstance(ok, bool):
                self._strip.set_latency(key, ok, None)
            elif isinstance(ok, (int, float)):
                val = int(round(ok))
                self._strip.set_latency(key, val >= 0, val if val >= 0 else None)
            else:
                self._strip.set_latency(key, False, None)
            return
        self._strip.set_latency(key, bool(ok), int(round(ms)) if isinstance(ms, (int, float)) else None)

    def is_animating(self) -> bool:
        return self._strip.is_animating()

    def shutdown(self) -> None:
        unbind = getattr(self, "_unbind_theme", None)
        self._unbind_theme = None
        if callable(unbind):
            unbind()
        self._strip.shutdown()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        event.accept()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        event.accept()


# --------------------------------------------------------------------------- VhubSourceDrawer


def _default_registry_ops() -> tuple[Callable, Callable, Callable, Callable, Callable]:
    from ...core import vhub_registry as reg

    return (
        reg.all_manageable_sources,
        reg.set_source_enabled,
        reg.add_custom_source,
        reg.remove_custom_source,
        reg.probe_source_latency,
    )


class VhubSourceDrawer(QDialog):
    """Manage active/archived video sources, run concurrent latency tests, and add custom endpoints."""

    sources_changed = Signal()
    latency_updated = Signal(str, bool, object)  # key, ok, ms_or_none

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        list_sources_fn: Callable[[], list[Any]] | None = None,
        set_enabled_fn: Callable[[str, bool], Any] | None = None,
        add_custom_fn: Callable[..., Any] | None = None,
        remove_custom_fn: Callable[[str], Any] | None = None,
        probe_fn: Callable[[str], tuple[bool, int, str]] | None = None,
        webengine_ok: bool | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("vhubSourceDrawer")
        self.setWindowTitle("视频源管理")
        self.setMinimumSize(640, 500)
        self.resize(700, 560)
        apply_studio_chrome(self, animate=True)

        if any(fn is None for fn in (list_sources_fn, set_enabled_fn, add_custom_fn, remove_custom_fn, probe_fn)):
            d_list, d_set, d_add, d_rem, d_probe = _default_registry_ops()
            self._list_sources = list_sources_fn or d_list
            self._set_enabled = set_enabled_fn or d_set
            self._add_custom = add_custom_fn or d_add
            self._remove_custom = remove_custom_fn or d_rem
            self._probe_source = probe_fn or d_probe
        else:
            self._list_sources = list_sources_fn
            self._set_enabled = set_enabled_fn
            self._add_custom = add_custom_fn
            self._remove_custom = remove_custom_fn
            self._probe_source = probe_fn

        if webengine_ok is None:
            from .vhub_browser import webengine_available

            self._webengine_ok = bool(webengine_available())
        else:
            self._webengine_ok = bool(webengine_ok)

        self._workers: dict[str, FnWorker] = {}
        workers_map = self._workers

        def _cleanup_probes_on_destroy(*_args) -> None:
            for k in list(workers_map.keys()):
                wk = workers_map.pop(k, None)
                if wk is None:
                    continue
                try:
                    wk.cancel()
                except (RuntimeError, AttributeError):
                    pass
                disconnect_all(wk.done)
                release(wk)

        try:
            self.destroyed.connect(_cleanup_probes_on_destroy)
        except (AttributeError, RuntimeError, TypeError):
            pass
        self._latency_labels: dict[str, QLabel] = {}
        self._probe_results: dict[str, tuple[bool, int, str]] = {}
        self._archived_toggle_btn: QPushButton | None = None
        self._archived_expanded = False
        self._revive_key: str | None = None
        self._probe_gen: int = 0
        self._shut = False
        self._unbind_theme: Callable[[], None] | None = None

        self._build_ui()
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self.reload()

    def apply_theme(self) -> None:
        if self._shut:
            return
        t = studio_theme.token
        bg_c = studio_theme.color("bg")
        card_c = studio_theme.color("card")
        accent_c = studio_theme.color("accent")
        accent_hover_c = studio_theme.color("accent_hover")
        text_c = _ensure_wcag_contrast(studio_theme.color("text"), bg_c, 4.5)
        ok_c = _ensure_wcag_contrast(studio_theme.color("ok"), card_c, 4.5)
        warn_c = _ensure_wcag_contrast(studio_theme.color("warn"), card_c, 4.5)
        err_c = _ensure_wcag_contrast(studio_theme.color("err"), card_c, 4.5)
        muted_c = _ensure_wcag_contrast(studio_theme.color("muted"), card_c, 4.5)
        subtle_c = _ensure_wcag_contrast(studio_theme.color("subtle"), card_c, 4.5)
        primary_fg_c = _ensure_wcag_contrast(studio_theme.color("accent_fg"), accent_c, 4.5)
        primary_hover_fg_c = _ensure_wcag_contrast(studio_theme.color("accent_fg"), accent_hover_c, 4.5)
        self.setStyleSheet(
            f"QDialog#vhubSourceDrawer {{ background: {bg_c.name()}; color: {text_c.name()}; }}"
            f"QFrame#vhubSourceGroup, QFrame#vhubArchivedGroup {{"
            f" background: {card_c.name()}; border: 1px solid {t('qss_border')}; border-radius: 10px; }}"
            f"QFrame[vhubSourceRow=\"true\"] {{"
            f" background: transparent; border: none; border-bottom: 1px solid {t('divider')}; border-radius: 0px; }}"
            f"QFrame[vhubSourceRow=\"true\"][lastRow=\"true\"] {{ border-bottom: none; }}"
            f"QPushButton#vhubArchivedToggleBtn {{ text-align: left; padding: 0px 6px; color: {text_c.name()}; }}"
            f"QPushButton[tier=\"primary\"] {{ background: {accent_c.name()}; color: {primary_fg_c.name()}; }}"
            f"QPushButton[tier=\"primary\"]:hover {{ background: {accent_hover_c.name()}; color: {primary_hover_fg_c.name()}; }}"
            f"QLabel[role=\"ok\"] {{ color: {ok_c.name()}; }}"
            f"QLabel[role=\"warn\"] {{ color: {warn_c.name()}; }}"
            f"QLabel[role=\"err\"] {{ color: {err_c.name()}; }}"
            f"QLabel[role=\"err_strong\"] {{ color: {err_c.name()}; }}"
            f"QLabel[role=\"muted\"] {{ color: {muted_c.name()}; }}"
            f"QLabel[role=\"subtle\"] {{ color: {subtle_c.name()}; }}"
        )
        self.probe_all_btn.setIcon(studio_theme.icon("gauge", "accent_fg", 14, color_override=primary_fg_c.name()))
        if self._archived_toggle_btn is not None:
            try:
                icon_name = "chevron_down" if self._archived_expanded else "chevron_right"
                self._archived_toggle_btn.setIcon(studio_theme.icon(icon_name, "muted", 14))
            except RuntimeError:
                self._archived_toggle_btn = None

    _apply_drawer_styles = apply_theme

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        # Header
        hdr = QHBoxLayout()
        hdr.setSpacing(10)
        title_box = QVBoxLayout()
        title_box.setContentsMargins(0, 0, 0, 0)
        title_box.setSpacing(2)
        title_lbl = QLabel("视频源管理", self)
        title_lbl.setProperty("role", "title")
        self.summary_lbl = QLabel("", self)
        self.summary_lbl.setProperty("role", "muted")
        title_box.addWidget(title_lbl)
        title_box.addWidget(self.summary_lbl)
        hdr.addLayout(title_box, 1)

        self.probe_all_btn = QPushButton("全部测速", self)
        self.probe_all_btn.setObjectName("vhubProbeAllBtn")
        self.probe_all_btn.setProperty("tier", "primary")
        self.probe_all_btn.setCursor(Qt.PointingHandCursor)
        self.probe_all_btn.setIcon(studio_theme.icon("gauge", "accent_fg", 14))
        self.probe_all_btn.setToolTip("并发测试所有源延迟")
        self.probe_all_btn.clicked.connect(self.probe_all)
        hdr.addWidget(self.probe_all_btn)
        root.addLayout(hdr)

        # Scrollable source list (never scroll horizontally; long URLs elide cleanly)
        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._list_host = QWidget(self._scroll)
        self._list_lay = QVBoxLayout(self._list_host)
        self._list_lay.setContentsMargins(0, 0, 6, 4)
        self._list_lay.setSpacing(8)
        self._scroll.setWidget(self._list_host)
        root.addWidget(self._scroll, 1)

        # Add custom source card
        add_card = StudioCard(self, padding=(12, 10, 12, 10), spacing=6)
        al = add_card.body_layout()
        self._add_title_lbl = QLabel("添加自定义源", add_card)
        self._add_title_lbl.setProperty("role", "section")
        add_hint = QLabel("支持 MacCMS VOD JSON / XML (api.php/provide/vod/) 或公开网页地址", add_card)
        add_hint.setProperty("role", "muted")
        add_hint.setWordWrap(True)
        al.addWidget(self._add_title_lbl)
        al.addWidget(add_hint)

        form_row = QHBoxLayout()
        form_row.setSpacing(8)
        self.name_edit = QLineEdit(add_card)
        self.name_edit.setObjectName("vhubCustomNameEdit")
        self.name_edit.setAccessibleName("自定义源名称")
        self.name_edit.setPlaceholderText("源名称（可选）")
        self.name_edit.setMaximumWidth(160)

        self.url_edit = QLineEdit(add_card)
        self.url_edit.setObjectName("vhubCustomUrlEdit")
        self.url_edit.setAccessibleName("自定义源地址")
        self.url_edit.setPlaceholderText("https://…/api.php/provide/vod/ 或公开网址")
        self.url_edit.returnPressed.connect(self._on_add_custom)

        self.add_btn = QPushButton("添加", add_card)
        self.add_btn.setObjectName("vhubAddSourceBtn")
        self.add_btn.setProperty("tier", "primary")
        self.add_btn.setCursor(Qt.PointingHandCursor)
        self.add_btn.setToolTip("校验并添加视频源")
        self.add_btn.clicked.connect(self._on_add_custom)

        form_row.addWidget(self.name_edit)
        form_row.addWidget(self.url_edit, 1)
        form_row.addWidget(self.add_btn)
        al.addLayout(form_row)

        self.error_lbl = QLabel("", add_card)
        self.error_lbl.setObjectName("vhubSourceErrorLabel")
        self.error_lbl.setTextFormat(Qt.PlainText)
        self.error_lbl.setWordWrap(True)
        self.error_lbl.setProperty("role", "err_strong")
        self.error_lbl.hide()
        al.addWidget(self.error_lbl)
        root.addWidget(add_card)

        # Footer
        foot = QHBoxLayout()
        foot.addStretch(1)
        self.close_btn = QPushButton("完成", self)
        self.close_btn.setCursor(Qt.PointingHandCursor)
        self.close_btn.clicked.connect(self.accept)
        foot.addWidget(self.close_btn)
        root.addLayout(foot)

    def _clear_list_layout(self) -> None:
        self._latency_labels.clear()
        self._archived_toggle_btn = None
        while self._list_lay.count():
            item = self._list_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    @staticmethod
    def _set_label_role(lbl: QLabel, role: str) -> None:
        if lbl.property("role") != role:
            lbl.setProperty("role", role)
            st = lbl.style()
            if st is not None:
                st.unpolish(lbl)
                st.polish(lbl)

    def reload(self) -> None:
        self._clear_list_layout()
        try:
            entries = list(self._list_sources() or [])
        except Exception as exc:  # noqa: BLE001
            self._show_error(str(exc))
            entries = []

        active_entries = [e for e in entries if not _is_archived_entry(e)]
        archived_entries = [e for e in entries if _is_archived_entry(e)]
        enabled_count = sum(1 for e in active_entries if getattr(e, "enabled", False))
        self.summary_lbl.setText(
            f"活跃源 {len(active_entries)} 个 · 已启用 {enabled_count} 个"
            + (f" · 归档旧模块 {len(archived_entries)} 个" if archived_entries else "")
        )

        if active_entries:
            group = QFrame(self._list_host)
            group.setObjectName("vhubSourceGroup")
            glay = QVBoxLayout(group)
            glay.setContentsMargins(0, 0, 0, 0)
            glay.setSpacing(0)
            last_idx = len(active_entries) - 1
            for idx, entry in enumerate(active_entries):
                glay.addWidget(self._build_active_row(entry, parent=group, is_last=(idx == last_idx)))
            self._list_lay.addWidget(group)

        if archived_entries:
            toggle_btn = QPushButton(
                f"归档旧模块（{len(archived_entries)} 个无公开入口）",
                self._list_host,
            )
            toggle_btn.setObjectName("vhubArchivedToggleBtn")
            toggle_btn.setProperty("tier", "ghost")
            toggle_btn.setFixedHeight(32)
            toggle_btn.setIconSize(QSize(14, 14))
            toggle_btn.setIcon(
                studio_theme.icon("chevron_down" if self._archived_expanded else "chevron_right", "muted", 14)
            )
            toggle_btn.setCursor(Qt.PointingHandCursor)
            toggle_btn.clicked.connect(self._toggle_archived)
            self._archived_toggle_btn = toggle_btn
            self._list_lay.addWidget(toggle_btn)

            if self._archived_expanded:
                arch_group = QFrame(self._list_host)
                arch_group.setObjectName("vhubArchivedGroup")
                alay = QVBoxLayout(arch_group)
                alay.setContentsMargins(0, 0, 0, 0)
                alay.setSpacing(0)
                last_arch = len(archived_entries) - 1
                for idx, entry in enumerate(archived_entries):
                    alay.addWidget(self._build_archived_row(entry, parent=arch_group, is_last=(idx == last_arch)))
                self._list_lay.addWidget(arch_group)

        self._list_lay.addStretch(1)

    def _build_active_row(self, entry: Any, *, parent: QWidget | None = None, is_last: bool = False) -> QFrame:
        key = str(getattr(entry, "key", ""))
        title = str(getattr(entry, "title", "") or key)
        url = str(getattr(entry, "entry_url", "") or "")
        enabled = bool(getattr(entry, "enabled", True))
        req_we = bool(getattr(entry, "requires_webengine", False))

        row = QFrame(parent or self._list_host)
        row.setObjectName(f"vhubSourceRow_{key}")
        row.setProperty("vhubSourceRow", True)
        row.setProperty("lastRow", bool(is_last))
        row.setFixedHeight(40)
        lay = QHBoxLayout(row)
        lay.setContentsMargins(12, 4, 10, 4)
        lay.setSpacing(8)

        chk = QCheckBox(row)
        chk.setObjectName(f"vhubToggle_{key}")
        chk.setAccessibleName(f"启用 {title}")
        chk.setChecked(enabled)
        chk.toggled.connect(lambda checked, k=key: self._on_toggle(k, checked))
        lay.addWidget(chk)

        name_lbl = QLabel(title, row)
        f_bold = QFont(name_lbl.font())
        f_bold.setWeight(QFont.Weight.DemiBold)
        name_lbl.setFont(f_bold)
        lay.addWidget(name_lbl)

        kind_lbl = QLabel(_kind_badge_label(entry), row)
        kind_lbl.setObjectName("studioPlatformChip")
        lay.addWidget(kind_lbl)

        if req_we and not self._webengine_ok:
            lite_lbl = QLabel("需完整版", row)
            lite_lbl.setObjectName("studioPlatformChip")
            lay.addWidget(lite_lbl)

        sub_text = url or str(getattr(entry, "reason", "") or "")
        sub_lbl = ElidedLabel(row)
        sub_lbl.setProperty("role", "muted")
        sub_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        sub_lbl.set_full(sub_text)
        lay.addWidget(sub_lbl, 1)

        lat_lbl = QLabel("--", row)
        lat_lbl.setObjectName(f"vhubLatency_{key}")
        lat_lbl.setFont(mono_font(8.5, bold=True))
        lat_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lat_lbl.setMinimumWidth(64)
        self._latency_labels[key] = lat_lbl
        self._refresh_latency_label(key, getattr(entry, "latency_ms", None))
        lay.addWidget(lat_lbl)

        probe_btn = QPushButton("测速", row)
        probe_btn.setObjectName(f"vhubProbeBtn_{key}")
        probe_btn.setProperty("tier", "ghost")
        probe_btn.setFixedHeight(26)
        probe_btn.setCursor(Qt.PointingHandCursor)
        probe_btn.setToolTip("测试该源延迟")
        probe_btn.clicked.connect(lambda _c=False, k=key: self.probe_one(k))
        lay.addWidget(probe_btn)

        if _is_custom_entry(entry):
            del_btn = QPushButton(row)
            del_btn.setObjectName(f"vhubDeleteBtn_{key}")
            del_btn.setProperty("tier", "ghost")
            del_btn.setFixedSize(26, 26)
            del_btn.setCursor(Qt.PointingHandCursor)
            del_btn.setIcon(studio_theme.icon("trash", "err", 14))
            del_btn.setToolTip("删除自定义源")
            del_btn.setAccessibleName(f"删除 {title}")
            del_btn.clicked.connect(lambda _c=False, k=key: self._on_remove_custom(k))
            lay.addWidget(del_btn)

        return row

    def _build_archived_row(self, entry: Any, *, parent: QWidget | None = None, is_last: bool = False) -> QFrame:
        key = str(getattr(entry, "key", ""))
        title = str(getattr(entry, "title", "") or key)
        reason = str(getattr(entry, "reason", "") or "无公开网页入口")

        row = QFrame(parent or self._list_host)
        row.setObjectName(f"vhubArchivedRow_{key}")
        row.setProperty("vhubSourceRow", True)
        row.setProperty("lastRow", bool(is_last))
        row.setFixedHeight(40)
        lay = QHBoxLayout(row)
        lay.setContentsMargins(12, 4, 10, 4)
        lay.setSpacing(10)

        name_lbl = QLabel(title, row)
        name_lbl.setProperty("role", "muted")
        lay.addWidget(name_lbl)

        reason_lbl = ElidedLabel(row)
        reason_lbl.setProperty("role", "subtle")
        reason_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        reason_lbl.set_full(reason)
        lay.addWidget(reason_lbl, 1)

        revive_btn = QPushButton("绑定入口", row)
        revive_btn.setObjectName(f"vhubReviveBtn_{key}")
        revive_btn.setProperty("tier", "ghost")
        revive_btn.setFixedHeight(26)
        revive_btn.setCursor(Qt.PointingHandCursor)
        revive_btn.setToolTip("绑定公开地址以启用")
        revive_btn.clicked.connect(lambda _c=False, k=key, t=title: self._prepare_revive(k, t))
        lay.addWidget(revive_btn)
        return row

    def _toggle_archived(self) -> None:
        self._archived_expanded = not self._archived_expanded
        self.reload()

    def _prepare_revive(self, key: str, title: str) -> None:
        self._revive_key = key
        self.name_edit.setText(title)
        self.url_edit.setFocus()
        self.url_edit.selectAll()
        self._add_title_lbl.setText(f"为「{title}」绑定公开地址")
        self._clear_error()

    def _refresh_latency_label(self, key: str, default_ms: int | None = None) -> None:
        lbl = self._latency_labels.get(key)
        if lbl is None:
            return
        res = self._probe_results.get(key)
        if res is not None:
            ok, ms, msg = res
            lbl.setText(f"{ms} ms" if ok else (msg[:8] or "不可达"))
            self._set_label_role(lbl, _latency_role(ok, ms))
            return
        if default_ms is not None and default_ms >= 0:
            lbl.setText(f"{int(default_ms)} ms")
            self._set_label_role(lbl, _latency_role(True, int(default_ms)))
        else:
            lbl.setText("--")
            self._set_label_role(lbl, "subtle")

    def _show_error(self, text: str) -> None:
        clean = str(text or "").strip()
        self.error_lbl.setText(clean)
        self.error_lbl.setVisible(bool(clean))

    def _clear_error(self) -> None:
        self.error_lbl.setText("")
        self.error_lbl.hide()

    def _on_toggle(self, key: str, checked: bool) -> None:
        self._clear_error()
        try:
            self._set_enabled(key, bool(checked))
        except Exception as exc:  # noqa: BLE001
            self._show_error(str(exc))
            self.reload()
            return
        self.sources_changed.emit()
        self.reload()

    def _on_remove_custom(self, key: str) -> None:
        self._clear_error()
        try:
            self._remove_custom(key)
        except Exception as exc:  # noqa: BLE001
            self._show_error(str(exc))
            return
        self._probe_results.pop(key, None)
        self.sources_changed.emit()
        self.reload()

    def _on_add_custom(self) -> None:
        self._clear_error()
        url = self.url_edit.text().strip()
        title = self.name_edit.text().strip()
        if not url:
            self._show_error("请输入公开 HTTP(S) 源地址")
            return
        target_key = self._revive_key
        try:
            self._add_custom(title or url.split("//", 1)[-1].split("/", 1)[0], url, kind="auto", key=target_key)
        except Exception as exc:  # noqa: BLE001
            self._show_error(str(exc))
            return
        self._revive_key = None
        self._add_title_lbl.setText("添加自定义源")
        self.name_edit.clear()
        self.url_edit.clear()
        self.sources_changed.emit()
        self.reload()

    def probe_all(self) -> None:
        for key in list(self._latency_labels.keys()):
            self.probe_one(key)

    def probe_one(self, key: str) -> None:
        if self._shut or not key:
            return
        prev = self._workers.pop(key, None)
        if prev is not None:
            prev.cancel()
            disconnect_all(prev.done)
            release(prev)
        lbl = self._latency_labels.get(key)
        if lbl is not None:
            lbl.setText("测速中…")
            self._set_label_role(lbl, "muted")

        gen = self._probe_gen

        def _work(stop) -> tuple[bool, int, str]:
            if stop() or self._shut or gen != self._probe_gen:
                return (False, -1, "已取消")
            return self._probe_source(key)

        wk = FnWorker(_work, abandon=True)
        self._workers[key] = wk
        QObject.connect(
            wk,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda result, error, k=key, worker=wk, expected_gen=gen: self._on_probe_done(
                result, error, k, worker, expected_gen
            ),
            Qt.QueuedConnection,
        )
        wk.start()

    def _on_probe_done(
        self,
        result: object,
        error: object,
        k: str,
        worker: FnWorker,
        expected_gen: int,
    ) -> None:
        if worker is not None:
            disconnect_all(worker.done)
        release(worker)
        if self._workers.get(k) is worker:
            self._workers.pop(k, None)
        if not shiboken6.isValid(self) or self._shut or expected_gen != self._probe_gen:
            return
        if error is not None or not isinstance(result, tuple) or len(result) < 2:
            ok, ms, msg = False, -1, "不可达"
        else:
            ok = bool(result[0])
            ms = int(result[1]) if result[1] is not None else -1
            msg = str(result[2] if len(result) > 2 else "")
        self._probe_results[k] = (ok, ms, msg)
        self._refresh_latency_label(k)
        self.latency_updated.emit(k, ok, ms if ok else None)

    def _cancel_all_probes(self) -> None:
        self._probe_gen += 1
        for key in list(self._workers.keys()):
            wk = self._workers.pop(key)
            wk.cancel()
            disconnect_all(wk.done)
            release(wk)

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        unbind = getattr(self, "_unbind_theme", None)
        self._unbind_theme = None
        if callable(unbind):
            unbind()
        self._cancel_all_probes()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._cancel_all_probes()
        super().closeEvent(event)


# --------------------------------------------------------------------------- VhubCardModel & Delegate & View


def _center_crop_scale(image: QImage, phys_w: int, phys_h: int) -> QImage:
    if image.isNull() or phys_w <= 0 or phys_h <= 0:
        return image
    scaled = image.scaled(phys_w, phys_h, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    sx = max(0, (scaled.width() - phys_w) // 2)
    sy = max(0, (scaled.height() - phys_h) // 2)
    return scaled.copy(sx, sy, min(phys_w, scaled.width()), min(phys_h, scaled.height()))


def _layout_two_line_title(text: str, width: float, font: QFont) -> tuple[str, ...]:
    """Compute word/CJK-aware 2-line wrapped text strings with clean line-2 ellipsis."""
    clean = " ".join(str(text or "").split())
    if not clean or width <= 8.0:
        return ()

    layout = QTextLayout(clean, font)
    opt = QTextOption()
    opt.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    layout.setTextOption(opt)
    layout.beginLayout()
    line1 = layout.createLine()
    lines: list[str] = []
    if line1.isValid():
        line1.setLineWidth(width)
        s1 = line1.textStart()
        n1 = line1.textLength()
        lines.append(clean[s1 : s1 + n1].rstrip())
        rem = clean[s1 + n1 :].lstrip()
        if rem:
            fm = QFontMetricsF(font)
            lines.append(fm.elidedText(rem, Qt.ElideRight, width))
    layout.endLayout()
    return tuple(lines[:2])


def _paint_two_line_title(
    painter: QPainter,
    rect: QRectF,
    text: str,
    font: QFont,
    color: QColor,
    *,
    cached_lines: tuple[str, ...] | None = None,
) -> None:
    """Draw word/CJK-aware 2-line title inside ``rect`` with clean line-2 ellipsis."""
    if rect.width() <= 8.0 or rect.height() <= 8.0:
        return
    lines = cached_lines if cached_lines is not None else _layout_two_line_title(text, rect.width(), font)
    if not lines:
        return

    fm = QFontMetricsF(font)
    line_h = fm.lineSpacing()
    painter.save()
    painter.setFont(font)
    painter.setPen(color)
    for i, line_txt in enumerate(lines[:2]):
        y = rect.top() + i * line_h
        if y + fm.ascent() > rect.bottom() + 1.0:
            break
        painter.drawText(
            QRectF(rect.left(), y, rect.width(), line_h + fm.descent()),
            Qt.AlignLeft | Qt.AlignTop | Qt.TextSingleLine,
            line_txt,
        )
    painter.restore()


def _item_matches_cached_keys(item: Any, keys: set[str]) -> bool:
    if item is None or not keys:
        return False
    vid = str(getattr(item, "video_id", "") or "").strip()
    if vid and vid in keys:
        return True
    sk = str(getattr(item, "site_key", "") or "").strip()
    if sk and vid and f"{sk}:{vid}" in keys:
        return True
    url = str(getattr(item, "url", "") or "").strip()
    if url and url in keys:
        return True
    return False


def _qimage_bytes(image: QImage | None) -> int:
    if image is None or image.isNull():
        return 0
    try:
        return max(0, int(image.sizeInBytes()))
    except (AttributeError, RuntimeError, TypeError):
        return max(0, int(image.width()) * int(image.height()) * 4)


def _pixmap_bytes(pm: QPixmap | None) -> int:
    if pm is None or pm.isNull():
        return 0
    bpp = max(4, int(pm.depth()) // 8)
    return max(0, int(pm.width()) * int(pm.height()) * bpp)


class VhubCardModel(QAbstractListModel):
    """Virtualized model backing the 16:9 video card grid (covers, 150ms fade alpha, resolving state)."""

    ITEM_ROLE = Qt.UserRole + 1
    COVER_IMAGE_ROLE = Qt.UserRole + 2
    COVER_ALPHA_ROLE = Qt.UserRole + 3
    RESOLVING_ROLE = Qt.UserRole + 4
    CACHED_ROLE = Qt.UserRole + 5
    _MAX_COVERS = 160
    _MAX_COVER_BYTES = 48 << 20

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._items: list[Any] = []
        self._covers: OrderedDict[str, QImage] = OrderedDict()
        self._cover_bytes: int = 0
        self._max_covers: int = self._MAX_COVERS
        self._max_cover_bytes: int = self._MAX_COVER_BYTES
        self._fade_alpha: dict[str, float] = {}
        self._fade_start: dict[str, float] = {}
        self._url_rows: dict[str, list[int]] = {}
        self._resolving_url: str = ""
        self._resolve_gen: int = 0
        self._cached_keys: set[str] = set()
        self._cached_checker: Callable[[Any], bool] | None = None

    @property
    def resolve_generation(self) -> int:
        return self._resolve_gen

    def is_resolve_generation_current(self, gen: int) -> bool:
        return bool(self._resolving_url) and int(gen) == self._resolve_gen

    def clear_resolving_if_generation(self, gen: int) -> bool:
        if int(gen) != self._resolve_gen:
            return False
        self.set_resolving_url("")
        return True

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._items)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):  # noqa: N802
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        item = self._items[index.row()]
        if role == Qt.DisplayRole:
            return str(getattr(item, "title", "") or getattr(item, "video_id", ""))
        if role == Qt.ToolTipRole:
            return str(getattr(item, "title", "") or "")
        if role == self.ITEM_ROLE:
            return item
        if role == self.COVER_IMAGE_ROLE:
            curl = str(getattr(item, "cover_url", "") or "")
            img = self._covers.get(curl)
            if img is not None:
                self._covers.move_to_end(curl)
            return img
        if role == self.COVER_ALPHA_ROLE:
            curl = str(getattr(item, "cover_url", "") or "")
            return self._fade_alpha.get(curl, 1.0 if curl in self._covers else 0.0)
        if role == self.RESOLVING_ROLE:
            url = str(getattr(item, "url", "") or "")
            return bool(self._resolving_url and url == self._resolving_url)
        if role == self.CACHED_ROLE:
            return self.is_cached(index.row())
        return None

    def set_items(self, items: Sequence[Any]) -> None:
        self.beginResetModel()
        self._items = list(items or ())
        self._url_rows.clear()
        self._resolve_gen += 1
        for row, it in enumerate(self._items):
            curl = str(getattr(it, "cover_url", "") or "")
            if curl:
                self._url_rows.setdefault(curl, []).append(row)
        self.endResetModel()

    def append_items(self, items: Sequence[Any]) -> None:
        new_items = list(items or ())
        if not new_items:
            return
        start = len(self._items)
        end = start + len(new_items) - 1
        self.beginInsertRows(QModelIndex(), start, end)
        for offset, it in enumerate(new_items):
            row = start + offset
            self._items.append(it)
            curl = str(getattr(it, "cover_url", "") or "")
            if curl:
                self._url_rows.setdefault(curl, []).append(row)
        self.endInsertRows()

    def items(self) -> list[Any]:
        return list(self._items)

    def item_at(self, row: int) -> Any | None:
        if 0 <= row < len(self._items):
            return self._items[row]
        return None

    def row_for_url(self, url: str) -> int:
        if not url:
            return -1
        for row, it in enumerate(self._items):
            if str(getattr(it, "url", "") or "") == url:
                return row
        return -1

    def cover_image(self, cover_url: str) -> QImage | None:
        img = self._covers.get(cover_url)
        if img is not None:
            self._covers.move_to_end(cover_url)
        return img

    def cover_alpha(self, cover_url: str) -> float:
        return self._fade_alpha.get(cover_url, 1.0 if cover_url in self._covers else 0.0)

    def has_cover_url(self, cover_url: str) -> bool:
        return bool(cover_url and cover_url in self._url_rows)

    def active_cover_urls(self) -> set[str]:
        return set(self._url_rows.keys())

    def cover_cache_count(self) -> int:
        return len(self._covers)

    def cover_cache_bytes(self) -> int:
        return self._cover_bytes

    def set_cover_cache_limits(
        self,
        *,
        max_items: int | None = None,
        max_bytes: int | None = None,
    ) -> None:
        if max_items is not None:
            self._max_covers = max(0, int(max_items))
        if max_bytes is not None:
            self._max_cover_bytes = max(0, int(max_bytes))
        self._evict_cover_cache()

    def _evict_cover_cache(self) -> int:
        evicted = 0
        while self._covers and (
            len(self._covers) > self._max_covers
            or (
                self._max_cover_bytes > 0
                and self._cover_bytes > self._max_cover_bytes
                and len(self._covers) > 1
            )
        ):
            old_url, old_img = self._covers.popitem(last=False)
            self._cover_bytes = max(0, self._cover_bytes - _qimage_bytes(old_img))
            self._fade_alpha.pop(old_url, None)
            self._fade_start.pop(old_url, None)
            evicted += 1
        return evicted

    def prune_covers(self, keep_urls: set[str] | frozenset[str] | None = None) -> int:
        """Evict cached cover images not present in ``keep_urls``."""
        if not self._covers:
            return 0
        keep = set(keep_urls or ())
        if not keep:
            n = len(self._covers)
            self.clear_covers()
            return n
        removed = 0
        for url in [u for u in self._covers if u not in keep]:
            old_img = self._covers.pop(url, None)
            if old_img is not None:
                self._cover_bytes = max(0, self._cover_bytes - _qimage_bytes(old_img))
                removed += 1
            self._fade_alpha.pop(url, None)
            self._fade_start.pop(url, None)
        return removed

    def set_cover_image(self, cover_url: str, image: QImage, *, animate: bool = True) -> list[int]:
        if not cover_url or image is None or image.isNull():
            return []
        if self._max_covers <= 0:
            return []
        already = cover_url in self._covers
        if already:
            self._cover_bytes = max(0, self._cover_bytes - _qimage_bytes(self._covers[cover_url]))
        self._covers[cover_url] = image
        self._cover_bytes += _qimage_bytes(image)
        self._covers.move_to_end(cover_url)
        self._evict_cover_cache()
        if animate and not already:
            self._fade_alpha[cover_url] = 0.0
            self._fade_start[cover_url] = time.perf_counter()
        else:
            self._fade_alpha[cover_url] = 1.0
            self._fade_start.pop(cover_url, None)
        rows = self._url_rows.get(cover_url, [])
        for r in rows:
            idx = self.index(r, 0)
            self.dataChanged.emit(idx, idx, [self.COVER_IMAGE_ROLE, self.COVER_ALPHA_ROLE])
        return list(rows)

    def clear_covers(self) -> None:
        self._covers.clear()
        self._cover_bytes = 0
        self._fade_alpha.clear()
        self._fade_start.clear()

    def has_active_fades(self) -> bool:
        return bool(self._fade_start)

    def step_fades(self, now: float, duration_ms: int) -> bool:
        if not self._fade_start:
            return False
        dur_s = max(0.0, float(duration_ms) / 1000.0)
        done_urls: list[str] = []
        changed_rows: set[int] = set()
        for curl, t0 in list(self._fade_start.items()):
            if dur_s <= 1e-4:
                alpha = 1.0
            else:
                raw = max(0.0, min(1.0, (now - t0) / dur_s))
                # Ease-out cubic for gentle arrival
                alpha = 1.0 - (1.0 - raw) ** 3
            self._fade_alpha[curl] = alpha
            changed_rows.update(self._url_rows.get(curl, ()))
            if alpha >= 0.995:
                self._fade_alpha[curl] = 1.0
                done_urls.append(curl)
        for curl in done_urls:
            self._fade_start.pop(curl, None)
        for r in changed_rows:
            if 0 <= r < len(self._items):
                idx = self.index(r, 0)
                self.dataChanged.emit(idx, idx, [self.COVER_ALPHA_ROLE])
        return bool(self._fade_start)

    def resolving_url(self) -> str:
        return self._resolving_url

    def is_resolving(self, row: int) -> bool:
        it = self.item_at(row)
        return bool(it is not None and self._resolving_url and str(getattr(it, "url", "")) == self._resolving_url)

    def set_resolving_url(self, url: str) -> None:
        clean = str(url or "")
        if clean == self._resolving_url:
            return
        old = self._resolving_url
        self._resolving_url = clean
        self._resolve_gen += 1
        for target in (old, clean):
            if target:
                r = self.row_for_url(target)
                if r >= 0:
                    idx = self.index(r, 0)
                    self.dataChanged.emit(idx, idx, [self.RESOLVING_ROLE])

    def set_cached_keys(self, keys: Sequence[str] | set[str] | frozenset[str] | None) -> None:
        new_keys = {str(k).strip() for k in (keys or ()) if str(k).strip()}
        if new_keys == self._cached_keys:
            return
        self._cached_keys = new_keys
        if self._items:
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(len(self._items) - 1, 0),
                [self.CACHED_ROLE],
            )

    def set_cached_checker(self, checker: Callable[[Any], bool] | None) -> None:
        self._cached_checker = checker
        if self._items:
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(len(self._items) - 1, 0),
                [self.CACHED_ROLE],
            )

    def is_cached(self, row: int) -> bool:
        item = self.item_at(row)
        if item is None:
            return False
        if callable(self._cached_checker):
            try:
                if self._cached_checker(item):
                    return True
            except Exception:  # noqa: BLE001
                pass
        return _item_matches_cached_keys(item, self._cached_keys)


class VhubCardDelegate(QStyledItemDelegate):
    """HiDPI supersampled anti-burr 16:9 card painter with fade-in, hover lift, scrim & resolving overlay."""

    _MAX_PIXMAP_CACHE = 128
    _MAX_PIXMAP_BYTES = 48 << 20
    _MAX_TITLE_CACHE = 512
    _DL_BTN_SIZE = 28
    _DL_BTN_MARGIN = 8

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._card_w = 296
        self._cover_h = 167
        self._footer_h = 58
        self._cell_w = self._card_w + _CELL_PAD_X * 2
        self._cell_h = self._cover_h + self._footer_h + _CELL_PAD_TOP + _CELL_PAD_BOT
        self._pixmap_cache: OrderedDict[tuple[str, int, int], QPixmap] = OrderedDict()
        self._pixmap_cache_bytes: int = 0
        self._max_pixmap_cache: int = self._MAX_PIXMAP_CACHE
        self._max_pixmap_bytes: int = self._MAX_PIXMAP_BYTES
        self._title_cache: OrderedDict[tuple[str, int, str, float, int], tuple[str, ...]] = OrderedDict()
        self._hover_provider: Callable[[int], float] | None = None
        self._resolve_phase_provider: Callable[[], float] | None = None
        self._preview_row_provider: Callable[[], int] | None = None
        self._site_label_provider: Callable[[Any], str] | None = None
        self._cached_provider: Callable[[Any], bool] | None = None
        self._dl_hover_row_provider: Callable[[], int] | None = None
        self._cached_keys: set[str] = set()
        self._preview_enabled: bool = False

    def set_providers(
        self,
        *,
        hover_provider: Callable[[int], float] | None = None,
        resolve_phase_provider: Callable[[], float] | None = None,
        preview_row_provider: Callable[[], int] | None = None,
        site_label_provider: Callable[[Any], str] | None = None,
        cached_provider: Callable[[Any], bool] | None = None,
        dl_hover_row_provider: Callable[[], int] | None = None,
    ) -> None:
        if hover_provider is not None:
            self._hover_provider = hover_provider
        if resolve_phase_provider is not None:
            self._resolve_phase_provider = resolve_phase_provider
        if preview_row_provider is not None:
            self._preview_row_provider = preview_row_provider
        if site_label_provider is not None:
            self._site_label_provider = site_label_provider
        if cached_provider is not None:
            self._cached_provider = cached_provider
        if dl_hover_row_provider is not None:
            self._dl_hover_row_provider = dl_hover_row_provider

    def set_cached_keys(self, keys: Sequence[str] | set[str] | frozenset[str] | None) -> None:
        self._cached_keys = {str(k).strip() for k in (keys or ()) if str(k).strip()}

    def download_button_rect(self, option_rect: QRect | QRectF, *, hover_t: float = 0.0) -> QRect:
        """Return the 28x28 quick-cache download button hit rect in the top-right corner of the thumbnail."""
        cell = option_rect.toRect() if isinstance(option_rect, QRectF) else QRect(option_rect)
        if cell.isEmpty():
            return QRect()
        card_left = cell.left() + _CELL_PAD_X
        card_w = max(120, cell.width() - _CELL_PAD_X * 2)
        lift_y = int(round(-2.0 * max(0.0, min(1.0, float(hover_t)))))
        cover_top = cell.top() + _CELL_PAD_TOP + lift_y
        size = self._DL_BTN_SIZE
        margin = self._DL_BTN_MARGIN
        return QRect(card_left + card_w - size - margin, cover_top + margin, size, size)

    def set_preview_enabled(self, enabled: bool) -> None:
        self._preview_enabled = bool(enabled)

    def set_card_metrics(self, card_w: int, cover_h: int, footer_h: int, cell_w: int, cell_h: int) -> None:
        new_card_w = int(card_w)
        new_cover_h = int(cover_h)
        if new_card_w != self._card_w or new_cover_h != self._cover_h:
            self._clear_pixmap_cache()
        self._card_w = new_card_w
        self._cover_h = new_cover_h
        self._footer_h = int(footer_h)
        self._cell_w = int(cell_w)
        self._cell_h = int(cell_h)

    def _clear_pixmap_cache(self) -> None:
        self._pixmap_cache.clear()
        self._pixmap_cache_bytes = 0

    def pixmap_cache_count(self) -> int:
        return len(self._pixmap_cache)

    def pixmap_cache_bytes(self) -> int:
        return self._pixmap_cache_bytes

    def set_pixmap_cache_limits(
        self,
        *,
        max_items: int | None = None,
        max_bytes: int | None = None,
    ) -> None:
        if max_items is not None:
            self._max_pixmap_cache = max(0, int(max_items))
        if max_bytes is not None:
            self._max_pixmap_bytes = max(0, int(max_bytes))
        self._evict_pixmap_cache()

    def _evict_pixmap_cache(self) -> int:
        evicted = 0
        while self._pixmap_cache and (
            len(self._pixmap_cache) > self._max_pixmap_cache
            or (
                self._max_pixmap_bytes > 0
                and self._pixmap_cache_bytes > self._max_pixmap_bytes
                and len(self._pixmap_cache) > 1
            )
        ):
            _old_key, old_pm = self._pixmap_cache.popitem(last=False)
            self._pixmap_cache_bytes = max(0, self._pixmap_cache_bytes - _pixmap_bytes(old_pm))
            evicted += 1
        return evicted

    def prune_pixmap_cache(self, keep_urls: set[str] | frozenset[str] | None = None) -> int:
        """Evict cached cover pixmaps whose source URL is not in ``keep_urls``."""
        if not self._pixmap_cache:
            return 0
        keep = set(keep_urls or ())
        if not keep:
            n = len(self._pixmap_cache)
            self._clear_pixmap_cache()
            return n
        removed = 0
        for key in [k for k in self._pixmap_cache if k[0] not in keep]:
            old_pm = self._pixmap_cache.pop(key, None)
            if old_pm is not None:
                self._pixmap_cache_bytes = max(0, self._pixmap_cache_bytes - _pixmap_bytes(old_pm))
                removed += 1
        return removed

    def clear_cache(self) -> None:
        self._clear_pixmap_cache()
        self._title_cache.clear()

    def apply_theme(self) -> None:
        self._title_cache.clear()

    def sizeHint(self, _option, _index) -> QSize:  # noqa: N802
        return QSize(self._cell_w, self._cell_h)

    def _cached_two_line_title(self, text: str, width: float, font: QFont) -> tuple[str, ...]:
        width_px = int(round(width))
        if width_px <= 8:
            return ()
        key = (text, width_px, font.family(), round(float(font.pointSizeF()), 1), int(font.weight()))
        cached = self._title_cache.get(key)
        if cached is not None:
            self._title_cache.move_to_end(key)
            return cached
        lines = _layout_two_line_title(text, float(width_px), font)
        self._title_cache[key] = lines
        self._title_cache.move_to_end(key)
        while len(self._title_cache) > self._MAX_TITLE_CACHE:
            self._title_cache.popitem(last=False)
        return lines

    def _supersampled_pixmap(self, cover_url: str, image: QImage, cover_w: int, cover_h: int, dpr: float) -> QPixmap:
        dpr_key = round(max(1.0, min(3.0, dpr)), 2)
        phys_w = max(1, math.ceil(cover_w * dpr_key))
        phys_h = max(1, math.ceil(cover_h * dpr_key))
        key = (cover_url, phys_w, phys_h)
        pm = self._pixmap_cache.get(key)
        if pm is not None and not pm.isNull():
            if abs(pm.devicePixelRatio() - dpr_key) > 0.005:
                pm.setDevicePixelRatio(dpr_key)
            self._pixmap_cache.move_to_end(key)
            return pm
        cropped = _center_crop_scale(image, phys_w, phys_h)
        pm = QPixmap.fromImage(cropped)
        pm.setDevicePixelRatio(dpr_key)
        if self._max_pixmap_cache <= 0:
            return pm
        if key in self._pixmap_cache:
            self._pixmap_cache_bytes = max(0, self._pixmap_cache_bytes - _pixmap_bytes(self._pixmap_cache[key]))
        self._pixmap_cache[key] = pm
        self._pixmap_cache_bytes += _pixmap_bytes(pm)
        self._pixmap_cache.move_to_end(key)
        self._evict_pixmap_cache()
        return pm

    @staticmethod
    def _badge_palette(badge_text: str) -> tuple[QColor, QColor, QColor]:
        """Return (bg, border, fg) using borderless theme-derived scrim tokens (strictly zero cyan)."""
        low = badge_text.lower()
        scrim, _strong, fg, warm = _scrim_colors()
        clear = QColor(0, 0, 0, 0)
        if any(tok in low for tok in ("字幕", "4k", "uhd", "中文", "无码", "破解")):
            return (scrim, clear, warm)
        return (scrim, clear, fg)

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:  # noqa: N802
        item = index.data(VhubCardModel.ITEM_ROLE)
        if item is None:
            return

        painter.save()
        painter.setRenderHints(
            QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing,
            True,
        )

        # Compute real DPR for HiDPI anti-burr supersampling
        dev = painter.device()
        dpr = float(dev.devicePixelRatioF()) if (dev is not None and hasattr(dev, "devicePixelRatioF")) else 0.0
        if dpr <= 0.0 and option.widget is not None:
            dpr = float(option.widget.devicePixelRatioF() or 1.0)
        dpr = max(1.0, min(3.0, dpr or 1.0))

        row = index.row()
        hover_t = float(self._hover_provider(row)) if callable(self._hover_provider) else (
            1.0 if bool(option.state & QStyle.State_MouseOver) else 0.0
        )
        hover_t = max(0.0, min(1.0, hover_t))
        resolving = bool(index.data(VhubCardModel.RESOLVING_ROLE))

        cell = option.rect
        card_left = cell.left() + _CELL_PAD_X
        card_w = max(120, cell.width() - _CELL_PAD_X * 2)
        cover_h = self._cover_h
        lift_y = -2.0 * hover_t
        cover_top = float(cell.top() + _CELL_PAD_TOP) + lift_y

        cover_rect = QRectF(float(card_left), cover_top, float(card_w), float(cover_h))
        aligned_cover = cover_rect.adjusted(0.5, 0.5, -0.5, -0.5)
        cover_path = QPainterPath()
        cover_path.addRoundedRect(aligned_cover, _COVER_RADIUS, _COVER_RADIUS)

        # 1. Cover surface backdrop (visible before image arrives or during 150ms fade-in)
        bg_grad = QLinearGradient(aligned_cover.topLeft(), aligned_cover.bottomRight())
        bg_grad.setColorAt(0.0, studio_theme.color("card2"))
        bg_grad.setColorAt(1.0, studio_theme.color("surface"))
        painter.fillPath(cover_path, bg_grad)

        # 2. Clipped cover pixmap + bottom scrim + duration + badge + hover/resolving overlays
        painter.save()
        painter.setClipPath(cover_path)

        cover_url = str(getattr(item, "cover_url", "") or "")
        cover_img = index.data(VhubCardModel.COVER_IMAGE_ROLE)
        fade_alpha = float(index.data(VhubCardModel.COVER_ALPHA_ROLE) or 0.0)

        if isinstance(cover_img, QImage) and not cover_img.isNull() and fade_alpha > 0.01:
            pm = self._supersampled_pixmap(cover_url, cover_img, int(round(card_w)), int(round(cover_h)), dpr)
            painter.save()
            painter.setOpacity(max(0.0, min(1.0, fade_alpha)))
            painter.drawPixmap(aligned_cover, pm, QRectF(0.0, 0.0, float(pm.width()), float(pm.height())))
            painter.restore()
        else:
            # Subtle centered film icon placeholder while cover decodes
            ph_pm = studio_theme.pixmap("film", "subtle", 24, dpr=dpr)
            px = aligned_cover.center().x() - 12.0
            py = aligned_cover.center().y() - 12.0
            painter.save()
            painter.setOpacity(0.45)
            painter.drawPixmap(QPointF(px, py), ph_pm)
            painter.restore()

        # Bottom gradient scrim over lower 36% of cover
        scrim_h = aligned_cover.height() * 0.36
        scrim_r = QRectF(aligned_cover.left(), aligned_cover.bottom() - scrim_h, aligned_cover.width(), scrim_h + 1.0)
        scrim_g = QLinearGradient(scrim_r.topLeft(), scrim_r.bottomLeft())
        scrim_g.setColorAt(0.0, QColor(0, 0, 0, 0))
        scrim_g.setColorAt(1.0, QColor(0, 0, 0, 175))
        painter.fillRect(scrim_r, scrim_g)

        scrim_bg, strong_scrim_bg, scrim_fg, scrim_warm = _scrim_colors()

        # Bottom-right duration scrim (mono_font 8.5pt bold, borderless theme scrim)
        duration = str(getattr(item, "duration", "") or "").strip()
        dur_w = 0.0
        if duration:
            mf = mono_font(8.5, bold=True)
            mfm = QFontMetricsF(mf)
            dw = math.ceil(mfm.horizontalAdvance(duration)) + 12.0
            dh = max(20.0, math.ceil(mfm.height()) + 5.0)
            dur_r = QRectF(aligned_cover.right() - dw - 8.0, aligned_cover.bottom() - dh - 7.0, dw, dh)
            dur_path = QPainterPath()
            dur_path.addRoundedRect(dur_r, 5.0, 5.0)
            painter.fillPath(dur_path, scrim_bg)
            painter.setFont(mf)
            painter.setPen(scrim_fg)
            painter.drawText(dur_r, Qt.AlignCenter | Qt.TextSingleLine, duration)
            dur_w = dw

        # Bottom-left badge scrim ("中文字幕" / "4K" / "HD" / "无码", borderless theme scrim)
        badge = str(getattr(item, "badge", "") or "").strip()
        if badge:
            bf = QFont(option.font)
            bf.setPointSizeF(7.8)
            bf.setWeight(QFont.Weight.DemiBold)
            bfm = QFontMetricsF(bf)
            max_bw = max(36.0, aligned_cover.width() - dur_w - 28.0)
            raw_bw = math.ceil(bfm.horizontalAdvance(badge)) + 14.0
            bw = min(max_bw, max(34.0, raw_bw))
            bh = max(20.0, math.ceil(bfm.height()) + 5.0)
            shown_badge = badge if raw_bw <= max_bw else bfm.elidedText(badge, Qt.ElideRight, max(12.0, bw - 12.0))
            br = QRectF(aligned_cover.left() + 8.0, aligned_cover.bottom() - bh - 7.0, bw, bh)
            bp = QPainterPath()
            bp.addRoundedRect(br, 5.0, 5.0)
            b_bg, _b_edge, b_fg = self._badge_palette(badge)
            painter.fillPath(bp, b_bg)
            painter.setFont(bf)
            painter.setPen(b_fg)
            painter.drawText(br, Qt.AlignCenter | Qt.TextSingleLine, shown_badge)

        # Top-right site short-title badge (positioned cleanly left of the quick-cache button)
        site_label = (
            str(self._site_label_provider(item) or "").strip()
            if callable(self._site_label_provider)
            else ""
        )
        if site_label:
            sf = QFont(option.font)
            sf.setPointSizeF(7.6)
            sf.setWeight(QFont.Weight.DemiBold)
            sfm = QFontMetricsF(sf)
            max_sw = max(36.0, aligned_cover.width() * 0.42)
            raw_sw = math.ceil(sfm.horizontalAdvance(site_label)) + 14.0
            sw = min(max_sw, max(32.0, raw_sw))
            sh = max(20.0, math.ceil(sfm.height()) + 5.0)
            shown_site = (
                site_label
                if raw_sw <= max_sw
                else sfm.elidedText(site_label, Qt.ElideRight, max(12.0, sw - 12.0))
            )
            sr = QRectF(
                aligned_cover.right() - sw - self._DL_BTN_SIZE - 14.0,
                aligned_cover.top() + 8.0,
                sw,
                sh,
            )
            sp_path = QPainterPath()
            sp_path.addRoundedRect(sr, 5.0, 5.0)
            painter.fillPath(sp_path, scrim_bg)
            painter.setFont(sf)
            painter.setPen(scrim_fg)
            painter.drawText(sr, Qt.AlignCenter | Qt.TextSingleLine, shown_site)

        is_cached = bool(index.data(VhubCardModel.CACHED_ROLE))
        if not is_cached and callable(self._cached_provider):
            try:
                is_cached = bool(self._cached_provider(item))
            except Exception:  # noqa: BLE001
                is_cached = False
        if not is_cached and self._cached_keys:
            is_cached = _item_matches_cached_keys(item, self._cached_keys)

        active_preview_row = (
            int(self._preview_row_provider())
            if callable(self._preview_row_provider)
            else -1
        )
        preview_running = active_preview_row == row and not resolving

        # Hover micro-play cue (hidden while live hover preview occupies the cover)
        if hover_t > 0.02 and not resolving and not preview_running:
            hover_tint = QColor(strong_scrim_bg.red(), strong_scrim_bg.green(), strong_scrim_bg.blue(), int(round(38 * hover_t)))
            painter.fillRect(aligned_cover, hover_tint)
            painter.save()
            painter.setOpacity(hover_t)
            cx = aligned_cover.center().x()
            cy = aligned_cover.center().y()
            rad = 19.0
            ring_fg = QColor(scrim_fg)
            ring_fg.setAlpha(175)
            painter.setBrush(strong_scrim_bg)
            painter.setPen(QPen(ring_fg, 1.4))
            painter.drawEllipse(QPointF(cx, cy), rad, rad)
            tri = QPolygonF([
                QPointF(cx - 4.8, cy - 7.4),
                QPointF(cx - 4.8, cy + 7.4),
                QPointF(cx + 8.0, cy),
            ])
            painter.setPen(Qt.NoPen)
            painter.setBrush(scrim_fg)
            painter.drawPolygon(tri)
            painter.restore()

        # Top-left "已缓存" pill badge (zero hardcoded hex; WCAG >= 4.5:1 across all 4 themes)
        cached_badge_w = 0.0
        if is_cached and not resolving:
            cf = QFont(option.font)
            cf.setPointSizeF(7.6)
            cf.setWeight(QFont.Weight.DemiBold)
            cfm = QFontMetricsF(cf)
            ctxt = "已缓存"
            cw = math.ceil(cfm.horizontalAdvance(ctxt)) + 16.0
            ch = max(20.0, math.ceil(cfm.height()) + 5.0)
            cr = QRectF(aligned_cover.left() + 8.0, aligned_cover.top() + 8.0, cw, ch)
            cp = QPainterPath()
            cp.addRoundedRect(cr, 5.0, 5.0)
            ok_col = studio_theme.color("ok")
            base_ink = QColor(strong_scrim_bg.red(), strong_scrim_bg.green(), strong_scrim_bg.blue())
            ok_bg_solid = lerp_color(base_ink, ok_col, 0.22)
            ok_bg = QColor(ok_bg_solid.red(), ok_bg_solid.green(), ok_bg_solid.blue(), 224)
            ok_fg = _ensure_wcag_contrast(ok_col, ok_bg_solid, 6.5)
            ok_edge = QColor(ok_fg.red(), ok_fg.green(), ok_fg.blue(), 140)
            painter.fillPath(cp, ok_bg)
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(ok_edge, 1.0))
            painter.drawPath(cp)
            painter.setFont(cf)
            painter.setPen(ok_fg)
            painter.drawText(cr, Qt.AlignCenter | Qt.TextSingleLine, ctxt)
            cached_badge_w = cw

        # Compact subtle badge ONLY while muted hover preview is actively running on this row
        if preview_running:
            pf = QFont(option.font)
            pf.setPointSizeF(7.6)
            pf.setWeight(QFont.Weight.DemiBold)
            pfm = QFontMetricsF(pf)
            ptxt = "静音预览"
            pw = math.ceil(pfm.horizontalAdvance(ptxt)) + 14.0
            ph = max(20.0, math.ceil(pfm.height()) + 5.0)
            px_left = aligned_cover.left() + 8.0 + (cached_badge_w + 6.0 if cached_badge_w > 0 else 0.0)
            pr = QRectF(px_left, aligned_cover.top() + 8.0, pw, ph)
            pp = QPainterPath()
            pp.addRoundedRect(pr, 5.0, 5.0)
            painter.fillPath(pp, scrim_bg)
            painter.setFont(pf)
            painter.setPen(scrim_warm)
            painter.drawText(pr, Qt.AlignCenter | Qt.TextSingleLine, ptxt)

        # Top-right subtle quick-cache download button (always hit-testable, brighter on hover)
        if not resolving:
            dl_rect = QRectF(self.download_button_rect(cell, hover_t=hover_t))
            dl_hovered = (
                callable(self._dl_hover_row_provider)
                and int(self._dl_hover_row_provider()) == row
            )
            dl_alpha = 0.96 if (dl_hovered or hover_t > 0.05) else 0.68
            painter.save()
            painter.setOpacity(dl_alpha)
            dl_path = QPainterPath()
            dl_path.addRoundedRect(dl_rect, 7.0, 7.0)
            if dl_hovered:
                acc_c = studio_theme.color("accent")
                btn_bg = QColor(acc_c.red(), acc_c.green(), acc_c.blue(), 232)
                icon_col = _ensure_wcag_contrast(studio_theme.color("accent_fg"), acc_c, 4.5)
                edge_col = QColor(acc_c)
            else:
                btn_bg = strong_scrim_bg
                if is_cached:
                    base_ink = QColor(strong_scrim_bg.red(), strong_scrim_bg.green(), strong_scrim_bg.blue())
                    icon_col = _ensure_wcag_contrast(studio_theme.color("ok"), base_ink, 6.5)
                else:
                    icon_col = scrim_fg
                edge_col = QColor(icon_col.red(), icon_col.green(), icon_col.blue(), 110)
            painter.fillPath(dl_path, btn_bg)
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(edge_col, 1.0))
            painter.drawPath(dl_path)
            icon_name = "check" if is_cached else "download"
            dl_pm = studio_theme.pixmap(
                icon_name,
                "text",
                14,
                color_override=icon_col.name(),
                dpr=dpr,
            )
            ix = dl_rect.center().x() - 7.0
            iy = dl_rect.center().y() - 7.0
            painter.drawPixmap(QPointF(ix, iy), dl_pm)
            painter.restore()

        # In-place stream resolving overlay
        if resolving:
            painter.fillRect(aligned_cover, strong_scrim_bg)
            cx = aligned_cover.center().x()
            cy = aligned_cover.center().y() - 10.0
            sp_r = QRectF(cx - 13.0, cy - 13.0, 26.0, 26.0)
            painter.setBrush(Qt.NoBrush)
            track_fg = QColor(scrim_fg)
            track_fg.setAlpha(48)
            painter.setPen(QPen(track_fg, 2.2))
            painter.drawEllipse(sp_r)
            phase = float(self._resolve_phase_provider()) if callable(self._resolve_phase_provider) else 0.0
            start_angle = int(round((phase * 360.0) * 16.0))
            span_angle = -110 * 16
            painter.setPen(QPen(scrim_fg, 2.4, Qt.SolidLine, Qt.RoundCap))
            painter.drawArc(sp_r, start_angle, span_angle)

            rf = QFont(option.font)
            rf.setPointSizeF(8.6)
            rf.setWeight(QFont.Weight.DemiBold)
            painter.setFont(rf)
            painter.setPen(scrim_fg)
            label_r = QRectF(aligned_cover.left() + 8.0, cy + 20.0, aligned_cover.width() - 16.0, 22.0)
            painter.drawText(label_r, Qt.AlignCenter | Qt.TextSingleLine, "解析媒体流… · 点击取消")

        painter.restore()  # end cover_path clip

        # 3. Crisp 1px hairline border at 0.5px offset (anti-burr outer rim + hover luminous glow)
        if resolving:
            border_col = studio_theme.color("accent")
            border_w = 1.4
        else:
            ink_edge = studio_theme.color("text")
            rest_col = QColor(ink_edge.red(), ink_edge.green(), ink_edge.blue(), 26 if studio_theme.is_dark else 24)
            glow_col = QColor(ink_edge.red(), ink_edge.green(), ink_edge.blue(), 128 if studio_theme.is_dark else 108)
            border_col = lerp_color(rest_col, glow_col, hover_t)
            border_w = 1.0
            if hover_t > 0.02:
                halo = QColor(
                    ink_edge.red(),
                    ink_edge.green(),
                    ink_edge.blue(),
                    int(round((26 if studio_theme.is_dark else 20) * hover_t)),
                )
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(halo, 2.6))
                painter.drawPath(cover_path)

        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(border_col, border_w))
        painter.drawPath(cover_path)

        # 4. 2-Line aligned title footer (never lifted out of place; stays cleanly anchored below cover)
        title_font = QFont(option.font)
        title_font.setWeight(QFont.Weight.Medium)
        title_top = float(cell.top() + _CELL_PAD_TOP + cover_h + 7)
        title_h = max(36.0, float(self._footer_h - 8))
        title_rect = QRectF(float(card_left + 2), title_top, float(card_w - 4), title_h)
        title_text = str(getattr(item, "title", "") or getattr(item, "code", "") or getattr(item, "video_id", ""))
        title_col = _ensure_wcag_contrast(studio_theme.color("text"), studio_theme.color("bg"), 4.5)
        cached_lines = self._cached_two_line_title(title_text, title_rect.width(), title_font)
        _paint_two_line_title(painter, title_rect, title_text, title_font, title_col, cached_lines=cached_lines)

        painter.restore()


class VhubCardView(QListView):
    """Responsive 16:9 card list view with hover spring tracking, 150ms cover fade & 0% idle CPU."""

    metrics_changed = Signal(int, int, int, int)          # cols, card_w, cover_h, footer_h
    hovered_row_changed = Signal(int)                     # row index, or -1 when pointer leaves cards
    card_activated = Signal(QModelIndex)                  # normal card click (never emitted for download button)
    download_requested = Signal(QModelIndex)              # quick-cache download icon clicked
    card_context_menu_requested = Signal(QModelIndex, QPoint)  # right-click on a valid card (index, global_pos)

    def __init__(self, model: VhubCardModel, delegate: VhubCardDelegate, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("vhubCardView")
        self._card_model = model
        self._card_delegate = delegate
        self.setModel(model)
        self.setItemDelegate(delegate)

        self.setViewMode(QListView.IconMode)
        self.setResizeMode(QListView.Adjust)
        self.setMovement(QListView.Static)
        self.setUniformItemSizes(True)
        self.setSpacing(0)
        self.setWrapping(True)
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.setFrameShape(QFrame.NoFrame)
        self.setSelectionMode(QAbstractItemView.NoSelection)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.verticalScrollBar().setSingleStep(36)
        self.setStyleSheet("QListView#vhubCardView { background: transparent; border: none; }")
        self.setAccessibleName("视频列表")
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_custom_context_menu)
        self.clicked.connect(self.card_activated.emit)

        self._hovered_row: int = -1
        self._dl_hovered_row: int = -1
        self._dl_pressed_row: int = -1
        self._hover_vals: dict[int, float] = {}
        self._resolve_phase: float = 0.0
        self._last_ts: float | None = None
        self._cols: int = 3
        self._card_w: int = 296
        self._cover_h: int = 167
        self._footer_h: int = 58
        self._clock = bind_frame_clock(self, self._on_frame_tick)

        delegate.set_providers(
            hover_provider=self._hover_value_for,
            resolve_phase_provider=lambda: self._resolve_phase,
            dl_hover_row_provider=lambda: self._dl_hovered_row,
        )
        self._unbind_theme: Callable[[], None] | None = None
        _bind_theme_changed(self, "apply_theme")
        self._card_model.modelReset.connect(self._on_model_reset)
        self.viewport().installEventFilter(self)
        self._sync_grid_metrics()

    def _on_model_reset(self) -> None:
        had_hover = self._hovered_row != -1
        self._hovered_row = -1
        self._dl_hovered_row = -1
        self._dl_pressed_row = -1
        self._hover_vals.clear()
        if had_hover:
            self.hovered_row_changed.emit(-1)
        self.sync_animation_state()

    def apply_theme(self) -> None:
        self._card_delegate.apply_theme()
        self.viewport().update()
        self.update()

    def _hover_value_for(self, row: int) -> float:
        return self._hover_vals.get(row, 0.0)

    def current_columns(self) -> int:
        return self._cols

    def card_size(self) -> QSize:
        return QSize(self._card_w, self._cover_h + self._footer_h)

    def hovered_row(self) -> int:
        return self._hovered_row

    def cover_rect_for_row(self, row: int) -> QRect:
        """Return viewport-relative 16:9 cover rect for ``row`` (inset 1px inside card border)."""
        if not (0 <= row < self._card_model.rowCount()):
            return QRect()
        cell = self.visualRect(self._card_model.index(row, 0))
        if cell.isEmpty():
            return QRect()
        hover_t = self._hover_vals.get(row, 1.0 if row == self._hovered_row else 0.0)
        card_left = cell.left() + _CELL_PAD_X
        card_w = max(120, cell.width() - _CELL_PAD_X * 2)
        cover_top = cell.top() + _CELL_PAD_TOP - int(round(2.0 * hover_t))
        return QRect(card_left + 1, cover_top + 1, max(1, card_w - 2), max(1, self._cover_h - 2))

    def set_cached_keys(self, keys: Sequence[str] | set[str] | frozenset[str] | None) -> None:
        self._card_model.set_cached_keys(keys)
        self._card_delegate.set_cached_keys(keys)
        self.viewport().update()

    def card_at_index(self, index: QModelIndex) -> Any | None:
        if not index.isValid():
            return None
        return self._card_model.item_at(index.row())

    def download_button_rect(self, option_rect: QRect | QRectF, *, hover_t: float = 0.0) -> QRect:
        return self._card_delegate.download_button_rect(option_rect, hover_t=hover_t)

    def download_button_rect_for_row(self, row: int) -> QRect:
        """Return viewport-relative 28x28 quick-cache button rect for ``row``."""
        if not (0 <= row < self._card_model.rowCount()):
            return QRect()
        cell = self.visualRect(self._card_model.index(row, 0))
        if cell.isEmpty():
            return QRect()
        hover_t = self._hover_vals.get(row, 0.0)
        return self._card_delegate.download_button_rect(cell, hover_t=hover_t)

    def _is_point_in_download_button(self, index: QModelIndex, pos: QPoint) -> bool:
        if not index.isValid():
            return False
        row = index.row()
        if self._card_model.is_resolving(row):
            return False
        cell = self.visualRect(index)
        if cell.isEmpty():
            return False
        hover_t = self._hover_vals.get(row, 0.0)
        if self._card_delegate.download_button_rect(cell, hover_t=hover_t).contains(pos):
            return True
        if hover_t > 0.01 and self._card_delegate.download_button_rect(cell, hover_t=0.0).contains(pos):
            return True
        return False

    def _set_dl_hovered_row(self, row: int) -> None:
        if row == self._dl_hovered_row:
            return
        prev = self._dl_hovered_row
        self._dl_hovered_row = row
        for r in (prev, row):
            if 0 <= r < self._card_model.rowCount():
                self.update(self._card_model.index(r, 0))

    def _on_custom_context_menu(self, pos: QPoint) -> None:
        idx = self.indexAt(pos)
        if not idx.isValid():
            return
        global_pos = self.viewport().mapToGlobal(pos)
        self.card_context_menu_requested.emit(idx, global_pos)

    def is_animating(self) -> bool:
        return bool(self._clock._active)

    def set_preview_enabled(self, enabled: bool) -> None:
        self._card_delegate.set_preview_enabled(enabled)
        self.viewport().update()

    def visible_rows(self) -> list[int]:
        count = self._card_model.rowCount()
        if count <= 0:
            return []
        area = self.viewport().rect().adjusted(0, -240, 0, 480)
        rows: list[int] = []
        for r in range(count):
            idx = self._card_model.index(r, 0)
            if self.visualRect(idx).intersects(area):
                rows.append(r)
        return rows

    def notify_cover_arrived(self) -> None:
        self.sync_animation_state()

    def sync_animation_state(self) -> None:
        need = self._needs_tick()
        if need and self.isVisible() and motion_enabled(self):
            if not self._clock._active:
                self._last_ts = None
            self._clock.set_active(True)
        else:
            if not motion_enabled(self):
                # Snap pending fades/hovers immediately when motion is disabled
                if self._card_model.has_active_fades():
                    self._card_model.step_fades(time.perf_counter(), 0)
                for r in list(self._hover_vals.keys()):
                    if r == self._hovered_row:
                        self._hover_vals[r] = 1.0
                    else:
                        self._hover_vals.pop(r, None)
            self._last_ts = None
            self._clock.set_active(False)

    def _needs_tick(self) -> bool:
        if self._card_model.has_active_fades():
            return True
        if self._card_model.resolving_url():
            return True
        for r, val in self._hover_vals.items():
            target = 1.0 if r == self._hovered_row else 0.0
            if abs(target - val) > 0.01:
                return True
        return False

    def _on_frame_tick(self, now: float) -> None:
        if not self.isVisible():
            self._clock.set_active(False)
            return
        dt = (1.0 / 60.0) if self._last_ts is None else max(1.0 / 240.0, min(0.05, now - self._last_ts))
        self._last_ts = now

        # 1. Step 150ms cover arrival fades
        fade_ms = scaled_duration(150)
        self._card_model.step_fades(now, fade_ms)

        # 2. Step hover micro-lift values smoothly
        rate = min(1.0, dt * 15.0)
        dirty_rows: set[int] = set()
        if self._hovered_row >= 0 and self._hovered_row not in self._hover_vals:
            self._hover_vals[self._hovered_row] = 0.0
        for r in list(self._hover_vals.keys()):
            cur = self._hover_vals[r]
            target = 1.0 if r == self._hovered_row else 0.0
            nxt = cur + (target - cur) * rate
            if abs(target - nxt) <= 0.015:
                nxt = target
            if nxt != cur:
                dirty_rows.add(r)
            if nxt <= 0.001 and target == 0.0:
                self._hover_vals.pop(r, None)
            else:
                self._hover_vals[r] = nxt

        # 3. Step resolving spinner phase
        res_url = self._card_model.resolving_url()
        if res_url:
            self._resolve_phase = (now * 1.15) % 1.0
            rr = self._card_model.row_for_url(res_url)
            if rr >= 0:
                dirty_rows.add(rr)

        for r in dirty_rows:
            if 0 <= r < self._card_model.rowCount():
                self.update(self._card_model.index(r, 0))

        if not self._needs_tick():
            self._last_ts = None
            self._clock.set_active(False)

    def _set_hovered_row(self, row: int) -> None:
        if row == self._hovered_row:
            return
        prev = self._hovered_row
        self._hovered_row = row
        self.viewport().setCursor(Qt.PointingHandCursor if row >= 0 else Qt.ArrowCursor)
        if not motion_enabled(self):
            self._hover_vals.clear()
            if row >= 0:
                self._hover_vals[row] = 1.0
            for r in (prev, row):
                if 0 <= r < self._card_model.rowCount():
                    self.update(self._card_model.index(r, 0))
        else:
            if row >= 0 and row not in self._hover_vals:
                self._hover_vals[row] = 0.0
            if prev >= 0 and prev not in self._hover_vals:
                self._hover_vals[prev] = 1.0
            self.sync_animation_state()
        self.hovered_row_changed.emit(row)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self.viewport():
            etype = event.type()
            if etype == QEvent.Resize:
                self._sync_grid_metrics()
            elif etype == QEvent.MouseMove:
                pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
                idx = self.indexAt(pos)
                self._set_hovered_row(idx.row() if idx.isValid() else -1)
                self._set_dl_hovered_row(
                    idx.row() if (idx.isValid() and self._is_point_in_download_button(idx, pos)) else -1
                )
            elif etype in (QEvent.Leave, QEvent.HoverLeave):
                self._set_hovered_row(-1)
                self._set_dl_hovered_row(-1)
        return super().eventFilter(watched, event)

    def _sync_grid_metrics(self) -> None:
        vw = self.viewport().width()
        if vw < 120:
            vw = max(240, self.width() - 16)
        cols, card_w, cover_h, footer_h, cell_w, cell_h = compute_vhub_grid_metrics(
            vw, QFontMetricsF(self.font())
        )
        changed = (
            cols != self._cols
            or card_w != self._card_w
            or cover_h != self._cover_h
            or footer_h != self._footer_h
        )
        self._cols = cols
        self._card_w = card_w
        self._cover_h = cover_h
        self._footer_h = footer_h
        self._card_delegate.set_card_metrics(card_w, cover_h, footer_h, cell_w, cell_h)
        if self.gridSize() != QSize(cell_w, cell_h):
            self.setGridSize(QSize(cell_w, cell_h))
        if changed:
            self.scheduleDelayedItemsLayout()
            self.metrics_changed.emit(cols, card_w, cover_h, footer_h)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_grid_metrics()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        if key in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            idx = self.currentIndex()
            if idx.isValid():
                self.clicked.emit(idx)
                event.accept()
                return
        if key in (Qt.Key_PageDown, Qt.Key_PageUp, Qt.Key_Down, Qt.Key_Up, Qt.Key_Home, Qt.Key_End):
            sb = self.verticalScrollBar()
            maximum = int(sb.maximum())
            if maximum > 0:
                val = int(sb.value())
                page_step = max(int(sb.singleStep()) or 36, int(sb.pageStep()) or 240)
                line_step = max(36, int(sb.singleStep()) or 36)
                if key == Qt.Key_PageDown:
                    target = min(maximum, val + page_step)
                elif key == Qt.Key_PageUp:
                    target = max(0, val - page_step)
                elif key == Qt.Key_Down:
                    target = min(maximum, val + line_step)
                elif key == Qt.Key_Up:
                    target = max(0, val - line_step)
                elif key == Qt.Key_End:
                    target = maximum
                else:
                    target = 0
                if target != val:
                    sb.setValue(target)
                    event.accept()
                    return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            idx = self.indexAt(pos)
            if idx.isValid() and self._is_point_in_download_button(idx, pos):
                self._dl_pressed_row = idx.row()
                event.accept()
                return
        self._dl_pressed_row = -1
        super().mousePressEvent(event)
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self._dl_pressed_row >= 0:
            pressed_row = self._dl_pressed_row
            self._dl_pressed_row = -1
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            idx = self.indexAt(pos)
            if idx.isValid() and idx.row() == pressed_row and self._is_point_in_download_button(idx, pos):
                self.download_requested.emit(idx)
            event.accept()
            return
        super().mouseReleaseEvent(event)
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            idx = self.indexAt(pos)
            if idx.isValid() and self._is_point_in_download_button(idx, pos):
                event.accept()
                return
        super().mouseDoubleClickEvent(event)
        event.accept()

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        super().wheelEvent(event)
        event.accept()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        super().contextMenuEvent(event)
        event.accept()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_grid_metrics()

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._set_hovered_row(-1)
        self._set_dl_hovered_row(-1)
        super().leaveEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        had_hover = self._hovered_row != -1
        self._hovered_row = -1
        self._dl_hovered_row = -1
        self._dl_pressed_row = -1
        self._hover_vals.clear()
        self._clock.set_active(False)
        if had_hover:
            self.hovered_row_changed.emit(-1)
        super().hideEvent(event)

    def shutdown(self) -> None:
        unbind = getattr(self, "_unbind_theme", None)
        self._unbind_theme = None
        if callable(unbind):
            unbind()
        _safe_disconnect(getattr(self._card_model, "modelReset", None), self._on_model_reset)
        self._hovered_row = -1
        self._dl_hovered_row = -1
        self._dl_pressed_row = -1
        self._hover_vals.clear()
        self._clock.close()
        self._card_delegate.clear_cache()


VhubCardGrid = VhubCardView


# --------------------------------------------------------------------------- _VhubHoverPreviewOverlay

#: Strict process-wide cap on concurrent hover-preview decoders (always at most 1).
MAX_ACTIVE_HOVER_PREVIEWS = 1

_ACTIVE_HOVER_PREVIEW_LOCK = threading.RLock()
_ACTIVE_HOVER_PREVIEW_REF: weakref.ref["_VhubHoverPreviewOverlay"] | None = None
_HOVER_PREVIEW_LIVE_OVERLAYS: weakref.WeakSet["_VhubHoverPreviewOverlay"] = weakref.WeakSet()
_POOLED_HOVER_PLAYER: Any = None
_POOLED_HOVER_VIDEO_WIDGET: Any = None
_POOLED_HOVER_HAS_NATIVE_LOOPS: bool = False
_POOLED_HOVER_CONNECTED_OWNER: weakref.ref["_VhubHoverPreviewOverlay"] | None = None
_POOLED_HOVER_QUIT_HOOKED: bool = False


def _has_live_hover_overlays(*, exclude: "_VhubHoverPreviewOverlay | None" = None) -> bool:
    for ov in list(_HOVER_PREVIEW_LIVE_OVERLAYS):
        if ov is exclude:
            continue
        if not getattr(ov, "_shut", False) and _is_valid_qobject(ov):
            return True
    return False


def _widget_parent(widget: Any) -> Any:
    if widget is None:
        return None
    pw = getattr(widget, "parentWidget", None)
    if callable(pw):
        try:
            return pw()
        except (RuntimeError, TypeError):
            return None
    pf = getattr(widget, "parent", None)
    if callable(pf):
        try:
            return pf()
        except (RuntimeError, TypeError):
            return None
    return None


def _hook_hover_pool_app_quit() -> None:
    global _POOLED_HOVER_QUIT_HOOKED
    if _POOLED_HOVER_QUIT_HOOKED:
        return
    app = QCoreApplication.instance()
    if app is None:
        return
    try:
        app.aboutToQuit.connect(shutdown_hover_preview_pool)
        _POOLED_HOVER_QUIT_HOOKED = True
    except (RuntimeError, TypeError, AttributeError) as exc:
        logger.debug("vhub hover pool quit hook skipped: %s", redact_log_text(str(exc)))


def shutdown_hover_preview_pool() -> None:
    """Explicitly destroy the pooled hover-preview QMediaPlayer and QVideoWidget."""
    global _POOLED_HOVER_PLAYER, _POOLED_HOVER_VIDEO_WIDGET
    global _POOLED_HOVER_HAS_NATIVE_LOOPS, _POOLED_HOVER_CONNECTED_OWNER
    mp = _POOLED_HOVER_PLAYER
    vw = _POOLED_HOVER_VIDEO_WIDGET
    owner_ref = _POOLED_HOVER_CONNECTED_OWNER
    _POOLED_HOVER_PLAYER = None
    _POOLED_HOVER_VIDEO_WIDGET = None
    _POOLED_HOVER_HAS_NATIVE_LOOPS = False
    _POOLED_HOVER_CONNECTED_OWNER = None

    owner = owner_ref() if owner_ref is not None else None
    for ov in list(_HOVER_PREVIEW_LIVE_OVERLAYS):
        if getattr(ov, "_player", None) is mp:
            ov._player = None
        if getattr(ov, "_video_widget", None) is vw:
            ov._video_widget = None
        ov._audio_output = None

    if mp is not None and _is_valid_qobject(mp):
        if owner is not None:
            _safe_disconnect(getattr(mp, "errorOccurred", None), owner._on_media_error)
            _safe_disconnect(getattr(mp, "mediaStatusChanged", None), owner._on_media_status)
        try:
            mp.stop()
            mp.setSource(QUrl())
            if hasattr(mp, "setVideoOutput"):
                mp.setVideoOutput(None)
        except Exception as exc:  # noqa: BLE001
            logger.debug("vhub hover pool player teardown ignored: %s", redact_log_text(str(exc)))
        if callable(getattr(mp, "deleteLater", None)):
            try:
                mp.deleteLater()
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub hover pool player deleteLater ignored: %s", redact_log_text(str(exc)))

    if vw is not None and _is_valid_qobject(vw):
        try:
            vw.hide()
            if callable(getattr(vw, "setParent", None)):
                vw.setParent(None)
        except Exception as exc:  # noqa: BLE001
            logger.debug("vhub hover pool widget detach ignored: %s", redact_log_text(str(exc)))
        if callable(getattr(vw, "deleteLater", None)):
            try:
                vw.deleteLater()
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub hover pool widget deleteLater ignored: %s", redact_log_text(str(exc)))


def active_hover_preview_count() -> int:
    """Return the number of currently active hover-preview decoders across the process (0 or 1)."""
    global _ACTIVE_HOVER_PREVIEW_REF
    with _ACTIVE_HOVER_PREVIEW_LOCK:
        ref = _ACTIVE_HOVER_PREVIEW_REF
        if ref is None:
            return 0
        inst = ref()
        if inst is None or inst.active_decoder_count <= 0:
            _ACTIVE_HOVER_PREVIEW_REF = None
            return 0
        return 1


def stop_all_hover_previews() -> int:
    """Deterministically stop any active hover preview across all mounted VHub views."""
    global _ACTIVE_HOVER_PREVIEW_REF
    with _ACTIVE_HOVER_PREVIEW_LOCK:
        ref = _ACTIVE_HOVER_PREVIEW_REF
        inst = ref() if ref is not None else None
        _ACTIVE_HOVER_PREVIEW_REF = None
    stopped = 0
    if inst is not None and inst.active_decoder_count > 0:
        inst.stop()
        stopped = 1
    if not _has_live_hover_overlays():
        shutdown_hover_preview_pool()
    return stopped


def _is_offscreen_qpa() -> bool:
    if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
        return True
    try:
        from PySide6.QtGui import QGuiApplication

        return QGuiApplication.platformName().strip().lower() == "offscreen"
    except Exception as exc:  # noqa: BLE001
        logger.debug("vhub offscreen platform probe fallback: %s", redact_log_text(str(exc)))
        return False


class _VhubHoverPreviewOverlay(QObject):
    """Single pooled, zero-audio-output muted hover video preview controller for VhubCardView.

    Pools and reuses a single ``QMediaPlayer`` + ``QVideoWidget`` with NO ``QAudioOutput``
    attached so moving across cards only calls ``player.stop()`` + ``player.setSource(QUrl())``
    and repositions/reparents the pooled video surface (destroying native resources only on
    explicit ``shutdown()`` or application close).

    Enforces a strict process-wide single-active decoder cap (``MAX_ACTIVE_HOVER_PREVIEWS = 1``).
    Activates only after ``HOVER_PREVIEW_DELAY_MS`` (450 ms) dwell when preview is
    enabled and the host section is visible; stops and hides deterministically in ``< 100 ms``
    on leave, scroll-out, click, toggle-off, hideEvent, or tab switch.
    Strictly muted and never claims global media focus.
    """

    DELAY_MS = HOVER_PREVIEW_DELAY_MS
    _WARM_PREVIEW_CACHE_MAX = 48
    _WARM_PREVIEW_CACHE_TTL_S = 600.0

    def __init__(
        self,
        card_view: VhubCardView,
        owner: QWidget,
        *,
        is_enabled_fn: Callable[[], bool],
        headers_fn: Callable[[Any], tuple[dict[str, str], bool]],
        upstream_proxy_fn: Callable[[], str | None] | None = None,
    ) -> None:
        super().__init__(owner)
        self._view = card_view
        self._owner = owner
        self._is_enabled = is_enabled_fn
        self._headers_fn = headers_fn
        self._upstream_proxy_fn = upstream_proxy_fn

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(self.DELAY_MS)
        self._timer.timeout.connect(self._on_timer_timeout)

        self._preview_gen: int = 0
        self._pending_gen: int = 0
        self._pending_row: int = -1
        self._pending_url: str = ""
        self._active: bool = False
        self._decoder_active: bool = False
        self._active_row: int = -1
        self._active_url: str = ""
        self._active_proxied_url: str = ""
        self._active_item: Any = None
        self._last_teardown_ms: float = 0.0
        self._warm_preview_cache: OrderedDict[tuple[str, str], tuple[float, str, dict[str, str]]] = OrderedDict()

        self._proxy: Any = None
        self._player: Any = None
        self._audio_output: Any = None  # Always None: no QAudioOutput is ever created or attached
        self._video_widget: Any = None
        self._has_native_loops: bool = False
        self._shut: bool = False
        self._watched_scroll: Any = None
        self._watched_hscroll: Any = None
        self._watched_tab_containers: list[Any] = []
        self._event_filter_targets: list[QObject] = []
        _HOVER_PREVIEW_LIVE_OVERLAYS.add(self)

        card_view._card_delegate.set_providers(
            preview_row_provider=lambda: self._active_row if self._active else -1,
        )
        sb = card_view.verticalScrollBar()
        if sb is not None:
            sb.valueChanged.connect(self._on_view_scrolled)
            self._watched_scroll = sb
        hsb = card_view.horizontalScrollBar()
        if hsb is not None:
            hsb.valueChanged.connect(self._on_view_scrolled)
            self._watched_hscroll = hsb
        card_view.metrics_changed.connect(self._on_view_scrolled)
        card_view._card_model.rowsRemoved.connect(self._on_view_scrolled)
        card_view._card_model.layoutChanged.connect(self._on_view_scrolled)

        targets: list[QObject] = [card_view]
        vp = card_view.viewport()
        if vp is not None:
            targets.append(vp)
        if owner is not None and owner is not card_view:
            targets.append(owner)
        for target in targets:
            try:
                target.installEventFilter(self)
                self._event_filter_targets.append(target)
            except (RuntimeError, TypeError, AttributeError) as exc:
                logger.debug("vhub hover eventFilter install skipped: %s", redact_log_text(str(exc)))
        self._bind_ancestor_tab_switches()

    def _unbind_ancestor_tab_switches(self) -> None:
        containers = list(self._watched_tab_containers)
        self._watched_tab_containers.clear()
        for box in containers:
            if _is_valid_qobject(box):
                _safe_disconnect(getattr(box, "currentChanged", None), self._on_ancestor_tab_switched)

    def _bind_ancestor_tab_switches(self) -> None:
        if self._shut:
            return
        self._unbind_ancestor_tab_switches()
        cur = self._owner.parentWidget() if (self._owner is not None and _is_valid_qobject(self._owner)) else None
        depth = 0
        while cur is not None and depth < 16:
            if isinstance(cur, (QTabWidget, QStackedWidget)):
                try:
                    cur.currentChanged.connect(self._on_ancestor_tab_switched)
                    self._watched_tab_containers.append(cur)
                except (RuntimeError, TypeError) as exc:
                    logger.debug("vhub ancestor tab hook skipped: %s", redact_log_text(str(exc)))
            cur = cur.parentWidget()
            depth += 1

    def _on_ancestor_tab_switched(self, *_args) -> None:
        if self._timer.isActive() or self._active or self._decoder_active or self._pending_row >= 0:
            self.stop()

    def _on_view_scrolled(self, *_args) -> None:
        if self._timer.isActive() or self._active or self._decoder_active or self._pending_row >= 0:
            self.stop()

    def check_active_row_visible(self) -> bool:
        """Stop preview immediately if the active card has scrolled out of the visible viewport."""
        if not self._active or self._active_row < 0:
            return False
        if not self._owner.isVisible() or not self._view.isVisible():
            self.stop()
            return False
        rect = self._view.cover_rect_for_row(self._active_row)
        vp = self._view.viewport()
        if rect.isEmpty() or vp is None or not vp.rect().intersects(rect):
            self.stop()
            return False
        return True

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if not self._shut:
            etype = event.type()
            if etype in (QEvent.ParentChange, QEvent.Show):
                self._bind_ancestor_tab_switches()
            if (self._timer.isActive() or self._active or self._decoder_active or self._pending_row >= 0) and etype in (
                QEvent.Wheel,
                QEvent.Leave,
                QEvent.HoverLeave,
                QEvent.Hide,
                QEvent.HideToParent,
                QEvent.Close,
                QEvent.WindowDeactivate,
            ):
                self.stop()
        return super().eventFilter(watched, event)

    def _claim_single_active_slot(self) -> None:
        """Enforce process-wide cap of 1 active hover-preview decoder before activating ``self``."""
        global _ACTIVE_HOVER_PREVIEW_REF
        prev: _VhubHoverPreviewOverlay | None = None
        with _ACTIVE_HOVER_PREVIEW_LOCK:
            if _ACTIVE_HOVER_PREVIEW_REF is not None:
                cand = _ACTIVE_HOVER_PREVIEW_REF()
                if cand is not None and cand is not self:
                    prev = cand
            _ACTIVE_HOVER_PREVIEW_REF = weakref.ref(self)
        if prev is not None:
            prev.stop()
            with _ACTIVE_HOVER_PREVIEW_LOCK:
                _ACTIVE_HOVER_PREVIEW_REF = weakref.ref(self)

    def _release_single_active_slot(self) -> None:
        global _ACTIVE_HOVER_PREVIEW_REF
        with _ACTIVE_HOVER_PREVIEW_LOCK:
            if _ACTIVE_HOVER_PREVIEW_REF is not None:
                cand = _ACTIVE_HOVER_PREVIEW_REF()
                if cand is None or cand is self:
                    _ACTIVE_HOVER_PREVIEW_REF = None

    @property
    def is_preview_active(self) -> bool:
        return bool(self._active)

    @property
    def active_decoder_count(self) -> int:
        return 1 if (self._active or self._decoder_active) else 0

    @property
    def has_pooled_player(self) -> bool:
        return bool(
            _POOLED_HOVER_PLAYER is not None
            and _POOLED_HOVER_VIDEO_WIDGET is not None
            and _is_valid_qobject(_POOLED_HOVER_PLAYER)
            and _is_valid_qobject(_POOLED_HOVER_VIDEO_WIDGET)
        )

    @property
    def last_teardown_ms(self) -> float:
        return float(self._last_teardown_ms)

    @property
    def active_preview_row(self) -> int:
        return self._active_row if self._active else -1

    @property
    def active_preview_url(self) -> str:
        return self._active_url if self._active else ""

    @property
    def active_proxied_url(self) -> str:
        return self._active_proxied_url if self._active else ""

    @property
    def is_pending(self) -> bool:
        return bool(self._timer.isActive())

    @property
    def warm_preview_count(self) -> int:
        return len(self._warm_preview_cache)

    @staticmethod
    def _preview_cache_key(item: Any) -> tuple[str, str] | None:
        if item is None:
            return None
        site_key = str(getattr(item, "site_key", "") or getattr(item, "source_id", "") or "").strip()
        raw_id = (
            str(getattr(item, "url", "") or getattr(item, "detail_url", "") or "").strip()
            or str(getattr(item, "video_id", "") or "").strip()
        )
        if not raw_id:
            return None
        return (site_key, raw_id.rstrip("/"))

    def _remember_warm_preview(self, item: Any, url: str, headers: dict[str, str]) -> None:
        if self._shut or not url:
            return
        key = self._preview_cache_key(item)
        if key is None:
            return
        self._warm_preview_cache[key] = (time.monotonic(), str(url), dict(headers or {}))
        self._warm_preview_cache.move_to_end(key)
        while len(self._warm_preview_cache) > self._WARM_PREVIEW_CACHE_MAX:
            self._warm_preview_cache.popitem(last=False)

    def get_warm_preview(self, item: Any) -> tuple[str, dict[str, str]] | None:
        """Return in-memory warm hover-preview ``(url, headers)`` for ``item``, or ``None``."""
        key = self._preview_cache_key(item)
        if key is None:
            return None
        entry = self._warm_preview_cache.get(key)
        if entry is None:
            return None
        ts, url, headers = entry
        if (time.monotonic() - ts) > self._WARM_PREVIEW_CACHE_TTL_S:
            self._warm_preview_cache.pop(key, None)
            return None
        self._warm_preview_cache.move_to_end(key)
        return (url, dict(headers))

    def clear_warm_preview_cache(self) -> None:
        """Clear in-memory warm hover-preview metadata."""
        self._warm_preview_cache.clear()

    def on_hover_changed(self, row: int) -> None:
        """Handle pointer hover entering ``row`` (or ``-1`` on leave)."""
        if self._active and row == self._active_row and row >= 0:
            return
        self.stop()
        if self._shut or row < 0:
            return
        if not self._is_enabled() or not self._owner.isVisible() or not self._view.isVisible():
            return
        item = self._view._card_model.item_at(row)
        if item is None or self._view._card_model.is_resolving(row):
            return
        preview_url = str(getattr(item, "preview_url", "") or "").strip()
        if not preview_url.lower().startswith(("http://", "https://")):
            return
        self._pending_row = row
        self._pending_url = preview_url
        self._pending_gen = self._preview_gen
        self._timer.start(self.DELAY_MS)

    def _on_timer_timeout(self) -> None:
        self._on_delay_elapsed(gen=self._pending_gen)

    def _on_delay_elapsed(self, *, gen: int | None = None) -> None:
        if gen is not None and gen != self._preview_gen:
            return
        expected_gen = self._preview_gen
        row = self._pending_row
        self._pending_row = -1
        self._pending_url = ""
        if self._shut or row < 0 or expected_gen != self._preview_gen:
            return
        if not self._is_enabled() or not self._owner.isVisible() or not self._view.isVisible():
            return
        if self._view.hovered_row() != row:
            return
        rect = self._view.cover_rect_for_row(row)
        vp = self._view.viewport()
        if rect.isEmpty() or vp is None or not vp.rect().intersects(rect):
            return
        item = self._view._card_model.item_at(row)
        if item is None or self._view._card_model.is_resolving(row):
            return
        raw_url = str(getattr(item, "preview_url", "") or "").strip()
        if not raw_url.lower().startswith(("http://", "https://")):
            return

        from ...core.vhub_models import validate_vhub_url
        from ...core.vhub_resolver import is_blocked_ad_url

        if is_blocked_ad_url(raw_url):
            return
        try:
            headers, allow_lb = self._headers_fn(item)
        except Exception as exc:  # noqa: BLE001
            logger.debug("vhub preview headers fallback: %s", redact_log_text(str(exc)))
            headers, allow_lb = {}, False
        try:
            safe_url = validate_vhub_url(raw_url, allow_loopback_for_tests=allow_lb)
        except ValueError:
            return

        proxied_url = self._register_proxy_stream(safe_url, headers)
        if not proxied_url or self._shut or expected_gen != self._preview_gen:
            if proxied_url and self._proxy is not None and hasattr(self._proxy, "cancel_stream"):
                try:
                    self._proxy.cancel_stream(proxied_url)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("vhub hover proxy cancel ignored: %s", redact_log_text(str(exc)))
            return

        self._claim_single_active_slot()
        self._remember_warm_preview(item, safe_url, headers)
        self._active = True
        self._decoder_active = True
        self._active_row = row
        self._active_url = safe_url
        self._active_proxied_url = proxied_url
        self._active_item = item
        self._repaint_row(row)

        if not _is_offscreen_qpa():
            self._start_native_playback(row, proxied_url)

    def _register_proxy_stream(self, url: str, headers: dict[str, str]) -> str:
        try:
            if self._proxy is None:
                from ...core.cinema_proxy import LocalCinemaProxy

                self._proxy = LocalCinemaProxy()
            upstream = self._upstream_proxy_fn() if callable(self._upstream_proxy_fn) else None
            return str(
                self._proxy.register_stream(
                    url,
                    headers=headers,
                    proxy=upstream,
                    filter_ads=False,
                    clear_seg_cache=False,
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("vhub hover proxy register failed: %s", redact_log_text(str(exc)))
            return ""

    def _bind_pooled_player_signals(self, mp: Any) -> None:
        global _POOLED_HOVER_CONNECTED_OWNER
        prev = _POOLED_HOVER_CONNECTED_OWNER() if _POOLED_HOVER_CONNECTED_OWNER is not None else None
        if prev is self:
            return
        if prev is not None:
            _safe_disconnect(getattr(mp, "errorOccurred", None), prev._on_media_error)
            _safe_disconnect(getattr(mp, "mediaStatusChanged", None), prev._on_media_status)
        if hasattr(mp, "errorOccurred"):
            mp.errorOccurred.connect(self._on_media_error)
        if hasattr(mp, "mediaStatusChanged"):
            mp.mediaStatusChanged.connect(self._on_media_status)
        _POOLED_HOVER_CONNECTED_OWNER = weakref.ref(self)

    def _ensure_native_player(self) -> bool:
        global _POOLED_HOVER_PLAYER, _POOLED_HOVER_VIDEO_WIDGET
        global _POOLED_HOVER_HAS_NATIVE_LOOPS, _POOLED_HOVER_CONNECTED_OWNER
        vp = self._view.viewport()
        if vp is None or not _is_valid_qobject(vp):
            return False

        mp = _POOLED_HOVER_PLAYER
        vw = _POOLED_HOVER_VIDEO_WIDGET
        if (
            mp is not None
            and vw is not None
            and _is_valid_qobject(mp)
            and _is_valid_qobject(vw)
        ):
            self._bind_pooled_player_signals(mp)
            if _widget_parent(vw) is not vp and callable(getattr(vw, "setParent", None)):
                vw.setParent(vp)
            self._player = mp
            self._audio_output = None
            self._video_widget = vw
            self._has_native_loops = _POOLED_HOVER_HAS_NATIVE_LOOPS
            return True

        if mp is not None or vw is not None:
            shutdown_hover_preview_pool()

        from ..music_player import multimedia

        mm = multimedia()
        if mm is None:
            return False
        QMediaPlayer, _unused_audio = mm
        try:
            from PySide6.QtMultimediaWidgets import QVideoWidget
        except Exception as exc:  # noqa: BLE001
            logger.debug("vhub hover QVideoWidget unavailable: %s", redact_log_text(str(exc)))
            return False

        try:
            mp = QMediaPlayer(None)
            # Explicitly keep NO QAudioOutput attached: zero WASAPI endpoint init/teardown hitch.
            if hasattr(mp, "setAudioOutput"):
                mp.setAudioOutput(None)
            has_loops = False
            if hasattr(mp, "setLoops"):
                loops_enum = getattr(QMediaPlayer, "Loops", QMediaPlayer)
                infinite_val = getattr(loops_enum, "Infinite", getattr(QMediaPlayer, "Infinite", None))
                if infinite_val is not None:
                    mp.setLoops(infinite_val)
                    has_loops = True

            vw = QVideoWidget(vp)
            vw.setObjectName("vhubHoverPreviewVideo")
            vw.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            vw.setFocusPolicy(Qt.NoFocus)
            if hasattr(vw, "setAspectRatioMode"):
                vw.setAspectRatioMode(Qt.KeepAspectRatioByExpanding)
            vw.hide()
            mp.setVideoOutput(vw)

            _POOLED_HOVER_PLAYER = mp
            _POOLED_HOVER_VIDEO_WIDGET = vw
            _POOLED_HOVER_HAS_NATIVE_LOOPS = has_loops
            _POOLED_HOVER_CONNECTED_OWNER = None
            self._bind_pooled_player_signals(mp)
            _hook_hover_pool_app_quit()

            self._player = mp
            self._audio_output = None
            self._video_widget = vw
            self._has_native_loops = has_loops
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("vhub hover pooled player init failed: %s", redact_log_text(str(exc)))
            shutdown_hover_preview_pool()
            self._player = None
            self._audio_output = None
            self._video_widget = None
            return False

    def _start_native_playback(self, row: int, proxied_url: str) -> None:
        if not self._ensure_native_player():
            return
        rect = self._view.cover_rect_for_row(row)
        vp = self._view.viewport()
        if rect.isEmpty() or vp is None or not _is_valid_qobject(vp):
            return
        mp = self._player
        vw = self._video_widget
        if mp is None or vw is None:
            return
        try:
            if _widget_parent(vw) is not vp and callable(getattr(vw, "setParent", None)):
                vw.setParent(vp)
            vw.setGeometry(rect)
            vw.raise_()
            vw.show()
            mp.setSource(QUrl(proxied_url))
            mp.play()
        except Exception as exc:  # noqa: BLE001
            logger.debug("vhub hover pooled playback start failed: %s", redact_log_text(str(exc)))
            self.stop()

    def _on_media_error(self, *_args) -> None:
        self.stop()

    def _on_media_status(self, status: Any) -> None:
        if not self._active or self._has_native_loops or self._player is None:
            return
        from ..music_player import multimedia

        mm = multimedia()
        if mm is None:
            return
        QMediaPlayer, _ = mm
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            try:
                self._player.setPosition(0)
                self._player.play()
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub hover loop restart failed: %s", redact_log_text(str(exc)))
                self.stop()

    def _repaint_row(self, row: int) -> None:
        if 0 <= row < self._view._card_model.rowCount():
            self._view.update(self._view._card_model.index(row, 0))

    def _park_native_player(self) -> None:
        """Stop playback, clear source, and hide the pooled video widget WITHOUT destroying it."""
        mp = self._player
        vw = self._video_widget
        owner_is_self = (
            _POOLED_HOVER_CONNECTED_OWNER is not None
            and _POOLED_HOVER_CONNECTED_OWNER() is self
        )
        if mp is not None:
            if _is_valid_qobject(mp):
                if owner_is_self or mp is not _POOLED_HOVER_PLAYER:
                    try:
                        mp.stop()
                        mp.setSource(QUrl())
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("vhub hover park player ignored: %s", redact_log_text(str(exc)))
            else:
                self._player = None
        if vw is not None:
            if _is_valid_qobject(vw):
                vp = self._view.viewport() if _is_valid_qobject(self._view) else None
                if owner_is_self or (vp is not None and _widget_parent(vw) is vp):
                    try:
                        vw.hide()
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("vhub hover park widget hide ignored: %s", redact_log_text(str(exc)))
            else:
                self._video_widget = None

    def stop(self, *, preserve_cache: bool = False) -> None:
        """Deterministic <100ms stop/hide of timer, decoder source, video surface, proxy stream, and slot.

        In-memory warm preview metadata stays intact across ``stop()`` (only cleared on ``shutdown()``).
        When ``preserve_cache=True`` (card click handover), proxy cache trimming is skipped so warm
        entries remain immediately available without a redundant re-fetch.
        """
        t0 = time.perf_counter()
        self._preview_gen += 1
        self._timer.stop()
        self._pending_row = -1
        self._pending_url = ""
        prev_row = self._active_row
        was_active = self._active
        prev_proxied_url = self._active_proxied_url
        self._active = False
        self._decoder_active = False
        self._active_row = -1
        self._active_url = ""
        self._active_proxied_url = ""
        self._active_item = None
        self._release_single_active_slot()

        if self._proxy is not None and hasattr(self._proxy, "cancel_stream"):
            try:
                self._proxy.cancel_stream(prev_proxied_url or "")
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub hover proxy cancel_stream ignored: %s", redact_log_text(str(exc)))
        if self._player is not None or self._video_widget is not None:
            self._park_native_player()
        if not preserve_cache and self._proxy is not None:
            try:
                self._proxy.trim_caches()
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub hover proxy trim_caches ignored: %s", redact_log_text(str(exc)))
        if was_active and prev_row >= 0:
            self._repaint_row(prev_row)
        self._last_teardown_ms = (time.perf_counter() - t0) * 1000.0

    def _teardown_native_player(self) -> None:
        """Release pooled native player resources ONLY on explicit shutdown or when no live overlays remain."""
        global _POOLED_HOVER_CONNECTED_OWNER
        _HOVER_PREVIEW_LIVE_OVERLAYS.discard(self)
        mp = self._player
        vw = self._video_widget
        self._player = None
        self._audio_output = None
        self._video_widget = None

        if not _has_live_hover_overlays(exclude=self):
            shutdown_hover_preview_pool()
            return

        if mp is not None and _is_valid_qobject(mp):
            if _POOLED_HOVER_CONNECTED_OWNER is not None and _POOLED_HOVER_CONNECTED_OWNER() is self:
                _safe_disconnect(getattr(mp, "errorOccurred", None), self._on_media_error)
                _safe_disconnect(getattr(mp, "mediaStatusChanged", None), self._on_media_status)
                _POOLED_HOVER_CONNECTED_OWNER = None
        if vw is not None and _is_valid_qobject(vw):
            vp = self._view.viewport() if _is_valid_qobject(self._view) else None
            if vp is not None and _widget_parent(vw) is vp:
                try:
                    vw.hide()
                    if callable(getattr(vw, "setParent", None)):
                        vw.setParent(None)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("vhub hover detach widget on shutdown ignored: %s", redact_log_text(str(exc)))

    def shutdown(self) -> None:
        if (
            self._shut
            and self._proxy is None
            and self._player is None
            and self._video_widget is None
            and not self._event_filter_targets
            and not self._watched_tab_containers
        ):
            if not _has_live_hover_overlays(exclude=self):
                shutdown_hover_preview_pool()
            return
        self._shut = True
        self.stop()
        self.clear_warm_preview_cache()
        _safe_disconnect(getattr(self._timer, "timeout", None), self._on_timer_timeout)
        sb = self._watched_scroll
        self._watched_scroll = None
        if sb is not None:
            _safe_disconnect(getattr(sb, "valueChanged", None), self._on_view_scrolled)
        hsb = self._watched_hscroll
        self._watched_hscroll = None
        if hsb is not None:
            _safe_disconnect(getattr(hsb, "valueChanged", None), self._on_view_scrolled)
        if _is_valid_qobject(self._view):
            _safe_disconnect(getattr(self._view, "metrics_changed", None), self._on_view_scrolled)
            mdl = getattr(self._view, "_card_model", None)
            if mdl is not None and _is_valid_qobject(mdl):
                _safe_disconnect(getattr(mdl, "rowsRemoved", None), self._on_view_scrolled)
                _safe_disconnect(getattr(mdl, "layoutChanged", None), self._on_view_scrolled)
        self._unbind_ancestor_tab_switches()
        targets = list(self._event_filter_targets)
        self._event_filter_targets.clear()
        for target in targets:
            if _is_valid_qobject(target):
                try:
                    target.removeEventFilter(self)
                except (RuntimeError, TypeError, AttributeError) as exc:
                    logger.debug("vhub hover removeEventFilter ignored: %s", redact_log_text(str(exc)))
        self._teardown_native_player()
        proxy = self._proxy
        self._proxy = None
        if proxy is not None:
            try:
                proxy.stop()
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub hover proxy stop ignored: %s", redact_log_text(str(exc)))


# --------------------------------------------------------------------------- VhubAltSourceStrip


class VhubAltSourceStrip(QFrame):
    """Compact theme-aware cross-source quick line switcher bar for healthy alternate mirrors."""

    alternate_selected = Signal(object)       # VhubAlternateSource
    alternate_selected_at = Signal(object, int)  # (VhubAlternateSource, resume_position_ms)
    dismissed = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        position_provider: Callable[[], int] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("vhubAltSourceStrip")
        self.setFixedHeight(36)
        self._alternates: list[Any] = []
        self._pill_buttons: list[QPushButton] = []
        self._position_provider: Callable[[], int] | None = position_provider
        self._fallback_position_ms: int = 0
        self._last_selected_position_ms: int = 0
        self._emitting_from_pill: bool = False
        self._shut = False
        self._unbind_theme: Callable[[], None] | None = None

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 4, 8, 4)
        lay.setSpacing(6)

        self._label = QLabel("备用线路：", self)
        self._label.setObjectName("vhubAltSourceLabel")
        self._label.setTextFormat(Qt.PlainText)
        lay.addWidget(self._label, 0, Qt.AlignVCenter)

        self._pills_host = QWidget(self)
        self._pills_lay = QHBoxLayout(self._pills_host)
        self._pills_lay.setContentsMargins(0, 0, 0, 0)
        self._pills_lay.setSpacing(6)
        lay.addWidget(self._pills_host, 1, Qt.AlignVCenter)

        self.close_btn = QPushButton("收起", self)
        self.close_btn.setObjectName("vhubAltSourceCloseBtn")
        self.close_btn.setProperty("tier", "ghost")
        self.close_btn.setAutoDefault(False)
        self.close_btn.setFixedHeight(24)
        self.close_btn.setCursor(Qt.PointingHandCursor)
        self.close_btn.setToolTip("收起备用线路")
        self.close_btn.setAccessibleName("收起备用线路")
        self.close_btn.clicked.connect(self._on_dismiss)
        lay.addWidget(self.close_btn, 0, Qt.AlignVCenter)

        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self.hide()

    def set_position_provider(self, provider: Callable[[], int] | None) -> None:
        """Bind a live playback timestamp callback used when forwarding cross-source switches."""
        self._position_provider = provider

    def set_resume_position_ms(self, position_ms: int) -> None:
        """Store a fallback timestamp in milliseconds when live playback is paused or stalled."""
        self._fallback_position_ms = max(0, int(position_ms or 0))

    def current_position_ms(self) -> int:
        """Return the current playback timestamp in milliseconds for cross-source resume."""
        if callable(self._position_provider):
            try:
                live = max(0, int(self._position_provider() or 0))
                if live > 0:
                    return live
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub alt strip position_provider ignored: %s", redact_log_text(str(exc)))
        return max(0, int(self._fallback_position_ms or 0))

    @property
    def last_selected_position_ms(self) -> int:
        return int(self._last_selected_position_ms)

    def apply_theme(self) -> None:
        if self._shut:
            return
        strip_bg = studio_theme.color("card" if not studio_theme.is_dark else "surface")
        pill_bg = studio_theme.color("card2" if studio_theme.is_dark else "input")
        hov_bg = studio_theme.color("hover")
        border_tok = studio_theme.token("qss_border")
        label_fg = _ensure_wcag_contrast(studio_theme.color("muted"), strip_bg, 4.5)
        pill_fg = _ensure_wcag_contrast(studio_theme.color("accent"), pill_bg, 4.5)
        hov_fg = _ensure_wcag_contrast(studio_theme.color("text"), hov_bg, 4.5)
        close_fg = _ensure_wcag_contrast(studio_theme.color("muted"), strip_bg, 4.5)
        self.setStyleSheet(
            f"QFrame#vhubAltSourceStrip {{"
            f" background: {strip_bg.name()};"
            f" border: 1px solid {border_tok};"
            f" border-radius: 9px;"
            f" }}"
            f"QLabel#vhubAltSourceLabel {{ color: {label_fg.name()}; font-weight: 600; background: transparent; }}"
            f"QPushButton[vhubAltPill=\"true\"] {{"
            f" background: {pill_bg.name()};"
            f" color: {pill_fg.name()};"
            f" border: 1px solid {border_tok};"
            f" border-radius: 12px;"
            f" padding: 2px 10px;"
            f" font-weight: 600;"
            f" }}"
            f"QPushButton[vhubAltPill=\"true\"]:hover {{"
            f" background: {hov_bg.name()};"
            f" color: {hov_fg.name()};"
            f" }}"
            f"QPushButton#vhubAltSourceCloseBtn {{"
            f" background: transparent;"
            f" color: {close_fg.name()};"
            f" border: none;"
            f" padding: 0px 8px;"
            f" }}"
            f"QPushButton#vhubAltSourceCloseBtn:hover {{"
            f" background: {hov_bg.name()};"
            f" color: {hov_fg.name()};"
            f" border-radius: 6px;"
            f" }}"
        )

    def _clear_pills(self) -> None:
        self._pill_buttons.clear()
        while self._pills_lay.count():
            it = self._pills_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def _on_alt_pill_clicked(self, alt: Any) -> None:
        pos_ms = self.current_position_ms()
        self._last_selected_position_ms = pos_ms
        self._emitting_from_pill = True
        try:
            self.alternate_selected_at.emit(alt, pos_ms)
            self.alternate_selected.emit(alt)
        finally:
            self._emitting_from_pill = False

    def set_alternates(
        self,
        title_hint: str,
        alternates: Sequence[Any],
        *,
        resume_position_ms: int | None = None,
    ) -> None:
        self._clear_pills()
        self._alternates = list(alternates or ())
        if resume_position_ms is not None:
            self._fallback_position_ms = max(0, int(resume_position_ms or 0))
        elif callable(self._position_provider):
            try:
                snap = max(0, int(self._position_provider() or 0))
                if snap > 0:
                    self._fallback_position_ms = snap
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub alt strip snapshot position ignored: %s", redact_log_text(str(exc)))
        if not self._alternates:
            self.hide()
            return
        hint = " ".join(str(title_hint or "").split())[:22]
        self._label.setText(f"备用线路 · {hint}：" if hint else "备用线路：")
        for idx, alt in enumerate(self._alternates[:6]):
            stitle = str(getattr(alt, "site_title", "") or getattr(alt, "site_key", "") or f"线路{idx + 1}").strip()
            lat = getattr(alt, "latency_ms", None)
            caption = f"{stitle} · {int(lat)}ms" if isinstance(lat, (int, float)) and lat > 0 else stitle
            btn = QPushButton(caption, self._pills_host)
            btn.setObjectName(f"vhubAltPill_{idx}")
            btn.setProperty("vhubAltPill", True)
            btn.setAutoDefault(False)
            btn.setFixedHeight(24)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip("切换至该健康备用源")
            btn.setAccessibleName(f"切换备用源 {stitle}")
            btn.clicked.connect(lambda _c=False, a=alt: self._on_alt_pill_clicked(a))
            self._pills_lay.addWidget(btn)
            self._pill_buttons.append(btn)
        self._pills_lay.addStretch(1)
        self.apply_theme()
        self.show()

    def alternates(self) -> list[Any]:
        return list(self._alternates)

    def pill_buttons(self) -> list[QPushButton]:
        return list(self._pill_buttons)

    def clear(self) -> None:
        self._alternates.clear()
        self._fallback_position_ms = 0
        self._last_selected_position_ms = 0
        self._clear_pills()
        self.hide()

    def _on_dismiss(self) -> None:
        self.clear()
        self.dismissed.emit()

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        self._position_provider = None
        unbind = getattr(self, "_unbind_theme", None)
        self._unbind_theme = None
        if callable(unbind):
            unbind()
        self.clear()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        event.accept()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        event.accept()


# --------------------------------------------------------------------------- VhubGridSkeleton


class VhubGridSkeleton(QWidget):
    """16:9 card grid loading skeleton bound to FrameClock strictly while visible (0% idle CPU on hide)."""

    def __init__(self, parent: QWidget | None = None, *, rows: int = 3):
        super().__init__(parent)
        self.setObjectName("vhubGridSkeleton")
        self._rows = max(1, int(rows))
        self._phase: float = -0.35
        self._clock = bind_frame_clock(self, self._on_frame_tick)
        self._unbind_theme: Callable[[], None] | None = None
        _bind_theme_changed(self, "apply_theme")

    def apply_theme(self) -> None:
        self.update()

    def is_animating(self) -> bool:
        return bool(self._clock._active)

    def _on_frame_tick(self, now: float) -> None:
        if not self.isVisible() or not motion_enabled(self):
            self._clock.set_active(False)
            return
        self._phase = -0.35 + ((now / 1.35) % 1.0) * 1.70
        self.update()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if motion_enabled(self):
            self._clock.set_active(True)
        else:
            self._clock.set_active(False)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._clock.set_active(False)
        super().hideEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        event.accept()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def shutdown(self) -> None:
        unbind = getattr(self, "_unbind_theme", None)
        self._unbind_theme = None
        if callable(unbind):
            unbind()
        self._clock.close()

    def paintEvent(self, _event) -> None:  # noqa: N802
        w = self.width()
        h = self.height()
        if w < 120 or h < 80:
            return
        cols, card_w, cover_h, footer_h, cell_w, cell_h = compute_vhub_grid_metrics(
            w, QFontMetricsF(self.font())
        )
        vis_rows = max(1, min(self._rows, int(math.ceil(h / float(max(1, cell_h))))))

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        cover_col = studio_theme.color("card2")
        bar_col = studio_theme.color("card2")
        border_col = studio_theme.color("border")
        hi_col = QColor(studio_theme.color("text" if studio_theme.is_dark else "surface"))
        hi_col.setAlpha(22 if studio_theme.is_dark else 115)
        animate_shimmer = motion_enabled(self)

        for r in range(vis_rows):
            top_y = float(r * cell_h + _CELL_PAD_TOP)
            if top_y > h:
                break
            for c in range(cols):
                left_x = float(c * cell_w + _CELL_PAD_X)
                cov_r = QRectF(left_x, top_y, float(card_w), float(cover_h)).adjusted(0.5, 0.5, -0.5, -0.5)
                t1_r = QRectF(left_x + 2.0, cov_r.bottom() + 9.0, card_w * (0.82 - ((r + c) % 3) * 0.08), 12.0)
                t2_r = QRectF(left_x + 2.0, t1_r.bottom() + 7.0, card_w * (0.50 + ((r + c) % 2) * 0.14), 10.0)

                p.setBrush(cover_col)
                p.setPen(QPen(border_col, 1.0))
                p.drawRoundedRect(cov_r, _COVER_RADIUS, _COVER_RADIUS)

                p.setPen(Qt.NoPen)
                p.setBrush(bar_col)
                p.drawRoundedRect(t1_r, 4.5, 4.5)
                p.drawRoundedRect(t2_r, 4.5, 4.5)

                if animate_shimmer:
                    cx = cov_r.left() + self._phase * cov_r.width()
                    span = max(72.0, cov_r.width() * 0.34)
                    grad = QLinearGradient(cx - span, 0.0, cx + span, 0.0)
                    trans = QColor(hi_col)
                    trans.setAlpha(0)
                    grad.setColorAt(0.0, trans)
                    grad.setColorAt(0.5, hi_col)
                    grad.setColorAt(1.0, trans)
                    p.setBrush(grad)
                    p.drawRoundedRect(cov_r, _COVER_RADIUS, _COVER_RADIUS)
                    p.drawRoundedRect(t1_r, 4.5, 4.5)
                    p.drawRoundedRect(t2_r, 4.5, 4.5)

        p.end()
