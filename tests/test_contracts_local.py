"""v0.12 contract step (C3 - C6, the parts without Qt), offline.

C3  ``LOCAL_CUT_REASON`` / ``is_outside_cut`` (engines/common.py): the marker of a run this machine's problem stopped
    is told like the scheduler's cut-short marker (``full_scan_note``) and survives a task that runs meanwhile
    (``_note_outside``); ``CUT_SHORT_REASON`` / ``mark_cut_short`` do not change.  The scheduler (G3's waiting gates,
    which replaced the contract step's interim retry): a LOCAL attempt waits at its gate (QUEUED, no retry used) and
    never counts as a platform failure (no automatic update, no notice, no cooldown, no throttle); the problem is
    announced once through ``on_local``; the labels 「本机问题」 (subscriptions, health) and a health probe that failed
    because of this machine (no flip, no 「探针失败」 notice).  (More: tests/test_disk_guard.py, test_net_wait.py.)
C5  ``Library.rename_src`` and ``relocate.running_tasks`` (``relocate.rename_folder`` itself, the real rename:
    tests/test_library_relocate.py).
C6  ``Settings.min_free_gb`` (validated, ``reserve_gb``), ``TaskOptions.min_free_mb`` through tasks.json / the worker
    pipe, the scheduler's ``on_local`` / ``get_reserve_gb`` defaults.
(C3 rules / worker / events: tests/test_errors_mapping.py; GUI wiring and C7: tests/test_contracts_local_gui.py)
"""
from __future__ import annotations

import io
import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from cozone.core import health as H
from cozone.core import relocate
from cozone.core import scheduler as S
from cozone.core.errors import ErrorKind
from cozone.core.events import Emitter
from cozone.core.library import Library
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.settings import DEFAULT_MIN_FREE_GB, Settings, app_dir
from cozone.core.subscriptions import ERROR_KIND_LABELS, kind_label
from cozone.core.task_state import TaskState
from cozone.engines import base, common
from cozone.engines.common import CUT_SHORT_REASON, LOCAL_CUT_REASON, IncompleteMarker, is_outside_cut

DISK_MSG = "OSError: [Errno 28] No space left on device"
DNS_MSG = "ConnectionError: HTTPSConnectionPool(host='weibo.com', port=443): Max retries exceeded (Caused by " \
          "NameResolutionError(\"Failed to resolve 'weibo.com' ([Errno 11001] getaddrinfo failed)\"))"


@pytest.fixture(autouse=True)
def _real_writes(monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)


# ====================================================================== C3: the local cut-short marker
@pytest.mark.parametrize("reason, outside", [
    (CUT_SHORT_REASON, True), (LOCAL_CUT_REASON, True), (" ".join(LOCAL_CUT_REASON.split(" / ")), False),
    ("  " + LOCAL_CUT_REASON.replace(" / ", "  /  ") + " ", True),      # whitespace as a marker line folds it
    ("rate_limited: HTTP 412", False), ("local: 磁盘空间不足", False), ("", False), (None, False),
])
def test_is_outside_cut(reason, outside):
    assert is_outside_cut(reason) is outside


def test_cut_short_reason_is_unchanged():
    assert CUT_SHORT_REASON == "上次运行被中断（取消 / 暂停 / 下载进程无响应 / 退出程序）"
    assert LOCAL_CUT_REASON == "上次运行因本机问题中断（磁盘空间不足 / 下载目录不可用 / 网络不可用）"


def test_a_local_cut_marker_forces_one_full_scan_and_says_why(og_tmp):
    folder = og_tmp / "weibo" / "someone"
    folder.mkdir(parents=True)
    assert common.mark_cut_short(folder, LOCAL_CUT_REASON)
    m = IncompleteMarker(folder)
    st = m.read()
    assert (st["kind"], st["reason"], st["failed"]) == (common.INTERRUPTED, LOCAL_CUT_REASON, [])
    assert m.forces_full_scan() and m.forces_full_scan(logged_in=True)
    assert common.full_scan_note(folder) == LOCAL_CUT_REASON + "，本次忽略「只补新内容」做一次完整扫描"
    assert common.full_scan_note(folder, "「最多 3 条」") == common.LIMITED_SCAN_NOTE.format(
        why=LOCAL_CUT_REASON, limits="「最多 3 条」")
    # the scheduler's marker is told the same way as before
    m.clear()
    assert common.mark_cut_short(folder)
    assert common.full_scan_note(folder) == CUT_SHORT_REASON + "，本次忽略「只补新内容」做一次完整扫描"


