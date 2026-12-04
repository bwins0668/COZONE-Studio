"""Platform health probe (core/health.py, gui/health_dialog.py, MainWindow wiring), offline.

The ``--worker`` executable is replaced by a small script (``fake_worker.py`` written into the test's temp
dir; ``Scheduler.worker_command`` is patched to run it) that reads the TaskSpec from stdin and plays a
scripted outcome per platform (ok / error of a given kind / hang / nothing / a file really written).
Covered:

* one ProbeResult per ErrorKind, timeout -> transient "超时", no file -> permanent; the spec a probe sends is
  a dry run with max_items=1 and no cookies; probe_tmp is removed afterwards
* health.json persistence: 7-run history, newest result per platform, corrupt file tolerated
* flip detection (first-ever failure / ok -> failed / failed -> ok) and once-per-platform-per-day notices
* ``file`` events with ``dry_run: true`` never reach the scheduler's ``on_file`` hook nor the task folder
* the 24 h schedule rule with an injected clock (2 min start delay, 24 h interval, setting off)
* a busy platform (RUNNING task / cooldown) is waited for and skipped when it stays busy
* MainWindow: notices + tray balloon when hidden, QThread run end to end, 平台状态 dialog offscreen
"""
from __future__ import annotations

import json
import os
import sys
import time

import pytest

from cozone.core import health as H
from cozone.core import scheduler as S
from cozone.core.errors import ErrorKind
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.probe_urls import PLATFORMS, PROBE_SINGLE

FAKE_WORKER = r'''
import json, os, sys, time
sys.stdout.reconfigure(encoding="utf-8")
spec = json.loads(sys.stdin.read())
plans = json.loads(open(os.environ["OG_FAKE_PLAN"], encoding="utf-8").read())
plan = plans.get(spec["platform"]) or plans.get("*") or {"mode": "ok"}
seen_dir = os.environ.get("OG_FAKE_SEEN")
if seen_dir:
    with open(os.path.join(seen_dir, spec["platform"] + ".json"), "w", encoding="utf-8") as f:
        json.dump(spec, f)
    with open(os.path.join(seen_dir, "_spawn_%d.json" % os.getpid()), "w", encoding="utf-8") as f:
        json.dump({"platform": spec["platform"], "out_dir": spec["out_dir"], "proxy": spec["proxy"]}, f)

def emit(**kw):
    sys.stdout.write("@@OG " + json.dumps(kw, ensure_ascii=False) + "\n")
    sys.stdout.flush()

emit(t="log", level="info", msg="识别为 " + spec["platform"])
mode = plan.get("mode", "ok")
path = os.path.join(spec["out_dir"], spec["platform"], "user", "20250101_1_1.jpg")
if mode == "ok":
    emit(t="total", n=1)
    emit(t="file", status="ok", path=path, msg="", dry_run=bool(spec["options"].get("dry_run")))
    emit(t="done", ok=1, skip=0, fail=0, incomplete=False)
elif mode == "write":                      # an engine that ignores dry_run: really writes a file
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "wb").write(b"x" * 10)
    emit(t="file", status="ok", path=path, msg="")
    emit(t="done", ok=1, skip=0, fail=0, incomplete=False)
elif mode == "error":
    emit(t="error", msg=plan.get("msg", "boom"), kind=plan.get("kind"), need_login=plan.get("kind") == "need_login")
    emit(t="done", ok=0, skip=0, fail=0, incomplete=False)
elif mode == "empty":
    emit(t="log", level="error", msg="nothing matched")
    emit(t="done", ok=0, skip=0, fail=0, incomplete=False)
elif mode == "hang":
    time.sleep(float(plan.get("sleep", 30)))
'''


