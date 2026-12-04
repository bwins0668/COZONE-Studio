"""v0.16 contract step, core side (C1, C6 - C10, C12, C14): offline.

What the contract adds and the groups build on (the plan's CONTRACTS):

* C1  core/platforms.py: the platform registry; the old lists derive from it with the same contents and order.
* C6  core/task_display.py: display statuses, the progress bar's mode / value / text, the queued rows' wait texts -
  read-only (tasks.json, the archive and the gate see nothing of it).
* C7  Scheduler platform state: a pause that also holds back tasks added later (``pause_platform`` /
  ``resume_platform`` / ``paused_platforms`` / ``restore_platform_pauses``), rests (``rest``),
  ``platform_block`` / ``platform_until`` / ``platform_states`` and the ``on_platform_state`` hook (told outside the
  lock at pause / resume, a rest, and the five places a cooldown starts or grows).
* C8  priority tiers (PRIORITY_BULK, ``priority_tier``).
* C9  ``task_snapshot`` / ``unfinished_url_keys`` / ``unload_queued`` / ``pacing_for`` (``get_pacing`` hook),
  ``TaskState.error_reason`` (saved while set) and ``listing_settled`` (runtime only).
* C10 BulkQueue: ``ensure_v016_schema`` (real) and the stubs G3 fills in.
* C12 the new settings keys, their load validation, ``auto_update_kernel`` falling back to ``check_updates`` and
  ``health_probe`` following ``health_probe_scope``.
* C14 the gate's reference 6c76890 (``RELEASE_REF``) and the groups' category files (tests/tools/diff_categories).

Every new scheduler hook is off by default, so the gate's models (which build their own Scheduler) see nothing.

Old tests changed by this step: tests/test_contracts_v014.py (``test_the_gate_compares_with_v0130`` and
``_v013_tree``), tests/test_downloader_v014.py (``_v013_tree``) and tests/test_v014_pins.py (``_old_tree``) took the
v0.13 tree from ``RELEASE_REF``; they take it from ``V013_REF`` (64574b0) now, so they keep comparing with v0.13.
tests/test_worker_watchdog.py: the sleep test runs on a fake monotonic clock (it failed on a machine up for less than
about 31 minutes).  The real Instagram account names in test data are fictional ones now (same shapes).
"""
from __future__ import annotations

import ast
import dataclasses
import importlib.util
import json
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

from cozone.core import bulk_queue as BQ
from cozone.core import models as M
from cozone.core import platforms as P
from cozone.core import probe_urls
from cozone.core import scheduler as S
from cozone.core import settings as SET
from cozone.core import task_display as TD
from cozone.core import task_state as TS
from cozone.core.errors import ErrorKind
from cozone.core.models import TaskSpec

ROOT = Path(__file__).resolve().parents[1]
V015_PLATFORMS = ["instagram", "x", "threads", "weibo", "bilibili", "douyin", "tiktok", "xiaohongshu", "youtube"]
V015_LABELS = ["Instagram", "X / Twitter", "Threads", "微博", "哔哩哔哩", "抖音", "TikTok", "小红书", "YouTube",
               "BT / 磁力", "未知"]  # v0.26.2: built-in BT retired, historical label


def spec(url: str = "https://x.com/someone/status/1", platform: str = "x", kind: str = "single") -> TaskSpec:
    return TaskSpec(url=url, platform=platform, kind=kind, out_dir=".")


@pytest.fixture
def sched(monkeypatch, fresh_appdata):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    changes: list = []
    s = S.Scheduler(lambda: (6, {"x": 1}), changes.append)
    s.changes = changes
    yield s
    s.shutdown()


# ====================================================================== C1 platform registry
def test_registry_order_labels_badges_and_kernels():
    # v0.17: the registry only gains its new platforms, after these 10 (tests/test_contracts_v017_platforms.py)
    from tests.test_contracts_v017_platforms import declared_append

    new = declared_append(V015_PLATFORMS + ["bt"], [p.key for p in P.REGISTRY])
    old = P.REGISTRY[:10]
    assert [p.order for p in P.REGISTRY] == list(range(10 + len(new)))
    assert [p.label for p in old] == V015_LABELS[:-1]
    assert [p.short for p in old] == ["IG", "X", "Th", "微", "B", "抖", "TT", "红", "YT", "BT"]
    assert {p.key: p.kernel for p in old} == {
        "instagram": "gallery-dl", "x": "gallery-dl", "tiktok": "gallery-dl", "bilibili": "yt-dlp", "youtube": "yt-dlp",
        "threads": "own", "weibo": "own", "douyin": "own", "xiaohongshu": "own", "bt": "own"}
    # (bt has no probe at all; neither has a platform added in v0.17)
    assert declared_append(["instagram", "bt"], [p.key for p in P.REGISTRY if not p.auto_probe]) == new
    assert [p.key for p in P.REGISTRY if p.anon_risky] == ["instagram"]
    with pytest.raises(dataclasses.FrozenInstanceError):
        P.REGISTRY[0].label = "x"


def test_the_old_lists_derive_from_the_registry_unchanged():
    # v0.17: the lists only gain the new platforms' keys after the old ones (the enum: before ``unknown``)
    from tests.test_contracts_v017_platforms import declared_append

    keys, labels = [p.value for p in M.PLATFORM_LABELS], list(M.PLATFORM_LABELS.values())
    new = declared_append(V015_PLATFORMS + ["bt"], keys[:-1])
    assert keys[-1] == "unknown" and labels[:10] + labels[-1:] == V015_LABELS and len(labels) == 11 + len(new)
    assert M.LONG_PLATFORMS == ("bt",) and isinstance(M.LONG_PLATFORMS, tuple)
    assert declared_append(V015_PLATFORMS, M.LIBRARY_PLATFORMS) == new and isinstance(M.LIBRARY_PLATFORMS, tuple)
    assert declared_append(V015_PLATFORMS, SET.PLATFORMS) == new and isinstance(SET.PLATFORMS, list)
    assert SET.LOGIN_PLATFORMS == V015_PLATFORMS[:-1] + [k for k in P.V048_KEYS if P.builtin(k)] \
        and isinstance(SET.LOGIN_PLATFORMS, list)  # v0.48 netdisk logins
    assert set(P.keys(probe=True)) == set(probe_urls.PLATFORMS) and probe_urls.PLATFORMS[0] == "bilibili"
    assert declared_append(("youtube",), P.keys(web=True, login=False)) == [k for k in new if k not in P.V048_KEYS] \
        and P.keys(long=True) == ("bt",)  # v0.48 netdisk carry a login
    assert P.keys(library=False) == ("bt",) and len(P.keys()) == 10 + len(new)