def test_a_local_cut_marker_with_a_date_range_is_closed_by_a_scan_of_that_range(og_tmp):
    folder = og_tmp / "weibo" / "someone"
    folder.mkdir(parents=True)
    opts = TaskOptions(stop_on_existing=5, date_from="20260101")
    assert common.mark_cut_short(folder, LOCAL_CUT_REASON, opts)
    st = IncompleteMarker(folder).read()
    assert st["reason"] == LOCAL_CUT_REASON and st["scope"] == (0, "20260101", "")
    # a run limited to that range scans it completely: no 「只完整检查这个范围」, the scan closes the gap
    assert common.full_scan_note(folder, "「日期范围」", (0, "20260101", "")) == \
        LOCAL_CUT_REASON + "，本次忽略「只补新内容」做一次完整扫描"


def _spec(og_tmp, **opts) -> TaskSpec:
    o = dict(stop_on_existing=5)
    o.update(opts)
    return TaskSpec(url="https://weibo.com/u/2803301701", platform="weibo", kind="profile", out_dir=str(og_tmp),
                    options=TaskOptions(**o))


@pytest.mark.parametrize("reason", [LOCAL_CUT_REASON, CUT_SHORT_REASON])
def test_a_local_cut_marker_written_while_a_task_runs_survives_that_task(og_tmp, reason):
    """Another task of the same author was stopped by a full disk while this one listed: this task's complete
    listing must not clear the marker (``_note_outside`` applies it again), in finish_listing and in the worker's
    settle_listings."""
    folder = og_tmp / "weibo" / "someone"
    folder.mkdir(parents=True)
    em = Emitter(io.StringIO())
    assert common.make_streak(_spec(og_tmp), em, folder).limit == 5          # no marker as the listing starts
    assert common.mark_cut_short(folder, reason)
    common.finish_listing(em, folder, complete=True)
    common.settle_listings(em)
    st = IncompleteMarker(folder).read()
    assert (st["kind"], st["reason"]) == (common.INTERRUPTED, reason)
    # the next task (the marker was there when it started) scans everything and its complete listing clears it
    em = Emitter(io.StringIO())
    assert common.make_streak(_spec(og_tmp), em, folder).limit == 0
    common.finish_listing(em, folder, complete=True)
    common.settle_listings(em)
    assert not IncompleteMarker(folder).exists()


# ====================================================================== C3 / G3: the scheduler's waiting gates
class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


