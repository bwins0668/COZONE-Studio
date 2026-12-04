"""The fast soak (tests/soak/fast_soak.py + fast_soak_site.py, v0.9) without running the GUI.

* the verdict: flat series PASS, private bytes / Python heap / handles / QObject growth FAIL, an unfinished run
  is INCONCLUSIVE, the report and verdict.json are written by ``analyze``;
* tracemalloc growth by traceback between dumped snapshots;
* the injected sitecustomize: the fake engine's "new works every N-th run" schedule, the post-import hook in a
  worker subprocess (``get_engine`` -> FakeEngine), the GUI patch (tick + batch records with Windows metrics).
"""
from __future__ import annotations

import importlib.util
import json
import os
import random
import subprocess
import sys
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

import pytest

from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec
from tests.soak import fast_soak as FS

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "tests" / "soak" / "fast_soak_site.py"


def test_standalone_soak_isolates_actual_qt_and_python_home(og_tmp):
    work = og_tmp / "standalone"
    args = SimpleNamespace(interval=12, new_every=5, trace_from=10, warmup=20, batches=100,
                           bt=0, offscreen=True)
    env = FS._env(work, ROOT, args)
    assert Path(env["APPDATA"]).is_relative_to(work)
    assert Path(env["LOCALAPPDATA"]).is_relative_to(work)
    assert Path(env["USERPROFILE"]).is_relative_to(work)
    assert env["OG_BT_LOOPBACK"] == "1"
    code = """
import json
from pathlib import Path
from PySide6.QtCore import QCoreApplication, QStandardPaths
app = QCoreApplication([])
names = ('AppDataLocation', 'AppLocalDataLocation', 'CacheLocation', 'GenericCacheLocation', 'GenericDataLocation')
print(json.dumps([str(Path.home())] + [QStandardPaths.writableLocation(getattr(QStandardPaths, n)) for n in names]))
"""
    result = subprocess.run([sys.executable, "-X", "utf8", "-c", code], env=env, capture_output=True,
                            text=True, encoding="utf-8", timeout=30, check=True)
    locations = json.loads(result.stdout)
    assert len(locations) == 6
    assert all(Path(path).is_relative_to(work) for path in locations), locations


def series(n: int = 101, **growth) -> list[dict]:
    """Batch records 1..n with flat metrics plus ``growth[key]`` per batch (and a little noise)."""
    rnd = random.Random(7)
    base = {"private_b": 80e6, "traced_b": 2e6, "handles": 800, "gdi": 14, "user": 16, "py_threads": 3,
            "qt_objects": 230, "gc_objects": 46000, "ws_b": 140e6, "qt_widgets": 108, "sched_tasks": 30}
    out = []
    for k in range(1, n + 1):
        rec = {"event": "batch", "batch": k}
        for key, v in base.items():
            noise = rnd.uniform(-0.002, 0.002) * v if key.endswith("_b") else 0
            rec[key] = v + noise + growth.get(key, 0) * (k - 1)
        out.append(rec)
    return FS.batch_records(out)


def test_flat_series_passes():
    res = FS.evaluate(series(), 100)
    assert res["verdict"] == "PASS", res["reasons"]
    assert res["window"] == (20, 100) and res["n"] == 81
    rows = {r["key"]: r for r in res["rows"]}
    assert abs(rows["private_b"]["value"]) < 10 and rows["private_b"]["ok"]


@pytest.mark.parametrize("key, per_batch, label", [
    ("private_b", 100 * 1024, "私有字节"),
    ("handles", 1, "句柄"),
    ("gdi", 0.5, "GDI"),
    ("qt_objects", 1, "QObject"),
    ("py_threads", 0.1, "线程"),
])
def test_growth_fails(key, per_batch, label):
    res = FS.evaluate(series(**{key: per_batch}), 100)
    assert res["verdict"] == "FAIL"
    assert any(label in r for r in res["reasons"])


