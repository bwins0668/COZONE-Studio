"""Result discovery uses a real temporary MainWindow and original task/file facts."""
from pathlib import Path
import copy
import threading
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cozone.core import scheduler as S
from cozone.core.task_results import ResultHistory
from cozone.gui import mw_tasks as MWT, result_probe_controller as RPC, task_result_dialog as RD
from cozone.gui import path_preview_controller as transport
from tests import qt_helpers
from tests.test_v020_queue_ui import pump, seed, window as _window
from tests.test_v021_result_probe_controller import helper as _helper
from tests.test_v021_result_reveal_ui import FakeRevealController, no_real_reveal as _no_real_reveal

window = _window
helper = _helper
no_real_reveal = _no_real_reveal


@pytest.fixture(scope='module', autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def history(state, paths, *, attempt='original-result'):
    result = ResultHistory()
    for index, (status, path) in enumerate(paths):
        result = result.append_event(kind='file', status=status, path=str(path), message='',
                                     attempt=attempt, at=1000.0 + index)
    state.result_history = result
    state.ok = sum(status == 'ok' for status, _path in paths)
    state.skip = sum(status == 'skip' for status, _path in paths)
    state.fail = sum(status == 'fail' for status, _path in paths)


@pytest.mark.parametrize('window', [False], indirect=True)
def test_result_entry_is_lazy_and_uses_recorded_path_without_probe_or_root_fallback(window, og_tmp, monkeypatch):
    assert getattr(window, '_result_probe_controller', None) is None
    state = seed(window, 'result-entry', S.DONE)
    recorded = og_tmp / 'actual-author/recorded.bin'
    history(state, [('ok', recorded)])
    state.folder = str(og_tmp / 'failed-last-folder')
    window.table.selectRow(0)
    monkeypatch.setattr(window, '_open_folder', lambda path: pytest.fail('result view used mkdir/fallback opener'))
    window.queue_control_btn.click()
    assert pump(lambda: window.queue_control_dialog.isVisible())
    assert hasattr(window.queue_control_dialog, 'results_button'), 'operation panel has no result-discovery entry'
    window.queue_control_dialog.results_button.click()
    assert pump(lambda: getattr(window, '_task_result_dialog', None) is not None)
    dialog = window._task_result_dialog
    assert dialog.isVisible() and str(recorded) in dialog.details.toPlainText()
    assert 'failed-last-folder' not in dialog.details.toPlainText()
    assert window._result_probe_controller.statistics()['started'] == 0
    assert not dialog.open_button.isEnabled() and dialog.check_button.isEnabled()
    assert not recorded.exists() and not Path(state.folder).exists()
    QApplication.processEvents()


def test_real_check_opens_only_recorded_parent_then_missing_disables_open(window, og_tmp, monkeypatch):
    state = seed(window, 'result-existing', S.DONE)
    path = og_tmp / 'author/saved.exe'
    path.parent.mkdir()
    path.write_bytes(b'known')
    history(state, [('ok', path)])
    opened = []
    monkeypatch.setattr(FakeRevealController, '_dispatch', lambda self, target, kind: opened.append(Path(target)) or 'requested')
    monkeypatch.setattr(window, '_open_folder', lambda target: pytest.fail('used legacy mkdir/fallback opener'))
    dialog = window._open_task_results(state)
    assert dialog is not None and not dialog.open_button.isEnabled()
    window.s.out_dir = str(og_tmp / 'changed-default')
    QTest.mouseClick(dialog.check_button, Qt.LeftButton)
    assert pump(lambda: dialog._response is not None and dialog._response.state == 'present')
    assert '5 字节' in dialog.probe_status.text() and dialog.open_button.isEnabled()
    QTest.mouseClick(dialog.open_button, Qt.LeftButton)
    assert opened == [path]  # Dedicated cidl=0 selection receives the original item, never its default file handler.
    QTest.mouseClick(dialog.copy_button, Qt.LeftButton)
    assert QApplication.clipboard().text() == str(path)
    path.unlink()
    QTest.mouseClick(dialog.check_button, Qt.LeftButton)
    assert pump(lambda: dialog._response is not None and dialog._response.state == 'missing')
    assert not dialog.open_button.isEnabled() and '未找到' in dialog.probe_status.text()
    assert opened == [path] and not Path(window.s.out_dir).exists() and not path.exists()


def test_switching_task_cancels_old_probe_and_preserves_single_service(window, helper, monkeypatch, og_tmp):
    monkeypatch.setattr(RPC, 'helper_command', helper)
    first = seed(window, 'result-old', S.DONE, post_id=123)
    second = seed(window, 'result-new', S.DONE, post_id=124)
    old_path, new_path = og_tmp / 'slow-old.bin', og_tmp / 'fast-new.bin'
    history(first, [('ok', old_path)])
    history(second, [('ok', new_path)])
    dialog = window._open_task_results(first)
    controller = window._result_probe_controller
    dialog.check_button.click()
    assert pump(lambda: controller.statistics()['active'] == 1)
    assert window._open_task_results(second) is dialog
    dialog.check_button.click()
    assert pump(lambda: dialog._response is not None and dialog._response.state == 'present')
    assert dialog._response.path == str(new_path) and str(new_path) in dialog.details.toPlainText()
    assert str(old_path) not in dialog.details.toPlainText()
    assert window._result_probe_controller is controller and controller.statistics()['max_active'] == 1


def test_reopening_while_spawn_returns_late_keeps_original_service_and_one_child(window, helper, monkeypatch, og_tmp):
    monkeypatch.setattr(RPC, 'helper_command', helper)
    state = seed(window, 'result-reopen', S.DONE)
    history(state, [('ok', og_tmp / 'slow-start.bin')])
    real_spawn = transport.subprocess.Popen
    entered, proceed = threading.Event(), threading.Event()
    children = []
    def delayed_spawn(*args, **kwargs):
        process = real_spawn(*args, **kwargs)
        children.append(process)
        entered.set()
        assert proceed.wait(3)
        return process
    monkeypatch.setattr(transport.subprocess, 'Popen', delayed_spawn)
    dialog = window._open_task_results(state)
    controller = window._result_probe_controller
    dialog.check_button.click()
    try:
        assert entered.wait(3) and children[0].poll() is None
        started = time.perf_counter()
        for _ in range(12):
            dialog.close()
            assert getattr(window, '_task_result_dialog', None) is None
            dialog = window._open_task_results(state)
            assert window._result_probe_controller is controller
        assert time.perf_counter() - started < 1
        assert len(children) == 1
        proceed.set()
        assert pump(lambda: controller.statistics()['active'] == 0 and children[0].poll() is not None)
        assert controller.statistics()['max_active'] == 1 and dialog._response is None
    finally:
        proceed.set()
        controller.close()
        assert pump(lambda: not controller.statistics()['thread_alive'])
        for process in children:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)