def wait_for(pred, timeout: float = 10.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


@pytest.fixture
def fake_runs(monkeypatch, fresh_appdata):
    """``Scheduler._run`` replaced by a scripted outcome fed into the real ``_finish`` (as test_scheduler_policy).  The
    gates' probes are stubbed: the network stays down, the drive has 0.2 GB free."""
    monkeypatch.setattr(S, "RETRY_DELAY", 1.0)
    monkeypatch.setattr(S, "net_reachable", lambda target: False)
    monkeypatch.setattr(S, "free_space", lambda path: (int(0.2 * S.GB), 100 * S.GB))
    plan: dict = {}
    attempts: dict = {}
    made: list = []

    def fake_run(sched, st):
        attempts[st.id] = attempts.get(st.id, 0) + 1
        time.sleep(0.02)
        msg, kw = plan.get(st.spec.platform, ("", {}))
        if not msg:
            st.total = st.ok = 1
            sched._finish(st, [], False)
        else:
            sched._finish(st, [msg], False, **kw)

    monkeypatch.setattr(S.Scheduler, "_run", fake_run)

    def make(auto_retry: int = 1):
        sched = S.Scheduler(lambda: (6, {}), lambda st: None, auto_retry=lambda: auto_retry)
        sched.clock = Clock(time.time())
        sched.last_update_time = lambda: 0.0
        sched.check_updates = lambda: True
        sched.updates, sched.notices, sched.locals = [], [], []
        sched.apply_updates = lambda: sched.updates.append(1) or {}
        sched.on_notice = lambda title, text: sched.notices.append((title, text))
        sched.on_local = lambda what, text: sched.locals.append((what, text))
        made.append(sched)
        return sched

    yield make, plan, attempts
    for s in made:
        s.shutdown()


def _weibo(i: int) -> TaskSpec:
    return TaskSpec(url=f"https://weibo.com/1234567890/ABC{i}", platform="weibo", kind="single", out_dir="x")


@pytest.mark.parametrize("msg, what, text", [(DISK_MSG, "disk", "等待磁盘空间：剩余 0.2 GB"),
                                             (DNS_MSG, "net", "网络不可用，等待恢复")])
def test_local_failures_wait_and_are_never_a_platform_failure(fake_runs, msg, what, text):
    make, plan, attempts = fake_runs
    sched = make(auto_retry=1)
    plan["weibo"] = (msg, {})                     # no kind: the scheduler's keyword fallback says LOCAL
    tasks = [sched.add(_weibo(i)) for i in range(4)]       # more than FAILURE_THRESHOLD, within its window
    assert wait_for(lambda: all(t.local_wait == what for t in tasks)), [(t.status, t.message) for t in tasks]
    sched.clock.t += 5
    sched.poke()
    time.sleep(0.6)                               # (the loop keeps them waiting)
    # (the platform's limit is 2: the first two failed, the gate held the other two before they ever started)
    assert sorted(attempts.values()) == [1, 1] and len(attempts) == 2
    for t in tasks:
        assert (t.status, t.retries, t.error_kind) == (S.QUEUED, 0, "local" if t.id in attempts else "")
        assert t.message.startswith(text) and not t.auto_updated and S.PLATFORM_FAIL_NOTE not in t.message
        assert t.id not in attempts or any(
            m.startswith(f"本机问题（{'磁盘空间不足' if what == 'disk' else '网络不可用'}）：") and "不算失败" in m
            for _, _, m in t.logs)
    assert sched.updates == [] and sched.notices == [], "no automatic extractor update, no 「平台多次失败」"
    assert sched._failures == {} and sched.cooldown_until == {} and sched.throttle == {}
    assert [w for w, _ in sched.locals] == [what], "announced once, not once per task or attempt"


def test_the_same_failures_without_the_local_text_still_count(fake_runs, monkeypatch):
    """Control: the platform-failure detection itself is unchanged (with the network up: a TRANSIENT failure while the
    network probe fails waits at the network gate, test_net_wait.py)."""
    monkeypatch.setattr(S, "net_reachable", lambda target: True)
    make, plan, attempts = fake_runs
    sched = make(auto_retry=0)
    plan["weibo"] = ("JSONDecodeError: Expecting value", {})
    tasks = [sched.add(_weibo(i)) for i in range(3)]
    # (v0.16: 微博's own engine is never updated automatically - the detection says 「平台多次失败」 instead)
    assert wait_for(lambda: all(not t.active and S.PLATFORM_FAIL_NOTE in t.message for t in tasks))
    assert sched.updates == [] and sched.locals == []


@pytest.fixture
def idle(fresh_appdata, monkeypatch):
    """A scheduler that never starts anything: the tests drive ``_finish`` by hand (no loop thread, so no gate is
    looked at behind their back)."""
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    sched = S.Scheduler(lambda: (0, {}), lambda st: None, auto_retry=lambda: 1)
    sched.locals = []
    sched.on_local = lambda what, text: sched.locals.append((what, text))
    yield sched
    sched.shutdown()


def _running(sched, i: int = 0) -> TaskState:
    st = sched.add(_weibo(i))
    st.status = S.RUNNING
    return st


def test_explicit_local_kind_with_its_cause(idle):
    st = _running(idle)
    idle._finish(st, ["下载盘拔了"], False, kind=ErrorKind.LOCAL, local="root")
    assert (st.status, st.retries, st.local_wait, st.message) == (S.QUEUED, 0, "root", S.ROOT_WAIT)
    assert [w for w, _ in idle.locals] == ["root"]
    assert any(m.startswith("本机问题（下载目录不可用）：") for _, _, m in st.logs)
    # a LOCAL error that names no cause: retried like a TRANSIENT one (never a platform failure), nothing to announce
    st2 = _running(idle, 1)
    idle._finish(st2, ["某个本机错误"], False, kind=ErrorKind.LOCAL)
    assert (st2.status, st2.retries, st2.local_wait) == (S.QUEUED, 1, "") and st2.message.startswith("本机问题，")
    assert len(idle.locals) == 1
    assert any(m == "本机问题：不算平台失败，不触发内核更新" for _, _, m in st2.logs)


def test_a_local_error_after_saved_files_waits_and_scans_everything_next_time(idle, monkeypatch):
    monkeypatch.setattr(S, "free_space", lambda path: (int(0.2 * S.GB), 100 * S.GB))
    st = _running(idle)
    st.ok = st.total = 2
    idle._finish(st, ["磁盘空间不足"], False, kind=ErrorKind.LOCAL, local="disk")
    assert (st.status, st.local_wait, st.error_kind, st.retries) == (S.QUEUED, "disk", "local", 0)
    assert st.interrupted, "the next attempt ignores 「只补新内容」 once (the worker marked the folders as well)"
    assert [w for w, _ in idle.locals] == ["disk"]


def test_a_cancelled_task_reports_nothing(idle):
    st = _running(idle)
    idle.cancel(st.id)
    idle._finish(st, [DISK_MSG], False)
    assert st.status == S.CANCELED and idle.locals == []


def test_a_missing_download_root_waits_for_it(idle, monkeypatch):
    """(It used to fail PERMANENT; G3: the task waits for the drive.)"""
    monkeypatch.setattr(S, "root_available", lambda out_dir: False)
    st = _running(idle)
    idle._finish(st, [DISK_MSG], False)
    assert (st.status, st.local_wait, st.error_kind, st.retries) == (S.QUEUED, "root", "local", 0)
    assert [w for w, _ in idle.locals] == ["root"], "the missing drive, whatever the error text said"


def test_a_broken_on_local_hook_never_breaks_the_scheduler(idle):
    def boom(what, text):
        raise RuntimeError("hook")

    idle.on_local = boom
    st = _running(idle)
    idle._finish(st, [DISK_MSG], False)
    assert st.status == S.QUEUED and st.retries == 0 and st.local_wait == "disk"


def test_default_hooks_are_harmless(fresh_appdata):
    sched = S.Scheduler(lambda: (0, {}), lambda st: None)
    try:
        assert sched.on_local("disk", "x") is None and sched.get_reserve_gb() == 0.0
    finally:
        sched.shutdown()


@pytest.fixture
def fake_worker(monkeypatch, og_tmp, fresh_appdata):
    """The real ``_run`` / ``_finish`` with the worker faked at the module seams (as test_audit2_core)."""
    box = {"events": []}

    class _Proc:
        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(S, "spawn_worker", lambda job=None: _Proc())
    monkeypatch.setattr(S, "feed_spec", lambda proc, spec: None)
    monkeypatch.setattr(S, "iter_events", lambda proc: iter(list(box["events"])))
    sched = S.Scheduler(lambda: (1, {}), lambda st: None)
    sched.set_paused(True)
    sched.locals = []
    sched.on_local = lambda what, text: sched.locals.append((what, text))

    def run_once(st: TaskState, events: list[dict]) -> None:
        box["events"] = events
        st.status = S.RUNNING
        sched._run(st)

    sched.run_once = run_once
    yield sched
    sched.shutdown()


def test_run_passes_the_local_field_of_the_error_event(fake_worker, og_tmp):
    sched = fake_worker
    st = sched.add(TaskSpec(url="https://weibo.com/u/2803301701", platform="weibo", kind="profile",
                            out_dir=str(og_tmp)))
    path = str(og_tmp / "weibo" / "someone" / "a.jpg")
    sched.run_once(st, [{"t": "file", "status": "fail", "path": path, "msg": "磁盘空间不足", "local": True},
                        {"t": "error", "msg": "下载目录写不进去", "kind": "local", "need_login": False,
                         "need_verify": False, "local": "disk"},
                        {"t": "done", "ok": 0, "skip": 0, "fail": 1, "incomplete": False}])
    assert (st.status, st.error_kind, st.local_wait, st.retries) == (S.QUEUED, "local", "disk", 0)
    assert [w for w, _ in sched.locals] == ["disk"], "the event's own cause, not one read from the text"
    assert any(m.startswith("失败（本机问题）: " + path) for _, _, m in st.logs)


# ====================================================================== C3: labels, health
def test_labels():
    assert ERROR_KIND_LABELS["local"] == "本机问题" and kind_label("local") == kind_label(ErrorKind.LOCAL) == "本机问题"
    assert H.kind_text("local") == "本机问题"
    text = H.failure_text("weibo", H.ProbeResult(False, "local", "getaddrinfo failed"))
    assert text.startswith("微博 探针失败（本机问题）") and "不代表平台不可用" in text


def _r(ok: bool, kind=None) -> H.ProbeResult:
    return H.ProbeResult(ok, kind, "msg", time.time(), 1.0)


def test_a_probe_that_failed_because_of_this_machine_is_no_flip(og_tmp):
    store = H.HealthStore(og_tmp / "health.json")
    flips = store.add_run({"weibo": _r(True), "x": _r(False, "transient")}, 1.0)
    assert [(f.platform, f.state) for f in flips] == [("x", "failed")]
    # offline: both fail because of this machine - recorded, no flip either way
    flips = store.add_run({"weibo": _r(False, "local"), "x": _r(False, "local")}, 2.0)
    assert flips == [] and store.latest()["weibo"].kind == "local"
    # back online: 微博 was fine before the offline run (no 「恢复」), X really failed before it (恢复)
    flips = store.add_run({"weibo": _r(True), "x": _r(True)}, 3.0)
    assert [(f.platform, f.state) for f in flips] == [("x", "recovered")]
    # ok -> local -> a real failure: that one flips
    store.add_run({"weibo": _r(False, "local")}, 4.0)
    assert [(f.platform, f.state) for f in store.add_run({"weibo": _r(False, "rate_limited")}, 5.0)] == [
        ("weibo", "failed")]
    # a platform probed for the first time while offline: no flip; its first real result decides
    assert store.add_run({"douyin": _r(False, "local")}, 6.0) == []
    assert [(f.platform, f.state) for f in store.add_run({"douyin": _r(False, "permanent")}, 7.0)] == [
        ("douyin", "failed")]
    # saved and loaded again: the same baseline
    again = H.HealthStore.load(og_tmp / "health.json")
    assert again.add_run({"weibo": _r(False, "local")}, 8.0) == []


# ====================================================================== C5: Library.rename_src
def _media(root: Path, platform: str, author: str, work: str) -> Path:
    p = root / platform / author / f"20260101_{work}_1.jpg"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"jpg")
    return p


