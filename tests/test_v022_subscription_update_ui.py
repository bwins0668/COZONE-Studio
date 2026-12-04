"""Callback-only update UI, literal receipt text and optional visual evidence; no real processes or Shell."""
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from shiboken6 import isValid
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cozone.core.subscriptions import SubscriptionStore
from cozone.gui import theme
from cozone.gui.subscription_update_dialog import SubscriptionUpdateDialog
from cozone.gui.subscriptions_dialog import SubscriptionsDialog
from tests import qt_helpers


@pytest.fixture(scope='module', autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def no_external_actions(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError('subscription UI tests may not launch processes, Shell or file handlers')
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


@pytest.fixture
def store(og_tmp):
    result = SubscriptionStore(og_tmp / 'owned-subscriptions.json')
    for url, name in [('https://x.com/AlphaScope', '甲订阅'), ('https://x.com/BetaScope', '乙订阅')]:
        sub, added = result.add(url, name)
        assert added
    return result


def view(phase='preview', *, attributes=False):
    rows = [dict(token='opaque-row-a', name='<b>原文名称</b>', url='https://x.com/AlphaScope?Token=MixedCase',
                 content='仅图片 · 原画 · 最多 12 条 · 存文案', state_label='等待登录',
                 reason='<img src=x> 原样说明\n' + '完整原因。' * 60,
                 task_id='opaque-task-a', can_open_task=True),
            dict(token='opaque-row-b', name='乙订阅', url='https://x.com/BetaScope', content='图片和视频 · 全部',
                 state_label='正在准备路由', reason='尚未创建任务', task_id='', can_open_task=False)]
    data = dict(operation_id='opaque-operation-a', source_label='选中的 2 个订阅', phase=phase, rows=rows,
                can_submit=phase == 'preview', persistence_message='', can_retry_save=False)
    if attributes:
        data['rows'] = tuple(SimpleNamespace(**row) for row in rows)
        return SimpleNamespace(**data)
    return data


def test_legacy_constructor_hides_optional_controls_and_direct_update_stays_direct(store):
    calls = []
    dialog = SubscriptionsDialog(store, lambda subs: calls.append(tuple(subs)) or (len(subs), 0))
    try:
        dialog.show()
        pump()
        assert dialog.update_receipt_row.isHidden()
        assert dialog.btn_check_update.isHidden() and dialog.btn_update_details.isHidden()
        dialog._update(list(store.items))
        assert calls == [tuple(store.items)]
        assert dialog.status.text() == '已加入 2 个更新任务'
    finally:
        dialog.close()


def test_checks_freeze_selected_visible_and_all_in_existing_table_order(store):
    calls = []
    dialog = SubscriptionsDialog(store, lambda subs: (0, 0),
                                 on_check_update=lambda subs, source: calls.append((tuple(subs), source)))
    try:
        dialog.show()
        pump()
        dialog.table.clearSelection()
        shown = tuple(dialog.visible_subscriptions())
        dialog.btn_check_update.click()
        assert calls[-1] == (shown, 'visible')
        dialog.table.selectRow(1)
        selected = tuple(dialog._selected())
        dialog.btn_check_update.click()
        assert calls[-1] == (selected, 'selected')
        dialog.table.clearSelection()
        dialog.search.setText('甲订阅')
        pump()
        shown = tuple(dialog.visible_subscriptions())
        assert len(shown) == 1
        dialog.btn_check_update.click()
        assert calls[-1] == (shown, 'visible')
        dialog._check_every.trigger()
        assert calls[-1] == (tuple(store.items), 'all')
        assert len(calls) == 4
    finally:
        dialog.close()


def test_pending_write_refresh_and_retry_are_separate_from_run_recording(store):
    state = dict(pending=2, message='<b>结果待写入磁盘</b>', can_retry=True)
    calls = []
    def retry():
        calls.append('save-only')
        state.update(pending=0, message='', can_retry=False)
    dialog = SubscriptionsDialog(store, lambda subs: (0, 0), on_retry_save=retry,
                                 persistence_status=lambda: dict(state),
                                 on_update_details=lambda: calls.append('details'))
    try:
        dialog.show()
        pump()
        assert dialog.write_status.isVisible() and '未保存' in dialog.write_status.text()
        assert '<b>结果待写入磁盘</b>' in dialog.write_status.text()
        assert dialog.write_status.textFormat() == Qt.PlainText
        assert dialog.btn_retry_save.isVisible() and dialog.btn_retry_save.isEnabled()
        dialog.btn_update_details.click()
        dialog.btn_retry_save.click()
        assert calls == ['details', 'save-only']
        assert dialog.write_status.isHidden() and dialog.btn_retry_save.isHidden()
        state.update(pending=1, message='新结果未保存', can_retry=True)
        store.read_only = True
        dialog.refresh()
        assert dialog.write_status.isVisible() and not dialog.btn_retry_save.isEnabled()
    finally:
        dialog.close()


@pytest.mark.parametrize('attributes', [False, True])
def test_receipt_keeps_literal_full_details_and_routes_only_opaque_callback_identity(attributes):
    calls = []
    dialog = SubscriptionUpdateDialog(on_task=lambda *args: calls.append(args))
    current = view('complete', attributes=attributes)
    try:
        dialog.set_view(current)
        dialog.show()
        pump()
        text = dialog.details.toPlainText()
        assert '<b>原文名称</b>' in text and 'Token=MixedCase' in text
        assert '完整原因。' * 60 in text
        assert 'opaque-' not in text
        dialog.task_button.click()
        assert calls == [('opaque-operation-a', 'opaque-row-a')]
        dialog.table.setCurrentCell(1, 0)
        assert not dialog.task_button.isEnabled()
        dialog.copy_button.click()
        copied = QApplication.clipboard().text()
        assert 'Token=MixedCase' in copied and 'https://x.com/BetaScope' in copied
        assert '<img src=x>' in copied and 'opaque-' not in copied
        assert dialog.scope_label.textFormat() == dialog.phase_label.textFormat() == Qt.PlainText
    finally:
        dialog.close()


@pytest.mark.parametrize('action', ['close', 'escape', 'cancel'])
def test_unsubmitted_preview_cancels_once_on_each_close_path(action):
    cancelled = []
    dialog = SubscriptionUpdateDialog(on_cancel=cancelled.append)
    dialog.set_view(view())
    dialog.show()
    pump()
    if action == 'cancel':
        dialog.cancel_button.click()
        dialog.close()
    elif action == 'escape':
        QTest.keyClick(dialog, Qt.Key_Escape)
    else:
        dialog.close()
    assert cancelled == ['opaque-operation-a']


def test_submit_is_single_shot_and_closing_submitted_view_does_not_cancel_operation():
    submitted, cancelled = [], []
    dialog = SubscriptionUpdateDialog(on_submit=submitted.append, on_cancel=cancelled.append)
    dialog.set_view(view())
    dialog.show()
    pump()
    dialog.submit_button.click()
    dialog.submit_button.click()
    assert submitted == ['opaque-operation-a']
    # Even before the owner posts the next view, closing is not a cancellation of submitted work.
    dialog.close()
    assert cancelled == []


def test_preparing_cancel_keeps_created_task_row_and_closed_submitted_receipt_is_passive():
    cancelled = []
    dialog = SubscriptionUpdateDialog(on_cancel=cancelled.append)
    dialog.set_view(view('preparing'))
    dialog.show()
    pump()
    assert '不会撤销' in dialog.cancel_hint.text()
    dialog.cancel_button.click()
    assert cancelled == ['opaque-operation-a']
    assert dialog.table.rowCount() == 2 and dialog.table.item(0, 0).text() == '<b>原文名称</b>'
    dialog.close()
    assert cancelled == ['opaque-operation-a']
    passive = SubscriptionUpdateDialog(on_cancel=cancelled.append)
    passive.set_view(view('preparing'))
    passive.close()
    assert cancelled == ['opaque-operation-a']


@pytest.mark.parametrize('appearance', ['light', 'dark'])
@pytest.mark.parametrize('width', [720, 420])
def test_receipt_buttons_and_keyboard_fit_with_optional_visual_evidence(og_tmp, appearance, width):
    theme.bootstrap(theme=appearance)
    calls = []
    dialog = SubscriptionUpdateDialog(on_submit=lambda operation: calls.append(('submit', operation)),
                                      on_cancel=lambda operation: calls.append(('cancel', operation)),
                                      on_task=lambda *args: calls.append(('task', args)),
                                      on_retry_save=lambda: calls.append(('save',)))
    data = view()
    data.update(persistence_message='本次结果未保存；重启后仍显示上次保存结果。', can_retry_save=True)
    dialog.set_view(data)
    dialog.resize(width, 480)
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    handle = None
    try:
        assert pump(lambda: QApplication.activeWindow() is dialog)
        handle = dialog.windowHandle()
        assert handle is not None and isValid(handle)
        assert (dialog.width(), dialog.height()) == (width, 480)
        for button in (dialog.submit_button, dialog.cancel_button, dialog.copy_button,
                       dialog.task_button, dialog.retry_button, dialog.close_button):
            assert button.isVisible() and button.visibleRegion().boundingRect() == button.rect()
            origin = button.mapTo(dialog, QPoint(0, 0))
            assert dialog.rect().contains(QRect(origin, button.size()))
            assert button.accessibleName()
        dialog.details.setFocus(Qt.TabFocusReason)
        assert pump(lambda: QApplication.focusWidget() is dialog.details)
        assert dialog.details.textInteractionFlags() & Qt.TextSelectableByKeyboard
        QTest.keyClick(dialog.details, Qt.Key_End, Qt.ControlModifier)
        assert pump(lambda: dialog.details.textCursor().atEnd())
        assert dialog.details.viewport().rect().intersects(dialog.details.cursorRect())
        QTest.keyClick(dialog.details, Qt.Key_Tab)
        assert pump(lambda: QApplication.focusWidget() is not dialog.details)
        assert calls == []
        destination = os.environ.get('OG_V022_EVIDENCE_DIR')
        if destination:
            folder = Path(destination)
            folder.mkdir(parents=True, exist_ok=True)
            assert dialog.grab().save(str(folder / f'v022-{appearance}-{width}-dpr{dialog.devicePixelRatioF():g}.png'))
    finally:
        if handle is not None and isValid(handle):
            QTest.keyRelease(handle, Qt.Key_Control, Qt.NoModifier)
        if isValid(dialog):
            QTest.keyClick(dialog, Qt.Key_Escape)
    assert pump(lambda: not isValid(dialog) or not dialog.isVisible())
    assert calls == [('cancel', 'opaque-operation-a')]
