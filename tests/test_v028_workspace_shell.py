"""Optional collection workspaces retain the original routes and owned Qt lifecycle.

Only synthetic widgets are constructed. The deterministic rail clock measures elapsed
navigation behavior, not display FPS; enlarged fonts are not physical DPI measurements.
"""
from __future__ import annotations

import shiboken6
import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLineEdit, QTableWidget, QVBoxLayout, QWidget

from tests import qt_helpers
from cozone.gui import workspace_shell as W


class LocalWorkspace(QWidget):
    def __init__(self, parent=None, *, fail_close=False):
        super().__init__(parent)
        self.editor = QLineEdit(self)
        self.editor.setAccessibleName("本地合成查询")
        QVBoxLayout(self).addWidget(self.editor)
        self.setFocusProxy(self.editor)
        self.close_calls = 0
        self.fail_close = fail_close

    def close_workspace(self):
        self.close_calls += 1
        if self.fail_close:
            raise RuntimeError("synthetic close failure")

    def shutdown(self):
        self.close_workspace()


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
        self.callbacks[self.subscriptions] = callback
        self.update_active(self.subscriptions, active)
        return self.subscriptions

    def update_active(self, token, active):
        if active:
            self.active.add(token)
        else:
            self.active.discard(token)

    def unsubscribe(self, token):
        self.active.discard(token)
        self.callbacks.pop(token, None)

    def advance(self, seconds):
        self.time += seconds
        for token in tuple(self.active):
            self.callbacks[token](self.time)

    def close(self):
        self.closes += 1


def pump(app):
    app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def shells(app):
    created = []

    def make(*, optional=True, music=True, ebooks=True, **kwargs):
        capture, downloads = QLineEdit(), QTableWidget(1, 1)
        calls = []

        def factory(key):
            def build(parent):
                calls.append((key, parent))
                return LocalWorkspace(parent)
            return build

        factories = {}
        if optional and music:
            factories["music_factory"] = factory("music")
        if optional and ebooks:
            factories["ebook_factory"] = factory("ebooks")
        widget = W.WorkspaceShell(capture, downloads, resource_factory=factory("resources"),
                                  **factories, **kwargs)
        created.append(widget)
        widget.resize(720, 520)
        widget.show()
        pump(app)
        return widget, capture, downloads, calls

    yield make
    for widget in created:
        if shiboken6.isValid(widget):
            widget.shutdown()
            widget.close()
            widget.deleteLater()
    pump(app)


def test_legacy_routes_and_optional_inspection_do_not_construct_pages(shells):
    widget, capture, downloads, calls = shells(optional=False)
    assert W.WORKSPACES == ("capture", "resources", "downloads")
    assert widget.workspace_keys == W.WORKSPACES == tuple(widget.nav_buttons)
    assert widget.navigation_scroll is None
    assert widget.resource_widget is widget.music_widget is widget.ebook_widget is None
    assert widget.pages["capture"].content is capture and widget.pages["downloads"].content is downloads
    assert calls == [] and len(widget.shortcuts) == 3
    with pytest.raises(ValueError, match="Unknown workspace"):
        widget.set_workspace("music")


def test_optional_routes_are_independent_lazy_and_keep_original_objects(shells):
    widget, capture, downloads, calls = shells()
    assert widget.workspace_keys == ("capture", "resources", "downloads", "music", "ebooks")
    assert tuple(widget.nav_buttons) == widget.workspace_keys and len(widget.shortcuts) == 5
    assert calls == [] and widget.music_widget is widget.ebook_widget is None
    capture.setText("synthetic capture state")
    downloads.setCurrentCell(0, 0)
    music = widget.set_workspace("music")
    music.editor.setText("retained synthetic song")
    book = widget.set_workspace("ebooks")
    book.editor.setText("retained synthetic title")
    widget.set_workspace("capture")
    assert capture.text() == "synthetic capture state" and downloads.currentRow() == 0
    assert widget.set_workspace("music") is music and music.editor.text() == "retained synthetic song"
    assert widget.set_workspace("ebooks") is book and book.editor.text() == "retained synthetic title"
    assert [key for key, _ in calls] == ["music", "ebooks"]
    assert all(owner is widget.stack for _, owner in calls)
    assert widget.resource_widget is None
    assert [widget.nav_buttons[key].text() for key in ("music", "ebooks")] == ["音乐", "电子书"]
    assert widget.pages["music"].header.isHidden() and widget.pages["ebooks"].header.isHidden()