def test_python_heap_is_judged_on_small_blocks_from_the_snapshots():
    ok = FS.evaluate(series(traced_b=60 * 1024), 100, py_small={"per_batch_kb": 0.4, "first_kb": 300.0,
                                                               "last_kb": 332.0})
    assert ok["verdict"] == "PASS", "a big block reallocated while tracing (total traced) is not a leak by itself"
    rows = {r["key"]: r for r in ok["rows"]}
    assert rows["py_small"]["ok"] and rows["traced_b"]["limit"] is None
    bad = FS.evaluate(series(), 100, py_small={"per_batch_kb": 25.0, "first_kb": 300.0, "last_kb": 2300.0})
    assert bad["verdict"] == "FAIL" and any("Python 堆小块" in r for r in bad["reasons"])
    assert {r["key"]: r for r in FS.evaluate(series(), 100)["rows"]}["py_small"]["value"] is None


def test_one_off_big_block_step_is_discounted_once():
    """HEAD run: the interned-string dict doubled once (+1.9 MB in one batch, one 1877 KB block in the snapshots);
    on top of a slow 30 KB / batch that single step pushed the raw slope over the limit."""
    recs = series(private_b=30 * 1024)
    for r in recs:
        if r["batch"] > 84:
            r["private_b"] += 1884 * 1024
    raw = FS.evaluate(recs, 100)
    assert raw["verdict"] == "FAIL"
    small = {"per_batch_kb": 0.6, "first_kb": 180.0, "last_kb": 230.0, "big_new_kb": 1877.0}
    res = FS.evaluate(recs, 100, py_small=small)
    row = {r["key"]: r for r in res["rows"]}["private_b"]
    assert res["verdict"] == "PASS" and row["value"] == pytest.approx(30, abs=3) and row["raw"] > 50
    assert "一次性跳变" in row["note"] and "完成第 84 批" in row["note"]
    # a steady leak is not hidden by discounting one step
    leak = series(private_b=80 * 1024)
    assert FS.evaluate(leak, 100, py_small=small)["verdict"] == "FAIL"


def test_unfinished_run_is_inconclusive():
    res = FS.evaluate(series(61), 100)
    assert res["verdict"] == "INCONCLUSIVE"
    assert any("60 / 100" in r for r in res["reasons"])
    assert FS.evaluate([], 100)["verdict"] == "INCONCLUSIVE"


def test_ols_slope():
    assert FS.ols_slope([0, 1, 2, 3], [1, 3, 5, 7]) == pytest.approx(2.0)
    assert FS.ols_slope([1], [5]) == 0.0 and FS.ols_slope([2, 2], [1, 9]) == 0.0


def test_analyze_writes_report_and_exit_code(og_tmp):
    work = og_tmp / "work"
    work.mkdir()
    (work / "soak.json").write_text(json.dumps({"ref": "HEAD", "sha": "abc1234def", "batches": 100, "interval": 12,
                                                "new_every": 5, "trace_from": 10, "warmup": 20,
                                                "started": "x", "ended": "y", "minutes": 21.0, "quit": "--quit rc 0"}),
                                    "utf-8")
    lines = []
    for r in series():
        lines.append(json.dumps(dict(r, t=1000.0 + r["batch"] * 12)))
        lines.append(json.dumps({"event": "done", "batch": r["batch"], "t": 1002.5 + r["batch"] * 12}))
    (work / "gui_batches.jsonl").write_text("\n".join(lines) + "\nnot json\n", "utf-8")
    (work / "workers.jsonl").write_text(json.dumps({"event": "worker", "new_posts": 2}) + "\n", "utf-8")
    report = og_tmp / "report.md"
    assert FS.analyze(work, report) == 0
    text = report.read_text("utf-8")
    assert "PASS" in text and "私有字节" in text and "每批耗时中位数 2.5 秒" in text
    assert json.loads((work / "verdict.json").read_text("utf-8"))["verdict"] == "PASS"
    meta = json.loads((work / "soak.json").read_text("utf-8"))
    (work / "soak.json").write_text(json.dumps(dict(meta, gui_died=True)), "utf-8")
    assert FS.analyze(work, report) == 2, "a GUI that died early never makes a PASS"


