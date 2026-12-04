"""One owned presentation clock, independent of download/model event frequency.

Self-managed QWindows can use native update requests. Qt Widgets handles them by
repainting the entire widget, so widget owners use positive timer deadlines and
their subscribers' ordinary dirty-region updates. Scheduling diagnostics never
claim presented FPS. Late work skips stale frames instead of replaying a burst.
"""
from __future__ import annotations

from collections.abc import Callable
import logging
import math
import time

import shiboken6
from PySide6.QtCore import QEvent, QObject, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QGuiApplication, QPlatformSurfaceEvent, QWindow
from PySide6.QtWidgets import QApplication, QWidget

from .motion_policy import MotionPolicy

DEFAULT_FPS = 60.0
MAX_TARGET_FPS = 480.0
MIN_TIMER_INTERVAL_MS = 2
_LOG = logging.getLogger("cozone.gui.motion")


def effective_fps(reported_refresh_hz, fps_limit=0) -> float:
    """A bounded scheduling hint, not a display or presentation guarantee."""
    try:
        hz = float(reported_refresh_hz)
    except (TypeError, ValueError, OverflowError):
        hz = DEFAULT_FPS
    if not math.isfinite(hz) or hz <= 0:
        hz = DEFAULT_FPS
    hz = min(MAX_TARGET_FPS, max(1.0, hz))
    try:
        limit = float(fps_limit) if not isinstance(fps_limit, bool) else 0.0
    except (TypeError, ValueError, OverflowError):
        limit = 0.0
    if math.isfinite(limit) and limit > 0:
        hz = min(hz, max(1.0, limit))
    return hz


def _valid(obj) -> bool:
    return obj is not None and shiboken6.isValid(obj)