def test_changed_owner_keeps_snapshot_and_explicit_open_uses_new_owner(window, og_tmp):
    old = seed(window, 'result-owner', S.DONE)
    old_path, new_path = og_tmp / 'old.bin', og_tmp / 'new.bin'
    history(old, [('ok', old_path)])
    dialog = window._open_task_results(old)
    new = S.TaskState(copy.deepcopy(old.spec))
    new.status = S.DONE
    history(new, [('ok', new_path)])
    window.sched.tasks[old.id] = new
    window._on_task_changed(new)
    assert pump(lambda: not dialog.refresh_button.isEnabled())
    assert '变化' in dialog.banner.text() and str(old_path) in dialog.details.toPlainText()
    assert window._open_task_results(old) is None
    assert window._open_task_results(new) is dialog
    assert str(new_path) in dialog.details.toPlainText() and str(old_path) not in dialog.details.toPlainText()


@pytest.mark.parametrize('change', ['replacement', 'membership', 'spec', 'epoch', 'intent'])
def test_context_action_captured_before_identity_change_cannot_adopt_new_scope(window, og_tmp, monkeypatch, change):
    state = seed(window, 'result-menu', S.DONE)
    history(state, [('ok', og_tmp / 'original.bin')])
    window.table.selectRow(0)
    actions = []
    class CaptureMenu(MWT.QMenu):
        def exec(self, *_args):
            actions.append(next(a for a in self.actions() if a.text() == '查看下载结果…'))
    monkeypatch.setattr(MWT, 'QMenu', CaptureMenu)
    window._context_menu(window.table.viewport().rect().center())
    if change == 'replacement':
        window.sched.tasks[state.id] = S.TaskState(copy.deepcopy(state.spec))
    elif change == 'membership':
        window.sched.tasks.pop(state.id)
        window.sched.tasks[state.id] = state
    elif change == 'spec':
        state.spec = copy.deepcopy(state.spec)
    elif change == 'epoch':
        state._attempt_epoch = getattr(state, '_attempt_epoch', 0) + 1
    else:
        state._input_intent_id = 'different-input'
    actions[0].trigger()
    assert getattr(window, '_task_result_dialog', None) is None, 'old menu action adopted a changed task scope'
    assert getattr(window, '_result_probe_controller', None) is None


def test_empty_legacy_record_is_unknown_and_never_replaced_with_folder_guess(window, og_tmp):
    state = seed(window, 'result-empty', S.DONE)
    state.ok = 3
    state.folder = str(og_tmp / 'legacy-folder')
    dialog = window._open_task_results(state)
    assert dialog.empty.isVisible() and '任务仍可能有下载文件' in dialog.empty.text()
    assert dialog.table.rowCount() == 0 and 'legacy-folder' not in dialog.details.toPlainText()
    assert not dialog.check_button.isEnabled() and not dialog.open_button.isEnabled()
    assert window._result_probe_controller.statistics()['started'] == 0


