"""Bulk imports exercise durable checkpoints and bounded dispatch, without downloads."""
from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from cozone.core import bulk_queue as bulk
from cozone.core.bulk_queue import BulkItem, BulkQueue
from cozone.core.task_state import _url_key


@pytest.fixture
def store(tmp_path):
    return BulkQueue(tmp_path / "queue.sqlite3")


def links(count, start=0):
    return "\n".join(f"https://www.instagram.com/p/Bulk{i}/" for i in range(start, start + count))


def assert_counts_match_disk(store, batch_id):
    with sqlite3.connect(store.path) as conn:
        actual = dict(conn.execute("SELECT status,COUNT(*) FROM bulk_items WHERE batch_id=? GROUP BY status", (batch_id,)))
    counts = store.counts(batch_id)
    for status in bulk.ITEM_STATUSES:
        assert counts[status] == actual.get(status, 0)
    assert sum(counts[s] for s in bulk.ITEM_STATUSES) == store.get_batch(batch_id)["accepted"]


def test_normalized_duplicates_against_database_and_completed_reimport(store):
    batch = store.import_text("""
分享 https://instagram.com/nasa/ 和 https://www.instagram.com/NASA/
https://www.youtube.com/@example/videos
https://www.youtube.com/@EXAMPLE/shorts
https://example.com/unsupported
https://www.youtube.com/results?search_query=test
不是链接
""", {"options": {"images": True}, "out_dir": "D:/downloads"})
    assert batch["status"] == "ready", batch
    assert batch["accepted"] == 3
    assert batch["duplicates"] == 2
    assert batch["invalid"] == 2
    assert batch["platforms"] == {"instagram": 1, "youtube": 1, "sites": 1}
    assert batch["total"] == 3 and batch["undecided"] == 1
    assert all(i["key"] == _url_key(i["url"]) for i in store.page_items(batch["id"]))
    again = store.import_text("https://instagram.com/nasa")
    assert again["accepted"] == 0 and again["duplicates"] == 1
    assert again["status"] == "complete"
    items = store.claim(20)
    assert len(items) == 3 and all(isinstance(item, BulkItem) for item in items)
    for item in items:
        assert item.template == batch["template"]
        assert store.settle(item.id, "done")
        assert not store.settle(item.id, "done")
    assert store.batch_status(batch["id"]) == "complete"
    assert store.import_text("https://instagram.com/nasa")["accepted"] == 1
    assert_counts_match_disk(store, batch["id"])


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "gb18030"])
def test_csv_streams_cells_share_text_and_quoted_newlines(store, tmp_path, encoding):
    source = tmp_path / "链接.csv"
    source.write_text('说明,链接\n"分享\n链接",https://instagram.com/nasa/\n"多列",https://x.com/space/status/123,https://youtu.be/abcdefghijk\n', encoding=encoding)
    batch = store.import_file(source)
    assert batch["status"] == "ready", batch
    assert (batch["scanned"], batch["accepted"], batch["invalid"]) == (3, 3, 1)
    assert batch["platforms"] == {"instagram": 1, "x": 1, "youtube": 1}
    assert batch["source_path"] == str(source.resolve())
    assert_counts_match_disk(store, batch["id"])


def test_cancel_does_not_publish_partial_chunks_and_releases_dedup_keys(store):
    stop = threading.Event()
    progress = []
    def updated(batch):
        progress.append(batch)
        assert not store.claim(500)
        if batch["accepted"] >= 1000:
            stop.set()
    result = store.import_text(links(3000), cancel=stop, progress=updated)
    assert result["status"] == "canceled"
    assert 1000 <= result["accepted"] < 3000
    assert result["counts"]["pending"] == 0
    assert result["counts"]["canceled"] == result["accepted"]
    assert not store.claim()
    assert store.import_text(links(1))["accepted"] == 1
    assert_counts_match_disk(store, result["id"])


