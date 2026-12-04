"""Real SQLite reason chronology when the wall clock ties or moves backwards; no schema change."""
from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest

from cozone.core import bulk_queue as BQ


class Clock:
    now = 1000.0

    def time(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture
def held(og_tmp, monkeypatch):
    queue = BQ.BulkQueue(og_tmp / 'holds.sqlite3')
    queue.ensure_v016_schema()
    batch = queue.import_text('https://x.com/someone/status/12345')['id']
    clock = Clock()
    monkeypatch.setattr(BQ, 'time', clock)  # Leave pytest/other modules' real time functions unchanged.
    return queue, batch, clock


@pytest.mark.parametrize('order', [('need_verify', 'need_login'), ('need_login', 'need_verify')])
@pytest.mark.parametrize('backwards', [False, True])
def test_new_reasons_follow_real_insertion_order_for_equal_or_backwards_clock(held, order, backwards):
    queue, batch, clock = held
    assert queue.hold_platform(batch, 'x', order[0]) == 1
    clock.now = 999.0 if backwards else 1000.0
    assert queue.hold_platform(batch, 'x', order[1]) == 1
    assert queue.platform_holds(batch) == {batch: {'x': list(order)}}
    with queue._connection() as conn:
        stamps = [row[0] for row in conn.execute(
            'SELECT since FROM bulk_platform_holds WHERE batch_id=? ORDER BY since', (batch,))]
    assert len(stamps) == 2 and stamps[0] < stamps[1]


def test_repeated_reason_keeps_its_original_stamp_and_position(held):
    queue, batch, clock = held
    queue.hold_platform(batch, 'x', 'need_verify')
    clock.now += 1.0
    queue.hold_platform(batch, 'x', 'need_login')
    with queue._connection() as conn:
        before = list(map(tuple, conn.execute('SELECT * FROM bulk_platform_holds ORDER BY since')))
    clock.now += 100.0
    queue.hold_platform(batch, 'x', 'need_verify')
    with queue._connection() as conn:
        after = list(map(tuple, conn.execute('SELECT * FROM bulk_platform_holds ORDER BY since')))
    assert after == before
    assert queue.platform_holds(batch) == {batch: {'x': ['need_verify', 'need_login']}}


def test_released_then_readded_reason_follows_the_remaining_reason(held):
    queue, batch, _clock = held
    queue.hold_platform(batch, 'x', 'need_verify')
    queue.hold_platform(batch, 'x', 'need_login')
    assert queue.release_platform(batch, 'x', 'need_verify') == 1
    queue.hold_platform(batch, 'x', 'need_verify')
    assert queue.platform_holds(batch) == {batch: {'x': ['need_login', 'need_verify']}}
    assert queue.release_platform_everywhere('x', ('need_login',)) == [batch]
    assert queue.platform_holds(batch) == {batch: {'x': ['need_verify']}}


def test_equal_clock_chronology_survives_a_new_reader_and_keeps_frozen_v016_schema(held):
    queue, batch, _clock = held
    with queue._connection() as conn:
        before = conn.execute("SELECT sql FROM sqlite_master WHERE name='bulk_platform_holds'").fetchone()[0]
    queue.hold_platform(batch, 'x', 'need_verify')
    queue.hold_platform(batch, 'x', 'need_login')
    reopened = BQ.BulkQueue(queue.path)
    assert reopened.platform_holds(batch) == {batch: {'x': ['need_verify', 'need_login']}}
    with reopened._connection() as conn:
        after = conn.execute("SELECT sql FROM sqlite_master WHERE name='bulk_platform_holds'").fetchone()[0]
    assert before == after and 'WITHOUT ROWID' in after


def test_two_real_sqlite_writers_share_the_same_clock_without_equal_reason_stamps(held):
    queue, batch, _clock = held
    barrier = threading.Barrier(2)

    def hold(reason):
        writer = BQ.BulkQueue(queue.path)
        barrier.wait(timeout=5)
        return writer.hold_platform(batch, 'x', reason)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(hold, reason) for reason in ('need_verify', 'need_login')]
        assert [f.result(timeout=15) for f in futures] == [1, 1]
    with queue._connection() as conn:
        rows = list(conn.execute('SELECT reason,since FROM bulk_platform_holds ORDER BY since'))
    assert len(rows) == 2 and len({row[1] for row in rows}) == 2
    assert queue.platform_holds(batch)[batch]['x'] == [row[0] for row in rows]


@pytest.mark.parametrize('user_first', [False, True])
@pytest.mark.parametrize('backwards', [False, True])
def test_user_pause_and_breaker_entry_points_share_one_persisted_chronology(held, user_first, backwards):
    queue, batch, clock = held

    def user():
        assert queue.control_user_hold(batch, 'x', True, queue._generation) == 1

    def breaker():
        assert queue.hold_platform(batch, 'x', 'need_verify') == 1

    first, second = (user, breaker) if user_first else (breaker, user)
    first()
    clock.now = 999.0 if backwards else 1000.0
    second()
    expected = ['user', 'need_verify'] if user_first else ['need_verify', 'user']
    assert queue.platform_holds(batch) == {batch: {'x': expected}}
    with queue._connection() as conn:
        stamps = [row[0] for row in conn.execute('SELECT since FROM bulk_platform_holds ORDER BY since')]
    assert stamps[0] < stamps[1]
    assert queue.control_user_hold(batch, 'x', True, queue._generation) == 0
    assert queue.platform_holds(batch) == {batch: {'x': expected}}
    assert queue.control_user_hold(batch, 'x', False, queue._generation) == 1
    assert queue.platform_holds(batch) == {batch: {'x': ['need_verify']}}
