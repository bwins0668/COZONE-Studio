"""v0.16 G3: the bulk dispatcher on a real Scheduler (paused: no worker starts) - fair per-platform claims, blocked
platforms, clean unloads, the C10 release, priority, pacing, the breaker, start-up holds and the exit."""
from __future__ import annotations

import random
import time
from types import SimpleNamespace

import pytest

from cozone.core import bulk_dispatch as BD
from cozone.core.bulk_queue import BulkQueue
from cozone.core.models import TaskSpec
from cozone.core.scheduler import Scheduler
from cozone.core.task_state import (DONE, NEED_LOGIN, NEED_VERIFY, PAUSED, PRIORITY_AUTO, PRIORITY_BULK, QUEUED,
                                      RUNNING)

LINKS = {
    "instagram": "https://www.instagram.com/p/G3d{i:05d}/",
    "x": "https://x.com/someone/status/2{i:018d}",
    "douyin": "https://www.douyin.com/video/7{i:018d}",
    "youtube": "https://www.youtube.com/watch?v=G3d{i:08d}",
}


def links(platform, n, start=0):
    return [LINKS[platform].format(i=i) for i in range(start, start + n)]


@pytest.fixture
def make(og_tmp, fresh_appdata):
    made = []

    def build(*, limits=None, pacing=None, breaker=5, window=200, chunk=25, clock=None, startup_held=()):
        store = BulkQueue(og_tmp / f"q{len(made)}.sqlite3")
        sched = Scheduler(lambda: (6, dict(limits or {})), lambda st: None)
        sched.paused = True                       # (no worker ever starts in these tests)
        if clock is not None:
            sched.clock = clock
        box = SimpleNamespace(store=store, sched=sched, updates=[], summaries=[], unloaded=[])
        box.d = BD.BulkDispatcher(store, sched, window=window, chunk=chunk, on_unloaded=box.unloaded.extend,
                                  on_update=box.updates.append, on_summary=box.summaries.append, pacing=pacing,
                                  breaker=breaker, startup_held=startup_held, rng=random.Random(7))
        made.append(box)
        return box

    yield build
    for box in made:
        box.d.stop()
        box.sched.shutdown()


def resident(box, platform=None):
    return [box.sched.tasks[t] for t in box.d.task_ids
            if t in box.sched.tasks and (platform is None or box.sched.tasks[t].spec.platform == platform)]


def per_platform(box):
    out = {}
    for st in resident(box):
        out[st.spec.platform] = out.get(st.spec.platform, 0) + 1
    return out


def item(box, st):
    return box.store.get_item_by_task_id(st.id)


def test_each_platform_stays_within_its_resident_cap_and_rows_come_as_bulk_priority(make):
    box = make(limits={"instagram": 1, "x": 3, "douyin": 2})
    box.store.import_text("\n".join(links("instagram", 30) + links("x", 30) + links("douyin", 30)))
    for _ in range(4):
        box.d.tick()
    assert per_platform(box) == {"instagram": 4, "x": 6, "douyin": 4}
    assert all(st.priority == PRIORITY_BULK and st.status == QUEUED for st in resident(box))
    assert BD.resident_cap(1) == 4 and BD.resident_cap(3) == 6 and BD.resident_cap("junk") == 4


def test_manual_and_subscription_tasks_start_before_bulk_rows(make):
    box = make(limits={"x": 3})
    box.store.import_text("\n".join(links("x", 5)))
    box.d.tick()
    manual = box.sched.add(TaskSpec(url="https://x.com/u/status/9001", platform="x", kind="single", out_dir="."))
    auto = box.sched.add(TaskSpec(url="https://x.com/u/status/9002", platform="x", kind="single", out_dir="."),
                         priority=PRIORITY_AUTO)
    order = box.sched.queue_order()
    assert order[0] is manual and order[1] is auto and all(st.priority == PRIORITY_BULK for st in order[2:])


def test_a_blocked_platform_is_not_claimed_and_its_waiting_rows_go_back_clean(make):
    box = make(limits={"instagram": 1, "x": 2})
    b = box.store.import_text("\n".join(links("instagram", 10) + links("x", 10)))["id"]
    box.d.tick()
    ig = resident(box, "instagram")
    assert len(ig) == 4
    box.sched.cool_down("instagram", 600, "测试")
    box.d.tick()
    assert per_platform(box) == {"x": 4}
    back = item(box, ig[0])
    assert back.status == "pending" and back.snapshot.get("clean") is True and back.snapshot["status"] == QUEUED
    box.d.tick()
    assert not resident(box, "instagram")                       # (still cooling: never claimed meanwhile)
    box.sched.cooldown_until.clear()
    box.d.tick()
    again = resident(box, "instagram")
    assert len(again) == 4 and not any(st.interrupted for st in again)
    assert box.store.counts(b)["claimed"] == 8


