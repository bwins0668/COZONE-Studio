"""Unified Studio 8.0 motion primitives: QPC FrameClock binding, real PhysicsSpring, theme veil & skeletons."""
from __future__ import annotations

import math
import sys
import time
import weakref
from typing import Any, Callable

from PySide6.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
)
from PySide6.QtGui import (
    QColor,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
    QWindow,
)
from PySide6.QtWidgets import QAbstractItemView, QApplication, QStackedWidget, QVBoxLayout, QWidget

try:
    import shiboken6 as _shiboken6
except ImportError:  # pragma: no cover - PySide6 ships shiboken6
    _shiboken6 = None

from ..frame_clock import FrameClock
from ..motion_policy import MotionPolicy
from . import theme as _studio_theme_mod
from .theme import apply_windows_titlebar, studio_theme

# Standard Linear / Raycast timing grammar (ms)
MOTION_MICRO = 115
MOTION_STANDARD = 190
MOTION_EMPHASIS = 240
MOTION_SPRING = 140
MOTION_SPRING_MAX_SETTLE_SEC = 0.132
MOTION_SURFACE_VEIL = 110

# Tight outgoing-only snapshot budget for FadeSlideStack: never grab the incoming page, and skip
# outgoing.grab() for heavy item views (> 24 rows), native video/web surfaces, oversized pages, or
# widgets that exceeded this budget — falling back to a lightweight ~110ms zero-grab surface veil.
_GRAB_BUDGET_MS: float = 8.0
_MAX_SNAPSHOT_HEIGHT_PX: int = 1400
_MAX_SNAPSHOT_ITEM_ROWS: int = 24
_MAX_SNAPSHOT_CHILD_WIDGETS: int = 20


def _loaded_qt_class(module_name: str, attr_name: str) -> type[QWidget] | None:
    """Return an already-imported Qt widget class without triggering eager imports (Lite-safe)."""
    mod = sys.modules.get(module_name)
    if mod is None:
        return None
    cls = getattr(mod, attr_name, None)
    return cls if isinstance(cls, type) and issubclass(cls, QWidget) else None

_FORCE_MOTION_IN_TESTS: bool = False


def set_force_motion_for_tests(enabled: bool) -> None:
    """Allow unit tests to explicitly exercise animation code paths under offscreen Qt."""
    global _FORCE_MOTION_IN_TESTS
    _FORCE_MOTION_IN_TESTS = bool(enabled)


def _qt_valid(obj: Any) -> bool:
    """Return True when ``obj`` is a live, non-deleted Qt C++ object (or a non-Qt Python object)."""
    if obj is None:
        return False
    sk_mod = sys.modules.get("cozone.gui.studio.section_kit")
    sk_fn = getattr(sk_mod, "is_qt_valid", None) if sk_mod is not None else None
    if callable(sk_fn):
        try:
            return bool(sk_fn(obj))
        except Exception:
            pass
    if _shiboken6 is not None:
        try:
            return bool(_shiboken6.isValid(obj))
        except TypeError:
            return True
    return True


def _as_qcolor(col: str | QColor) -> QColor:
    return col if isinstance(col, QColor) else QColor(str(col or ""))


def _rel_luminance(col: str | QColor) -> float:
    """WCAG 2.1 relative luminance; delegates to theme.relative_luminance when available."""
    fn = getattr(_studio_theme_mod, "relative_luminance", None)
    if callable(fn):
        try:
            return float(fn(col))
        except Exception:
            pass
    c = _as_qcolor(col)
    if not c.isValid():
        return 0.0

    def _lin(ch: float) -> float:
        return ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(c.redF()) + 0.7152 * _lin(c.greenF()) + 0.0722 * _lin(c.blueF())


def _wcag_contrast(fg: str | QColor, bg: str | QColor) -> float:
    """WCAG 2.1 contrast ratio; delegates to theme.wcag_contrast_ratio when available."""
    fn = getattr(_studio_theme_mod, "wcag_contrast_ratio", None)
    if callable(fn):
        try:
            return float(fn(fg, bg))
        except Exception:
            pass
    l1, l2 = _rel_luminance(fg), _rel_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _ensure_contrast(
    fg_hex: str,
    bg_hex: str,
    *,
    min_ratio: float = 4.5,
    fallback_hex: str = "",
) -> str:
    """Ensure foreground color string meets WCAG contrast against background."""
    fn = getattr(_studio_theme_mod, "ensure_wcag_contrast", None)
    if callable(fn):
        try:
            res = fn(fg_hex, bg_hex, min_ratio=min_ratio, fallback_hex=fallback_hex or None)
            if isinstance(res, QColor) and res.isValid():
                return res.name()
            if isinstance(res, str) and res:
                return res
        except Exception:
            pass
    fg = _as_qcolor(fg_hex)
    bg = _as_qcolor(bg_hex)
    if fg.isValid() and bg.isValid() and _wcag_contrast(fg, bg) >= min_ratio:
        return fg.name()
    if fallback_hex:
        fb = _as_qcolor(fallback_hex)
        if fb.isValid() and bg.isValid() and _wcag_contrast(fb, bg) >= min_ratio:
            return fb.name()
    candidates = [
        QColor(studio_theme.token(tok))
        for tok in ("text", "accent_fg", "surface", "bg", "accent_hover", "card")
    ]
    valid_cands = [c for c in candidates if c.isValid()]
    if not bg.isValid():
        if fg.isValid():
            return fg.name()
        return valid_cands[0].name() if valid_cands else studio_theme.token("text")
    best = max(valid_cands, key=lambda c: _wcag_contrast(c, bg))
    return best.name()


def _contrast_color(
    fg: QColor,
    bg: QColor,
    *,
    min_ratio: float = 4.5,
    fallback: QColor | None = None,
) -> QColor:
    """Ensure QColor foreground meets WCAG contrast against background."""
    fn = getattr(_studio_theme_mod, "ensure_wcag_contrast", None)
    if callable(fn):
        try:
            fb_hex = fallback.name() if (fallback is not None and fallback.isValid()) else None
            res = fn(fg, bg, min_ratio=min_ratio, fallback_hex=fb_hex)
            if isinstance(res, QColor) and res.isValid():
                return res
            if isinstance(res, str) and res:
                c = QColor(res)
                if c.isValid():
                    return c
        except Exception:
            pass
    if fg.isValid() and bg.isValid() and _wcag_contrast(fg, bg) >= min_ratio:
        return fg
    if fallback is not None and fallback.isValid() and bg.isValid() and _wcag_contrast(fallback, bg) >= min_ratio:
        return fallback
    light = QColor(255, 255, 255)
    dark = QColor(9, 9, 11)
    if not bg.isValid():
        return fg if fg.isValid() else light
    return light if _wcag_contrast(light, bg) >= _wcag_contrast(dark, bg) else dark


def _widget_window_minimized(widget: QWidget | None) -> bool:
    """True when ``widget``'s top-level window is currently minimized."""
    if not _qt_valid(widget):
        return False
    try:
        win = widget.window() if isinstance(widget, QWidget) else None
        if _qt_valid(win):
            return bool(win.windowState() & Qt.WindowMinimized)
    except RuntimeError:
        return False
    return False


def _widget_window_inactive(widget: QWidget | None) -> bool:
    """True when ``widget``'s host window or clock is explicitly deactivated/backgrounded."""
    if not _qt_valid(widget):
        return False
    try:
        win = widget.window() if isinstance(widget, QWidget) else None
        clk = window_frame_clock(widget)
        if clk is not None and (
            getattr(clk, "_window_inactive", False) or getattr(clk, "_app_inactive", False)
        ):
            return True
        if _qt_valid(win) and bool(getattr(win, "_og_window_inactive", False)):
            return True
    except RuntimeError:
        return False
    return False


def _set_window_inactive(win: QObject | None, inactive: bool, *, clear_app: bool = False) -> None:
    """Atomically synchronize host-window and FrameClock inactive flags regardless of eventFilter order."""
    if not _qt_valid(win):
        return
    flag = bool(inactive)
    try:
        setattr(win, "_og_window_inactive", flag)
    except Exception:
        pass
    clk = getattr(win, "_og_frame_clock", None) or getattr(win, "frame_clock", None)
    if clk is None and isinstance(win, QWidget):
        clk = window_frame_clock(win)
    if isinstance(clk, FrameClock) and _qt_valid(clk) and not getattr(clk, "_closed", False):
        try:
            setattr(clk, "_window_inactive", flag)
            if not flag and clear_app:
                setattr(clk, "_app_inactive", False)
        except Exception:
            pass


def _bind_widget_theme(widget: QWidget, on_change: Callable[[QWidget], None]) -> Callable[[], None]:
    """Weakly bind ``studio_theme.theme_changed`` to ``widget`` with automatic disconnect on destroy."""
    ref = weakref.ref(widget)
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
        if w is None or not _qt_valid(w):
            _unbind()
            return
        try:
            on_change(w)
        except RuntimeError:
            _unbind()

    studio_theme.theme_changed.connect(_on_theme)
    try:
        widget.destroyed.connect(_unbind)
    except (AttributeError, RuntimeError, TypeError):
        pass
    return _unbind


def _bind_clock_policy(
    widget: QWidget,
    clk: FrameClock | None,
    on_change: Callable[[QWidget], None],
) -> Callable[[], None] | None:
    """Weakly bind a FrameClock MotionPolicy.changed signal to ``widget``."""
    if clk is None or not _qt_valid(widget):
        return None
    policy = getattr(clk, "policy", None)
    sig = getattr(policy, "changed", None)
    if sig is None:
        return None
    ref = weakref.ref(widget)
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
        w = ref()
        if w is None or not _qt_valid(w):
            _unbind()
            return
        try:
            on_change(w)
        except RuntimeError:
            _unbind()

    try:
        sig.connect(_on_policy)
        widget.destroyed.connect(_unbind)
        return _unbind
    except (AttributeError, RuntimeError, TypeError):
        return None


class _WindowMotionGuard(QObject):
    """Watch host window minimize/deactivate/hide/show transitions to enforce 0% idle shimmer CPU."""

    def __init__(self, widget: QWidget, on_pause: Callable[[], None], on_sync: Callable[[], None]):
        super().__init__(widget)
        self._widget_ref = weakref.ref(widget)
        self._on_pause = on_pause
        self._on_sync = on_sync
        self._watched_win_ref: weakref.ReferenceType[QWidget] | None = None
        self._closed = False
        self.rebind()

    def rebind(self) -> None:
        if self._closed:
            return
        w = self._widget_ref()
        old_win = self._watched_win_ref() if self._watched_win_ref is not None else None
        new_win = None
        if _qt_valid(w):
            try:
                new_win = w.window()
            except RuntimeError:
                new_win = None
        if old_win is new_win:
            return
        if _qt_valid(old_win) and _qt_valid(self):
            try:
                old_win.removeEventFilter(self)
            except Exception:
                pass
        self._watched_win_ref = None
        if _qt_valid(new_win) and _qt_valid(self):
            try:
                new_win.installEventFilter(self)
                self._watched_win_ref = weakref.ref(new_win)
            except Exception:
                self._watched_win_ref = None

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if self._closed:
            return False
        w = self._widget_ref()
        if not _qt_valid(w):
            self.close()
            return False
        etype = event.type()
        if etype in (QEvent.WindowDeactivate, QEvent.ApplicationDeactivate):
            _set_window_inactive(watched, True)
            self._on_pause()
        elif etype in (QEvent.WindowActivate, QEvent.ApplicationActivate):
            _set_window_inactive(watched, False, clear_app=True)
            self._on_sync()
        elif etype in (QEvent.Hide, QEvent.Close):
            self._on_pause()
        elif etype == QEvent.WindowStateChange:
            if _widget_window_minimized(w):
                self._on_pause()
            else:
                self._on_sync()
        elif etype == QEvent.Show:
            app = QGuiApplication.instance()
            active_win = QApplication.activeWindow() if isinstance(app, QApplication) else None
            if _qt_valid(watched) and (
                active_win is None
                or active_win is watched
                or (isinstance(watched, QWidget) and isinstance(active_win, QWidget) and watched.isAncestorOf(active_win))
            ):
                _set_window_inactive(watched, False, clear_app=True)
            self._on_sync()
        return False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        old_win = self._watched_win_ref() if self._watched_win_ref is not None else None
        self._watched_win_ref = None
        if _qt_valid(old_win) and _qt_valid(self):
            try:
                old_win.removeEventFilter(self)
            except Exception:
                pass
        if _qt_valid(self):
            try:
                self.deleteLater()
            except Exception:
                pass


def _is_reduced_motion() -> bool:
    """True when either ``studio_theme.reduced_motion`` or ``motion_feel == 'reduced'`` is active."""
    feel = str(getattr(studio_theme, "motion_feel", "fluid") or "fluid").strip().lower()
    return bool(getattr(studio_theme, "reduced_motion", False)) or feel == "reduced"