def test_registry_lookups_never_raise_except_info():
    assert P.label("x") == "X / Twitter" and P.label("unknown") == P.label("") == P.label(None) == "未知"
    assert P.label("mastodon") == "mastodon" and P.short("mastodon") == "?" and P.short(None) == "?"
    assert P.kernel_of("youtube") == "yt-dlp" and P.kernel_of("unknown") == P.kernel_of(3) == "own"
    assert P.info("bt").long and P.is_known("douyin") and not P.is_known("unknown") and not P.is_known(None)
    with pytest.raises(KeyError):
        P.info("unknown")
    assert P.ordered(["bt", "x", "junk", 3, "instagram", "x"]) == ("instagram", "x", "bt")


def test_the_registry_imports_nothing_of_omnigrab():
    tree = ast.parse((ROOT / "cozone" / "core" / "platforms.py").read_text("utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and not (node.module or "").startswith("cozone"), ast.dump(node)
        elif isinstance(node, ast.Import):
            assert not any(a.name.startswith("cozone") for a in node.names)


def test_used_platforms_from_tasks_subscriptions_library_and_login_files(og_tmp, monkeypatch):
    class Sub:
        platform = "youtube"

    st = TS.TaskState(spec("https://www.douyin.com/user/someone", "douyin", "profile"))
    tasks = [st, {"spec": {"platform": "weibo"}}, "bt", "unknown", {"platform": "junk"}]
    folder = og_tmp / "cookies"
    folder.mkdir()
    (folder / "instagram.txt").write_text("# Netscape HTTP Cookie File\n", "utf-8")
    (folder / "x.txt").write_bytes(b"")                          # empty: no login
    real_open = open

    def no_open(path, *a, **k):                                 # a login file is never opened
        assert "cookies" not in str(path), path
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", no_open)
    got = P.used_platforms(tasks=tasks, subscriptions=[Sub()], library_counts={"tiktok": 3, "threads": 0, "x": "j"},
                           login_files=folder)
    assert got == frozenset({"douyin", "weibo", "bt", "youtube", "tiktok", "instagram"})
    assert P.used_platforms(login_files={"xiaohongshu": folder / "instagram.txt", "junk": folder / "x.txt"}) == \
        frozenset({"xiaohongshu"})
    assert P.used_platforms() == frozenset()


def test_visible_platforms_for_auto_manual_and_always():
    used = {"youtube", "instagram", "douyin"}
    assert P.visible({"my_platforms": "auto"}, used) == ("instagram", "douyin", "youtube")
    s = SET.Settings()
    assert s.my_platforms == "auto" and P.visible(s, used, always={"bt"}) == ("instagram", "douyin", "youtube", "bt")
    s.my_platforms = ["x", "douyin", "nope"]
    assert P.visible(s, used) == ("x", "douyin")
    assert P.visible(s, used, always=["weibo"]) == ("x", "weibo", "douyin"), "always is never hidden"
    assert P.visible({"my_platforms": "auto"}, ()) == P.keys(), "nothing in use: every platform"
    assert P.visible({"my_platforms": []}, used) == P.keys()
    assert P.my_choice({"my_platforms": 5}) == "auto"


# ====================================================================== C6 display state
def _st(status=TS.RUNNING, url="https://www.instagram.com/someone/", platform="instagram", kind="profile", **kw):
    st = TS.TaskState(spec(url, platform, kind), status=status)
    for k, v in kw.items():
        setattr(st, k, v)
    return st


def test_display_statuses():
    assert TD.display_status(_st(TS.DONE)) == TD.DONE
    assert TD.display_status(_st(TS.DONE, incomplete=True)) == TD.INCOMPLETE == "incomplete"
    assert TD.display_status(_st(TS.DONE, ok=3, fail=1)) == TD.PARTIAL == "partial"
    assert TD.display_status(_st(TS.DONE, incomplete=True, error_kind="need_login")) == TD.NEED_LOGIN
    assert TD.display_status(_st(TS.DONE, fail=2, error_kind="need_verify")) == TD.NEED_VERIFY
    assert TD.display_status(_st(TS.RUNNING)) == TD.FETCHING == "fetching"
    assert TD.display_status(_st(TS.RUNNING, total=1)) == TD.RUNNING
    assert TD.display_status(_st(TS.RUNNING, url="magnet:?xt=urn:btih:" + "a" * 40, platform="bt",
                                 kind="single")) == TD.FETCHING
    for s in (TS.QUEUED, TS.FAILED, TS.CANCELED, TS.PAUSED, TS.NEED_LOGIN, TS.NEED_VERIFY):
        assert TD.display_status(_st(s)) == s
    assert [TD.LABELS[k] for k in (TD.INCOMPLETE, TD.PARTIAL, TD.FETCHING)] == ["不完整", "部分失败", "获取中"]
    assert TD.label(_st(TS.DONE, incomplete=True)) == "不完整"
    acts = [s for s in (TS.FAILED, TS.NEED_LOGIN, TS.NEED_VERIFY) if TD.needs_action(_st(s))]
    assert acts == [TS.FAILED, TS.NEED_LOGIN, TS.NEED_VERIFY]
    assert TD.needs_action(_st(TS.DONE, incomplete=True)) and TD.needs_action(_st(TS.DONE, fail=1))
    assert not TD.needs_action(_st(TS.DONE)) and not TD.needs_action(_st(TS.PAUSED))


def test_progress_modes_values_and_texts():
    q = _st(TS.QUEUED, total=10, ok=4)
    assert (TD.progress_mode(q), TD.progress_value(q), TD.progress_text(q)) == ("idle", 0.0, "")
    f = _st(TS.RUNNING)
    assert (TD.progress_mode(f), TD.progress_value(f), TD.progress_text(f)) == ("busy", None, "获取中…")
    c = _st(TS.RUNNING, total=1830, ok=1826, skip=2)
    assert (TD.progress_mode(c), TD.progress_value(c), TD.progress_text(c)) == \
        ("count", None, "1,830 个文件 · 列表读取中")
    c.listing_settled = True
    assert TD.progress_mode(c) == "ratio" and TD.progress_text(c) == "99%", "a running ratio stays below 100 %"
    one = _st(TS.RUNNING, url="https://www.instagram.com/p/AbC/", kind="single", total=8, ok=5)
    assert TD.progress_mode(one) == "ratio" and TD.progress_value(one) == pytest.approx(5 / 8)
    assert TD.progress_text(one) == "62%"
    short = _st(TS.RUNNING, url="https://v.douyin.com/abc/", platform="douyin", kind="short", total=3, ok=1)
    assert TD.progress_mode(short) == "ratio"
    short.resolved_kind = "profile"
    assert TD.progress_mode(short) == "count", "a short link counts as what it resolved to"
    bt = _st(TS.RUNNING, url="magnet:?xt=urn:btih:" + "b" * 40, platform="bt", kind="single", xfer_total=1000,
             xfer_done=630)
    assert TD.progress_mode(bt) == "ratio" and TD.progress_text(bt) == "63%"
    done = _st(TS.DONE, total=50, ok=50)
    assert (TD.progress_mode(done), TD.progress_value(done), TD.progress_text(done)) == ("final", 1.0, "100%")
    part = _st(TS.DONE, total=4, ok=3, fail=1)
    assert TD.progress_value(part) == pytest.approx(0.75) and TD.progress_text(part) == "75%"
    paused = _st(TS.PAUSED, total=1830, ok=1830)
    assert (TD.progress_mode(paused), TD.progress_value(paused), TD.progress_text(paused)) == \
        ("final", 0.0, "1,830 个文件"), "a listing that never settled shows no fake share"
    failed = _st(TS.FAILED, url="https://x.com/someone/status/1", platform="x", kind="single", total=4, ok=1)
    assert TD.progress_value(failed) == pytest.approx(0.25) and TD.progress_text(failed) == "25%"


def test_a_gallery_dl_shaped_stream_never_draws_a_share_before_it_ends():
    """gallery-dl adds 1 to the total for every file it finds and hands it to the downloads: the total is about
    done + downloading the whole run.  The bar is a slider (no value) every step, then 100 % once DONE."""
    st = _st(TS.RUNNING)
    seen = []
    for i in range(1, 201):
        st.total += 1                              # found one more
        if i > 3:
            st.ok += 1                             # an earlier one finished (3 in flight)
        seen.append((TD.progress_mode(st), TD.progress_value(st)))
        assert TD.progress_text(st).endswith("个文件 · 列表读取中")
    assert set(seen) == {("count", None)} and st.progress() > 0.98
    st.ok, st.status = st.total, TS.DONE
    assert (TD.progress_mode(st), TD.progress_value(st), TD.progress_text(st)) == ("final", 1.0, "100%")
    st.incomplete = True
    assert TD.display_status(st) == TD.INCOMPLETE and TD.progress_value(st) == 1.0


def test_every_listing_kind_counts_until_it_settles():
    """A profile and a collection (a playlist, favourites, highlights, an album) grow while they run; a single work,
    an unknown link and an unresolved short link draw their share."""
    assert {k.value for k in M.LinkKind} & TD.LISTING_KINDS == {"profile", "collection"}
    for kind in ("profile", "collection"):
        st = _st(TS.RUNNING, url="https://space.bilibili.com/2/favlist?fid=1", platform="bilibili", kind=kind,
                 total=40, ok=38)
        assert TD.is_listing(st) and TD.progress_mode(st) == "count" and TD.progress_value(st) is None, kind
        st.listing_settled = True
        assert TD.progress_mode(st) == "ratio" and TD.progress_value(st) == pytest.approx(0.95), kind
    for kind in ("single", "unknown", "short"):
        st = _st(TS.RUNNING, url="https://x.com/a/status/1", platform="x", kind=kind, total=4, ok=1)
        assert not TD.is_listing(st) and TD.progress_mode(st) == "ratio", kind


def test_display_functions_are_read_only():
    st = _st(TS.DONE, total=4, ok=3, fail=1, message="完成：新下载 3，已存在 0，失败 1")
    before = json.dumps(st.to_dict(), sort_keys=True)
    for fn in (TD.display_status, TD.needs_action, TD.progress_mode, TD.progress_value, TD.progress_text, TD.label):
        fn(st)
    TD.wait_text(st, "cooldown", time.time() + 60)
    assert json.dumps(st.to_dict(), sort_keys=True) == before


def test_wait_texts_name_clock_times():
    now = time.mktime(time.strptime("2026-11-11 12:00:00", "%Y-%m-%d %H:%M:%S"))
    q = _st(TS.QUEUED)
    at = now + 2 * 3600 + 32 * 60
    assert TD.wait_text(q, "full", None, now=now, limit=1) == "等待中：Instagram 同时只下 1 个"
    assert TD.wait_text(q, "full", None, now=now) == "等待中：Instagram 正在下载的任务已满"
    assert TD.wait_text(q, "cooldown", at, now=now) == "冷却至 14:32"
    assert TD.wait_text(q, "rest", at, now=now) == "休息至 14:32"
    assert TD.wait_text(q, "cooldown", now + 14 * 3600 + 10 * 60, now=now) == "冷却至 明天 02:10"
    assert TD.wait_text(q, "cooldown", now + 3 * 86400, now=now) == "冷却至 11-14 12:00"
    assert TD.wait_text(q, "cooldown", now - 5, now=now) == "冷却中"
    assert TD.wait_text(q, "paused", None, now=now) == "已暂停本平台"
    assert TD.wait_text(q, "window", None, now=now, window=("02:00", "07:00")) == "等待下载时段 02:00–07:00"
    assert "Instagram" in TD.wait_text(q, "held", None, now=now)
    assert TD.wait_text(q, "", None, now=now) == ""
    q.not_before = now + 60
    assert TD.wait_text(q, "", None, now=now) == "自动重试于 12:01"
    q.not_before = now - 5
    assert TD.wait_text(q, "", None, now=now) == "", "a retry time that has passed waits for nothing"
    assert TD.wait_text(_st(TS.RUNNING), "cooldown", at, now=now) == "", "only queued rows wait"


# ====================================================================== C8 priority tiers
def test_priority_tiers_and_queue_order(sched):
    assert (TS.PRIORITY_NORMAL, TS.PRIORITY_AUTO, TS.PRIORITY_BULK) == (0, 10, 20) == \
        (S.PRIORITY_NORMAL, S.PRIORITY_AUTO, S.PRIORITY_BULK)
    assert [TS.priority_tier(p) for p in (0, 5, 10, 19, 20, 99, None, "x", True, -3)] == \
        ["manual", "manual", "auto", "auto", "bulk", "bulk", "manual", "manual", "manual", "manual"]
    bulk = sched.add(spec("https://x.com/a/status/1"), priority=TS.PRIORITY_BULK)
    auto = sched.add(spec("https://x.com/a/status/2"), priority=TS.PRIORITY_AUTO)
    man = sched.add(spec("https://x.com/a/status/3"))
    assert [t.id for t in sched.queue_order()] == [man.id, auto.id, bulk.id]


# ====================================================================== C9 public methods and new fields
def test_task_snapshot_and_unfinished_url_keys(sched):
    st = sched.add(spec("https://www.instagram.com/SomeOne/", "instagram", "profile"))
    done = sched.add(spec("https://x.com/a/status/9"))
    done.status = TS.DONE
    status, snap, pausing = sched.task_snapshot(st.id)
    assert (status, pausing) == (TS.QUEUED, False) and snap == st.to_dict()
    assert sched.task_snapshot("missing") == ("", None, False)
    assert sched.unfinished_url_keys() == {TS._url_key("https://instagram.com/someone")}
    st.pausing = True
    assert sched.task_snapshot(st.id)[2] is True


def test_unload_queued_takes_only_quiet_queued_tasks(sched):
    a, b, c, d = (sched.add(spec(f"https://x.com/a/status/{n}")) for n in range(4))
    b.status = TS.RUNNING
    c.status = TS.PAUSED
    sched._refreshing[d.id] = 1
    sched.changes.clear()
    out = sched.unload_queued([a.id, b.id, c.id, d.id, "missing", a.id])
    assert [tid for tid, _ in out] == [a.id]
    tid, snap = out[0]
    assert snap["clean"] is True and snap["status"] == TS.QUEUED and snap["spec"]["id"] == a.id
    assert a.id not in sched.tasks and a.id not in sched.order and sched.find_active(a.spec.url) is None
    assert not sched.changes, "no on_change"
    assert [t for t in (b, c, d) if t.id in sched.tasks] == [b, c, d]
    sched._refreshing.pop(d.id)
    gate, release = threading.Event(), threading.Event()
    th = sched._start_task_thread((d.id,), lambda: (gate.set(), release.wait(3)))
    try:
        assert gate.wait(2) and sched.unload_queued([d.id]) == [], "a task thread still owns it"
    finally:
        release.set()
        th.join(3)
    assert [t for t, _ in sched.unload_queued([d.id])] == [d.id]


def test_unload_queued_leaves_tasks_that_are_on_the_move(sched):
    tasks = [sched.add(spec(f"https://x.com/b/status/{n}")) for n in range(5)]
    tasks[0].pausing = True
    tasks[1].stopping = "pause"
    tasks[2].canceled = True
    tasks[3].proc = object()
    tasks[4].ctl_proc = object()
    try:
        assert sched.unload_queued([t.id for t in tasks]) == []
        assert all(t.id in sched.tasks and t.id in sched.order for t in tasks)
    finally:
        for t in tasks:
            t.pausing, t.stopping, t.canceled, t.proc, t.ctl_proc = False, "", False, None, None


def test_error_reason_is_saved_while_set_and_listing_settled_never(sched):
    st = TS.TaskState(spec())
    assert "error_reason" not in st.to_dict() and "listing_settled" not in st.to_dict()
    st.error_reason, st.listing_settled = "challenge", True
    d = st.to_dict()
    assert d["error_reason"] == "challenge" and "listing_settled" not in d
    back = TS.TaskState.from_dict(d)
    assert back.error_reason == "challenge" and back.listing_settled is False
    assert TS.TaskState.from_dict(dict(d, error_reason="from-the-future")).error_reason == ""
    assert TS.TaskState.from_dict(dict(d, error_reason=5)).error_reason == ""
    assert set(TS.REASON_LABELS) == set(TS.REASONS) and TS.reason_label("anon_refused") == "匿名访问受限"
    assert TS.reason_label("junk") == "" and TS.reason_label(None) == ""
    st.error_reason = "junk"
    assert "error_reason" not in st.to_dict()
    run = sched.add(spec("https://x.com/a/status/77"))
    run.status, run.error_reason, run.listing_settled = TS.FAILED, "process_lost", True
    sched.retry(run.id)
    assert (run.status, run.error_reason, run.listing_settled) == (TS.QUEUED, "", False), "a new attempt clears them"


def test_a_settled_event_sets_listing_settled(monkeypatch, fresh_appdata):
    from tests.test_scheduler_reliability import FakeProc, ev

    made: list = []
    lines = [ev(t="total", n=2), ev(t="file", status="ok", path="C:\\dl\\x\\someone\\a.jpg"),
             ev(t="settled", folder="C:\\dl\\x\\someone", n=1)]
    monkeypatch.setattr(S.subprocess, "Popen", lambda cmd, **kw: made.append(FakeProc(lines)) or made[-1])
    monkeypatch.setattr(S, "_kill_tree", lambda p: p.kill())
    s = S.Scheduler(lambda: (2, {}), lambda st: None)
    try:
        st = s.add(spec("https://x.com/someone", "x", "profile"))
        t0 = time.monotonic()
        while not st.listing_settled and time.monotonic() - t0 < 10:
            time.sleep(0.02)
        assert st.listing_settled and st.status == TS.RUNNING and TD.progress_mode(st) == "ratio"
    finally:
        s.shutdown()


def test_a_run_starts_with_an_unsettled_listing(monkeypatch, fresh_appdata):
    from tests.test_scheduler_reliability import FakeProc, ev

    made: list = []
    lines = [ev(t="total", n=2)]
    monkeypatch.setattr(S.subprocess, "Popen", lambda cmd, **kw: made.append(FakeProc(lines)) or made[-1])
    monkeypatch.setattr(S, "_kill_tree", lambda p: p.kill())
    s = S.Scheduler(lambda: (2, {}), lambda st: None)
    try:
        s.set_paused(True)
        st = s.add(spec("https://x.com/someone", "x", "profile"))
        st.listing_settled = True                      # (no attempt of this run has settled anything)
        s.set_paused(False)
        t0 = time.monotonic()
        while st.total < 2 and time.monotonic() - t0 < 10:
            time.sleep(0.02)
        assert st.total == 2 and st.listing_settled is False and TD.progress_mode(st) == "count"
    finally:
        s.shutdown()


def test_pacing_hook_is_off_by_default_and_never_raises(sched, monkeypatch):
    assert sched.pacing_for("instagram") is None
    sched.get_pacing = lambda p: {"rest_s": [30, 90]} if p == "instagram" else "junk"
    assert sched.pacing_for("instagram") == {"rest_s": [30, 90]} and sched.pacing_for("x") is None
    monkeypatch.setattr(S, "_scheduler_log", lambda *a: None)
    sched.get_pacing = lambda p: 1 / 0
    assert sched.pacing_for("instagram") is None


def test_a_link_the_router_cannot_parse_never_breaks_the_task_index(sched):
    bad = "http://[broken"
    with pytest.raises(ValueError):
        TS._url_key(bad)
    st = sched.add(TaskSpec(url=bad, platform="x", kind="single", out_dir="."))
    assert sched.find_active(bad) is st and st.id in sched.order
    assert sched.try_add(TaskSpec(url=bad + "/", platform="x", kind="single", out_dir=".")) is None
    assert bad.lower() in sched.unfinished_url_keys()


# ====================================================================== C7 platform state
def test_new_hooks_are_off_by_default(sched):
    assert sched.on_platform_state("x") is None and sched.get_pacing("x") is None
    assert sched.rest_until == {} and sched.paused_platforms() == {}
    assert S.PLATFORM_PAUSE_REASONS == ("user", "soft_block") == SET.PAUSE_REASONS
    assert S.PLATFORM_BLOCKS == ("paused", "held", "cooldown", "rest", "window", "full")


def test_platform_pause_holds_back_tasks_added_later(sched, monkeypatch):
    started: list = []
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: started.append(st.id))
    monkeypatch.setattr(sched, "_local_gates", lambda now: (set(), [], []))
    monkeypatch.setattr(sched, "held_platforms", lambda: {})
    sched.get_limits = lambda: (6, {"x": 2})
    told: list = []
    sched.on_platform_state = told.append
    first = sched.add(spec("https://x.com/a/status/1"))
    assert sched.pause_platform("x") == 1 and first.status == TS.PAUSED and told == ["x"]
    later = sched.add(spec("https://x.com/a/status/2"))
    sched.cooldown_until["x"] = sched.clock() + 300           # would write 「平台限流…」 every second
    for _ in range(3):
        sched._tick()
    assert later.status == TS.QUEUED and later.message == "" and started == []
    assert sched.paused_platforms()["x"]["reason"] == "user"
    since = sched.paused_platforms()["x"]["since"]
    assert sched.pause_platform("x", reason="soft_block") == 1 and later.status == TS.PAUSED
    assert sched.paused_platforms()["x"] == {"reason": "soft_block", "since": since}
    sched.cooldown_until.clear()
    assert sched.resume_platform("x") == 2 and first.status == later.status == TS.QUEUED
    assert told == ["x", "x", "x"]
    sched._tick()
    t0 = time.monotonic()
    while len(started) < 2 and time.monotonic() - t0 < 5:
        time.sleep(0.02)
    assert set(started) == {first.id, later.id}
    assert sched.resume_platform("x") == 0 and told == ["x", "x", "x"], "not paused: no hook"
    assert sched.pause_platform("x", reason="junk") == 2, "the two running tasks"
    assert sched.paused_platforms()["x"]["reason"] == "user"


def test_a_rest_and_a_pause_during_the_refresh_hold_tasks_back(sched, monkeypatch):
    started: list = []
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: started.append(st.id))
    monkeypatch.setattr(sched, "_local_gates", lambda now: (set(), [], []))
    monkeypatch.setattr(sched, "held_platforms", lambda: {})
    sched.get_limits = lambda: (6, {"x": 2})
    st = sched.add(spec("https://x.com/someone", "x", "profile"))
    assert sched.rest("x", 60)
    sched.cooldown_until["x"] = sched.clock() + 300           # would write 「平台限流…」 every second
    refreshed: list = []
    sched.refresh_spec = refreshed.append
    sched._tick()
    assert st.status == TS.QUEUED and st.message == "" and started == [], "a resting platform starts nothing"
    assert refreshed == [], "nor refreshes its tasks"
    sched.rest_until.clear()
    sched.cooldown_until.clear()
    # the platform starts resting / is paused while the task's spec is refreshed (between the two locked steps)
    for begin in (lambda: sched.rest("x", 60), lambda: sched.restore_platform_pauses({"x": {"reason": "user"}})):
        sched.refresh_spec = lambda _spec, begin=begin: begin()
        sched._tick()
        assert st.status == TS.QUEUED and started == []
        sched.rest_until.clear()
        sched.resume_platform("x")
    sched.refresh_spec = None
    sched._tick()
    t0 = time.monotonic()
    while not started and time.monotonic() - t0 < 5:
        time.sleep(0.02)
    assert started == [st.id] and st.status == TS.RUNNING


