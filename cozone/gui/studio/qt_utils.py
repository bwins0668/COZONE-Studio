"""Lightweight zero-heavy-dep Qt lifecycle, layout, text-elision & shared WCAG color helpers."""
from __future__ import annotations

from collections.abc import Callable, Sequence
import sys
from typing import Any
import warnings

from PySide6.QtCore import QAbstractAnimation, QCoreApplication, QEvent, QObject, QSize, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter
from PySide6.QtWidgets import QLabel, QLayout, QStyle, QStyleOption, QWidget

try:
    import shiboken6 as _shiboken6
except ImportError:  # pragma: no cover - fallback when shiboken6 unavailable
    _shiboken6 = None

def fmt_bytes(n: float | int | None) -> str:
    """Format a byte count compactly (e.g. '0', '512B', '1.4MB', '2.3GB')."""
    if not n:
        return "0"
    val = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024:
            return f"{val:.0f}{unit}" if unit == "B" else f"{val:.1f}{unit}"
        val /= 1024.0
    return f"{val:.1f}TB"


__all__ = [
    "ElidedLabel",
    "clear_layout_safely",
    "fmt_bytes",
    "is_alive_qobject",
    "is_qt_valid",
    "retire_layout_widget",
    "safe_disconnect",
    "safe_stop_animation",
    "safe_stop_timer",
    "wcag_contrast",
    "wcag_ensure_contrast",
    "wcag_rel_luminance",
]


def is_alive_qobject(obj: Any) -> bool:
    """Return True iff ``obj`` is a live ``QObject`` whose C++ instance has not been deleted."""
    if not isinstance(obj, QObject):
        return False
    if _shiboken6 is not None:
        return bool(_shiboken6.isValid(obj))
    try:
        obj.objectName()
        return True
    except RuntimeError:
        return False


def is_qt_valid(obj: Any) -> bool:
    """Return True when ``obj`` is a live, non-deleted Qt C++ object (or a non-Qt Python object)."""
    if obj is None:
        return False
    if _shiboken6 is not None:
        try:
            return bool(_shiboken6.isValid(obj))
        except TypeError:
            return True
    return True


def safe_disconnect(signal: Any, slot: Any | None = None) -> bool:
    """Safely disconnect ``slot`` (or all slots) from a Qt signal without RuntimeWarning/RuntimeError."""
    if signal is None:
        return False
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            res = signal.disconnect() if slot is None else signal.disconnect(slot)
        return True if res is None else bool(res)
    except (RuntimeError, TypeError, AttributeError):
        return False


def safe_stop_timer(
    timer: Any,
    *,
    delete_later: bool = False,
    cancel_attr: str | None = None,
) -> bool:
    """Safely stop a live ``QTimer`` (optionally setting ``cancel_attr`` and calling ``deleteLater``).

    Returns True when an active timer was stopped, False when ``timer`` is None,
    deleted, or already inactive.
    """
    if timer is None:
        return False
    if cancel_attr:
        try:
            setattr(timer, cancel_attr, True)
        except (AttributeError, RuntimeError, TypeError):
            pass
    if not is_alive_qobject(timer):
        return False
    try:
        is_active = getattr(timer, "isActive", None)
        was_active = bool(is_active()) if callable(is_active) else False
        if was_active:
            timer.stop()
        if delete_later:
            timer.deleteLater()
        return was_active
    except (RuntimeError, TypeError, AttributeError):
        return False


def safe_stop_animation(
    anim: Any,
    *,
    delete_later: bool = False,
    cancel_attr: str | None = None,
) -> bool:
    """Safely stop a live ``QAbstractAnimation`` (optionally setting ``cancel_attr`` and calling ``deleteLater``).

    Returns True when a running or paused animation was stopped, False when ``anim``
    is None, deleted, or already stopped.
    """
    if anim is None:
        return False
    if cancel_attr:
        try:
            setattr(anim, cancel_attr, True)
        except (AttributeError, RuntimeError, TypeError):
            pass
    if not is_alive_qobject(anim):
        return False
    try:
        state_fn = getattr(anim, "state", None)
        was_active = bool(
            callable(state_fn) and state_fn() != QAbstractAnimation.State.Stopped
        )
        if was_active:
            anim.stop()
        if delete_later:
            anim.deleteLater()
        return was_active
    except (RuntimeError, TypeError, AttributeError):
        return False