def test_rename_src_moves_every_post_of_a_source_in_one_go(og_tmp):
    root = og_tmp / "dl"
    lib = Library(og_tmp / "library.db")
    try:
        old, new, other = "bilibili:collection:123", "bilibili:collection:123:season:9", "x:profile:nasa"
        for i in range(5):
            lib.add_file(_media(root, "bilibili", "某UP", f"BV{i}"), root=root, new=True, src=old)
        lib.add_file(_media(root, "x", "nasa", "777"), root=root, new=True, src=other)
        lib.add_file(_media(root, "x", "nasa", "778"), root=root)                       # not new, no source
        seen = lib.search(src=old, limit=1)[0]["id"]
        assert lib.mark_seen([seen]) == 1                                               # seen, source kept
        assert lib.new_counts() == {old: 4, other: 1}
        rev = lib.revision
        assert lib.rename_src(old, new) == 5, "seen and unseen posts of the source"
        assert lib.revision > rev
        assert lib.new_counts() == {new: 4, other: 1}
        assert len(lib.search(src=new, limit=50)) == 5 and lib.search(src=old, limit=50) == []
        assert {s["src"]: s["posts"] for s in lib.subscription_sources()} == {new: 5, other: 1}
        rev = lib.revision
        for a, b in ((old, new), (new, new), ("", new), ("nothing:here", new)):
            assert lib.rename_src(a, b) == 0
        assert lib.revision == rev, "nothing changed: no revision bump"
        assert lib.rename_src(new, "") == 5 and lib.new_counts() == {"": 4, other: 1}
    finally:
        lib.close()


