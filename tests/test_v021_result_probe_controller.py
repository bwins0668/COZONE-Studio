"""Real helper liveness, latest-only delivery and responsive Qt cancellation for result-path checks."""
from pathlib import Path
import os
import sys
import threading
import time

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from cozone.gui import path_preview_controller as transport
from cozone.gui.result_probe_controller import ResultProbeController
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
    script = og_tmp / 'result-fake.py'
    script.write_text('''import sys,time,json
from dataclasses import replace
sys.path.insert(0,sys.argv[1])
from cozone.core.result_probe import ResultProbeRequest,ResultProbeResponse,MAX_WIRE_BYTES
r=ResultProbeRequest.from_bytes(sys.stdin.buffer.read(MAX_WIRE_BYTES+1))
if 'slow' in r.path: time.sleep(20)
if 'oversized' in r.path:
 sys.stdout.buffer.write(b'x'*(MAX_WIRE_BYTES+100))
else:
 if 'wrong_path' in r.path: r=replace(r,path=r.path+'-other')
 if 'wrong_kind' in r.path: r=replace(r,kind='folder' if r.kind=='file' else 'file')
 out=ResultProbeResponse(r.request_id,r.generation,r.path,r.kind,state='present',reason='path_metadata',
  actual_kind=r.kind,checked_at=1.0,size=0 if r.kind=='file' else None,mtime=1.0)
 if 'forged' in r.path:
  value=json.loads(out.to_bytes());value['checked_at']=None
  sys.stdout.buffer.write(json.dumps(value).encode())
 else: sys.stdout.buffer.write(out.to_bytes())
sys.stdout.buffer.flush()
''', 'utf-8')
    return lambda: [sys.executable, '-I', '-B', str(script), str(Path(__file__).parents[1])]


@pytest.fixture
def controllers():
    made = []
    def create(**kwargs):
        controller = ResultProbeController(**kwargs)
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


def test_unchecked_and_invalid_paths_do_not_spawn_or_inspect(controllers):
    def forbidden():
        pytest.fail('displaying recorded paths launched a check')
    controller = controllers(command_factory=forbidden)
    received = []
    controller.result_ready.connect(received.append)
    controller.request('\\\\synthetic-host\\share\\recorded.bin')
    assert pump(lambda: len(received) == 1)
    assert received[-1].state == 'unchecked' and received[-1].exists is None
    controller.request('relative-path', inspect_path=True)
    assert pump(lambda: received[-1].state == 'unsupported')
    assert controller.statistics()['started'] == 0 and not controller.statistics()['thread_alive']


def test_real_helper_checks_file_without_python_stat_on_gui_thread(controllers, monkeypatch, og_tmp):
    path = og_tmp / 'actual.bin'
    path.write_bytes(b'actual')
    main_thread, stat_path = threading.get_ident(), os.stat
    def checked_stat(*args, **kwargs):
        assert threading.get_ident() != main_thread, 'result check performed stat on GUI thread'
        return stat_path(*args, **kwargs)
    controller = controllers()
    received, ticks = [], []
    controller.result_ready.connect(received.append)
    timer = QTimer(controller)
    timer.setInterval(1)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start()
    with monkeypatch.context() as patch:
        patch.setattr(os, 'stat', checked_stat)
        controller.request(str(path), inspect_path=True)
        assert pump(lambda: any(r.state == 'present' for r in received))
    timer.stop()
    assert ticks and received[-1].size == 6 and received[-1].path == str(path)
    assert pump(lambda: controller.statistics()['active'] == 0)


def test_deadline_kills_original_process_and_reports_unknown(controllers, helper):
    controller = controllers(command_factory=helper, deadline=.15)
    received = []
    controller.result_ready.connect(received.append)
    controller.request('C:\\slow', inspect_path=True)
    assert pump(lambda: controller.statistics()['active'] == 1)
    assert controller.statistics()['pid']
    assert pump(lambda: any(r.state == 'timeout' for r in received))
    assert received[-1].exists is None and received[-1].checked_at is None
    assert pump(lambda: controller.statistics()['active'] == 0 and controller.statistics()['terminated'] == 1)


