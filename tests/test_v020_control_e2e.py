"""Real Qt → scheduler → real child processes; save barriers and gallery-dl HTTP stay inside test data."""
import copy
import json
import os
import sys
import threading
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

import pytest

import site_server as SS
from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from tests import qt_helpers
from test_v018_e2e import world as _world, pump, describe
from test_pinterest_engine import PIN, response as pin_response

world = _world
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope='module', autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def bt_open():
    """v0.44: the long-task vehicle is a magnet spec admitted by the pre-retirement scheduler contract;
    the fake long engine child keeps the product default (open). Opt the in-process gate back in."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(True)
    yield
    bt_policy.override_bt_enabled(None)


def record(world, name, values):
    destination = Path(os.environ.get('OG_V020_E2E_EVIDENCE_DIR', str(world.tmp)))
    destination.mkdir(parents=True, exist_ok=True)
    (destination / (name + '.json')).write_text(json.dumps(values, ensure_ascii=False, indent=2) + '\n', 'utf-8')


def result_ready(window):
    controller = window._queue_control_controller
    snapshot = controller.view.snapshot if controller.view is not None else None
    return not controller.busy and snapshot is not None and snapshot.result is not None


def long_task(world, monkeypatch, *, fail=False):
    gate = world.tmp / 'release-save.gate'
    monkeypatch.setenv('OG_V020_CONTROL_GATE', str(gate))
    monkeypatch.setenv('OG_V020_CONTROL_FAIL_SAVE', '1' if fail else '0')
    monkeypatch.setenv('OG_TEST_LONG_ENGINE', json.dumps({'every': .02, 'total': 256 * 1024, 'step': 4096,
        'name': 'control-result', 'finish': False, 'stop_delay': 0,
        'attempts': [{'finish': False}, {'finish': True, 'every': .01, 'step': 65536}]}))
    monkeypatch.setattr(S, 'worker_command', lambda: ([sys.executable, '-I', '-X', 'utf8',
                                                    str(ROOT / 'tests/v020_control_worker.py')], str(ROOT)))
    spawn = S.spawn_worker
    processes = []

    def capture(job):
        process = spawn(job)
        processes.append(process)
        return process

    monkeypatch.setattr(S, 'spawn_worker', capture)
    window = world.start(max_tasks=1, watch_clipboard=False, use_system_proxy=False, autostart=False,
                         onboarding_state='done')
    window._set_paused(True)
    window.show()
    window.queue_control_btn.click()
    state = window.sched.add(TaskSpec('magnet:?xt=urn:btih:' + '5' * 40, 'bt', 'single', window.s.out_dir))
    window._set_paused(False)
    if not pump(lambda: state.proc is not None and state.bytes_done > 0, 20):
        record(world, 'long-startup-' + ('failure' if fail else 'success'), {
            'children': [{'pid': p.pid, 'owned_handle': int(p._handle), 'observed_exit': p.poll()} for p in processes],
            'status': state.status, 'message': state.message, 'logs': list(state.logs)})
        pytest.fail(str(describe([state])))
    process = state.proc
    window._set_paused(True)
    window.table.selectRow(0)
    window._queue_control_strip.pause.click()
    return window, state, process, gate


def test_real_long_worker_waits_for_save_then_exits_before_pause_is_confirmed_and_resumes(bt_open, world, monkeypatch):
    window, state, process, gate = long_task(world, monkeypatch)
    observed = {'pid': process.pid, 'owned_handle': int(process._handle)}
    try:
        assert pump(lambda: gate.with_suffix('.entered.json').is_file() and result_ready(window), 10)
        controller = window._queue_control_controller
        operation = controller.operation_id
        acceptance = controller.view.snapshot.result
        before = window.sched.poll_control(operation).progress[0]
        observed['before_save'] = asdict(before)
        assert acceptance.items[0].outcome == 'requested'
        assert before.control_sent and not before.stopped_event and not before.process_exited
        assert before.phase != 'settled' and state.status == S.RUNNING and process.poll() is None
        assert '仍在停止中' in window._queue_control_strip.feedback.text()
        gate.touch()
        assert pump(lambda: window.sched.poll_control(operation).progress[0].phase == 'settled', 10)
        after = window.sched.poll_control(operation).progress[0]
        observed['after_save'] = asdict(after)
        assert state.status == S.PAUSED and process.poll() is not None
        assert after.stopped_event and after.process_exited and after.exit_code == process.returncode
        assert window.sched.poll_control(operation).result is acceptance
        saved = json.loads((Path(state.spec.out_dir) / '.fake_long' / (state.id + '.json')).read_text('utf-8'))
        assert saved['attempt'] == 1 and saved['done'] > 0
        observed['saved_state'] = saved
        assert '续传点已保留' not in state.message
        assert pump(lambda: not any(t.is_alive() for t in window.sched._task_threads.get(state.id, ())))
        assert S._guard.hold('instagram', 'synthetic control preservation test')
        window.sched._holding.add('instagram')
        window.sched.cooldown_until['pinterest'] = window.sched.clock() + 600
        cooldown = window.sched.cooldown_until['pinterest']
        window._queue_control_strip.resume.click()
        assert pump(lambda: result_ready(window))
        assert state.status == S.QUEUED and state.proc is None and window.sched.paused
        assert '队列已暂停' in window._queue_control_controller.view.waits
        assert window.sched.cooldown_until['pinterest'] == cooldown and S._guard.held('instagram')
        window._set_paused(False)
        assert pump(lambda: state.status == S.DONE, 20), describe([state])
        output = Path(state.spec.out_dir) / 'control-result'
        assert (output / 'f0.bin').read_bytes() == b'fake'
        assert (output / 'f1.bin').read_bytes() == b'fakefake'
        assert json.loads((Path(state.spec.out_dir) / '.fake_long' / (state.id + '.json')).read_text('utf-8'))['attempt'] == 2
        assert S._guard.held('instagram') and not world.server.hits
    finally:
        gate.touch()
        observed['observed_exit'] = process.poll()
        observed['final_message'] = state.message
        record(world, 'long-save-resume', observed)


def test_real_save_failure_is_not_reported_as_a_successfully_paused_task(bt_open, world, monkeypatch):
    window, state, process, gate = long_task(world, monkeypatch, fail=True)
    observed = {'pid': process.pid, 'owned_handle': int(process._handle)}
    try:
        assert pump(lambda: gate.with_suffix('.entered.json').is_file() and result_ready(window), 10)
        controller = window._queue_control_controller
        operation = controller.operation_id
        acceptance = controller.view.snapshot.result
        gate.touch()
        assert pump(lambda: window.sched.poll_control(operation).progress[0].phase == 'settled', 10)
        progress = window.sched.poll_control(operation).progress[0]
        observed['progress'] = asdict(progress)
        assert state.status == S.FAILED and progress.final_status == S.FAILED
        assert process.poll() is not None and progress.process_exited and not progress.stopped_event
        assert window.sched.poll_control(operation).result is acceptance and acceptance.items[0].outcome == 'requested'
        assert pump(lambda: '停止结果：失败 1 项' in window._queue_control_strip.feedback.text())
        assert '已停稳' not in window._queue_control_strip.feedback.text()
        saved = json.loads((Path(state.spec.out_dir) / '.fake_long' / (state.id + '.json')).read_text('utf-8'))
        assert 'done' not in saved
    finally:
        gate.touch()
        observed['observed_exit'] = process.poll()
        observed['message'] = state.message
        record(world, 'long-save-failure', observed)


def test_real_gallery_download_keeps_partial_bytes_on_scoped_pause_and_finishes_after_resume(world, monkeypatch):
    server = world.server
    payload = b'\xff\xd8' + bytes(range(256)) * 16384
    pin = copy.deepcopy(PIN)
    pin['images']['orig']['url'] = 'https://cdn.example.test/control.jpg'
    server.add_json('www.pinterest.com', '/resource/PinResource/get/', pin_response(pin))
    server.add('cdn.example.test', '/control.jpg', payload)
    written, release = threading.Event(), threading.Event()
    original_serve = server._serve
    first = [True]

    def serve(handler, method):
        host = server._host_of.get(handler.server.server_address[1])
        path = urlsplit(handler.path).path
        if host != 'cdn.example.test' or path != '/control.jpg' or method != 'GET':
            return original_serve(handler, method)
        hit = SS.Hit(method, host, path, {}, 0)
        status, headers, body = server._answer(hit, handler.headers.get('Range'))
        if len(body) <= 256 * 1024 or not first[0]:
            return original_serve(handler, method)
        first[0] = False
        hit.status = status
        with server.lock:
            server.hits.append(hit)
        handler.send_response(status)
        for key, value in headers.items():
            handler.send_header(key, value)
        handler.send_header('Content-Length', str(len(body)))
        handler.end_headers()
        handler.wfile.write(body[:256 * 1024])
        handler.wfile.flush()
        written.set()
        assert release.wait(15)
        handler.wfile.write(body[256 * 1024:])

    monkeypatch.setattr(server, '_serve', serve)
    window = world.start(max_tasks=1, chunks_per_file=1, file_workers=1, watch_clipboard=False,
                         use_system_proxy=False, autostart=False, onboarding_state='done')
    window._set_paused(True)
    window.show()
    window.queue_control_btn.click()
    receipts = []
    window._input_controller_obj().receipt_ready.connect(receipts.append)
    world.paste(window, 'https://www.pinterest.com/pin/123/')
    window._add_tasks()
    assert pump(lambda: bool(receipts) and len(window.sched.tasks) == 1)
    state = next(iter(window.sched.tasks.values()))
    observed = {}
    try:
        window._set_paused(False)
        assert pump(lambda: written.is_set() and any(p.stat().st_size > 0 for p in Path(window.s.out_dir).rglob('*.part')), 20), describe([state])
        process = state.proc
        assert process is not None
        observed.update(pid=process.pid, owned_handle=int(process._handle))
        window._set_paused(True)
        window.table.selectRow(0)
        window._queue_control_strip.pause.click()
        assert pump(lambda: result_ready(window))
        operation = window._queue_control_controller.operation_id
        assert pump(lambda: window.sched.poll_control(operation).progress[0].phase == 'settled', 10)
        progress = window.sched.poll_control(operation).progress[0]
        observed['pause'] = asdict(progress)
        assert state.status == S.PAUSED and progress.process_exited and process.poll() is not None
        partials = list(Path(window.s.out_dir).rglob('*.part'))
        assert partials and 0 < max(p.stat().st_size for p in partials) < len(payload)
        observed['partial_bytes'] = max(p.stat().st_size for p in partials)
        release.set()
        observed['threads_before_resume'] = [{'name': t.name, 'alive': t.is_alive()}
                                             for t in window.sched._task_threads.get(state.id, ())]
        assert pump(lambda: not any(t.is_alive() for t in window.sched._task_threads.get(state.id, ())))
        window._queue_control_strip.resume.click()
        assert pump(lambda: result_ready(window)) and state.status == S.QUEUED and window.sched.paused
        window._set_paused(False)
        assert pump(lambda: state.status == S.DONE, 25), describe([state])
        files = list(Path(window.s.out_dir).rglob('*.jpg'))
        assert len(files) == 1 and files[0].read_bytes() == payload
        assert not list(Path(window.s.out_dir).rglob('*.part'))
        observed.update(output_bytes=files[0].stat().st_size, observed_exit=process.poll())
    finally:
        release.set()
        record(world, 'gallery-pause-resume', observed)
