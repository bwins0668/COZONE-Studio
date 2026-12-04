"""Qt tooltip rich-text parsing must retain the same literal text as the cell, details and clipboard."""
import os

import pytest
from PySide6.QtGui import QTextDocument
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
        raise AssertionError('literal tooltip tests may not launch processes, Shell or file handlers')
    monkeypatch.setattr('subprocess.Popen', forbidden)
    monkeypatch.setattr('PySide6.QtGui.QDesktopServices.openUrl', forbidden)
    monkeypatch.setattr(os, 'startfile', forbidden, raising=False)
    monkeypatch.setattr(os, 'system', forbidden)


@pytest.mark.parametrize('field,column', [('name', 0), ('reason', 4)], ids=['literal-name', 'multiline-reason'])
def test_tooltip_rich_text_rendering_preserves_exact_raw_cell_details_and_copy(field, column):
    # No src attribute: the real Qt parser sees the img tag without any external image resource to fetch.
    row = dict(token='owned-literal-row', name='<b>字面名称</b><img> & 原始名称',
               url='https://x.com/LiteralTooltip?Token=MixedCase', content='图片和视频 · 全部作品',
               state_label='检查未完成', reason='<b>第一行原因</b> & 原始文本\n第二行 <img> 必须保留标签\n末行 & <原文>',
               task_id='', can_open_task=False)
    view = dict(operation_id='owned-literal-operation', source_label='选中的订阅', phase='complete', rows=(row,),
                can_submit=False, persistence_message='', can_retry_save=False)
    dialog = SubscriptionUpdateDialog()
    try:
        dialog.set_view(view)
        dialog.show()
        QApplication.processEvents()
        item = dialog.table.item(0, column)
        raw = row[field]
        assert item.text() == raw
        assert raw in dialog.details.toPlainText()
        dialog.copy_button.click()
        copied = QApplication.clipboard().text()
        assert row['name'] in copied and row['reason'] in copied
        assert row['url'] in copied and 'owned-literal-operation' not in copied

        # QToolTip supports Qt rich text. Exercise that actual parser rather than compare tooltip storage alone.
        rendered = QTextDocument()
        rendered.setHtml(item.toolTip())
        assert rendered.toPlainText() == raw
    finally:
        if isValid(dialog):
            dialog.close()
