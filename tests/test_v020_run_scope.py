"""Historical run results identify their actual owners, not all current problems with matching IDs."""
import copy

import pytest

from cozone.core import run_summary as RS
from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.task_control import task_scope_identity


@pytest.fixture
def sched(monkeypatch, fresh_appdata):
    monkeypatch.setattr(S.Scheduler, '_loop', lambda self: None)
    scheduler = S.Scheduler(lambda: (0, {}), lambda state: None)
    yield scheduler
    scheduler.shutdown()


def task(sched, name, status, started=0):
    state = sched.add(TaskSpec(f'https://example.test/{name}', 'sites', 'single', 'synthetic'))
    state.status, state.started = status, started
    return state


def finished_run(sched):
    mine = task(sched, 'this-run', S.RUNNING, 1)
    old = task(sched, 'old-problem', S.FAILED)
    tracker = RS.RunTracker(since=0, quiet=0)
    assert tracker.observe(10, [mine, old]) is None
    mine.status = S.FAILED
    summary = tracker.observe(11, [mine, old])
    return tracker, mine, old, summary, tracker.scope_for(summary)


def test_scope_contains_this_run_only_and_does_not_change_legacy_summary_counts(sched):
    tracker, mine, old, summary, scope = finished_run(sched)
    assert summary.total == summary.needs == 1 and summary.counts['failed'] == 1
    assert scope.task_ids == scope.attention_ids == (mine.id,)
    assert tuple(r.task_id for r in scope.attention_refs) == (mine.id,)
    ref = scope.refs[0]
    assert (ref.owner_token, ref.membership, ref.attempt_epoch) == task_scope_identity(mine)
    assert old.id not in scope.task_ids
    equal_value = RS.Summary(summary.text, summary.total, summary.counts, summary.needs, summary.new_files,
                             summary.ended_at, summary.events, summary.waiting)
    assert equal_value == summary and tracker.scope_for(equal_value) is None


def test_removed_task_result_remains_historical_without_reinserting_a_row(sched):
    mine = task(sched, 'removed', S.RUNNING, 1)
    tracker = RS.RunTracker(since=0, quiet=0)
    tracker.observe(10, [mine])
    mine.status = S.FAILED
    tracker.remember([mine])
    sched.tasks.pop(mine.id)
    summary = tracker.observe(11, [])
    scope = tracker.scope_for(summary)
    assert summary.total == summary.needs == 1 and scope.attention_ids == (mine.id,)
    assert mine.id not in sched.tasks and scope.refs[0].owner_token


@pytest.mark.parametrize('change', ['replace', 'remove_restore', 'retry'])
def test_historical_ref_does_not_match_a_new_owner_membership_or_attempt(sched, change):
    _tracker, mine, _old, _summary, scope = finished_run(sched)
    ref = scope.refs[0]
    before = (ref.owner_token, ref.membership, ref.attempt_epoch)
    if change == 'replace':
        mine = copy.deepcopy(mine)
        sched.tasks[mine.id] = mine
    elif change == 'remove_restore':
        sched.tasks.pop(mine.id)
        sched.tasks[mine.id] = mine
    else:
        sched.retry(mine.id)
    assert task_scope_identity(mine) != before
    assert (ref.owner_token, ref.membership, ref.attempt_epoch) == before


def test_scoped_wait_text_excludes_older_queued_rows_and_does_not_invent_an_eta(sched):
    mine = task(sched, 'waiting-this-run', S.RUNNING, 1)
    old = task(sched, 'never-started', S.QUEUED)
    tracker = RS.RunTracker(since=0, quiet=0)
    tracker.observe(10, [mine, old])
    mine.status = S.QUEUED
    summary = tracker.observe(11, [mine, old], queue_paused=True)
    scope = tracker.scope_for(summary)
    assert summary.waiting == RS.WAIT_QUEUE.format(n=2)
    assert scope.waiting == RS.WAIT_QUEUE.format(n=1) and scope.waiting_ids == (mine.id,)
    shown = RS.scoped_text(summary, scope)
    assert shown.startswith('本次下载结果：') and RS.WAIT_QUEUE.format(n=1) in shown
    assert RS.WAIT_QUEUE.format(n=2) not in shown and '预计' not in shown
    assert summary.text.startswith(RS.TITLE)


def test_unowned_external_states_never_produce_a_wildcard_scope():
    state = S.TaskState(TaskSpec('https://example.test/external', 'sites', 'single', 'synthetic'))
    state.status, state.started = S.RUNNING, 1
    tracker = RS.RunTracker(since=0, quiet=0)
    tracker.observe(10, [state])
    state.status = S.FAILED
    summary = tracker.observe(11, [state])
    assert summary.needs == 1 and tracker.scope_for(summary) is None


def test_later_summary_does_not_rebind_an_already_captured_scope(sched):
    tracker, mine, _old, first, first_scope = finished_run(sched)
    later = task(sched, 'later', S.RUNNING, 12)
    tracker.observe(12, [mine, later])
    later.status = S.FAILED
    second = tracker.observe(13, [mine, later])
    assert tracker.scope_for(first) is None
    assert tracker.scope_for(second).attention_ids == (later.id,)
    assert first_scope.attention_ids == (mine.id,)