def motion_enabled(widget: QWidget | None = None) -> bool:
    """Return True when smooth UI transitions should run (honors reduced_motion, motion_feel & headless tests)."""
    if _is_reduced_motion():
        return False
    if widget is not None and not _qt_valid(widget):
        return False
    if _FORCE_MOTION_IN_TESTS:
        return True
    app = QGuiApplication.instance()
    if app is not None and app.platformName().lower() in ("offscreen", "minimal"):
        return False
    if widget is not None:
        try:
            if not widget.isVisible():
                return False
        except RuntimeError:
            return False
    return True


def motion_scale() -> float:
    """Duration multiplier driven by Control Center motion feel ('fluid' | 'snappy' | 'reduced')."""
    if _is_reduced_motion():
        return 0.0
    feel = str(getattr(studio_theme, "motion_feel", "fluid") or "fluid").strip().lower()
    if feel == "snappy":
        return 0.72
    return 1.0


def scaled_duration(ms: int) -> int:
    s = motion_scale()
    if s <= 0.0 or ms <= 0:
        return 0
    return max(55, int(round(ms * s)))


def spring_curve(overshoot: float = 0.82) -> QEasingCurve:
    """Crisp Raycast/Linear damped spring curve with restrained overshoot."""
    c = QEasingCurve(QEasingCurve.OutBack)
    c.setOvershoot(max(0.1, min(1.8, float(overshoot))))
    return c


def lerp_color(a: QColor, b: QColor, t: float) -> QColor:
    """Linearly interpolate two QColors across RGBA channels."""
    u = max(0.0, min(1.0, float(t)))
    return QColor(
        int(round(a.red() + (b.red() - a.red()) * u)),
        int(round(a.green() + (b.green() - a.green()) * u)),
        int(round(a.blue() + (b.blue() - a.blue()) * u)),
        int(round(a.alpha() + (b.alpha() - a.alpha()) * u)),
    )


class PhysicsSpring:
    """Critically/under-damped spring solver that preserves velocity across rapid retargets and settles <= 140ms."""

    def __init__(
        self,
        position: float = 0.0,
        target: float | None = None,
        *,
        velocity: float = 0.0,
        stiffness: float = 1050.0,
        damping: float = 62.0,
        epsilon: float = 0.01,
        vel_epsilon: float = 0.05,
        max_settle_sec: float | None = MOTION_SPRING_MAX_SETTLE_SEC,
    ):
        self.position = float(position)
        self.target = float(position if target is None else target)
        self.velocity = float(velocity)
        self.stiffness = max(20.0, float(stiffness))
        self.damping = max(1.0, float(damping))
        self.epsilon = max(1e-4, float(epsilon))
        self.vel_epsilon = max(1e-3, float(vel_epsilon))
        self.max_settle_sec: float | None = (
            None if max_settle_sec is None else max(0.02, float(max_settle_sec))
        )
        self._elapsed: float = 0.0
        self.settled = abs(self.target - self.position) <= self.epsilon and abs(self.velocity) <= self.vel_epsilon

    def retarget(
        self,
        new_target: float,
        *,
        stiffness: float | None = None,
        damping: float | None = None,
        max_settle_sec: float | None = None,
    ) -> None:
        self.target = float(new_target)
        if stiffness is not None:
            self.stiffness = max(20.0, float(stiffness))
        if damping is not None:
            self.damping = max(1.0, float(damping))
        if max_settle_sec is not None:
            self.max_settle_sec = max(0.02, float(max_settle_sec))
        self._elapsed = 0.0
        self.settled = abs(self.target - self.position) <= self.epsilon and abs(self.velocity) <= self.vel_epsilon
        if self.settled:
            self.position = self.target
            self.velocity = 0.0

    def step(self, dt: float) -> float:
        if self.settled:
            return self.position
        rem = max(1.0 / 240.0, min(0.05, float(dt or (1.0 / 60.0))))
        step_dt = rem
        max_sub = 1.0 / 120.0
        while rem > 1e-6:
            h = min(rem, max_sub)
            force = self.stiffness * (self.target - self.position) - self.damping * self.velocity
            self.velocity += force * h
            self.position += self.velocity * h
            rem -= h
        if not math.isfinite(self.position) or not math.isfinite(self.velocity):
            self.position = self.target
            self.velocity = 0.0
            self.settled = True
            return self.position
        self._elapsed += step_dt
        if self.max_settle_sec is not None:
            ratio = self._elapsed / self.max_settle_sec
            if ratio >= 1.0 - 1e-6:
                self.position = self.target
                self.velocity = 0.0
                self.settled = True
                return self.position
            if ratio > 0.55:
                # Smooth quadratic ease-out convergence over the final 45% of the settle budget
                u = (ratio - 0.55) / 0.45
                remaining = max(step_dt, self.max_settle_sec - self._elapsed + step_dt)
                alpha = min(1.0, (u * u) * (step_dt / remaining))
                self.position += (self.target - self.position) * alpha
                self.velocity *= max(0.0, 1.0 - alpha)
        if abs(self.target - self.position) <= self.epsilon and abs(self.velocity) <= self.vel_epsilon:
            self.position = self.target
            self.velocity = 0.0
            self.settled = True
        return self.position


class _StudioFrameClock(FrameClock):
    """FrameClock subclass that immediately halts its QTimer on window deactivate, close, or app background."""

    def __init__(self, window, policy=None, parent=None, *, clock=None, allow_offscreen=False):
        self._window_inactive: bool = False
        self._app_inactive: bool = False
        self._hiding_window: bool = False
        self._app_state_bound: bool = False
        super().__init__(window, policy=policy, parent=parent, clock=clock, allow_offscreen=allow_offscreen)
        app = QGuiApplication.instance()
        if app is not None:
            try:
                app.applicationStateChanged.connect(self._on_app_state_changed)
                self._app_state_bound = True
            except (AttributeError, RuntimeError, TypeError):
                pass
        if _qt_valid(window):
            try:
                top = window if isinstance(window, QWindow) else window.window()
                if _qt_valid(top) and top.isVisible():
                    active_win = QApplication.activeWindow() if isinstance(app, QApplication) else None
                    if (
                        active_win is not None
                        and active_win is not top
                        and not (
                            isinstance(top, QWidget)
                            and isinstance(active_win, QWidget)
                            and top.isAncestorOf(active_win)
                        )
                    ):
                        self._window_inactive = True
                        setattr(top, "_og_window_inactive", True)
            except RuntimeError:
                pass
        self._synchronize()

    def _on_app_state_changed(self, state) -> None:
        if self._closed:
            return
        inactive = state != Qt.ApplicationActive
        if inactive != self._app_inactive:
            self._app_inactive = inactive
            self._synchronize()

    def _eligible(self) -> tuple[bool, str]:
        if self._hiding_window:
            return False, "hidden"
        ready, reason = super()._eligible()
        if not ready:
            return False, reason
        if self._window_inactive or self._app_inactive:
            return False, "window_inactive"
        return True, "active"

    def eventFilter(self, watched, event):  # noqa: N802
        if not self._closed and watched in (self._window, self._top_window):
            kind = event.type()
            top = self._top_window if _qt_valid(self._top_window) else self._window
            if kind in (QEvent.WindowDeactivate, QEvent.ApplicationDeactivate):
                _set_window_inactive(top, True)
                self._window_inactive = True
                self._synchronize()
            elif kind in (QEvent.WindowActivate, QEvent.ApplicationActivate):
                _set_window_inactive(top, False, clear_app=True)
                self._window_inactive = False
                self._app_inactive = False
                self._synchronize()
            elif kind in (QEvent.Hide, QEvent.Close):
                self._hiding_window = True
                try:
                    self._synchronize()
                finally:
                    self._hiding_window = False
                return False
            elif kind == QEvent.Show:
                app = QGuiApplication.instance()
                active_win = QApplication.activeWindow() if isinstance(app, QApplication) else None
                if active_win is None or active_win is top or (
                    isinstance(top, QWidget)
                    and isinstance(active_win, QWidget)
                    and top.isAncestorOf(active_win)
                ):
                    _set_window_inactive(top, False, clear_app=True)
                    self._window_inactive = False
        return super().eventFilter(watched, event)

    def close(self, *_args) -> None:
        if self._app_state_bound:
            self._app_state_bound = False
            app = QGuiApplication.instance()
            if app is not None:
                try:
                    app.applicationStateChanged.disconnect(self._on_app_state_changed)
                except (RuntimeError, TypeError):
                    pass
        super().close(*_args)


def _effective_motion_policy_args(settings: Any = None) -> tuple[str, int]:
    raw_mode = str(getattr(settings, "motion_mode", "") or ("reduced" if _is_reduced_motion() else "system")).strip().lower()
    if raw_mode == "reduced" or _is_reduced_motion():
        mode = "reduced"
    elif raw_mode in ("full", "snappy"):
        mode = "full" if raw_mode == "full" else "system"
    else:
        mode = "system"
    try:
        fps = int(getattr(settings, "animation_fps", 0) or 0)
    except (TypeError, ValueError):
        fps = 0
    return mode, (60 if fps == 60 else 0)


def attach_window_frame_clock(
    window: QWidget,
    settings: Any = None,
    *,
    allow_offscreen: bool = False,
) -> FrameClock:
    """Create and mount one shared QPC FrameClock + MotionPolicy on ``window``."""
    existing = getattr(window, "_og_frame_clock", None)
    if isinstance(existing, FrameClock) and _qt_valid(existing) and not getattr(existing, "_closed", False):
        return existing
    mode, fps = _effective_motion_policy_args(settings)
    policy = MotionPolicy({"motion_mode": mode, "animation_fps": fps}, parent=window)
    clock = _StudioFrameClock(
        window,
        policy=policy,
        parent=window,
        allow_offscreen=bool(allow_offscreen or _FORCE_MOTION_IN_TESTS),
    )
    setattr(window, "_og_motion_policy", policy)
    setattr(window, "_og_frame_clock", clock)
    return clock


def sync_window_motion_policy(window: QWidget | None, settings: Any = None) -> None:
    """Synchronize mounted window MotionPolicy and active motion widgets with Settings and studio_theme."""
    if not _qt_valid(window):
        return
    assert window is not None
    policy = getattr(window, "_og_motion_policy", None)
    if policy is not None and _qt_valid(policy):
        mode, fps = _effective_motion_policy_args(settings)
        policy.set_preferences(mode, fps)
    reduced = _is_reduced_motion()
    targets: list[QWidget] = [window]
    try:
        targets.extend(w for w in window.findChildren(QWidget) if _qt_valid(w))
    except RuntimeError:
        pass
    for w in targets:
        if not _qt_valid(w):
            continue
        if reduced:
            sp_store = getattr(w, "_og_spring_anims", None)
            if isinstance(sp_store, dict):
                for _k, drv in list(sp_store.items()):
                    if drv is not None and not getattr(drv, "_closed", True):
                        try:
                            drv.stop(invoke_finished=True)
                        except Exception:
                            pass
            for attr in ("_og_prop_anims", "_og_var_anims"):
                store = getattr(w, attr, None)
                if isinstance(store, dict):
                    for _k, anim in list(store.items()):
                        if anim is None or getattr(anim, "_og_cancelled", False):
                            continue
                        store.pop(_k, None)
                        snap_fn = getattr(anim, "_og_snap_fn", None)
                        try:
                            setattr(anim, "_og_cancelled", True)
                        except Exception:
                            pass
                        if _qt_valid(anim):
                            try:
                                anim.stop()
                                anim.deleteLater()
                            except Exception:
                                pass
                        if callable(snap_fn) and _qt_valid(w):
                            try:
                                snap_fn()
                            except Exception:
                                pass
            tmr_store = getattr(w, "_og_delay_timers", None)
            if isinstance(tmr_store, dict):
                for _k, tmr in list(tmr_store.items()):
                    if tmr is None or getattr(tmr, "_og_cancelled", False):
                        continue
                    if not getattr(tmr, "_og_snap_in_reduced", False):
                        continue
                    tmr_store.pop(_k, None)
                    snap_fn = getattr(tmr, "_og_snap_fn", None)
                    try:
                        setattr(tmr, "_og_cancelled", True)
                    except Exception:
                        pass
                    if _qt_valid(tmr):
                        try:
                            tmr.stop()
                            tmr.deleteLater()
                        except Exception:
                            pass
                    if callable(snap_fn) and _qt_valid(w):
                        try:
                            snap_fn()
                        except Exception:
                            pass
            ch = getattr(w, "_console_hover", None)
            if isinstance(ch, ConsoleHoverController) and not ch._closed:
                try:
                    ch._retarget(1.0 if ch.hovered else 0.0)
                except Exception:
                    pass
        sync_fn = getattr(w, "_sync_motion_state", None)
        if callable(sync_fn):
            try:
                sync_fn()
                w.update()
            except RuntimeError:
                pass
        bindings = getattr(w, "_og_clock_bindings", None)
        if isinstance(bindings, list):
            for b in list(bindings):
                try:
                    b._sync_activity()
                except Exception:
                    pass