def test_a_rest_holds_back_listings_but_not_a_single_work(sched, monkeypatch):
    """The pacing rests between profiles; a pasted single post is not paced (the plan: 手动贴的单条链接不受影响)."""
    started: list = []
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: started.append(st.id))
    monkeypatch.setattr(sched, "_local_gates", lambda now: (set(), [], []))
    monkeypatch.setattr(sched, "held_platforms", lambda: {})
    sched.get_limits = lambda: (6, {"instagram": 4})
    prof = sched.add(spec("https://www.instagram.com/someone/", "instagram", "profile"))
    coll = sched.add(spec("https://www.instagram.com/stories/highlights/1/", "instagram", "collection"))
    post = sched.add(spec("https://www.instagram.com/p/AbC/", "instagram", "single"))
    short = sched.add(spec("https://www.instagram.com/share/AbCd/", "instagram", "short"))
    short.resolved_kind = "profile"
    assert sched.rest("instagram", 60) and sched.platform_block("instagram") == "rest"
    sched._tick()
    t0 = time.monotonic()
    while not started and time.monotonic() - t0 < 5:
        time.sleep(0.02)
    assert started == [post.id] and post.status == TS.RUNNING, "a single work is not paced"
    assert all(t.status == TS.QUEUED and t.message == "" for t in (prof, coll, short))


