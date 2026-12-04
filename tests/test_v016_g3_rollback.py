"""v0.16 G3: going back to v0.15 (6c76890, a git archive of it) with a bulk_queue database v0.16 used for real - the new
index and the partial index of held rows, rows the user took out of the main list, a platform held by the breaker, a
batch held at start-up, daily start counts.  v0.15 opens it, counts it as v0.16 does, claims and dispatches from it
(it ignores the holds: documented in 「回退到 v0.15 时」) and resumes the held batch; v0.16 reads it again
afterwards."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys

from cozone.core.bulk_queue import BulkQueue
from tests.test_v016_pins import _old_tree
from tools.archive_package import package_at

CHILD = r'''
import json, sys
from importlib import import_module
tree, db, package = sys.argv[1:4]
sys.path.insert(0, tree)
BulkQueue = import_module(f"{package}.core.bulk_queue").BulkQueue
BulkDispatcher = import_module(f"{package}.core.bulk_dispatch").BulkDispatcher
Scheduler = import_module(f"{package}.core.scheduler").Scheduler
q = BulkQueue(db)
out = {"counts": {b["name"]: b["counts"] for b in q.list_batches(100)}}
out["claimed"] = sorted(i.url for i in q.claim(4))
held = [b["id"] for b in q.list_batches(100) if b["status"] == "paused"]
out["resumed"] = [len(q.resume_batch(b)) for b in held]
out["after"] = {b["name"]: b["status"] for b in q.list_batches(100)}
sched = Scheduler(lambda: (0, {}), lambda st: None)
sched.paused = True
d = BulkDispatcher(q, sched, window=7, chunk=7)
d.tick()
out["dispatched"] = len(d.task_ids)
d.stop()
sched.shutdown()
d.checkpoint()
out["end"] = q.counts()
print("@@OUT " + json.dumps(out, ensure_ascii=False), flush=True)
'''


def test_v015_reads_claims_dispatches_and_resumes_a_database_v016_used(og_tmp, child_env):
    tree = _old_tree()
    q = BulkQueue(og_tmp / "used.sqlite3")
    q.ensure_v016_schema()
    a = q.import_text("\n".join([f"https://x.com/r/status/{70000 + i}" for i in range(6)]
                                + [f"https://www.douyin.com/video/7{i:018d}" for i in range(4)]), name="a_ready")
    b = q.import_text("\n".join(f"https://www.instagram.com/p/Back{i}/" for i in range(3)), name="b_held")
    items = q.claim(2)
    q.settle(items[0].id, "done")
    q.release_many([(items[1].id, {"status": "queued", "clean": True})], hold="user_removed")
    q.hold_platform(a["id"], "douyin", "need_login")
    q.add_daily("instagram", "2026-11-12", 7)
    assert [bid for bid, _n in q.hold_ready_batches()] == [a["id"], b["id"]]
    q.resume_batch(a["id"])                                   # (a_ready goes on; b_held stays held at start-up)
    before = {x["name"]: x["counts"] for x in q.list_batches(100)}
    env = child_env(appdata=og_tmp / "appdata")
    env.pop("PYTHONPATH", None)
    p = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", CHILD, str(tree), str(q.path), package_at(tree)],
                       env=env, capture_output=True, timeout=120)
    text = p.stdout.decode("utf-8", "replace")
    assert p.returncode == 0 and "@@OUT " in text, p.stderr.decode("utf-8", "replace")[-3000:]
    out = json.loads(text.split("@@OUT ", 1)[1])
    assert out["counts"] == before                            # v0.15 counts what v0.16 counted
    assert len(out["claimed"]) == 4                           # (it claims held rows too: 「回退到 v0.15 时」)
    assert out["after"]["b_held"] == "ready" and out["dispatched"] > 0
    conn = sqlite3.connect(q.path)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT n FROM bulk_daily WHERE platform='instagram'").fetchone()[0] == 7
    finally:
        conn.close()
    again = BulkQueue(q.path)                                 # back on v0.16: the counters still match the rows
    for batch in again.list_batches(100):
        real = dict(sqlite3.connect(q.path).execute("SELECT status,COUNT(*) FROM bulk_items WHERE batch_id=? "
                                                    "GROUP BY status", (batch["id"],)).fetchall())
        assert {k: v for k, v in batch["counts"].items() if k != "leased" and v} == real
    assert again.claim(20, resident={}) is not None and again.schema_v016()["platform_index"]
