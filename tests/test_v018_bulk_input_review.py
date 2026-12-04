"""Additional independent input counterexamples after bulk recovery fixes."""
from cozone.core.bulk_queue import BulkQueue, MAX_RECORD_CHARS


def test_one_legacy_valid_stray_byte_does_not_consume_first_url_letter(og_tmp):
    source = og_tmp / "mostly-ascii.txt"
    links = [f"https://x.com/a/status/{i}" for i in range(1000)]
    source.write_bytes(b"\x81" + "\n".join(links).encode("ascii"))
    queue = BulkQueue(og_tmp / "queue.db")
    try:
        result = queue.import_file(source, {"platforms": {}})
        assert result["status"] == "ready" and result["accepted"] == len(links), result
    finally:
        queue.close()


def test_one_oversized_physical_line_does_not_fail_the_remaining_import(og_tmp):
    source = og_tmp / "one-long-line.txt"
    source.write_text("x" * (MAX_RECORD_CHARS + 20) + "\nhttps://x.com/a/status/1\n", "utf-8")
    queue = BulkQueue(og_tmp / "queue.db")
    try:
        result = queue.import_file(source, {"platforms": {}})
        assert result["status"] == "ready" and result["accepted"] == 1 and result["invalid"] == 1, result
    finally:
        queue.close()
