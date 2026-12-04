"""One bad record or encoding byte must not discard the other offline source links."""
from __future__ import annotations

import json

import pytest

from cozone.core import bulk_queue as B


@pytest.fixture
def queue(og_tmp):
    q = B.BulkQueue(og_tmp / "queue.db")
    yield q
    q.close()


@pytest.mark.parametrize("record", ['"title "quoted" here",https://x.com/a/status/999', '"unclosed title'])
def test_one_bad_csv_record_does_not_discard_following_links(queue, og_tmp, record):
    src = og_tmp / "source.csv"
    good = [f"https://x.com/a/status/{i}" for i in range(100)]
    src.write_text("\n".join([*good[:40], record, *good[40:]]), "utf-8")
    b = queue.import_file(src)
    assert b["status"] == "ready" and b["accepted"] >= 100, b


@pytest.mark.parametrize("content", [
    "\n".join(f"看https://x.com/a/status/{i}" for i in range(100)).encode() + b"\n\xff\n",
    "\n".join(f"https://x.com/a/status/{i}" for i in range(100)).encode() + "\nｵｶﾅ\n".encode("cp932"),
])
def test_one_legacy_or_broken_byte_does_not_change_utf8_links(queue, og_tmp, content):
    src = og_tmp / "source.txt"
    src.write_bytes(content)
    b = queue.import_file(src)
    assert b["status"] == "ready" and b["accepted"] == 100, b


def test_one_json_record_can_contain_more_than_a_sql_chunk_of_links(queue):
    b = queue.import_text(json.dumps([f"https://x.com/a/status/{i}" for i in range(1500)]))
    assert b["status"] == "ready" and b["accepted"] == 1500, b