@pytest.mark.parametrize("key,keyword", [("music", "music_factory"), ("ebooks", "ebook_factory")])
def test_single_optional_factory_has_only_its_instance_route(app, key, keyword):
    widget = W.WorkspaceShell(QLineEdit(), QTableWidget(), resource_factory=LocalWorkspace,
                              **{keyword: LocalWorkspace})
    try:
        assert widget.workspace_keys == W.WORKSPACES + (key,)
        assert "Alt+4" in widget.nav_buttons[key].toolTip()
        assert widget.set_workspace(key) is getattr(widget, "music_widget" if key == "music" else "ebook_widget")
    finally:
        widget.shutdown()
        widget.deleteLater()
        pump(app)


def test_original_and_added_shortcuts_focus_real_editors(shells, app):
    widget, capture, downloads, calls = shells()
    widget.activateWindow()
    capture.setFocus()
    QTest.keyClick(capture, Qt.Key_3, Qt.AltModifier)
    pump(app)
    assert widget.current_workspace == "downloads" and downloads.hasFocus()
    QTest.keyClick(downloads, Qt.Key_4, Qt.AltModifier)
    pump(app)
    assert widget.current_workspace == "music" and widget.music_widget.editor.hasFocus()
    QTest.keyClick(widget.music_widget.editor, Qt.Key_5, Qt.AltModifier)
    pump(app)
    assert widget.current_workspace == "ebooks" and widget.ebook_widget.editor.hasFocus()
    assert [key for key, _ in calls] == ["music", "ebooks"]


def test_arrow_home_end_navigation_crosses_all_five_routes(shells, app):
    widget, *_ = shells()
    widget.activateWindow()
    widget.nav_buttons["capture"].setFocus()
    QTest.keyClick(widget.nav_buttons["capture"], Qt.Key_End)
    pump(app)
    assert widget.current_workspace == "ebooks" and widget.nav_buttons["ebooks"].hasFocus()
    QTest.keyClick(widget.nav_buttons["ebooks"], Qt.Key_Down)
    pump(app)
    assert widget.current_workspace == "capture"
    QTest.keyClick(widget.nav_buttons["capture"], Qt.Key_Up)
    pump(app)
    assert widget.current_workspace == "ebooks"
    QTest.keyClick(widget.nav_buttons["ebooks"], Qt.Key_Left)
    pump(app)
    assert widget.current_workspace == "music"
    QTest.keyClick(widget.nav_buttons["music"], Qt.Key_Home)
    pump(app)
    assert widget.current_workspace == "capture"
    assert sum(button.isChecked() for button in widget.nav_buttons.values()) == 1


@pytest.mark.parametrize("font_scale", [1.0, 1.5])
def test_short_navigation_scrolls_selected_button_into_view_without_window_growth(shells, app, font_scale):
    widget, *_ = shells()
    font = widget.font()
    font.setPointSizeF(max(8.0, font.pointSizeF()) * font_scale)
    widget.setFont(font)
    widget.resize(720, 260)
    pump(app)
    assert widget.size().height() == 260
    assert widget.navigation_scroll.verticalScrollBar().maximum() > 0
    assert widget.navigation_scroll.horizontalScrollBar().maximum() == 0
    widget.set_workspace("ebooks", focus=True)
    pump(app)
    viewport = widget.navigation_scroll.viewport()
    button = widget.nav_buttons["ebooks"]
    origin = button.mapTo(viewport, QPoint(0, 0))
    assert origin.y() >= 0 and origin.y() + button.height() <= viewport.height()
    assert widget.navigation_scroll.verticalScrollBar().value() > 0
    assert button.fontMetrics().horizontalAdvance(button.text()) + 30 <= button.width()
    assert widget._rail.parentWidget() is widget.navigation
    assert widget._rail.y() == button.y() + (button.height() - widget._rail.height()) // 2
    widget.set_workspace("capture", focus=True)
    pump(app)
    top = widget.nav_buttons["capture"].mapTo(viewport, QPoint(0, 0))
    assert top.y() >= 0


@pytest.mark.parametrize("failure", ["raises", "none", "deleted", "existing"])
def test_factory_failure_retains_current_page_and_can_retry(shells, app, failure):
    widget, capture, _downloads, calls = shells()
    original = widget.stack.currentWidget()

    def broken(owner):
        if failure == "raises":
            raise RuntimeError("synthetic constructor failure")
        if failure == "none":
            return None
        if failure == "existing":
            return capture
        result = QWidget(owner)
        shiboken6.delete(result)
        return result

    widget._optional_factories["music"] = broken
    failures = []
    widget.workspace_failed.connect(failures.append)
    widget.nav_buttons["music"].click()
    pump(app)
    assert widget.current_workspace == "capture" and widget.stack.currentWidget() is original
    assert widget.nav_buttons["capture"].isChecked() and not widget.nav_buttons["music"].isChecked()
    assert widget.music_widget is None and "music" not in widget.pages
    assert shiboken6.isValid(capture) and capture.isVisible()
    assert failures and "音乐未能打开" in failures[-1]
    widget._optional_factories["music"] = LocalWorkspace
    assert widget.set_workspace("music") is widget.music_widget
    assert calls == []


