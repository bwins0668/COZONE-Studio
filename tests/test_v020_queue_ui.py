"""Real temporary MainWindow, fixed queue controls and historical result links; no network workers."""
import copy
import threading
import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import run_summary as RS, scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.settings import Settings
from cozone.gui.main_window import MainWindow
from cozone.gui import queue_control_controller as QC
from cozone.gui.qthreads import wait_orphans
from tests import qt_helpers


@pytest.fixture(scope='module', autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def pump(predicate=lambda: True, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(.002)
    return bool(predicate())


@pytest.fixture
def window(app, fresh_appdata, og_tmp, monkeypatch, request):
    monkeypatch.setattr(S.Scheduler, '_loop', lambda self: None)
    settings = Settings(out_dir=str(og_tmp / 'out'), max_tasks=0, restore_tasks=False,
                        check_updates=False, auto_update_kernel=False, health_probe=False,
                        health_probe_scope='off', watch_clipboard=False, autostart=False,
                        tray_notify=False, sub_auto_hours=0, onboarding_state='done')
    widget = MainWindow(settings)
    widget._set_paused(True)
    widget._status_timer.stop()
    widget.resize(1000, 640)
    widget.show()
    pump()
    if getattr(request, 'param', True):
        widget.queue_control_btn.click()
        pump()
    yield widget
    widget._shutdown()
    widget.hide()
    assert wait_orphans()
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def seed(window, name, status=S.QUEUED, started=0, *, post_id=123):
    state = window.sched.add(TaskSpec(f'https://x.com/{name}/status/{post_id}', 'x', 'single', window.s.out_dir))
    state.status, state.started = status, started
    window._on_task_changed(state)
    pump()
    return state


def finished(window):
    controller = window._queue_control_controller
    return (not controller.busy and controller.view is not None and controller.view.snapshot is not None
            and controller.view.snapshot.result is not None
            and controller.view.snapshot.state in ('complete', 'stopped'))


def test_empty_selection_does_not_fall_back_to_all_tasks(window):
    first, second = seed(window, 'first'), seed(window, 'second')
    window.table.clearSelection()
    assert window._submit_queue_control('pause') is None
    assert first.status == second.status == S.QUEUED
    assert not window._queue_control_strip.pause.isEnabled()
    # (v0.26.2: an empty scope returns before the controller, so the strip keeps its guidance instead of
    # the old 「本次处理 0 项」 receipt - the no-expansion contract is the guidance itself.)
    assert '选择范围后操作；空选择不会扩大到其他任务' in window._queue_control_strip.feedback.text()


@pytest.mark.parametrize('window', [False], indirect=True)
def test_operation_panel_is_created_on_demand_and_hiding_it_keeps_its_result(window):
    assert getattr(window, 'queue_control_dialog', None) is None
    assert getattr(window, '_queue_control_controller', None) is None
    state = seed(window, 'lazy-panel')
    window.table.selectRow(0)
    window.queue_control_btn.click()
    panel, controller = window.queue_control_dialog, window._queue_control_controller
    window._queue_control_strip.pause.click()
    assert pump(lambda: finished(window)) and state.status == S.PAUSED
    result = controller.view
    panel.close_button.click()
    assert not panel.isVisible() and not controller._closed
    window.queue_control_btn.click()
    assert window.queue_control_dialog is panel and panel.isVisible() and controller.view is result


def test_hidden_main_window_does_not_filter_unrelated_application_events(window):
    from cozone.gui.input_experience import _ExperienceKeys
    seen = []
    foreign = QWidget()
    class CountingKeys(_ExperienceKeys):
        def eventFilter(self, watched, event):  # noqa: N802
            if watched is foreign:
                seen.append(event.type())
            return super().eventFilter(watched, event)
    original = window._experience_keys
    QApplication.instance().removeEventFilter(original)
    window.removeEventFilter(original)
    window._experience_keys = CountingKeys(window)
    QApplication.instance().installEventFilter(window._experience_keys)
    try:
        window.hide()
        QApplication.sendEvent(foreign, QEvent(QEvent.PaletteChange))
        assert seen == []
        window.show()
        QApplication.sendEvent(foreign, QEvent(QEvent.PaletteChange))
        assert seen == [QEvent.PaletteChange]
        window.hide()
        seen.clear()
        QApplication.sendEvent(foreign, QEvent(QEvent.PaletteChange))
        assert seen == []
    finally:
        foreign.deleteLater()


def test_current_list_control_keeps_its_captured_rows_after_the_filter_changes(window):
    shown, hidden = seed(window, 'shown'), seed(window, 'hidden')
    window.proxy.set_text('shown')
    strip = window._queue_control_strip
    strip.scope.setCurrentIndex(strip.scope.findData('visible'))
    assert window.proxy.rowCount() == 1
    strip.pause.click()
    window.proxy.set_text('hidden')
    assert pump(lambda: finished(window))
    assert shown.status == S.PAUSED and hidden.status == S.QUEUED
    view = window._queue_control_controller.view
    assert view.scope.task_ids == (shown.id,) and view.snapshot.result.items[0].ref.task_id == shown.id
    assert '当前列表全部任务 1 项' in strip.feedback.text()


def test_main_list_scope_includes_hidden_and_bulk_resident_rows_without_changing_global_gate(window):
    first = seed(window, 'one')
    second = seed(window, 'two')
    second.priority = S.PRIORITY_BULK
    window._on_task_changed(second)
    window.proxy.set_text('one')
    strip = window._queue_control_strip
    strip.scope.setCurrentIndex(strip.scope.findData('main_queue'))
    strip.pause.click()
    assert pump(lambda: finished(window))
    assert first.status == second.status == S.PAUSED and window.sched.paused
    assert set(window._queue_control_controller.view.scope.task_ids) == {first.id, second.id}


def test_retry_preparation_stays_off_gui_and_filter_changes_cannot_redirect_a_late_result(window):
    old = seed(window, 'old', S.FAILED)
    other = seed(window, 'other', S.FAILED)
    entered, release = threading.Event(), threading.Event()
    calls = []
    gui_thread = threading.get_ident()
    original = window.sched.refresh_spec

    def refresh(spec):
        calls.append(threading.get_ident())
        entered.set()
        assert release.wait(3)
        original(spec)

    window.sched.refresh_spec = refresh
    window.proxy.set_text('old')
    window.table.selectRow(0)
    window._queue_control_strip.retry.click()
    try:
        assert entered.wait(2)
        window.proxy.set_text('other')
        window.table.selectRow(0)
        assert window._submit_queue_control('pause') is None
        assert old.status == other.status == S.FAILED
    finally:
        release.set()
    assert pump(lambda: finished(window))
    assert calls and all(tid != gui_thread for tid in calls)
    assert old.status == S.QUEUED and other.status == S.FAILED and window.sched.paused
    assert window._queue_control_controller.view.scope.task_ids == (old.id,)


def test_control_waits_never_borrow_a_replacement_owners_destination(window):
    old = seed(window, 'replaced-during-prepare', S.FAILED)
    entered, release = threading.Event(), threading.Event()

    def refresh(spec):
        entered.set()
        assert release.wait(3)

    window.sched.refresh_spec = refresh
    window.table.selectRow(0)
    window._queue_control_strip.retry.click()
    try:
        assert entered.wait(2)
        replacement = copy.deepcopy(old)
        replacement.status, replacement.local_wait = S.QUEUED, 'root'
        replacement.spec.out_dir = 'another-owners-missing-root'
        window.sched.tasks[old.id] = replacement
        window._on_task_changed(replacement)
    finally:
        release.set()
    assert pump(lambda: finished(window))
    view = window._queue_control_controller.view
    assert view.snapshot.result.items[0].outcome == 'stale'
    assert replacement.status == S.QUEUED and replacement.local_wait == 'root'
    assert view.waits == ()


def test_first_login_choice_keeps_a_retry_paused_and_in_its_actual_notice(window, monkeypatch):
    from cozone.gui import mw_subscriptions as MS
    gui_thread = threading.get_ident()
    window._gate_recovered = True
    window._gate_state = {'douyin': {'tasks': set(), 'subs': set(), 'held': set(), 'form': 1}}
    observed = []
    def logged(platform):
        observed.append(threading.get_ident())
        return platform == 'douyin'
    monkeypatch.setattr(window, '_login_in_use', logged)
    state = window.sched.add(TaskSpec('https://www.douyin.com/user/control-fixture', 'douyin', 'profile', window.s.out_dir))
    state.status = S.FAILED
    window._on_task_changed(state)
    pump()
    window.table.selectRow(0)
    window._queue_control_strip.retry.click()
    assert pump(lambda: finished(window))
    assert state.status == S.PAUSED and state.message in MS.GATE_WAIT_NOTES
    assert state.id in window._gate_state['douyin']['tasks']
    assert '已重新排队 1' not in window._queue_control_strip.feedback.text()
    assert '等待选择 1' in window._queue_control_strip.feedback.text()
    assert observed and all(value != gui_thread for value in observed)
    assert MS.ACTION_GATE_GO in window.notices.action_labels
    window.notices.trigger_action(window.notices.action_labels.index(MS.ACTION_GATE_GO))
    assert state.status == S.QUEUED and window.sched.paused


def test_first_login_choice_appearing_during_background_prepare_cannot_be_bypassed(window, monkeypatch):
    from cozone.gui import mw_subscriptions as MS
    window._gate_recovered, window._gate_state = True, {}
    logged = [False]
    monkeypatch.setattr(window, '_login_in_use', lambda platform: logged[0])
    state = window.sched.add(TaskSpec('https://www.douyin.com/user/late-control-fixture', 'douyin', 'profile', window.s.out_dir))
    state.status = S.FAILED
    window._on_task_changed(state)
    pump()
    entered, release = threading.Event(), threading.Event()
    def refresh(spec):
        entered.set()
        assert release.wait(3)
    window.sched.refresh_spec = refresh
    window.table.selectRow(0)
    window._queue_control_strip.retry.click()
    try:
        assert entered.wait(2)
        logged[0] = True
        window._gate_state = {'douyin': {'tasks': set(), 'subs': set(), 'held': set(), 'form': 1}}
    finally:
        release.set()
    assert pump(lambda: finished(window))
    assert state.status == S.PAUSED and state.message in MS.GATE_WAIT_NOTES
    assert state.id in window._gate_state['douyin']['tasks']


def test_stop_remaining_keeps_the_first_committed_retry_and_skips_unaccepted_work(window):
    first = seed(window, 'partial-first', S.FAILED)
    second = seed(window, 'partial-second', S.FAILED, post_id=124)
    entered, release = threading.Event(), threading.Event()
    def refresh(spec):
        if spec.id == second.id:
            entered.set()
            assert release.wait(3)
    window.sched.refresh_spec = refresh
    strip = window._queue_control_strip
    strip.scope.setCurrentIndex(strip.scope.findData('main_queue'))
    strip.retry.click()
    try:
        assert entered.wait(2), repr(window.sched.poll_control(window._queue_control_controller.operation_id))
        assert first.status == S.QUEUED and second.status == S.FAILED
        assert strip.stop.isVisible()
        strip.stop.click()
        window.proxy.set_text('partial-second')
    finally:
        release.set()
    assert pump(lambda: finished(window))
    result = window._queue_control_controller.view.snapshot.result
    assert [(item.ref.task_id, item.outcome) for item in result.items] == [(first.id, 'applied'), (second.id, 'skipped')]
    assert first.status == S.QUEUED and second.status == S.FAILED
    assert '已执行部分保留' in strip.feedback.text() and not strip.stop.isVisible()


def test_paused_retry_keeps_the_exact_subscription_restore_instruction(window):
    from cozone.gui.mw_subscriptions import GATE_TASK_SUBS
    state = seed(window, 'subscription-held-retry', S.FAILED)
    window.sched.control_retry_policy = lambda detached, kind: ('', GATE_TASK_SUBS)
    window.table.selectRow(0)
    window._queue_control_strip.retry.click()
    assert pump(lambda: finished(window))
    assert state.status == S.PAUSED
    strip = window._queue_control_strip
    assert '仍保持暂停 1' in strip.feedback.text() and '等待选择' not in strip.feedback.text()
    assert GATE_TASK_SUBS in strip.detail_text.toPlainText()


def test_closing_a_controller_keeps_its_background_slot_until_work_really_returns(window):
    state = seed(window, 'abandoned-prepare', S.FAILED)
    other = seed(window, 'next-controller', post_id=124)
    entered, release = threading.Event(), threading.Event()
    def refresh(spec):
        entered.set()
        assert release.wait(3)
    window.sched.refresh_spec = refresh
    old = window._queue_control_controller
    old.submit('retry', [state.id], kind='selected', label='所选任务', view_revision=1)
    next_controller = QC.QueueControlController(window.sched)
    try:
        assert entered.wait(2), repr(window.sched.poll_control(old.operation_id))
        old.close()
        assert next_controller.submit('pause', [other.id], kind='selected', label='所选任务', view_revision=2) is None
        assert other.status == S.QUEUED and state.status == S.FAILED
    finally:
        release.set()
    assert wait_orphans()
    assert next_controller.submit('pause', [other.id], kind='selected', label='所选任务', view_revision=3)
    assert pump(lambda: not next_controller.busy)
    next_controller.close()
    assert other.status == S.PAUSED and state.status == S.FAILED


@pytest.mark.parametrize('failure', ['construct', 'start'])
def test_background_start_failure_releases_its_slot_and_does_not_exhaust_the_plan_registry(window, monkeypatch, failure):
    state = seed(window, 'worker-start-failure')
    controller = window._queue_control_controller

    def fail(*args, **kwargs):
        raise RuntimeError('synthetic Qt worker startup failure')

    with monkeypatch.context() as patch:
        if failure == 'construct':
            patch.setattr(QC, 'FnWorker', fail)
        else:
            patch.setattr(QC.FnWorker, 'start', fail)
        for _ in range(64):
            assert controller.submit('pause', [state.id], kind='selected', label='所选任务', view_revision=1) is None
            assert not controller.busy and state.status == S.QUEUED
            assert not controller._timer.isActive()
            assert controller.view.snapshot.state == 'stopped' and controller.view.error
            assert all(item.outcome == 'skipped' for item in controller.view.snapshot.result.items)
    operation = controller.submit('pause', [state.id], kind='selected', label='所选任务', view_revision=2)
    assert operation is not None
    assert pump(lambda: finished(window)) and state.status == S.PAUSED


def summary(window):
    old = seed(window, 'older-one', S.FAILED)
    another = seed(window, 'older-two', S.FAILED)
    mine = seed(window, 'current-run', S.RUNNING, 1)
    tracker = window._run_tracker_obj = RS.RunTracker(since=0, quiet=0)
    tracker.observe(10, [old, another, mine])
    mine.status = S.FAILED
    window._on_task_changed(mine)
    result = tracker.observe(11, [old, another, mine])
    window._run_finished(result)
    return mine, old, another


def test_run_result_opens_only_its_problem_and_can_return_to_the_complete_list(window):
    mine, old, another = summary(window)
    assert window.notices.action_labels[0] == '查看需要处理（1）'
    window.notices.trigger_action(0)
    assert window.proxy.rowCount() == 1 and window.proxy.task_at(0) is mine
    assert window.run_scope_box.isVisible() and '原 1 项' in window.run_scope_label.text()
    window.run_scope_clear.click()
    assert window.proxy.rowCount() == 3 and window.model.task_at(0) is not None
    assert not window.run_scope_box.isVisible() and {mine.id, old.id, another.id} == set(window.sched.tasks)


@pytest.mark.parametrize('change', ['removed', 'replacement', 'new_attempt'])
def test_old_summary_cannot_adopt_another_owner_or_resurrect_a_removed_task(window, change):
    mine, old, another = summary(window)
    if change == 'removed':
        assert window.sched.forget(mine.id) is mine
        window.model.remove_ids([mine.id])
    elif change == 'replacement':
        replacement = copy.deepcopy(mine)
        window.sched.tasks[mine.id] = replacement
        window._on_task_changed(replacement)
    else:
        window.sched.retry(mine.id)
        mine.status = S.FAILED
        window._on_task_changed(mine)
    window.notices.trigger_action(0)
    assert window.proxy.rowCount() == 0
    assert '原 1 项已处理、移除' in window.run_scope_label.text()
    assert old.id in window.sched.tasks and another.id in window.sched.tasks
    if change == 'removed':
        assert mine.id not in window.sched.tasks