def test_rename_src_is_one_transaction(og_tmp, monkeypatch):
    root = og_tmp / "dl"
    lib = Library(og_tmp / "library.db")
    try:
        for i in range(3):
            lib.add_file(_media(root, "weibo", "某人", f"W{i}"), root=root, new=True, src="weibo:profile:1")
        con = lib._conn()
        con.execute("CREATE TRIGGER boom BEFORE UPDATE OF new_src ON items WHEN NEW.work_id = 'W2' "
                    "BEGIN SELECT RAISE(ABORT, 'boom'); END")
        con.commit()
        with pytest.raises(sqlite3.Error, match="boom"):
            lib.rename_src("weibo:profile:1", "weibo:profile:2")
        assert lib.new_counts() == {"weibo:profile:1": 3}, "all or nothing"
    finally:
        lib.close()


# ====================================================================== C5: relocate
def test_running_tasks_lists_platform_and_folder_of_running_tasks(idle):
    a, b, c, d = (idle.add(TaskSpec(url=u, platform=p, kind="profile", out_dir="x")) for u, p in (
        ("https://weibo.com/u/1", "weibo"), ("https://x.com/nasa", "x"), ("https://weibo.com/u/2", "weibo"),
        ("https://www.douyin.com/user/MS4wLjABAAAA1", "douyin")))
    a.status = b.status = d.status = S.RUNNING
    b.folder = r"C:\dl\x\nasa"
    d.status = S.PAUSED                                     # not running
    assert c.status == S.QUEUED
    assert relocate.running_tasks(idle) == [("weibo", ""), ("x", r"C:\dl\x\nasa")]


