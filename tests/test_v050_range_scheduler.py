"""v0.50 P7 弹性分片调度：分片规划/认领对半切/看门狗慢速抢占（纯逻辑）。"""
from __future__ import annotations

from cozone.core import range_scheduler as RS


def test_plan_small_file_single_stream():
    assert RS.plan_chunks(1024, 4) == [(0, -1)]
    assert RS.plan_chunks(4 * 1024 * 1024, 4) == [(0, -1)]  # <= 2x MIN_CHUNK


def test_plan_large_file_equal_split():
    total = 10 * 1024 * 1024
    ranges = RS.plan_chunks(total, 4)
    assert len(ranges) == 4
    assert ranges[0][0] == 0 and ranges[-1][1] == total - 1
    assert all(e - s + 1 >= RS.MIN_CHUNK for s, e in ranges)
    # contiguous, no gaps/overlaps
    for (s1, e1), (s2, e2) in zip(ranges, ranges[1:]):
        assert s2 == e1 + 1


def test_plan_connections_capped_by_size():
    total = 5 * 1024 * 1024  # only 2 chunks of >=2MB fit
    assert len(RS.plan_chunks(total, 8)) == 2


def test_claim_takes_unclaimed_then_steals_half():
    sched = RS.ChunkScheduler.from_plan(10 * 1024 * 1024, 2)
    a = sched.claim()
    b = sched.claim()
    assert a.index == 0 and b.index == 1 and a.claimed and b.claimed
    a.received = a.length // 2          # a half done (~2.5MB left); b full 5MB left -> steal from b
    original_b_end = b.end
    stolen = sched.claim()
    assert stolen is not None and stolen.claimed
    assert stolen.start == b.start + (original_b_end - b.start + 1) // 2
    assert stolen.end == original_b_end
    assert b.end == stolen.start - 1


def test_complete_and_totals():
    sched = RS.ChunkScheduler.from_plan(8 * 1024 * 1024, 2)
    a, b = sched.claim(), sched.claim()
    a.received = a.length
    sched.complete(a)
    assert a.done and not sched.all_done()
    b.received = b.length
    sched.complete(b)
    assert sched.all_done()
    assert sched.received_total() == 8 * 1024 * 1024


def _active(sched, speed, runtime, remaining=None):
    for c in sched.chunks:
        c.claimed = True
        c.speed = speed
        c.runtime = runtime
        c.last_sample_time = 100.0
        if remaining is not None and c.end >= 0:
            c.received = c.length - remaining


def test_slow_marks_threshold_and_cap():
    sched = RS.ChunkScheduler.from_plan(20 * 1024 * 1024, 4)
    for _ in range(4):
        sched.claim()
    for i, c in enumerate(sched.chunks[:4]):
        c.speed = 1000 if i == 0 else 100000  # one slow, three fast
        c.runtime = 20.0
        c.last_sample_time = 100.0
        c.received = 0
    marks = sched.slow_marks(100.0)
    assert len(marks) == 1 and marks[0].index == 0  # avg~75k, threshold~37k; 1k slow


def test_preempt_cap_and_cooldown():
    sched = RS.ChunkScheduler.from_plan(20 * 1024 * 1024, 2)
    c = sched.chunks[0]
    c.claimed = True
    c.speed = 1000
    c.runtime = 20.0
    c.received = 0
    c.end = c.start + 10 * 1024 * 1024 - 1
    now = 100.0
    for _ in range(RS.MAX_PREEMPTS):
        c.last_preempt = now - RS.PREEMPT_COOLDOWN - 1
        c.runtime = 20.0
        c.speed = 1000  # still slow after reconnect
        marks = sched.slow_marks(now)
        assert c in marks
        sched.preempt(c, now)
        now += RS.PREEMPT_COOLDOWN + 1
    assert c.preempts == RS.MAX_PREEMPTS
    c.last_preempt = now - RS.PREEMPT_COOLDOWN - 1
    c.runtime = 20.0
    c.speed = 1000
    assert c not in sched.slow_marks(now)  # cap reached


def test_tail_relaxation():
    sched = RS.ChunkScheduler.from_plan(20 * 1024 * 1024, 2)
    c = sched.chunks[0]
    c.claimed = True
    c.speed = 1000
    c.runtime = 5.0  # < 15s normal, >= 3s tail
    c.received = c.length - 32 * 1024  # 32KB remaining >= 16KB tail
    assert c not in sched.slow_marks(100.0, tail=False)
    assert c in sched.slow_marks(100.0, tail=True)