"""Real MainWindow geometry, keyboard escape and painted status padding."""
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest

from tests import qt_helpers
from test_v019_experience_review import window as _window

window = _window


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def problems(window):
    window.show()
    window.activateWindow()
    window.input.setPlainText("https://x.com/example/status/123\nhttps://x.com/example/likes\nhttps://t.cn/fixture")
    window._preview_links()
    panel = window.input_experience
    panel.show_mode("analysis")
    panel.toggle.setChecked(True)
    if panel.help_button.isChecked():
        panel.help_button.click()
    panel.help_button.click()
    panel.table.selectRow(1)
    QTest.qWait(40)
    return panel


def test_expanded_problems_and_help_fit_actual_1000_by_480(window):
    panel = problems(window)
    window.resize(1000, 480)
    QTest.qWait(40)
    window.resize(1000, 480)
    QTest.qWait(20)
    assert window.width() == 1000 and window.height() == 480, (
        window.size(), window.minimumSizeHint(), window.centralWidget().minimumSizeHint())
    assert window.go_btn.isVisible() and not window.go_btn.visibleRegion().isEmpty()
    assert panel.path_edit.isVisible() and not panel.path_edit.visibleRegion().isEmpty()
    assert panel.toggle.isChecked() and not panel.coach.isHidden()


@pytest.mark.parametrize("size", [(1000, 480), (1280, 600)])
def test_tab_leaves_problem_table_and_reaches_visible_scoped_actions(window, size):
    panel = problems(window)
    window.resize(*size)
    QTest.qWait(30)
    panel.table.setFocus()
    QTest.qWait(10)
    assert panel.table.hasFocus()
    for button in (panel.edit, panel.remove, panel.copy):
        QTest.keyClick(window.focusWidget(), Qt.Key_Tab)
        QTest.qWait(10)
        assert button.hasFocus(), (window.focusWidget(), panel.table.currentIndex())
        assert not button.visibleRegion().isEmpty(), "focused action is clipped outside the scroll viewport"
    QTest.keyClick(panel.copy, Qt.Key_Backtab)
    assert panel.remove.hasFocus()
    QTest.keyClick(panel.remove, Qt.Key_Escape)
    QTest.qWait(20)
    assert window.input.hasFocus() and not window.input.visibleRegion().isEmpty()
    assert not panel.toggle.isChecked()


def test_status_first_painted_ink_has_four_logical_pixels_from_bar_edge(window):
    window.show()
    window.resize(1000, 600)
    window._update_status()
    QTest.qWait(30)
    label, bar = window.status_label, window.statusBar()
    original = bar.grab().toImage()
    dpr = original.devicePixelRatio()
    style = label.styleSheet()
    geometry = label.geometry()
    label.setStyleSheet("color: rgba(0,0,0,0);")
    muted = bar.grab().toImage()
    label.setStyleSheet(style)
    assert label.geometry() == geometry
    origin = label.mapTo(bar, QPoint(0, 0))
    xs = []
    for y in range(int(origin.y()*dpr), min(original.height(), int((origin.y()+label.height())*dpr))):
        for x in range(int(origin.x()*dpr), min(original.width(), int((origin.x()+label.width())*dpr))):
            a, b = original.pixelColor(x, y), muted.pixelColor(x, y)
            if max(abs(a.red()-b.red()), abs(a.green()-b.green()), abs(a.blue()-b.blue())) >= 3:
                xs.append(x)
    assert xs and min(xs)/dpr >= 4, min(xs)/dpr if xs else "no status ink"
