"""v0.16 G3: the bulk queue's fair per-platform claim, holds, counts and start-up holds (contract C10)."""
from __future__ import annotations

import sqlite3
import threading

import pytest

from cozone.core import bulk_queue as BQ
from cozone.core.bulk_queue import BulkQueue

LINKS = {
    "instagram": "https://www.instagram.com/p/G3q{i:05d}/",
    "x": "https://x.com/someone/status/1{i:018d}",
    "douyin": "https://www.douyin.com/video/7{i:018d}",
    "bilibili": "https://www.bilibili.com/video/BV1Gq{i:06d}",
}


def links(platform, n, start=0):
    return [LINKS[platform].format(i=i) for i in range(start, start + n)]


@pytest.fixture
def store(og_tmp):
    q = BulkQueue(og_tmp / "q.sqlite3")
    q.ensure_v016_schema()
    return q


def plats(items):
    return [i.platform for i in items]


def test_a_plain_claim_keeps_v015_order_and_a_fair_claim_lets_platforms_take_turns(store):
    rows = links("instagram", 6) + links("x", 6) + links("douyin", 6)       # sorted by platform, as a CSV export
    b = store.import_text("\n".join(rows))["id"]
    fair = store.claim(6, resident={})
    assert plats(fair) == ["instagram", "x", "douyin"] * 2
    assert [i.url for i in fair if i.platform == "x"] == links("x", 2)     # file order inside a platform
    plain = store.claim(4)
    assert [i.url for i in plain] == links("instagram", 6)[2:6]             # v0.15: file order, batch by batch
    assert store.counts(b)["claimed"] == 10


def test_quotas_blocked_and_resident_shape_the_claim(store):
    store.import_text("\n".join(links("instagram", 10) + links("x", 10) + links("douyin", 10)))
    got = store.claim(9, quotas={"instagram": 1, "x": 3}, blocked={"douyin"}, resident={})
    assert sorted(plats(got)) == ["instagram"] + ["x"] * 3
    got = store.claim(3, resident={"instagram": 5, "x": 0, "douyin": 9})
    assert plats(got) == ["x"] * 3


def test_batches_take_turns_inside_a_platform_and_a_later_small_batch_is_not_starved(store):
    a = store.import_text("\n".join(links("x", 50)), name="big")["id"]
    b = store.import_text("\n".join(links("x", 3, 1000)), name="small")["id"]
    got = store.claim(6, resident={})
    assert [i.batch_id for i in got] == [a, b, a, b, a, b]
    assert [i.url for i in got if i.batch_id == b] == links("x", 3, 1000)


def test_excluded_keys_held_rows_and_held_platforms_are_never_claimed(store):
    b = store.import_text("\n".join(links("instagram", 4) + links("x", 4)))["id"]
    rows = {r["url"]: r for r in store.page_items(b, limit=50)}
    first_x = rows[links("x", 1)[0]]
    assert store.hold_items([first_x["id"]], "user_removed") == 1
    assert store.hold_platform(b, "instagram", "need_login") == 4
    got = store.claim(10, resident={}, exclude_keys={rows[links("x", 2)[1]]["key"]})
    assert [i.url for i in got] == links("x", 4)[2:]
    assert [i.url for i in store.claim(10)] == [links("x", 2)[1]]          # the plain claim skips holds too
    assert store.platform_counts(b)["instagram"] == {"pending": 4, "held": 4}
    assert store.platform_counts(b)["x"] == {"pending": 1, "claimed": 3, "held": 1}
    assert [r["url"] for r in store.page_items(b, status="held")] == [first_x["url"]]
    assert store.release_platform(b, "instagram") == 1 and store.release_item_holds(b) == 1
    got = store.claim(10, resident={})
    assert sorted(i.url for i in got) == sorted(links("instagram", 4) + links("x", 1))


def test_the_slow_path_without_the_platform_index_claims_the_same_rows(og_tmp):
    text = "\n".join(links("instagram", 7) + links("x", 5) + links("douyin", 9) + links("x", 4, 500))
    seqs = []
    for name, drop in (("fast", False), ("slow", True)):
        q = BulkQueue(og_tmp / f"{name}.sqlite3")
        q.import_text(text)
        q.ensure_v016_schema()
        if drop:
            with sqlite3.connect(q.path) as conn:
                conn.execute(f"DROP INDEX {BQ.V016_INDEX}")
            assert q.schema_v016()["platform_index"] is False
        seq = []
        for quotas in ({"instagram": 1}, {}, {"x": 2}, None):
            seq.append([i.url for i in q.claim(5, quotas=quotas, resident={"douyin": 2})])
        seqs.append(seq)
    assert seqs[0] == seqs[1]


