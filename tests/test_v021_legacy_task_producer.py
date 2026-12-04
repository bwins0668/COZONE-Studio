"""Projection counterexamples only; these are not actual rollback evidence.

Never import a product GUI, create a worker or invoke an old application here.
The independent v0.21 -> actual old reader -> v0.21 E2E remains separate work.
"""
import copy
import hashlib
import json
from pathlib import Path
import tempfile

import pytest

from tests.tools.v021_legacy_task_producer import install_legacy_task_snapshot, project_legacy_task_snapshot


@pytest.fixture
def capture_root():
    # xdist's controller-created tmp_path may precede a worker's isolated TEMP.
    # Keep the producer's ownership guard intact by creating evidence below the
    # current process's actual temporary root.
    with tempfile.TemporaryDirectory(prefix="legacy-capture-") as directory:
        yield Path(directory)


def old_row():
    return {
        'spec': {'id': 'original-task', 'url': 'https://example.test/User?Token=AbC',
                 'platform': 'sites', 'kind': 'profile', 'out_dir': 'C:\\own-temp\\downloads',
                 'options': {'images': True, 'videos': False, 'max_items': None, 'captions': False}},
        'status': 'done', 'total': 3, 'ok': 1, 'skip': 2, 'fail': 0,
        'folder': 'C:\\own-temp\\downloads\\author', 'started': 1000.0, 'ended': 1001.0,
        'message': 'original core message', 'retries': 0, 'priority': 0, 'order': 1,
    }


def history():
    return {'version': 1, 'omitted': 0, 'records': [
        {'kind': 'file', 'status': 'skip', 'path': 'C:\\own-temp\\downloads\\author\\saved.jpg',
         'message': '此前已删除，按删除记录跳过（当前位置需主动检查）', 'attempt': 'original-attempt', 'at': 1000.0}]}


def current_row():
    return {**old_row(), 'result_history': history()}


def test_absent_extension_and_valid_extension_keep_exact_original_core_and_raw_input():
    legacy, current = [old_row()], [current_row()]
    before = copy.deepcopy(current)
    assert project_legacy_task_snapshot(legacy) == legacy
    projected = project_legacy_task_snapshot(current)
    assert projected == legacy and current == before
    projected[0]['spec']['options']['images'] = False
    assert current[0]['spec']['options']['images'] is True


@pytest.mark.parametrize('change', ['unknown_core_key', 'bool_counter', 'url', 'options', 'message', 'status'])
def test_unrelated_core_changes_remain_visible_to_unchanged_equality_oracle(change):
    current = current_row()
    if change == 'unknown_core_key':
        current['unexpected_other_extension'] = {'kept': True}
    elif change == 'bool_counter':
        current['ok'] = True  # bool == 1 must not make the adapter discard this distinct JSON type.
    elif change == 'url':
        current['spec']['url'] += '/different'
    elif change == 'options':
        current['spec']['options']['videos'] = True
    else:
        current[change] = 'different'
    before = copy.deepcopy(current)
    projected = project_legacy_task_snapshot([current])[0]
    assert current == before and 'result_history' not in projected
    want = copy.deepcopy(current)
    del want['result_history']
    assert json.dumps(projected, sort_keys=True, ensure_ascii=False) == json.dumps(want, sort_keys=True, ensure_ascii=False)
    # JSON spelling also exposes bool-vs-int, which Python's bare dictionary == would conflate.
    assert json.dumps(projected, sort_keys=True) != json.dumps(old_row(), sort_keys=True)
    if change == 'bool_counter':
        assert projected['ok'] is True


@pytest.mark.parametrize('change', [
    'null', 'unknown_history_key', 'unknown_record_key', 'bool_version', 'bool_omitted', 'negative_omitted',
    'large_omitted', 'bad_unavailable', 'redundant_unavailable', 'bool_time', 'integer_time', 'relative_path',
    'bad_status', 'clipped_message', 'record_cap', 'byte_cap',
])
def test_invalid_or_noncanonical_history_cannot_be_silently_dropped(change):
    row = current_row()
    value = row['result_history']
    if change == 'null':
        row['result_history'] = None
    elif change == 'unknown_history_key':
        value['future_field'] = True
    elif change == 'unknown_record_key':
        value['records'][0]['future_field'] = True
    elif change == 'bool_version':
        value['version'] = True
    elif change == 'bool_omitted':
        value['omitted'] = False
    elif change == 'negative_omitted':
        value['omitted'] = -1
    elif change == 'large_omitted':
        value['omitted'] = 1 << 63
    elif change == 'bad_unavailable':
        value['unavailable'] = 1
    elif change == 'redundant_unavailable':
        value['unavailable'] = False  # Exact roundtrip must not silently omit even a redundant flag.
    elif change == 'bool_time':
        value['records'][0]['at'] = True
    elif change == 'integer_time':
        value['records'][0]['at'] = 1000  # Parsed records canonicalize to float: require exact producer form.
    elif change == 'relative_path':
        value['records'][0]['path'] = 'relative.jpg'
    elif change == 'bad_status':
        value['records'][0]['status'] = 'invented'
    elif change == 'clipped_message':
        value['records'][0]['message'] = '长' * 257
    elif change == 'record_cap':
        value['records'] = [copy.deepcopy(value['records'][0]) for _ in range(33)]
    else:
        value['records'][0]['path'] += 'x' * 500
        value['records'] = [copy.deepcopy(value['records'][0]) for _ in range(20)]
    before = copy.deepcopy(row)
    with pytest.raises(ValueError):
        project_legacy_task_snapshot([row])
    assert row == before


