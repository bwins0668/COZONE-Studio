"""Confirmed moves update only pre-captured facts belonging to the original task scope."""
import copy
import json
from dataclasses import replace
from pathlib import Path

import pytest

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.task_results import MAX_RESULT_BYTES, ResultHistory, ResultRecord
from cozone.core.task_state import TaskState
from tests.test_v020_scheduler_control_progress import sched as _sched

sched = _sched


def state_with_history(sched, root):
    state = sched.add(TaskSpec('https://example.test/move', 'sites', 'single', str(root)))
    state.status = S.DONE
    state.result_history = ResultHistory().append_event(kind='file', status='ok', path=str(root / 'author/saved.jpg'),
                                                       message='original fact', attempt='move-attempt', at=1000.)
    return state


def test_confirmed_move_preserves_original_fact_roundtrip_and_does_not_adopt_late_equal_event(sched, og_tmp):
    state = state_with_history(sched, og_tmp)
    original = state.result_history.records[0]
    contents_before = set(og_tmp.iterdir())
    notifications = []
    def changed(task):
        assert task is state and not sched._lock._is_owned()
        notifications.append(task.result_history)
    sched.on_change = changed
    commit = sched.prepare_result_relocation(str(og_tmp / 'author'), str(og_tmp / 'renamed'))
    assert state.result_history.records[0] is original and set(og_tmp.iterdir()) == contents_before
    # Structurally equal, but received after planning: it cannot be part of the confirmed rename.
    late = replace(original)
    state.result_history = ResultHistory((original, late))
    assert commit() == 1
    moved, untouched = state.result_history.records
    assert moved.path == str(og_tmp / 'renamed/saved.jpg') and moved.original_path == original.path
    assert untouched is late and moved.at == original.at and moved.attempt == original.attempt
    assert commit() == 0  # Applying an old plan twice must not touch another event.
    assert notifications == [state.result_history]
    assert TaskState.from_dict(state.to_dict()).result_history == state.result_history
    next_move = sched.prepare_result_relocation(str(og_tmp / 'renamed'), str(og_tmp / 'again'))
    assert next_move() == 1
    assert state.result_history.records[0].original_path == original.path
    assert set(og_tmp.iterdir()) == contents_before  # The mapping creates no filesystem paths.


@pytest.mark.parametrize('change', ['replacement', 'membership', 'spec', 'epoch', 'intent', 'url'])
def test_old_plan_rejects_a_changed_owner_before_commit(sched, og_tmp, change):
    state = state_with_history(sched, og_tmp)
    before = state.result_history
    commit = sched.prepare_result_relocation(str(og_tmp / 'author'), str(og_tmp / 'renamed'))
    if change == 'replacement':
        sched.tasks[state.id] = copy.deepcopy(state)
    elif change == 'membership':
        sched.tasks.pop(state.id)
        sched.tasks[state.id] = state
    elif change == 'spec':
        state.spec = copy.deepcopy(state.spec)
    elif change == 'epoch':
        state._attempt_epoch = getattr(state, '_attempt_epoch', 0) + 1
    elif change == 'intent':
        state._input_intent_id = 'new-input'
    else:
        state.spec.url += '/other'
    assert commit() == 0 and state.result_history is before
    assert sched.tasks[state.id].result_history == before


def test_move_uses_component_boundary_and_retains_coverage_metadata(sched, og_tmp):
    state = state_with_history(sched, og_tmp)
    before = state.result_history.records[0]
    sibling = replace(before, path=str(og_tmp / 'author-other/saved.jpg'))
    folder = replace(before, kind='folder', status='reported', path=str(og_tmp / 'author'))
    state.result_history = ResultHistory((before, sibling, folder), omitted=12, unavailable=True)
    commit = sched.prepare_result_relocation(str(og_tmp / 'author'), str(og_tmp / 'renamed'))
    assert commit() == 2
    assert state.result_history.records[1] is sibling
    assert Path(state.result_history.records[2].path) == og_tmp / 'renamed'
    assert state.result_history.omitted == 12 and state.result_history.unavailable


@pytest.mark.parametrize('invalid', [None, True, 7, 'relative/path', 'C:\\bad\0path'])
def test_invalid_saved_original_path_is_not_an_openable_record(og_tmp, invalid):
    value = dict(kind='file', status='ok', path=str(og_tmp / 'saved.jpg'), message='', attempt='one', at=1000.,
                 original_path=invalid)
    assert ResultRecord.from_value(value) is None


def test_original_and_updated_paths_share_the_existing_history_byte_budget(sched, og_tmp):
    state = state_with_history(sched, og_tmp)
    state.result_history = ResultHistory().append_event(kind='file', status='ok',
        path=str(og_tmp / 'author' / ('中' * 1500)), message='', attempt='long-path-metadata', at=1000.)
    count_before = state.result_history.omitted
    commit = sched.prepare_result_relocation(str(og_tmp / 'author'), str(og_tmp / 'renamed'))
    assert commit() == 1
    assert len(json.dumps(state.result_history.to_value(), ensure_ascii=False,
                          separators=(',', ':')).encode('utf-8')) <= MAX_RESULT_BYTES
    assert state.result_history.omitted > count_before  # A doubled long path cannot silently exceed 8 KiB.