def window_frame_clock(widget: QWidget | None) -> FrameClock | None:
    """Resolve the shared FrameClock attached to ``widget``'s window or ancestors."""
    if not _qt_valid(widget):
        return None
    seen: set[int] = set()
    cur: QObject | None = widget
    while _qt_valid(cur) and id(cur) not in seen:
        seen.add(id(cur))
        clk = getattr(cur, "_og_frame_clock", None) or getattr(cur, "frame_clock", None)
        if isinstance(clk, FrameClock) and _qt_valid(clk) and not getattr(clk, "_closed", False):
            return clk
        try:
            cur = cur.parent()
        except RuntimeError:
            break
    try:
        win = widget.window() if isinstance(widget, QWidget) else None
    except RuntimeError:
        win = None
    if _qt_valid(win) and win is not widget:
        clk = getattr(win, "_og_frame_clock", None) or getattr(win, "frame_clock", None)
        if isinstance(clk, FrameClock) and _qt_valid(clk) and not getattr(clk, "_closed", False):
            return clk
    return None


class _ClockBindingFilter(QObject):
    """Lifecycle filter keeping _ClockBinding paused when hidden, detached, minimized, or inactive."""

    def __init__(self, binding: _ClockBinding, parent: QObject):
        super().__init__(parent)
        self._binding_ref = weakref.ref(binding)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        b = self._binding_ref()
        if b is None or b._closed:
            return False
        etype = event.type()
        if etype in (
            QEvent.Hide,
            QEvent.HideToParent,
            QEvent.Close,
            QEvent.Show,
            QEvent.ShowToParent,
            QEvent.ParentChange,
            QEvent.WindowStateChange,
            QEvent.WindowDeactivate,
            QEvent.WindowActivate,
            QEvent.ApplicationDeactivate,
            QEvent.ApplicationActivate,
        ):
            b._on_lifecycle_event(watched, etype)
        return False


class _ClockBinding:
    """Subscribe a frame callback to the nearest window FrameClock with zero-leak idle deactivation."""

    def __init__(
        self,
        widget: QWidget,
        callback: Callable[[float], None],
        *,
        on_reduced: Callable[[], None] | None = None,
    ):
        self._widget = widget
        self._callback = callback
        self._on_reduced = on_reduced
        self._clock: FrameClock | None = None
        self._token: int | None = None
        self._fallback_timer: QTimer | None = None
        self._desired_active: bool = False
        self._active: bool = False
        self._closed: bool = False
        self._ever_shown: bool = False
        self._seen_hide_or_close: bool = False
        self._window_inactive: bool = False
        self._filter: _ClockBindingFilter | None = None
        self._watched_win_ref: weakref.ReferenceType[QWidget] | None = None
        if _qt_valid(widget):
            try:
                self._ever_shown = bool(widget.isVisible())
            except RuntimeError:
                self._ever_shown = False
            bindings = getattr(widget, "_og_clock_bindings", None)
            if not isinstance(bindings, list):
                bindings = []
                setattr(widget, "_og_clock_bindings", bindings)
            bindings.append(self)
            try:
                self_ref = weakref.ref(self)

                def _on_destroyed(*_args) -> None:
                    b = self_ref()
                    if b is not None:
                        b.close()

                widget.destroyed.connect(_on_destroyed)
            except Exception:
                pass
            try:
                flt = _ClockBindingFilter(self, widget)
                widget.installEventFilter(flt)
                self._filter = flt
                self._rebind_window_filter()
            except Exception:
                self._filter = None
            top = self._top_window()
            if _qt_valid(top) and bool(getattr(top, "_og_window_inactive", False)):
                self._window_inactive = True
        else:
            self._closed = True

    def _top_window(self) -> QWidget | None:
        if not _qt_valid(self._widget) or not isinstance(self._widget, QWidget):
            return None
        try:
            win = self._widget.window()
            return win if _qt_valid(win) else None
        except RuntimeError:
            return None

    def _rebind_window_filter(self) -> None:
        flt = self._filter
        if self._closed or flt is None or not _qt_valid(flt):
            return
        old_win = self._watched_win_ref() if self._watched_win_ref is not None else None
        top = self._top_window()
        target = top if (_qt_valid(top) and top is not self._widget) else None
        if old_win is target:
            return
        if _qt_valid(old_win) and old_win is not self._widget:
            try:
                old_win.removeEventFilter(flt)
            except Exception:
                pass
        self._watched_win_ref = None
        if target is not None:
            try:
                target.installEventFilter(flt)
                self._watched_win_ref = weakref.ref(target)
            except Exception:
                self._watched_win_ref = None

    def _detach_clock(self) -> None:
        if self._clock is not None and _qt_valid(self._clock) and self._token is not None:
            try:
                self._clock.unsubscribe(self._token)
            except Exception:
                pass
        self._token = None
        self._clock = None

    def _ensure_clock(self) -> FrameClock | None:
        if not _qt_valid(self._widget):
            self.close()
            return None
        resolved = window_frame_clock(self._widget)
        if self._clock is not None and (
            self._clock is not resolved
            or not _qt_valid(self._clock)
            or getattr(self._clock, "_closed", False)
        ):
            self._detach_clock()
        if resolved is not None and _qt_valid(resolved) and not getattr(resolved, "_closed", False):
            self._clock = resolved
            return self._clock
        return None

    @property
    def active(self) -> bool:
        return self._active

    def _can_run(self, *, hiding: bool = False) -> bool:
        if self._closed or not self._desired_active or not _qt_valid(self._widget):
            return False
        if hiding or _is_reduced_motion():
            return False
        top = self._top_window()
        if _qt_valid(top):
            try:
                if bool(top.windowState() & Qt.WindowMinimized):
                    return False
            except RuntimeError:
                return False
            if self._window_inactive or bool(getattr(top, "_og_window_inactive", False)):
                return False
        clk = self._clock
        if clk is not None and _qt_valid(clk) and not getattr(clk, "_closed", False):
            if getattr(clk, "_window_inactive", False) or getattr(clk, "_app_inactive", False):
                return False
        try:
            vis = bool(self._widget.isVisible())
        except RuntimeError:
            return False
        if vis:
            if _qt_valid(top) and top is not self._widget:
                try:
                    if not top.isVisible():
                        return False
                except RuntimeError:
                    return False
            return True
        # Headless unshown top-level test widget with attached FrameClock: FrameClock itself
        # keeps its QTimer stopped while hidden, while preserving unit-test subscriber accounting.
        if (
            _FORCE_MOTION_IN_TESTS
            and self._widget is top
            and not self._ever_shown
            and not self._seen_hide_or_close
            and clk is not None
        ):
            return True
        return False

    def _pause_transport(self) -> None:
        self._active = False
        self._stop_fallback()
        if (
            self._clock is not None
            and _qt_valid(self._clock)
            and self._token is not None
            and not getattr(self._clock, "_closed", False)
        ):
            try:
                self._clock.update_active(self._token, False)
            except Exception:
                pass

    def _dispatch_tick(self, now: float) -> None:
        if self._closed or not self._desired_active or not _qt_valid(self._widget):
            if self._closed or not _qt_valid(self._widget):
                self.close()
            else:
                self._pause_transport()
            return
        if _is_reduced_motion():
            self._pause_transport()
            if callable(self._on_reduced):
                self._on_reduced()
            return
        if not self._can_run():
            self._pause_transport()
            return
        self._callback(now)

    def _on_fallback(self) -> None:
        if self._closed or not _qt_valid(self._widget):
            self.close()
            return
        if not self._desired_active or not self._can_run():
            self._pause_transport()
            return
        clk = self._ensure_clock()
        if clk is not None:
            self._sync_activity()
            return
        self._callback(time.perf_counter())

    def _stop_fallback(self) -> None:
        tmr = self._fallback_timer
        if tmr is not None and _qt_valid(tmr):
            try:
                tmr.stop()
            except Exception:
                pass

    def _sync_activity(self, *, hiding: bool = False) -> None:
        if self._closed or not _qt_valid(self._widget):
            self.close()
            return
        clk = self._ensure_clock()
        if not self._desired_active or not self._can_run(hiding=hiding):
            self._pause_transport()
            return
        if clk is not None:
            self._stop_fallback()
            if self._token is None:
                self_ref = weakref.ref(self)

                def _weak_dispatch(now: float) -> None:
                    b = self_ref()
                    if b is not None:
                        b._dispatch_tick(now)

                self._token = clk.subscribe(_weak_dispatch, active=True)
            else:
                clk.update_active(self._token, True)
            self._active = True
            return
        if self._fallback_timer is None or not _qt_valid(self._fallback_timer):
            tmr = QTimer(self._widget)
            tmr.setInterval(16)
            self_ref = weakref.ref(self)

            def _weak_fb() -> None:
                b = self_ref()
                if b is not None:
                    b._on_fallback()

            tmr.timeout.connect(_weak_fb)
            self._fallback_timer = tmr
        if not self._fallback_timer.isActive():
            self._fallback_timer.start()
        self._active = True

    def _on_lifecycle_event(self, watched, etype) -> None:
        if self._closed or not _qt_valid(self._widget):
            self.close()
            return
        top = self._top_window()
        if etype in (QEvent.Hide, QEvent.HideToParent, QEvent.Close):
            if watched is self._widget:
                self._seen_hide_or_close = True
            self._sync_activity(hiding=True)
        elif etype == QEvent.ParentChange:
            self._rebind_window_filter()
            self._sync_activity()
        elif etype in (QEvent.WindowDeactivate, QEvent.ApplicationDeactivate):
            self._window_inactive = True
            _set_window_inactive(top, True)
            self._sync_activity()
        elif etype in (QEvent.WindowActivate, QEvent.ApplicationActivate):
            self._window_inactive = False
            _set_window_inactive(top, False, clear_app=True)
            self._sync_activity()
        elif etype == QEvent.WindowStateChange:
            self._sync_activity()
        elif etype in (QEvent.Show, QEvent.ShowToParent):
            if watched is self._widget:
                self._ever_shown = True
                self._seen_hide_or_close = False
            if _qt_valid(top) and watched is top:
                app = QGuiApplication.instance()
                active_win = QApplication.activeWindow() if isinstance(app, QApplication) else None
                if active_win is None or active_win is top or (
                    isinstance(top, QWidget)
                    and isinstance(active_win, QWidget)
                    and top.isAncestorOf(active_win)
                ):
                    self._window_inactive = False
                    _set_window_inactive(top, False, clear_app=True)
            self._rebind_window_filter()
            self._sync_activity()

    def set_active(self, active: bool) -> None:
        if self._closed or not _qt_valid(self._widget):
            self.close()
            return
        want = bool(active)
        self._desired_active = want
        if not want:
            self._pause_transport()
            return
        self._sync_activity()

    def close(self, *_args) -> None:
        if self._closed:
            return
        self._closed = True
        self._desired_active = False
        self._active = False
        self._stop_fallback()
        flt = self._filter
        self._filter = None
        old_win = self._watched_win_ref() if self._watched_win_ref is not None else None
        self._watched_win_ref = None
        if flt is not None and _qt_valid(flt):
            if _qt_valid(old_win) and old_win is not self._widget:
                try:
                    old_win.removeEventFilter(flt)
                except Exception:
                    pass
            if _qt_valid(self._widget):
                try:
                    self._widget.removeEventFilter(flt)
                except Exception:
                    pass
            try:
                flt.deleteLater()
            except Exception:
                pass
        tmr = self._fallback_timer
        self._fallback_timer = None
        if tmr is not None and _qt_valid(tmr):
            try:
                tmr.deleteLater()
            except Exception:
                pass
        self._detach_clock()
        if _qt_valid(self._widget):
            bindings = getattr(self._widget, "_og_clock_bindings", None)
            if isinstance(bindings, list):
                try:
                    bindings.remove(self)
                except ValueError:
                    pass


def bind_frame_clock(widget: QWidget, callback: Callable[[float], None]) -> _ClockBinding:
    """Create a managed FrameClock subscription bound to ``widget``'s lifecycle."""
    return _ClockBinding(widget, callback)