def test_restore_platform_pauses(sched):
    got = sched.restore_platform_pauses({"instagram": {"reason": "soft_block", "since": 1700000000.5},
                                         "weibo": "junk", "nope": {}, "x": {"reason": "?", "since": float("nan")}})
    assert got == ["instagram", "weibo", "x"]
    p = sched.paused_platforms()
    assert p["instagram"] == {"reason": "soft_block", "since": 1700000000.5}
    assert p["weibo"]["reason"] == p["x"]["reason"] == "user" and p["x"]["since"] > 1.7e9
    assert sched.restore_platform_pauses({"instagram": {"reason": "user"}}) == [], "a pause on now stays"
    assert sched.restore_platform_pauses(None) == [] and sched.platform_block("instagram") == "paused"


def test_platform_block_order_and_until(sched, monkeypatch):
    noon = time.mktime(time.strptime("2026-11-11 12:00:00", "%Y-%m-%d %H:%M:%S"))
    sched.clock = lambda: noon
    monkeypatch.setattr(sched, "held_platforms", lambda: {"instagram": {}})
    sched.get_limits = lambda: (6, {"x": 1, "weibo": 3})
    running = sched.add(spec("https://x.com/a/status/1"))
    running.status = TS.RUNNING
    assert sched.platform_block("x") == "full" and sched.platform_until("x") is None
    assert sched.platform_block("weibo") == "" and sched.platform_until("weibo") is None
    sched.get_window = lambda: ("02:00", "07:00")
    opens = time.mktime(time.strptime("2026-11-12 02:00:00", "%Y-%m-%d %H:%M:%S"))
    assert sched.platform_block("weibo") == "window" and sched.platform_until("weibo") == opens
    assert sched.rest("weibo", 60)
    assert sched.platform_block("weibo") == "rest" and sched.platform_until("weibo") == noon + 60
    assert not sched.rest("weibo", 30), "a rest never shortens"
    sched.cooldown_until["weibo"] = noon + 600
    assert sched.platform_block("weibo") == "cooldown" and sched.platform_until("weibo") == noon + 600
    sched.cooldown_until["instagram"] = noon + 600
    assert sched.platform_block("instagram") == "held"
    sched.pause_platform("instagram")
    assert sched.platform_block("instagram") == "paused" and sched.platform_until("instagram") is None
    states = sched.platform_states()
    assert states["instagram"] == ("paused", None) and states["weibo"] == ("cooldown", noon + 600)
    assert states["x"] == ("window", opens) and states["douyin"] == ("window", opens)
    assert list(states) == list(P.keys()) and list(states)[:10] == V015_PLATFORMS + ["bt"]     # (v0.17: the registry's)
    sched.get_window = lambda: None
    assert set(sched.platform_states()) == {"instagram", "weibo", "x"}


