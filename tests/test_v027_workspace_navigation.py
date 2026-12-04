"""Navigation owns one elapsed-time rail, never a frame loop for content widgets.

The deterministic clock below is a time-source fixture, not an FPS or GPU claim.
Tests run in the standard isolated Qt profile; no source store or network is used.
"""
from __future__ import annotations

import shiboken6
import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, Signal, Qt
from PySide6.QtWidgets import QLineEdit, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget

from tests import qt_helpers
from cozone.gui.workspace_shell import WorkspaceShell


class Policy(QObject):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.reduced = False
        self.closes = 0

    @property
    def enabled(self):
        return not self.reduced

    def close(self):
        self.closes += 1


class Clock:
    def __init__(self):
        self.time = 100.0
        self.callbacks = {}
        self.active = set()
        self.subscriptions = 0
        self.closes = 0

    def now(self):
        return self.time

    def subscribe(self, callback, active=True):
        self.subscriptions += 1
        token = self.subscriptions
        self.callbacks[token] = callback
        self.update_active(token, active)
        return token

    def update_active(self, token, active):
        if active:
            self.active.add(token)
        else:
            self.active.discard(token)

    def unsubscribe(self, token):
        self.callbacks.pop(token, None)
        self.active.discard(token)

    def advance(self, seconds):
        self.time += seconds
        for token in tuple(self.active):
            self.callbacks[token](self.time)

    def close(self):
        self.closes += 1
        self.callbacks.clear()
        self.active.clear()


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def pump(app):
    app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


@pytest.fixture
def navigations(app):
    widgets = []

    def make(*, parent=None):
        clock, policy = Clock(), Policy()
        capture, downloads = QLineEdit(), QTableWidget(1, 1)
        calls = []

        def factory(owner):
            calls.append(owner)
            widget = QLineEdit(owner)
            widget.setText("retained resource query")
            return widget

        widget = WorkspaceShell(capture, downloads, resource_factory=factory,
                                frame_clock=clock, motion_policy=policy, parent=parent)
        widget.resize(720, 480)
        widget.show()
        pump(app)
        widgets.append(widget)
        return widget, clock, policy, capture, downloads, calls

    yield make
    for widget in widgets:
        if shiboken6.isValid(widget):
            widget.shutdown()
            widget.close()
            widget.deleteLater()
    pump(app)


@pytest.fixture
def native_gate(app, monkeypatch):
    # Permit the navigation unit to consume a deterministic fixture clock while
    # retaining all visibility, minimize, policy and environment guards.
    monkeypatch.setattr(app, "platformName", lambda: "fixture-native")
    monkeypatch.delenv("COZONE_REDUCE_MOTION", raising=False)
    app.setProperty("cozone.reduceMotion", False)