def _stop_motion_if_loaded(widget: QWidget) -> None:
    """Stop active Studio animations on ``widget`` only if ``motion`` is already imported."""
    motion_mod = sys.modules.get("cozone.gui.studio.motion")
    if motion_mod is None:
        return
    stop_fn = getattr(motion_mod, "stop_animations_for", None)
    if callable(stop_fn):
        try:
            stop_fn(widget, recursive=True)
        except RuntimeError:
            pass


def retire_layout_widget(widget: QWidget | None, layout: QLayout | None = None) -> None:
    """Safely retire a child widget from ``layout`` with zero orphan top-level OS popup windows."""
    if not is_qt_valid(widget):
        return
    assert widget is not None
    _stop_motion_if_loaded(widget)
    if layout is not None and is_qt_valid(layout):
        try:
            layout.removeWidget(widget)
        except RuntimeError:
            pass

    show_req_type = int(getattr(QEvent.Type, "ShowWindowRequest", 73))
    targets: list[QWidget] = [widget]
    try:
        targets.extend(ch for ch in widget.findChildren(QWidget) if is_qt_valid(ch))
    except RuntimeError:
        pass

    for w in targets:
        if not is_qt_valid(w):
            continue
        try:
            w.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            w.hide()
            QCoreApplication.removePostedEvents(w, show_req_type)
        except RuntimeError:
            pass

    if is_qt_valid(widget):
        try:
            if widget.parentWidget() is not None:
                widget.setParent(None)
            QCoreApplication.removePostedEvents(widget, show_req_type)
            widget.deleteLater()
        except RuntimeError:
            pass


def clear_layout_safely(layout: QLayout | None) -> None:
    """Drain all items, sub-layouts, and widgets from ``layout`` via :func:`retire_layout_widget`."""
    if layout is None or not is_qt_valid(layout):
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
        if sub_lay is not None and is_qt_valid(sub_lay):
            clear_layout_safely(sub_lay)
            try:
                sub_lay.deleteLater()
            except RuntimeError:
                pass


class ElidedLabel(QLabel):
    """Single-line QLabel that cleanly elides overflowing text without forcing horizontal layout growth."""

    def __init__(
        self,
        text: str = "",
        parent: QWidget | None = None,
        *,
        elide_mode: Qt.TextElideMode = Qt.TextElideMode.ElideRight,
        auto_tooltip: bool = True,
    ) -> None:
        super().__init__(parent)
        self._elide_mode: Qt.TextElideMode = elide_mode
        self._auto_tooltip: bool = bool(auto_tooltip)
        self._explicit_tooltip: str | None = None
        self._full_text: str = ""
        self._cached_elided: str = ""
        self._cached_width: int = -1
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(False)
        if text:
            self.setText(text)

    def full_text(self) -> str:
        """Return the un-elided text string."""
        return self._full_text

    def elide_mode(self) -> Qt.TextElideMode:
        return self._elide_mode

    def set_elide_mode(self, mode: Qt.TextElideMode) -> None:
        if mode != self._elide_mode:
            self._elide_mode = mode
            self._cached_width = -1
            self.update()

    def setText(self, text: str) -> None:  # noqa: N802
        val = str(text or "")
        self._full_text = val
        self._cached_width = -1
        super().setText(val)
        self._sync_auto_tooltip()
        self.update()

    def setToolTip(self, tip: str) -> None:  # noqa: N802
        self._explicit_tooltip = str(tip or "")
        super().setToolTip(self._explicit_tooltip)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        sh = super().minimumSizeHint()
        return QSize(0, sh.height())

    def _sync_auto_tooltip(self) -> None:
        if not self._auto_tooltip or self._explicit_tooltip is not None:
            return
        avail = max(0, self.contentsRect().width())
        if avail <= 0 or not self._full_text:
            super().setToolTip("")
            return
        fm = QFontMetrics(self.font())
        elided = fm.elidedText(self._full_text, self._elide_mode, avail)
        super().setToolTip(self._full_text if elided != self._full_text else "")

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._cached_width = -1
        self._sync_auto_tooltip()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event is not None and event.type() in (
            QEvent.Type.FontChange,
            QEvent.Type.StyleChange,
            QEvent.Type.ContentsRectChange,
        ):
            self._cached_width = -1
            self._sync_auto_tooltip()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        opt = QStyleOption()
        opt.initFrom(self)
        self.style().drawPrimitive(QStyle.PrimitiveElement.PE_Widget, opt, painter, self)
        rect = self.contentsRect()
        avail = max(0, rect.width())
        if self._cached_width != avail:
            self._cached_width = avail
            self._cached_elided = (
                QFontMetrics(self.font()).elidedText(self._full_text, self._elide_mode, avail)
                if (avail > 0 and self._full_text)
                else ""
            )
        if self._cached_elided:
            self.style().drawItemText(
                painter,
                rect,
                int(self.alignment()) | int(Qt.TextFlag.TextSingleLine),
                self.palette(),
                self.isEnabled(),
                self._cached_elided,
                self.foregroundRole(),
            )
        painter.end()