def test_pausing_a_batch_sends_never_started_rows_back_clean_and_pauses_the_running_one(make):
    box = make(limits={"x": 3})
    b = box.store.import_text("\n".join(links("x", 6)))["id"]
    box.d.tick()
    rows = resident(box)
    running = rows[0]
    running.status = RUNNING
    box.d.tick()
    box.d.action(b, "pause")
    box.d.tick()
    assert resident(box) == [running] and running.pausing
    running.status, running.pausing = PAUSED, False             # (its worker saved the resume point and left)
    box.d.tick()
    assert not resident(box) and box.store.counts(b)["pending"] == 6
    assert item(box, running).snapshot["bulk_user_paused"] is False
    box.d.action(b, "resume")
    box.d.tick()
    back = {st.id: st for st in resident(box)}
    assert set(back) == {st.id for st in rows}
    assert back[running.id].interrupted and back[running.id].message == "批量任务已重新排队"
    assert not any(back[st.id].interrupted for st in rows[1:])  # 0 rows marked 「上次中断」


def test_released_rows_follow_contract_c10(make):
    box = make(limits={"x": 4})
    b = box.store.import_text("\n".join(links("x", 6)))["id"]
    box.d.tick()
    queued, running, paused, done = resident(box)[:4]
    running.status = RUNNING
    box.sched.pause(paused.id)
    box.d.tick()
    done.status, done.ok = DONE, 3
    assert box.d.release_rows({queued.id, running.id, paused.id, done.id, "not-ours"}) == 4
    box.d.tick()
    assert item(box, done).status == "done"                      # a finished row keeps its real outcome
    assert item(box, queued).status == "pending" and item(box, queued).snapshot.get("clean")
    assert item(box, paused).status == "pending"
    assert running.id in box.d.task_ids and running.pausing     # (paused first: its resume point stays)
    running.status, running.pausing = PAUSED, False
    box.d.tick()
    held = {r["task_id"] for r in box.store.page_items(b, status="held")}
    assert held == {queued.id, running.id, paused.id}
    for _ in range(3):
        box.d.tick()
    assert not held & box.d.task_ids                              # never claimed while held
    box.d.action(b, "release")                                   # 「继续这些」
    box.d.tick()
    assert held <= box.d.task_ids


def test_instagram_pacing_spaces_bulk_starts_and_stops_at_the_daily_cap(make):
    now = [time.mktime((2026, 11, 12, 23, 50, 0, 0, 0, -1))]
    pace = {"instagram": {"gap_s": (20, 40), "daily_cap": 3}, "youtube": {"gap_s": (10, 20), "daily_cap": 0}}
    box = make(limits={"instagram": 1, "youtube": 1}, pacing=pace.get, clock=lambda: now[0])
    box.store.import_text("\n".join(links("instagram", 10) + links("youtube", 10)))
    starts = {"instagram": [], "youtube": []}
    for _step in range(4000):                                   # 4000 x 2 s: past midnight
        box.d.tick()
        for st in resident(box):
            if st.status == QUEUED:
                st.status = RUNNING
                starts[st.spec.platform].append(now[0])
            elif st.status == RUNNING:
                st.status = DONE
        now[0] += 2.0
    ig, yt = starts["instagram"], starts["youtube"]
    gaps = [b - a for a, b in zip(ig, ig[1:], strict=False)]
    day1 = [t for t in ig if time.localtime(t).tm_mday == 12]
    assert len(day1) == 3 and len(ig) > 3, ig                   # the 4th waited for the next day
    assert time.localtime(ig[3]).tm_mday == 13
    assert all(20 <= g for g in gaps[:2]) and all(g <= 44 for g in gaps[:2]), gaps
    ygaps = [b - a for a, b in zip(yt, yt[1:], strict=False)]
    assert len(yt) == 10 and all(10 <= g <= 24 for g in ygaps), ygaps
    assert box.store.daily_count("instagram", "2026-11-12") == 3