class _SpringHideGuard(QObject):
    """Settle and deactivate a running _SpringDriver immediately when its host widget hides or minimizes."""

    def __init__(self, driver: _SpringDriver, parent: QWidget):
        super().__init__(parent)
        self._driver: _SpringDriver | None = driver

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        drv = self._driver
        if drv is not None and not drv._closed and _qt_valid(drv.parent) and watched is drv.parent:
            etype = event.type()
            if etype in (QEvent.Hide, QEvent.HideToParent, QEvent.Close):
                drv.stop(invoke_finished=True)
            elif etype == QEvent.WindowStateChange and _widget_window_minimized(drv.parent):
                drv.stop(invoke_finished=True)
        return False


class _SpringDriver:
    """Drive scalar / QPointF / QRectF values through PhysicsSpring on the shared FrameClock."""

    def __init__(
        self,
        parent: QWidget,
        key: str,
        start: Any,
        end: Any,
        on_value: Callable[[Any], None],
        *,
        stiffness: float,
        damping: float,
        on_finished: Callable[[], None] | None,
    ):
        self.parent = parent
        self.key = key
        self.on_value = on_value
        self.on_finished = on_finished
        self._kind = self._detect_kind(end)
        self._last_ts: float | None = None
        self._closed = False
        self._hide_guard: _SpringHideGuard | None = None
        self._theme_unbind: Callable[[], None] | None = None
        s_vals = self._unpack(start)
        e_vals = self._unpack(end)
        k, c = self._scaled_params(stiffness, damping)
        settle_cap = self._settle_cap_sec()
        span = max((abs(b - a) for a, b in zip(s_vals, e_vals)), default=1.0)
        eps = 0.25 if (self._kind in ("rectf", "pointf") or span >= 4.0) else max(0.002, span * 0.004)
        veps = 1.5 if eps >= 0.2 else max(0.02, span * 0.03)
        self._springs = [
            PhysicsSpring(
                a,
                b,
                stiffness=k,
                damping=c,
                epsilon=eps,
                vel_epsilon=veps,
                max_settle_sec=settle_cap,
            )
            for a, b in zip(s_vals, e_vals)
        ]
        self._binding = _ClockBinding(parent, self._tick, on_reduced=self._finish)
        if not _qt_valid(parent):
            self.stop(invoke_finished=False)
            return
        if all(sp.settled for sp in self._springs) or _is_reduced_motion():
            self._finish()
            return
        try:
            drv_ref = weakref.ref(self)

            def _on_destroyed(*_args) -> None:
                drv = drv_ref()
                if drv is not None:
                    drv.stop(invoke_finished=False)

            parent.destroyed.connect(_on_destroyed)
        except Exception:
            pass
        try:
            drv_ref_t = weakref.ref(self)
            bound_t = [True]

            def _unbind_t(*_args) -> None:
                if not bound_t[0]:
                    return
                bound_t[0] = False
                try:
                    studio_theme.theme_changed.disconnect(_on_theme_t)
                except (RuntimeError, TypeError):
                    pass

            def _on_theme_t(_name: str = "") -> None:
                drv = drv_ref_t()
                if drv is None or drv._closed:
                    _unbind_t()
                    return
                if _is_reduced_motion():
                    drv._finish()

            studio_theme.theme_changed.connect(_on_theme_t)
            self._theme_unbind = _unbind_t
        except Exception:
            self._theme_unbind = None
        try:
            guard = _SpringHideGuard(self, parent)
            parent.installEventFilter(guard)
            self._hide_guard = guard
        except Exception:
            self._hide_guard = None
        self._binding.set_active(True)

    @staticmethod
    def _scaled_params(stiffness: float, damping: float) -> tuple[float, float]:
        feel = str(getattr(studio_theme, "motion_feel", "fluid") or "fluid").lower()
        if feel == "snappy":
            return float(stiffness) * 1.45, float(damping) * 1.24
        return float(stiffness), float(damping)

    @staticmethod
    def _settle_cap_sec() -> float:
        feel = str(getattr(studio_theme, "motion_feel", "fluid") or "fluid").lower()
        if feel == "snappy":
            return round(MOTION_SPRING_MAX_SETTLE_SEC * 0.72, 4)
        return MOTION_SPRING_MAX_SETTLE_SEC

    @staticmethod
    def _detect_kind(val: Any) -> str:
        if isinstance(val, QRectF):
            return "rectf"
        if isinstance(val, QPointF):
            return "pointf"
        if isinstance(val, int) and not isinstance(val, bool):
            return "int"
        return "float"

    def _unpack(self, val: Any) -> tuple[float, ...]:
        if isinstance(val, QRectF):
            return (float(val.x()), float(val.y()), float(val.width()), float(val.height()))
        if isinstance(val, QPointF):
            return (float(val.x()), float(val.y()))
        return (float(val),)

    def _pack(self, vals: tuple[float, ...]) -> Any:
        if self._kind == "rectf":
            return QRectF(vals[0], vals[1], vals[2], vals[3])
        if self._kind == "pointf":
            return QPointF(vals[0], vals[1])
        if self._kind == "int":
            return int(round(vals[0]))
        return float(vals[0])

    def retarget(
        self,
        end: Any,
        *,
        on_value: Callable[[Any], None],
        on_finished: Callable[[], None] | None,
        stiffness: float,
        damping: float,
    ) -> None:
        if self._closed or not _qt_valid(self.parent):
            self.stop(invoke_finished=False)
            return
        self.on_value = on_value
        self.on_finished = on_finished
        e_vals = self._unpack(end)
        k, c = self._scaled_params(stiffness, damping)
        settle_cap = self._settle_cap_sec()
        for sp, target in zip(self._springs, e_vals):
            sp.retarget(target, stiffness=k, damping=c, max_settle_sec=settle_cap)
        self._last_ts = None
        if all(sp.settled for sp in self._springs) or _is_reduced_motion() or not motion_enabled(self.parent):
            self._finish()
        else:
            self._binding.set_active(True)

    def _tick(self, now: float) -> None:
        if self._closed or not _qt_valid(self.parent):
            self.stop(invoke_finished=False)
            return
        if _is_reduced_motion() or _widget_window_minimized(self.parent):
            self._finish()
            return
        dt = (1.0 / 60.0) if self._last_ts is None else max(1.0 / 240.0, min(0.05, now - self._last_ts))
        self._last_ts = now
        vals = tuple(sp.step(dt) for sp in self._springs)
        if not _qt_valid(self.parent):
            self.stop(invoke_finished=False)
            return
        self.on_value(self._pack(vals))
        if not _qt_valid(self.parent):
            self.stop(invoke_finished=False)
            return
        if all(sp.settled for sp in self._springs):
            self._finish()

    def _finish(self) -> None:
        self.stop(invoke_finished=True)

    def stop(self, *, invoke_finished: bool = False) -> None:
        if self._closed:
            return
        self._closed = True
        unbind_t = self._theme_unbind
        self._theme_unbind = None
        if callable(unbind_t):
            try:
                unbind_t()
            except Exception:
                pass
        parent_alive = _qt_valid(self.parent)
        guard = self._hide_guard
        self._hide_guard = None
        if guard is not None:
            guard._driver = None
            if parent_alive and _qt_valid(guard):
                try:
                    self.parent.removeEventFilter(guard)
                except Exception:
                    pass
            if _qt_valid(guard):
                try:
                    guard.deleteLater()
                except Exception:
                    pass
        self._binding.set_active(False)
        self._binding.close()
        if parent_alive:
            store = getattr(self.parent, "_og_spring_anims", None)
            if isinstance(store, dict) and store.get(self.key) is self:
                store.pop(self.key, None)
        if invoke_finished and _qt_valid(self.parent):
            self.on_value(self._pack(tuple(sp.target for sp in self._springs)))
            if callable(self.on_finished) and _qt_valid(self.parent):
                self.on_finished()


def animate_spring(
    parent: QWidget,
    key: str,
    start: Any,
    end: Any,
    on_value: Callable[[Any], None],
    *,
    stiffness: float = 1050.0,
    damping: float = 62.0,
    on_finished: Callable[[], None] | None = None,
) -> _SpringDriver | None:
    """Interruptible spring animation driven by the shared FrameClock with velocity preserved."""
    if not _qt_valid(parent):
        return None
    store = getattr(parent, "_og_spring_anims", None)
    if store is None:
        store = {}
        setattr(parent, "_og_spring_anims", store)
    if not motion_enabled(parent) or motion_scale() <= 0.0:
        prev = store.pop(key, None)
        if prev is not None:
            prev.stop(invoke_finished=False)
        if _qt_valid(parent):
            on_value(end)
            if callable(on_finished) and _qt_valid(parent):
                on_finished()
        return None
    prev = store.get(key)
    if isinstance(prev, _SpringDriver) and not prev._closed and prev._kind == _SpringDriver._detect_kind(end):
        prev.retarget(end, on_value=on_value, on_finished=on_finished, stiffness=stiffness, damping=damping)
        return prev
    if prev is not None:
        prev.stop(invoke_finished=False)
    drv = _SpringDriver(parent, key, start, end, on_value, stiffness=stiffness, damping=damping, on_finished=on_finished)
    if drv._closed:
        return None
    store[key] = drv
    return drv


def animate_property(
    target: QWidget,
    prop_name: bytes,
    start: Any,
    end: Any,
    *,
    duration: int = MOTION_STANDARD,
    curve: QEasingCurve.Type | QEasingCurve = QEasingCurve.OutCubic,
    on_finished: Callable[[], None] | None = None,
) -> QPropertyAnimation | None:
    """Safely animate a Qt property on ``target``, cancelling any overlapping animation on the same key."""
    if not _qt_valid(target):
        return None
    store = getattr(target, "_og_prop_anims", None)
    if store is None:
        store = {}
        setattr(target, "_og_prop_anims", store)
    prev = store.pop(prop_name, None)
    if prev is not None:
        try:
            setattr(prev, "_og_cancelled", True)
        except Exception:
            pass
        if _qt_valid(prev):
            try:
                prev.stop()
                prev.deleteLater()
            except Exception:
                pass

    eff_dur = scaled_duration(int(duration))
    if not motion_enabled(target) or eff_dur <= 0:
        if _qt_valid(target):
            try:
                target.setProperty(prop_name.decode("ascii", "ignore"), end)
            except RuntimeError:
                return None
            if callable(on_finished) and _qt_valid(target):
                on_finished()
        return None

    anim = QPropertyAnimation(target, prop_name, target)
    setattr(anim, "_og_cancelled", False)
    anim.setDuration(eff_dur)
    anim.setEasingCurve(curve)
    anim.setStartValue(start)
    anim.setEndValue(end)
    anim_ref = weakref.ref(anim)

    def _cancel_on_destroy(*_args) -> None:
        a = anim_ref()
        if a is not None:
            try:
                setattr(a, "_og_cancelled", True)
            except Exception:
                pass

    try:
        target.destroyed.connect(_cancel_on_destroy)
    except Exception:
        pass

    def _done() -> None:
        if getattr(anim, "_og_cancelled", False):
            return
        if _qt_valid(target):
            if store.get(prop_name) is anim:
                store.pop(prop_name, None)
            if callable(on_finished) and _qt_valid(target):
                on_finished()
        if _qt_valid(anim):
            try:
                anim.deleteLater()
            except Exception:
                pass

    def _snap_prop() -> None:
        if _qt_valid(target):
            try:
                target.setProperty(prop_name.decode("ascii", "ignore"), end)
            except RuntimeError:
                return
            if callable(on_finished) and _qt_valid(target):
                on_finished()

    setattr(anim, "_og_snap_fn", _snap_prop)
    anim.finished.connect(_done)
    store[prop_name] = anim
    anim.start()
    return anim


