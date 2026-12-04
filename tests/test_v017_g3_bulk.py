"""v0.17 G3: the bulk queue's fast write path and what it remembers across a restart.

* a link classify cannot read is one 「无法识别」 line, never the end of a batch;
* 取消 / 移除 / 重试失败 run in chunks of at most OP_CHUNK_ROWS rows (one transaction each), the counts right after
  every chunk, no new status value; one cut short (a killed program) goes on from bulk_ops at the next start;
* 重试失败 is one set-based UPDATE per chunk; a row whose link is active elsewhere stays failed with a note;
* two dispatcher rounds on one database: the fifth equal refusal after a restart still holds the platform, the first
  paced row after a restart still waits its gap, a batch told before is remembered;
* the dispatcher reports an operation's progress and keeps one connection on its thread, closed when it stops.
"""
from __future__ import annotations

import random
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from cozone.core import bulk_dispatch as BD
from cozone.core import bulk_queue as BQ
from cozone.core.bulk_queue import BulkQueue
from cozone.core.scheduler import Scheduler
from cozone.core.task_state import DONE, NEED_LOGIN, QUEUED, RUNNING

IG = "https://www.instagram.com/p/G3v{i:06d}/"
XL = "https://x.com/someone/status/3{i:018d}"


def links(fmt, n, start=0):
    return [fmt.format(i=i) for i in range(start, start + n)]


def _new(path) -> BulkQueue:
    q = BulkQueue(path)
    q.ensure_v016_schema()
    q.ensure_v017_schema()
    return q


def _rows(path, sql, *args):
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def _consistent(q, batch_id):
    """The batch's counters equal its rows."""
    b = q.get_batch(batch_id)
    real = dict(_rows(q.path, "SELECT status,COUNT(*) FROM bulk_items WHERE batch_id=? GROUP BY status", batch_id))
    for s in BQ.ITEM_STATUSES:
        assert b[s] == real.get(s, 0), (s, b[s], real)


# ====================================================================== import
def test_one_bad_link_among_a_thousand_good_ones_is_one_invalid_line(og_tmp):
    q = _new(og_tmp / "q.db")
    text = "\n".join(links(IG, 1000) + ["[https://www.instagram.com]", "http://[x/oops"])
    b = q.import_text(text)
    assert b["status"] in ("paused", "ready") and b["accepted"] == 1000 and b["invalid"] == 2, b


# ====================================================================== chunked operations
def test_a_cancel_runs_in_chunks_with_the_counts_right_after_each(og_tmp):
    q = _new(og_tmp / "q.db")
    b = q.import_text("\n".join(links(IG, 12_000)))["id"]
    q.resume_batch(b)
    state = q.begin_op(b, "cancel")
    assert q.get_batch(b)["status"] == "canceled" and not q.claim(10), "claims stop at once"
    assert _rows(q.path, "SELECT op,cursor FROM bulk_ops WHERE batch_id=?", b) == [("cancel", 0)]
    steps = 0
    while not q.step_op(state, rows=5_000):
        steps += 1
        _consistent(q, b)
        assert _rows(q.path, "SELECT cursor FROM bulk_ops WHERE batch_id=?", b)[0][0] == state["cursor"]
    assert steps == 2 and state["done"] == 12_000 and state["total"] == 12_000
    _consistent(q, b)
    assert q.get_batch(b)["canceled"] == 12_000 and q.get_batch(b)["pending"] == 0
    assert _rows(q.path, "SELECT COUNT(*) FROM bulk_ops")[0][0] == 0


def test_a_cancel_cut_short_goes_on_at_the_next_start(og_tmp):
    path = og_tmp / "q.db"
    q = _new(path)
    b = q.import_text("\n".join(links(IG, 7_000)))["id"]
    q.resume_batch(b)
    state = q.begin_op(b, "cancel")
    assert q.step_op(state, rows=3_000) is False                # (then the program is killed)
    q2 = BulkQueue(path)
    ops = q2.unfinished_ops()
    assert [(o["batch_id"], o["op"]) for o in ops] == [(b, "cancel")] and ops[0]["cursor"] == state["cursor"]
    q2.run_op(ops[0])
    _consistent(q2, b)
    assert q2.get_batch(b)["canceled"] == 7_000 and q2.unfinished_ops() == []