def target(widget, workspace):
    button = widget.nav_buttons[workspace]
    return QPoint(3, button.y() + (button.height() - widget._rail.height()) // 2)


def test_page_is_immediately_interactive_while_time_based_rail_moves(navigations, native_gate):
    widget, clock, _policy, capture, downloads, calls = navigations()
    start = widget._rail.pos()
    widget.set_workspace("downloads")
    assert downloads.isVisible() and not capture.isVisible() and calls == []
    assert widget.navigation_motion_active and len(clock.active) == 1
    assert widget._rail.pos() == start
    clock.advance(.035)
    assert start.y() < widget._rail.y() < target(widget, "downloads").y()
    clock.advance(.106)
    assert widget._rail.pos() == target(widget, "downloads")
    assert not widget.navigation_motion_active and not clock.active
    assert clock.subscriptions == 1


def test_elapsed_time_not_frame_count_controls_position(navigations, native_gate):
    first, first_clock, *_ = navigations()
    second, second_clock, *_ = navigations()
    first.set_workspace("downloads")
    second.set_workspace("downloads")
    first_clock.advance(.06)
    for _ in range(6):
        second_clock.advance(.01)
    assert first._rail.pos() == second._rail.pos()
    assert first.navigation_motion_active and second.navigation_motion_active


def test_rapid_reverse_starts_from_current_position_without_jump(navigations, native_gate):
    widget, clock, *_ = navigations()
    widget.set_workspace("downloads")
    clock.advance(.04)
    middle = widget._rail.pos()
    widget.set_workspace("capture")
    assert widget._rail.pos() == middle and widget.current_workspace == "capture"
    clock.advance(.035)
    assert target(widget, "capture").y() < widget._rail.y() < middle.y()
    clock.advance(.106)
    assert widget._rail.pos() == target(widget, "capture") and not clock.active
    assert clock.subscriptions == 1


def test_same_workspace_does_not_add_subscription(navigations, native_gate):
    widget, clock, *_ = navigations()
    widget.set_workspace("downloads")
    widget.set_workspace("downloads")
    assert widget._rail.pos() == target(widget, "downloads")
    assert clock.subscriptions == 1 and not clock.active


def test_clock_regression_never_reverses_navigation(navigations, native_gate):
    widget, clock, *_ = navigations()
    widget.set_workspace("downloads")
    clock.advance(.06)
    position = widget._rail.pos()
    clock.advance(-.03)
    assert widget._rail.pos() == position
    clock.advance(.2)
    assert widget._rail.pos() == target(widget, "downloads") and not clock.active


@pytest.mark.parametrize("stop", ["reduced", "hidden", "disabled", "minimized"])
def test_halfway_stop_snaps_to_current_workspace_and_keeps_resource(navigations, native_gate, app, stop):
    widget, clock, policy, *_rest, calls = navigations()
    resource = widget.set_workspace("resources")
    clock.advance(.04)
    assert widget.navigation_motion_active
    if stop == "reduced":
        policy.reduced = True
        policy.changed.emit()
    elif stop == "hidden":
        widget.hide()
    elif stop == "disabled":
        widget.set_animations_enabled(False)
    else:
        widget.showMinimized()
    pump(app)
    assert widget._rail.pos() == target(widget, "resources")
    assert not widget.navigation_motion_active and not clock.active
    assert resource.text() == "retained resource query" and len(calls) == 1


def test_parent_minimize_stops_only_workspace_navigation(navigations, native_gate, app):
    host = QWidget()
    host.resize(900, 600)
    widget, clock, *_ = navigations(parent=host)
    QVBoxLayout(host).addWidget(widget)
    host.show()
    pump(app)
    widget.set_workspace("downloads")
    clock.advance(.04)
    host.showMinimized()
    pump(app)
    assert not widget.navigation_motion_active and not clock.active
    assert widget._rail.pos() == target(widget, "downloads")
    host.close()
    host.deleteLater()
    pump(app)


def test_shutdown_releases_own_subscription_but_preserves_borrowed_clock(navigations, native_gate):
    widget, clock, policy, *_ = navigations()
    other_frames = []
    other = clock.subscribe(other_frames.append)
    widget.set_workspace("downloads")
    late = clock.callbacks[widget._frame_token]
    widget.shutdown()
    widget.shutdown()
    late(clock.now() + 1)
    assert not widget.navigation_motion_active
    assert tuple(clock.callbacks) == (other,) and clock.active == {other}
    assert clock.closes == policy.closes == 0
    clock.advance(.1)
    assert other_frames == [clock.now()]


def test_deferred_delete_releases_callback_without_explicit_shutdown(navigations, native_gate, app):
    widget, clock, *_ = navigations()
    widget.set_workspace("downloads")
    late = clock.callbacks[widget._frame_token]
    widget.deleteLater()
    pump(app)
    assert not shiboken6.isValid(widget)
    assert not clock.callbacks and not clock.active
    late(clock.now() + 1)  # a previously queued pulse must not touch a deleted QObject


def test_offscreen_and_table_updates_never_start_frame_subscription(navigations, app):
    widget, clock, _policy, _capture, downloads, _calls = navigations()
    widget.set_workspace("downloads")
    downloads.setRowCount(300)
    for row in range(300):
        downloads.setItem(row, 0, QTableWidgetItem(str(row)))
    pump(app)
    assert not widget.navigation_motion_active and not clock.callbacks and not clock.active
    assert clock.subscriptions == 0


def test_frame_changes_rail_only_without_relayout(navigations, native_gate, app):
    widget, clock, *_ = navigations()
    widget.set_workspace("downloads")
    # Page visibility changes legitimately post nested scroll-area/layout work.
    # Drain that transaction before observing the independent rail's pulses.
    for _ in range(4):
        pump(app)
    geometry = widget.stack.geometry()
    layouts = []

    class Watch(QObject):
        def eventFilter(self, obj, event):  # noqa: N802
            if event.type() == QEvent.LayoutRequest:
                layouts.append(obj.objectName())
            return False

    watcher = Watch()
    widget.installEventFilter(watcher)
    widget.stack.installEventFilter(watcher)
    for _ in range(10):
        clock.advance(.01)
        pump(app)
    assert widget.stack.geometry() == geometry and layouts == []
    assert all(page.graphicsEffect() is None for page in widget.pages.values())


def test_resource_description_offers_copy_and_revived_bt_download(navigations):
    widget, _clock, *_ = navigations()
    widget.set_workspace("resources")
    description = widget.pages["resources"].description.text()
    assert description == "检索磁链，复制或加入下载。"
    assert tuple(widget.nav_buttons) == ("capture", "resources", "downloads")
    from PySide6.QtTest import QTest

    button = widget.nav_buttons["resources"]
    button.setFocus()
    QTest.keyClick(button, Qt.Key_Down)
    assert widget.current_workspace == "downloads"
    assert widget.nav_buttons["downloads"].hasFocus()


def test_shared_real_clock_completes_navigation_in_isolated_headless_loop(app, native_gate):
    from types import SimpleNamespace
    from PySide6.QtTest import QTest
    from cozone.gui.frame_clock import FrameClock
    from cozone.gui.motion_policy import MotionPolicy

    host = QWidget()
    policy = MotionPolicy(SimpleNamespace(motion_mode="full", animation_fps=60), parent=host)
    clock = FrameClock(host, policy=policy, parent=host, allow_offscreen=True)
    widget = WorkspaceShell(QLineEdit(), QTableWidget(), resource_factory=lambda owner: QLineEdit(owner),
                            parent=host, motion_policy=policy, frame_clock=clock)
    QVBoxLayout(host).addWidget(widget)
    host.resize(720, 480)
    try:
        host.show()
        for _ in range(4):
            pump(app)
        widget.set_workspace("downloads")
        assert widget.navigation_motion_active
        QTest.qWait(260)
        assert not widget.navigation_motion_active
        assert widget._rail.pos() == target(widget, "downloads")
        assert clock.diagnostics()["frames"] > 0
        # Callback/paint scheduling in an explicit headless fixture is not a
        # claim about physical screen presentation or high-refresh FPS.
    finally:
        widget.shutdown()
        clock.close()
        policy.close()
        host.close()
        host.deleteLater()
        pump(app)


def test_borrowing_only_real_clock_also_borrows_its_reduced_motion_policy(app, native_gate):
    from types import SimpleNamespace
    from cozone.gui.frame_clock import FrameClock
    from cozone.gui.motion_policy import MotionPolicy

    host = QWidget()
    policy = MotionPolicy(SimpleNamespace(motion_mode="reduced", animation_fps=0), parent=host)
    clock = FrameClock(host, policy=policy, parent=host, allow_offscreen=True)
    widget = WorkspaceShell(QLineEdit(), QTableWidget(), resource_factory=lambda owner: QLineEdit(owner),
                            parent=host, frame_clock=clock)
    QVBoxLayout(host).addWidget(widget)
    host.resize(720, 480)
    try:
        host.show()
        for _ in range(4):
            pump(app)
        widget.set_workspace("downloads")
        assert not widget.navigation_motion_active
        assert widget._rail.pos() == target(widget, "downloads")
        assert widget._motion_policy is policy and not widget._owns_policy
        widget.shutdown()
        assert policy.reduced and not policy.enabled
    finally:
        widget.shutdown()
        clock.close()
        policy.close()
        host.close()
        host.deleteLater()
        pump(app)