def animate_variant(
    parent: QWidget,
    key: str,
    start: Any,
    end: Any,
    on_value: Callable[[Any], None],
    *,
    duration: int = MOTION_STANDARD,
    curve: QEasingCurve.Type | QEasingCurve = QEasingCurve.OutCubic,
    on_finished: Callable[[], None] | None = None,
) -> QVariantAnimation | None:
    """Animate an arbitrary interpolated value (float, QRectF, QColor) without QGraphicsEffect overhead."""
    if not _qt_valid(parent):
        return None
    store = getattr(parent, "_og_var_anims", None)
    if store is None:
        store = {}
        setattr(parent, "_og_var_anims", store)
    prev = store.pop(key, None)
    if prev is not None:
        try:
            setattr(prev, "_og_cancelled", True)
        except Exception:
            pass
        if _qt_valid(prev):
            try:
                prev.stop()
                prev.deleteLater()
            except Exception:
                pass

    eff_dur = scaled_duration(int(duration))
    if not motion_enabled(parent) or eff_dur <= 0:
        if _qt_valid(parent):
            on_value(end)
            if callable(on_finished) and _qt_valid(parent):
                on_finished()
        return None

    anim = QVariantAnimation(parent)
    setattr(anim, "_og_cancelled", False)
    anim.setDuration(eff_dur)
    anim.setEasingCurve(curve)
    anim.setStartValue(start)
    anim.setEndValue(end)
    anim_ref = weakref.ref(anim)

    def _cancel_on_destroy(*_args) -> None:
        a = anim_ref()
        if a is not None:
            try:
                setattr(a, "_og_cancelled", True)
            except Exception:
                pass

    try:
        parent.destroyed.connect(_cancel_on_destroy)
    except Exception:
        pass

    def _on_val(val: Any) -> None:
        if getattr(anim, "_og_cancelled", False):
            return
        if not _qt_valid(parent):
            setattr(anim, "_og_cancelled", True)
            if _qt_valid(anim):
                try:
                    anim.stop()
                except Exception:
                    pass
            return
        if _is_reduced_motion():
            setattr(anim, "_og_cancelled", True)
            if store.get(key) is anim:
                store.pop(key, None)
            if _qt_valid(anim):
                try:
                    anim.stop()
                    anim.deleteLater()
                except Exception:
                    pass
            on_value(end)
            if callable(on_finished) and _qt_valid(parent):
                on_finished()
            return
        on_value(val)

    def _done() -> None:
        if getattr(anim, "_og_cancelled", False):
            return
        if _qt_valid(parent):
            if store.get(key) is anim:
                store.pop(key, None)
            if callable(on_finished) and _qt_valid(parent):
                on_finished()
        if _qt_valid(anim):
            try:
                anim.deleteLater()
            except Exception:
                pass

    def _snap_var() -> None:
        if _qt_valid(parent):
            on_value(end)
            if callable(on_finished) and _qt_valid(parent):
                on_finished()

    setattr(anim, "_og_snap_fn", _snap_var)
    anim.valueChanged.connect(_on_val)
    anim.finished.connect(_done)
    store[key] = anim
    anim.start()
    return anim


def schedule_guarded_delay(
    widget: QWidget,
    delay_ms: int,
    callback: Callable[[], Any],
    *,
    key: str | None = None,
    snap_in_reduced: bool = True,
) -> QTimer | None:
    """Run ``callback`` after ``delay_ms`` guarded by ``shiboken6.isValid(widget)``; snaps in reduced motion."""
    if not _qt_valid(widget):
        return None
    store = getattr(widget, "_og_delay_timers", None)
    if not isinstance(store, dict):
        store = {}
        setattr(widget, "_og_delay_timers", store)
    timer_key = key if key is not None else f"_anon_{id(callback)}_{time.monotonic_ns()}"
    prev = store.pop(timer_key, None)
    if prev is not None:
        try:
            setattr(prev, "_og_cancelled", True)
        except Exception:
            pass
        if _qt_valid(prev):
            try:
                prev.stop()
                prev.deleteLater()
            except Exception:
                pass

    ms = max(0, int(delay_ms))
    if ms <= 0 or (snap_in_reduced and _is_reduced_motion()):
        if _qt_valid(widget):
            callback()
        return None

    tmr = QTimer(widget)
    setattr(tmr, "_og_cancelled", False)
    tmr.setSingleShot(True)
    tmr.setInterval(ms)
    tmr_ref = weakref.ref(tmr)

    def _cancel_on_destroy(*_args) -> None:
        t = tmr_ref()
        if t is not None:
            try:
                setattr(t, "_og_cancelled", True)
            except Exception:
                pass

    try:
        widget.destroyed.connect(_cancel_on_destroy)
    except Exception:
        pass

    def _fire() -> None:
        if getattr(tmr, "_og_cancelled", False):
            return
        alive = _qt_valid(widget)
        if alive and store.get(timer_key) is tmr:
            store.pop(timer_key, None)
        if _qt_valid(tmr):
            try:
                tmr.stop()
                tmr.deleteLater()
            except Exception:
                pass
        if alive:
            callback()

    setattr(tmr, "_og_snap_in_reduced", bool(snap_in_reduced))
    setattr(tmr, "_og_snap_fn", lambda: callback() if _qt_valid(widget) else None)
    tmr.timeout.connect(_fire)
    store[timer_key] = tmr
    tmr.start()
    return tmr


def stop_animations_for(widget: QWidget | None, *, recursive: bool = True) -> int:
    """Actively tear down all property, variant, spring, delay-timer & hover animations on ``widget``."""
    if not _qt_valid(widget):
        return 0
    targets: list[QWidget] = [widget]
    if recursive:
        try:
            targets.extend(w for w in widget.findChildren(QWidget) if _qt_valid(w))
        except RuntimeError:
            pass

    stopped = 0
    seen_anims: set[int] = set()
    for w in targets:
        if not _qt_valid(w):
            continue

        # 1. Property & variant animations
        for attr in ("_og_prop_anims", "_og_var_anims"):
            store = getattr(w, attr, None)
            if isinstance(store, dict):
                for _k, anim in list(store.items()):
                    store.pop(_k, None)
                    if anim is None:
                        continue
                    seen_anims.add(id(anim))
                    try:
                        setattr(anim, "_og_cancelled", True)
                    except Exception:
                        pass
                    if _qt_valid(anim):
                        try:
                            anim.stop()
                            anim.deleteLater()
                            stopped += 1
                        except Exception:
                            pass

        # 2. Spring drivers
        sp_store = getattr(w, "_og_spring_anims", None)
        if isinstance(sp_store, dict):
            for _k, drv in list(sp_store.items()):
                sp_store.pop(_k, None)
                if drv is not None:
                    try:
                        if not getattr(drv, "_closed", True):
                            stopped += 1
                        drv.stop(invoke_finished=False)
                    except Exception:
                        pass

        # 3. Guarded delay timers
        tmr_store = getattr(w, "_og_delay_timers", None)
        if isinstance(tmr_store, dict):
            for _k, tmr in list(tmr_store.items()):
                tmr_store.pop(_k, None)
                if tmr is None:
                    continue
                try:
                    setattr(tmr, "_og_cancelled", True)
                except Exception:
                    pass
                if _qt_valid(tmr):
                    try:
                        if tmr.isActive():
                            stopped += 1
                        tmr.stop()
                        tmr.deleteLater()
                    except Exception:
                        pass

        # 4. Managed FrameClock bindings
        bindings = getattr(w, "_og_clock_bindings", None)
        if isinstance(bindings, list):
            for b in list(bindings):
                try:
                    if getattr(b, "active", False):
                        stopped += 1
                    b.close()
                except Exception:
                    pass
            bindings.clear()

        # 5. ConsoleHoverController
        ch = getattr(w, "_console_hover", None)
        if isinstance(ch, ConsoleHoverController):
            if ch.active:
                stopped += 1
            ch.deactivate()

        # 6. ShimmerSkeleton / LoadingPulseBar / SkeletonView / Veil helpers
        if isinstance(w, ShimmerSkeleton):
            if _qt_valid(w._anim):
                seen_anims.add(id(w._anim))
                if w._anim.state() == QVariantAnimation.Running:
                    w._anim.stop()
                    stopped += 1
            if w._clock_binding is not None:
                if w._clock_binding.active:
                    stopped += 1
                w._clock_binding.set_active(False)
        elif hasattr(w, "_stop_motion") and callable(getattr(w, "_stop_motion", None)):
            was_anim = getattr(w, "is_animating", False)
            if callable(was_anim):
                try:
                    was_anim = bool(was_anim())
                except Exception:
                    was_anim = False
            try:
                w._stop_motion()
                if was_anim:
                    stopped += 1
            except Exception:
                pass
        elif isinstance(w, _CrossfadeVeil):
            w.cancel()
        elif isinstance(w, WindowThemeVeil):
            w._pix = None
            w._opacity = 0.0

        # 7. Any remaining direct running QAbstractAnimation children owned by w
        try:
            for anim in w.findChildren(QAbstractAnimation, options=Qt.FindDirectChildrenOnly):
                if id(anim) in seen_anims or not _qt_valid(anim):
                    continue
                if anim.state() == QAbstractAnimation.Running:
                    try:
                        setattr(anim, "_og_cancelled", True)
                    except Exception:
                        pass
                    anim.stop()
                    stopped += 1
        except RuntimeError:
            pass

    return stopped


class AnimatedProgressTracker:
    """Lightweight 60fps exponential damping tracker so progress bars & ring gauges glide smoothly."""

    def __init__(self, smoothing: float = 0.24):
        self._smoothing = max(0.05, min(0.9, float(smoothing)))
        self._values: dict[str, float] = {}

    def value_for(self, key: str, target: float, *, animate: bool = True) -> float:
        t = max(0.0, min(100.0, float(target or 0.0)))
        if not animate or key not in self._values:
            self._values[key] = t
            return t
        cur = self._values[key]
        if abs(t - cur) < 0.25 or t >= 99.9:
            self._values[key] = t
            return t
        nxt = cur + (t - cur) * self._smoothing
        self._values[key] = nxt
        return nxt

    def prune(self, alive_keys: set[str]) -> None:
        for k in list(self._values.keys()):
            if k not in alive_keys:
                self._values.pop(k, None)

    def has_pending(self, targets: dict[str, float]) -> bool:
        for k, t in targets.items():
            cur = self._values.get(k)
            if cur is not None and abs(float(t) - cur) >= 0.35:
                return True
        return False


class WindowThemeVeil(QWidget):
    """Smooth 210ms full-window crossfade veil eliminating harsh flashes when switching themes or accents."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self._pix: QPixmap | None = None
        self._opacity: float = 0.0
        self.hide()

    def capture_and_run(self, switch_fn: Callable[[], None], *, duration: int = 215) -> None:
        if not _qt_valid(self):
            switch_fn()
            return
        host = self.parentWidget()
        if self.isVisible():
            self.hide()
        self._pix = None
        if not _qt_valid(host) or not motion_enabled(host) or host.width() < 80 or host.height() < 80:
            switch_fn()
            return
        snap = host.grab()
        switch_fn()
        if snap.isNull() or not _qt_valid(self) or not _qt_valid(host):
            return
        self._pix = snap
        self._opacity = 1.0
        self.setGeometry(0, 0, host.width(), host.height())
        self.show()
        self.raise_()

        def _tick(val) -> None:
            if not _qt_valid(self):
                return
            self._opacity = max(0.0, 1.0 - float(val))
            self.update()

        def _end() -> None:
            if not _qt_valid(self):
                return
            self._pix = None
            self._opacity = 0.0
            self.hide()

        animate_variant(
            self,
            "theme_veil",
            0.0,
            1.0,
            _tick,
            duration=duration,
            curve=QEasingCurve.OutQuart,
            on_finished=_end,
        )

    def hideEvent(self, event) -> None:  # noqa: N802
        store = getattr(self, "_og_var_anims", None)
        if isinstance(store, dict):
            anim = store.pop("theme_veil", None)
            if anim is not None:
                try:
                    setattr(anim, "_og_cancelled", True)
                except Exception:
                    pass
                if _qt_valid(anim):
                    try:
                        anim.stop()
                        anim.deleteLater()
                    except Exception:
                        pass
        self._pix = None
        self._opacity = 0.0
        super().hideEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        if self._pix is None or self._pix.isNull() or self._opacity <= 0.01:
            return
        p = QPainter(self)
        p.setOpacity(self._opacity)
        p.drawPixmap(QPoint(0, 0), self._pix)
        p.end()


class _CrossfadeVeil(QWidget):
    """Lightweight pixmap/surface overlay painting an outgoing fade-out or zero-grab surface veil."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self._old_pix: QPixmap | None = None
        self._new_pix: QPixmap | None = None
        self._surface_veil: bool = False
        self._progress: float = 0.0
        self._direction: int = 1
        self.hide()

    def _stop_anim(self) -> None:
        store = getattr(self, "_og_var_anims", None)
        if isinstance(store, dict):
            anim = store.pop("veil", None)
            if anim is not None:
                try:
                    setattr(anim, "_og_cancelled", True)
                except Exception:
                    pass
                if _qt_valid(anim):
                    try:
                        anim.stop()
                        anim.deleteLater()
                    except Exception:
                        pass

    def cancel(self) -> None:
        if not _qt_valid(self):
            return
        self._stop_anim()
        self._old_pix = None
        self._new_pix = None
        self._surface_veil = False
        self._progress = 0.0
        if self.isVisible():
            self.hide()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._stop_anim()
        self._old_pix = None
        self._new_pix = None
        self._surface_veil = False
        self._progress = 0.0
        super().hideEvent(event)

    def start_surface_veil(self, *, direction: int = 1, duration: int = MOTION_SURFACE_VEIL) -> None:
        self.start_transition(None, None, direction=direction, duration=duration)

    def start_transition(
        self,
        old_pix: QPixmap | None,
        new_pix: QPixmap | None = None,
        *,
        direction: int = 1,
        duration: int | None = None,
    ) -> None:
        if not _qt_valid(self):
            return
        parent = self.parentWidget()
        if not _qt_valid(parent):
            return
        if _is_reduced_motion():
            self.cancel()
            return
        has_old = old_pix is not None and not old_pix.isNull()
        has_new = new_pix is not None and not new_pix.isNull()
        self._old_pix = old_pix if has_old else None
        self._new_pix = new_pix if has_new else None
        self._surface_veil = not has_old and not has_new
        self._progress = 0.0
        self._direction = 1 if direction >= 0 else -1
        self.setGeometry(0, 0, parent.width(), parent.height())
        self.show()
        self.raise_()
        eff_duration = (
            int(duration)
            if duration is not None
            else (MOTION_SURFACE_VEIL if self._surface_veil else MOTION_STANDARD)
        )

        def _tick(val) -> None:
            if not _qt_valid(self):
                return
            self._progress = max(0.0, min(1.0, float(val)))
            self.update()

        def _end() -> None:
            if not _qt_valid(self):
                return
            self._old_pix = None
            self._new_pix = None
            self._surface_veil = False
            self._progress = 0.0
            self.hide()

        animate_variant(
            self,
            "veil",
            0.0,
            1.0,
            _tick,
            duration=eff_duration,
            curve=QEasingCurve.OutCubic if self._surface_veil else QEasingCurve.OutQuart,
            on_finished=_end,
        )

    def paintEvent(self, event) -> None:  # noqa: N802
        t = self._progress
        if self._surface_veil:
            alpha = max(0.0, 0.52 * (1.0 - t))
            if alpha <= 0.01:
                return
            p = QPainter(self)
            col = QColor(studio_theme.token("bg"))
            col.setAlphaF(alpha)
            p.fillRect(self.rect(), col)
            p.end()
            return
        if (self._old_pix is None or self._old_pix.isNull()) and (self._new_pix is None or self._new_pix.isNull()):
            return
        p = QPainter(self)
        if self._new_pix is not None and not self._new_pix.isNull():
            # Background fill hides the static underlying widget while incoming slides into place
            p.fillRect(self.rect(), QColor(studio_theme.token("bg")))
            in_dx = int(round((12.0 * self._direction) * (1.0 - t)))
            p.setOpacity(min(1.0, t * 1.15))
            p.drawPixmap(QPoint(in_dx, 0), self._new_pix)
        if self._old_pix is not None and not self._old_pix.isNull() and (1.0 - t) > 0.01:
            out_dx = int(round((-10.0 * self._direction) * t))
            p.setOpacity(max(0.0, 1.0 - t * 1.15))
            p.drawPixmap(QPoint(out_dx, 0), self._old_pix)
        p.end()


