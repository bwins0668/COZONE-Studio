"""Fixed-scope controls use real SQLite transactions, never Qt or external workers."""
import sqlite3
from contextlib import contextmanager
from dataclasses import replace

import pytest

from cozone.core import bulk_dispatch as D, bulk_queue as B, scheduler as S
from cozone.core.bulk_control import BatchControlIntent


@pytest.fixture
def system(og_tmp, monkeypatch):
    monkeypatch.setattr(S.Scheduler, '_loop', lambda self: None)
    monkeypatch.setattr(B, 'OP_CHUNK_ROWS', 2)
    monkeypatch.setattr(D, 'OP_SLICE_SECONDS', 0)
    q = B.BulkQueue(og_tmp / 'queue.db')
    q.ensure_v016_schema()
    q.ensure_v017_schema()
    scheduler = S.Scheduler(lambda: (0, {}), lambda state: None)
    dispatcher = D.BulkDispatcher(q, scheduler)
    dispatcher._prepare()
    yield q, scheduler, dispatcher
    scheduler.shutdown()
    q.close()


def failed(q):
    batch = q.import_text('\n'.join(f'https://x.com/a/status/{i}' for i in range(8)))['id']
    with sqlite3.connect(q.path) as conn:
        conn.execute("UPDATE bulk_items SET status='failed' WHERE batch_id=?", (batch,))
        conn.execute("UPDATE bulk_batches SET status='paused',failed=accepted,pending=0 WHERE id=?", (batch,))
    return batch


def intent(d, batch, action='retry', platform=None, token='one'):
    return BatchControlIntent(token, d.session_epoch, d.store._generation, batch, action, platform)


def test_user_continue_preserves_breaker_and_removed_rows(system):
    q, s, d = system
    batch = failed(q)
    q.hold_platform(batch, 'x', 'user')
    q.hold_platform(batch, 'x', 'need_verify')
    command = intent(d, batch, 'continue_user', 'x')
    assert d.submit_control(command).outcome == 'requested'
    d._apply_actions()
    assert q.platform_holds(batch)[batch]['x'] == ['need_verify']
    assert d.operation_snapshot()[0].outcome == 'applied'
    assert (batch, 'x') in d._held_pairs


@pytest.mark.parametrize('platform', [None, 'x'])
def test_stop_retry_pauses_only_after_commit_and_preserves_partial_work(system, platform):
    q, s, d = system
    batch = failed(q)
    command = intent(d, batch, platform=platform)
    d.submit_control(command)
    d._apply_actions()
    assert q.get_batch(batch)['pending'] == 2
    assert bool(q.unfinished_ops()) == (platform is None)
    assert d.stop_retry_remaining(command.operation_id, d.session_epoch).outcome == 'requested'
    d._apply_actions()
    row = q.get_batch(batch)
    assert (row['pending'], row['failed'], row['status']) == (2, 6, 'paused')
    assert not d._ops and not q.unfinished_ops()
    observation = d.operation_snapshot()[0]
    assert (observation.outcome, observation.phase, observation.done) == ('applied', 'stopped', 2)


def test_old_token_and_store_generation_cannot_stop_a_later_retry(system):
    q, s, d = system
    batch = failed(q)
    old = intent(d, batch)
    d.submit_control(old)
    d._apply_actions()
    d.stop_retry_remaining(old.operation_id, d.session_epoch)
    d._apply_actions()
    newer = intent(d, batch, token='two')
    d.submit_control(newer)
    d._apply_actions()
    before = q.get_batch(batch)['pending']
    d.stop_retry_remaining(old.operation_id, d.session_epoch)
    d._apply_actions()
    assert q.get_batch(batch)['pending'] == before and d._ops
    stale = intent(d, batch, token='stale')
    q._generation += 1
    assert d.submit_control(stale).outcome == 'stale'


@pytest.mark.parametrize('platform', [None, 'x'])
def test_stop_write_failure_rolls_back_batch_and_mark_and_is_retryable(system, monkeypatch, platform):
    q, s, d = system
    batch = failed(q)
    command = intent(d, batch, platform=platform)
    d.submit_control(command)
    d._apply_actions()
    state = d._ops[batch]
    before = q.get_batch(batch)
    original = q._connection
    @contextmanager
    def failing_commit():
        with original() as conn:
            yield conn
            raise sqlite3.OperationalError('synthetic commit failure')
    with monkeypatch.context() as patch:
        patch.setattr(q, '_connection', failing_commit)
        d.stop_retry_remaining(command.operation_id, d.session_epoch)
        d._apply_actions()
    assert q.get_batch(batch) == before
    assert d._ops[batch] is state and state['done'] == 2
    assert d.operation_snapshot()[0].outcome == 'failed'
    assert bool(q.unfinished_ops()) == (platform is None)
    d.stop_retry_remaining(command.operation_id, d.session_epoch)
    d._apply_actions()
    assert d.operation_snapshot()[0].phase == 'stopped'