def test_platform_counts_and_platform_pages(store):
    b = store.import_text("\n".join(links("instagram", 3) + links("x", 5) + links("bilibili", 2)))["id"]
    items = store.claim(10)
    store.settle(items[0].id, "done")
    store.settle(items[3].id, "failed", "登录")
    store.release(items[4].id)
    counts = store.platform_counts(b)
    assert counts == {"instagram": {"done": 1, "claimed": 2}, "x": {"failed": 1, "pending": 1, "claimed": 3},
                      "bilibili": {"claimed": 2}}
    assert [r["platform"] for r in store.page_items(b, platform="x", limit=50)] == ["x"] * 5
    assert store.page_items(b, platform="x", status="failed")[0]["error"] == "登录"
    assert all(r["hold"] == "" for r in store.page_items(b))
    with pytest.raises(ValueError):
        store.page_items(b, status="nope")


def test_retry_failed_of_one_platform(store):
    b = store.import_text("\n".join(links("instagram", 2) + links("x", 2)))["id"]
    for item in store.claim(10):
        store.settle(item.id, "failed", "需要登录")
    assert store.retry_failed(b, platform="x") == 2
    assert store.platform_counts(b) == {"instagram": {"failed": 2}, "x": {"pending": 2}}
    assert store.retry_failed(b) == 2


def test_release_many_keeps_snapshots_and_holds_in_one_transaction(store):
    b = store.import_text("\n".join(links("x", 4)))["id"]
    items = store.claim(4)
    n = store.release_many([(items[0].id, {"status": "queued", "clean": True}), (items[1].id, None)],
                           hold="user_removed")
    assert n == 2
    first = store.get_item_by_task_id(items[0].task_id)
    assert first.status == "pending" and first.snapshot == {"status": "queued", "clean": True}
    assert store.platform_counts(b)["x"]["held"] == 2
    assert store.release_many([(items[0].id, None)]) == 0               # (not claimed any more)
    store.cancel_batch(b)
    assert store.release_many([(items[2].id, None)]) == 0
    assert store.get_item_by_task_id(items[2].task_id).status == "canceled"
    assert store.platform_counts(b)["x"].get("held", 0) == 0             # canceled rows lose their hold
    assert store.save_states([(items[3].id, {"status": "running", "ok": 3}), (items[3].id, None)]) == 1
    assert store.get_item_by_task_id(items[3].task_id).snapshot == {"status": "running", "ok": 3}


def test_startup_holds_and_resuming_them(store):
    a = store.import_text("\n".join(links("x", 3)))["id"]
    b = store.import_text("\n".join(links("douyin", 2)), {"_start_paused": True})["id"]
    held = store.hold_ready_batches()
    assert held == [(a, 3)]
    assert store.batch_status(a) == "paused" and store.startup_held() == [(a, 3)]
    assert store.summary()["held"] == 3 and store.summary()["paused_batches"] == 2
    assert store.resume_held() == 3
    assert store.batch_status(a) == "ready" and store.batch_status(b) == "paused" and store.startup_held() == []
    store.hold_ready_batches()
    store.resume_batch(a)                                                 # the user's own 继续 ends the hold too
    assert store.startup_held() == []
    store.pause_batch(a)                                                  # (a later pause is the user's own)
    assert store.startup_held() == [] and store.summary()["held"] == 0


def test_a_start_up_hold_and_a_held_platform_count_their_rows_once(store):
    a = store.import_text("\n".join(links("x", 3) + links("douyin", 2)))["id"]
    store.hold_ready_batches()
    store.hold_platform(a, "x", "need_login")
    store.hold_items([store.page_items(a, limit=50)[0]["id"]], "user_removed")
    assert store.summary()["held"] == 5 and store.summary()["pending"] == 5


