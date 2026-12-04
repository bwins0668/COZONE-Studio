"""Reveal transport ownership using only fake child processes; never invoke the native Shell."""
from pathlib import Path
import os
import sys
import threading
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from cozone.gui import path_preview_controller as transport
from cozone.gui import result_reveal_controller as RC
from tests import qt_helpers


@pytest.fixture(scope='module', autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def pump(condition, seconds=3):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        QApplication.processEvents()
        if condition():
            return True
        time.sleep(.005)
    return bool(condition())


@pytest.fixture
def helper(og_tmp):
    script = og_tmp / 'reveal-fake.py'
    script.write_text('''import sys,time,json
from dataclasses import replace
sys.path.insert(0,sys.argv[1])
from cozone.core.result_reveal import RevealRequest,RevealResponse,MAX_WIRE_BYTES
r=RevealRequest.from_bytes(sys.stdin.buffer.read(MAX_WIRE_BYTES+1))
if 'slow' in r.path: time.sleep(20)
if 'oversized' in r.path:
 sys.stdout.buffer.write(b'x'*(MAX_WIRE_BYTES+100))
else:
 if 'wrong_id' in r.path: r=replace(r,request_id='different-request')
 if 'wrong_generation' in r.path: r=replace(r,generation=r.generation+1)
 if 'wrong_path' in r.path: r=replace(r,path=r.path+'-other')
 if 'wrong_kind' in r.path: r=replace(r,kind='folder' if r.kind=='file' else 'file')
 out=RevealResponse(r.request_id,r.generation,r.path,r.kind,state='requested',reason='native_request')
 if 'forged' in r.path:
  value=json.loads(out.to_bytes());value['state']='opened'
  sys.stdout.buffer.write(json.dumps(value).encode())
 else: sys.stdout.buffer.write(out.to_bytes())
sys.stdout.buffer.flush()
''', 'utf-8')
    return lambda: [sys.executable, '-I', '-B', '-X', 'utf8', str(script), str(Path(__file__).parents[1])]


@pytest.fixture
def controllers():
    made = []
    def create(**kwargs):
        controller = RC.ResultRevealController(**kwargs)
        made.append(controller)
        return controller
    yield create
    for controller in made:
        controller.close()
    assert pump(lambda: all(not c.statistics()['thread_alive'] for c in made))
    assert all(c.statistics()['active'] == 0 for c in made)
    for controller in made:
        controller.deleteLater()
    qt_helpers.flush_deferred_deletes()


def test_default_and_unsupported_requests_do_not_spawn_stat_or_reveal(controllers, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError('displaying a recorded path attempted native or filesystem work')
    controller = controllers(command_factory=forbidden)
    assert controller._timer.timerType() == Qt.PreciseTimer
    received = []
    controller.result_ready.connect(received.append)
    with monkeypatch.context() as patch:
        patch.setattr(os, 'stat', forbidden)
        controller.request('\\\\synthetic-server\\share\\recorded.bin')
        assert pump(lambda: len(received) == 1)
        assert received[-1].state == 'unchecked'
        for path in ('relative', 'C:relative', 'C:\\x:stream', '\\\\?\\GLOBALROOT\\x'):
            generation = controller.request(path, reveal=True)
            assert pump(lambda: received[-1].generation == generation and received[-1].state == 'unsupported')
    assert controller.statistics()['started'] == 0 and not controller.statistics()['thread_alive']


def test_explicit_request_uses_fake_child_off_gui_thread_and_reports_only_requested(
        controllers, helper, monkeypatch):
    real_spawn, spawned = transport.subprocess.Popen, []
    def spawn(*args, **kwargs):
        assert threading.current_thread() is not threading.main_thread()
        process = real_spawn(*args, **kwargs)
        spawned.append(process)
        return process
    monkeypatch.setattr(transport.subprocess, 'Popen', spawn)
    controller = controllers(command_factory=helper)
    received = []
    controller.result_ready.connect(received.append)
    generation = controller.request('C:\\fake-request.bin', reveal=True)
    assert pump(lambda: any(r.state == 'requested' for r in received))
    assert received[-1].generation == generation and received[-1].path == 'C:\\fake-request.bin'
    assert all(r.state != 'opened' for r in received)
    assert spawned and pump(lambda: controller.statistics()['active'] == 0)


def test_deadline_reaps_original_fake_child_without_claiming_native_success(controllers, helper):
    controller = controllers(command_factory=helper, deadline=.15)
    received = []
    controller.result_ready.connect(received.append)
    controller.request('C:\\slow', reveal=True)
    assert pump(lambda: controller.statistics()['active'] == 1)
    assert pump(lambda: any(r.state == 'timeout' for r in received))
    assert not any(r.state == 'requested' for r in received)
    assert pump(lambda: controller.statistics()['active'] == 0 and controller.statistics()['terminated'] == 1)


def test_cancel_and_many_changes_drop_old_results_and_keep_one_latest_pending(controllers, helper):
    controller = controllers(command_factory=helper)
    received = []
    controller.result_ready.connect(received.append)
    controller.request('C:\\slow', reveal=True)
    assert pump(lambda: controller.statistics()['active'] == 1)
    received.clear()
    controller.cancel()
    assert pump(lambda: controller.statistics()['active'] == 0)
    QApplication.processEvents()
    assert not received
    for index in range(60):
        controller.request(f'C:\\fast-{index}', reveal=True)
        assert controller.statistics()['pending'] <= 1
    assert pump(lambda: any(r.state == 'requested' for r in received))
    assert all(r.path == 'C:\\fast-59' and r.generation == controller.generation for r in received)
    assert controller.statistics()['max_active'] == 1


@pytest.mark.parametrize('name,reason', [
    ('oversized', 'response_too_large'), ('wrong_id', 'stale_or_invalid_response'),
    ('wrong_generation', 'stale_or_invalid_response'), ('wrong_path', 'stale_or_invalid_response'),
    ('wrong_kind', 'stale_or_invalid_response'), ('forged', 'helper_failed')])
def test_untrusted_reply_cannot_claim_a_requested_native_action(controllers, helper, name, reason):
    controller = controllers(command_factory=helper)
    received = []
    controller.result_ready.connect(received.append)
    controller.request('C:\\' + name, reveal=True)
    assert pump(lambda: any(r.state == 'error' for r in received))
    assert received[-1].reason == reason and not any(r.state == 'requested' for r in received)


def test_job_assignment_failure_reaps_child_and_allows_a_fresh_request(controllers, helper):
    assigned = []
    def assign(process):
        assert threading.current_thread() is not threading.main_thread()
        assigned.append(process)
        if len(assigned) == 1:
            raise OSError('synthetic job assignment failure')
        return True
    controller = controllers(command_factory=helper, assign_job=assign)
    received = []
    controller.result_ready.connect(received.append)
    controller.request('C:\\fast-first', reveal=True)
    assert pump(lambda: any(r.state == 'error' for r in received))
    assert assigned[0].poll() is not None and controller.statistics()['active'] == 0
    received.clear()
    controller.request('C:\\fast-second', reveal=True)
    assert pump(lambda: any(r.state == 'requested' for r in received))
    assert len(assigned) == 2 and controller.statistics()['max_active'] == 1


@pytest.mark.parametrize('action', ['close', 'deadline'])
def test_blocked_popen_keeps_original_handle_owned_and_never_blocks_gui(
        controllers, helper, monkeypatch, action):
    real_spawn = transport.subprocess.Popen
    entered, proceed = threading.Event(), threading.Event()
    children = []
    def delayed_spawn(*args, **kwargs):
        process = real_spawn(*args, **kwargs)
        children.append(process)
        entered.set()
        assert proceed.wait(3)
        return process
    monkeypatch.setattr(transport.subprocess, 'Popen', delayed_spawn)
    controller = controllers(command_factory=helper, deadline=.1)
    received = []
    controller.result_ready.connect(received.append)
    controller.request('C:\\slow', reveal=True)
    try:
        assert pump(entered.is_set) and children[0].poll() is None
        if action == 'close':
            received.clear()
            started = time.perf_counter()
            controller.close()
            assert time.perf_counter() - started < .1
        else:
            assert pump(lambda: any(r.state == 'timeout' for r in received), seconds=.6)
            assert children[0].poll() is None  # UI timeout does not claim process cleanup already finished.
            assert not any(r.state == 'requested' for r in received)
        proceed.set()
        if action == 'deadline':
            assert pump(lambda: controller.statistics()['active'] == 0 and children[0].poll() is not None)
            QApplication.processEvents()
            assert received[-1].state == 'timeout'
            controller.close()
        assert pump(lambda: not controller.statistics()['thread_alive'])
        assert controller.statistics()['active'] == 0 and children[0].poll() is not None
        if action == 'close':
            assert not received
    finally:
        proceed.set()
        controller.close()
        assert pump(lambda: not controller.statistics()['thread_alive'])
        for process in children:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)


def test_invalid_request_does_not_replace_current_request_and_closed_controller_rejects(controllers, helper):
    controller = controllers(command_factory=helper)
    generation = controller.request('C:\\slow', reveal=True)
    request = controller._request
    with pytest.raises((ValueError, UnicodeError)):
        controller.request('C:\\invalid', reveal=1)
    assert controller.generation == generation and controller._request is request
    controller.close()
    with pytest.raises(RuntimeError, match='closed'):
        controller.request('C:\\anything', reveal=True)


def test_helper_command_uses_dedicated_isolated_entry(monkeypatch):
    monkeypatch.setattr(RC.sys, 'frozen', False, raising=False)
    command = RC.helper_command()
    assert command[:5] == [sys.executable, '-I', '-B', '-X', 'utf8']
    assert Path(command[-1]).name == 'result_reveal_worker.py'
    monkeypatch.setattr(RC.sys, 'frozen', True)
    assert RC.helper_command() == [sys.executable, '--result-reveal-helper']
