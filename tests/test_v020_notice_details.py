"""Long notices retain readable text and fixed actions through keyboard-accessible details."""
import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cozone.gui.notice_bar import NoticeBar
from tests import qt_helpers


@pytest.fixture
def bar(request):
    qt_helpers.qapp(request)
    widget = NoticeBar()
    widget.resize(680, 42)
    yield widget
    details = getattr(widget, '_details_dialog', None)
    if details is not None:
        details.close()
    widget.close()
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def pump():
    QApplication.processEvents()


def test_elided_notice_has_a_visible_expansion_and_preserves_literal_full_text(bar):
    text = '<b>不是HTML</b> ' + '本轮等待与失败结果，' * 80 + '全文末尾 END'
    bar.push(text)
    pump()
    assert bar.width() <= 680
    assert bar.details_button.isVisible()
    dialog = bar.show_details()
    pump()
    assert dialog.full_text == text and dialog.text.toPlainText() == text
    assert dialog.text.isReadOnly() and dialog.height() <= 440
    dialog.text.setFocus()
    try:
        QTest.keyClick(dialog.text, Qt.Key_End, Qt.ControlModifier)
        assert dialog.text.verticalScrollBar().value() == dialog.text.verticalScrollBar().maximum()
        assert dialog.text.toPlainText().endswith('全文末尾 END')
    finally:
        QTest.keyRelease(dialog.windowHandle(), Qt.Key_Control, Qt.NoModifier)
    assert QApplication.keyboardModifiers() == Qt.NoModifier


def test_open_details_keeps_old_actions_when_a_new_notice_arrives(bar):
    calls = []
    bar.push('旧本次结果' * 90, actions=[('只看旧本次问题', lambda: calls.append('old'))])
    dialog = bar.show_details()
    pump()
    before = dialog.full_text
    bar.push('新本次结果', actions=[('只看新问题', lambda: calls.append('new'))])
    pump()
    assert not calls and dialog.full_text == before
    assert dialog.action_labels[0].text() == '只看旧本次问题'
    dialog.action_buttons[0].click()
    assert calls == ['old']


def test_oversize_actions_collapse_into_reachable_details_without_widening_window(bar):
    calls = []
    names = [f'操作{i}：' + '这是一段需要完整读出的说明' * 12 for i in range(3)]
    bar.push('需要处理的结果', actions=[(name, lambda i=i: calls.append(i)) for i, name in enumerate(names)])
    pump()
    assert bar.width() <= 680 and bar.details_button.isVisible()
    assert not bar.actions_box.isVisible()
    dialog = bar.show_details()
    pump()
    assert dialog.width() <= 760 and dialog.height() <= 440
    assert [label.text() for label in dialog.action_labels] == names
    for button in dialog.action_buttons:
        button.setFocus()
        pump()
        assert button.visibleRegion().boundingRect() == button.rect()
    assert not calls
    dialog.action_buttons[-1].click()
    assert calls == [2]


def test_large_text_is_bounded_for_rendering_but_copy_keeps_the_complete_snapshot(bar):
    text = '很长的通知\n' * 20000 + '完整原文尾部'
    bar.push(text)
    dialog = bar.show_details()
    pump()
    assert len(dialog.text.toPlainText()) <= 64000
    assert dialog.full_text == text and dialog.truncation.isVisible()
    dialog.copy_button.click()
    assert QApplication.clipboard().text() == text


def test_tab_reaches_all_snapshot_actions_and_escape_never_executes_them(bar):
    calls = []
    bar.push('本次结果' * 90, actions=[('本次问题', lambda: calls.append(1)), ('保存位置', lambda: calls.append(2))])
    dialog = bar.show_details()
    pump()
    dialog.text.setFocus()
    for expected in [dialog.copy_button, *dialog.action_buttons, dialog.close_button]:
        QTest.keyClick(QApplication.focusWidget(), Qt.Key_Tab)
        assert QApplication.focusWidget() is expected
    QTest.keyClick(QApplication.focusWidget(), Qt.Key_Escape)
    assert not calls and not dialog.isVisible()
