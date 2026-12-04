"""Owned real OS processes at startup/output failures, with no platform or account access."""
import subprocess
import sys
import threading
import gc
import weakref

import pytest

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from tests.test_v020_scheduler_control_progress import sched as _sched

sched = _sched


def test_completed_history_releases_owned_processes_and_pipes(sched, monkeypatch, og_tmp):
    """Keeping finished rows must not keep each child's OS handle and stdout alive."""
    script = '''import json,sys
from pathlib import Path
spec=json.load(sys.stdin)
path=Path(spec['out_dir']) / (spec['id'] + '.bin')
path.write_bytes(b'x')
for event in ({'t':'file','status':'ok','path':str(path)}, {'t':'done','ok':1,'skip':0,'fail':0}):
 print('@@OG '+json.dumps(event), flush=True)
'''
    monkeypatch.setattr(S, 'worker_command', lambda: ([sys.executable, '-I', '-c', script], None))
    spawn = S.spawn_worker
    processes, outputs = [], []

    def tracked_spawn(job):
        process = spawn(job)
        processes.append(weakref.ref(process))
        outputs.append(weakref.ref(process.stdout))
        return process

    monkeypatch.setattr(S, 'spawn_worker', tracked_spawn)
    try:
        for index in range(8):
            state = sched.add(TaskSpec(f'https://example.test/owned-history/{index}',
                                       'sites', 'single', str(og_tmp)))
            state.status = S.RUNNING
            sched._run(state)
            assert state.status == S.DONE and state.ok == 1 and state.proc is None
            assert (og_tmp / (state.id + '.bin')).read_bytes() == b'x'
        assert len(sched.tasks) == 8  # retain the actual history, not just detached records
        gc.collect()
        assert all(reference() is None for reference in processes), 'finished history retained child processes'
        assert all(reference() is None for reference in outputs), 'finished history retained stdout pipes'
    finally:
        for reference in processes:
            process = reference()
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
                for pipe in (process.stdin, process.stdout, process.stderr):
                    if pipe is not None:
                        pipe.close()


@pytest.mark.parametrize('edge', ['popen_return', 'output_error'])
def test_controlled_stop_confirms_real_exit_even_when_startup_or_output_fails(sched, monkeypatch, og_tmp, edge):
    entered, proceed = threading.Event(), threading.Event()
    children = []
    def spawn(job):
        process = subprocess.Popen([sys.executable, '-I', '-c',
            'import sys,time; sys.stdin.buffer.read(); time.sleep(30)'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        children.append(process)
        if edge == 'popen_return':
            entered.set()
            assert proceed.wait(3)
        return process
    def output(process):
        entered.set()
        assert proceed.wait(3)
        raise OSError('synthetic output reader failure')
        yield  # pragma: no cover
    monkeypatch.setattr(S, 'spawn_worker', spawn)
    if edge == 'output_error':
        monkeypatch.setattr(S, 'iter_events', output)
    state = sched.add(TaskSpec('https://example.test/owned-process', 'sites', 'single', str(og_tmp)))
    state.status = S.RUNNING
    plan = sched.prepare_control('pause', sched.capture_control_refs([state.id]))
    thread = threading.Thread(target=sched._run, args=(state,))
    thread.start()
    try:
        assert entered.wait(3)
        assert children[0].poll() is None
        accepted = sched.apply_control(plan)
        assert accepted.items[0].outcome == 'requested'
        if edge == 'popen_return':
            assert state.proc is None and not sched.poll_control(plan.operation_id).progress[0].process_exited
        proceed.set()
        thread.join(5)
        assert not thread.is_alive()
        assert children[0].wait(timeout=2) is not None
        progress = sched.poll_control(plan.operation_id).progress[0]
        assert progress.process_exited and progress.phase == 'settled'
        assert progress.exit_code == children[0].returncode and progress.force_attempted
        assert not progress.stopped_event and state.status == S.PAUSED
        assert sched.poll_control(plan.operation_id).result is accepted
    finally:
        proceed.set()
        for process in children:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            for pipe in (process.stdin, process.stdout):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
        thread.join(5)
        assert not thread.is_alive()
