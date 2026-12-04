"""Small cross-package items from the v0.7.1 audit that were applied at integration time.

* ``Settings.load`` validates the *global* proxy like the per-platform ones (FG2 hand-off): junk is
  cleared with a ``load_errors`` note, a valid URL is normalised.
* ``Scheduler.cancel`` of a queued / paused task stamps ``ended`` so age-based archiving sees it.
* ``cleanup.scan(stop=)`` ends the download-root walk early when the callable says so.
"""
from __future__ import annotations

import json
import time

from cozone.core import cleanup, scheduler as S
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.settings import Settings, app_dir


def test_load_clears_or_normalises_the_global_proxy(fresh_appdata):
    f = app_dir() / "settings.json"
    f.write_text(json.dumps({"proxy": "127.0.0.1:7890 oops"}), "utf-8")
    s = Settings.load()
    assert s.proxy == "" and any("proxy = " in e and "不是有效的代理地址" in e for e in s.load_errors)
    f.write_text(json.dumps({"proxy": " HTTP://127.0.0.1:7890 "}), "utf-8")
    s = Settings.load()
    assert s.proxy.lower() == "http://127.0.0.1:7890" and not [e for e in s.load_errors if e.startswith("proxy =")]


def test_cancel_of_a_queued_task_sets_ended():
    sched = S.Scheduler(lambda: (1, {}), lambda st: None)
    try:
        sched.set_paused(True)
        st = sched.add(TaskSpec(url="https://x.com/NASA", platform="x", kind="profile", out_dir="C:/",
                                options=TaskOptions()))
        t0 = time.time()
        sched.cancel(st.id)
        assert st.status == S.CANCELED and st.ended >= t0
    finally:
        sched.shutdown()


def test_scan_stop_callable_ends_the_walk_early(og_tmp):
    root = og_tmp / "dl"
    for i in range(6):
        d = root / "x" / f"user{i}"
        d.mkdir(parents=True)
        (d / "old.mp4.part").write_bytes(b"x")
    app = og_tmp / "app"
    app.mkdir()
    calls = {"n": 0}

    def stop():
        calls["n"] += 1
        return calls["n"] > 2          # allow two directories, then cancel

    plan = cleanup.scan(root, app, now=time.time() + 30 * 86400, stop=stop)
    parts = next(c for c in plan.categories if c.key == "parts")
    assert len(parts.items) < 6, "the walk must stop early"
    full = cleanup.scan(root, app, now=time.time() + 30 * 86400)
    assert len(next(c for c in full.categories if c.key == "parts").items) == 6