def test_a_delete_cut_short_goes_on_and_v016_could_finish_it_too(og_tmp):
    path = og_tmp / "q.db"
    q = _new(path)
    b = q.import_text("\n".join(links(IG, 9_000)))["id"]
    q.pause_batch(b)
    state = q.begin_op(b, "delete")                            # (a paused batch: it may be removed)
    assert state is not None
    q.step_op(state, rows=5_000)                               # the pending rows: half canceled
    q.step_op(state, rows=5_000)                               # all canceled
    q.step_op(state, rows=5_000)                               # 5,000 rows deleted
    left = _rows(path, "SELECT COUNT(*) FROM bulk_items WHERE batch_id=?", b)[0][0]
    assert left == 4_000 and q.get_batch(b)["status"] == "canceled"
    # what v0.16 does with such a batch: a canceled batch without claimed rows, deleted in one statement
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA foreign_keys=ON")
    assert conn.execute("SELECT status,claimed FROM bulk_batches WHERE id=?", (b,)).fetchone() == ("canceled", 0)
    conn.close()
    q2 = BulkQueue(path)
    op = q2.unfinished_ops()[0]
    q2.run_op(op)
    assert q2.get_batch(b) is None and _rows(path, "SELECT COUNT(*) FROM bulk_items")[0][0] == 0
    assert _rows(path, "SELECT COUNT(*) FROM bulk_ops")[0][0] == 0


def test_delete_still_refuses_a_running_batch(og_tmp):
    q = _new(og_tmp / "q.db")
    b = q.import_text("\n".join(links(IG, 3)))["id"]
    q.resume_batch(b)
    assert q.delete_batch(b) is False and q.get_batch(b)["status"] == "ready"


def test_retry_is_set_based_and_a_link_active_elsewhere_stays_failed(og_tmp):
    q = _new(og_tmp / "q.db")
    b1 = q.import_text("\n".join(links(IG, 6_000)))["id"]
    q.resume_batch(b1)
    claimed = []
    while True:
        got = q.claim(500)
        if not got:
            break
        claimed += got
    for it in claimed:
        q.settle(it.id, "failed", "x")
    _consistent(q, b1)
    b2 = q.import_text(IG.format(i=7))["id"]                   # the same link waits in another batch
    q.resume_batch(b2)
    state = q.begin_op(b1, "retry")
    chunks = 1
    while not q.step_op(state, rows=5_000):
        chunks += 1
    assert chunks == 2 and state["done"] == 5_999
    _consistent(q, b1)
    stuck = _rows(q.path, "SELECT status,error FROM bulk_items WHERE batch_id=? AND url=?", b1, IG.format(i=7))
    assert stuck == [("failed", "已有同链接任务排队或执行，请结束后重试")]
    assert q.retry_failed(b1) == 0 and q.get_batch(b1)["status"] == "ready"


def test_without_the_v017_tables_an_operation_is_one_transaction_as_before(og_tmp):
    q = BulkQueue(og_tmp / "q.db")                             # (ensure_v017_schema never ran)
    b = q.import_text("\n".join(links(IG, 50)))["id"]
    q.resume_batch(b)
    assert q.cancel_batch(b) == [] and q.get_batch(b)["canceled"] == 50
    assert all(not v for v in q.schema_v017().values())


# ====================================================================== the dispatcher across a restart
@pytest.fixture
def rounds(og_tmp, fresh_appdata):
    made = []
    path = og_tmp / "bulk.db"

    def build(*, limits=None, pacing=None, clock=None, breaker=5):
        store = BulkQueue(path)
        store.recover_claims()
        sched = Scheduler(lambda: (6, dict(limits or {})), lambda st: None)
        sched.paused = True
        if clock is not None:
            sched.clock = clock
        box = SimpleNamespace(store=store, sched=sched, updates=[])
        box.d = BD.BulkDispatcher(store, sched, on_update=box.updates.append, pacing=pacing, breaker=breaker,
                                  rng=random.Random(3))
        made.append(box)
        return box

    yield build
    for box in made:
        box.d.stop()
        box.sched.shutdown()


def resident(box, platform=None):
    return [box.sched.tasks[t] for t in box.d.task_ids
            if t in box.sched.tasks and (platform is None or box.sched.tasks[t].spec.platform == platform)]


def refuse(box, n, platform="instagram"):
    for _ in range(n):
        rows = [st for st in resident(box, platform) if st.status == QUEUED]
        assert rows
        rows[0].status, rows[0].message = NEED_LOGIN, "需要登录"
        box.d.tick()


def _end(box):
    box.d.checkpoint()
    box.d.stop()
    box.sched.shutdown()


def test_the_fifth_refusal_after_a_restart_still_holds_the_platform(rounds):
    one = rounds(limits={"instagram": 1})
    b = one.store.import_text("\n".join(links(IG, 40)))["id"]
    one.store.resume_batch(b)
    one.d.tick()
    refuse(one, 4)
    assert not [u for u in one.updates if "breaker" in u]
    assert _rows(one.store.path, "SELECT refusal,n FROM bulk_streak") == [("need_login", 4)]
    _end(one)
    two = rounds(limits={"instagram": 1})
    two.d.tick()
    assert two.d._streak[(b, "instagram")] == ("need_login", 4)
    refuse(two, 1)
    breakers = [u["breaker"] for u in two.updates if "breaker" in u]
    assert len(breakers) == 1 and breakers[0]["refusals"] == 5
    assert _rows(two.store.path, "SELECT COUNT(*) FROM bulk_streak")[0][0] == 0