def test_all_rows_are_validated_before_any_projection_is_returned():
    first, bad = current_row(), current_row()
    bad['result_history']['omitted'] = True
    raw = [first, bad]
    before = copy.deepcopy(raw)
    with pytest.raises(ValueError):
        project_legacy_task_snapshot(raw)
    assert raw == before and 'result_history' in raw[0]


def test_canonical_history_at_both_declared_bounds_is_accepted():
    row = current_row()
    record = row['result_history']['records'][0]
    record.update(path='C:\\x', message='', attempt='a', at=1.0)
    row['result_history']['records'] = [copy.deepcopy(record) for _ in range(32)]
    assert project_legacy_task_snapshot([row]) == [old_row()]
    row = current_row()
    value = row['result_history']
    size = len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
    value['records'][0]['path'] += 'x' * (8192 - size)
    assert len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) == 8192
    assert project_legacy_task_snapshot([row]) == [old_row()]


def test_instance_wrapper_captures_two_ordered_pairs_without_global_or_raw_mutation(capture_root):
    tmp_path = capture_root
    class Scheduler:
        def __init__(self):
            self.raw = [current_row()]
        def snapshot(self):
            return self.raw
    first, other = Scheduler(), Scheduler()
    original_class_method = Scheduler.snapshot
    raw_before = copy.deepcopy(first.raw)
    wrapper = install_legacy_task_snapshot(first, tmp_path / 'captures')
    assert Scheduler.snapshot is original_class_method and other.snapshot.__func__ is original_class_method
    assert 'result_history' in other.snapshot()[0]
    for sequence in (1, 2):
        assert first.snapshot() == [old_row()]
        path = wrapper.capture_dir / f'snapshot-{sequence:06d}.manifest.json'
        evidence = json.loads(path.read_text('utf-8'))
        assert evidence['sequence'] == sequence and evidence['removed_from_row_indexes'] == [0]
        assert evidence['real_rollback_executed_by_adapter'] is False
        for key, expected in [('raw', raw_before), ('projected', [old_row()])]:
            record = evidence[key]
            payload = path.parent.joinpath(f'snapshot-{sequence:06d}.' + ('raw' if key == 'raw' else 'legacy') + '.json').read_bytes()
            assert record['bytes'] == len(payload) and record['sha256'] == hashlib.sha256(payload).hexdigest()
            assert json.loads(payload) == expected
    assert first.raw == raw_before
    assert len(list(wrapper.capture_dir.iterdir())) == 6
    with pytest.raises(ValueError):
        install_legacy_task_snapshot(first, tmp_path / 'not-created')
    assert not (tmp_path / 'not-created').exists()


def test_invalid_history_does_not_produce_a_completed_capture(capture_root):
    tmp_path = capture_root
    class Scheduler:
        def snapshot(self):
            row = current_row()
            row['result_history']['extra'] = 'must not disappear'
            return [row]
    scheduler = Scheduler()
    wrapper = install_legacy_task_snapshot(scheduler, tmp_path / 'captures')
    with pytest.raises(ValueError):
        scheduler.snapshot()
    assert list(wrapper.capture_dir.iterdir()) == []


def test_existing_capture_directory_is_never_reused_or_overwritten(capture_root):
    tmp_path = capture_root
    class Scheduler:
        def snapshot(self):
            return []
    scheduler = Scheduler()
    capture = tmp_path / 'existing'
    capture.mkdir()
    sentinel = capture / 'owned.txt'
    sentinel.write_bytes(b'keep this evidence')
    with pytest.raises(FileExistsError):
        install_legacy_task_snapshot(scheduler, capture)
    assert sentinel.read_bytes() == b'keep this evidence'
    assert scheduler.snapshot.__func__ is Scheduler.snapshot