def test_attempt_changing_during_dialog_construction_does_not_commit_a_different_scope(window, og_tmp, monkeypatch):
    state = seed(window, 'result-construction', S.DONE)
    history(state, [('ok', og_tmp / 'old-at-open.bin')])
    original = RD.TaskResultDialog.__init__
    def changed_during_construction(dialog, *args, **kwargs):
        original(dialog, *args, **kwargs)
        state._attempt_epoch = getattr(state, '_attempt_epoch', 0) + 1
        history(state, [('ok', og_tmp / 'new-after-click.bin')])
    monkeypatch.setattr(RD.TaskResultDialog, '__init__', changed_during_construction)
    assert window._open_task_results(state) is None, 'opening committed a later attempt after widget construction'
    assert window._result_probe_controller.statistics()['started'] == 0


def test_menu_construction_cannot_recapture_a_later_attempt(window, og_tmp, monkeypatch):
    state = seed(window, 'result-menu-construction', S.DONE)
    history(state, [('ok', og_tmp / 'old-menu.bin')])
    window.table.selectRow(0)
    actions = []
    class CaptureMenu(MWT.QMenu):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            state._attempt_epoch = getattr(state, '_attempt_epoch', 0) + 1
            history(state, [('ok', og_tmp / 'new-menu.bin')])
        def exec(self, *_args):
            actions.append(next(a for a in self.actions() if a.text() == '查看下载结果…'))
    monkeypatch.setattr(MWT, 'QMenu', CaptureMenu)
    window._context_menu(window.table.viewport().rect().center())
    actions[0].trigger()
    assert getattr(window, '_task_result_dialog', None) is None, 'menu construction recaptured a later attempt'


def test_refresh_revalidates_before_loading_records_and_keeps_original_view_when_attempt_changes(window, og_tmp, monkeypatch):
    state = seed(window, 'result-refresh', S.DONE)
    old_path, new_path = og_tmp / 'old-view.bin', og_tmp / 'new-attempt.bin'
    history(state, [('ok', old_path)])
    dialog = window._open_task_results(state)
    original = dialog.show_task
    def changed_before_loading(state, *args, **kwargs):
        state._attempt_epoch = getattr(state, '_attempt_epoch', 0) + 1
        history(state, [('ok', new_path)])
        return original(state, *args, **kwargs)
    monkeypatch.setattr(dialog, 'show_task', changed_before_loading)
    dialog.refresh_button.click()
    assert str(old_path) in dialog.details.toPlainText() and str(new_path) not in dialog.details.toPlainText()
    assert not dialog.refresh_button.isEnabled()


def test_keyboard_reaches_actions_literal_path_end_and_escape_only_closes_result(window, og_tmp, monkeypatch):
    state = seed(window, 'result-keys', S.DONE)
    path = str(og_tmp / ('<literal>' + '路径' * 500 + '.bin'))
    history(state, [('skip', path)])
    opened = []
    monkeypatch.setattr(FakeRevealController, '_dispatch', lambda self, target, kind: opened.append(target) or 'requested')
    dialog = window._open_task_results(state)
    controller = window._result_probe_controller
    assert path in dialog.details.toPlainText()
    assert pump(lambda: QApplication.activeWindow() is dialog)
    dialog.table.setFocus()
    QTest.keyClick(dialog.table, Qt.Key_Return)
    assert dialog.isVisible() and not opened and controller.statistics()['started'] == 0
    names = set()
    for _ in range(14):
        focused = QApplication.focusWidget()
        if focused is not None:
            names.add(focused.accessibleName())
            QTest.keyClick(focused, Qt.Key_Tab)
    assert {'检查所选结果当前位置', '复制所选结果路径', '刷新这个任务的结果记录', '关闭下载结果'} <= names
    dialog.details.setFocus()
    handle = dialog.windowHandle()
    try:
        QTest.keyClick(dialog.details, Qt.Key_End, Qt.ControlModifier)
        cursor = dialog.details.textCursor()
        assert cursor.position() == dialog.details.document().characterCount() - 1
        assert dialog.details.viewport().rect().intersects(dialog.details.cursorRect(cursor))
    finally:
        QTest.keyRelease(handle, Qt.Key_Control, Qt.NoModifier)
    QTest.keyClick(dialog, Qt.Key_Escape)
    assert pump(lambda: getattr(window, '_task_result_dialog', None) is None)
    assert not controller._closed and controller.statistics()['started'] == 0 and not opened
