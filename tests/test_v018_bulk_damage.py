from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from cozone.core.bulk_queue import BulkQueue


def test_unrecognizable_database_is_preserved_and_replaced(og_tmp):
    path = og_tmp / "bulk_queue.db"
    bad = b"this is not a sqlite database" * 100
    path.write_bytes(bad)
    q = BulkQueue(path)
    assert q.recovery and Path(q.recovery["path"]).read_bytes() == bad
    assert q.list_batches() == [] and q.check_integrity()
    q.close()


def test_runtime_corruption_recovers_and_keeps_the_pasted_source_manifest(og_tmp):
    path = og_tmp / "bulk_queue.db"
    q = BulkQueue(path)
    batch = q.import_text("https://x.com/test/status/12345", name="先前粘贴")
    q.close()
    path.write_bytes(b"\0" * 1024)
    with pytest.raises(sqlite3.DatabaseError):
        q.list_batches()
    assert q.recovery and q.list_batches() == []
    sources = q.recoverable_sources()
    assert len(sources) == 1 and sources[0]["manifest_id"] == batch["id"]
    recovered = q.reimport_source(batch["id"])
    assert recovered["accepted"] == 1 and recovered["name"] == "先前粘贴"
    assert Path(q.recovery["path"]).read_bytes() == b"\0" * 1024
    q.close()


def test_lock_errors_are_never_treated_as_damage(og_tmp):
    q = BulkQueue(og_tmp / "bulk_queue.db")
    assert not q.is_damage(sqlite3.OperationalError("database is locked"))
    with pytest.raises(sqlite3.OperationalError):
        q.recover_damage(sqlite3.OperationalError("database is locked"))
    assert q.recovery is None and not list(og_tmp.glob("*.damaged-*"))
    q.close()
