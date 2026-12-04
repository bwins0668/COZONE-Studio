from __future__ import annotations

import json

import pytest

from cozone.core.bulk_queue import BulkQueue, SOURCES_MANIFEST_KEYS
from tests.test_contracts_v018_formats import manifest_problems


def test_manifests_match_the_contract_and_changed_files_require_an_explicit_choice(og_tmp):
    source = og_tmp / "source.txt"
    source.write_text("https://x.com/a/status/1", encoding="utf-8")
    q = BulkQueue(og_tmp / "queue.db")
    b = q.import_file(source)
    manifest = q.sources_manifest(b["id"])
    doc = json.loads(manifest.read_text("utf-8"))
    assert set(doc) == set(SOURCES_MANIFEST_KEYS)
    assert manifest_problems(doc) == []
    q.pause_batch(b["id"])
    source.write_text("https://x.com/a/status/234", encoding="utf-8")
    with pytest.raises(ValueError, match="原文件已改变"):
        q.reimport_source(b["id"])
    new = q.reimport_source(b["id"], allow_changed=True)
    assert new["accepted"] == 1 and source.read_text("utf-8").endswith("234")
    q.cancel_batch(b["id"])
    q.delete_batch(b["id"])
    assert not manifest.exists() and source.exists()
    q.close()
