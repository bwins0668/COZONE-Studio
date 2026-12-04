"""Captured subscription scope, cold-route callback ownership and preview admission on real windows."""
import pytest
from PySide6.QtCore import QCoreApplication, QEvent

from cozone.core import sites
from cozone.core import scheduler as S
from cozone.core.subscriptions import SubscriptionStore
from cozone.gui import subscription_update_controller as UC
from cozone.gui import subscription_update_dialog as UD
from tests.test_v022_subscription_scope import cold as _cold, start_cold, finish_cold
from tests.test_v020_queue_ui import app, pump, window as _window  # noqa: F401
from tests.test_subscriptions import _finish

window = _window
cold = _cold


def add(window, suffix):
    sub, added = window.subs.add('https://x.com/' + suffix)
    assert added
    return sub


def forbidden(*_args, **_kwargs):
    raise AssertionError('preview must not perform admission, credentials, matching or schedule writes')


def test_preview_freezes_rows_and_content_without_any_admission_or_persistence(window, monkeypatch):
    first, second = add(window, 'IntentFirst'), add(window, 'IntentSecond')
    first.images, first.videos, first.max_items, first.captions = True, False, 17, True
    assert window.subs.save()
    before = window.subs.path.read_bytes()
    times = [(sub.last_check, sub.last_run) for sub in window.subs.items]
    global_time = window.s.sub_last_auto_run
    for obj, name in [(window, '_gate_recover'), (window, '_login_expiry_items'),
                      (window.s, 'cookie_spec'), (window.sched, 'try_add'),
                      (sites, 'match'), (window.s, 'save'), (window.subs, 'save')]:
        monkeypatch.setattr(obj, name, forbidden)
    controller = window._sub_update_controller()
    operation_id = controller.preview([second, first], 'selected')
    op = controller.operations[operation_id]
    assert tuple(t.ref.member for t in op.intent.targets) == (second, first)
    assert (op.intent.targets[1].content.images, op.intent.targets[1].content.videos,
            op.intent.targets[1].content.max_items, op.intent.targets[1].content.captions) == (True, False, 17, True)
    assert controller.dialog.submit_button.isEnabled()
    assert not window.sched.tasks and not controller.workers
    assert window.subs.path.read_bytes() == before
    assert times == [(sub.last_check, sub.last_run) for sub in window.subs.items]
    assert window.s.sub_last_auto_run == global_time


def test_preview_member_removed_during_widget_construction_cannot_be_submitted(window, monkeypatch):
    sub = add(window, 'ConstructorScope')
    original = UD.SubscriptionUpdateDialog

    def construct(*args, **kwargs):
        widget = original(*args, **kwargs)
        assert window.subs.remove([sub.key]) == 1
        return widget

    monkeypatch.setattr(UD, 'SubscriptionUpdateDialog', construct)
    controller = window._sub_update_controller()
    operation_id = controller.preview([sub])
    assert not controller.dialog.submit_button.isEnabled()
    controller.submit(operation_id)  # Direct/queued callback also must revalidate, beyond button appearance.
    assert not window.sched.tasks
    assert '原订阅已变化' in controller.dialog.details.toPlainText()


@pytest.mark.parametrize('change', ['member', 'store', 'readonly', 'selection'])
def test_commit_rechecks_original_scope_without_falling_back_to_current_selection(window, change):
    first, second = add(window, 'OriginalScope'), add(window, 'OtherScope')
    controller = window._sub_update_controller()
    operation_id = controller.preview([first])
    if change == 'member':
        assert window.subs.remove([first.key]) == 1
        replacement, created = window.subs.add(first.url)
        assert created and replacement is not first
    elif change == 'store':
        window.subs = SubscriptionStore.load(window.subs.path)
        assert window.subs.items[0] is not first
    elif change == 'readonly':
        window.subs.read_only = True
    else:
        dialog = window._open_subscriptions()
        dialog.search.setText('OtherScope')
        dialog.table.selectRow(0)
    controller.submit(operation_id)
    controller.submit(operation_id)
    tasks = tuple(window.sched.tasks.values())
    assert len(tasks) == (1 if change == 'selection' else 0)
    if tasks:
        assert tasks[0].spec.url == first.url and tasks[0].spec.url != second.url