def test_a_success_ends_the_saved_run(rounds):
    one = rounds(limits={"instagram": 1})
    b = one.store.import_text("\n".join(links(IG, 20)))["id"]
    one.store.resume_batch(b)
    one.d.tick()
    refuse(one, 3)
    st = next(st for st in resident(one, "instagram") if st.status == QUEUED)
    st.status = DONE
    one.d.tick()
    assert _rows(one.store.path, "SELECT COUNT(*) FROM bulk_streak")[0][0] == 0


def test_the_first_paced_row_after_a_restart_still_waits_its_gap(rounds):
    now = [1_800_000_000.0]
    pace = {"instagram": {"gap_s": (30, 30), "daily_cap": 0}}
    one = rounds(limits={"instagram": 1}, pacing=pace.get, clock=lambda: now[0])
    b = one.store.import_text("\n".join(links(IG, 10)))["id"]
    one.store.resume_batch(b)
    one.d.tick()
    first = resident(one, "instagram")[0]
    first.status = RUNNING
    one.d.tick()                                               # (its start: the gap begins)
    assert _rows(one.store.path, "SELECT platform,last_start,gap FROM bulk_runtime") == [("instagram", now[0], 30.0)]
    first.status = DONE
    one.d.tick()
    _end(one)
    now[0] += 10
    two = rounds(limits={"instagram": 1}, pacing=pace.get, clock=lambda: now[0])
    two.d.tick()
    assert not resident(two, "instagram"), "20 s of the gap are left"
    now[0] += 25
    two.d._claim_at = 0.0
    two.d.tick()
    assert len(resident(two, "instagram")) == 1


def test_a_batch_told_before_a_restart_is_remembered(rounds):
    one = rounds(limits={"x": 3})
    b = one.store.import_text("\n".join(links(XL, 2)))["id"]
    one.store.resume_batch(b)
    one.d.tick()
    for st in resident(one):
        st.status = DONE
    one.d.tick()
    assert [u["finished"]["batch_id"] for u in one.updates if "finished" in u] == [b]
    _end(one)
    two = rounds(limits={"x": 3})
    two.d.tick()
    assert b in two.d._told_done and two.store.bulk_state()["told"] == {b}


def test_the_dispatcher_runs_a_big_cancel_in_slices_and_reports_its_progress(rounds, monkeypatch):
    monkeypatch.setattr(BD, "OP_SLICE_SECONDS", 0.0)            # (one chunk per pass)
    monkeypatch.setattr(BD, "OP_EVENT_SECONDS", 0.0)
    monkeypatch.setattr(BQ, "OP_CHUNK_ROWS", 4_000)
    box = rounds(limits={"instagram": 1})
    b = box.store.import_text("\n".join(links(IG, 10_000)))["id"]
    box.d.tick()                                                # (prepared; four rows claimed)
    box.d.action(b, "cancel")
    box.d.tick()
    passes = 0
    while box.d._ops:
        box.d.tick()
        passes += 1
        assert passes < 20
    ops = [u["op"] for u in box.updates if "op" in u]
    assert len(ops) >= 3 and ops[-1]["finished"] and ops[-1]["done"] >= 9_996 and ops[-1]["op"] == "cancel"
    assert [o["done"] for o in ops if not o["finished"]] == sorted(o["done"] for o in ops if not o["finished"])
    assert box.store.get_batch(b)["pending"] == 0 and box.store.get_batch(b)["canceled"] >= 9_996


def test_the_dispatcher_thread_keeps_one_connection_and_closes_it(rounds, monkeypatch):
    box = rounds(limits={"x": 3})
    opened, dropped = [], []
    real_open, real_drop = box.store._open, box.store.drop_connection

    def counting():
        opened.append(threading.current_thread().name)
        return real_open()

    def dropping():
        dropped.append((threading.current_thread().name, getattr(box.store._tls, "conn", None) is not None))
        real_drop()

    monkeypatch.setattr(box.store, "_open", counting)
    monkeypatch.setattr(box.store, "drop_connection", dropping)
    box.store.resume_batch(box.store.import_text("\n".join(links(XL, 5)))["id"])
    box.d.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and len(resident(box)) < 5:
        time.sleep(0.02)
    time.sleep(0.6)                                            # (a few more passes)
    assert box.d.stop()
    assert len(resident(box)) == 5
    assert opened.count("bulk-queue") == 1, opened
    assert dropped == [("bulk-queue", True)]
    box.store.platform_counts("x")                             # (the bulk manager's reader opens)
    assert box.store._read_conn is not None
    box.store.close()
    assert box.store._read_conn is None