class FadeSlideStack(QStackedWidget):
    """Drop-in QStackedWidget with outgoing-only snapshot fade or lightweight ~110ms zero-grab surface veil."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._veil = _CrossfadeVeil(self)
        self._slow_grab_ms: weakref.WeakKeyDictionary[QWidget, float] = weakref.WeakKeyDictionary()
        self._last_had_new_pix: bool = False
        self._last_used_surface_veil: bool = False

    def _has_native_web_surface(self, widget: QWidget | None) -> bool:
        if widget is None:
            return False
        name = widget.__class__.__name__.lower()
        if "sniff" in name or "webengine" in name:
            return True
        fn = getattr(widget, "has_native_surface", None)
        if callable(fn):
            try:
                if fn():
                    return True
            except Exception:
                pass
        web_cls = _loaded_qt_class("PySide6.QtWebEngineWidgets", "QWebEngineView")
        if web_cls is not None and (isinstance(widget, web_cls) or bool(widget.findChildren(web_cls))):
            return True
        return False

    def _has_native_video_surface(self, widget: QWidget | None, *, visible_only: bool = False) -> bool:
        if widget is None:
            return False
        name = widget.__class__.__name__.lower()
        if ("videowidget" in name or "videosurface" in name) and (not visible_only or widget.isVisible()):
            return True
        for mod_name, attr_name in (
            ("PySide6.QtMultimediaWidgets", "QVideoWidget"),
            ("PySide6.QtOpenGLWidgets", "QOpenGLWidget"),
        ):
            cls = _loaded_qt_class(mod_name, attr_name)
            if cls is None:
                continue
            if isinstance(widget, cls) and (not visible_only or widget.isVisible()):
                return True
            children = widget.findChildren(cls)
            if children and (not visible_only or any(c.isVisible() for c in children)):
                return True
        return False

    def _has_heavy_item_view(self, widget: QWidget | None) -> bool:
        if widget is None:
            return False
        views = [widget] if isinstance(widget, QAbstractItemView) else []
        views.extend(widget.findChildren(QAbstractItemView))
        for view in views:
            try:
                model = view.model()
                if model is not None and model.rowCount() > _MAX_SNAPSHOT_ITEM_ROWS:
                    return True
            except Exception:
                continue
        return False

    def _should_skip_outgoing_grab(self, widget: QWidget | None) -> bool:
        if widget is None or _GRAB_BUDGET_MS <= 0.0:
            return True
        if self.height() > _MAX_SNAPSHOT_HEIGHT_PX or widget.height() > _MAX_SNAPSHOT_HEIGHT_PX:
            return True
        if len(widget.findChildren(QWidget)) > _MAX_SNAPSHOT_CHILD_WIDGETS:
            return True
        if self._has_native_web_surface(widget) or self._has_native_video_surface(widget):
            return True
        if self._has_heavy_item_view(widget):
            return True
        prev_ms = self._slow_grab_ms.get(widget)
        if prev_ms is not None and prev_ms > _GRAB_BUDGET_MS:
            return True
        return False

    def setCurrentIndex(self, index: int) -> None:  # noqa: N802
        old_idx = self.currentIndex()
        if index == old_idx or index < 0 or index >= self.count():
            super().setCurrentIndex(index)
            return
        self._veil.cancel()
        old_w = self.currentWidget()
        new_w = self.widget(index)
        can_anim = (
            motion_enabled(self)
            and old_w is not None
            and old_w.isVisible()
            and self.width() > 60
            and self.height() > 60
            and not self._has_native_web_surface(new_w)
            and not self._has_native_video_surface(new_w, visible_only=True)
        )
        old_snap: QPixmap | None = None
        if can_anim and not self._should_skip_outgoing_grab(old_w):
            t0 = time.perf_counter()
            try:
                cand = old_w.grab()
            except Exception:
                cand = None
            old_grab_ms = (time.perf_counter() - t0) * 1000.0
            if old_grab_ms > _GRAB_BUDGET_MS:
                try:
                    self._slow_grab_ms[old_w] = old_grab_ms
                except TypeError:
                    pass
            elif cand is not None and not cand.isNull():
                self._slow_grab_ms.pop(old_w, None)
                old_snap = cand
        super().setCurrentIndex(index)
        # Never call incoming/new_w.grab() to avoid double full-tree software rasterization.
        self._last_had_new_pix = False
        if not can_anim:
            self._last_used_surface_veil = False
            return
        direction = 1 if index > old_idx else -1
        if old_snap is not None and not old_snap.isNull():
            self._last_used_surface_veil = False
            self._veil.start_transition(old_snap, None, direction=direction)
        else:
            self._last_used_surface_veil = True
            self._veil.start_surface_veil(direction=direction, duration=MOTION_SURFACE_VEIL)

    def setCurrentWidget(self, widget: QWidget) -> None:  # noqa: N802
        idx = self.indexOf(widget)
        if idx >= 0:
            self.setCurrentIndex(idx)
        else:
            super().setCurrentWidget(widget)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if _qt_valid(self._veil) and self._veil.isVisible():
            self._veil.setGeometry(0, 0, self.width(), self.height())


class ShimmerSkeleton(QWidget):
    """Modern Linear-style animated loading skeleton that runs ONLY while visible (0% idle CPU)."""

    def __init__(self, parent: QWidget | None = None, *, rows: int = 4, card_height: int = 58):
        super().__init__(parent)
        self._rows = max(1, int(rows))
        self._card_h = max(36, int(card_height))
        self._phase: float = -0.35
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(1350)
        self._anim.setStartValue(-0.35)
        self._anim.setEndValue(1.35)
        self._anim.setLoopCount(-1)
        self_ref = weakref.ref(self)

        def _weak_tick(val: Any) -> None:
            skel = self_ref()
            if skel is not None and _qt_valid(skel):
                skel._on_tick(val)

        self._anim.valueChanged.connect(_weak_tick)
        self._clock_binding: _ClockBinding | None = None
        self._policy_unbind: Callable[[], None] | None = None
        self._win_guard: _WindowMotionGuard | None = _WindowMotionGuard(
            self, self._stop_motion, self._sync_motion_state
        )
        self._unbind_theme = _bind_widget_theme(self, lambda w: (w._sync_motion_state(), w.update()))
        self.setMinimumHeight(self._rows * (self._card_h + 10) + 16)

    def _bind_policy(self, clk: FrameClock | None) -> None:
        if self._policy_unbind is not None or clk is None:
            return
        self._policy_unbind = _bind_clock_policy(self, clk, lambda w: (w._sync_motion_state(), w.update()))

    def is_animating(self) -> bool:
        clk_on = bool(self._clock_binding is not None and self._clock_binding.active)
        anim_on = bool(_qt_valid(self._anim) and self._anim.state() == QVariantAnimation.Running)
        return clk_on or anim_on

    def _stop_motion(self) -> None:
        if self._clock_binding is not None:
            self._clock_binding.set_active(False)
        if _qt_valid(self._anim) and self._anim.state() == QVariantAnimation.Running:
            self._anim.stop()

    def _sync_motion_state(self) -> None:
        clk = window_frame_clock(self)
        if clk is not None:
            self._bind_policy(clk)
        if (
            not _qt_valid(self)
            or not self.isVisible()
            or _widget_window_minimized(self)
            or _widget_window_inactive(self)
            or not motion_enabled(self)
        ):
            self._stop_motion()
            return
        if clk is not None:
            if _qt_valid(self._anim) and self._anim.state() == QVariantAnimation.Running:
                self._anim.stop()
            if self._clock_binding is None:
                self._clock_binding = bind_frame_clock(self, self._on_frame_tick)
            self._clock_binding.set_active(True)
        else:
            if self._clock_binding is not None:
                self._clock_binding.set_active(False)
            if _qt_valid(self._anim) and self._anim.state() != QVariantAnimation.Running:
                self._anim.start()

    def shutdown(self) -> None:
        self._stop_motion()
        guard = getattr(self, "_win_guard", None)
        self._win_guard = None
        if guard is not None:
            try:
                guard.close()
            except Exception:
                pass
        binding = getattr(self, "_clock_binding", None)
        self._clock_binding = None
        if binding is not None:
            try:
                binding.close()
            except Exception:
                pass
        pub = getattr(self, "_policy_unbind", None)
        self._policy_unbind = None
        if callable(pub):
            pub()
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            self._unbind_theme = None
            unbind()
        if _qt_valid(self) and self.isVisible():
            self.hide()

    def _on_tick(self, val) -> None:
        if (
            not _qt_valid(self)
            or not self.isVisible()
            or _widget_window_minimized(self)
            or _widget_window_inactive(self)
            or not motion_enabled(self)
        ):
            self._stop_motion()
            return
        self._phase = float(val)
        self.update()

    def _on_frame_tick(self, now: float) -> None:
        if (
            not _qt_valid(self)
            or not self.isVisible()
            or _widget_window_minimized(self)
            or _widget_window_inactive(self)
            or not motion_enabled(self)
        ):
            self._stop_motion()
            return
        self._phase = -0.35 + ((now / 1.35) % 1.0) * 1.70
        self.update()

    def event(self, ev) -> bool:  # noqa: N802
        if ev is not None:
            etype = ev.type()
            if etype == QEvent.DeferredDelete:
                self.shutdown()
            elif etype == QEvent.HideToParent:
                self._stop_motion()
            elif etype == QEvent.ParentChange:
                if self._win_guard is not None:
                    self._win_guard.rebind()
                self._sync_motion_state()
            elif etype == QEvent.WindowStateChange:
                if _widget_window_minimized(self):
                    self._stop_motion()
                else:
                    self._sync_motion_state()
        return super().event(ev)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._win_guard is not None:
            self._win_guard.rebind()
        self._sync_motion_state()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._stop_motion()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._stop_motion()
        super().closeEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        if not _qt_valid(self):
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        base_col = studio_theme.color("card")
        bar_col = studio_theme.color("card2")
        edge_col = studio_theme.color("border")
        hi_col = QColor(studio_theme.color("text" if studio_theme.is_dark else "surface"))
        hi_col.setAlpha(24 if studio_theme.is_dark else 110)

        w = float(self.width())
        y = 8.0
        for i in range(self._rows):
            card = QRectF(8.0, y, max(120.0, w - 16.0), float(self._card_h))
            p.setBrush(base_col)
            p.setPen(edge_col)
            p.drawRoundedRect(card, 10.0, 10.0)

            av = QRectF(card.left() + 14.0, card.center().y() - 15.0, 30.0, 30.0)
            t1_w = max(80.0, (card.width() - 140.0) * (0.58 - (i % 3) * 0.11))
            t2_w = max(60.0, (card.width() - 140.0) * (0.36 + (i % 2) * 0.14))
            t1 = QRectF(av.right() + 12.0, card.top() + 12.0, t1_w, 12.0)
            t2 = QRectF(av.right() + 12.0, card.top() + 32.0, t2_w, 9.0)
            pill = QRectF(card.right() - 78.0, card.center().y() - 11.0, 62.0, 22.0)

            p.setPen(Qt.NoPen)
            p.setBrush(bar_col)
            p.drawRoundedRect(av, 8.0, 8.0)
            p.drawRoundedRect(t1, 5.0, 5.0)
            p.drawRoundedRect(t2, 4.5, 4.5)
            p.drawRoundedRect(pill, 9.0, 9.0)

            if motion_enabled(self):
                cx = card.left() + self._phase * card.width()
                span = max(80.0, card.width() * 0.28)
                grad = QLinearGradient(cx - span, 0.0, cx + span, 0.0)
                trans = QColor(hi_col)
                trans.setAlpha(0)
                grad.setColorAt(0.0, trans)
                grad.setColorAt(0.5, hi_col)
                grad.setColorAt(1.0, trans)
                p.setBrush(grad)
                p.drawRoundedRect(av, 8.0, 8.0)
                p.drawRoundedRect(t1, 5.0, 5.0)
                p.drawRoundedRect(t2, 4.5, 4.5)
                p.drawRoundedRect(pill, 9.0, 9.0)

            y += self._card_h + 10.0
        p.end()


class LoadingPulseBar(QWidget):
    """Sleek 3px indeterminate loading bar driven by window_frame_clock (0% idle CPU when hidden)."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        height: int = 3,
        period_sec: float = 1.25,
    ):
        super().__init__(parent)
        self.setObjectName("loadingPulseBar")
        self.setFixedHeight(max(2, int(height)))
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.NoFocus)
        self._period_sec = max(0.4, float(period_sec))
        self._phase: float = 0.0
        self._clock_binding: _ClockBinding | None = None
        self._policy_unbind: Callable[[], None] | None = None
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(int(round(self._period_sec * 1000)))
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setLoopCount(-1)
        self_ref = weakref.ref(self)

        def _weak_bar_tick(val: Any) -> None:
            bar = self_ref()
            if bar is not None and _qt_valid(bar):
                bar._on_anim_tick(val)

        self._anim.valueChanged.connect(_weak_bar_tick)
        self._win_guard: _WindowMotionGuard | None = _WindowMotionGuard(
            self, self._stop_motion, self._sync_motion_state
        )
        self._unbind_theme = _bind_widget_theme(self, lambda w: (w._sync_motion_state(), w.update()))

    def _bind_policy(self, clk: FrameClock | None) -> None:
        if self._policy_unbind is not None or clk is None:
            return
        self._policy_unbind = _bind_clock_policy(self, clk, lambda w: (w._sync_motion_state(), w.update()))

    @property
    def is_animating(self) -> bool:
        clk_on = bool(self._clock_binding is not None and self._clock_binding.active)
        anim_on = bool(_qt_valid(self._anim) and self._anim.state() == QVariantAnimation.Running)
        return clk_on or anim_on

    def set_loading(self, active: bool) -> None:
        if active:
            self.show()
        else:
            self.hide()

    def _stop_motion(self) -> None:
        if self._clock_binding is not None:
            self._clock_binding.set_active(False)
        if _qt_valid(self._anim) and self._anim.state() == QVariantAnimation.Running:
            self._anim.stop()

    def _sync_motion_state(self) -> None:
        clk = window_frame_clock(self)
        if clk is not None:
            self._bind_policy(clk)
        if (
            not _qt_valid(self)
            or not self.isVisible()
            or _widget_window_minimized(self)
            or _widget_window_inactive(self)
            or not motion_enabled(self)
        ):
            self._stop_motion()
            return
        if clk is not None:
            if _qt_valid(self._anim) and self._anim.state() == QVariantAnimation.Running:
                self._anim.stop()
            if self._clock_binding is None:
                self._clock_binding = bind_frame_clock(self, self._on_frame_tick)
            self._clock_binding.set_active(True)
        else:
            if self._clock_binding is not None:
                self._clock_binding.set_active(False)
            if _qt_valid(self._anim) and self._anim.state() != QVariantAnimation.Running:
                self._anim.start()

    def _on_anim_tick(self, val: Any) -> None:
        if (
            not _qt_valid(self)
            or not self.isVisible()
            or _widget_window_minimized(self)
            or _widget_window_inactive(self)
            or not motion_enabled(self)
        ):
            self._stop_motion()
            return
        self._phase = float(val)
        self.update()

    def _on_frame_tick(self, now: float) -> None:
        if (
            not _qt_valid(self)
            or not self.isVisible()
            or _widget_window_minimized(self)
            or _widget_window_inactive(self)
            or not motion_enabled(self)
        ):
            self._stop_motion()
            return
        self._phase = (now / self._period_sec) % 1.0
        self.update()

    def event(self, ev) -> bool:  # noqa: N802
        if ev is not None:
            etype = ev.type()
            if etype == QEvent.DeferredDelete:
                self.shutdown()
            elif etype == QEvent.HideToParent:
                self._stop_motion()
            elif etype == QEvent.ParentChange:
                if self._win_guard is not None:
                    self._win_guard.rebind()
                self._sync_motion_state()
            elif etype == QEvent.WindowStateChange:
                if _widget_window_minimized(self):
                    self._stop_motion()
                else:
                    self._sync_motion_state()
        return super().event(ev)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._win_guard is not None:
            self._win_guard.rebind()
        self._sync_motion_state()
        self.update()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._stop_motion()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._stop_motion()
        super().closeEvent(event)

    def shutdown(self) -> None:
        self._stop_motion()
        guard = getattr(self, "_win_guard", None)
        self._win_guard = None
        if guard is not None:
            try:
                guard.close()
            except Exception:
                pass
        if self._clock_binding is not None:
            self._clock_binding.close()
            self._clock_binding = None
        pub = getattr(self, "_policy_unbind", None)
        if callable(pub):
            self._policy_unbind = None
            pub()
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            self._unbind_theme = None
            unbind()

    def paintEvent(self, event) -> None:  # noqa: N802
        if not _qt_valid(self):
            return
        w = float(self.width())
        h = float(self.height())
        if w <= 1.0 or h <= 0.5:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)

        accent = studio_theme.color("accent")
        if not accent.isValid():
            accent = QColor(244, 244, 246) if studio_theme.is_dark else QColor(24, 24, 27)
        radius = min(h * 0.5, 2.0)
        bar_rect = QRectF(0.0, 0.0, w, h)

        clip = QPainterPath()
        clip.addRoundedRect(bar_rect, radius, radius)
        p.setClipPath(clip)

        track_col = QColor(accent)
        track_col.setAlpha(28 if studio_theme.is_dark else 24)
        p.fillRect(bar_rect, track_col)

        if not motion_enabled(self):
            static_col = QColor(accent)
            static_col.setAlpha(118 if studio_theme.is_dark else 108)
            p.fillRect(bar_rect, static_col)
            p.end()
            return

        span = max(48.0, w * 0.34)
        cx = -span * 0.5 + self._phase * (w + span)
        grad = QLinearGradient(cx - span * 0.5, 0.0, cx + span * 0.5, 0.0)
        c_edge = QColor(accent)
        c_edge.setAlpha(0)
        c_mid = QColor(accent)
        c_mid.setAlpha(215 if studio_theme.is_dark else 200)
        c_core = QColor(accent).lighter(118) if studio_theme.is_dark else QColor(accent)
        c_core.setAlpha(255)
        grad.setColorAt(0.0, c_edge)
        grad.setColorAt(0.28, c_mid)
        grad.setColorAt(0.50, c_core)
        grad.setColorAt(0.72, c_mid)
        grad.setColorAt(1.0, c_edge)
        p.fillRect(bar_rect, grad)
        p.end()