def test_replaced_preview_is_sealed_and_cannot_accumulate_or_admit_hidden_intentions(window):
    sub = add(window, 'PreviewReplacement')
    controller = window._sub_update_controller()
    first_id = controller.preview([sub])
    for _ in range(40):
        latest_id = controller.preview([sub])
    controller.submit(first_id)
    assert not window.sched.tasks, 'replaced invisible preview still admitted tasks'
    assert controller.operations[latest_id].phase == 'preview'
    assert len(controller.operations) <= 32


def test_closing_and_immediately_reopening_details_never_reuses_a_deferred_deleted_window(window):
    sub = add(window, 'ReopenScope')
    controller = window._sub_update_controller()
    first_id = controller.preview([sub])
    old = controller.dialog
    old.close()
    # No event pump: old WA_DeleteOnClose window is still a live Python object queued for deletion.
    new_id = controller.preview([sub])
    new = controller.dialog
    assert new is not old
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    assert controller.dialog is new and new.isVisible()
    assert controller.dialog_operation == new_id
    assert controller.operations[first_id].phase == 'cancelled'
    new.submit_button.click()
    assert len(window.sched.tasks) == 1


@pytest.mark.parametrize('finish_before_cancel', [False, True], ids=['worker-blocked', 'done-already-queued'])
def test_cancel_seals_owned_cold_callback_even_when_worker_done_was_already_queued(cold, finish_before_cancel):
    start_cold(cold)
    window, _sub, _match, _entered, proceed, returned = cold
    controller = window._sub_update_controller()
    operation_id = controller.latest
    if finish_before_cancel:
        proceed.set()
        assert returned.wait(5)  # Deliberately do not pump GUI; real queued signal has not been delivered.
    controller.cancel(operation_id)
    finish_cold(cold)
    pump()
    assert not window.sched.tasks
    assert all(o.state == 'cancelled' for o in controller.operations[operation_id].outcomes.values())


@pytest.mark.parametrize('change', ['readonly', 'options', 'store', 'shutdown'])
def test_cold_callback_rechecks_readonly_choices_store_and_window_lifetime(cold, change):
    start_cold(cold)
    window, sub, *_rest = cold
    if change == 'readonly':
        window.subs.read_only = True
    elif change == 'options':
        sub.images, sub.videos = False, True
    elif change == 'store':
        window.subs = SubscriptionStore.load(window.subs.path)
    else:
        window._close_subscription_updates()
    finish_cold(cold)
    pump()
    assert not window.sched.tasks


def test_fast_real_worker_cache_result_is_not_queued_once_inline_and_then_overwritten_as_duplicate(cold, monkeypatch):
    window, sub, _match, _entered, proceed, returned = cold
    original = UC.FnWorker.start

    def start_and_wait(worker):
        original(worker)
        assert returned.wait(5)  # Make the background cache win before the caller resumes its route loop.

    monkeypatch.setattr(UC.FnWorker, 'start', start_and_wait)
    proceed.set()
    assert window.update_subscriptions([sub]) == (0, 1)
    assert not window.sched.tasks
    controller = window._sub_update_controller()
    op = controller.operations[controller.latest]
    assert pump(lambda: not controller.pending)
    assert len(window.sched.tasks) == 1
    outcome = op.outcomes[op.intent.targets[0].token]
    assert outcome.state == 'queued' and outcome.task_id == next(iter(window.sched.tasks))


