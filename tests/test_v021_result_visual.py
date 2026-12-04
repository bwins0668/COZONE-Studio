"""Actual 480px Qt layouts and literal result detail at fresh-process DPR1/1.5, both themes."""
import json
import os
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cozone.core import scheduler as S
from cozone.core.result_probe import ResultProbeResponse
from cozone.core.result_reveal import RevealResponse
from cozone.core.task_results import ResultHistory
from cozone.gui import theme
from tests.test_v020_queue_ui import app, pump, seed, window as _window  # noqa: F401
from tests.test_v021_result_reveal_ui import FakeRevealController, no_real_reveal  # noqa: F401

window = _window


def capture(widget, path):
    assert widget.grab().save(str(path))
    return {'logical': [widget.width(), widget.height()], 'dpr': widget.devicePixelRatioF(),
            'minimum_hint': [widget.minimumSizeHint().width(), widget.minimumSizeHint().height()]}


def controls_fit(dialog):
    for button in (dialog.check_button, dialog.copy_button, dialog.open_button,
                   dialog.refresh_button, dialog.close_button):
        assert button.isVisible() and button.visibleRegion().boundingRect() == button.rect()
        origin = button.mapTo(dialog, QPoint(0, 0))
        assert dialog.rect().contains(QRect(origin, button.size()))
        assert button.accessibleName()