class FrameClock(QObject):
    """Subscribe visible presentation work, then deactivate it when idle.

    Callbacks receive monotonic seconds and must update only their dirty region.
    The default excludes offscreen/minimal platforms. ``allow_offscreen`` enables
    only isolated functional tests; those callbacks are not monitor FPS evidence.
    A failing subscriber is deactivated after one error, keeping other work alive.
    """

    frame = Signal(float)
    _native_request = Signal()

    def __init__(self, window, policy=None, parent=None, *, clock=None, allow_offscreen=False):
        super().__init__(parent if parent is not None else window)
        self._window = window
        # Python 3.12 on Windows can implement monotonic() using GetTickCount64
        # with15.625ms granularity. Presentation needs QPC's finer elapsed time;
        # this does not change any business timeout, cooldown or rate clock.
        self._clock = time.perf_counter if clock is None else clock
        if clock is None:
            info = time.get_clock_info("perf_counter")
            self._clock_info = dict(clock_name="perf_counter", clock_resolution_s=info.resolution,
                                    clock_implementation=info.implementation, clock_monotonic=info.monotonic,
                                    clock_adjustable=info.adjustable)
        else:
            # A supplied callable is a distinct timeline. Do not attach the
            # default QPC's resolution or monotonicity to an unmeasured source.
            self._clock_info = dict(clock_name="injected", clock_resolution_s=None,
                                    clock_implementation=None, clock_monotonic=None, clock_adjustable=None)
        self._allow_offscreen = bool(allow_offscreen)
        self._closed = False
        self._owns_policy = policy is None
        self.policy = policy if policy is not None else MotionPolicy(parent=self)
        self._subscriptions: dict[int, tuple[Callable[[float], None], bool]] = {}
        self._next_token = 1
        self._native_window = None
        self._top_window = None
        self._screen = None
        self._backend = "idle"
        self._backend_reason = "no_subscribers"
        self._reason = "no_subscribers"
        self._reported_hz = 0.0
        self._target_fps = DEFAULT_FPS
        self._running = False
        self._dispatching = False
        self._queued_native = False
        self._pending_native = False
        self._next_due: float | None = None
        self._last_frame: float | None = None
        self._frames = 0
        self._callback_errors = 0
        self._native_requests = 0
        self._native_updates = 0
        self._timer_timeouts = 0
        self._skipped_opportunities = 0
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._timer_tick)
        self._native_request.connect(self._request_native, Qt.QueuedConnection)
        self.policy.changed.connect(self._state_changed)
        if _valid(window):
            window.installEventFilter(self)
            window.destroyed.connect(self.close)
        self._synchronize()

    def now(self) -> float:
        return float(self._clock())

    def subscribe(self, callback, *, active=True) -> int:
        if not callable(callback):
            raise TypeError("A frame subscriber must be callable")
        if self._closed:
            raise RuntimeError("Frame clock is closed")
        token = self._next_token
        self._next_token += 1
        self._subscriptions[token] = (callback, bool(active))
        self._synchronize()
        return token

    def unsubscribe(self, token) -> None:
        self._subscriptions.pop(token, None)
        self._synchronize()

    def update_active(self, token, active) -> None:
        old = self._subscriptions.get(token)
        if old is not None:
            self._subscriptions[token] = (old[0], bool(active))
        self._synchronize()

    def _active_count(self) -> int:
        return sum(active for _callback, active in self._subscriptions.values())

    @Slot()
    def _state_changed(self, *_args) -> None:
        self._synchronize()

    def _bind_window(self) -> None:
        owner = self._window
        if not _valid(owner):
            return
        top = owner if isinstance(owner, QWindow) else owner.window()
        if top is not self._top_window:
            if _valid(self._top_window) and self._top_window is not owner:
                self._top_window.removeEventFilter(self)
            self._top_window = top
            if _valid(top) and top is not owner:
                top.installEventFilter(self)
        native = top if isinstance(top, QWindow) else top.windowHandle()
        if native is self._native_window:
            return
        self._detach_native()
        self._native_window = native
        if _valid(native):
            native.installEventFilter(self)
            native.screenChanged.connect(self._screen_changed)
            native.visibilityChanged.connect(self._state_changed)
            self._screen_changed(native.screen())

    def _detach_native(self) -> None:
        self._pending_native = self._queued_native = False
        native, self._native_window = self._native_window, None
        if _valid(native):
            # A QWindow owner is itself the permanent lifecycle source. Its
            # QObject can survive destroy()/create() of the native surface.
            if native is not self._window and native is not self._top_window:
                native.removeEventFilter(self)
            for signal, slot in ((native.screenChanged, self._screen_changed),
                                 (native.visibilityChanged, self._state_changed)):
                try:
                    signal.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
        self._bind_screen(None)

    def _bind_screen(self, screen) -> None:
        if screen is self._screen:
            return
        if _valid(self._screen):
            try:
                self._screen.refreshRateChanged.disconnect(self._refresh_changed)
            except (RuntimeError, TypeError):
                pass
        self._screen = screen
        if _valid(screen):
            screen.refreshRateChanged.connect(self._refresh_changed)

    def _screen_changed(self, screen) -> None:
        self._bind_screen(screen)
        self._next_due = None
        self._synchronize()

    def _refresh_changed(self, *_args) -> None:
        self._next_due = None
        self._synchronize()

    def _eligible(self) -> tuple[bool, str]:
        if self._closed:
            return False, "closed"
        if not self._active_count():
            return False, "no_active_subscribers"
        if not self.policy.enabled:
            return False, "reduced_motion"
        if not _valid(self._window) or not _valid(self._top_window):
            return False, "no_window"
        app = QGuiApplication.instance()
        platform = app.platformName() if app is not None else ""
        if not self._allow_offscreen and platform in ("offscreen", "minimal"):
            return False, "headless_platform"
        owner, top = self._window, self._top_window
        if not owner.isVisible() or not top.isVisible():
            return False, "hidden"
        if bool(top.windowState() & Qt.WindowMinimized):
            return False, "minimized"
        if _valid(self._native_window) and not self._native_window.isExposed():
            return False, "not_exposed"
        return True, "active"

    def _native_owner(self) -> tuple[bool, str]:
        """Use only public owner/handle APIs, without forcing a widget native."""
        if isinstance(self._window, QWidget):
            return False, "widget_timer_preserves_dirty_regions"
        if not isinstance(self._window, QWindow) or not _valid(self._window):
            return False, "no_self_managed_qwindow"
        if isinstance(QGuiApplication.instance(), QApplication):
            # A caller can pass QWidget.windowHandle(). It is still a widget
            # backing-store window, not a self-managed renderer. winId() is
            # safe to inspect here only once the existing surface is exposed.
            if not self._window.isExposed():
                return False, "not_exposed"
            try:
                handle = self._window.winId()
                if not handle:
                    return False, "native_owner_lookup_unavailable"
                if QWidget.find(handle) is not None:
                    return False, "widget_timer_preserves_dirty_regions"
            except (RuntimeError, TypeError, AttributeError):
                return False, "native_owner_lookup_unavailable"
        return True, "self_managed_qwindow"

    def _synchronize(self) -> None:
        if self._closed:
            return
        self._bind_window()
        screen = self._screen
        if not _valid(screen) and _valid(self._top_window):
            screen = self._top_window.screen()
            self._bind_screen(screen)
        try:
            self._reported_hz = float(screen.refreshRate()) if _valid(screen) else 0.0
        except (RuntimeError, TypeError, ValueError):
            self._reported_hz = 0.0
        fps = effective_fps(self._reported_hz, self.policy.animation_fps)
        if fps != self._target_fps:
            self._next_due = None
            self._target_fps = fps
        ready, self._reason = self._eligible()
        native_owner, owner_reason = self._native_owner()
        # QWidgetWindow's UpdateRequest calls repaint() without a region. The
        # timer path instead leaves QWidget.update(rect) coalescing intact.
        # A user cap and implausible refresh metadata also use bounded deadlines.
        use_native = (ready and native_owner and _valid(self._native_window)
                      and self.policy.animation_fps == 0 and math.isfinite(self._reported_hz)
                      and 0 < self._reported_hz <= MAX_TARGET_FPS)
        backend = "qwindow" if use_native else "timer" if ready else "idle"
        self._backend_reason = ("self_managed_qwindow" if use_native else self._reason if not ready
                                else owner_reason if not native_owner else "bounded_frame_rate_fallback")
        if backend != self._backend:
            self._timer.stop()
            self._next_due = None
            self._pending_native = self._queued_native = False
        self._backend = backend
        self._running = ready
        if not ready:
            self._timer.stop()
            self._next_due = None
            self._pending_native = self._queued_native = False
        elif not self._dispatching:
            self._schedule()

    def _schedule(self) -> None:
        if self._closed or not self._running or self._dispatching:
            return
        if self._backend == "qwindow":
            self._timer.stop()
            if not self._pending_native and not self._queued_native:
                self._queued_native = True
                self._native_request.emit()
        elif self._backend == "timer" and not self._timer.isActive():
            # Deadlines stay anchored to the elapsed timeline. Ceil only the
            # remaining delay, so fractional rates dither across millisecond
            # intervals instead of adding a fresh rounded period every frame.
            delay = 0.0 if self._next_due is None else max(0.0, self._next_due - self.now())
            self._timer.start(max(MIN_TIMER_INTERVAL_MS, min(1000, math.ceil(delay * 1000))))

    @Slot()
    def _request_native(self) -> None:
        if not self._queued_native:
            return
        self._queued_native = False
        if self._closed or not self._running or self._backend != "qwindow":
            return
        if _valid(self._native_window) and self._native_window.isExposed():
            self._pending_native = True
            self._native_requests += 1
            self._native_window.requestUpdate()
        else:
            self._synchronize()

    @Slot()
    def _timer_tick(self) -> None:
        self._timer_timeouts += 1
        self._pulse(native=False)

    def _pulse(self, *, native: bool) -> None:
        if self._closed:
            return
        ready, self._reason = self._eligible()
        if not ready:
            self._synchronize()
            return
        now = self.now()
        period = 1.0 / self._target_fps
        # Native requests are presentation opportunities, not a guarantee. Keep a
        # hard ceiling even if unrelated Widget updates arrive extremely quickly.
        too_early = (native and self._last_frame is not None and
                     now - self._last_frame < 1.0 / MAX_TARGET_FPS)
        if not native and self._next_due is not None and now < self._next_due:
            too_early = True
        if too_early:
            self._skipped_opportunities += 1
            self._schedule()
            return
        due = now if self._next_due is None else self._next_due
        self._next_due = due + max(1, math.floor((now - due) / period) + 1) * period
        self._last_frame = now
        self._frames += 1
        self._dispatching = True
        try:
            self.frame.emit(now)
            for token in tuple(self._subscriptions):
                if self._closed or not self._running:
                    break
                current = self._subscriptions.get(token)
                if current is None or not current[1]:
                    continue
                try:
                    current[0](now)
                except Exception:
                    self._callback_errors += 1
                    if token in self._subscriptions:
                        self._subscriptions[token] = (current[0], False)
                    _LOG.exception("停用异常动效订阅 %s", token)
        finally:
            self._dispatching = False
        self._synchronize()

    def eventFilter(self, watched, event):  # noqa: N802
        kind = event.type()
        if not self._closed:
            if watched is self._native_window and kind == QEvent.UpdateRequest:
                if self._pending_native and self._running and self._backend == "qwindow":
                    self._pending_native = False
                    self._native_updates += 1
                    self._pulse(native=True)
            elif kind == QEvent.PlatformSurface and (
                    watched is self._native_window or watched is self._window or watched is self._top_window):
                if event.surfaceEventType() == QPlatformSurfaceEvent.SurfaceAboutToBeDestroyed:
                    self._running = False
                    self._timer.stop()
                    self._detach_native()
                else:
                    self._synchronize()
            elif kind in (QEvent.Show, QEvent.Hide, QEvent.WindowStateChange, QEvent.Expose,
                          QEvent.WinIdChange, QEvent.ParentChange):
                self._synchronize()
        # Never consume native UpdateRequest/Timer events: Qt Widgets still owns
        # backing-store paint and window event processing.
        return False

    def diagnostics(self) -> dict:
        timer_active = bool(_valid(self._timer) and self._timer.isActive())
        return dict(backend=self._backend, backend_reason=self._backend_reason, reported_refresh_hz=self._reported_hz,
                    target_fps=self._target_fps, frames=self._frames,
                    subscriber_count=len(self._subscriptions), active_subscribers=self._active_count(),
                    timer_active=timer_active, pending_native=self._pending_native or self._queued_native,
                    running=self._running and not self._closed, callback_errors=self._callback_errors,
                    native_requests=self._native_requests, native_updates=self._native_updates,
                    timer_timeouts=self._timer_timeouts, skipped_opportunities=self._skipped_opportunities,
                    reason=self._reason, presentation_fps_measured=False, **self._clock_info)

    def close(self, *_args) -> None:
        if self._closed:
            return
        self._closed = True
        self._running = False
        self._backend = "idle"
        self._backend_reason = "closed"
        self._reason = "closed"
        self._subscriptions.clear()
        self._pending_native = self._queued_native = False
        if _valid(self._timer):
            self._timer.stop()
        self._detach_native()
        if _valid(self._window):
            self._window.removeEventFilter(self)
        if _valid(self._top_window) and self._top_window is not self._window:
            self._top_window.removeEventFilter(self)
        try:
            self.policy.changed.disconnect(self._state_changed)
        except (RuntimeError, TypeError):
            pass
        if self._owns_policy:
            self.policy.close()
