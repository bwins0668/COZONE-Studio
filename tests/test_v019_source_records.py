"""Golden legacy CSV/text projection and independent binary locator checks; no GUI/network."""
import hashlib

import pytest

from cozone.core import bulk_queue as BQ
from cozone.core.source_records import SourceReader, read_verified_fragment


@pytest.mark.parametrize('encoding', ['utf-8', 'utf-8-sig', 'utf-16', 'utf-16-be', 'gb18030'])
@pytest.mark.parametrize('kind', ['txt', 'csv'])
def test_binary_source_projection_is_the_frozen_csv_recovery_projection(og_tmp, monkeypatch, encoding, kind):
    monkeypatch.setattr(BQ, 'MAX_RECORD_CHARS', 80)
    text = ('名称,链接\r\n"跨行\r\n标题",https://x.com/alice\n'
            '"未闭合,https://x.com/bob\rhttps://x.com/carol\r\n'
            + 'z' * 90 + '\n' + 'https://x.com/dave\n\n')
    path = og_tmp / ('source.' + kind)
    raw = text.encode(encoding)
    path.write_bytes(raw)
    store = BQ.BulkQueue(og_tmp / 'queue.db')
    batch = {'source_path': str(path), 'source_kind': kind, 'encoding': encoding}
    old = list(store._records(batch))
    reader = SourceReader(path, encoding, kind, max_chars=80)
    records = list(reader.records())
    assert [r.text for r in records] == old
    assert [r.seq for r in records] == list(range(1, len(old) + 1))
    assert reader.digest == hashlib.sha256(raw).hexdigest()
    for record in records:
        fragment = raw[record.byte_start:record.byte_end]
        assert record.raw_sha256 == hashlib.sha256(fragment).hexdigest()
        assert record.physical_start <= record.physical_end
        assert read_verified_fragment(path, record.byte_start, record.byte_end, record.raw_sha256) == fragment


def test_utf16_multiline_record_has_actual_byte_ranges_including_bom(og_tmp):
    path = og_tmp / 'utf16.csv'
    raw = '"日本\r\n标题",https://x.com/a\r\nhttps://x.com/b'.encode('utf-16')
    path.write_bytes(raw)
    records = list(SourceReader(path, 'utf-16', 'csv').records())
    assert len(records) == 2
    assert (records[0].physical_start, records[0].physical_end, records[0].byte_start) == (1, 2, 0)
    assert records[0].byte_end == raw.index('https://x.com/b'.encode('utf-16-le'))
    assert records[1].byte_start == records[0].byte_end
    assert records[1].byte_end == len(raw)


def test_same_size_rewritten_fragment_never_uses_old_locator(og_tmp):
    path = og_tmp / 'source.txt'
    path.write_bytes(b'https://x.com/alice\n')
    record = next(SourceReader(path, 'utf-8', 'txt').records())
    path.write_bytes(b'https://x.com/bobbb\n')
    with pytest.raises(ValueError, match='内容已改变'):
        read_verified_fragment(path, record.byte_start, record.byte_end, record.raw_sha256)


def test_overlong_line_drains_without_truncating_it_into_a_link(og_tmp):
    path = og_tmp / 'large.txt'
    raw = b'https://x.com/' + b'x' * 400_000 + b'\r\nhttps://x.com/good\n'
    path.write_bytes(raw)
    reader = SourceReader(path, 'utf-8', 'txt', max_chars=100)
    records = list(reader.records())
    assert [r.text for r in records] == ['\ufffd\n', 'https://x.com/good\n']
    assert records[0].parse_state == 'overlong' and records[0].truncated
    assert len(records[0].sample.encode('utf-8')) <= 2048
    assert records[1].byte_start == raw.index(b'https://x.com/good')
    assert records[0].raw_sha256 == hashlib.sha256(raw[:records[1].byte_start]).hexdigest()