def refuse(box, n, platform="instagram", status=NEED_LOGIN):
    """Let the next ``n`` resident rows of ``platform`` end with ``status`` (a final refusal), one pass each."""
    done = 0
    while done < n:
        rows = [st for st in resident(box, platform) if st.status == QUEUED]
        assert rows, f"only {done} of {n} refused"
        rows[0].status, rows[0].message = status, "需要登录"
        box.d.tick()
        done += 1


def test_the_breaker_holds_one_platform_of_one_batch_after_five_equal_refusals(make):
    box = make(limits={"instagram": 1, "x": 3})
    b = box.store.import_text("\n".join(links("instagram", 600) + links("x", 5)))["id"]
    box.d.tick()
    refuse(box, 5)
    breakers = [u["breaker"] for u in box.updates if "breaker" in u]
    assert len(breakers) == 1 and breakers[0]["platform"] == "instagram" and breakers[0]["reason"] == "need_login"
    assert breakers[0]["pending"] == 595                          # (rows left: pending or about to come back)
    for _ in range(3):
        box.d.tick()
    assert not resident(box, "instagram")
    assert box.store.counts(b)["failed"] == 5 and box.store.counts(b)["pending"] == 595
    assert box.store.platform_counts(b)["instagram"]["held"] == 595
    assert len(resident(box, "x")) == 5                          # the other platforms go on
    box.d.login_saved("instagram")                              # a login was saved: the hold ends
    box.d.tick()
    assert resident(box, "instagram") and box.store.platform_holds(b) == {}
    gone = len(box.unloaded)
    for _ in range(3):
        box.d.tick()
    assert len(box.unloaded) == gone and len(resident(box, "instagram")) == 4     # (they stay: nothing holds them)


def test_a_success_between_refusals_keeps_the_breaker_closed(make):
    box = make(limits={"instagram": 1})
    b = box.store.import_text("\n".join(links("instagram", 20)))["id"]
    box.d.tick()
    refuse(box, 4)
    st = next(st for st in resident(box, "instagram") if st.status == QUEUED)
    st.status = DONE
    box.d.tick()
    refuse(box, 4)
    assert not [u for u in box.updates if "breaker" in u] and box.store.platform_holds(b) == {}
    assert BD.refusal_of(DONE, {}) == "ok"
    assert BD.refusal_of("failed", {"error_reason": "anon_refused"}) == "anon_refused"
    assert BD.refusal_of("failed", {"error_reason": "challenge"}) == "need_verify" and BD.refusal_of("failed", {}) == ""


def test_batches_held_at_start_up_resume_together_and_the_summary_says_so(make, og_tmp):
    first = make()
    a = first.store.import_text("\n".join(links("x", 3)))["id"]
    held = first.store.hold_ready_batches()
    box = make(startup_held=[bid for bid, _ in held])
    box.store = first.store
    box.d.store = first.store
    box.d.tick()
    assert box.summaries[-1]["held"] == 3 and box.summaries[-1]["paused_batches"] == 1 and not box.d.task_ids
    box.d.resume_held()
    box.d._summary_at = -10                                       # (the summary is sent at most once a second)
    box.d.tick()
    assert box.store.batch_status(a) == "ready" and len(box.d.task_ids) == 3
    assert box.summaries[-1]["held"] == 0 and box.summaries[-1]["resident"] == 3


def test_the_exit_sends_never_started_rows_back_clean_and_checkpoints_the_rest(make):
    box = make(limits={"x": 3})
    b = box.store.import_text("\n".join(links("x", 5)))["id"]
    box.d.tick()
    rows = resident(box)
    rows[0].status, rows[0].ok = RUNNING, 2
    box.d.tick()
    assert box.d.stop()
    assert box.d.unload_for_exit() == 4
    assert resident(box) == [rows[0]] and box.store.counts(b)["pending"] == 4
    assert all(item(box, st).snapshot.get("clean") for st in rows[1:])
    assert not box.store.page_items(b, status="held")            # (back as they were: not held)
    box.sched.shutdown()
    box.d.checkpoint()
    saved = item(box, rows[0])
    assert saved.status == "claimed" and saved.snapshot["status"] == QUEUED and saved.snapshot["interrupted"]


def test_an_idle_queue_does_not_open_the_database(make, monkeypatch):
    box = make()
    opened = []
    real = box.store._connection

    def counting():
        opened.append(time.monotonic())
        return real()

    monkeypatch.setattr(box.store, "_connection", counting)
    box.d.start()
    time.sleep(1.0)
    before = len(opened)
    time.sleep(1.5)
    assert len(opened) == before, "no ready batch: no database work until woken"
    box.d.wake()
    time.sleep(0.6)
    assert len(opened) > before


