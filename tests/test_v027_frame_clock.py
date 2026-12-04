"""Public frame-clock lifecycle contracts, not a claim about presented display FPS.

All runtime profiles are redirected by the standard test harness. Functional
offscreen scheduling is enabled explicitly; the default headless policy stays idle.
"""
from __future__ import annotations

import math
import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QWidget
from PySide6.QtGui import QWindow
import shiboken6

from cozone.gui.frame_clock import FrameClock, effective_fps
from tests import qt_helpers


class Policy(QObject):
    changed = Signal()

    def __init__(self, *, enabled=True, fps=0):
        super().__init__()
        self.enabled = enabled
        self.animation_fps = fps

    def change(self, *, enabled=None, fps=None):
        if enabled is not None:
            self.enabled = enabled
        if fps is not None:
            self.animation_fps = fps
        self.changed.emit()


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def pump(app):
    app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()


def wait_until(predicate, app, *, timeout_ms=700):
    deadline = time.monotonic() + timeout_ms / 1000
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(5)
        app.processEvents()
    assert predicate(), "bounded frame-clock state change did not complete"


@pytest.fixture
def make_clock(app):
    owned = []

    def make(*, policy=None, shown=True, allow_offscreen=True, clock=None):
        policy = policy if policy is not None else Policy()
        window = QWidget()
        window.resize(320, 180)
        options = dict(policy=policy, allow_offscreen=allow_offscreen)
        if clock is not None:
            options["clock"] = clock
        frame = FrameClock(window, **options)
        owned.append((window, frame, policy))
        if shown:
            window.show()
        pump(app)
        return window, frame, policy

    yield make
    for window, frame, policy in reversed(owned):
        if shiboken6.isValid(frame):
            frame.close()
            frame.deleteLater()
        if shiboken6.isValid(window):
            window.close()
            window.deleteLater()
        if shiboken6.isValid(policy):
            policy.deleteLater()
        pump(app)


def test_effective_fps_handles_unknown_refresh_and_limits_without_busy_targets():
    examples = (
        (144, 0, 144), (240, 60, 60), (60, 144, 60), (480, 0, 480),
        (1000, 0, 480), (0, 0, 60), (-10, 0, 60), (math.nan, 0, 60), (math.inf, 0, 60),
    )
    for reported, limit, expected in examples:
        actual = effective_fps(reported, limit)
        assert actual == expected, (reported, limit, actual)
        assert math.isfinite(actual) and 0 < actual <= 480


def test_direct_qwindow_surface_recreation_keeps_the_same_subscription(app):
    window = QWindow()
    window.resize(200, 120)
    policy = Policy()
    frame = FrameClock(window, policy=policy, allow_offscreen=True)
    calls = []
    try:
        frame.subscribe(calls.append)
        window.show()
        wait_until(lambda: bool(calls), app)
        window.destroy()
        pump(app)
        paused = len(calls)
        QTest.qWait(40)
        assert len(calls) == paused
        window.create()
        window.show()
        wait_until(lambda: len(calls) > paused, app)
        assert frame.diagnostics()["subscriber_count"] == 1
    finally:
        frame.close()
        window.close()
        frame.deleteLater()
        window.deleteLater()
        policy.deleteLater()
        pump(app)


def test_unused_clock_stays_idle_and_now_uses_supplied_clock(make_clock, app):
    _, frame, _ = make_clock(clock=lambda: 123.25)
    assert frame.now() == 123.25
    before = frame.diagnostics()
    required = {"backend", "reported_refresh_hz", "target_fps", "frames", "active_subscribers",
                "subscriber_count", "timer_active", "pending_native", "running", "callback_errors"}
    assert required <= set(before)
    assert before["subscriber_count"] == before["active_subscribers"] == 0
    assert not before["running"] and not before["timer_active"] and not before["pending_native"]
    QTest.qWait(45)
    pump(app)
    assert frame.diagnostics()["frames"] == before["frames"]


