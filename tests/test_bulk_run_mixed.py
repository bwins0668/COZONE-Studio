"""Slow v0.16 bulk runs (the third audit's exp_hol / exp_pause_leak / priority scripts as tests): a real Scheduler, a
real BulkDispatcher and fake worker processes, time compressed 40x (the pacing gaps / 40).  Offline: the workers only
write files under a temp folder.  Default sizes keep each run short; OG_BULK_RUN_ROWS=3000 gives the plan's sizes."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from cozone.core import scheduler as S
from cozone.core.bulk_dispatch import BulkDispatcher
from cozone.core.bulk_queue import BulkQueue
from cozone.core.models import TaskSpec
from cozone.core.settings import DEFAULT_LIMITS, Settings
from cozone.core.task_state import PRIORITY_AUTO

ROWS = int(os.environ.get("OG_BULK_RUN_ROWS", "400"))
COMPRESS = 40.0
WORKER = r'''
import json, os, sys, time
from pathlib import Path
spec = json.loads(sys.stdin.read())
root = Path(spec['out_dir'])
cfg = json.loads((root / 'worker.json').read_text())
p = spec['platform']
c = dict(cfg.get('default', {})); c.update(cfg.get(p, {}))
sd = root / 'starts'
sd.mkdir(exist_ok=True)
(sd / ('%d_%s.json' % (time.time_ns(), spec['id']))).write_text(json.dumps({'t': time.time(), 'id': spec['id'],
    'p': p, 'url': spec['url'], 'rescan': spec['options'].get('rescan')}))
def emit(**e):
    print('@@OG ' + json.dumps(e), flush=True)
emit(t='log', level='info', msg='START ' + spec['id'])
time.sleep(c.get('delay', 0.05))
mode = c.get('mode', 'ok')
if mode == 'need_login':
    emit(t='error', msg='需要登录（测试）', kind='need_login', need_login=True)
    emit(t='done', ok=0, skip=0, fail=1)
elif mode == 'hang':
    time.sleep(3600)
else:
    f = root / (spec['id'] + '.bin')
    f.write_bytes(b'x')
    emit(t='file', status='ok', path=str(f))
    emit(t='done', ok=1, skip=0, fail=0)
'''
LINK = {"instagram": "https://www.instagram.com/p/Run{i:07d}/", "x": "https://x.com/someone/status/3{i:018d}",
        "douyin": "https://www.douyin.com/video/7{i:018d}", "bilibili": "https://www.bilibili.com/video/BV1Rn{i:06d}"}


def links(platform, n, start=0):
    return [LINK[platform].format(i=i) for i in range(start, start + n)]


def compressed(platform):
    """The safety defaults (Settings.bulk_pacing_for), 40 times faster."""
    pace = Settings().bulk_pacing_for(platform)
    lo, hi = pace["gap_s"]
    return {"gap_s": (lo / COMPRESS, hi / COMPRESS), "daily_cap": 0}


def starts(media: Path) -> list:
    out = []
    for f in sorted((media / "starts").glob("*.json")) if (media / "starts").exists() else []:
        try:
            out.append(json.loads(f.read_text("utf-8")))
        except ValueError:
            pass
    return sorted(out, key=lambda s: s["t"])


def wait_until(pred, timeout=60.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


@pytest.fixture
def system(monkeypatch, og_tmp, fresh_appdata):
    monkeypatch.setattr(S, "worker_command", lambda: ([sys.executable, "-X", "utf8", "-c", WORKER], None))
    made = []

    def make(name, worker_cfg, *, max_tasks=6):
        media = og_tmp / name
        media.mkdir(parents=True, exist_ok=True)
        (media / "worker.json").write_text(json.dumps(worker_cfg), "utf-8")
        store = BulkQueue(og_tmp / f"{name}.db")
        sched = S.Scheduler(lambda: (max_tasks, dict(DEFAULT_LIMITS)), lambda st: None, auto_retry=lambda: 0)
        box = SimpleNamespace(store=store, sched=sched, media=media, updates=[])
        box.d = BulkDispatcher(store, sched, on_update=box.updates.append, pacing=compressed)
        box.template = {"platforms": {p: {"out_dir": str(media), "options": {}} for p in LINK}}
        made.append(box)
        return box

    yield make
    for box in made:
        box.d.stop()
        box.sched.shutdown()
        with box.sched._lock:
            threads = {t for g in box.sched._task_threads.values() for t in g}
        for t in threads:
            t.join(5)


def resident_of(box, platform):
    ids = box.d.task_ids
    return sum(1 for st in box.sched.tasks.values() if st.id in ids and st.spec.platform == platform)


def run_mixed(system, name, ig_mode):
    n = ROWS // 4
    groups = [links(p, n) for p in ("instagram", "x", "douyin", "bilibili")]
    box = system(name, {"default": {"delay": 0.05}, "instagram": {"mode": ig_mode, "delay": 0.05}})
    b = box.store.import_text("\n".join(u for row in zip(*groups, strict=True) for u in row), box.template)["id"]
    peak = [0]
    stop = threading.Event()

    def sample():
        while not stop.is_set():
            peak[0] = max(peak[0], resident_of(box, "instagram"))
            time.sleep(0.02)

    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    t0 = time.monotonic()
    box.d.start()

    def others_done():
        counts = box.store.platform_counts(b)
        return all(counts.get(p, {}).get("done", 0) == n for p in ("x", "douyin", "bilibili"))

    assert wait_until(others_done, timeout=60 + ROWS * 0.2), box.store.platform_counts(b)
    took = time.monotonic() - t0
    stop.set()
    sampler.join(2)
    return took, peak[0], box


def test_a_stuck_instagram_never_holds_up_the_other_platforms(system):
    base, base_peak, _ = run_mixed(system, "base", "ok")
    stuck, peak, box = run_mixed(system, "stuck", "hang")
    print(f"@@G3 mixed rows={ROWS} base={base:.1f}s stuck={stuck:.1f}s ratio={stuck / base:.2f} "
          f"instagram_resident_peak={peak}/{base_peak}")
    assert peak <= 4 and base_peak <= 4, (peak, base_peak)       # (v0.15: 200 of 200 resident rows were Instagram)
    assert stuck <= 1.2 * base + 2.0, (stuck, base)
    assert sum(1 for s in starts(box.media) if s["p"] == "instagram") == 1      # the one that hangs


def test_pausing_instagram_starts_no_new_instagram_worker(system):
    box = system("pause", {"default": {"delay": 0.05}, "instagram": {"delay": 0.3}})
    box.store.import_text("\n".join(links("instagram", 120) + links("bilibili", 40)), box.template)
    box.d.start()
    assert wait_until(lambda: any(s["p"] == "instagram" for s in starts(box.media)), 30)
    time.sleep(1.0)
    box.sched.pause_platform("instagram")
    paused_at = time.time()
    time.sleep(5.0 if ROWS < 3000 else 20.0)
    later = [s for s in starts(box.media) if s["t"] > paused_at + 0.2]
    assert not [s for s in later if s["p"] == "instagram"], later[:3]
    assert resident_of(box, "instagram") <= 4
    assert box.sched.platform_block("instagram") == "paused"


def test_a_pasted_link_and_a_subscription_update_start_before_the_bulk_rows(system):
    box = system("prio", {"default": {"delay": 0.3}})
    box.store.import_text("\n".join(links("instagram", 200)), box.template)
    box.d.start()
    assert wait_until(lambda: len(starts(box.media)) >= 2, 30)
    opts = dict(out_dir=str(box.media))
    manual = box.sched.add(TaskSpec(url="https://www.instagram.com/p/ManualPaste1/", platform="instagram",
                                    kind="single", **opts))
    auto = box.sched.add(TaskSpec(url="https://www.instagram.com/p/SubUpdate1/", platform="instagram",
                                  kind="single", **opts), priority=PRIORITY_AUTO)
    added = time.time()
    assert wait_until(lambda: any(s["id"] == auto.id for s in starts(box.media)), 30)
    after = [s["id"] for s in starts(box.media) if s["t"] >= added]
    assert after[:2] == [manual.id, auto.id], after[:4]


def test_the_breaker_stops_a_platform_that_keeps_asking_for_a_login(system):
    n = 600 if ROWS >= 400 else 120
    box = system("breaker", {"default": {"delay": 0.05}, "instagram": {"mode": "need_login"}})
    b = box.store.import_text("\n".join(links("instagram", n) + links("x", 10)), box.template)["id"]
    box.d.start()
    assert wait_until(lambda: any("breaker" in u for u in box.updates), 60)
    assert wait_until(lambda: box.store.platform_counts(b).get("instagram", {}).get("claimed", 0) == 0, 30)
    time.sleep(1.0)
    counts = box.store.platform_counts(b)["instagram"]
    ig_starts = sum(1 for s in starts(box.media) if s["p"] == "instagram")
    assert counts["failed"] == 5 and counts["pending"] == n - 5 and ig_starts == 5, (counts, ig_starts)
    assert len([u for u in box.updates if "breaker" in u]) == 1      # one notice (v0.15: all failed, no notice)
    assert wait_until(lambda: box.store.platform_counts(b).get("x", {}).get("done", 0) == 10, 30)
