"""A live receipt refresh must not interrupt reading or selecting an unchanged row's long details."""
import copy
import os
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from cozone.gui.subscription_update_dialog import SubscriptionUpdateDialog
from tests import qt_helpers


@pytest.fixture(scope='module', autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def no_external_actions(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError('receipt refresh tests may not invoke processes, Shell or file handlers')
    monkeypatch.setattr('subprocess.Popen', forbidden)
    monkeypatch.setattr('PySide6.QtGui.QDesktopServices.openUrl', forbidden)
    monkeypatch.setattr(os, 'startfile', forbidden, raising=False)
    monkeypatch.setattr(os, 'system', forbidden)


def pump(predicate=lambda: True, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(.002)
    return bool(predicate())


def receipt():
    return dict(operation_id='owned-refresh-operation', source_label='选中的订阅', phase='preparing',
                can_submit=False, persistence_message='', can_retry_save=False,
                rows=(dict(token='reading-row', name='正在阅读的订阅', url='https://x.com/ReadingRefresh',
                           content='仅图片 · 全部作品', state_label='正在准备站点',
                           reason='\n'.join(f'第 {index:04d} 行：保留原始说明、大小写 Token=AbC，不应被后台刷新打断。'
                                            for index in range(500)),
                           task_id='', can_open_task=False),
                      dict(token='other-row', name='另一订阅', url='https://x.com/OtherRefresh',
                           content='仅视频 · 最多 10 条', state_label='正在准备站点',
                           reason='另一个站点仍在准备。', task_id='', can_open_task=False)))


def reading_state(dialog):
    cursor = dialog.details.textCursor()
    return dict(position=cursor.position(), anchor=cursor.anchor(), selection=cursor.selectedText(),
                vertical=dialog.details.verticalScrollBar().value(),
                horizontal=dialog.details.horizontalScrollBar().value(),
                current_row=dialog.table.currentRow(), focused=QApplication.focusWidget() is dialog.details)


@pytest.mark.parametrize('other_row_changes', [False, True], ids=['same-view', 'another-row-completes'])
def test_refresh_preserves_current_details_cursor_selection_scroll_and_focus(other_row_changes):
    dialog = SubscriptionUpdateDialog()
    original = receipt()
    dialog.set_view(original)
    dialog.resize(720, 480)
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    handle = None
    try:
        assert pump(lambda: QApplication.activeWindow() is dialog)
        handle = dialog.windowHandle()
        assert handle is not None and isValid(handle)
        dialog.details.setFocus(Qt.TabFocusReason)
        assert pump(lambda: QApplication.focusWidget() is dialog.details)
        QTest.keyClick(dialog.details, Qt.Key_End, Qt.ControlModifier)
        assert pump(lambda: dialog.details.textCursor().atEnd())
        QTest.keyClick(dialog.details, Qt.Key_Home, Qt.ShiftModifier)
        assert dialog.details.textCursor().hasSelection()
        assert dialog.details.verticalScrollBar().maximum() > 0
        # A user can scroll away from the selected text while continuing to inspect/copy the original selection.
        bar = dialog.details.verticalScrollBar()
        bar.setValue(max(1, bar.maximum() // 2))
        pump()
        before = reading_state(dialog)
        assert before['position'] > 0 and before['anchor'] > 0 and before['selection']
        assert before['vertical'] > 0 and before['focused'] and before['current_row'] == 0

        refreshed = copy.deepcopy(original)
        if other_row_changes:
            refreshed['rows'][1].update(state_label='已加入任务', reason='另一项已创建任务。',
                                        task_id='owned-other-task', can_open_task=True)
        # Exercise the real same-op view application used on each controller tick, without replacing Qt widgets.
        dialog.set_view(refreshed)
        pump()
        assert reading_state(dialog) == before
        assert dialog.details.toPlainText().endswith(original['rows'][0]['reason'])
        if other_row_changes:
            assert dialog.table.item(1, 3).text() == '已加入任务'
            assert dialog.table.item(1, 4).text() == '另一项已创建任务。'
    finally:
        if handle is not None and isValid(handle):
            QTest.keyRelease(handle, Qt.Key_Control, Qt.NoModifier)
            QTest.keyRelease(handle, Qt.Key_Shift, Qt.NoModifier)
        if isValid(dialog):
            dialog.close()


@pytest.mark.parametrize('transition', ['select-another-row', 'current-text-changes', 'new-operation-same-text'])
def test_receipt_scope_or_current_text_change_still_replaces_details(transition):
    dialog = SubscriptionUpdateDialog()
    original = receipt()
    dialog.set_view(original)
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    handle = None
    try:
        assert pump(lambda: QApplication.activeWindow() is dialog)
        handle = dialog.windowHandle()
        assert handle is not None and isValid(handle)
        dialog.details.setFocus(Qt.TabFocusReason)
        assert pump(lambda: QApplication.focusWidget() is dialog.details)
        QTest.keyClick(dialog.details, Qt.Key_End, Qt.ControlModifier)
        assert pump(lambda: dialog.details.textCursor().atEnd())
        QTest.keyClick(dialog.details, Qt.Key_Home, Qt.ShiftModifier)
        assert dialog.details.textCursor().hasSelection()
        before = dialog.details.toPlainText()

        if transition == 'select-another-row':
            dialog.table.setCurrentCell(1, 0)
            assert 'https://x.com/OtherRefresh' in dialog.details.toPlainText()
            assert dialog.details.toPlainText().endswith(original['rows'][1]['reason'])
            assert 'https://x.com/ReadingRefresh' not in dialog.details.toPlainText()
        elif transition == 'current-text-changes':
            changed = copy.deepcopy(original)
            changed['rows'][0].update(reason='当前行已有新的真实结果。', state_label='已加入任务')
            dialog.set_view(changed)
            assert dialog.details.toPlainText().endswith('当前行已有新的真实结果。')
            assert '结果：已加入任务' in dialog.details.toPlainText()
            assert dialog.details.toPlainText() != before
        else:
            changed = copy.deepcopy(original)
            changed['operation_id'] = 'another-owned-operation'
            # Opaque row tokens can collide in a fake DTO: the operation identity still bounds the document.
            dialog.set_view(changed)
            assert dialog.details.toPlainText() == before
        assert dialog.details.textCursor().atStart()
        assert not dialog.details.textCursor().hasSelection()
    finally:
        if handle is not None and isValid(handle):
            QTest.keyRelease(handle, Qt.Key_Control, Qt.NoModifier)
            QTest.keyRelease(handle, Qt.Key_Shift, Qt.NoModifier)
        if isValid(dialog):
            dialog.close()


@pytest.mark.parametrize('other_row_changes', [False, True], ids=['same-table', 'another-table-row-completes'])
def test_same_operation_long_table_refresh_preserves_current_column_selection_and_scroll(other_row_changes):
    original = receipt()
    original['rows'] = tuple(dict(token=f'owned-table-row-{index}', name=f'订阅 {index:03d}',
                                 url=f'https://x.com/TableRefresh{index:03d}?Token=MixedCase',
                                 content='图片和视频 · 全部作品 · 保存文案', state_label='正在准备站点',
                                 reason=f'第 {index:03d} 项仍在后台准备，尚未创建任务。',
                                 task_id='', can_open_task=False) for index in range(120))
    dialog = SubscriptionUpdateDialog()
    dialog.set_view(original)
    dialog.resize(720, 480)
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    try:
        assert pump(lambda: QApplication.activeWindow() is dialog)
        table = dialog.table
        table.setCurrentCell(2, 2)
        table.setFocus(Qt.TabFocusReason)
        assert pump(lambda: QApplication.focusWidget() is table)
        assert table.currentRow() == 2 and table.currentColumn() == 2
        vertical, horizontal = table.verticalScrollBar(), table.horizontalScrollBar()
        assert vertical.maximum() > 0 and horizontal.maximum() > 0
        vertical.setValue(max(1, vertical.maximum() // 2))
        horizontal.setValue(horizontal.maximum())
        pump()

        def state():
            return dict(row=table.currentRow(), column=table.currentColumn(),
                        selection=tuple(sorted((index.row(), index.column()) for index in table.selectedIndexes())),
                        vertical=vertical.value(), horizontal=horizontal.value(),
                        focused=QApplication.focusWidget() is table)

        before = state()
        assert before['column'] == 2 and before['selection']
        assert before['vertical'] > 0 and before['horizontal'] > 0 and before['focused']
        original_items = tuple(tuple(table.item(row, column) for column in range(table.columnCount()))
                               for row in range(table.rowCount()))
        updated = copy.deepcopy(original)
        if other_row_changes:
            updated['rows'][100].update(state_label='已加入任务', reason='第 100 项已经创建任务。',
                                        task_id='owned-table-task-100', can_open_task=True)
        dialog.set_view(updated)
        pump()
        assert state() == before
        assert all(table.item(row, column) is item for row, values in enumerate(original_items)
                   for column, item in enumerate(values))
        if other_row_changes:
            assert table.item(100, 3).text() == '已加入任务'
            assert table.item(100, 4).text() == '第 100 项已经创建任务。'
    finally:
        if isValid(dialog):
            dialog.close()
