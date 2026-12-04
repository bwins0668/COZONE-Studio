"""Independent deterministic forms of audit017 bulk-1..8 and data-7; no real accounts or network."""
from __future__ import annotations

import json
import sqlite3

import pytest

from cozone.core import bulk_dispatch as D, bulk_queue as B, scheduler as S


@pytest.fixture
def system(og_tmp, monkeypatch):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    monkeypatch.setattr(B, "OP_CHUNK_ROWS", 2)
    monkeypatch.setattr(D, "OP_SLICE_SECONDS", 0)
    q = B.BulkQueue(og_tmp / "queue.db")
    q.ensure_v016_schema()
    q.ensure_v017_schema()
    s = S.Scheduler(lambda: (0, {}), lambda st: None)
    events = []
    d = D.BulkDispatcher(q, s, on_update=events.append)
    d._prepare()
    yield q, s, d, events
    s.shutdown()
    q.close()


def failed(q):
    text = "\n".join([f"https://x.com/a/status/{i}" for i in range(6)] +
                     [f"https://www.instagram.com/p/ABC{i}/" for i in range(6)])
    b = q.import_text(text)["id"]
    with sqlite3.connect(q.path) as c:
        c.execute("UPDATE bulk_items SET status='failed' WHERE batch_id=?", (b,))
        c.execute("UPDATE bulk_batches SET status='paused',failed=accepted,pending=0 WHERE id=?", (b,))
    return b


@pytest.mark.parametrize("first,second", [(None, "instagram"), ("x", "instagram")])
def test_two_retry_requests_finish_without_overwriting_each_other(system, first, second):
    q, s, d, events = system
    b = failed(q)
    d._begin_op(b, "retry", first)
    d._begin_op(b, "retry", second)
    for _ in range(30):
        d._run_ops()
    assert q.get_batch(b)["failed"] == 0
    assert not d._ops and not q.unfinished_ops()


def test_an_unmarked_platform_retry_cannot_change_a_full_retry_mark(system):
    q, s, d, events = system
    b = failed(q)
    full = q.begin_op(b, "retry")
    q.step_op(full, rows=2)
    before = q.unfinished_ops()[0]["cursor"]
    part = q.begin_op(b, "retry", "instagram")
    q.run_op(part)
    assert q.unfinished_ops()[0]["cursor"] == before


def test_a_rollback_modified_batch_does_not_resume_a_stale_retry(system):
    q, s, d, events = system
    b = failed(q)
    state = q.begin_op(b, "retry")
    q.step_op(state, rows=2)
    with sqlite3.connect(q.path) as c:
        c.execute("UPDATE bulk_items SET status='failed' WHERE batch_id=?", (b,))
        c.execute("UPDATE bulk_batches SET status='complete',failed=accepted,pending=0,"
                  "updated_at=updated_at+10 WHERE id=?",
                  (b,))
    assert q.unfinished_ops() == []
    assert q.get_batch(b)["failed"] == 12


def test_a_stale_complete_retry_is_held_before_startup_recovery(system):
    q, s, d, events = system
    b = failed(q)
    state = q.begin_op(b, "retry")
    q.step_op(state, rows=2)
    with sqlite3.connect(q.path) as c:
        c.execute("UPDATE bulk_batches SET status='complete' WHERE id=?", (b,))
    held = q.hold_ready_batches()
    assert held == [(b, 12)]
    restored = D.BulkDispatcher(q, s, startup_held=[b])
    for _ in range(15):
        restored.tick()
    assert not s.tasks and q.get_batch(b)["status"] == "paused"
    assert q.startup_held() == [(b, 12)]


def test_unknown_platforms_stay_pending_in_fair_and_plain_claims(system):
    q, s, d, events = system
    b = q.import_text("https://x.com/a/status/1")["id"]
    with sqlite3.connect(q.path) as c:
        c.execute("UPDATE bulk_items SET platform='future-platform' WHERE batch_id=?", (b,))
        c.execute("UPDATE bulk_batches SET platforms=? WHERE id=?", (json.dumps({"future-platform": 1}), b))
    assert q.claim(5, quotas={"x": 4}, resident={}) == []
    assert q.claim(5) == []
    assert q.get_batch(b)["pending"] == 1


def test_cancel_progress_after_restart_is_total_or_explicitly_remaining(system):
    q, s, d, events = system
    b = q.import_text("\n".join(f"https://x.com/a/status/{i}" for i in range(8)))["id"]
    state = q.begin_op(b, "cancel")
    q.step_op(state, rows=2)
    assert q.summary()["pending"] == 0
    resumed = q.unfinished_ops()[0]
    q.run_op(resumed)
    assert resumed["done"] == 8 or resumed.get("remaining_only") is True


def test_ops_schema_adds_exactly_one_version_column_without_rewriting_the_legacy_shape(og_tmp):
    q = B.BulkQueue(og_tmp / "old.db")
    q.ensure_v017_schema()
    with sqlite3.connect(q.path) as c:
        before = c.execute("PRAGMA table_info(bulk_ops)").fetchall()
    q.ensure_op_metadata()
    with sqlite3.connect(q.path) as c:
        after = c.execute("PRAGMA table_info(bulk_ops)").fetchall()
    assert after[:len(before)] == before and [r[1] for r in before] == ["batch_id", "op", "cursor", "started"]
    assert len(after) == len(before) + 1 and after[-1][1:5] == ("batch_updated", "REAL", 1, "0")
    q.close()


def test_this_versions_claim_and_startup_recovery_do_not_invalidate_its_retry(system):
    q, s, d, events = system
    b = failed(q)
    state = q.begin_op(b, "retry")
    q.step_op(state, rows=2)
    q.resume_batch(b)
    assert len(q.claim(1)) == 1
    q.recover_claims()
    assert q.unfinished_ops()[0]["cursor"] == state["cursor"]


def test_an_unversioned_old_retry_is_not_blindly_replayed_after_a_rollback(system):
    q, s, d, events = system
    b = failed(q)
    with sqlite3.connect(q.path) as c:
        c.execute("INSERT INTO bulk_ops(batch_id,op,cursor,started) VALUES (?,'retry',2,1)", (b,))
    assert q.unfinished_ops() == [] and q.get_batch(b)["failed"] == 12


def test_resumed_operation_text_explicitly_names_remaining_rows():
    from types import SimpleNamespace
    from cozone.gui.bulk_dialog import BulkDialog

    shown = []
    dialog = SimpleNamespace(_closed=False, _import_worker=None, _set_progress=shown.append)
    text = BulkDialog.show_operation(dialog, {"op": "cancel", "done": 6, "total": 6,
                                             "finished": True, "remaining_only": True})
    assert "剩余的 6 条" in text and shown == [text]