def test_the_hook_is_told_outside_the_lock_at_every_cooldown_place(sched, monkeypatch):
    seen: list = []

    def told(p):
        free = threading.Event()

        def probe():
            with sched._lock:
                free.set()

        t = threading.Thread(target=probe)
        t.start()
        seen.append((p, free.wait(2)))
        t.join(2)

    sched.on_platform_state = told
    now = sched.clock()
    sched.import_waits({"saved": now, "cooldown_until": {"weibo": now + 100, "x": now - 5}})
    restored = TS.TaskState(spec("https://www.tiktok.com/@someone", "tiktok", "profile"))
    restored.error_kind = ErrorKind.RATE_LIMITED.value
    assert sched.cool_restored([restored]) == ["tiktok"]
    assert sched.cool_down("douyin", 120, "探测")
    run = sched.add(spec("https://www.bilibili.com/video/BV1xx411c7mD", "bilibili"))
    run.status = TS.RUNNING
    sched._rate_limit_wait(run, 60)
    fin = sched.add(spec("https://www.threads.com/@someone", "threads", "profile"))
    fin.status = TS.RUNNING
    sched.auto_retry = lambda: 0
    sched._finish(fin, ["HTTP Error 429: Too Many Requests"], False, kind=ErrorKind.RATE_LIMITED)
    assert seen == [("weibo", True), ("tiktok", True), ("douyin", True), ("bilibili", True), ("threads", True)]
    sched.cool_down("douyin", 10)                              # shorter than the cooldown on now: not told
    sched.import_waits({"saved": now, "cooldown_until": {"weibo": now + 50}})
    assert len(seen) == 5