def test_a_new_manual_content_intent_supersedes_the_blocked_old_token_only(cold):
    start_cold(cold)
    window, sub, *_rest = cold
    controller = window._sub_update_controller()
    old_id = controller.latest
    window.cb_img.setChecked(False)
    window.cb_vid.setChecked(True)
    assert window.update_subscriptions([sub]) == (0, 1)
    new_id = controller.latest
    assert old_id != new_id
    finish_cold(cold)
    assert pump(lambda: not controller.workers)
    assert len(window.sched.tasks) == 1
    task = next(iter(window.sched.tasks.values()))
    assert (task.spec.options.images, task.spec.options.videos) == (False, True)
    assert task._sub_update_operation_id == new_id
    assert all(row.state == 'cancelled' for row in controller.operations[old_id].outcomes.values())


@pytest.mark.parametrize('change', ['readd', 'options'])
def test_replacing_an_invalid_old_warm_token_finishes_the_old_receipt_without_clearing_the_new_one(cold, change):
    start_cold(cold)
    window, sub, match, *_rest = cold
    controller = window._sub_update_controller()
    old_id = controller.latest
    if change == 'readd':
        assert window.subs.remove([sub.key]) == 1
        sites._CACHE[sub.url] = match
        replacement, created = window.subs.add(sub.url)
        assert created and replacement is not sub
        sites._CACHE.pop(sub.url)
        sub = replacement
    sub.images, sub.videos = False, True
    assert window.update_subscriptions([sub]) == (0, 1)
    new_id = controller.latest
    assert controller.pending[sub.key][1] == new_id
    assert controller.operations[old_id].phase == 'complete'
    assert all(row.state in ('changed', 'cancelled') for row in controller.operations[old_id].outcomes.values())
    finish_cold(cold)
    assert pump(lambda: not controller.workers)
    assert len(window.sched.tasks) == 1
    assert next(iter(window.sched.tasks.values()))._sub_update_operation_id == new_id


def test_worker_start_failure_releases_only_its_pending_rows_and_returns_a_truthful_receipt(cold, monkeypatch):
    window, sub, *_rest = cold

    def reject_start(_worker):
        raise RuntimeError('owned thread startup failure')

    monkeypatch.setattr(UC.FnWorker, 'start', reject_start)
    assert window.update_subscriptions([sub]) == (0, 1)
    controller = window._sub_update_controller()
    assert not controller.pending and not controller.workers and not window.sched.tasks
    op = controller.operations[controller.latest]
    assert op.phase == 'complete'
    assert all(row.state == 'error' for row in op.outcomes.values())


@pytest.mark.parametrize('stage', ['route', 'admission'])
def test_late_callback_failure_does_not_leave_a_permanent_preparing_receipt(cold, monkeypatch, stage):
    start_cold(cold)
    window, *_rest = cold
    controller = window._sub_update_controller()
    op = controller.operations[controller.latest]

    def fail(*_args, **_kwargs):
        raise RuntimeError('owned callback ' + stage + ' failure')

    if stage == 'route':
        monkeypatch.setattr(UC, 'subscription_route', fail)
    else:
        monkeypatch.setattr(window, '_queue_subscriptions', fail)
    finish_cold(cold)
    assert pump(lambda: not controller.workers)
    assert not controller.pending and not window.sched.tasks
    assert op.phase == 'complete'
    assert all(row.state == 'error' for row in op.outcomes.values())


def test_ctor_reentry_keeps_the_newer_preview_and_seals_the_outer_captured_operation(window, monkeypatch):
    first, second = add(window, 'OuterConstruct'), add(window, 'InnerConstruct')
    controller = window._sub_update_controller()
    original = UD.SubscriptionUpdateDialog
    nested = []

    def construct(*args, **kwargs):
        widget = original(*args, **kwargs)
        if not nested:
            nested.append('constructing')
            nested[0] = controller.preview([second])
        return widget

    monkeypatch.setattr(UD, 'SubscriptionUpdateDialog', construct)
    outer_id = controller.preview([first])
    assert controller.dialog_operation == nested[0]
    assert controller.operations[outer_id].phase == 'cancelled'
    controller.submit(outer_id)
    assert not window.sched.tasks
    controller.dialog.submit_button.click()
    tasks = tuple(window.sched.tasks.values())
    assert len(tasks) == 1 and tasks[0].spec.url == second.url