def test_running_tasks_from_a_snapshot_taken_while_another_thread_holds_the_lock(idle):
    st = idle.add(_weibo(0))
    st.status = S.RUNNING
    got = []
    with idle._lock:                                        # (an RLock: another thread has to wait for it)
        t = threading.Thread(target=lambda: got.append(relocate.running_tasks(idle)))
        t.start()
        time.sleep(0.2)
        assert got == [], "it reads the scheduler's snapshot under its lock"
    t.join(5)
    assert got == [[("weibo", "")]]


def test_running_tasks_never_raises():
    class Broken:
        def snapshot(self):
            raise RuntimeError("gone")

    class Odd:
        def snapshot(self):
            return [None, {"status": "running"}, {"status": "running", "spec": "junk", "folder": None}]

    assert relocate.running_tasks(Broken()) == [] and relocate.running_tasks(None) == []
    assert relocate.running_tasks(Odd()) == [("", ""), ("", "")]


# ====================================================================== C6: settings / task options
def _settings_file() -> Path:
    return app_dir() / "settings.json"


def test_min_free_gb_default_and_round_trip(fresh_appdata):
    s = Settings()
    assert s.min_free_gb == DEFAULT_MIN_FREE_GB == 2.0 and s.reserve_gb() == 2.0
    s.min_free_gb = 5.5
    s.save()
    assert json.loads(_settings_file().read_text("utf-8"))["min_free_gb"] == 5.5
    t = Settings.load()
    assert t.min_free_gb == 5.5 and list(t.load_errors) == []
    t.min_free_gb = 0                                         # 0 = no check, a valid value
    t.save()
    u = Settings.load()
    assert u.min_free_gb == 0.0 and u.reserve_gb() == 0.0 and list(u.load_errors) == []
    _settings_file().write_text(json.dumps({"out_dir": "D:/dl"}), "utf-8")      # an older settings.json
    v = Settings.load()
    assert v.min_free_gb == 2.0 and list(v.load_errors) == []