def test_chunk_commit_failure_does_not_advance_runtime_cursor(system, monkeypatch):
    q, s, d = system
    batch = failed(q)
    command = intent(d, batch)
    d.submit_control(command)
    d._apply_actions()
    state = d._ops[batch]
    before = dict(state)
    original = q._connection
    @contextmanager
    def failing_commit():
        with original() as conn:
            yield conn
            raise sqlite3.OperationalError('synthetic after-write failure')
    with monkeypatch.context() as patch:
        patch.setattr(q, '_connection', failing_commit)
        d._run_ops()
    assert state == before and q.get_batch(batch)['pending'] == 2
    assert d.operation_snapshot()[0].outcome == 'failed'
    d._run_ops()
    assert state['done'] == 4 and q.get_batch(batch)['pending'] == 4


def test_natural_finish_wins_and_old_stop_does_not_pause_an_already_finished_batch(system):
    q, s, d = system
    batch = failed(q)
    q.resume_batch(batch)
    command = intent(d, batch)
    first = d.submit_control(command)
    assert d.submit_control(command) is first
    d._apply_actions()
    for _ in range(10):
        d._run_ops()
    done = d.operation_snapshot()[0]
    assert done.phase == 'completed' and done.done == 8
    assert d.stop_retry_remaining(command.operation_id, d.session_epoch).outcome == 'skipped'
    assert q.get_batch(batch)['status'] == 'ready'
    assert first.outcome == 'requested' and first.phase == 'queued'


def test_control_is_fixed_and_pending_stop_is_merged(system):
    q, s, d = system
    a, b = failed(q), failed(q)
    command = intent(d, a)
    d.submit_control(command)
    assert d.submit_control(replace(command, batch_id=b)).outcome == 'stale'
    d._apply_actions()
    for _ in range(100):
        d.stop_retry_remaining(command.operation_id, d.session_epoch)
    assert d._control_pending == 1
    d._apply_actions()
    assert q.get_batch(b)['failed'] == 8
    assert d.operation_snapshot((b,)) == ()


@pytest.mark.parametrize('platform', ['', 'invented', None])
def test_invalid_user_platform_cannot_release_any_hold(system, platform):
    q, s, d = system
    batch = failed(q)
    q.hold_platform(batch, 'x', 'user')
    if not platform:
        with pytest.raises(ValueError):
            intent(d, batch, 'continue_user', platform)
    else:
        assert d.submit_control(intent(d, batch, 'continue_user', platform)).outcome == 'failed'
    assert q.platform_holds(batch)[batch]['x'] == ['user']


def test_legacy_operation_takeover_invalidates_only_old_stop_token(system):
    q, s, d = system
    batch = failed(q)
    command = intent(d, batch, platform='x')
    d.submit_control(command)
    d._apply_actions()
    d.action(batch, 'cancel')
    d._apply_actions()
    assert d.operation_snapshot()[0].finished
    current = d._ops.get(batch)
    assert d.stop_retry_remaining(command.operation_id, d.session_epoch).outcome == 'skipped'
    assert d._ops.get(batch) is current