def test_checkpoints_write_one_transaction_and_nothing_when_nothing_changed(make, monkeypatch):
    box = make(limits={"x": 30}, window=25)
    box.store.import_text("\n".join(links("x", 60)))
    box.d.tick()
    assert len(box.d.task_ids) == 25
    monkeypatch.setattr(BD, "CHECKPOINT_SECONDS", 0.0)
    writes = []
    real = box.store.save_states
    monkeypatch.setattr(box.store, "save_states", lambda rows: writes.append(len(rows)) or real(rows))
    box.d.tick()
    first = list(writes)
    for st in resident(box):
        st.message = "等待中：限流 12 秒"                         # (a queued row's wait text alone is nothing new)
    for _ in range(3):
        box.d.tick()
    assert first == [25] and writes[1:] == []
    resident(box)[0].ok = 4                                      # a real change: one row, in one transaction
    box.d.tick()
    assert writes[-1] == 1


# ---------------------------------------------------------------- added by the independent review of G3
def test_rows_a_platform_pause_paused_wait_in_the_queue_and_go_on_with_the_platform(make):
    box = make(limits={"instagram": 1, "x": 2})
    b = box.store.import_text("\n".join(links("instagram", 6) + links("x", 2)))["id"]
    box.d.tick()
    ig = resident(box, "instagram")
    assert len(ig) == 4
    running = ig[0]
    running.status = RUNNING
    box.d.tick()
    assert box.sched.pause_platform("instagram") == 4             # (3 queued at once, the running one pausing)
    running.status, running.pausing = PAUSED, False                # (its worker saved the resume point and left)
    box.d.tick()
    assert not resident(box, "instagram") and len(resident(box, "x")) == 2
    never = [item(box, st) for st in ig[1:]]
    assert all(i.status == "pending" and i.snapshot["status"] == QUEUED and i.snapshot.get("clean") for i in never)
    cut = item(box, running)
    assert cut.status == "pending" and cut.snapshot["bulk_user_paused"] is False
    box.d.tick()
    assert not resident(box, "instagram")                          # (the platform is paused: never claimed)
    box.sched.resume_platform("instagram")
    box.d.tick()
    back = {st.id: st for st in resident(box, "instagram")}
    assert set(back) == {st.id for st in ig} and all(st.status == QUEUED for st in back.values())
    assert back[running.id].interrupted and not any(back[st.id].interrupted for st in ig[1:])
    assert box.store.counts(b)["claimed"] == 6


def test_rows_a_platform_pause_stopped_just_before_the_exit_are_not_saved_as_paused_by_the_user(make):
    box = make(limits={"instagram": 1})
    box.store.import_text("\n".join(links("instagram", 2)))
    box.d.tick()
    st, other = resident(box)
    st.status = RUNNING
    box.d.tick()
    box.sched.pause_platform("instagram")                         # (the exit comes before the next pass)
    assert box.d.stop()
    st.status, st.pausing = PAUSED, False
    box.d.unload_for_exit()
    box.sched.shutdown()
    box.d.checkpoint()
    assert [item(box, t).snapshot["bulk_user_paused"] for t in (st, other)] == [False, False]


def test_a_row_the_user_paused_and_resumed_is_paced_and_counted_when_it_starts(make):
    now = [time.mktime((2026, 11, 12, 12, 0, 0, 0, 0, -1))]
    box = make(limits={"instagram": 1}, pacing={"instagram": {"gap_s": (20, 40), "daily_cap": 300}}.get,
               clock=lambda: now[0])
    box.store.import_text("\n".join(links("instagram", 5)))
    box.d.tick()
    (st,) = resident(box)
    box.sched.pause(st.id)                                        # the user pauses the row that waits ...
    box.d.tick()
    assert st.status == PAUSED and st.id in box.d.task_ids         # (a user's pause: it stays, paused)
    box.sched.resume(st.id)                                       # ... and goes on with it
    box.d.tick()
    st.status = RUNNING
    box.d.tick()
    assert box.store.daily_count("instagram", BD._day(now[0])) == 1


