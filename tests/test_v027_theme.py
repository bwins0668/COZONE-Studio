"""Rendered contrast and static style lifecycle for the v0.27 native theme."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QPalette, QStandardItemModel
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (QApplication, QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QSpinBox, QStyle, QStyleOptionButton, QTableView, QToolButton)

from cozone.gui import theme as T
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def pump():
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_busy_phase_uses_fine_presentation_clock_and_preserves_explicit_time(monkeypatch):
    # A 240 Hz frame can advance while Windows' coarse monotonic clock has not.
    # Replace this module's clock binding, not the process-wide time functions.
    ticks = iter((0.004, 0.008))
    monkeypatch.setattr(T, "time", SimpleNamespace(monotonic=lambda: 0.0,
                                                 perf_counter=lambda: next(ticks)))
    first, second = T.busy_phase(), T.busy_phase()
    assert second > first
    assert second - first == pytest.approx(0.004 / T.BUSY_PERIOD)
    # The default clock is exhausted; a supplied fixture time must not read it.
    assert T.busy_phase(0.0) == 0.0
    assert T.busy_phase(T.BUSY_PERIOD * 3.5) == pytest.approx(0.5)


@pytest.mark.parametrize("scheme", T.THEMES)
@pytest.mark.parametrize("button_class", (QPushButton, QToolButton))
def test_rendered_primary_hover_preserves_readable_label(scheme, button_class):
    T.apply(scheme)
    host = QFrame()
    layout = QHBoxLayout(host)
    button = button_class()
    button.setText("保存选中媒体")
    button.setMinimumSize(190, 36)
    T.set_tier(button, "primary")
    layout.addWidget(button)
    host.show()
    pump()
    try:
        QTest.mouseMove(button, button.rect().center())
        pump()
        assert button.underMouse()
        rendered = button.grab().toImage()
        dpr = rendered.devicePixelRatio()
        background = rendered.pixelColor(round(12 * dpr), round(12 * dpr))
        foreground = button.palette().color(QPalette.ButtonText)
        assert T.contrast(foreground, background) >= 4.5, (scheme, foreground.name(), background.name())
        # The hover remains a filled primary action, rather than an accidental transparent rule.
        assert background != T.token("surface", scheme)
    finally:
        host.close()
        host.deleteLater()
        pump()


@pytest.mark.parametrize("scheme", T.THEMES)
def test_disabled_primary_tool_button_keeps_disabled_visual_state(scheme):
    T.apply(scheme)
    button = QToolButton()
    button.setText("分析中")
    T.set_tier(button, "primary")
    button.setEnabled(False)
    button.show()
    pump()
    try:
        assert button.palette().color(QPalette.Disabled, QPalette.ButtonText) == T.token("disabled", scheme)
    finally:
        button.close()
        button.deleteLater()
        pump()


@pytest.mark.parametrize("scheme", T.THEMES)
@pytest.mark.parametrize("in_table", (False, True))
def test_primary_focus_does_not_move_label_or_resize_control(scheme, in_table):
    T.apply(scheme)
    host = QFrame()
    layout = QHBoxLayout(host)
    primary, other = QPushButton("保存选中媒体"), QLineEdit()
    T.set_tier(primary, "primary")
    if in_table:
        table = QTableView()
        model = QStandardItemModel(1, 1, table)
        table.setModel(model)
        table.setIndexWidget(model.index(0, 0), primary)
        table.setRowHeight(0, 32)
        layout.addWidget(table)
    else:
        layout.addWidget(primary)
    layout.addWidget(other)
    host.show()
    pump()
    try:
        other.setFocus(Qt.OtherFocusReason)
        pump()
        size = primary.sizeHint()
        option = QStyleOptionButton()
        option.initFrom(primary)
        contents = primary.style().subElementRect(QStyle.SE_PushButtonContents, option, primary)
        primary.setFocus(Qt.TabFocusReason)
        pump()
        assert primary.hasFocus()
        assert primary.sizeHint() == size
        option.initFrom(primary)
        assert primary.style().subElementRect(QStyle.SE_PushButtonContents, option, primary) == contents
    finally:
        host.close()
        host.deleteLater()
        pump()


@pytest.mark.parametrize("scheme", T.THEMES)
def test_primary_tool_button_keyboard_focus_is_visible_without_resizing(scheme):
    T.apply(scheme)
    host = QFrame()
    layout = QHBoxLayout(host)
    primary, other = QToolButton(), QLineEdit()
    primary.setText("保存选中媒体")
    T.set_tier(primary, "primary")
    layout.addWidget(primary)
    layout.addWidget(other)
    host.show()
    pump()
    try:
        QTest.mouseMove(other, other.rect().center())
        other.setFocus(Qt.OtherFocusReason)
        pump()
        assert not primary.hasFocus()
        size = primary.sizeHint()
        before = primary.grab().toImage()
        primary.setFocus(Qt.TabFocusReason)
        pump()
        assert primary.hasFocus()
        assert primary.sizeHint() == size
        assert primary.grab().toImage() != before, "keyboard focus must change the rendered button"
    finally:
        host.close()
        host.deleteLater()
        pump()


@pytest.mark.parametrize("scheme", T.THEMES)
def test_form_controls_keep_text_space_in_one_visual_height_band(scheme):
    T.apply(scheme)
    host = QFrame()
    layout = QHBoxLayout(host)
    controls = (QLineEdit("音频"), QComboBox(), QSpinBox(), QPushButton("分析"))
    controls[1].addItem("跟随屏幕")
    for control in controls:
        layout.addWidget(control)
    host.show()
    pump()
    try:
        heights = [control.sizeHint().height() for control in controls]
        assert max(heights) - min(heights) <= 4, heights
        assert all(control.height() >= control.fontMetrics().height() + 8 for control in controls)
    finally:
        host.close()
        host.deleteLater()
        pump()


def test_panel_and_text_roles_are_idempotent_and_do_not_reset_application_sheet(monkeypatch):
    app = QApplication.instance()
    global_resets = []
    monkeypatch.setattr(app, "setStyleSheet", lambda *_: global_resets.append(True))
    panel, label = QFrame(), QLabel("公开页面中实际观察到的音频")
    polishes = []
    original = T._repolish
    monkeypatch.setattr(T, "_repolish", lambda widget: (polishes.append(widget), original(widget))[-1])
    try:
        T.set_surface(panel)
        T.set_surface(panel)
        T.set_text_role(label, "title")
        T.set_text_role(label, "title")
        assert polishes == [panel, label]
        assert global_resets == []
        assert label.font().pointSizeF() == T.TYPE["title"]
    finally:
        panel.deleteLater()
        label.deleteLater()
        pump()