@pytest.mark.parametrize("raw, value, error", [
    ("3", 3.0, False), ("1.5", 1.5, False), ('"2.5"', 2.5, False), ("0", 0.0, False),
    ("-1", 2.0, True), ("-0.5", 2.0, True), ('"abc"', 2.0, True), ("true", 2.0, True), ("null", 2.0, True),
    ("NaN", 2.0, True), ("Infinity", 2.0, True), ("-Infinity", 2.0, True), ("[1]", 2.0, True),
])
def test_min_free_gb_is_validated_like_the_other_numbers(fresh_appdata, raw, value, error):
    _settings_file().write_text('{"min_free_gb": %s}' % raw, "utf-8")
    s = Settings.load()
    assert s.min_free_gb == value and isinstance(s.min_free_gb, float)
    errs = [e for e in s.load_errors if e.startswith("min_free_gb")]
    assert bool(errs) is error, s.load_errors


@pytest.mark.parametrize("v, gb", [(2, 2.0), (0.25, 0.25), (0, 0.0), (-3, 0.0), ("x", 0.0), (None, 0.0),
                                   (float("nan"), 0.0), (float("inf"), 0.0), (True, 0.0)])
def test_reserve_gb_never_raises(v, gb):
    s = Settings()
    s.min_free_gb = v
    assert s.reserve_gb() == gb


def test_min_free_mb_through_tasks_json_and_the_worker_pipe():
    assert TaskOptions().min_free_mb == 0
    spec = TaskSpec(url="https://weibo.com/u/1", platform="weibo", kind="profile", out_dir="x",
                    options=TaskOptions(min_free_mb=2048))
    assert TaskSpec.from_json(spec.to_json()).options.min_free_mb == 2048
    st = TaskState.from_dict(json.loads(json.dumps(TaskState(spec).to_dict())))
    assert st.spec.options.min_free_mb == 2048
    d = json.loads(spec.to_json())
    del d["options"]["min_free_mb"]                           # a tasks.json written by v0.11
    assert TaskSpec.from_dict(d).options.min_free_mb == 0


@pytest.mark.parametrize("raw, mb", [(None, 0), ("abc", 0), (-5, 0), ("2048", 2048), (1536.9, 1536), (True, 0),
                                     (float("inf"), 0), (float("nan"), 0), ([1], 0), (3072, 3072)])
def test_min_free_mb_from_a_hand_edited_task(raw, mb):
    d = {"url": "https://weibo.com/u/1", "platform": "weibo", "kind": "profile", "out_dir": "x",
         "options": {"min_free_mb": raw, "max_items": 3}}
    o = TaskSpec.from_dict(d).options
    assert o.min_free_mb == mb and o.max_items == 3


def test_scheduler_hooks_exist_with_harmless_defaults_and_can_be_replaced(fresh_appdata):
    sched = S.Scheduler(lambda: (0, {}), lambda st: None)
    try:
        sched.set_paused(True)                    # (no pass of the loop: nothing probes the network)
        sched.get_reserve_gb = lambda: 7.5
        got = []
        sched.on_local = lambda what, text: got.append((what, text))
        st = sched.add(_weibo(0))
        st.status = S.RUNNING
        sched._finish(st, [DNS_MSG], False)
        assert sched.get_reserve_gb() == 7.5 and got == [("net", S.NET_NOTICE.format(what="微博的域名解析失败"))]
    finally:
        sched.shutdown()
