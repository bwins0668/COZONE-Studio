"""480 logical-pixel screenshots and keyboard access; each DPR is launched in a fresh process."""
import json
import os
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cozone.gui import theme
from tests.test_v020_queue_ui import app, window as _window, pump, seed  # noqa: F401
from tests.test_v020_bulk_controls_ui import bulk as _bulk, select

window = _window
bulk = _bulk


def image(widget, destination):
    assert widget.grab().save(str(destination))
    return {'logical': [widget.width(), widget.height()], 'dpr': widget.devicePixelRatioF(),
            'minimum': [widget.minimumSizeHint().width(), widget.minimumSizeHint().height()]}


@pytest.mark.parametrize('appearance', ['light', 'dark'])
def test_short_window_controls_and_notice_tail_remain_readable_by_keyboard(window, og_tmp, appearance):
    theme.bootstrap(theme=appearance)
    window.queue_control_dialog.hide()
    window.resize(1000, 480)
    seed(window, 'visual-control')
    window._update_status()
    strip = window._queue_control_strip
    pump()
    destination = Path(os.environ.get('OG_V020_E2E_EVIDENCE_DIR', str(og_tmp)))
    destination.mkdir(parents=True, exist_ok=True)
    prefix = f'v020-{appearance}-dpr{window.devicePixelRatioF():g}'
    report = {'main': image(window, destination / (prefix + '-main.png'))}
    assert (window.width(), window.height()) == (1000, 480)
    assert window.body_scroll.horizontalScrollBar().maximum() == 0
    window.queue_control_btn.click()
    pump()
    panel = window.queue_control_dialog
    report['controls'] = image(panel, destination / (prefix + '-controls.png'))
    assert panel.width() <= 1000 and panel.height() <= 480
    viewport = panel
    for button in (strip.scope, strip.pause, strip.resume, strip.retry, strip.details):
        point = button.mapTo(viewport, QPoint(0, 0))
        assert point.x() >= 0 and point.x() + button.width() <= viewport.width()
    text = '<b>按普通文字显示</b> ' + '本轮结果与等待详情。\n' * 100 + '通知的完整尾部 END'
    actions = [(label, lambda: pytest.fail('Tab/Esc must not execute any action')) for label in
               ['查看本次需要处理的任务' * 18, '查看本次尚未完成的任务' * 18, '返回全部任务' * 18]]
    window.notices.push(text, actions=actions, timeout_ms=0)
    pump()
    assert window.notices.details_button.isVisible()
    dialog = window.notices.show_details()
    dialog.resize(720, 420)
    assert pump(lambda: QApplication.activeWindow() is dialog)
    dialog.text.setFocus()
    assert QApplication.focusWidget() is dialog.text
    handle = dialog.windowHandle()
    positions = []
    try:
        QTest.keyClick(QApplication.focusWidget(), Qt.Key_End, Qt.ControlModifier)
        positions.append(['key', dialog.text.verticalScrollBar().value(), dialog.text.verticalScrollBar().maximum()])
    finally:
        QTest.keyRelease(handle, Qt.Key_Control, Qt.NoModifier)
    positions.append(['release', dialog.text.verticalScrollBar().value(), dialog.text.verticalScrollBar().maximum()])
    pump()
    positions.append(['events', dialog.text.verticalScrollBar().value(), dialog.text.verticalScrollBar().maximum()])
    (destination / (prefix + '-keyboard-debug.json')).write_text(json.dumps(positions), 'utf-8')
    assert dialog.text.textCursor().atEnd()
    assert dialog.text.viewport().rect().contains(dialog.text.cursorRect())
    assert dialog.text.toPlainText().endswith('通知的完整尾部 END')
    for button in [dialog.copy_button, *dialog.action_buttons, dialog.close_button]:
        QTest.keyClick(QApplication.focusWidget(), Qt.Key_Tab)
        pump()
        assert dialog.focusWidget() is button
        if button is dialog.action_buttons[-1]:
            QTest.keyClick(button, Qt.Key_End)
            pump()
            bar = dialog.action_scroll.verticalScrollBar()
            assert bar.value() == bar.maximum()
            label = dialog.action_labels[-1]
            bottom = label.mapTo(dialog.action_scroll.viewport(), QPoint(0, label.height() - 1))
            assert 0 <= bottom.y() < dialog.action_scroll.viewport().height()
    report['details'] = image(dialog, destination / (prefix + '-notice-tail.png'))
    assert dialog.height() <= 480 and dialog.width() <= 1000
    assert dialog.close_button.isVisible() and dialog.action_buttons[-1].accessibleName()
    (destination / (prefix + '.json')).write_text(json.dumps(report, indent=2) + '\n', 'utf-8')
    QTest.keyClick(QApplication.focusWidget(), Qt.Key_Escape)
    pump()
    assert window.notices._details_dialog is None


@pytest.mark.parametrize('appearance', ['light', 'dark'])
def test_short_bulk_window_exposes_platform_controls_and_stop_retry_card(bulk, og_tmp, appearance):
    from cozone.core.bulk_control import BatchControlIntent
    import sqlite3

    w, q, d, backend = bulk
    theme.bootstrap(theme=appearance)
    batch = q.import_text('\n'.join(f'https://x.com/a/status/{i}' for i in range(8)))['id']
    with sqlite3.connect(q.path) as conn:
        conn.execute("UPDATE bulk_items SET status='failed' WHERE batch_id=?", (batch,))
        conn.execute("UPDATE bulk_batches SET status='paused',failed=accepted,pending=0 WHERE id=?", (batch,))
    d.submit_control(BatchControlIntent('visual-retry', d.session_epoch, q._generation, batch, 'retry', 'x'))
    backend(d._apply_actions)
    dialog = w._open_bulk()
    select(dialog, batch, 'x')
    dialog.resize(1000, 480)
    pump()
    destination = Path(os.environ.get('OG_V020_E2E_EVIDENCE_DIR', str(og_tmp)))
    destination.mkdir(parents=True, exist_ok=True)
    prefix = f'v020-{appearance}-dpr{dialog.devicePixelRatioF():g}-bulk'
    report = image(dialog, destination / (prefix + '.png'))
    (destination / (prefix + '.json')).write_text(json.dumps(report), 'utf-8')
    assert (dialog.width(), dialog.height()) == (1000, 480)
    for button in (dialog.import_btn, dialog.resume_import_btn, dialog.refresh_btn, dialog.receipt_btn,
                   dialog.pause_btn, dialog.resume_btn, dialog.release_btn, dialog.retry_btn,
                   dialog.cancel_btn, dialog.delete_btn, dialog.scope_pause, dialog.scope_continue,
                   dialog.scope_retry, dialog.stop_retry_btn):
        assert button.isVisible() and button.visibleRegion().boundingRect() == button.rect()
    assert '2/8' in dialog.control_label.text()