def test_the_breaker_counts_one_kind_of_refusal_at_a_time(make):
    box = make(limits={"instagram": 1})
    b = box.store.import_text("\n".join(links("instagram", 20)))["id"]
    box.d.tick()
    refuse(box, 4)
    refuse(box, 1, status=NEED_VERIFY)                            # another kind: a new run of one
    assert not [u for u in box.updates if "breaker" in u]
    refuse(box, 4, status=NEED_VERIFY)
    (trip,) = [u["breaker"] for u in box.updates if "breaker" in u]
    assert trip["reason"] == "need_verify" and box.store.platform_holds(b) == {b: {"instagram": ["need_verify"]}}


def test_resuming_a_batch_lifts_its_held_platforms_and_rows(make):
    box = make(limits={"instagram": 1, "x": 2})
    b = box.store.import_text("\n".join(links("instagram", 3) + links("x", 3)))["id"]
    box.store.ensure_v016_schema()
    box.store.hold_platform(b, "instagram", "need_login")
    first_x = next(r["id"] for r in box.store.page_items(b, limit=50) if r["platform"] == "x")
    box.store.hold_items([first_x], "user_removed")
    box.store.pause_batch(b)
    box.d.tick()
    assert not box.d.task_ids
    box.d.action(b, "resume")
    box.d.tick()
    assert len(resident(box, "instagram")) == 3 and len(resident(box, "x")) == 3
    assert box.store.platform_holds(b) == {} and not box.store.page_items(b, status="held")


def test_a_row_its_batch_paused_at_the_exit_goes_on_with_the_batch_after_a_restart(make):
    box = make(limits={"x": 3})
    b = box.store.import_text("\n".join(links("x", 2)))["id"]
    box.d.tick()
    first = resident(box)[0]
    first.status = RUNNING
    box.d.tick()
    box.d.action(b, "pause")
    box.d.tick()                                                  # (asked to pause; the exit comes first)
    assert box.d.stop()
    first.status, first.pausing = PAUSED, False
    box.d.unload_for_exit()
    box.sched.shutdown()
    box.d.checkpoint()
    assert item(box, first).snapshot["bulk_user_paused"] is False
    box.store.recover_claims()
    again = make(limits={"x": 3})
    again.store = again.d.store = box.store
    again.d.action(b, "resume")
    again.d.tick()
    back = {st.id: st for st in resident(again)}
    assert first.id in back and back[first.id].status == QUEUED and back[first.id].interrupted


def test_rows_waiting_for_a_free_slot_stay_in_the_main_list(make):
    box = make(limits={"x": 1})
    box.store.import_text("\n".join(links("x", 6)))
    box.d.tick()
    resident(box)[0].status = RUNNING                             # X runs one at a time: it is full now
    box.d.tick()
    assert box.sched.platform_block("x") == "full"
    for _ in range(3):
        box.d.tick()
    assert len(resident(box)) == 4 and not box.unloaded            # ('full' blocks nothing: they wait for a slot)


def test_the_summary_is_sent_at_most_once_a_second(make):
    box = make(limits={"x": 3})
    box.store.import_text("\n".join(links("x", 3)))
    box.d.tick()
    sent = len(box.summaries)
    box.store.import_text("\n".join(links("x", 3, 50)))
    box.d.wake()
    box.d.tick()
    box.d.tick()
    assert len(box.d.task_ids) == 6 and len(box.summaries) == sent


def test_a_dispatcher_whose_window_is_gone_stops_by_itself(og_tmp, fresh_appdata, caplog):
    """A window dropped without its exit: its signals are deleted with it, so every callback raises - the dispatcher
    stops instead of failing (and logging) every pass behind the dead window."""
    import logging

    store = BulkQueue(og_tmp / "gone.sqlite3")
    store.import_text("\n".join(links("x", 3)))
    sched = Scheduler(lambda: (6, {"x": 3}), lambda st: None)
    sched.paused = True

    def gone(*_a):
        raise RuntimeError("Signal source has been deleted")

    d = BD.BulkDispatcher(store, sched, on_unloaded=gone, on_update=gone, on_summary=gone)
    try:
        with caplog.at_level(logging.INFO, logger=BD.__name__):
            d.start()
            d._thread.join(10)
        assert not d._thread.is_alive(), "it stopped by itself"
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING], caplog.text
        assert "批量队列的窗口已关闭，调度停止" in caplog.text
        assert d.stop(1.0) and d.unload_for_exit() == 3          # (the exit path still works afterwards)
    finally:
        d.stop()
        sched.shutdown()