def test_factory_cannot_take_widget_from_another_owner(shells, app):
    widget, *_ = shells()
    other = QWidget()
    editor = QLineEdit(other)
    widget._optional_factories["music"] = lambda _owner: editor
    try:
        with pytest.raises(TypeError, match="new QWidget"):
            widget.set_workspace("music")
        pump(app)
        assert shiboken6.isValid(editor) and editor.parentWidget() is other
        assert widget.music_widget is None and widget.current_workspace == "capture"
    finally:
        other.deleteLater()
        pump(app)


def test_factory_reentry_cannot_construct_another_workspace(shells):
    widget, *_ = shells()

    def factory(owner):
        with pytest.raises(RuntimeError, match="already running"):
            widget.set_workspace("ebooks")
        return LocalWorkspace(owner)

    widget._optional_factories["music"] = factory
    assert widget.set_workspace("music") is widget.music_widget
    assert widget.ebook_widget is None


def test_shutdown_during_factory_disposes_uncommitted_widget(shells, app):
    widget, *_ = shells()
    made = []

    def factory(owner):
        result = LocalWorkspace(owner)
        made.append(result)
        widget.shutdown()
        return result

    widget._optional_factories["music"] = factory
    with pytest.raises(RuntimeError, match="shut down"):
        widget.set_workspace("music")
    assert widget.music_widget is None and widget.current_workspace == "capture"
    assert made[0].close_calls == 1
    pump(app)
    assert not shiboken6.isValid(made[0])


def test_page_construction_failure_closes_new_content_and_never_publishes_it(shells, app, monkeypatch):
    widget, *_ = shells()
    made = []
    widget._optional_factories["music"] = lambda owner: made.append(LocalWorkspace(owner)) or made[-1]

    def broken(*_args, **_kwargs):
        raise RuntimeError("synthetic page failure")

    monkeypatch.setattr(W, "WorkspacePage", broken)
    with pytest.raises(RuntimeError, match="page failure"):
        widget.set_workspace("music")
    assert widget.music_widget is None and "music" not in widget.pages
    assert made[0].close_calls == 1
    pump(app)
    assert not shiboken6.isValid(made[0])


def test_shutdown_only_closes_created_pages_once_and_isolates_close_failures(shells):
    widget, *_ = shells()
    widget._optional_factories["music"] = lambda owner: LocalWorkspace(owner, fail_close=True)
    resource = widget.set_workspace("resources")
    music = widget.set_workspace("music")
    book = widget.set_workspace("ebooks")
    widget.hide()
    assert resource.close_calls == music.close_calls == book.close_calls == 0
    widget.shutdown()
    widget.shutdown()
    assert resource.close_calls == music.close_calls == book.close_calls == 1
    with pytest.raises(RuntimeError, match="shut down"):
        widget.set_workspace("music")


def test_shutdown_does_not_create_optional_pages_or_respond_to_shortcuts(shells):
    widget, *_rest, calls = shells()
    widget.shutdown()
    widget.nav_buttons["ebooks"].click()
    widget.shortcuts[-1].activated.emit()
    assert calls == [] and widget.music_widget is widget.ebook_widget is None


def test_optional_navigation_preserves_elapsed_rail_and_hide_reduced_cleanup(shells, app, monkeypatch):
    monkeypatch.setattr(app, "platformName", lambda: "fixture-native")
    monkeypatch.delenv("COZONE_REDUCE_MOTION", raising=False)
    app.setProperty("cozone.reduceMotion", False)
    clock, policy = Clock(), Policy()
    widget, *_ = shells(frame_clock=clock, motion_policy=policy)
    widget.set_workspace("ebooks")
    assert widget.navigation_motion_active and len(clock.active) == 1
    clock.advance(.07)
    button = widget.nav_buttons["ebooks"]
    target = QPoint(3, button.y() + (button.height() - widget._rail.height()) // 2)
    assert widget._rail.pos() != target
    widget.hide()
    assert not widget.navigation_motion_active and not clock.active
    widget.show()
    pump(app)
    assert widget._rail.pos() == target
    widget.set_workspace("music")
    assert widget.navigation_motion_active
    policy.reduced = True
    policy.changed.emit()
    assert not widget.navigation_motion_active and not clock.active
    widget.shutdown()
    assert not clock.callbacks and clock.closes == policy.closes == 0