def test_tracemalloc_growth_by_traceback(og_tmp):
    snap_dir = og_tmp / "tm"
    snap_dir.mkdir()
    was = tracemalloc.is_tracing()
    if not was:
        tracemalloc.start(8)
    try:
        tracemalloc.take_snapshot().dump(str(snap_dir / "snap_020.pickle"))
        hoard = [bytearray(1024) for _ in range(400)]                # ~400 KB that "leaked" in between
        tracemalloc.take_snapshot().dump(str(snap_dir / "snap_040.pickle"))
    finally:
        if not was:
            tracemalloc.stop()
    g = FS.tracemalloc_growth(snap_dir)
    assert g["snapshots"] == ["snap_020.pickle", "snap_040.pickle"]
    top = g["total"][0]
    assert top["size_kb"] > 300 and any("test_fast_soak.py" in f for f in top["tb"])
    assert g["intervals"] and g["intervals"][0]["from"] == "snap_020"
    assert g["small"]["batches"] == 20 and g["small"]["per_batch_kb"] > 15     # ~400 KB of 1 KB blocks / 20
    del hoard


# ---------------------------------------------------------------- the injected sitecustomize
def load_site(monkeypatch, soak_dir: Path):
    monkeypatch.setenv("OG_SOAK_DIR", str(soak_dir))
    monkeypatch.delenv("OG_SOAK_ROLE", raising=False)
    spec = importlib.util.spec_from_file_location("og_fast_soak_site_test", SITE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)            # role "" under pytest: no hooks installed
    return mod


class Rec:
    def __init__(self):
        self.events = []

    def write(self, s):
        for ln in s.splitlines():
            self.events.append(parse_line(ln))

    def flush(self):
        pass


def test_fake_engine_new_works_every_nth_run(og_tmp, monkeypatch):
    site = load_site(monkeypatch, og_tmp)
    monkeypatch.setattr(site.FakeEngine, "LIST_S", 0.0)
    spec = TaskSpec(url="https://x.com/og_soak_x", platform="x", kind="profile", out_dir=str(og_tmp / "dl"),
                    options=TaskOptions(stop_on_existing=10))
    oks, skips = [], []
    for _ in range(5):
        rec = Rec()
        site.FakeEngine().run(spec, Emitter(rec))
        files = [e for e in rec.events if e.get("t") == "file"]
        oks.append(sum(e["status"] == "ok" for e in files))
        skips.append(sum(e["status"] == "skip" for e in files))
    assert oks == [6, 0, 0, 0, 3 * (1 + 5 % 2)]                     # 2 posts on run 1, 1-2 posts every 5th run
    assert skips[1] == 6 and skips[4] == 6
    folder = og_tmp / "dl" / "x" / "og_soak_x"
    assert (folder / "_soak_runs.txt").read_text("utf-8") == "5"
    assert len(list(folder.glob("*.txt"))) == 1 + 2 + 2               # run counter + one caption per new post
    workers = FS.load_jsonl(og_tmp / "workers.jsonl")
    assert [w["run"] for w in workers] == [1, 2, 3, 4, 5]


