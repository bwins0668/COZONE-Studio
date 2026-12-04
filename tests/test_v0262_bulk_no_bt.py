"""Actual SQLite bulk producers reject new magnets while retaining webpage siblings and old rows."""
from __future__ import annotations

import json

import pytest

from cozone.core.bt_policy import BT_REMOVED_MESSAGE
from cozone.core.bulk_queue import BulkQueue
from cozone.core.receipt_store import ReceiptStore

MAGNET = "magnet:?xt=urn:btih:" + "ab" * 20
WEB = "https://x.com/bulkfixture/status/123456789"


@pytest.fixture(autouse=True)
def _bt_gate_closed():
    """v0.44: this file pins the retirement (gate-closed) bulk behaviour; the default gate is open now."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(False)
    yield
    bt_policy.override_bt_enabled(None)


@pytest.mark.parametrize("receipt", [False, True])
@pytest.mark.parametrize("source_kind", ["text", "txt", "csv"])
def test_mixed_bulk_admits_web_only_and_reports_retired_bt(og_tmp, receipt, source_kind):
    store = BulkQueue(og_tmp / "queue.db")
    text = WEB + " " + MAGNET
    if source_kind == "text":
        batch = store.import_text(text, receipt=receipt)
    else:
        source = og_tmp / ("mixed." + source_kind)
        source.write_text('"mixed","' + text + '"\n' if source_kind == "csv" else text, "utf-8")
        batch = store.import_file(source, receipt=receipt)
    assert batch["accepted"] == 1 and batch["invalid"] == 1, batch
    assert batch["platforms"] == {"x": 1}
    rows = store.page_items(batch["id"])
    assert len(rows) == 1 and rows[0]["url"] == WEB and rows[0]["platform"] == "x"
    if receipt:
        receipts = ReceiptStore(store)
        assert receipts.summary(batch["id"])["rejected"] == 1
        rejected, = [row for row in receipts.page_problems(batch["id"])["rows"]
                     if row["disposition"] == "rejected"]
        assert rejected["reason"] == BT_REMOVED_MESSAGE
    else:
        assert BT_REMOVED_MESSAGE in batch["error"]


def test_receipt_correction_cannot_reintroduce_magnet(og_tmp):
    from cozone.core.receipt_import import submit_corrections

    store = BulkQueue(og_tmp / "queue.db")
    parent = store.import_text("https://x.com/fixture/likes", receipt=True)
    problem = ReceiptStore(store).page_problems(parent["id"])["rows"][0]
    corrected = submit_corrections(store, parent["id"], [problem["id"]],
                                   WEB + " " + MAGNET, "correct-with-web-and-retired-bt")
    assert corrected["accepted"] == 1 and corrected["platforms"] == {"x": 1}
    receipt = ReceiptStore(store).summary(corrected["id"])
    assert receipt["rejected"] == 1


def test_new_rejection_does_not_modify_historical_bt_rows(og_tmp):
    store = BulkQueue(og_tmp / "queue.db")
    history = store.import_text(WEB)
    # An owned SQLite fixture stands in for a pre-upgrade BT row. No production user database is read.
    with store._connection() as connection:
        connection.execute("UPDATE bulk_items SET url=?,platform='bt',key=? WHERE batch_id=?",
                           (MAGNET, "bt:single:" + "ab" * 20, history["id"]))
        connection.execute("UPDATE bulk_batches SET platforms=? WHERE id=?",
                           (json.dumps({"bt": 1}), history["id"]))
        before = tuple(connection.execute("SELECT * FROM bulk_items WHERE batch_id=?", (history["id"],)).fetchone())
    old_batch = store.get_batch(history["id"])
    new = store.import_text(MAGNET, receipt=True)
    assert new["accepted"] == 0 and new["platforms"] == {}
    assert ReceiptStore(store).summary(new["id"])["rejected"] == 1
    with store._connection() as connection:
        after = tuple(connection.execute("SELECT * FROM bulk_items WHERE batch_id=?", (history["id"],)).fetchone())
    assert after == before and store.get_batch(history["id"]) == old_batch


@pytest.mark.parametrize("fair", [False, True])
def test_claim_skips_historical_bt_without_changing_its_record(og_tmp, fair):
    store = BulkQueue(og_tmp / "queue.db")
    history = store.import_text(WEB)
    with store._connection() as connection:
        connection.execute("UPDATE bulk_items SET url=?,platform='bt',key=?,snapshot=? WHERE batch_id=?",
                           (MAGNET, "bt:single:" + "ab" * 20, json.dumps({"ok": 7, "status": "paused"}), history["id"]))
        connection.execute("UPDATE bulk_batches SET platforms=? WHERE id=?",
                           (json.dumps({"bt": 1}), history["id"]))
        before = tuple(connection.execute("SELECT * FROM bulk_items WHERE batch_id=?", (history["id"],)).fetchone())
    old_batch = store.get_batch(history["id"])
    store.import_text(WEB + "0")
    claims = store.claim(5, quotas={"bt": 5, "x": 5}, resident={}) if fair else store.claim(5)
    assert len(claims) == 1 and claims[0].platform == "x"
    with store._connection() as connection:
        after = tuple(connection.execute("SELECT * FROM bulk_items WHERE batch_id=?", (history["id"],)).fetchone())
    assert after == before and store.get_batch(history["id"]) == old_batch


def test_site_judgement_cannot_reclassify_an_existing_row_as_bt(og_tmp):
    from cozone.core.errors import UnsupportedError
    from cozone.core.router import classify

    store = BulkQueue(og_tmp / "queue.db")
    batch = store.import_text("https://bulk-fixture.invalid/item")
    item, = store.claim(1)
    assert item.platform == "sites"
    before = store.page_items(batch["id"])
    with pytest.raises(UnsupportedError, match="未开启"):
        store.judge_site(item, classify(MAGNET))
    assert store.page_items(batch["id"]) == before