def test_subscription_can_pause_and_resume_without_replacement(make_clock, app):
    _, frame, _ = make_clock()
    calls = []
    started = frame.now()
    token = frame.subscribe(calls.append)
    assert isinstance(token, int)
    wait_until(lambda: len(calls) >= 2, app)
    assert calls == sorted(calls)
    assert all(started <= value <= frame.now() for value in calls)
    frame.update_active(token, False)
    pump(app)
    paused_count = len(calls)
    QTest.qWait(55)
    assert len(calls) == paused_count
    paused = frame.diagnostics()
    assert paused["subscriber_count"] == 1 and paused["active_subscribers"] == 0
    assert not paused["running"] and not paused["timer_active"]
    frame.update_active(token, True)
    wait_until(lambda: len(calls) > paused_count, app)
    assert frame.diagnostics()["subscriber_count"] == 1


def test_hidden_window_quiets_frames_and_show_resumes_same_subscription(make_clock, app):
    window, frame, _ = make_clock()
    calls = []
    frame.subscribe(calls.append)
    wait_until(lambda: bool(calls), app)
    window.hide()
    pump(app)
    hidden_count = len(calls)
    QTest.qWait(55)
    assert len(calls) == hidden_count
    assert not frame.diagnostics()["running"] and not frame.diagnostics()["timer_active"]
    window.show()
    wait_until(lambda: len(calls) > hidden_count, app)


def test_minimized_window_quiets_frames_and_normal_restores_them(make_clock, app):
    window, frame, _ = make_clock()
    calls = []
    frame.subscribe(calls.append)
    wait_until(lambda: bool(calls), app)
    window.showMinimized()
    pump(app)
    assert window.isMinimized()
    minimized_count = len(calls)
    QTest.qWait(55)
    assert len(calls) == minimized_count
    assert not frame.diagnostics()["running"]
    window.showNormal()
    wait_until(lambda: len(calls) > minimized_count, app)


def test_policy_changes_suspend_and_resume_existing_subscribers(make_clock, app):
    _, frame, policy = make_clock(policy=Policy(fps=30))
    calls = []
    frame.subscribe(calls.append)
    wait_until(lambda: bool(calls), app)
    assert 0 < frame.diagnostics()["target_fps"] <= 30
    policy.change(enabled=False)
    pump(app)
    disabled_count = len(calls)
    QTest.qWait(55)
    assert len(calls) == disabled_count
    assert not frame.diagnostics()["running"] and not frame.diagnostics()["timer_active"]
    policy.change(enabled=True, fps=60)
    wait_until(lambda: len(calls) > disabled_count, app)
    assert 0 < frame.diagnostics()["target_fps"] <= 60


def test_unsubscribe_during_dispatch_prevents_late_and_future_callbacks(make_clock, app):
    _, frame, _ = make_clock()
    tokens = {}
    state = {"removed": False, "first": 0, "late": 0}

    def first(_now):
        state["first"] += 1
        if "first" in tokens and "other" in tokens:
            state["removed"] = True
            frame.unsubscribe(tokens["other"])
            frame.unsubscribe(tokens["first"])

    def other(_now):
        if state["removed"]:
            state["late"] += 1

    tokens["first"] = frame.subscribe(first)
    tokens["other"] = frame.subscribe(other)
    assert tokens["first"] != tokens["other"]
    wait_until(lambda: state["removed"], app)
    QTest.qWait(55)
    assert state["late"] == 0
    assert frame.diagnostics()["subscriber_count"] == 0
    assert not frame.diagnostics()["running"]


def test_callback_exception_quarantines_only_that_subscriber(make_clock, app):
    _, frame, _ = make_clock()
    bad, good = [], []

    def fail_once(now):
        bad.append(now)
        raise ValueError("synthetic subscriber failure")

    frame.subscribe(fail_once)
    frame.subscribe(good.append)
    wait_until(lambda: len(good) >= 2, app)
    QTest.qWait(45)
    assert len(bad) == 1 and len(good) >= 2
    state = frame.diagnostics()
    assert state["callback_errors"] == 1 and state["active_subscribers"] == 1


