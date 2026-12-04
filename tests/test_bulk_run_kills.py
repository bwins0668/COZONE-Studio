"""Slow v0.16 bulk run: six random hard kills (TerminateProcess) of a process running the real Scheduler, the real
BulkDispatcher (fair claims, pacing / 40) and fake worker processes, then one run to the end: every link downloaded
once and only once more after a kill cut it short - no row lost, none twice, the counters match the rows (the v0.15
acceptance, kept for the rewritten dispatcher).  Offline; temp profile dirs only."""
from __future__ import annotations

import json
import random
import sqlite3
import subprocess
import sys
from collections import Counter
from pathlib import Path

from tests.test_bulk_run_mixed import WORKER, links

CHILD = r'''
import json, sys, time
from pathlib import Path
home = Path(sys.argv[1])
from cozone.core import scheduler as S
from cozone.core.bulk_dispatch import BulkDispatcher
from cozone.core.bulk_queue import BulkQueue
from cozone.core.settings import DEFAULT_LIMITS, Settings
S.worker_command = lambda: ([sys.executable, "-X", "utf8", "-c", (home / "worker.py").read_text("utf-8")], None)

def pace(p):
    lo, hi = Settings().bulk_pacing_for(p)["gap_s"]
    return {"gap_s": (lo / 40, hi / 40), "daily_cap": 0}

store = BulkQueue(home / "bulk_queue.db")
store.recover_claims()
batch = store.list_batches()[0]["id"]
sched = S.Scheduler(lambda: (6, dict(DEFAULT_LIMITS)), lambda st: None, auto_retry=lambda: 0)
d = BulkDispatcher(store, sched, pacing=pace)
d.start()
while store.get_batch(batch)["status"] != "complete":
    time.sleep(0.05)
d.stop()
d.unload_for_exit()
sched.shutdown()
d.checkpoint()
print(json.dumps({"complete": True}), flush=True)
'''


def run_child(home: Path, env: dict, kill_after: float | None):
    proc = subprocess.Popen([sys.executable, "-X", "utf8", "-c", CHILD, str(home)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = proc.communicate(timeout=kill_after or 300)
        return out.decode("utf-8", "replace"), err.decode("utf-8", "replace"), False
    except subprocess.TimeoutExpired:
        proc.kill()                                   # TerminateProcess: no clean-up runs
        out, err = proc.communicate()
        return out.decode("utf-8", "replace"), err.decode("utf-8", "replace"), True


def test_six_random_kills_lose_no_link_and_repeat_none(og_tmp, child_env):
    home = og_tmp / "home"
    media = home / "media"
    media.mkdir(parents=True)
    (home / "worker.py").write_text(WORKER, "utf-8")
    (media / "worker.json").write_text(json.dumps({"default": {"delay": 0.25}}), "utf-8")
    from cozone.core.bulk_queue import BulkQueue

    urls = links("x", 50) + links("douyin", 50) + links("bilibili", 50)
    rng = random.Random(16)
    rng.shuffle(urls)
    store = BulkQueue(home / "bulk_queue.db")
    template = {"platforms": {p: {"out_dir": str(media), "options": {}} for p in ("x", "douyin", "bilibili")}}
    batch = store.import_text("\n".join(urls), template)["id"]
    env = child_env(appdata=og_tmp / "appdata")
    kills = 0
    for _ in range(6):
        out, err, killed = run_child(home, env, rng.uniform(1.5, 3.5))
        kills += killed
    out, err, killed = run_child(home, env, None)
    assert '"complete": true' in out and not killed, err[-3000:]
    assert kills >= 5                                  # (a cycle may end before its kill on a fast machine)
    with sqlite3.connect(home / "bulk_queue.db") as conn:
        rows = dict(conn.execute("SELECT status,COUNT(*) FROM bulk_items GROUP BY status"))
        keys = conn.execute("SELECT COUNT(*),COUNT(DISTINCT key),COUNT(DISTINCT task_id) FROM bulk_items").fetchone()
        counters = conn.execute("SELECT pending,claimed,done,failed,canceled FROM bulk_batches WHERE id=?",
                                (batch,)).fetchone()
    assert rows == {"done": 150} and keys == (150, 150, 150) and counters == (0, 0, 150, 0, 0)
    starts = Counter(json.loads(f.read_text("utf-8"))["id"] for f in (media / "starts").glob("*.json"))
    assert len(starts) == 150 and max(starts.values()) <= 2, starts.most_common(3)
    assert len(list(media.glob("*.bin"))) == 150
