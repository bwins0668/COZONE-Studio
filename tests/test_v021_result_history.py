"""Optional persisted result records preserve facts without requiring a disk lookup."""
import json

import pytest

from cozone.core.models import TaskSpec
from cozone.core import scheduler as S
from cozone.core.task_state import TaskState
from cozone.core.task_results import MAX_RESULT_BYTES, MAX_RESULT_RECORDS, ResultHistory
from tests.test_v020_scheduler_control_progress import sched as _sched

sched = _sched


def test_optional_result_history_roundtrips_existing_task_data(og_tmp):
    state = TaskState(TaskSpec('https://example.test/saved-history', 'sites', 'single', str(og_tmp)))
    legacy = state.to_dict()
    assert 'result_history' not in legacy
    assert TaskState.from_dict(legacy).to_dict() == legacy
    history = {'version': 1, 'omitted': 0, 'records': [
        {'kind': 'file', 'status': 'ok', 'path': str(og_tmp / 'actual.bin'),
         'message': '', 'attempt': 'saved-attempt', 'at': 1000.0}]}
    data = dict(legacy, result_history=history)
    restored = TaskState.from_dict(data)
    assert restored.to_dict().get('result_history') == history, 'restart silently lost the recorded result'
    assert not (og_tmp / 'actual.bin').exists()  # loading history does not create or certify a file


def packed(history):
    return json.dumps(history.to_value(), ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def test_many_unicode_events_keep_recent_facts_with_an_explicit_coverage_bound(og_tmp):
    history = ResultHistory()
    for index in range(500):
        history = history.append_event(kind='file', status='ok', path=str(og_tmp / ('中' * 200 + str(index))),
                                       message='说明' * 200, attempt='one-attempt', at=float(index))
        assert len(history.records) <= MAX_RESULT_RECORDS and len(packed(history)) <= MAX_RESULT_BYTES
    assert len(history.records) + history.omitted == 500 and history.records[-1].path.endswith('499')
    assert history.records[-1].message_clipped and not history.unavailable
    restored = ResultHistory.from_value(json.loads(packed(history)))
    assert restored == history
    assert not list(og_tmp.iterdir())  # event history does not create or stat its reported paths


def test_invalid_event_cannot_push_an_exactly_full_history_past_its_byte_budget(og_tmp):
    fields = dict(kind='file', status='ok', message='', attempt='a', at=1.0)
    path = str(og_tmp / 'x')
    first = ResultHistory().append_event(path=path, **fields)
    full = ResultHistory().append_event(path=path + 'x' * (MAX_RESULT_BYTES - len(packed(first))), **fields)
    assert len(packed(full)) == MAX_RESULT_BYTES
    changed = full.append_event(path='relative-path', **fields)
    assert changed.unavailable and changed.omitted >= 1
    assert len(packed(changed)) <= MAX_RESULT_BYTES


def test_corrupt_result_timestamp_keeps_the_task_loadable_and_marks_coverage_unknown(og_tmp):
    state = TaskState(TaskSpec('https://example.test/corrupt-result', 'sites', 'single', str(og_tmp)))
    raw = state.to_dict()
    raw['result_history'] = {'version': 1, 'omitted': 0, 'records': [
        {'kind': 'file', 'status': 'ok', 'path': str(og_tmp / 'x'), 'message': '',
         'attempt': 'old', 'at': 10 ** 400}]}
    restored = TaskState.from_dict(raw)
    assert restored.spec.url == state.spec.url and restored.status == state.status
    assert restored.result_history.unavailable and restored.result_history.omitted == 1
    assert not restored.result_history.records


def test_queue_snapshot_caps_result_payloads_and_preserves_live_history_and_task_order(sched, og_tmp):
    states = []
    for index in range(300):
        state = sched.add(TaskSpec(f'https://example.test/snapshot/{index}', 'sites', 'single', str(og_tmp)))
        state.status = S.DONE
        state.priority = S.PRIORITY_BULK if index >= 150 else S.PRIORITY_NORMAL
        state.result_history = ResultHistory().append_event(kind='file', status='ok',
            path=str(og_tmp / ('x' * 7600 + str(index))), message='', attempt=f'a-{index}', at=float(index))
        assert len(state.result_history.records) == 1
        states.append(state)
    snapshot = sched.snapshot()
    payload_bytes = sum(len(json.dumps(d['result_history'], ensure_ascii=False).encode('utf-8'))
                        for d in snapshot if 'result_history' in d)
    assert payload_bytes <= 1024 * 1024, 'optional result data made a periodic queue save grow without a total budget'
    assert [d['spec']['id'] for d in snapshot] == [s.id for s in states]
    assert all(len(s.result_history.records) == 1 and s.result_history.omitted == 0 for s in states)
    assert snapshot[149].get('result_history', {}).get('records'), 'newest manual history lost to newer bulk rows'
    assert not any(d.get('result_history', {}).get('records') for d in snapshot[150:])


def test_exhausted_persistence_budget_does_not_serialize_retained_paths(monkeypatch, og_tmp):
    history = ResultHistory().append_event(kind='file', status='ok', path=str(og_tmp / 'retained'),
                                           message='', attempt='old', at=1.0)
    monkeypatch.setattr(type(history.records[0]), 'to_value',
                        lambda self: pytest.fail('an exhausted save budget still traversed retained file data'))
    assert history.bounded_persistence(0) == (None, 0)