def test_close_during_callback_blocks_remaining_frames_and_is_idempotent(make_clock, app):
    _, frame, _ = make_clock()
    state = {"closed": False, "after_close": 0}

    def stop(_now):
        state["closed"] = True
        frame.close()

    def later(_now):
        if state["closed"]:
            state["after_close"] += 1

    frame.subscribe(stop)
    frame.subscribe(later)
    wait_until(lambda: state["closed"], app)
    QTest.qWait(55)
    assert state["after_close"] == 0
    assert not frame.diagnostics()["running"] and not frame.diagnostics()["timer_active"]
    frame.close()


def test_destroying_window_leaves_no_live_frame_callbacks(make_clock, app):
    window, frame, _ = make_clock()
    calls = []
    frame.subscribe(calls.append)
    wait_until(lambda: bool(calls), app)
    window.close()
    window.deleteLater()
    pump(app)
    destroyed_count = len(calls)
    QTest.qWait(55)
    pump(app)
    assert not shiboken6.isValid(window)
    assert len(calls) == destroyed_count


def test_default_headless_clock_does_not_claim_native_presented_frames(make_clock, app):
    assert app.platformName() in ("offscreen", "minimal")
    _, frame, _ = make_clock(allow_offscreen=False)
    calls = []
    frame.subscribe(calls.append)
    QTest.qWait(65)
    pump(app)
    state = frame.diagnostics()
    assert state["active_subscribers"] == 1
    assert not state["running"] and not state["timer_active"] and not state["pending_native"]
    assert calls == []


def test_default_clock_reports_actual_high_resolution_perf_counter(make_clock):
    """Windows 3.12 monotonic may be coarse; report the clock actually selected."""
    _, frame, _ = make_clock(shown=False)
    actual = frame.diagnostics()
    expected = time.get_clock_info("perf_counter")
    assert actual["clock_name"] == "perf_counter"
    assert actual["clock_resolution_s"] == expected.resolution
    assert actual["clock_implementation"] == expected.implementation
    assert actual["clock_monotonic"] is expected.monotonic
    before = time.perf_counter()
    sampled = frame.now()
    after = time.perf_counter()
    assert before <= sampled <= after


def test_injected_clock_keeps_submillisecond_values_without_claiming_resolution(make_clock):
    class FakeClock:
        value = 0.000001

        def __call__(self):
            return self.value

    source = FakeClock()
    _, frame, _ = make_clock(clock=source, shown=False)
    for value in (0.000001, 0.123456789, 3.000000001):
        source.value = value
        assert frame.now() == value
    actual = frame.diagnostics()
    assert actual["clock_name"] == "injected"
    assert actual["clock_resolution_s"] is None
    assert actual["clock_monotonic"] is None
    assert "clock_implementation" in actual


def test_late_deadline_skips_stale_frames_instead_of_dispatching_a_catchup_burst(make_clock, app):
    """Advancing a supplied timeline permits one fresh frame, not all missed ones."""
    class FakeClock:
        value = 10.0

        def __call__(self):
            return self.value

    source = FakeClock()
    _, frame, _ = make_clock(clock=source, policy=Policy(fps=30))
    calls = []
    frame.subscribe(calls.append)
    wait_until(lambda: bool(calls), app)
    before_jump = len(calls)
    source.value = 11.234567
    wait_until(lambda: len(calls) > before_jump, app)
    QTest.qWait(75)
    pump(app)
    assert calls[-1] == source.value
    assert len(calls) == before_jump + 1
    source.value = 11.434567
    wait_until(lambda: len(calls) > before_jump + 1, app)
    QTest.qWait(75)
    pump(app)
    assert calls[-1] == source.value
    assert len(calls) == before_jump + 2


