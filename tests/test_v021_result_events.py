"""Result history follows actual owned worker events, never an inferred last folder."""
import copy
import sys

import pytest

from cozone.core import scheduler as S
from cozone.core.models import TaskOptions, TaskSpec
from tests.test_v020_scheduler_control_progress import sched as _sched

sched = _sched


@pytest.fixture
def bt_open():
    """v0.44: the BT-parameter result contracts predate the retirement (magnet admission); the fake
    worker children never ask the gate. Opt the in-process gate back in for these cases."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(True)
    yield
    bt_policy.override_bt_enabled(None)


@pytest.mark.parametrize('dry_run,kind', [(False, 'file'), (True, 'file'), (True, 'folder')])
def test_result_mode_follows_actual_sent_options_even_when_current_options_change_after_feed(
        bt_open, sched, monkeypatch, og_tmp, dry_run, kind):
    script = '''import json,sys
from pathlib import Path
spec=json.loads(sys.stdin.buffer.readline())
path=Path(spec['out_dir'])/'mode-result.bin'
if not spec['options']['dry_run']:path.write_bytes(b'actual-normal-result')
event=({'t':'transfer','folder':str(path),'state':'finished','done':0,'total':0,'files':0}
       if KIND=='folder' else {'t':'file','status':'skip' if spec['options']['dry_run'] else 'ok','path':str(path)})
print('@@OG '+json.dumps(event),flush=True)
print('@@OG '+json.dumps({'t':'done','ok':0,'skip':0,'fail':0}),flush=True)
'''.replace('KIND', repr(kind))
    monkeypatch.setattr(S, 'worker_command', lambda: ([sys.executable, '-I', '-c', script], None))
    is_bt = kind == 'folder'
    task = sched.add(TaskSpec('magnet:?xt=urn:btih:' + 'c' * 40 if is_bt else 'https://example.test/mode',
                             'bt' if is_bt else 'sites', 'magnet' if is_bt else 'single', str(og_tmp),
                             options=TaskOptions(dry_run=dry_run)))
    feed, spawn, children = S.feed_spec, S.spawn_worker, []
    def changed_after_feed(process, outgoing):
        feed(process, outgoing)
        task.spec.options.dry_run = not dry_run
    def owned_spawn(job):
        process = spawn(job)
        children.append(process)
        return process
    monkeypatch.setattr(S, 'feed_spec', changed_after_feed)
    monkeypatch.setattr(S, 'spawn_worker', owned_spawn)
    task.status = S.RUNNING
    try:
        sched._run(task)
        assert bool(task.result_history.records) is (not dry_run)
        assert (og_tmp / 'mode-result.bin').exists() is (not dry_run)
        assert task.result_history.omitted == 0 and not task.result_history.unavailable
    finally:
        for process in children:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()


def test_real_file_events_survive_a_changed_output_root_and_state_roundtrip(sched, monkeypatch, og_tmp):
    script = '''import json,sys
from pathlib import Path
spec=json.load(sys.stdin)
root=Path(spec['out_dir'])
saved=root/'author-a'/'saved.bin'
saved.parent.mkdir()
saved.write_bytes(b'new-bytes')
existing=root/'author-b'/'existing.bin'
existing.parent.mkdir()
existing.write_bytes(b'old-bytes')
events=[{'t':'file','status':'ok','path':str(saved)},
 {'t':'file','status':'skip','path':str(existing)},
 {'t':'file','status':'skip','path':str(root/'deleted.bin'),'msg':'historical deletion'},
 {'t':'file','status':'fail','path':str(root/'failed'/'missing.bin'),'msg':'synthetic write failure'},
 {'t':'done','ok':1,'skip':2,'fail':1}]
for event in events: print('@@OG '+json.dumps(event),flush=True)
'''
    monkeypatch.setattr(S, 'worker_command', lambda: ([sys.executable, '-I', '-c', script], None))
    children = []
    spawn = S.spawn_worker

    def owned_spawn(job):
        process = spawn(job)
        children.append(process)
        return process

    monkeypatch.setattr(S, 'spawn_worker', owned_spawn)
    state = sched.add(TaskSpec('https://example.test/result-events', 'sites', 'single', str(og_tmp)))
    state.status = S.RUNNING
    try:
        sched._run(state)
        assert (state.ok, state.skip, state.fail) == (1, 2, 1)
        assert (og_tmp / 'author-a/saved.bin').read_bytes() == b'new-bytes'
        assert (og_tmp / 'author-b/existing.bin').read_bytes() == b'old-bytes'
        assert not (og_tmp / 'deleted.bin').exists() and not (og_tmp / 'failed/missing.bin').exists()
        history = getattr(state, 'result_history', None)
        assert history is not None, 'actual per-file results were discarded in favour of the last folder'
        assert [(r.kind, r.status, r.path, r.message) for r in history.records] == [
            ('file', 'ok', str(og_tmp / 'author-a/saved.bin'), ''),
            ('file', 'skip', str(og_tmp / 'author-b/existing.bin'), ''),
            ('file', 'skip', str(og_tmp / 'deleted.bin'), 'historical deletion'),
            ('file', 'fail', str(og_tmp / 'failed/missing.bin'), 'synthetic write failure')]
        assert len({r.attempt for r in history.records}) == 1 and history.records[0].attempt
        assert history.omitted == 0 and not history.unavailable
        state.spec.out_dir = str(og_tmp / 'new-default')
        restored = S.TaskState.from_dict(state.to_dict())
        assert restored.result_history == history
        assert not (og_tmp / 'new-default').exists()
    finally:
        for process in children:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()


@pytest.mark.parametrize('change', ['replacement', 'membership', 'spec', 'epoch', 'intent', 'url'])
def test_late_real_file_event_cannot_be_adopted_by_changed_task_identity(sched, monkeypatch, og_tmp, change):
    script = '''import json,sys
from pathlib import Path
spec=json.load(sys.stdin)
for name in ('first.bin','late.bin'):
 path=Path(spec['out_dir'])/name
 path.write_bytes(name.encode())
 print('@@OG '+json.dumps({'t':'file','status':'ok','path':str(path)}),flush=True)
print('@@OG '+json.dumps({'t':'done','ok':2,'skip':0,'fail':0}),flush=True)
'''
    monkeypatch.setattr(S, 'worker_command', lambda: ([sys.executable, '-I', '-c', script], None))
    state = sched.add(TaskSpec('https://example.test/late-result', 'sites', 'single', str(og_tmp)))
    state.status = S.RUNNING
    events = S.iter_events
    replacement = []

    def change_before_second(process):
        count = 0
        for event in events(process):
            if event.get('t') == 'file':
                count += 1
                if count == 2:
                    if change == 'replacement':
                        new = S.TaskState(copy.deepcopy(state.spec))
                        sched.tasks[state.id] = new
                        replacement.append(new)
                    elif change == 'membership':
                        sched.tasks.pop(state.id)
                        sched.tasks[state.id] = state
                    elif change == 'spec':
                        state.spec = copy.deepcopy(state.spec)
                    elif change == 'epoch':
                        state._attempt_epoch = getattr(state, '_attempt_epoch', 0) + 1
                    elif change == 'intent':
                        state._input_intent_id = 'new-input-owner'
                    else:
                        state.spec.url = 'https://example.test/changed-url'
            yield event

    monkeypatch.setattr(S, 'iter_events', change_before_second)
    sched._run(state)
    assert (og_tmp / 'first.bin').read_bytes() == b'first.bin'
    assert (og_tmp / 'late.bin').read_bytes() == b'late.bin'
    assert [r.path for r in state.result_history.records] == [str(og_tmp / 'first.bin')]
    if replacement:
        assert not replacement[0].result_history.records and replacement[0].ok == 0


@pytest.mark.parametrize('mode', ['dry_run', 'bt_folder'])
def test_planned_files_and_bt_reported_directories_are_not_saved_file_proof(bt_open, sched, monkeypatch, og_tmp, mode):
    script = '''import json,sys
from pathlib import Path
spec=json.loads(sys.stdin.buffer.readline())
path=Path(spec['out_dir'])/'reported-only'
events=[]
if MODE == 'dry_run':
 events.append({'t':'file','status':'ok','path':str(path),'dry_run':True})
else:
 for state in ('metadata','checking','finished'):
  events.append({'t':'transfer','name':'test','folder':str(path),'state':state,'done':0,'total':0,'files':3})
events.append({'t':'done','ok':0,'skip':0,'fail':0})
for event in events: print('@@OG '+json.dumps(event),flush=True)
'''.replace('MODE', repr(mode))
    monkeypatch.setattr(S, 'worker_command', lambda: ([sys.executable, '-I', '-c', script], None))
    children, spawn = [], S.spawn_worker

    def owned_spawn(job):
        process = spawn(job)
        children.append(process)
        return process

    monkeypatch.setattr(S, 'spawn_worker', owned_spawn)
    is_bt = mode == 'bt_folder'
    url = 'magnet:?xt=urn:btih:' + 'a' * 40 if is_bt else 'https://example.test/dry-result'
    state = sched.add(TaskSpec(url, 'bt' if is_bt else 'sites', 'magnet' if is_bt else 'single', str(og_tmp)))
    state.status = S.RUNNING
    try:
        sched._run(state)
        assert not (og_tmp / 'reported-only').exists()
        if is_bt:
            assert [(r.kind, r.status, r.path) for r in state.result_history.records] == [
                ('folder', 'reported', str(og_tmp / 'reported-only'))]
        else:
            assert not state.result_history.records
        assert state.result_history.omitted == 0 and not state.result_history.unavailable
    finally:
        for process in children:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()