@pytest.mark.parametrize("kind", ["text", "txt", "csv"])
def test_limit_is_nonempty_source_records_and_failure_is_atomic(store, tmp_path, monkeypatch, kind):
    monkeypatch.setattr(bulk, "MAX_PASTE_LINES", 3)
    monkeypatch.setattr(bulk, "MAX_FILE_LINES", 3)
    monkeypatch.setattr(bulk, "CHUNK_SIZE", 2)
    text = links(4).replace("\n", "\n\n")
    if kind == "text":
        batch = store.import_text(text)
    else:
        source = tmp_path / ("input." + kind)
        source.write_text(text, encoding="utf-8")
        batch = store.import_file(source)
    assert batch["status"] == "failed"
    assert "上限" in batch["error"]
    assert 0 < batch["accepted"] <= 3  # committed staging remains inspectable, never dispatchable
    assert not store.claim()
    assert not store.has_active("https://instagram.com/p/Bulk0/")
    assert_counts_match_disk(store, batch["id"])


def test_whole_source_record_checkpoint_never_drops_links_near_chunk_boundary(store, monkeypatch):
    monkeypatch.setattr(bulk, "CHUNK_SIZE", 3)
    batch = store.import_text(links(2) + "\n" + links(3, 2).replace("\n", " "))
    assert batch["accepted"] == 5, batch
    assert batch["duplicates"] == 0
    assert batch["scanned"] == 3


def test_crash_recovery_resumes_persisted_paste_at_committed_checkpoint(store):
    def crash(batch):
        if batch["accepted"] >= 1000:
            raise SystemExit("simulate process termination")
    with pytest.raises(SystemExit):
        store.import_text(links(2500), {"options": {"images": True}}, progress=crash)
    old = store.list_batches()[0]
    assert old["status"] == "importing" and old["accepted"] == 1000
    assert not store.claim(10)
    reopened = BulkQueue(store.path)
    assert reopened.recover_claims() == 0
    assert reopened.get_batch(old["id"])["status"] == "interrupted"
    done = reopened.resume_import(old["id"])
    assert (done["accepted"], done["duplicates"], done["scanned"], done["cursor"]) == (2500, 0, 2500, 2500)
    assert done["status"] == "ready"
    assert_counts_match_disk(reopened, done["id"])


def test_changed_file_cannot_resume_or_publish(store, tmp_path):
    source = tmp_path / "input.txt"
    source.write_text(links(2000), encoding="utf-8")
    def crash(batch):
        if batch["accepted"] >= 1000:
            raise SystemExit()
    with pytest.raises(SystemExit):
        store.import_file(source, progress=crash)
    batch = store.list_batches()[0]
    store.recover_claims()
    with source.open("a", encoding="utf-8") as stream:
        stream.write("\n" + links(1, 3000))
    result = store.resume_import(batch["id"])
    assert result["status"] == "failed" and "源文件已改变" in result["error"]
    assert not store.claim()
    assert_counts_match_disk(store, batch["id"])


def test_malformed_csv_keeps_good_records_and_reports_the_bad_line(store, tmp_path, monkeypatch):
    monkeypatch.setattr(bulk, "CHUNK_SIZE", 2)
    source = tmp_path / "bad.csv"
    source.write_text(links(2) + '\n"unfinished', encoding="utf-8")
    result = store.import_file(source)
    assert result["status"] == "ready" and "第 3 行" in result["error"]
    assert result["accepted"] == 2
    assert len(store.claim()) == 2 and result["invalid"] == 1
    assert_counts_match_disk(store, result["id"])


def test_pause_cancel_restore_snapshot_and_stable_identity(store):
    batch = store.import_text(links(3), {"_start_paused": True, "options": {"images": True}})
    assert batch["status"] == "paused" and not store.claim()
    store.resume_batch(batch["id"])
    item = store.claim(1)[0]
    state = {"status": "paused", "message": "interrupted", "downloaded": 7,
             "spec": {"options": {"large": "not copied per item"}}}
    store.save_state(item.id, state)
    assert store.pause_batch(batch["id"]) == [item.task_id]
    assert not store.claim()
    assert store.release(item.id)
    assert store.get_item_by_task_id(item.task_id).snapshot == {k: v for k, v in state.items() if k != "spec"}
    assert not store.claim()
    store.resume_batch(batch["id"])
    restored = store.claim(1)[0]
    assert restored.id == item.id and restored.task_id == item.task_id
    assert restored.snapshot["downloaded"] == 7
    assert store.count_active() == 1
    assert store.cancel_batch(batch["id"]) == [item.task_id]
    assert store.get_item_by_task_id(item.task_id).status == "claimed"
    assert store.release(item.id)  # canceled while running cannot be resurrected
    assert store.get_item_by_task_id(item.task_id).status == "canceled"
    assert not store.claim()
    assert_counts_match_disk(store, batch["id"])


