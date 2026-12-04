"""Explanations retain the original deletion protection, zero-byte and explicit-revival decisions."""
import pytest

from cozone.core.trash import record_deleted
from cozone.engines import base


@pytest.mark.parametrize('content,deleted,ignore,expected,revived', [
    (b'present', False, False, '已存在', False),
    (b'present', True, False, '已存在', False),
    (None, True, False, '删除记录', False),
    (None, True, True, '', True),
    (b'', False, False, '', False),
    (b'', True, False, '删除记录', False),
])
def test_existing_reason_preserves_legacy_skip_and_revival_semantics(og_tmp, monkeypatch,
                                                                    content, deleted, ignore, expected, revived):
    path = og_tmp / '20260103_123_1.jpg'
    if content is not None:
        path.write_bytes(content)
    if deleted:
        assert record_deleted([str(path)]) == 1
    monkeypatch.setattr(base, 'IGNORE_DELETED', ignore)
    monkeypatch.setattr(base, '_revived', {})
    before = {p.name: p.read_bytes() for p in og_tmp.iterdir()}
    reason = base.existing_reason(path)
    assert (expected in reason if expected else reason == '')
    assert base.file_exists(path) is bool(expected)
    assert base.take_revived() == ([str(path)] if revived else [])
    assert {p.name: p.read_bytes() for p in og_tmp.iterdir()} == before