class CollapsibleSection(QWidget):
    """Smooth height-animated progressive disclosure wrapper (for platform chips, advanced filters, recog bar)."""

    def __init__(self, content: QWidget, parent: QWidget | None = None, *, expanded: bool = False):
        super().__init__(parent)
        self._content = content
        self._expanded = bool(expanded)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(content)
        if not self._expanded:
            self.setMaximumHeight(0)
            self.hide()

    @property
    def is_expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, expanded: bool, *, animate: bool = True) -> None:
        if not _qt_valid(self) or not _qt_valid(self._content):
            return
        target_exp = bool(expanded)
        if target_exp == self._expanded and (target_exp == (not self.isHidden())):
            return
        self._expanded = target_exp
        self._content.adjustSize()
        parent_w = self.parentWidget()
        w = max(240, self.width() or (parent_w.width() if _qt_valid(parent_w) else 760))
        h = self._content.heightForWidth(w)
        if h <= 0:
            h = max(40, self._content.sizeHint().height())

        if not animate or not motion_enabled(self):
            if target_exp:
                self._content.show()
                self.setMaximumHeight(16777215)
                self.show()
            else:
                self.setMaximumHeight(0)
                self._content.hide()
                self.hide()
            return

        if target_exp:
            self._content.show()
            self.setMaximumHeight(0)
            self.show()

            def _expand_done() -> None:
                if _qt_valid(self) and self._expanded:
                    self.setMaximumHeight(16777215)

            animate_property(
                self,
                b"maximumHeight",
                0,
                h + 8,
                duration=MOTION_EMPHASIS,
                curve=QEasingCurve.OutExpo,
                on_finished=_expand_done,
            )
        else:
            cur_h = max(1, self.height())

            def _collapse_done() -> None:
                if _qt_valid(self) and not self._expanded:
                    if _qt_valid(self._content):
                        self._content.hide()
                    self.hide()

            animate_property(
                self,
                b"maximumHeight",
                cur_h,
                0,
                duration=MOTION_STANDARD,
                curve=QEasingCurve.OutCubic,
                on_finished=_collapse_done,
            )


class DialogRevealFilter(QObject):
    """Non-blocking modal/window reveal motion + automatic DWM titlebar sync on Show/Theme change."""

    def __init__(self, target: QWidget, *, reveal_ms: int = 165):
        self._target = target
        self._reveal_ms = int(reveal_ms)
        self._revealed = False
        super().__init__(target)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        target = getattr(self, "_target", None)
        if not _qt_valid(target) or watched is not target:
            return False
        etype = event.type()
        if etype == QEvent.Show and not event.spontaneous():
            apply_windows_titlebar(target)
            if not getattr(self, "_revealed", False) and motion_enabled(None):
                self._revealed = True
                eff = scaled_duration(getattr(self, "_reveal_ms", 165))
                if eff > 0:
                    target.setWindowOpacity(0.80)

                    def _reveal_done() -> None:
                        if _qt_valid(target):
                            target.setWindowOpacity(1.0)

                    animate_property(
                        target,
                        b"windowOpacity",
                        0.80,
                        1.0,
                        duration=self._reveal_ms,
                        curve=QEasingCurve.OutCubic,
                        on_finished=_reveal_done,
                    )
        elif etype in (QEvent.PaletteChange, QEvent.ThemeChange):
            apply_windows_titlebar(target)
        elif etype in (QEvent.Hide, QEvent.Close):
            self._revealed = False
            store = getattr(target, "_og_prop_anims", None)
            if isinstance(store, dict):
                anim = store.pop(b"windowOpacity", None)
                if anim is not None:
                    try:
                        setattr(anim, "_og_cancelled", True)
                    except Exception:
                        pass
                    if _qt_valid(anim):
                        try:
                            anim.stop()
                            anim.deleteLater()
                        except Exception:
                            pass
            if _qt_valid(target) and target.windowOpacity() < 0.99:
                target.setWindowOpacity(1.0)
        return False


def attach_dialog_motion(dialog: QWidget, *, reveal_ms: int = 165) -> DialogRevealFilter:
    """Attach smooth reveal motion and Windows DWM chrome sync to a top-level dialog without altering .exec()."""
    existing = getattr(dialog, "_og_dialog_motion", None)
    if isinstance(existing, DialogRevealFilter):
        return existing
    flt = DialogRevealFilter(dialog, reveal_ms=reveal_ms)
    dialog.installEventFilter(flt)
    setattr(dialog, "_og_dialog_motion", flt)
    apply_windows_titlebar(dialog)
    return flt