def test_recover_claims_preserves_paused_batch_and_state(store):
    batch = store.import_text(links(3))
    first, second = store.claim(2)
    store.save_state(first.id, {"status": "running", "downloaded": 1})
    store.pause_batch(batch["id"])
    assert store.recover_claims([second.task_id]) == 1
    assert store.batch_status(batch["id"]) == "paused"
    assert store.get_item_by_task_id(first.task_id).status == "pending"
    assert store.get_item_by_task_id(first.task_id).snapshot["downloaded"] == 1
    assert store.claimed_items() == [store.get_item_by_task_id(second.task_id)]
    assert store.claimed_items([first.task_id]) == []
    assert store.recover_claims() == 1
    assert_counts_match_disk(store, batch["id"])


@pytest.mark.parametrize("saved_status", [None, "queued", "running", "paused"])
def test_crash_before_first_checkpoint_forces_interruption_and_full_rescan(store, saved_status):
    batch = store.import_text(links(1))
    item = store.claim(1)[0]
    if saved_status is not None:
        store.save_state(item.id, {"status": saved_status, "ok": 9, "total": 15})
    assert store.recover_claims() == 1
    restored = store.get_item_by_task_id(item.task_id)
    assert restored.status == "pending"
    assert restored.snapshot["interrupted"] is True
    assert restored.snapshot["status"] == ("paused" if saved_status == "paused" else "running")
    from cozone.core.task_state import TaskState
    st = TaskState.from_dict(dict(restored.snapshot, spec={"url": restored.url, "platform": restored.platform,
                             "kind": restored.kind, "out_dir": "isolated", "id": restored.task_id}))
    assert st.interrupted
    if saved_status != "paused":
        assert st.status == "queued" and st.ok == 0 and st.total == 0
    assert_counts_match_disk(store, batch["id"])


@pytest.mark.parametrize("saved_status,outcome", [("done", "done"), ("failed", "failed"),
    ("canceled", "canceled"), ("need_login", "failed"), ("need_verify", "failed")])
def test_recover_terminal_checkpoint_settles_without_running_again(store, saved_status, outcome):
    batch = store.import_text(links(1))
    item = store.claim(1)[0]
    store.save_state(item.id, {"status": saved_status, "ok": 9, "message": "terminal result"})
    assert store.recover_claims() == 1
    restored = store.get_item_by_task_id(item.task_id)
    assert restored.status == outcome and restored.error == "terminal result"
    assert restored.snapshot["ok"] == 9 and "interrupted" not in restored.snapshot
    assert store.batch_status(batch["id"]) == "complete"
    assert store.count_active() == 0 and not store.claim()
    assert store.recover_claims() == 0
    assert_counts_match_disk(store, batch["id"])


def test_retry_failed_preserves_identity_and_handles_other_active_batch(store):
    original = store.import_text(links(3))
    items = store.claim(3)
    for item in items:
        store.settle(item.id, "failed", "login required", {"status": "need_login"})
    newer = store.import_text(links(1))
    assert newer["accepted"] == 1
    assert store.retry_failed(original["id"]) == 2
    failed = store.page_items(original["id"], status="failed")
    assert len(failed) == 1 and "同链接" in failed[0]["error"]
    assert store.get_item_by_task_id(items[1].task_id).snapshot == {"status": "need_login"}
    store.cancel_batch(newer["id"])
    assert store.retry_failed(original["id"]) == 1
    assert_counts_match_disk(store, original["id"])


def test_threaded_import_and_claim_are_atomic_and_never_double_claim(store):
    with ThreadPoolExecutor(max_workers=4) as pool:
        batches = list(pool.map(lambda _: store.import_text(links(300)), range(3)))
    assert sum(b["accepted"] for b in batches) == 300
    assert sum(b["duplicates"] for b in batches) == 600
    with ThreadPoolExecutor(max_workers=4) as pool:
        claimed = list(pool.map(lambda _: store.claim(100), range(4)))
    flat = [item for group in claimed for item in group]
    assert len(flat) == 300
    assert len({item.id for item in flat}) == 300
    assert store.count_active() == 300
    for batch in batches:
        assert_counts_match_disk(store, batch["id"])