def test_a_hook_that_raises_never_breaks_the_caller(sched, monkeypatch):
    monkeypatch.setattr(S, "_scheduler_log", lambda *a: None)
    sched.on_platform_state = lambda p: 1 / 0
    sched.add(spec())
    assert sched.pause_platform("x") == 1 and sched.cool_down("x", 60) and sched.resume_platform("x") == 1


# ====================================================================== C12 settings keys
def _write(app: Path, data: dict) -> None:
    (app / "settings.json").write_text(json.dumps(data, ensure_ascii=False), "utf-8")


def test_new_keys_defaults():
    s = SET.Settings()
    assert (s.my_platforms, s.health_probe_scope, s.paused_platforms, s.bulk_breaker, s.bulk_resume_on_start,
            s.auto_update_kernel, s.last_seen_version) == ("auto", "mine", {}, 5, False, True, "")
    assert s.ig_pacing == {"mode": "on", "rest_s": [30, 90], "session_h": 3, "session_rest_min": 20,
                           "after_block_h": 24}
    import tests.test_contracts_v017_platforms as v017      # (v0.17: only the new platforms' entries may follow)

    v017.declared_append({"instagram": {"gap_s": [20, 40], "daily_cap": 300},
                          "youtube": {"gap_s": [10, 20], "daily_cap": 0}, "*": {"gap_s": [0, 2], "daily_cap": 0}},
                         s.bulk_pacing)
    assert tuple(s.bulk_pacing["youtube"]["gap_s"]) == SET.YT_PACE_WAIT["safe"]
    assert s.ig_pacing is not SET.Settings().ig_pacing and s.bulk_pacing["*"] is not SET.DEFAULT_BULK_PACING["*"]
    assert s.bulk_pacing_for("douyin") == {"gap_s": (0, 2), "daily_cap": 0}
    assert s.bulk_pacing_for("instagram") == {"gap_s": (20, 40), "daily_cap": 300}
    assert s.probe_scope() == "mine" and s.ig_pacing_config() == s.ig_pacing