def test_partial_submission_failure_keeps_the_actually_created_task_and_never_replays_it(window, monkeypatch):
    first, second = add(window, 'PartialFirst'), add(window, 'PartialSecond')
    controller = window._sub_update_controller()
    operation_id = controller.preview([first, second])
    original = window.sched.try_add
    calls = []

    def add_then_fail(spec, **kwargs):
        calls.append(spec.url)
        if len(calls) == 2:
            raise RuntimeError('owned failure after one actual scheduler admission')
        return original(spec, **kwargs)

    monkeypatch.setattr(window.sched, 'try_add', add_then_fail)
    controller.submit(operation_id)
    controller.submit(operation_id)
    task, = window.sched.tasks.values()
    assert task.spec.url == first.url and task._sub_update_operation_id == operation_id
    op = controller.operations[operation_id]
    outcomes = tuple(op.outcomes[target.token] for target in op.intent.targets)
    assert [(row.state, row.task_id) for row in outcomes] == [('queued', task.id), ('error', '')]
    assert op.phase == 'complete' and calls == [first.url, second.url]


@pytest.mark.parametrize('effect', ['task-details', 'run-completion'])
def test_late_callbacks_after_close_cannot_open_a_task_or_persist_a_run(window, monkeypatch, effect):
    sub = add(window, 'ClosedEffects')
    assert window.update_subscriptions([sub]) == (1, 0)
    task, = window.sched.tasks.values()
    controller = window._sub_update_controller()
    op = controller.operations[controller.latest]
    token = op.intent.targets[0].token
    before, serial = window.subs.path.read_bytes(), window.subs.save_serial
    monkeypatch.setattr(window, '_open_task_results', forbidden)
    controller.close()
    if effect == 'task-details':
        controller.open_task(op.operation_id, token)
    else:
        _finish(window, task, S.FAILED, kind='transient', message='owned close-late completion')
    assert window.subs.path.read_bytes() == before and window.subs.save_serial == serial
    assert (sub.last_run, sub.fail_streak) == (0, 0)


@pytest.mark.parametrize('failure', ['before-admission', 'after-admission'])
def test_mixed_submission_exception_cannot_later_admit_a_cold_row_already_reported_as_error(cold, monkeypatch, failure):
    window, cold_sub, _match, entered, *_rest = cold
    builtin = add(window, 'MixedSubmission')
    controller = window._sub_update_controller()
    operation_id = controller.preview([cold_sub, builtin])
    if failure == 'before-admission':
        original = window.sched.try_add

        def fail_builtin(spec, **kwargs):
            if spec.url == builtin.url:
                raise RuntimeError('owned mixed admission failure')
            return original(spec, **kwargs)

        monkeypatch.setattr(window.sched, 'try_add', fail_builtin)
    else:
        original = controller.bind_task

        def fail_after_admission(op, target, task):
            if task.spec.url == builtin.url:
                raise RuntimeError('owned post-admission presentation failure')
            return original(op, target, task)

        monkeypatch.setattr(controller, 'bind_task', fail_after_admission)
    controller.submit(operation_id)
    assert pump(entered.is_set)
    op = controller.operations[operation_id]
    cold_row = op.intent.targets[0]
    assert op.outcomes[cold_row.token].state == 'error'
    controller.cancel(operation_id)
    finish_cold(cold)
    assert pump(lambda: not controller.workers)
    tasks = tuple(window.sched.tasks.values())
    assert len(tasks) == (1 if failure == 'after-admission' else 0)
    assert all(task.spec.url == builtin.url for task in tasks), 'terminal-error cold row was silently admitted later'
    assert op.outcomes[cold_row.token].state == 'error'
    builtin_row = op.outcomes[op.intent.targets[1].token]
    assert builtin_row.state == ('queued' if tasks else 'error')