def paint_console_hover(
    painter: QPainter,
    rect: QRectF,
    hover_t: float,
    cursor_pos: QPointF | None = None,
    *,
    pressed: bool = False,
    focused: bool = False,
    radius: float = 12.0,
) -> None:
    """Paint restrained Pearl-Platinum specular rim, warm-pearl radial sheen, press feedback & focus ring."""
    p = max(0.0, min(1.0, float(hover_t or 0.0)))
    if p <= 0.005 and not pressed and not focused:
        return
    r = QRectF(rect)
    if r.width() < 8.0 or r.height() < 8.0:
        return

    is_dark = studio_theme.is_dark
    rim_col = QColor(228, 228, 231) if is_dark else QColor(82, 82, 91)
    try:
        tok_col = studio_theme.color("console_rim")
        if tok_col.isValid():
            rim_col = tok_col
    except Exception:
        pass
    rad = max(2.0, min(float(radius), r.width() * 0.5, r.height() * 0.5))

    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)

    if pressed:
        cx, cy = r.center().x(), r.center().y()
        painter.translate(cx, cy)
        painter.scale(0.98, 0.98)
        painter.translate(-cx, -cy)

    inner = r.adjusted(0.75, 0.75, -0.75, -0.75)
    clip = QPainterPath()
    clip.addRoundedRect(inner, rad, rad)

    if p > 0.005:
        # 1. Soft 4.5% warm-pearl cursor-tracking radial sheen inside rect
        painter.save()
        painter.setClipPath(clip)
        center = QPointF(cursor_pos) if cursor_pos is not None else inner.center()
        sheen_radius = max(72.0, max(inner.width(), inner.height()) * 0.68)
        rg = QRadialGradient(center, sheen_radius)
        peak_alpha = int(round(255 * 0.045 * p))
        c0 = QColor(248, 248, 252, peak_alpha) if is_dark else QColor(24, 24, 27, peak_alpha)
        c1 = QColor(c0.red(), c0.green(), c0.blue(), 0)
        rg.setColorAt(0.0, c0)
        rg.setColorAt(1.0, c1)
        painter.setPen(Qt.NoPen)
        painter.setBrush(rg)
        painter.drawRect(inner)
        if pressed:
            press_veil = QColor(0, 0, 0, 18) if is_dark else QColor(9, 9, 11, 12)
            painter.setBrush(press_veil)
            painter.drawRect(inner)
        painter.restore()

        # 2. Outer subtle pearl halo
        halo_col = QColor(248, 248, 252, int(round(255 * 0.08 * p))) if is_dark else QColor(24, 24, 27, int(round(255 * 0.06 * p)))
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(halo_col, 2.5))
        painter.drawRoundedRect(r.adjusted(0.25, 0.25, -0.25, -0.25), rad, rad)

        # 3. 1.0px top-to-bottom linear gradient metallic pearl rim
        rim_g = QLinearGradient(inner.left(), inner.top(), inner.left(), inner.bottom())
        if is_dark:
            rim_g.setColorAt(0.0, QColor(255, 255, 255, int(round(255 * 0.34 * p))))
            rim_g.setColorAt(0.5, QColor(228, 228, 231, int(round(255 * 0.16 * p))))
            rim_g.setColorAt(1.0, QColor(161, 161, 170, int(round(255 * 0.06 * p))))
        else:
            rim_g.setColorAt(0.0, QColor(24, 24, 27, int(round(255 * 0.28 * p))))
            rim_g.setColorAt(0.5, QColor(63, 63, 70, int(round(255 * 0.16 * p))))
            rim_g.setColorAt(1.0, QColor(113, 113, 122, int(round(255 * 0.08 * p))))
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(rim_g, 1.0))
        painter.drawRoundedRect(inner, rad, rad)

    # 4. 2px crisp pearl/charcoal focus ring for keyboard / remote navigation
    if focused:
        focus_col = QColor(rim_col)
        focus_col.setAlpha(225 if is_dark else 210)
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(focus_col, 2.0))
        painter.drawRoundedRect(r.adjusted(1.0, 1.0, -1.0, -1.0), rad, rad)

    painter.restore()


class ConsoleHoverController(QObject):
    """Console-grade tactile hover/press/focus spring controller bound to WindowFrameClock (0% idle CPU)."""

    BASE_STIFFNESS: float = 960.0
    BASE_DAMPING: float = 58.0

    def __init__(
        self,
        widget: QWidget,
        *,
        radius: float = 12.0,
        on_update: Callable[[float], None] | None = None,
    ):
        super().__init__(widget)
        self._widget = widget
        self._radius = float(radius)
        self._on_update = on_update
        self._hovered: bool = False
        self._pressed: bool = False
        self._focused: bool = False
        self._cursor_pos: QPointF | None = None
        self._last_ts: float | None = None
        self._closed: bool = False
        self._spring = PhysicsSpring(
            0.0,
            0.0,
            stiffness=self.BASE_STIFFNESS,
            damping=self.BASE_DAMPING,
            epsilon=0.005,
            vel_epsilon=0.02,
            max_settle_sec=MOTION_SPRING_MAX_SETTLE_SEC,
        )
        self._binding = _ClockBinding(widget, self._on_frame_tick)
        widget.setAttribute(Qt.WA_Hover, True)
        widget.installEventFilter(self)
        try:
            ctrl_ref = weakref.ref(self)

            def _on_widget_destroyed(*_args) -> None:
                ctrl = ctrl_ref()
                if ctrl is not None:
                    ctrl.close()

            widget.destroyed.connect(_on_widget_destroyed)
        except Exception:
            pass

    @property
    def hover_t(self) -> float:
        return max(0.0, min(1.0, float(self._spring.position)))

    @property
    def hovered(self) -> bool:
        return self._hovered

    @property
    def pressed(self) -> bool:
        return self._pressed

    @property
    def focused(self) -> bool:
        return self._focused

    @property
    def cursor_pos(self) -> QPointF | None:
        return self._cursor_pos

    @property
    def spring(self) -> PhysicsSpring:
        return self._spring

    @property
    def active(self) -> bool:
        return bool(self._binding._active)

    def _spring_params(self) -> tuple[float, float]:
        feel = str(getattr(studio_theme, "motion_feel", "fluid") or "fluid").lower()
        if feel == "snappy":
            return self.BASE_STIFFNESS * 1.45, self.BASE_DAMPING * 1.24
        return self.BASE_STIFFNESS, self.BASE_DAMPING

    def _retarget(self, target: float) -> None:
        if self._closed or not _qt_valid(self._widget):
            self.close()
            return
        t = max(0.0, min(1.0, float(target)))
        if _is_reduced_motion() or not motion_enabled(self._widget):
            self._spring.position = t
            self._spring.target = t
            self._spring.velocity = 0.0
            self._spring.settled = True
            self._last_ts = None
            self._binding.set_active(False)
            self._notify()
            return
        k, c = self._spring_params()
        self._spring.retarget(t, stiffness=k, damping=c, max_settle_sec=_SpringDriver._settle_cap_sec())
        self._last_ts = None
        if self._spring.settled:
            self._binding.set_active(False)
            self._notify()
        else:
            self._binding.set_active(True)

    def _on_frame_tick(self, now: float) -> None:
        if self._closed or not _qt_valid(self._widget):
            self.close()
            return
        if (
            not self._widget.isVisible()
            or _widget_window_minimized(self._widget)
            or _widget_window_inactive(self._widget)
        ):
            self.deactivate()
            return
        if _is_reduced_motion() or not motion_enabled(self._widget):
            self._spring.position = self._spring.target
            self._spring.velocity = 0.0
            self._spring.settled = True
            self._last_ts = None
            self._binding.set_active(False)
            self._notify()
            return
        dt = (1.0 / 60.0) if self._last_ts is None else max(1.0 / 240.0, min(0.05, now - self._last_ts))
        self._last_ts = now
        self._spring.step(dt)
        if self._spring.settled:
            self._binding.set_active(False)
        self._notify()

    def deactivate(self) -> None:
        """Immediately settle hover state and deactivate FrameClock subscription (0% idle CPU)."""
        self._hovered = False
        self._pressed = False
        self._spring.position = 0.0
        self._spring.target = 0.0
        self._spring.velocity = 0.0
        self._spring.settled = True
        self._last_ts = None
        self._binding.set_active(False)
        if callable(self._on_update) and _qt_valid(self._widget):
            try:
                self._on_update(0.0)
            except Exception:
                pass

    def _notify(self) -> None:
        if not _qt_valid(self._widget):
            self.close()
            return
        if callable(self._on_update):
            try:
                self._on_update(self.hover_t)
            except Exception:
                pass
        if _qt_valid(self._widget):
            try:
                self._widget.update()
            except Exception:
                pass

    def set_hover_state(
        self,
        hover_t: float,
        cursor_pos: QPointF | None = None,
        *,
        pressed: bool | None = None,
        focused: bool | None = None,
    ) -> None:
        """Deterministically set hover/press/focus state (useful for previews and offscreen tests)."""
        t = max(0.0, min(1.0, float(hover_t)))
        self._hovered = t > 0.01
        if cursor_pos is not None:
            self._cursor_pos = QPointF(cursor_pos)
        if pressed is not None:
            self._pressed = bool(pressed)
        if focused is not None:
            self._focused = bool(focused)
        self._spring.position = t
        self._spring.target = t
        self._spring.velocity = 0.0
        self._spring.settled = True
        self._binding.set_active(False)
        self._notify()

    def paint(self, painter: QPainter, rect: QRectF | None = None, *, radius: float | None = None) -> None:
        if not _qt_valid(self._widget):
            return
        target_rect = rect if rect is not None else QRectF(self._widget.rect())
        paint_console_hover(
            painter,
            target_rect,
            self.hover_t,
            self._cursor_pos,
            pressed=self._pressed,
            focused=self._focused,
            radius=self._radius if radius is None else float(radius),
        )

    def _extract_pos(self, event) -> QPointF | None:
        if hasattr(event, "position"):
            return QPointF(event.position())
        if hasattr(event, "pos"):
            return QPointF(event.pos())
        return None

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if self._closed or not _qt_valid(self._widget) or watched is not self._widget:
            return False
        etype = event.type()
        if etype in (QEvent.HoverEnter, QEvent.Enter):
            pos = self._extract_pos(event)
            if pos is not None:
                self._cursor_pos = pos
            self._hovered = True
            self._retarget(1.0)
        elif etype in (QEvent.HoverMove, QEvent.MouseMove):
            pos = self._extract_pos(event)
            if pos is not None:
                self._cursor_pos = pos
                if self._hovered or self.hover_t > 0.005:
                    self._widget.update()
        elif etype in (QEvent.HoverLeave, QEvent.Leave):
            self._hovered = False
            self._pressed = False
            self._retarget(0.0)
        elif etype == QEvent.MouseButtonPress:
            if getattr(event, "button", lambda: Qt.NoButton)() == Qt.LeftButton:
                pos = self._extract_pos(event)
                if pos is not None:
                    self._cursor_pos = pos
                self._pressed = True
                self._widget.update()
        elif etype == QEvent.MouseButtonRelease:
            if self._pressed:
                self._pressed = False
                self._widget.update()
        elif etype == QEvent.FocusIn:
            reason = getattr(event, "reason", lambda: Qt.OtherFocusReason)()
            if reason in (Qt.TabFocusReason, Qt.BacktabFocusReason, Qt.ShortcutFocusReason, Qt.OtherFocusReason):
                self._focused = True
                self._widget.update()
        elif etype == QEvent.FocusOut:
            if self._focused:
                self._focused = False
                self._widget.update()
        elif etype in (QEvent.Hide, QEvent.HideToParent, QEvent.Close):
            self.deactivate()
        elif etype == QEvent.WindowStateChange and _widget_window_minimized(self._widget):
            self.deactivate()
        return False

    def close(self, *_args) -> None:
        if self._closed:
            return
        self._closed = True
        if _qt_valid(self._widget) and _qt_valid(self):
            try:
                self._widget.removeEventFilter(self)
            except Exception:
                pass
        self._binding.set_active(False)
        self._binding.close()


def attach_console_hover(
    widget: QWidget,
    *,
    radius: float = 12.0,
    on_update: Callable[[float], None] | None = None,
) -> ConsoleHoverController:
    """Attach a single managed ConsoleHoverController to ``widget``."""
    existing = getattr(widget, "_console_hover", None)
    if isinstance(existing, ConsoleHoverController) and not existing._closed:
        return existing
    ctrl = ConsoleHoverController(widget, radius=radius, on_update=on_update)
    setattr(widget, "_console_hover", ctrl)
    return ctrl