def wait_for(pred, timeout: float = 10.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


@pytest.fixture
def fake_worker(monkeypatch, og_tmp, fresh_appdata):
    """Install the scripted worker; returns ``set_plan(dict)`` + the dir where each worker dumps its spec."""
    script = og_tmp / "fake_worker.py"
    script.write_text(FAKE_WORKER, "utf-8")
    plan_file = og_tmp / "plan.json"
    seen = og_tmp / "seen"
    seen.mkdir()
    plan_file.write_text("{}", "utf-8")
    monkeypatch.setenv("OG_FAKE_PLAN", str(plan_file))
    monkeypatch.setenv("OG_FAKE_SEEN", str(seen))
    monkeypatch.setattr(S, "worker_command", lambda: ([sys.executable, "-X", "utf8", str(script)], None))

    def set_plan(plan: dict) -> None:
        plan_file.write_text(json.dumps(plan, ensure_ascii=False), "utf-8")

    set_plan.seen = seen
    yield set_plan
    # Leak detector: while worker_command points at this script, every worker it starts must come from this
    # test (all its probes / tasks write under og_tmp).  A worker with an out_dir elsewhere was started by a
    # probe thread of a MainWindow some *earlier* test leaked (its spec overwrote seen/<platform>.json: the old
    # "spec['proxy'] is None" flake) -- conftest.quiesce_leaked_windows must prevent that.
    root = os.path.normcase(os.path.abspath(str(og_tmp)))
    foreign = []
    for p in seen.glob("_spawn_*.json"):
        try:
            d = json.loads(p.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        if not os.path.normcase(os.path.abspath(d.get("out_dir") or "")).startswith(root):
            foreign.append(d)
    assert not foreign, f"workers started from outside this test (leaked MainWindow health probe?): {foreign}"


def _seen(seen_dir, platform: str) -> dict:
    return json.loads((seen_dir / f"{platform}.json").read_text("utf-8"))


# ====================================================================== probe results per kind
def test_probe_results_per_kind_and_dry_run_spec(fake_worker, og_tmp):
    fake_worker({
        "bilibili": {"mode": "ok"},
        "weibo": {"mode": "error", "kind": "rate_limited", "msg": "HTTP 429 Too Many Requests"},
        "douyin": {"mode": "error", "kind": "need_login", "msg": "需要登录"},
        "threads": {"mode": "error", "kind": "unsupported", "msg": "精简版不支持"},
        "instagram": {"mode": "error", "kind": "permanent", "msg": "HTTPError: 404 Not Found"},
        "x": {"mode": "hang", "sleep": 30},
        "tiktok": {"mode": "empty"},
    })
    out_dir = og_tmp / "probe_tmp"
    probe = H.HealthProbe(proxy="http://127.0.0.1:7890", timeout=3.0, parallel=2, out_dir=str(out_dir))
    t0 = time.monotonic()
    res = probe.run(list(PLATFORMS))           # (v0.16: named - the default list leaves Instagram out)
    elapsed = time.monotonic() - t0
    assert set(res) == set(PLATFORMS) and probe.skipped == []
    assert res["bilibili"].ok and res["bilibili"].kind is None and "1 个文件" in res["bilibili"].msg
    assert (res["weibo"].ok, res["weibo"].kind) == (False, "rate_limited") and "429" in res["weibo"].msg
    assert (res["douyin"].ok, res["douyin"].kind) == (False, "need_login")
    assert (res["threads"].ok, res["threads"].kind) == (False, "unsupported")
    assert (res["instagram"].ok, res["instagram"].kind) == (False, "permanent")
    assert (res["x"].ok, res["x"].kind) == (False, "transient") and res["x"].msg.startswith("超时"), res["x"]
    assert res["x"].elapsed >= 2.5 and elapsed < 25, "the hanging worker must be killed at the timeout"
    assert (res["tiktok"].ok, res["tiktok"].kind) == (False, "permanent") and "没有解析到任何文件" in res["tiktok"].msg
    assert "nothing matched" in res["tiktok"].msg
    for r in res.values():
        assert r.at > 0 and r.elapsed >= 0 and isinstance(r.to_dict()["ok"], bool)
    # every worker got a dry-run single-item spec without cookies, pointed at the probe dir
    for p in PLATFORMS:
        spec = _seen(fake_worker.seen, p)
        assert spec["url"] == PROBE_SINGLE[p] and spec["platform"] == p and spec["kind"] == "single"
        assert spec["options"]["dry_run"] is True and spec["options"]["max_items"] == 1
        assert spec["cookies"] is None and spec["proxy"] == "http://127.0.0.1:7890"
        # C5: every run writes into its own probe_tmp/<run-id>/ sub-directory
        assert os.path.dirname(spec["out_dir"]) == str(out_dir) and os.path.basename(spec["out_dir"]).startswith("run-")
    assert not out_dir.exists(), "probe_tmp (run dir + the then empty root) is removed after the run"
    # wording of the user-facing texts
    assert H.failure_text("douyin", res["weibo"]) == "抖音 探针失败（限流），可能是平台改版或限流，建议稍后重试或更新内核"
    assert H.failure_text("douyin", res["douyin"]).startswith("抖音 探针失败（需要登录）")
    assert H.failure_text("threads", res["threads"]).startswith("Threads 探针失败（当前版本不支持）")
    assert "可能改版" in H.failure_text("instagram", res["instagram"]) and "更新内核" in H.failure_text("x", res["x"])
    assert H.recovery_text("bilibili") == "哔哩哔哩 探针恢复正常，平台可用"


def test_probe_cleans_files_written_by_an_engine_ignoring_dry_run(fake_worker, og_tmp):
    fake_worker({"*": {"mode": "write"}})
    out_dir = og_tmp / "probe_tmp"
    res = H.HealthProbe(timeout=10, out_dir=str(out_dir)).run(["bilibili"])
    assert res["bilibili"].ok
    assert not out_dir.exists(), "whatever the worker wrote is deleted"


def test_default_probe_dir_is_under_app_dir(fresh_appdata):
    assert H.probe_dir().parent == fresh_appdata and H.health_file() == fresh_appdata / "health.json"
    sp = H.probe_spec("x")
    assert sp.options == TaskOptions(max_items=1, file_workers=1, chunks=1, sleep=0.0, timeout=30.0, dry_run=True)
    assert sp.cookies is None and sp.out_dir == str(fresh_appdata / "probe_tmp")


# ====================================================================== persistence / history / flips
def _r(ok: bool, kind=None, msg="", at=1_800_000_000.0) -> H.ProbeResult:
    return H.ProbeResult(ok, kind, msg, at, 1.5)


def test_store_history_latest_and_reload(og_tmp):
    f = og_tmp / "health.json"
    store = H.HealthStore(f)
    assert store.last_run_at() == 0.0 and store.latest() == {}
    base = 1_800_000_000.0
    for i in range(9):
        store.add_run({"x": _r(True, at=base + i), "weibo": _r(i % 2 == 0, "transient", f"err{i}", at=base + i)},
                      now=base + i * 3600)
    assert len(store.runs) == H.HISTORY == 7 and store.runs[0]["at"] == base + 2 * 3600
    assert store.last_run_at() == base + 8 * 3600
    assert store.latest()["weibo"].ok is True and store.latest()["weibo"].msg == "err8"
    assert store.last_error("weibo") == "err7" and store.last_error("x") == ""
    assert [r.msg for r in store.history("weibo")] == [f"err{i}" for i in range(2, 9)]
    # a run that skipped a busy platform: latest() falls back to the older result
    store.add_run({"x": _r(True, at=base + 100)}, now=base + 9 * 3600)
    assert store.latest()["weibo"].msg == "err8" and len(store.runs) == 7
    data = json.loads(f.read_text("utf-8"))
    assert set(data) == {"runs", "notified"} and len(data["runs"]) == 7
    assert data["runs"][-1]["results"]["x"] == {"ok": True, "kind": None, "msg": "", "at": base + 100, "elapsed": 1.5}
    assert not list(og_tmp.glob("*.tmp"))
    back = H.HealthStore.load(f)
    assert back.last_run_at() == store.last_run_at() and back.latest()["weibo"].msg == "err8"
    assert back.latest()["x"].ok is True
    # corrupt / odd files never break start-up
    f.write_text("{broken", "utf-8")
    assert H.HealthStore.load(f).runs == []
    f.write_text(json.dumps({"runs": [{"at": "x", "results": {"x": "junk", "weibo": {"ok": 1, "kind": None}}}, 5],
                             "notified": {"x": "nope"}}), "utf-8")
    odd = H.HealthStore.load(f)
    assert len(odd.runs) == 1 and odd.latest()["weibo"].ok is True and "x" not in odd.latest()
    assert odd.notified == {"x": 0.0}


def test_flips_and_once_per_day_notification(og_tmp):
    store = H.HealthStore(og_tmp / "health.json")
    day1 = time.mktime((2026, 3, 1, 10, 0, 0, 0, 0, -1))
    # first ever run: a failure flips (nothing to compare with), a success does not
    flips = store.add_run({"douyin": _r(False, "rate_limited", "429"), "x": _r(True)}, now=day1)
    assert [(f.platform, f.state) for f in flips] == [("douyin", "failed")]
    # failing again: silent; x failing: flip
    flips = store.add_run({"douyin": _r(False, "transient", "timeout"), "x": _r(False, "permanent", "404")}, now=day1 + 60)
    assert [(f.platform, f.state) for f in flips] == [("x", "failed")]
    # recovery
    flips = store.add_run({"douyin": _r(True), "x": _r(False, "permanent")}, now=day1 + 120)
    assert [(f.platform, f.state) for f in flips] == [("douyin", "recovered")]
    assert store.add_run({"douyin": _r(True)}, now=day1 + 180) == []
    assert store.add_run({}, now=day1 + 200) == [] and len(store.runs) == 4, "an empty run is not recorded"
    # once per platform per (local) day
    assert store.should_notify("douyin", day1)
    store.mark_notified("douyin", day1)
    assert not store.should_notify("douyin", day1 + 5 * 3600)
    assert store.should_notify("x", day1 + 5 * 3600), "another platform is independent"
    assert store.should_notify("douyin", day1 + 24 * 3600), "next day: may notify again"
    assert H.HealthStore.load(store.path).notified == {"douyin": day1}


# ====================================================================== schedule rule
def test_due_schedule_logic():
    start = 1_800_000_000.0
    assert not H.due(start, 0.0, start), "not right at start-up"
    assert not H.due(start + 119, 0.0, start)
    assert H.due(start + 120, 0.0, start), "never probed: 2 min after start"
    assert H.due(start + 120, start - 25 * 3600, start), "last run older than 24 h"
    assert not H.due(start + 120, start - 23 * 3600, start), "probed recently: wait"
    assert H.due(start + 120 + 3600, start - 23 * 3600, start), "... until 24 h have passed"
    assert H.due(start + 2 * 86400, start + 120, start)


# ====================================================================== dry-run events vs on_file
def test_dry_run_file_events_never_reach_on_file(fake_worker, og_tmp):
    fake_worker({"*": {"mode": "ok"}})
    files: list = []
    changes: list = []
    sched = S.Scheduler(lambda: (4, {}), changes.append, on_file=lambda st, s, p: files.append((st.id, s, p)))
    try:
        dry = sched.add(TaskSpec(url=PROBE_SINGLE["x"], platform="x", kind="single", out_dir=str(og_tmp / "dl"),
                                 options=TaskOptions(dry_run=True, max_items=1)))
        real = sched.add(TaskSpec(url=PROBE_SINGLE["weibo"], platform="weibo", kind="single", out_dir=str(og_tmp / "dl")))
        assert wait_for(lambda: dry.status == S.DONE and real.status == S.DONE, 30), (dry.status, real.status, dry.message)
        assert dry.ok == 1 and real.ok == 1
        assert [f[0] for f in files] == [real.id], "only the real download is indexed"
        assert dry.folder == "" and real.folder.endswith(os.path.join("weibo", "user"))
    finally:
        sched.shutdown()


# ====================================================================== busy platforms
def test_busy_platform_is_waited_for_then_skipped(fake_worker, og_tmp, monkeypatch):
    monkeypatch.setattr(H, "BUSY_POLL", 0.1)
    fake_worker({"*": {"mode": "ok"}})
    free_at = time.monotonic() + 0.6
    calls: dict = {}

    def can_start(p: str) -> bool:
        calls[p] = calls.get(p, 0) + 1
        if p == "x":
            return False                       # stays busy
        if p == "weibo":
            return time.monotonic() >= free_at  # busy for a moment
        return True

    probe = H.HealthProbe(can_start=can_start, timeout=10, parallel=2, busy_wait=1.5, out_dir=str(og_tmp / "pt"))
    res = probe.run(["x", "weibo", "bilibili"])
    assert set(res) == {"weibo", "bilibili"} and probe.skipped == ["x"]
    assert calls["x"] >= 5 and calls["weibo"] >= 2, calls
    assert res["weibo"].ok and res["bilibili"].ok


def test_expired_probe_link_is_left_out_not_a_failure(og_tmp):
    """v0.9: 小红书's probe link carries a share token that expires after ~6-9 weeks; a probe failing for that
    reason gives no result (no 「探针失败」 notice) instead of a platform failure.  Other failures still count."""
    expired = ("小红书笔记 6ae7 无法访问（当前笔记暂时无法浏览）：可能已删除、仅自己可见、仅限 App 内查看，"
               "或分享链接里的 xsec_token 已过期。请在 App 里重新复制分享链接后重试")

    def runner(spec, timeout=None, job=None, on_proc=None):
        if spec.platform == "xiaohongshu":
            return H.ProbeResult(False, ErrorKind.NEED_LOGIN.value, expired, time.time(), 0.1)
        return H.ProbeResult(True, None, "解析到 1 个文件", time.time(), 0.1)

    probe = H.HealthProbe(timeout=5, out_dir=str(og_tmp / "pt"), runner=runner)
    res = probe.run(["bilibili", "xiaohongshu"])
    assert set(res) == {"bilibili"}
    assert probe.link_expired == ["xiaohongshu"] and probe.skipped == []
    assert not H.link_expired("bilibili", H.ProbeResult(False, ErrorKind.NEED_LOGIN.value, expired))

    def limited(spec, timeout=None, job=None, on_proc=None):
        return H.ProbeResult(False, ErrorKind.RATE_LIMITED.value, "小红书安全限制：访问频次异常（461），请稍后再试",
                             time.time(), 0.1)

    probe = H.HealthProbe(timeout=5, out_dir=str(og_tmp / "pt2"), runner=limited)
    res = probe.run(["xiaohongshu"])
    assert set(res) == {"xiaohongshu"} and not res["xiaohongshu"].ok and probe.link_expired == []


def test_cancel_stops_waiting_and_kills_workers(fake_worker, og_tmp, monkeypatch):
    monkeypatch.setattr(H, "BUSY_POLL", 0.1)
    fake_worker({"*": {"mode": "hang", "sleep": 30}})
    probe = H.HealthProbe(timeout=30, parallel=2, busy_wait=30, out_dir=str(og_tmp / "pt"))
    import threading

    out: dict = {}
    t = threading.Thread(target=lambda: out.setdefault("res", probe.run(["x", "weibo"])), daemon=True)
    t.start()
    assert wait_for(lambda: len(probe._procs) == 2, 15)
    probe.cancel()
    t.join(15)
    assert not t.is_alive(), "cancel must end the run quickly"
    # H2: a worker killed by cancel() reports "no files" -- that is not a platform failure, so a cancelled run
    # yields no result at all (nothing for HealthStore.add_run to turn into a "failed" flip) and nothing "skipped"
    assert out["res"] == {} and probe.skipped == []


# ====================================================================== GUI: notices, thread, dialog
@pytest.fixture
def app(request):
    from tests import qt_helpers

    return qt_helpers.qapp(request)


@pytest.fixture
def win(app, fresh_appdata, og_tmp, monkeypatch):
    from cozone.core.settings import Settings
    from cozone.gui import main_window as mw
    from cozone.gui.main_window import MainWindow
    from tests import qt_helpers

    qt_helpers.silence_message_boxes(mw)
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    w = MainWindow(s)
    w._set_paused(True)
    shown: list = []
    monkeypatch.setattr(w, "_tray_message", lambda title, text, force=False: shown.append((title, text)))
    w.balloons = shown
    yield w
    w._health_timer.stop()
    t = w._health_thread
    if t is not None:
        try:
            t.cancel()
            t.wait(5000)
        except RuntimeError:
            pass
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def _pump(app, seconds: float = 0.05):
    from PySide6.QtWidgets import QApplication

    t0 = time.monotonic()
    while time.monotonic() - t0 < seconds:
        QApplication.processEvents()
        time.sleep(0.01)


def test_window_notifies_on_flip_once_per_day(win, app):
    w = win
    day1 = time.mktime((2026, 3, 1, 10, 0, 0, 0, 0, -1))
    w.hide()
    w._on_health_done({"douyin": _r(False, "rate_limited", "429"), "x": _r(True)}, now=day1)
    assert w.notices.current == "平台探测：抖音 探针失败（限流），可能是平台改版或限流，建议稍后重试或更新内核"
    assert w.balloons == [("平台探测", "抖音 探针失败（限流），可能是平台改版或限流，建议稍后重试或更新内核")], \
        "hidden window: the notice is also a tray balloon"
    assert w.health.last_run_at() == day1 and w.health.notified["douyin"] == day1
    # same platform failing again the same day: quiet; a different platform: notice
    w.notices.clear()
    w._on_health_done({"douyin": _r(False, "transient", "timeout")}, now=day1 + 3600)
    assert w.notices.current == "" and len(w.balloons) == 1
    w.show()
    _pump(app)
    w._on_health_done({"x": _r(False, "need_login", "login wall")}, now=day1 + 7200)
    assert w.notices.current.startswith("平台探测：X / Twitter 探针失败（需要登录）")
    assert len(w.balloons) == 1, "visible window: no balloon"
    # recovery: quiet info notice, no balloon
    w._on_health_done({"douyin": _r(True), "x": _r(False, "need_login")}, now=day1 + 10800)
    assert w.notices.current == "平台探测：抖音 探针恢复正常，平台可用" and len(w.balloons) == 1
    assert w.notices.history[-1][3] == "info"
    # the file is on disk under the redirected APPDATA
    assert w.health.path.exists() and str(w.health.path).startswith(os.environ["APPDATA"])


def test_window_tick_schedule_with_injected_clock(win, monkeypatch):
    w = win
    w.s.health_probe_scope = "all"             # (v0.16: 「我使用的平台」 of a fresh window is empty: no run at all)
    calls: list = []
    monkeypatch.setattr(w, "_start_health_probe", lambda platforms=None, busy_wait=H.BUSY_WAIT: calls.append(1) or True)
    assert w._health_timer.isActive() and w._health_timer.interval() == 60_000
    start = w._started_at
    assert w._health_tick(start + 30) is False and calls == [], "not within the first 2 minutes"
    assert w._health_tick(start + 121) is True and calls == [1], "never probed -> runs 2 min after start"
    w.health.add_run({"x": _r(True)}, now=start + 121)
    assert w._health_tick(start + 121 + 23 * 3600) is False and calls == [1]
    assert w._health_tick(start + 121 + 24 * 3600) is True and calls == [1, 1]
    w.s.health_probe = False
    assert w._health_tick(start + 121 + 48 * 3600) is False and calls == [1, 1], "setting off -> never"
    w.s.health_probe = True
    monkeypatch.setattr(w, "_health_running", lambda: True)
    assert w._health_tick(start + 121 + 48 * 3600) is False, "a run in progress is never doubled"


def test_window_runs_probe_in_thread_end_to_end(win, app, fake_worker):
    w = win
    fake_worker({"bilibili": {"mode": "ok"}, "weibo": {"mode": "error", "kind": "rate_limited", "msg": "429"}})
    # a RUNNING weibo task blocks the weibo probe only while it runs
    assert w._health_can_start("weibo") and w._health_can_start("bilibili")
    w.sched.cooldown_until["x"] = w.sched.clock() + 600
    assert not w._health_can_start("x"), "a cooling-down platform is not probed"
    assert w._start_health_probe(["bilibili", "weibo"]) is True
    assert w._health_running() and w._start_health_probe(["bilibili"]) is False, "one run at a time"
    assert wait_for(lambda: (_pump(app), not w._health_running())[1], 30)
    _pump(app, 0.2)
    latest = w.health.latest()
    assert latest["bilibili"].ok and not latest["weibo"].ok and latest["weibo"].kind == "rate_limited"
    assert w.notices.current.startswith("平台探测：微博 探针失败（限流）")
    assert w._health_thread is None
    assert not H.probe_dir().exists()


def test_health_dialog_offscreen(win, app, monkeypatch):
    from PySide6.QtGui import QPalette

    from cozone.gui import health_dialog as hd

    w = win
    day1 = time.mktime((2026, 3, 1, 10, 0, 0, 0, 0, -1))
    w.health.add_run({"douyin": _r(False, "rate_limited", "HTTP 429", at=day1), "x": _r(True, at=day1)}, now=day1)
    w.health.add_run({"douyin": _r(True, at=day1 + 60)}, now=day1 + 60)
    dlg = w._open_health()
    assert dlg is w._health_dlg and isinstance(dlg, hd.HealthDialog) and dlg.isVisible()
    assert [dlg.table.horizontalHeaderItem(c).text() for c in range(dlg.table.columnCount())] == \
        ["平台", "上次探测", "结果", "耗时", "最近错误"]
    assert dlg.table.rowCount() == len(PLATFORMS)
    rows = {dlg.table.item(r, 0).data(hd.Qt.UserRole): r for r in range(len(PLATFORMS))}
    assert set(rows) == set(PLATFORMS)
    dy, x, tt = rows["douyin"], rows["x"], rows["tiktok"]
    assert dlg.table.item(dy, 0).text() == "抖音" and dlg.table.item(dy, 2).text() == "正常"
    assert dlg.table.item(dy, 4).text() == "HTTP 429", "the last error stays visible after a recovery"
    assert dlg.table.item(dy, 3).text() == "1.5 秒"
    assert dlg.table.item(x, 2).text() == "正常" and dlg.table.item(x, 4).text() == ""
    assert dlg.table.item(tt, 1).text() == "从未" and dlg.table.item(tt, 2).text() == "—"
    w.health.add_run({"x": _r(False, "need_login", "login wall", at=day1 + 120)}, now=day1 + 120)
    dlg.refresh()
    assert dlg.table.item(x, 2).text() == "失败（需要登录）" and dlg.table.item(x, 4).text() == "login wall"
    assert dlg.table.item(x, 2).foreground().color() != dlg.table.item(dy, 2).foreground().color()
    light = QPalette()
    light.setColor(QPalette.Base, hd.QColor("#ffffff"))
    ok_l, bad_l, _ = hd.status_colors(light)
    dark = QPalette()
    dark.setColor(QPalette.Base, hd.QColor("#202020"))
    ok_d, bad_d, _ = hd.status_colors(dark)
    assert bad_d.lightness() > bad_l.lightness() and ok_d.lightness() > ok_l.lightness(), "dark mode: brighter"
    # 立即探测 -> main window starts the thread (patched here), the button is disabled while it runs
    started: list = []
    monkeypatch.setattr(w, "_start_health_probe", lambda platforms=None, busy_wait=H.BUSY_WAIT: started.append(busy_wait) or True)
    running = {"v": False}
    monkeypatch.setattr(w, "_health_running", lambda: running["v"])
    dlg.is_running = w._health_running
    assert dlg.btn_probe.isEnabled() and dlg.btn_probe.text() == "立即探测"
    dlg.btn_probe.click()
    assert started == [30.0], "a manual probe waits at most 30 s for a busy platform"
    running["v"] = True
    dlg.set_running(True)
    assert not dlg.btn_probe.isEnabled() and dlg.btn_probe.text() == "探测中…" and "正在探测" in dlg.status.text()
    dlg.on_progress("weibo", None)
    assert dlg.status.text() == "微博：有任务正在下载，本轮跳过"
    dlg.on_progress("weibo", _r(False, "transient"))
    assert dlg.status.text() == "微博：失败（可能改版）"
    running["v"] = False
    dlg.set_running(False)
    assert dlg.btn_probe.isEnabled() and dlg.status.text().startswith("上次探测：")
    opened: list = []
    monkeypatch.setattr(hd.QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()))
    dlg.btn_folder.click()
    assert opened and os.path.normcase(opened[0]) == os.path.normcase(str(w.health.path.parent))
    # tray menu + toolbar entries open the same dialog
    assert "平台状态…" in [a.text() for a in w.tray.contextMenu().actions()]
    assert w.health_act.text() == "状态" and w.health_act.toolTip().startswith("平台状态")
    dlg.close()
    _pump(app)
    assert w._health_dlg is None


def test_settings_checkbox_roundtrip(win):
    from cozone.core.settings import Settings
    from cozone.gui.settings_dialog import SettingsDialog

    w = win
    sd = SettingsDialog(w.s, w, tab="general")
    # v0.16: 「仅我使用的平台 / 全部 / 关闭」 (health_probe_scope; health_probe follows it)
    assert sd.probe_scope.currentData() == "mine" and sd.probe_scope.currentText() == "每天探测我使用的平台"
    sd.probe_scope.setCurrentIndex(sd.probe_scope.findData("off"))
    sd._save()
    assert w.s.health_probe is False and Settings.load().health_probe is False
    assert Settings.load().health_probe_scope == "off"
    assert w._health_tick(w._started_at + 1e6) is False
    sd2 = SettingsDialog(w.s, w)
    assert sd2.probe_scope.currentData() == "off"
    sd2.probe_scope.setCurrentIndex(sd2.probe_scope.findData("all"))
    sd2._save()
    assert Settings.load().health_probe is True and Settings.load().health_probe_scope == "all"


def test_leaked_window_cannot_probe_after_its_test(app, fresh_appdata, og_tmp, fake_worker, quiesce_gui):
    """The old flake: a MainWindow an earlier test left alive found the daily probe due (2 min after its start)
    and ran a real probe thread whose workers -- started through the *current* test's patched worker_command --
    overwrote this module's seen/<platform>.json.  conftest's autouse guard stops every leaked window's timers
    and cancels its probe thread after each test; here it is exercised on purpose on a window nobody shuts down."""
    from PySide6.QtCore import QTimer

    from cozone.core.settings import Settings
    from cozone.gui import main_window as mw
    from cozone.gui.main_window import MainWindow
    from tests import qt_helpers

    qt_helpers.silence_message_boxes(mw)
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), False, False
    s.health_probe_scope = "all"               # (v0.16: 「我使用的平台」 of a fresh window is empty: no run at all)
    leaked = MainWindow(s)
    leaked._set_paused(True)
    try:
        fake_worker({"*": {"mode": "hang", "sleep": 30}})
        leaked._started_at -= 3 * H.START_DELAY                  # as if created minutes ago by another test
        assert leaked._health_tick() is True, "due: the leaked window starts a probe on its own"
        t = leaked._health_thread
        assert wait_for(lambda: len(t.probe._procs) >= 1, 15)
        assert quiesce_gui() >= 1
        assert not t.isRunning(), "the leaked probe thread is cancelled and waited for"
        assert not any(x.isActive() for x in leaked.findChildren(QTimer)), "no timer of the window keeps running"
    finally:
        t = leaked._health_thread
        if t is not None:
            t.cancel()
            t.wait(5000)
        leaked.sched.shutdown()
        if leaked._indexer is not None:
            leaked._indexer.stop()


def test_shutdown_cancels_running_probe(win, app, fake_worker):
    w = win
    fake_worker({"*": {"mode": "hang", "sleep": 30}})
    assert w._start_health_probe(["x"]) is True
    t = w._health_thread
    assert wait_for(lambda: len(t.probe._procs) == 1, 15)
    t0 = time.monotonic()
    w._shutdown()
    assert time.monotonic() - t0 < 10 and not w._health_timer.isActive()
    assert wait_for(lambda: not t.isRunning(), 10), "the probe thread ends once its worker is killed"
    assert w.health.latest() == {}, "a cancelled run is not recorded"
    assert ErrorKind.TRANSIENT.value == "transient"