def test_schema_is_unchanged_by_controls(system):
    q, s, d = system
    batch = failed(q)
    def schema():
        with sqlite3.connect(q.path) as conn:
            return conn.execute("SELECT name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
    before = schema()
    d.submit_control(intent(d, batch))
    d._apply_actions()
    d.stop_retry_remaining('one', d.session_epoch)
    d._apply_actions()
    assert schema() == before


@pytest.mark.parametrize('action', ['hold_user', 'retry', 'stop'])
def test_a_failed_ui_notification_cannot_rewrite_committed_control_history(system, action):
    q, s, d = system
    batch = failed(q)
    command = intent(d, batch, action='retry' if action == 'stop' else action,
                     platform='x' if action == 'hold_user' else None)
    if action == 'stop':
        d.submit_control(command)
        d._apply_actions()
    def broken_notification(event):
        if 'control' in event:
            raise ValueError('synthetic detached UI callback')
    d.on_update = broken_notification
    if action == 'stop':
        d.stop_retry_remaining(command.operation_id, d.session_epoch)
    else:
        d.submit_control(command)
    d._apply_actions()
    observation = d.operation_snapshot()[0]
    assert observation.outcome == 'applied'
    if action == 'hold_user':
        assert q.platform_holds(batch)[batch]['x'] == ['user']
    elif action == 'retry':
        assert observation.phase == 'running' and q.get_batch(batch)['pending'] == 2
    else:
        assert observation.phase == 'stopped' and not d._ops and not q.unfinished_ops()


def test_hold_readback_failure_preserves_committed_fact_and_blocks_dispatch(system, monkeypatch):
    q, s, d = system
    batch = failed(q)
    command = intent(d, batch, 'hold_user', 'x')
    with monkeypatch.context() as patch:
        def unreadable(*args):
            raise sqlite3.OperationalError('synthetic readback failure after commit')
        patch.setattr(q, 'platform_holds', unreadable)
        d.submit_control(command)
        d._apply_actions()
    assert q.platform_holds(batch)[batch]['x'] == ['user']
    assert (batch, 'x') in d._held_pairs
    assert d.operation_snapshot()[0].outcome == 'applied'


def test_identical_chunk_failure_is_not_notified_on_every_dispatch_tick(system, monkeypatch):
    q, s, d = system
    batch = failed(q)
    d.submit_control(intent(d, batch))
    d._apply_actions()
    seen = []
    d.on_update = seen.append
    def unavailable(*args):
        raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(q, 'step_control_retry', unavailable)
    for _ in range(20):
        d._run_ops()
    assert len([event for event in seen if 'control' in event]) == 1
    assert q.get_batch(batch)['pending'] == 2


def test_legacy_progress_notification_failure_cannot_poison_controlled_retry(system):
    q, s, d = system
    batch = failed(q)
    def broken(event):
        if 'op' in event:
            raise ValueError('synthetic old progress callback failure')
    d.on_update = broken
    d.submit_control(intent(d, batch))
    d._apply_actions()
    assert d.operation_snapshot()[0].outcome == 'applied'
    for _ in range(5):
        d._run_ops()
    assert not d._ops and not d._controlled_ops and not q.unfinished_ops()
    result = d.operation_snapshot()[0]
    assert (result.outcome, result.phase, result.done) == ('applied', 'completed', 8)


@pytest.mark.parametrize('remaining_protection', [False, True])
def test_continue_readback_retries_without_losing_other_platform_protection(system, monkeypatch, remaining_protection):
    q, s, d = system
    batch = failed(q)
    q.hold_platform(batch, 'x', 'user')
    if remaining_protection:
        q.hold_platform(batch, 'x', 'need_verify')
    with monkeypatch.context() as patch:
        def unreadable(*args):
            raise sqlite3.OperationalError('database is locked')
        patch.setattr(q, 'platform_holds', unreadable)
        d.submit_control(intent(d, batch, 'continue_user', 'x'))
        d._apply_actions()
    assert d.operation_snapshot()[0].outcome == 'applied'
    assert (batch, 'x') in d._held_pairs
    assert (batch, 'x') in d._control_hold_refresh
    d._refresh_control_holds()
    assert not d._control_hold_refresh
    assert ((batch, 'x') in d._held_pairs) is remaining_protection


@pytest.mark.parametrize('change', ['generation', 'mark'])
def test_a_superseded_retry_finishes_its_old_card_without_touching_new_database_ownership(system, change):
    q, s, d = system
    batch = failed(q)
    command = intent(d, batch)
    d.submit_control(command)
    d._apply_actions()
    if change == 'generation':
        q._generation += 1
    else:
        with sqlite3.connect(q.path) as conn:
            conn.execute('UPDATE bulk_ops SET started=started+1 WHERE batch_id=?', (batch,))
    before, marks = q.get_batch(batch), q.unfinished_ops()
    d._run_ops()
    result = d.operation_snapshot()[0]
    assert (result.outcome, result.phase) == ('stale', 'completed')
    assert batch not in d._ops and batch not in d._controlled_ops
    assert q.get_batch(batch) == before and q.unfinished_ops() == marks