def test_a_startup_hold_v015_resumed_and_paused_again_is_the_users_own(store):
    """After a rollback, v0.15's 恢复批次 + 暂停批次 never clear a start-up hold, but they change ``updated_at``: back
    in v0.16 that batch is the user's own paused batch (继续队列 leaves it paused, the manager shows 已暂停).  v0.16's
    own 重试失败 on a held batch keeps the hold."""
    import time

    a = store.import_text("\n".join(links("x", 3)))["id"]
    b = store.import_text("\n".join(links("douyin", 2)))["id"]
    item = store.claim(1, blocked={"douyin"}, resident={})[0]
    assert item.batch_id == a
    store.settle(item.id, "failed", "需要登录")
    assert store.hold_ready_batches() == [(a, 2), (b, 2)]
    with sqlite3.connect(store.path) as conn:                 # v0.15's resume_batch, then its pause_batch
        later = time.time() + 5
        conn.execute("UPDATE bulk_batches SET status='ready',updated_at=? WHERE id=? AND status='paused'", (later, b))
        conn.execute("UPDATE bulk_batches SET status='paused',updated_at=? WHERE id=? AND status='ready'",
                     (later + 1, b))
    assert store.get_batch(b)["hold"] == "" and store.get_batch(a)["hold"] == "startup"
    assert store.startup_held() == [(a, 2)] and store.summary()["held"] == 2
    assert store.retry_failed(a) == 1                          # (v0.16's own change: the hold stays)
    assert store.startup_held() == [(a, 3)] and store.get_batch(a)["hold"] == "startup"
    assert store.resume_held() == 3
    assert store.batch_status(a) == "ready" and store.batch_status(b) == "paused", "the user's own pause stays"


def test_a_startup_hold_made_before_the_columns_existed_is_marked_later(og_tmp):
    q = BulkQueue(og_tmp / "old.sqlite3")
    a = q.import_text("\n".join(links("x", 2)))["id"]
    assert q.hold_ready_batches() == [(a, 2)] and q.batch_status(a) == "paused"
    q.ensure_v016_schema()
    assert q.startup_held() == [] and q.mark_startup_hold([a]) == 1 and q.startup_held() == [(a, 2)]
    assert q.resume_held() == 2


def test_daily_counts_and_the_summary(store):
    assert store.daily_count("instagram", "2026-11-12") == 0
    assert store.add_daily("instagram", "2026-11-12") == 1 and store.add_daily("instagram", "2026-11-12", 4) == 5
    store.add_daily("instagram", "2026-11-01")
    store.add_daily("instagram", "2026-11-13")                            # (drops days older than a week)
    assert store.daily_count("instagram", "2026-11-01") == 0 and store.daily_count("instagram", "2026-11-12") == 5
    b = store.import_text("\n".join(links("x", 3) + links("instagram", 2)))["id"]
    store.hold_platform(b, "instagram", "need_login")
    item = store.claim(1)[0]
    store.settle(item.id, "failed", "x")
    s = store.summary()
    assert s == {"pending": 4, "failed": 1, "paused_batches": 0, "ready": 1, "held": 2}


def test_halting_an_import_for_the_exit_keeps_it_resumable(store):
    halt = threading.Event()

    def progress(batch):
        if batch["accepted"] >= 1000:
            halt.set()

    text = "\n".join(links("x", 2500))
    batch = store.import_text(text, progress=progress, halt=halt)
    assert batch["status"] == "importing" and 1000 <= batch["accepted"] < 2500
    reopened = BulkQueue(store.path)
    reopened.recover_claims()
    old = reopened.get_batch(batch["id"])
    assert old["status"] == "interrupted" and "可恢复" in old["error"]
    done = reopened.resume_import(batch["id"])
    assert done["status"] == "ready" and done["accepted"] == 2500 and done["duplicates"] == 0


def test_hold_arguments_are_checked(store):
    b = store.import_text(links("x", 1)[0])["id"]
    with pytest.raises(ValueError):
        store.hold_platform(b, "x", "nope")
    with pytest.raises(ValueError):
        store.hold_items([1], "")
    assert store.hold_platform("missing", "x", "user") == 0
    assert store.platform_holds() == {}
    store.hold_platform(b, "x", "need_verify")
    store.hold_platform(b, "x", "need_login")
    assert store.platform_holds(b) == {b: {"x": ["need_verify", "need_login"]}}
    assert store.release_platform_everywhere("x", ("need_login",)) == [b]
    assert store.platform_holds(b) == {b: {"x": ["need_verify"]}}