@pytest.mark.parametrize("check", [True, False])
@pytest.mark.parametrize("probe", [True, False])
def test_a_v015_file_keeps_its_old_values(fresh_appdata, check, probe):
    _write(fresh_appdata, {"check_updates": check, "health_probe": probe, "max_tasks": 3})
    s = SET.Settings.load()
    assert s.auto_update_kernel is check and s.health_probe is probe
    assert s.health_probe_scope == ("mine" if probe else "off") and s.load_errors == []
    s.save()
    d = json.loads((fresh_appdata / "settings.json").read_text("utf-8"))
    assert (d["check_updates"], d["health_probe"], d["max_tasks"]) == (check, probe, 3)
    assert d["auto_update_kernel"] is check and d["health_probe_scope"] == ("mine" if probe else "off")
    s.check_updates = not check                               # split from now on: the key is in the file
    s.save()
    assert SET.Settings.load().auto_update_kernel is check


def test_health_probe_follows_the_scope_and_the_other_way_round(fresh_appdata):
    s = SET.Settings.load()
    s.health_probe_scope = "off"
    s.save()
    assert json.loads((fresh_appdata / "settings.json").read_text("utf-8"))["health_probe"] is False
    s.health_probe = True                                      # a dialog that knows only the old key
    s.save()
    assert (s.health_probe, s.health_probe_scope) == (True, "mine")
    s.health_probe_scope = "all"
    s.save()
    s.health_probe = False
    s.save()
    assert (s.health_probe, s.health_probe_scope) == (False, "off")
    s.health_probe = True
    s.save()
    assert s.health_probe_scope == "mine" and s.probe_scope() == "mine"
    s.health_probe_scope = "all"
    s.save()
    back = SET.Settings.load()
    assert (back.health_probe, back.health_probe_scope) == (True, "all")
    _write(fresh_appdata, {"health_probe": False, "health_probe_scope": "all"})
    assert (SET.Settings.load().health_probe, SET.Settings.load().health_probe_scope) == (True, "all"), \
        "both in the file: the scope decides"


def test_bad_values_fall_back_with_a_note(fresh_appdata):
    _write(fresh_appdata, {
        "my_platforms": ["douyin", "nope", 3, "instagram"], "health_probe_scope": "sometimes",
        "paused_platforms": {"instagram": {"reason": "soft_block", "since": 1.7e9}, "zz": {}, "x": [1]},
        "ig_pacing": {"mode": "always", "rest_s": [90, 30], "session_h": 2, "session_rest_min": -1, "extra": 1},
        "bulk_pacing": {"instagram": {"gap_s": [5, 9], "daily_cap": -2}, "douyin": {"daily_cap": 50}, "zz": {},
                        "x": "fast"},
        "bulk_breaker": 5000, "bulk_resume_on_start": "yes", "last_seen_version": "  0.15.0  ",
        "auto_update_kernel": "no"})
    s = SET.Settings.load()
    assert s.my_platforms == ["instagram", "douyin"]
    assert s.health_probe_scope == "mine" and s.health_probe is True
    assert s.paused_platforms == {"instagram": {"reason": "soft_block", "since": 1.7e9},
                                  "x": {"reason": "user", "since": 0.0}}
    assert s.ig_pacing == {"mode": "on", "rest_s": [30, 90], "session_h": 2, "session_rest_min": 20,
                           "after_block_h": 24}
    assert s.bulk_pacing["instagram"] == {"gap_s": [5, 9], "daily_cap": 300}
    assert s.bulk_pacing["douyin"] == {"gap_s": [0, 2], "daily_cap": 50} and "zz" not in s.bulk_pacing
    assert s.bulk_breaker == 5 and s.bulk_resume_on_start is True and s.last_seen_version == "0.15.0"
    assert s.auto_update_kernel is False
    text = " ".join(s.load_errors)
    for k in ("my_platforms", "health_probe_scope", "paused_platforms.zz", "ig_pacing.mode", "ig_pacing.rest_s",
              "ig_pacing.session_rest_min", "bulk_pacing.instagram.daily_cap", "bulk_pacing.zz", "bulk_pacing.x",
              "bulk_breaker"):
        assert k in text, (k, s.load_errors)
    _write(fresh_appdata, {"my_platforms": {"a": 1}})
    s = SET.Settings.load()
    assert s.my_platforms == "auto" and "my_platforms" in " ".join(s.load_errors)
    _write(fresh_appdata, {"my_platforms": "AUTO"})
    assert SET.Settings.load().my_platforms == "auto"