def test_claim_exclusions_do_not_starve_later_items_or_later_batches(store):
    first = store.import_text(links(30))
    second = store.import_text(links(5, 100))
    blocked = {_url_key(url) for url in links(30).splitlines()}
    # More keys than SQLite's traditional 999-variable limit remain supported.
    blocked.update(f"irrelevant:{n}" for n in range(1500))
    claimed = store.claim(3, exclude_keys=blocked)
    assert len(claimed) == 3 and all(item.batch_id == second["id"] for item in claimed)
    assert store.get_batch(first["id"])["counts"]["pending"] == 30
    assert not store.claim(10, exclude_keys=blocked | {_url_key(url) for url in links(5, 100).splitlines()})


def test_paging_bounded_and_template_stored_once_for_10000_rows(store):
    progress = []
    batch = store.import_text(links(10_000), {"options": {"title": "config" * 200}}, progress=progress.append)
    assert batch["accepted"] == 10_000 and batch["status"] == "ready", batch
    assert 10 <= len(progress) < 20
    page = store.page_items(batch["id"], limit=100, offset=9900)
    assert len(page) == 100 and page[-1]["url"].endswith("Bulk9999/")
    assert len(store.page_items(batch["id"], limit=100_000)) == bulk.MAX_PAGE_SIZE
    with sqlite3.connect(store.path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(bulk_items)")}
        assert "template" not in columns
        assert conn.execute("SELECT COUNT(*) FROM bulk_items WHERE snapshot IS NOT NULL").fetchone()[0] == 0
        plan = " ".join(str(tuple(r)) for r in conn.execute(
            "EXPLAIN QUERY PLAN SELECT 1 FROM bulk_items WHERE key=? AND status IN ('pending','claimed') LIMIT 1",
            (_url_key(links(1)),)))
        assert "bulk_active_key" in plan
    assert store.has_active(links(1))
    assert store.pause_ready_batches() == 1
    assert not store.claim()
    assert_counts_match_disk(store, batch["id"])


def test_deleting_stopped_batch_only_removes_private_paste_source(store, tmp_path):
    text = store.import_text(links(1))
    assert not store.delete_batch(text["id"])
    store.cancel_batch(text["id"])
    from pathlib import Path
    source = Path(text["source_path"])
    assert source.exists()
    assert store.delete_batch(text["id"]) and not source.exists()
    user_source = tmp_path / "user.txt"
    user_source.write_text(links(1), encoding="utf-8")
    file = store.import_file(user_source)
    store.cancel_batch(file["id"])
    assert store.delete_batch(file["id"]) and user_source.exists()


def test_gb18030_chinese_after_ascii_prefix_is_detected_without_reading_whole_file(store, tmp_path):
    source = tmp_path / "late_chinese.txt"
    source.write_text("\n" * 70_000 + "分享 " + links(1), encoding="gb18030")
    result = store.import_file(source)
    assert result["accepted"] == 1 and result["status"] == "ready", result
    assert result["encoding"] == "gb18030" and result["scanned"] == 1


def test_media_selection_repairs_only_empty_web_defaults_once(store):
    template = {"platforms": {
        "instagram": {"options": {"images": False, "videos": False, "audios": False, "documents": False,
                                    "stop_on_existing": 5}},
        "youtube": {"options": {"images": False, "videos": True}},
        "x": {"options": {"images": True, "videos": True}},
        "bt": {"options": {"images": False, "videos": False, "audios": False, "documents": False}},
    }}
    batch = store.import_text(links(2), template)
    assert not store.repair_media_selection(batch["id"], False, False)
    assert store.repair_media_selection(batch["id"], True, False)
    fixed = store.get_batch(batch["id"])["template"]
    assert fixed["platforms"]["instagram"]["options"] == {"images": True, "videos": False, "audios": False,
                                                         "documents": False, "stop_on_existing": 5}
    for platform in ("youtube", "x", "bt"):
        assert fixed["platforms"][platform] == template["platforms"][platform]
    assert not store.repair_media_selection(batch["id"], False, True)
    assert store.get_batch(batch["id"])["template"] == fixed
    assert_counts_match_disk(store, batch["id"])
