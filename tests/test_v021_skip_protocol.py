"""New result explanations preserve the original three-argument messages and side-file accounting."""
import io

import pytest

from cozone.core.events import Emitter, parse_line
from cozone.engines.base import report_existing_skip


@pytest.mark.parametrize('side', [False, True])
def test_skip_explanation_keeps_legacy_message_and_side_scope(og_tmp, side):
    stream = io.StringIO()
    em = Emitter(stream)
    path = str(og_tmp / '20260103_123_1.jpg')
    target = em.side() if side else em
    report_existing_skip(target, path, '此前已删除，按删除记录跳过（当前位置需主动检查）')
    event = parse_line(stream.getvalue().strip())
    assert event['status'] == 'skip' and event['path'] == path and event['msg'] == '已存在'
    assert '删除记录' in event['skip_explanation']
    assert (event.get('listing') is False) is side
    assert em.skip == 1 and em.ok == em.fail == 0


def test_old_three_argument_adapter_keeps_the_same_message(og_tmp):
    class OldRecorder:
        def __init__(self):
            self.files = []
        def file(self, status, path, msg):
            self.files.append((status, path, msg))
    em = OldRecorder()
    path = og_tmp / 'missing.jpg'
    report_existing_skip(em, path, '删除记录')
    assert em.files == [('skip', str(path), '已存在')]


def test_plain_legacy_file_call_adds_no_optional_explanation(og_tmp):
    stream = io.StringIO()
    em = Emitter(stream)
    em.file('skip', str(og_tmp / 'legacy.jpg'), '已存在')
    assert 'skip_explanation' not in parse_line(stream.getvalue().strip())
    stream.seek(0)
    stream.truncate()
    report_existing_skip(em, str(og_tmp / 'normal-existing.jpg'), '已存在')
    assert 'skip_explanation' not in parse_line(stream.getvalue().strip())