# --------------------------------------------------------------------------- Shared WCAG Helpers


def _as_qcolor(col: QColor | str) -> QColor:
    return QColor(col) if isinstance(col, QColor) else QColor(str(col or ""))


def _alpha_composite_over(fg: QColor, bg: QColor) -> QColor:
    a = max(0.0, min(1.0, fg.alphaF()))
    if a >= 0.999:
        return QColor(fg.red(), fg.green(), fg.blue(), 255)
    inv = 1.0 - a
    return QColor(
        int(round(fg.red() * a + bg.red() * inv)),
        int(round(fg.green() * a + bg.green() * inv)),
        int(round(fg.blue() * a + bg.blue() * inv)),
        255,
    )


def _fallback_rel_luminance(col: QColor | str) -> float:
    c = _as_qcolor(col)
    if not c.isValid():
        return 0.0

    def _lin(ch: float) -> float:
        return ch / 12.92 if ch <= 0.04045 else ((ch + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(c.redF()) + 0.7152 * _lin(c.greenF()) + 0.0722 * _lin(c.blueF())


def _fallback_contrast(fg: QColor | str, bg: QColor | str) -> float:
    c_fg = _as_qcolor(fg)
    c_bg = _as_qcolor(bg)
    if not c_fg.isValid() or not c_bg.isValid():
        return 1.0
    eff_bg = c_bg if c_bg.alpha() == 255 else _alpha_composite_over(c_bg, QColor(255, 255, 255))
    eff_fg = c_fg if c_fg.alpha() == 255 else _alpha_composite_over(c_fg, eff_bg)
    l1, l2 = _fallback_rel_luminance(eff_fg), _fallback_rel_luminance(eff_bg)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def wcag_rel_luminance(
    col: QColor | str,
    *,
    theme_fn: Callable[[Any], float] | None = None,
    theme_mod: Any = None,
) -> float:
    """Compute WCAG 2.1 relative luminance, delegating to ``theme.relative_luminance`` when present."""
    fn = theme_fn if theme_fn is not None else (getattr(theme_mod, "relative_luminance", None) if theme_mod is not None else None)
    if callable(fn):
        try:
            return float(fn(col))
        except Exception:
            if isinstance(col, QColor) and col.isValid():
                try:
                    return float(fn(col.name()))
                except Exception:
                    pass
    return _fallback_rel_luminance(col)


def wcag_contrast(
    fg: QColor | str,
    bg: QColor | str,
    *,
    theme_fn: Callable[[Any, Any], float] | None = None,
    theme_mod: Any = None,
) -> float:
    """Compute WCAG 2.1 contrast ratio, delegating to ``theme.wcag_contrast_ratio`` when present."""
    fn = theme_fn if theme_fn is not None else (getattr(theme_mod, "wcag_contrast_ratio", None) if theme_mod is not None else None)
    if callable(fn):
        try:
            return float(fn(fg, bg))
        except Exception:
            if isinstance(fg, QColor) or isinstance(bg, QColor):
                try:
                    f_arg = fg.name() if isinstance(fg, QColor) and fg.isValid() else fg
                    b_arg = bg.name() if isinstance(bg, QColor) and bg.isValid() else bg
                    return float(fn(f_arg, b_arg))
                except Exception:
                    pass
    return _fallback_contrast(fg, bg)


def wcag_ensure_contrast(
    fg: QColor | str,
    backgrounds: QColor | str | Sequence[QColor | str],
    *,
    min_ratio: float = 4.5,
    fallback_hex: str | None = None,
    preserve_alpha: bool = False,
    want_qcolor: bool | None = None,
    theme_fn: Callable[..., Any] | None = None,
    theme_mod: Any = None,
    ratio_fn: Callable[[Any, Any], float] | None = None,
) -> QColor | str:
    """Guarantee WCAG >= ``min_ratio`` against ``backgrounds`` via ``theme.ensure_wcag_contrast`` with single shared fallback."""
    return_qcolor = isinstance(fg, QColor) if want_qcolor is None else bool(want_qcolor)
    fg_c = _as_qcolor(fg)
    orig_alpha = fg_c.alpha() if fg_c.isValid() else 255
    is_single_bg = isinstance(backgrounds, (str, QColor))
    raw_bgs: tuple[QColor | str, ...] = (backgrounds,) if is_single_bg else tuple(backgrounds)
    valid_bgs = tuple(c for b in raw_bgs if (c := _as_qcolor(b)).isValid())
    if not valid_bgs:
        if return_qcolor:
            return fg_c if fg_c.isValid() else QColor(255, 255, 255)
        return fg_c.name() if fg_c.isValid() else QColor(255, 255, 255).name()

    def _ratio(a: QColor | str, b: QColor | str) -> float:
        if callable(ratio_fn):
            return float(ratio_fn(a, b))
        return wcag_contrast(a, b, theme_mod=theme_mod)

    def _finish(col: QColor) -> QColor | str:
        out = QColor(col)
        if preserve_alpha:
            out.setAlpha(orig_alpha)
        elif out.alpha() != 255:
            out.setAlpha(255)
        return out if return_qcolor else out.name()

    fn = theme_fn if theme_fn is not None else (getattr(theme_mod, "ensure_wcag_contrast", None) if theme_mod is not None else None)
    if callable(fn):
        try:
            bg_arg: Any = backgrounds if is_single_bg else tuple(raw_bgs)
            if fallback_hex is not None:
                res = fn(fg, bg_arg, min_ratio=min_ratio, fallback_hex=fallback_hex)
            else:
                res = fn(fg, bg_arg, min_ratio=min_ratio)
            cand = _as_qcolor(res)
            if cand.isValid():
                return _finish(cand)
        except Exception:
            pass

    cand_alpha = orig_alpha if preserve_alpha else 255

    if fg_c.isValid():
        opaque_fg = QColor(fg_c.red(), fg_c.green(), fg_c.blue(), cand_alpha)
        if all(_ratio(opaque_fg, bg) >= min_ratio for bg in valid_bgs):
            return _finish(opaque_fg)
    else:
        opaque_fg = None

    if fallback_hex:
        fb_c = _as_qcolor(fallback_hex)
        if fb_c.isValid():
            fb_c = QColor(fb_c.red(), fb_c.green(), fb_c.blue(), cand_alpha)
        if fb_c.isValid() and all(_ratio(fb_c, bg) >= min_ratio for bg in valid_bgs):
            if opaque_fg is None:
                return _finish(fb_c)
            lo, hi = 0.0, 1.0
            best = fb_c
            for _ in range(14):
                mid = (lo + hi) * 0.5
                cand = QColor(
                    int(round(opaque_fg.red() + (fb_c.red() - opaque_fg.red()) * mid)),
                    int(round(opaque_fg.green() + (fb_c.green() - opaque_fg.green()) * mid)),
                    int(round(opaque_fg.blue() + (fb_c.blue() - opaque_fg.blue()) * mid)),
                    cand_alpha,
                )
                if all(_ratio(cand, bg) >= min_ratio for bg in valid_bgs):
                    best = cand
                    hi = mid
                else:
                    lo = mid
            return _finish(best)

    avg_lum = sum(_fallback_rel_luminance(bg) for bg in valid_bgs) / float(len(valid_bgs))
    light_pole = QColor(255, 255, 255, cand_alpha)
    dark_pole = QColor(0, 0, 0, cand_alpha)
    poles = (dark_pole, light_pole) if avg_lum >= 0.179 else (light_pole, dark_pole)
    if opaque_fg is not None:
        for pole in poles:
            if all(_ratio(pole, bg) >= min_ratio for bg in valid_bgs):
                lo, hi = 0.0, 1.0
                best = pole
                for _ in range(14):
                    mid = (lo + hi) * 0.5
                    cand = QColor(
                        int(round(opaque_fg.red() + (pole.red() - opaque_fg.red()) * mid)),
                        int(round(opaque_fg.green() + (pole.green() - opaque_fg.green()) * mid)),
                        int(round(opaque_fg.blue() + (pole.blue() - opaque_fg.blue()) * mid)),
                        cand_alpha,
                    )
                    if all(_ratio(cand, bg) >= min_ratio for bg in valid_bgs):
                        best = cand
                        hi = mid
                    else:
                        lo = mid
                return _finish(best)
    best_pole = max(poles, key=lambda c: min(_ratio(c, bg) for bg in valid_bgs))
    return _finish(best_pole)