def test_worker_subprocess_gets_the_fake_engine(og_tmp):
    inject = og_tmp / "inject"
    inject.mkdir()
    (inject / "sitecustomize.py").write_text(SITE.read_text("utf-8"), "utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("OG_SOAK")}
    env.update(PYTHONPATH=os.pathsep.join([str(ROOT), str(inject)]), OG_SOAK_DIR=str(og_tmp), OG_SOAK_ROLE="worker")
    code = "import cozone.engines as e; print(type(e.get_engine('tiktok')).__name__)"
    out = subprocess.run([sys.executable, "-X", "utf8", "-c", code], env=env, capture_output=True, text=True,
                         timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "FakeEngine"
    env.pop("OG_SOAK_ROLE")
    out = subprocess.run([sys.executable, "-X", "utf8", "-c", code], env=env, capture_output=True, text=True,
                         timeout=60)
    assert out.stdout.strip() == "TikTokEngine", "no role (not --worker / --tray): nothing is patched"


def test_measuring_itself_allocates_nothing_per_batch(og_tmp, monkeypatch):
    """The first HEAD run grew ~7.5 KB / batch inside the probe: a ctypes Structure class (and its cached POINTER
    type) defined per call.  The prototypes are built once now."""
    site = load_site(monkeypatch, og_tmp)
    site._Probe._win_metrics()                                       # build the prototypes
    was = tracemalloc.is_tracing()
    if not was:
        tracemalloc.start(4)
    try:
        before = tracemalloc.get_traced_memory()[0]
        for _ in range(200):
            m = site._Probe._win_metrics()
        grown = tracemalloc.get_traced_memory()[0] - before
    finally:
        if not was:
            tracemalloc.stop()
    assert m["private_b"] > 0 and "win_error" not in m
    assert grown < 8 * 1024, f"{grown} bytes for 200 calls"


def test_gui_patch_shortens_the_tick_and_records_batches(og_tmp, monkeypatch):
    monkeypatch.setenv("OG_SOAK_TICK_MS", "1500")
    monkeypatch.setenv("OG_SOAK_TRACE_FROM", "2")
    monkeypatch.setenv("OG_SOAK_SNAP_AT", "2")
    site = load_site(monkeypatch, og_tmp)

    class Mixin:
        def __init__(self):
            self._auto_batch = set()
            self.sched = type("S", (), {"tasks": {"a": 1}})()
            self.subs = [1, 2]

        def update_subscriptions(self, subs, auto=False):
            self._auto_batch = {"t1"}
            return 2, 0

        def _check_auto_batch(self, st):
            self._auto_batch = set()

        def findChildren(self, _cls):
            return [1, 2, 3]

    mod = type(sys)("fake_mw_subscriptions")
    mod.AUTO_SUB_TICK_MS = 60_000
    mod.SubscriptionsMixin = Mixin
    site._patch_subscriptions(mod)
    assert mod.AUTO_SUB_TICK_MS == 1500
    was = tracemalloc.is_tracing()
    try:
        mw = Mixin()
        for _ in range(2):
            assert mw.update_subscriptions([1, 2], auto=True) == (2, 0)
            mw._check_auto_batch(None)
        mw.update_subscriptions([1, 2])                              # a manual update is not a batch
    finally:
        if not was and tracemalloc.is_tracing():
            tracemalloc.stop()
    ev = FS.load_jsonl(og_tmp / "gui_batches.jsonl")
    kinds = [e["event"] for e in ev]
    assert kinds.count("batch") == 2 and kinds.count("done") == 2 and kinds.count("started") == 2
    first = next(e for e in ev if e["event"] == "batch")
    assert first["private_b"] > 0 and first["handles"] > 0 and "win_error" not in first
    assert first["sched_tasks"] == 1 and first["subs"] == 2 and first["qt_objects"] == 3
    assert (og_tmp / "tracemalloc" / "snap_002.pickle").exists()


def test_gui_patch_passes_the_tray_flag_and_sees_overlapping_batches(og_tmp, monkeypatch):
    """v0.12: the tray's update calls ``update_subscriptions(..., tray=True)`` and batches settle on their own;
    ``_auto_batch`` (the ids of every unsettled batch) still tells the harness when all of them are done."""
    monkeypatch.setenv("OG_SOAK_TRACE_FROM", "999")
    site = load_site(monkeypatch, og_tmp)

    class Mixin:
        def __init__(self):
            self.batches: list[set] = []
            self.sched = type("S", (), {"tasks": {}})()
            self.subs = [1]
            self.flags: list = []

        @property
        def _auto_batch(self):
            return set().union(*self.batches)

        def update_subscriptions(self, subs, auto=False, tray=False):
            self.flags.append((auto, tray))
            self.batches.append({f"t{len(self.batches)}"})
            return 1, 0

        def _check_auto_batch(self, st):
            self.batches = [b for b in self.batches if st not in b]

        def findChildren(self, _cls):
            return []

    mod = type(sys)("fake_mw_subscriptions")
    mod.AUTO_SUB_TICK_MS = 60_000
    mod.SubscriptionsMixin = Mixin
    site._patch_subscriptions(mod)
    mw = Mixin()
    assert mw.update_subscriptions([1], auto=True) == (1, 0)
    assert mw.update_subscriptions([1], auto=True, tray=True) == (1, 0)
    assert mw.flags == [(True, False), (True, True)]
    mw._check_auto_batch("t0")                                       # one of two settled: not done yet
    mw._check_auto_batch("t1")
    kinds = [e["event"] for e in FS.load_jsonl(og_tmp / "gui_batches.jsonl")]
    assert kinds.count("started") == 2 and kinds.count("done") == 1


# ---------------------------------------------------------------- v0.14: the BT batch (--bt N)
def _args(**kw):
    import argparse

    base = {"interval": 12, "new_every": 5, "trace_from": 10, "warmup": 20, "batches": 100, "offscreen": False,
            "bt": 0}
    return argparse.Namespace(**{**base, **kw})


def test_every_soak_child_gets_the_loopback_switch(og_tmp, monkeypatch):
    monkeypatch.setenv("OG_BT_LOOPBACK", "0")
    monkeypatch.setenv("OG_SOMETHING_ELSE", "1")
    env = FS._env(og_tmp, ROOT, _args())
    assert env["OG_BT_LOOPBACK"] == "1", "the soak's BitTorrent sessions stay on 127.0.0.1 whatever the shell says"
    assert "OG_SOMETHING_ELSE" not in env and "OG_SOAK_BT" not in env and "OG_SOAK_BT_DIR" not in env
    env = FS._env(og_tmp, ROOT, _args(bt=2))
    assert env["OG_BT_LOOPBACK"] == "1" and env["OG_SOAK_BT"] == "2" and env["OG_SOAK_BT_DIR"] == str(og_tmp / "bt")


def _bt_work(og_tmp: Path, statuses: list[str], archived: list[str], errors: int = 0) -> Path:
    work = og_tmp / "work"
    app = work / "appdata" / "OmniGrab"
    app.mkdir(parents=True, exist_ok=True)
    (work / "soak.json").write_text(json.dumps({"ref": "HEAD", "sha": "abc1234def", "batches": 100, "interval": 12,
                                                "new_every": 5, "trace_from": 10, "warmup": 20, "bt": 2,
                                                "bt_mb": 16, "quit": "--quit rc 0"}), "utf-8")
    lines = []
    for r in series():
        lines.append(json.dumps(dict(r, t=1000.0 + r["batch"] * 12)))
        lines.append(json.dumps({"event": "done", "batch": r["batch"], "t": 1002.5 + r["batch"] * 12}))
    for b in (1, 2, 3):
        lines.append(json.dumps({"event": "bt", "batch": b, "magnets": 2, "added": 2}))
    for _ in range(errors):
        lines.append(json.dumps({"event": "bt_error", "batch": 4, "error": "no magnets from the seeding helper"}))
    (work / "gui_batches.jsonl").write_text("\n".join(lines) + "\n", "utf-8")
    tasks = [{"spec": {"platform": "bt", "url": f"magnet:?xt=urn:btih:{i:040x}"}, "status": s}
             for i, s in enumerate(statuses)]
    tasks.append({"spec": {"platform": "x", "url": "https://x.com/a"}, "status": "failed"})     # (not a BT task)
    (app / "tasks.json").write_text(json.dumps(tasks), "utf-8")
    (app / "tasks_archive.jsonl").write_text("".join(json.dumps({"spec": {"platform": "bt"}, "status": s}) + "\n"
                                                     for s in archived), "utf-8")
    return work


def test_the_bt_batch_is_summed_up_from_the_gui_lines_and_the_task_files(og_tmp):
    work = _bt_work(og_tmp, ["done", "done", "queued", "queued"], ["done", "done"])
    bt = FS.bt_summary(work)
    assert bt == {"magnets": 6, "added": 6, "errors": [], "status": {"done": 4, "queued": 2}}
    assert FS.bt_reasons(bt, 2) == [], "the last batch may still run at --quit"
    report = og_tmp / "report.md"
    assert FS.analyze(work, report) == 0
    text = report.read_text("utf-8")
    assert "BT 批次：每批 2 个磁力（各 16 MiB" in text and "共请求 6 个、加入 6 个" in text and "done 4" in text


@pytest.mark.parametrize("statuses, archived, errors, why", [
    (["done", "failed", "done", "queued"], ["done", "done"], 0, "1 个 BT 任务没有完成（失败 / 取消）"),
    (["done", "canceled", "done", "done"], ["done"], 0, "1 个 BT 任务没有完成（失败 / 取消）"),
    (["queued", "queued", "queued", "running"], ["done"], 0, "BT 任务只完成 1 / 6 个"),
    (["done", "done", "queued", "queued"], ["done", "done"], 1, "BT：no magnets from the seeding helper"),
])
def test_a_bt_batch_that_did_not_finish_makes_the_run_inconclusive(og_tmp, statuses, archived, errors, why):
    work = _bt_work(og_tmp, statuses, archived, errors)
    assert why in FS.bt_reasons(FS.bt_summary(work), 2)
    assert FS.analyze(work, og_tmp / "report.md") == 2
    verdict = json.loads((work / "verdict.json").read_text("utf-8"))
    assert verdict["verdict"] == "INCONCLUSIVE" and why in verdict["reasons"]


def test_the_worker_hook_keeps_the_real_engine_for_bt_only(og_tmp, monkeypatch):
    site = load_site(monkeypatch, og_tmp)
    mod = type(sys)("fake_engines")
    mod.get_engine = lambda platform: f"real {platform}"
    site._patch_engines(mod)
    assert mod.get_engine("bt") == "real bt"
    assert all(isinstance(mod.get_engine(p), site.FakeEngine) for p in ("x", "youtube", "bilibili"))


def test_the_gui_hook_never_probes_the_network(og_tmp, monkeypatch):
    site = load_site(monkeypatch, og_tmp)
    mod = type(sys)("fake_scheduler")
    mod.net_reachable = lambda target: pytest.fail("a DNS lookup from the soak")
    site._patch_scheduler(mod)
    assert mod.net_reachable("www.youtube.com") is True


def test_the_bt_feed_adds_the_helpers_magnets_through_the_input_box(og_tmp, monkeypatch):
    feed = og_tmp / "bt"
    feed.mkdir()
    monkeypatch.setenv("OG_SOAK_BT", "2")
    monkeypatch.setenv("OG_SOAK_BT_DIR", str(feed))
    site = load_site(monkeypatch, og_tmp)
    magnets = [f"magnet:?xt=urn:btih:{i:040x}&tr=http://127.0.0.1:1/announce" for i in (1, 2)]
    (feed / "magnets_3.json").write_text(json.dumps({"magnets": magnets}), "utf-8")

    class Box:
        text = ""

        def setPlainText(self, t):  # noqa: N802
            self.text = t

    class Spec:
        def __init__(self, platform):
            self.platform = platform

    class St:
        def __init__(self, platform, status="queued"):
            self.spec, self.status = Spec(platform), status

    class Mw:
        def __init__(self):
            self.input = Box()
            self.sched = type("S", (), {"tasks": {"w": St("x", "done")}})()

        def _add_tasks(self):
            for line in self.input.text.splitlines():
                self.sched.tasks[line] = St("bt")

    mw = Mw()
    assert site.BT_FEED.on and site.BT_FEED.statuses(mw) == {}
    site.BT_FEED.request(mw, 3)
    assert json.loads((feed / "req_3.json").read_text("utf-8")) == {"batch": 3, "count": 2}
    assert mw.input.text.splitlines() == magnets and site.BT_FEED.statuses(mw) == {"queued": 2}
    ev = [e for e in FS.load_jsonl(og_tmp / "gui_batches.jsonl") if e["event"] == "bt"]
    assert [(e["batch"], e["magnets"], e["added"]) for e in ev] == [(3, 2, 2)]