def test_widget_owner_updates_small_regions_without_requesting_a_native_full_repaint(app, monkeypatch):
    from PySide6.QtCore import QRect

    class PaintProbe(QWidget):
        def __init__(self):
            super().__init__()
            self.regions = []

        def paintEvent(self, event):  # noqa: N802
            self.regions.append(QRect(event.region().boundingRect()))
            super().paintEvent(event)

    window, policy, frame = PaintProbe(), Policy(), None
    window.resize(640, 360)
    try:
        window.show()
        wait_until(lambda: bool(window.regions) and window.windowHandle().isExposed(), app)
        QTest.qWait(40)
        pump(app)
        window.regions.clear()
        native = window.windowHandle()
        original_request = native.requestUpdate
        native_calls, callbacks = [], []

        def request_spy():
            native_calls.append(time.perf_counter())
            return original_request()

        with monkeypatch.context() as patch:
            patch.setattr(native, "requestUpdate", request_spy)
            frame = FrameClock(window, policy=policy, allow_offscreen=True)

            def update_small_region(now):
                callbacks.append(now)
                window.update(QRect(12, 12, 20, 16))

            frame.subscribe(update_small_region)
            area = window.width() * window.height()
            wait_until(lambda: len(callbacks) >= 3 and any(
                0 < rect.width() * rect.height() < area * 0.25 for rect in window.regions), app)
            actual = frame.diagnostics()
            assert native_calls == []
            assert actual["backend"] == "timer" and actual["timer_timeouts"] > 0
            assert actual["frames"] > 0 and actual["native_requests"] == 0
            frame.close()
    finally:
        if frame is not None and shiboken6.isValid(frame):
            frame.close()
            frame.deleteLater()
        window.close()
        window.deleteLater()
        policy.deleteLater()
        pump(app)


def test_self_managed_qwindow_requests_and_receives_real_native_update_events(app):
    class NativeWindow(QWindow):
        def __init__(self):
            super().__init__()
            self.request_count = 0

        def requestUpdate(self):  # noqa: N802
            self.request_count += 1
            return super().requestUpdate()

    window, policy, frame = NativeWindow(), Policy(), None
    window.resize(320, 180)
    try:
        window.show()
        wait_until(window.isExposed, app)
        calls = []
        frame = FrameClock(window, policy=policy, allow_offscreen=True)
        frame.subscribe(calls.append)
        wait_until(lambda: bool(calls) and window.request_count > 0
                   and frame.diagnostics()["native_updates"] > 0, app)
        actual = frame.diagnostics()
        assert actual["backend"] == "qwindow" and actual["native_requests"] > 0
        assert actual["frames"] > 0 and actual["timer_timeouts"] == 0
    finally:
        if frame is not None and shiboken6.isValid(frame):
            frame.close()
            frame.deleteLater()
        window.close()
        window.deleteLater()
        policy.deleteLater()
        pump(app)


def test_widget_internal_qwindow_owner_uses_timer_even_with_independent_parent(app, monkeypatch):
    lifetime = QObject()
    window, policy, frame = QWidget(), Policy(), None
    window.resize(320, 180)
    try:
        window.show()
        wait_until(lambda: window.windowHandle() is not None and window.windowHandle().isExposed(), app)
        native = window.windowHandle()
        assert QWidget.find(native.winId()) is window
        original_request = native.requestUpdate
        native_calls, callbacks = [], []

        def request_spy():
            native_calls.append(time.perf_counter())
            return original_request()

        with monkeypatch.context() as patch:
            patch.setattr(native, "requestUpdate", request_spy)
            frame = FrameClock(native, policy=policy, parent=lifetime, allow_offscreen=True)
            frame.subscribe(callbacks.append)
            wait_until(lambda: len(callbacks) >= 2, app)
            actual = frame.diagnostics()
            assert native_calls == []
            assert actual["backend"] == "timer" and actual["timer_timeouts"] > 0
            assert actual["native_requests"] == actual["native_updates"] == 0
            frame.close()
    finally:
        if frame is not None and shiboken6.isValid(frame):
            frame.close()
            frame.deleteLater()
        window.close()
        window.deleteLater()
        policy.deleteLater()
        lifetime.deleteLater()
        pump(app)