def test_cancel_drops_late_result_and_many_changes_keep_only_latest(controllers, helper):
    controller = controllers(command_factory=helper)
    received = []
    controller.result_ready.connect(received.append)
    controller.request('C:\\slow', inspect_path=True)
    assert pump(lambda: controller.statistics()['active'] == 1)
    received.clear()
    controller.cancel()
    assert pump(lambda: controller.statistics()['active'] == 0)
    QApplication.processEvents()
    assert not received
    for index in range(60):
        controller.request(f'C:\\fast-{index}', inspect_path=True)
        assert controller.statistics()['pending'] <= 1
    assert pump(lambda: any(r.state == 'present' for r in received))
    assert all(r.path == 'C:\\fast-59' and r.generation == controller.generation for r in received)
    assert controller.statistics()['max_active'] == 1


@pytest.mark.parametrize('name,reason', [('oversized', 'response_too_large'),
    ('wrong_path', 'stale_or_invalid_response'), ('wrong_kind', 'stale_or_invalid_response'), ('forged', 'helper_failed')])
def test_untrusted_helper_output_never_becomes_a_confirmed_path(controllers, helper, name, reason):
    controller = controllers(command_factory=helper)
    received = []
    controller.result_ready.connect(received.append)
    controller.request('C:\\' + name, inspect_path=True)
    assert pump(lambda: any(r.state == 'error' for r in received))
    assert received[-1].reason == reason and received[-1].exists is None


def test_spawn_hook_failure_releases_original_child_and_can_retry(controllers, helper):
    class Job:
        calls = 0
        def assign(self, process):
            assert threading.current_thread() is not threading.main_thread()
            self.calls += 1
            if self.calls == 1:
                raise OSError('synthetic job assignment failure')
            return True
    job = Job()
    controller = controllers(command_factory=helper, job=job)
    received = []
    controller.result_ready.connect(received.append)
    controller.request('C:\\fast-first', inspect_path=True)
    assert pump(lambda: any(r.state == 'error' for r in received))
    assert controller.statistics()['active'] == 0 and controller.statistics()['terminated'] == 1
    received.clear()
    controller.request('C:\\fast-second', inspect_path=True)
    assert pump(lambda: any(r.state == 'present' for r in received))
    assert job.calls == 2 and controller.statistics()['max_active'] == 1


def test_close_during_popen_never_waits_and_still_reaps_the_owned_child(controllers, helper, monkeypatch):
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
    controller = controllers(command_factory=helper)
    received = []
    controller.result_ready.connect(received.append)
    controller.request('C:\\slow', inspect_path=True)
    try:
        assert entered.wait(3) and children[0].poll() is None
        received.clear()
        started = time.perf_counter()
        controller.close()
        assert time.perf_counter() - started < .1
        proceed.set()
        assert pump(lambda: not controller.statistics()['thread_alive'])
        assert controller.statistics()['active'] == 0 and children[0].poll() is not None and not received
    finally:
        proceed.set()
        for process in children:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)


def test_request_deadline_includes_a_blocked_popen_return_without_claiming_exit(controllers, helper, monkeypatch):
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
    controller.request('C:\\slow', inspect_path=True)
    try:
        assert entered.wait(3) and children[0].poll() is None
        assert pump(lambda: any(r.state == 'timeout' for r in received), seconds=.6), 'launch time escaped the UI deadline'
        assert received[-1].exists is None and received[-1].checked_at is None
        assert children[0].poll() is None  # a timed-out request is not a claim that startup/cleanup has finished
    finally:
        proceed.set()
        controller.close()
        assert pump(lambda: not controller.statistics()['thread_alive'])
        for process in children:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)
