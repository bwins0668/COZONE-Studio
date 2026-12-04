"""Three-workspace Qt contract tests. Run only with six redirected profile/temp variables.

Resource factories are local fakes: these tests neither construct a live source/controller
nor load a resource store or proxy subscription. Existing GUI regression assertions stay
unchanged; they can explicitly select downloads when testing its visible table.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    # conftest redirects USERPROFILE/APPDATA/LOCALAPPDATA before any Qt/app import;
    # the launching command also redirects HOME/TEMP/TMP before Python starts.
    for name in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        assert os.environ.get(name), f"{name} must be redirected before importing Qt"
    return qt_helpers.qapp(request)


def _resource(parent=None):
    from PySide6.QtWidgets import QLineEdit, QVBoxLayout, QWidget

    class LocalResource(QWidget):
        def __init__(self, parent):
            super().__init__(parent)
            self.shutdown_count = 0
            self.query = QLineEdit()
            self.query.setAccessibleName("搜索资源")
            QVBoxLayout(self).addWidget(self.query)
            self.setFocusProxy(self.query)

        def shutdown(self):
            self.shutdown_count += 1

    return LocalResource(parent)


@pytest.fixture
def shell(app):
    from PySide6.QtWidgets import QLineEdit, QTableWidget
    from cozone.gui.workspace_shell import WorkspaceShell

    capture, downloads = QLineEdit(), QTableWidget(1, 1)
    calls = []

    def factory(parent):
        calls.append(parent)
        return _resource(parent)

    widget = WorkspaceShell(capture, downloads, resource_factory=factory)
    widget.set_focus_target("capture", capture)
    widget.set_focus_target("downloads", downloads)
    widget.resize(720, 480)
    widget.show()
    app.processEvents()
    yield widget, capture, downloads, calls
    widget.shutdown()
    widget.close()
    widget.deleteLater()
    app.processEvents()


def test_shell_import_is_profile_free(og_tmp):
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    profile = og_tmp / "import-profile"
    profile.mkdir()
    for name in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        directory = profile / name
        directory.mkdir()
        env[name] = str(directory)
    code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import cozone.gui.workspace_shell
assert 'cozone.core.settings' not in sys.modules
assert 'cozone.gui.resource_search_dialog' not in sys.modules
assert 'cozone.core.resource_store' not in sys.modules
assert not any(p.is_file() for p in Path(sys.argv[2]).rglob('*'))
"""
    result = subprocess.run([sys.executable, "-I", "-c", code, str(root), str(profile)],
                            cwd=root, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_lazy_resource_factory_and_original_objects(shell, app):
    widget, capture, downloads, calls = shell
    assert widget.current_workspace == "capture"
    assert capture.isVisible() and not downloads.isVisible()
    assert calls == [] and widget.resource_widget is None
    capture.setText("https://example.test/keep-this-input")
    downloads.selectRow(0)
    current = downloads.currentIndex()
    resource = widget.set_workspace("resources")
    resource.query.setText("keep this query")
    assert calls == [widget.stack]
    widget.set_workspace("downloads")
    widget.set_workspace("capture")
    assert capture.text() == "https://example.test/keep-this-input"
    assert downloads.currentIndex() == current
    assert widget.set_workspace("resources") is resource
    assert resource.query.text() == "keep this query" and len(calls) == 1
    assert widget.pages["capture"].content is capture
    assert widget.pages["downloads"].content is downloads
    assert [b.text() for b in widget.nav_buttons.values()] == ["抓取", "资源搜索", "下载"]
    assert widget.stack.currentWidget().title.text() == "资源搜索"


def test_navigation_keyboard_focus_and_fixed_rail(shell, app):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    widget, capture, downloads, calls = shell
    navigation_geometry = widget.navigation.geometry()
    widget.activateWindow()
    capture.setFocus()
    QTest.keyClick(capture, Qt.Key_3, Qt.AltModifier)
    app.processEvents()
    assert widget.current_workspace == "downloads" and downloads.hasFocus()
    button = widget.nav_buttons["downloads"]
    button.setFocus()
    QTest.keyClick(button, Qt.Key_Up)
    app.processEvents()
    assert widget.current_workspace == "resources"
    assert widget.nav_buttons["resources"].hasFocus()
    assert len(calls) == 1
    QTest.keyClick(widget.nav_buttons["resources"], Qt.Key_Home)
    app.processEvents()
    assert widget.current_workspace == "capture"
    assert widget.navigation.geometry() == navigation_geometry
    assert widget.nav_buttons["capture"].hasFocus()
    assert sum(b.isChecked() for b in widget.nav_buttons.values()) == 1


def test_invalid_or_failed_factory_does_not_replace_page(shell, app):
    widget, capture, downloads, calls = shell
    with pytest.raises(ValueError):
        widget.set_workspace("settings")
    original = widget.stack.currentWidget()
    def broken(parent):
        raise RuntimeError("local test failure")
    widget._resource_factory = broken
    with pytest.raises(RuntimeError, match="local test failure"):
        widget.set_workspace("resources")
    assert widget.current_workspace == "capture" and widget.stack.currentWidget() is original
    assert widget.resource_widget is None and widget.nav_buttons["capture"].isChecked()
    failures = []
    widget.workspace_failed.connect(failures.append)
    widget.nav_buttons["resources"].click()
    assert failures and "资源搜索未能打开" in failures[-1]
    assert widget.nav_buttons["capture"].isChecked() and widget.stack.currentWidget() is original
    widget._resource_factory = lambda parent: None
    with pytest.raises(TypeError, match="QWidget"):
        widget.set_workspace("resources")
    assert widget.resource_widget is None
    widget._resource_factory = _resource
    assert widget.set_workspace("resources") is widget.resource_widget


def test_offscreen_and_reduced_motion_never_animate_table_updates(shell, app):
    from PySide6.QtCore import QAbstractAnimation
    from PySide6.QtWidgets import QTableWidgetItem
    from cozone.gui.workspace_shell import TRANSITION_MS

    widget, capture, downloads, calls = shell
    assert TRANSITION_MS == 140
    widget.set_workspace("downloads")
    assert not widget._can_animate()
    assert not widget.navigation_motion_active
    assert widget._frame_token is None
    downloads.setRowCount(300)
    for row in range(300):
        downloads.setItem(row, 0, QTableWidgetItem(str(row)))
    app.processEvents()
    assert len(widget.findChildren(QAbstractAnimation)) == 0
    assert not widget.navigation_motion_active
    assert widget._frame_token is None
    widget.set_animations_enabled(False)
    widget.set_workspace("capture")
    assert not widget.navigation_motion_active
    widget.hide()
    assert not widget.navigation_motion_active


def test_shutdown_is_lazy_and_idempotent(shell):
    widget, capture, downloads, calls = shell
    widget.shutdown()
    assert calls == [] and widget.resource_widget is None
    widget.shutdown()
    with pytest.raises(RuntimeError, match="shut down"):
        widget.set_workspace("resources")


def test_only_created_resource_is_shutdown_once(shell):
    widget, capture, downloads, calls = shell
    resource = widget.set_workspace("resources")
    widget.hide()  # closing to tray must not shut down a live search
    assert resource.shutdown_count == 0
    widget.shutdown()
    widget.shutdown()
    assert resource.shutdown_count == 1 and len(calls) == 1


@pytest.fixture
def win(app, fresh_appdata, og_tmp, monkeypatch):
    from PySide6.QtCore import QTimer
    from cozone.core.settings import Settings
    from cozone.gui.main_window import MainWindow

    calls = []
    def factory(self, parent):
        calls.append(parent)
        return _resource(parent)
    monkeypatch.setattr(MainWindow, "_create_resource_search_widget", factory)
    settings = Settings.load()
    settings.out_dir = str(og_tmp / "downloads")
    settings.restore_tasks = settings.check_updates = settings.watch_clipboard = False
    settings.auto_update_kernel = False
    settings.onboarding_state = "done"
    settings.max_tasks = 0
    window = MainWindow(settings)
    window._set_paused(True)
    window.show()
    app.processEvents()
    window.resize(720, 480)
    app.processEvents()
    yield window, calls
    window.hide()
    window.workspace_shell.shutdown()
    window._shutdown()
    for timer in window.findChildren(QTimer):
        timer.stop()
    app.processEvents()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_main_layout_720_preserves_objects_toolbar_notices_and_options(win, app, scheme):
    from PySide6.QtCore import QPoint, Qt
    from cozone.gui import theme

    window, calls = win
    theme.apply(scheme)
    app.processEvents()
    names = ("input", "options_btn", "options_flyout", "cb_img", "cb_vid", "model", "proxy", "table", "split",
             "search", "filter_status", "filter_platform", "filter_source", "status_chips", "platform_chips", "log")
    originals = {name: getattr(window, name) for name in names}
    assert window.workspace_shell.current_workspace == "capture" and calls == []
    assert window.width() == 720 and window.height() == 480
    assert window.input.isVisible() and not window.table.isVisible()
    assert window.toolbar.isVisible() and window.statusBar().isVisible()
    assert window.workspace_shell.pages["capture"].scroll.horizontalScrollBar().maximum() == 0
    # The primary action remains inside the capture viewport on the small window.
    viewport = window.capture_scroll.viewport()
    point = window.go_btn.mapTo(viewport, QPoint(0, 0))
    assert viewport.rect().contains(point)
    assert viewport.rect().contains(point + QPoint(window.go_btn.width() - 1, window.go_btn.height() - 1))
    window._toggle_options()
    assert window.options_flyout.isVisible()
    window.cb_img.setChecked(not window.cb_img.isChecked())
    option = window.cb_img.isChecked()
    window.set_workspace("resources")
    assert len(calls) == 1 and not window.options_flyout.isVisible()
    window.set_workspace("downloads", focus=True)
    app.processEvents()
    assert window.table.isVisible() and not window.input.isVisible()
    assert window.body_scroll.horizontalScrollBar().maximum() == 0
    assert window.body_scroll.widget().isAncestorOf(window.log)
    assert window.table.model() is window.proxy and window.proxy.sourceModel() is window.model
    window.notify("工作区共用通知", timeout_ms=3000)
    assert window.notices.isVisible()
    assert not window.workspace_shell.isAncestorOf(window.notices)
    window.search.setText("retained filter")
    window._apply_search()
    window.set_workspace("capture", focus=True)
    window.set_workspace("downloads")
    assert window.search.text() == "retained filter" and window.cb_img.isChecked() is option
    assert all(getattr(window, name) is obj for name, obj in originals.items())
    assert window.input_shortcut in window.actions()
    assert window.input_shortcut.shortcutContext() == Qt.WindowShortcut
    assert not window.input_shortcut.isEnabled()
    window.set_workspace("capture")
    assert window.input_shortcut.isEnabled()
    assert not window._anim_timer.isActive()


def test_old_actions_route_to_visible_original_widgets(win, app, monkeypatch):
    from PySide6.QtGui import QGuiApplication

    window, calls = win
    window.set_workspace("resources")
    QGuiApplication.clipboard().setText("https://x.com/alice/status/123")
    window._paste()
    app.processEvents()
    assert window.workspace_shell.current_workspace == "capture"
    assert "https://x.com/alice/status/123" in window.input.toPlainText()
    window._show_attention()
    assert window.workspace_shell.current_workspace == "downloads"
    window.set_workspace("resources")
    window._select_all()
    assert window.workspace_shell.current_workspace == "downloads"
    window._show_input_help()
    assert window.workspace_shell.current_workspace == "capture"
    assert len(calls) == 1


@pytest.mark.parametrize("workspace", ["capture", "resources"])
def test_explicit_log_open_routes_to_the_visible_drawer_and_focuses_it(win, app, workspace):
    window, _calls = win
    window.activateWindow()
    window.set_workspace(workspace, focus=True)
    app.processEvents()
    assert window.workspace_shell.current_workspace == workspace
    assert not window.log.isVisible()

    window._set_log_open(True)
    app.processEvents()

    assert window.workspace_shell.current_workspace == "downloads"
    assert window._log_open and window.log.isVisible()
    assert not window.log.visibleRegion().isEmpty()
    assert window.log.hasFocus()


def test_restoring_open_log_state_keeps_capture_and_its_focus(win, app):
    window, _calls = win
    window.activateWindow()
    window.set_workspace("capture", focus=True)
    app.processEvents()
    assert window.input.hasFocus()

    window._set_log_open(True, save=False)
    app.processEvents()

    assert window._log_open and not window.log.isHidden()
    assert window.workspace_shell.current_workspace == "capture"
    assert window.input.hasFocus() and not window.log.hasFocus()
    assert not window.log.isVisible()