@pytest.mark.parametrize('appearance', ['light', 'dark'])
def test_result_states_fit_short_window_and_keep_keyboard_access(window, og_tmp, appearance, monkeypatch):
    def forbidden_open(*_args, **_kwargs):
        raise AssertionError('visual evidence must never launch a process, Shell or default file handler')
    monkeypatch.setattr('subprocess.Popen', forbidden_open)
    monkeypatch.setattr('PySide6.QtGui.QDesktopServices.openUrl', forbidden_open)
    monkeypatch.setattr(os, 'startfile', forbidden_open, raising=False)
    theme.bootstrap(theme=appearance)
    state = seed(window, 'result_visual', S.DONE, post_id=321)
    long_path = str(og_tmp / ('<literal>' + '路径' * 150 + '.bin'))
    history = ResultHistory()
    for index, (status, path, message) in enumerate([
        ('ok', str(og_tmp / 'author-one/saved.jpg'), ''),
        ('skip', long_path, '历史原因尚待实际文件核对'),
        ('fail', str(og_tmp / 'author-two/failed.jpg'), '<b>普通文字</b> ' + '本机写入说明。' * 100)]):
        history = history.append_event(kind='file', status=status, path=path, message=message,
                                       attempt='visual-history', at=1000.0 + index)
    state.result_history = ResultHistory(history.records, omitted=21, unavailable=True)
    state.ok = state.skip = state.fail = 1
    window.table.selectRow(0)
    window._update_status()
    window.queue_control_dialog.hide()
    window.resize(1000, 480)
    pump()
    destination = Path(os.environ.get('OG_V021_EVIDENCE_DIR') or os.environ.get('OG_V020_E2E_EVIDENCE_DIR', str(og_tmp)))
    destination.mkdir(parents=True, exist_ok=True)
    prefix = f'v021-{appearance}-dpr{window.devicePixelRatioF():g}'
    report = {'main': capture(window, destination / (prefix + '-main.png'))}
    assert (window.width(), window.height()) == (1000, 480)
    assert window.body_scroll.horizontalScrollBar().maximum() == 0
    window.queue_control_btn.click()
    pump()
    panel = window.queue_control_dialog
    report['operations'] = capture(panel, destination / (prefix + '-operations.png'))
    assert panel.width() <= 1000 and panel.height() <= 480
    assert panel.results_button.isVisible() and panel.results_button.isEnabled()
    QTest.mouseClick(panel.results_button, Qt.LeftButton)
    dialog = window._task_result_dialog
    dialog.resize(720, 480)
    assert pump(lambda: QApplication.activeWindow() is dialog)
    dialog.table.setCurrentCell(1, 0)
    assert long_path in dialog.details.toPlainText()
    dialog.details.setFocus()
    handle = dialog.windowHandle()
    try:
        QTest.keyClick(dialog.details, Qt.Key_End, Qt.ControlModifier)
        assert dialog.details.textCursor().atEnd()
        assert dialog.details.viewport().rect().intersects(dialog.details.cursorRect())
        QTest.keyClick(dialog.details, Qt.Key_Home, Qt.ControlModifier)
    finally:
        QTest.keyRelease(handle, Qt.Key_Control, Qt.NoModifier)
    pump()
    controls_fit(dialog)
    assert dialog.open_button.text() == '在资源管理器中显示'
    assert (dialog.width(), dialog.height()) == (720, 480)
    report['results'] = capture(dialog, destination / (prefix + '-results.png'))

    # No metadata helper or native action: inject only a metadata response for the already selected record,
    # then let the shared fake reveal controller hold the actual button request pending.
    controller = window._result_reveal_controller
    assert isinstance(controller, FakeRevealController) and controller.requests == []
    controller.defer = True
    record = dialog._current()
    dialog._on_probe(ResultProbeResponse('visual-probe', dialog._generation, record.path, record.kind,
        state='present', reason='path_metadata', actual_kind=record.kind, checked_at=1000., size=0, mtime=1000.))
    assert dialog.open_button.isEnabled()
    QTest.mouseClick(dialog.open_button, Qt.LeftButton)
    assert pump(lambda: dialog._revealing and dialog.reveal_status.isVisible())
    assert controller.requests == [(record.path, record.kind, True)]
    assert not dialog.open_button.isEnabled() and dialog.probe_status.isHidden()
    assert '正在请求' in dialog.reveal_status.text()
    controls_fit(dialog)
    assert (dialog.width(), dialog.height()) == (720, 480)
    report['native_pending'] = capture(dialog, destination / (prefix + '-native-pending.png'))

    controller.result_ready.emit(RevealResponse('visual-reveal', dialog._reveal_generation,
        record.path, record.kind, state='timeout', reason='deadline'))
    assert pump(lambda: not dialog._revealing and '未能及时确认' in dialog.reveal_status.text())
    assert '可能稍后显示' in dialog.reveal_status.text()
    assert dialog._response is None and not dialog.open_button.isEnabled() and dialog.probe_status.isHidden()
    controls_fit(dialog)
    assert (dialog.width(), dialog.height()) == (720, 480)
    report['native_timeout'] = capture(dialog, destination / (prefix + '-native-timeout.png'))
    # Restore the original unchecked view before the original narrow/stale and empty states.
    dialog._row_changed()
    pump()

    state._input_intent_id = 'changed-visual-scope'
    assert pump(lambda: dialog.banner.isVisible())
    dialog.resize(420, 480)
    pump()
    controls_fit(dialog)
    assert (dialog.width(), dialog.height()) == (420, 480)
    assert not dialog.refresh_button.isEnabled()
    report['narrow_stale'] = capture(dialog, destination / (prefix + '-narrow-stale.png'))
    empty = seed(window, 'result_empty', S.DONE, post_id=322)
    empty.ok = 3
    empty.folder = str(og_tmp / 'not-a-result-proof')
    assert window._open_task_results(empty) is dialog
    dialog.resize(720, 480)
    pump()
    controls_fit(dialog)
    assert dialog.empty.isVisible() and '任务仍可能有下载文件' in dialog.empty.text()
    assert (dialog.width(), dialog.height()) == (720, 480)
    report['empty'] = capture(dialog, destination / (prefix + '-empty.png'))
    assert window._result_probe_controller.statistics()['started'] == 0
    assert controller.statistics()['started'] == 0
    assert set(report) == {'main', 'operations', 'results', 'native_pending', 'native_timeout', 'narrow_stale', 'empty'}
    (destination / (prefix + '.json')).write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', 'utf-8')
    QTest.keyClick(dialog, Qt.Key_Escape)
    assert pump(lambda: getattr(window, '_task_result_dialog', None) is None)