def test_accessors_survive_junk_set_in_code():
    s = SET.Settings()
    s.bulk_pacing, s.ig_pacing = "junk", {"mode": "off", "rest_s": "x"}
    assert s.bulk_pacing_for("instagram") == {"gap_s": (20, 40), "daily_cap": 300}
    assert s.ig_pacing_config()["mode"] == "off" and s.ig_pacing_config()["rest_s"] == [30, 90]
    s.health_probe = False
    assert s.probe_scope() == "off"


# ====================================================================== C10 bulk queue schema and stubs
def test_ensure_v016_schema_on_a_v015_database(og_tmp):
    q = BQ.BulkQueue(og_tmp / "q.sqlite3")
    result = q.import_text("https://x.com/a/status/1\nhttps://www.douyin.com/video/7082989087535172896\n",
                           {"platforms": {}})
    assert result["status"] == "ready"
    assert q.schema_v016() == dict.fromkeys(("items_hold", "batches_hold", "platform_holds", "daily",
                                             "platform_index"), False)
    assert q.ensure_v016_schema() == ("bulk_items.hold", "bulk_batches.hold", "bulk_platform_holds", "bulk_daily",
                                      BQ.V016_INDEX)
    assert q.ensure_v016_schema() == () and all(q.schema_v016().values())
    conn = sqlite3.connect(str(q.path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM bulk_items WHERE hold=''").fetchone()[0] == 2
        assert conn.execute("SELECT hold FROM bulk_batches").fetchone()[0] == ""
        cols = [r[2] for r in conn.execute("PRAGMA index_info(bulk_batch_platform)")]
        assert cols == ["batch_id", "platform", "status", "id"]
    finally:
        conn.close()
    items = q.claim(10)                                         # the v0.15 operations go on as before
    assert len(items) == 2 and q.settle(items[0].id, "done") and q.release(items[1].id)
    assert q.counts()["done"] == 1 and q.counts()["pending"] == 1
    assert q.delete_batch(result["id"]) is False                # (a ready batch is never deleted)


def test_the_g3_queue_methods_are_implemented(og_tmp):
    """G3 filled in the C10 stubs (tests/test_v016_g3_queue.py tests what they do)."""
    q = BQ.BulkQueue(og_tmp / "q.sqlite3")
    q.ensure_v016_schema()
    assert q.claim(5, quotas={"x": 1}) == [] and q.claim(5, blocked={"x"}) == [] and q.claim(5, resident={"x": 1}) == []
    assert q.platform_counts("b") == {} and q.page_items("b", platform="x") == []
    assert q.retry_failed("b", platform="x") == 0 and q.hold_platform("b", "x", "need_login") == 0
    assert q.release_platform("b", "x") == 0 and q.hold_items([1], "user_removed") == 0
    assert q.release_item_holds("b") == 0
    assert q.claim(5, exclude_keys=(), blocked=()) == [] and q.page_items("b") == [] and q.retry_failed("b") == 0
    assert BQ.BATCH_HOLDS == ("", "startup") and BQ.ITEM_HOLDS == ("", "user_removed")


# ====================================================================== C14 the gate
def _gate_module(name: str):
    spec_ = importlib.util.spec_from_file_location(name, ROOT / "tests" / "tools" / "behaviour_diff.py")
    bd = importlib.util.module_from_spec(spec_)
    sys.modules[spec_.name] = bd
    spec_.loader.exec_module(bd)
    return bd


def test_the_gate_compares_with_v0150_and_loads_the_group_files():
    bd = _gate_module("behaviour_diff_c016")
    assert bd.RELEASE_REF == "a1f8978" and bd.V015_REF == "6c76890" and bd.V013_REF == "64574b0"
    assert "--ref 6c76890" in bd.__doc__ and "--ref 64574b0" not in bd.__doc__
    assert bd.GROUP_CATEGORY_FILES == ["g1.py", "g2.py", "g3.py", "g4.py",
                                        "v018_g1.py", "v018_g2.py", "v018_g3.py", "v018_g4.py"]
    assert {"example-log-wording", "conn-not-platform", "rate-cut-wording", "g2-ig-wall"} <= set(bd.CATEGORIES)


def test_a_group_file_declares_categories_and_a_clash_is_refused(og_tmp):
    bd = _gate_module("behaviour_diff_c016_load")
    folder = og_tmp / "cats"
    folder.mkdir()
    (folder / "_skipped.py").write_text("raise SystemExit('never loaded')\n", "utf-8")
    (folder / "gx.py").write_text(
        "def register(bd):\n"
        "    @bd.category('vx-test', 'finish', 'only the logs')\n"
        "    def _t(old, new):\n"
        "        return bd.changed_fields(old['rec'], new['rec']) == ['logs']\n", "utf-8")
    assert bd.load_group_categories(folder) == ["gx.py"]
    cat = bd.CATEGORIES["vx-test"]
    assert cat.driver == "finish" and cat.test({"rec": {"logs": 1}}, {"rec": {"logs": 2}})
    assert bd.parse_allow("vx-test") == ("vx-test",)
    clash = og_tmp / "clash"
    clash.mkdir()
    (clash / "ga.py").write_text((folder / "gx.py").read_text("utf-8"), "utf-8")
    (clash / "gb.py").write_text(
        "def register(bd):\n    bd.category('vx-test', 'finish', 'again')(lambda old, new: True)\n", "utf-8")
    bd2 = _gate_module("behaviour_diff_c016_clash")
    with pytest.raises(bd2.GateError, match=r"gb\.py declares \['vx-test'\]"):
        bd2.load_group_categories(clash)
    bare = og_tmp / "bare"
    bare.mkdir()
    (bare / "gz.py").write_text("x = 1\n", "utf-8")
    with pytest.raises(bd2.GateError, match="register"):
        bd2.load_group_categories(bare)
