"""Actual main-window media selection to owned workers and local saved bytes.

Only the private transport loopback capability and worker launcher boundary are
injected. The dialog/controller, scheduler, CLI worker and payload engines remain
real. Every child uses fresh profile and temp roots; no daily app or account is used.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from og_workflow_python import require_workflow_python, workflow_python  # noqa: E402  (portable interpreter choice)

ROOT = Path(__file__).resolve().parents[1]
BASE = Path(tempfile.gettempdir()) / 'og'
PYTHON = workflow_python()
PROFILE_KEYS = ('USERPROFILE', 'HOME', 'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP', 'TMPDIR')


def _save(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', 'utf-8')


@pytest.mark.parametrize('scenario', ('files', 'cancel', 'hls'))
def test_actual_main_window_media_selection_and_transfer(scenario, request):
    global PYTHON
    PYTHON = require_workflow_python(('PySide6', 'imageio_ffmpeg'), suite='v0.27 media workflow')
    BASE.mkdir(parents=True, exist_ok=True)
    evidence = Path(tempfile.mkdtemp(prefix='v027-media-workflow-', dir=BASE))
    env = dict(os.environ, QT_QPA_PLATFORM='offscreen', PYTHONFAULTHANDLER='1',
               PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1',
               HTTP_PROXY='', HTTPS_PROXY='', ALL_PROXY='', NO_PROXY='127.0.0.1,localhost',
               OG_VISITOR='0', OG_XHS_BROWSER='0', OG_TEST_PYTHON=str(PYTHON))
    for key in PROFILE_KEYS:
        folder = evidence / 'isolated' / key
        folder.mkdir(parents=True)
        env[key] = str(folder)
    env['HOMEDRIVE'], env['HOMEPATH'] = os.path.splitdrive(env['HOME'])
    (evidence / 'test-source.py').write_bytes(Path(__file__).read_bytes())
    command = [str(PYTHON), '-I', '-B', '-X', 'utf8', '-X', 'faulthandler',
               str(Path(__file__).resolve()), '--media-gui-fixture', str(evidence), scenario]
    with (evidence / 'stdout.log').open('wb') as stdout, (evidence / 'stderr.log').open('wb') as stderr:
        process = subprocess.run(command, cwd=evidence, env=env, stdout=stdout, stderr=stderr, timeout=60)
    _save(evidence / 'child-exit.json', dict(returncode=process.returncode, command=command, budget_seconds=60))
    result = json.loads((evidence / 'result.json').read_text('utf-8')) if (evidence / 'result.json').exists() else {}
    assert process.returncode == 0 and result.get('ok'), (
        str(evidence) + '\n' + (evidence / 'stderr.log').read_text('utf-8', errors='replace')[-6000:]
        + '\n' + json.dumps(result, ensure_ascii=False))
    assert result['scenario'] == scenario and result['automatic_gc_enabled']
    assert result['no_native_bt'] and result['no_auto_admission'] and result['event_loop_exit'] == 0
    assert result['qt_errors'] == [] and result['forbidden_attempts'] == []
    assert result['all_observed_processes_exited'] and result['controller_physical_active_final'] == 0
    if scenario == 'files':
        assert result['saved_kinds'] == ['audio', 'document', 'subtitle']
        assert len(result['saved_files']) == 3 and result['actual_file_events'] == 3
    elif scenario == 'hls':
        assert result['saved_kinds'] == ['hls'] and result['actual_file_events'] == 1
        assert result['decoded_video_frames'] > 0 and result['decoded_video_matches_fixture']
    else:
        assert result['cancelled_request_observed'] and result['declined_selection_observed']
        assert result['actual_file_events'] == 0 and result['saved_files'] == []
    parent = request.config.getoption('og_evidence_dir', default=None)
    if parent is not None:
        folder = Path(parent).parent / 'media-workflow'
        folder.mkdir(exist_ok=True)
        names = ('result.json', 'child-exit.json', 'child-info.json', 'child-phases.jsonl',
                 'stdout.log', 'stderr.log', 'test-source.py', 'output-byte-manifest.json', 'fixture-origin.json')
        pins = {name: dict(path=str(evidence / name), bytes=(evidence / name).stat().st_size,
                          sha256=hashlib.sha256((evidence / name).read_bytes()).hexdigest()) for name in names}
        for worker in (*evidence.glob('worker-*.json'), *evidence.glob('transport-*.json')):
            pins[worker.name] = dict(path=str(worker), bytes=worker.stat().st_size,
                                     sha256=hashlib.sha256(worker.read_bytes()).hexdigest())
        _save(folder / (scenario + '.json'), dict(nodeid=request.node.nodeid, observed=result, metadata=pins))


def _private_profiles(evidence):
    for key in PROFILE_KEYS:
        assert Path(os.environ[key]).resolve().is_relative_to(evidence)


def _install_guards(attempts):
    import importlib.abc
    blocked = ('libtorrent', 'cozone.engines.bt_engine', 'cozone.engines.bt_session',
               'cozone.core.resource_bt')

    class Tripwire(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if any(fullname == item or fullname.startswith(item + '.') for item in blocked):
                attempts.append(fullname)
                raise AssertionError('Native BT import: ' + fullname)
            return None

    sys.meta_path.insert(0, Tripwire())

    def audit(event, args):
        if event == 'socket.connect' and args[1][0] not in ('127.0.0.1', '::1'):
            attempts.append('connect:' + str(args[1][0]))
            raise AssertionError('Non-loopback connection')
        if event == 'socket.getaddrinfo' and str(args[0]) not in ('127.0.0.1', 'localhost', '::1'):
            attempts.append('dns:' + str(args[0]))
            raise AssertionError('Non-loopback DNS')

    sys.addaudithook(audit)


def _allow_fixture_transport(observations, evidence):
    from cozone.core import media_transport as transport
    from urllib.parse import urlsplit
    original = transport._run_owned

    def run(request, **kwargs):
        expected = json.loads((evidence / 'fixture-origin.json').read_text('utf-8'))['origin']
        parsed, allowed = urlsplit(request['url']), urlsplit(expected)
        assert (parsed.scheme, parsed.netloc) == (allowed.scheme, allowed.netloc), 'outside owned fixture origin'
        kwargs['allow_loopback'] = True
        row = dict(operation=request['operation'], path=parsed.path, completed=False)
        observations.append(row)
        try:
            result = original(request, **kwargs)
        except BaseException as error:
            row.update(error_type=type(error).__name__, error=str(error))
            raise
        row['completed'] = True
        return result

    transport._run_owned = run
    transport._worker_command = lambda: [str(PYTHON), '-I', '-B', '-X', 'utf8', str(Path(__file__).resolve()),
                                         '--media-transport-fixture', str(evidence)]


def _transport_fixture(evidence):
    evidence = Path(evidence).resolve()
    _private_profiles(evidence)
    sys.path.insert(0, str(ROOT))
    forbidden = []
    _install_guards(forbidden)
    from cozone.core import media_transport as transport
    result = transport.worker_main()
    assert not forbidden
    _save(evidence / ('transport-' + str(os.getpid()) + '.json'),
          dict(pid=os.getpid(), production_protocol=True, private_profiles=True,
               no_native_bt=True, forbidden_attempts=forbidden, exit=result))
    return result


def _worker_fixture(evidence):
    evidence = Path(evidence).resolve()
    _private_profiles(evidence)
    sys.path.insert(0, str(ROOT))
    observations, forbidden = [], []
    _install_guards(forbidden)
    _allow_fixture_transport(observations, evidence)
    from cozone.__main__ import main
    sys.argv[:] = [sys.argv[0], '--worker']
    result = main()
    from cozone.core.settings import app_dir
    assert app_dir().resolve().is_relative_to(evidence) and not forbidden
    _save(evidence / ('worker-' + str(os.getpid()) + '.json'),
          dict(pid=os.getpid(), production_cli=True, private_profiles=True, no_native_bt=True,
               forbidden_attempts=forbidden, exit=result, transports=observations))
    return result


def _gui_fixture(evidence, scenario):
    evidence = Path(evidence).resolve()
    _private_profiles(evidence)
    phases = evidence / 'child-phases.jsonl'

    def phase(name):
        _save(evidence / 'child-info.json', dict(pid=os.getpid(), phase=name, scenario=scenario))
        with phases.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(dict(pid=os.getpid(), phase=name, scenario=scenario)) + '\n')

    phase('before-imports')
    sys.path.insert(0, str(ROOT))
    import gc
    import io
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import time
    from urllib.parse import urlsplit
    import wave

    forbidden, qt_errors, popens, events, transports, requests, confirms = [], [], [], [], [], [], []
    _install_guards(forbidden)
    original_popen = subprocess.Popen

    def observe_popen(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        popens.append(process)
        return process

    subprocess.Popen = observe_popen
    sys.excepthook = lambda kind, value, tb: qt_errors.append(''.join(traceback.format_exception(kind, value, tb)))
    _allow_fixture_transport(transports, evidence)
    from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from cozone import __version__
    from cozone.core import scheduler as scheduler_module
    from cozone.core.settings import Settings, app_dir
    from cozone.gui import theme
    from cozone.gui.main_window import MainWindow

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    theme.bootstrap(app, 'light')

    def pump():
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def until(condition, timeout=12):
        deadline = time.monotonic() + timeout
        while not condition():
            pump()
            assert time.monotonic() < deadline, 'phase timeout; ' + json.dumps(events[-4:], ensure_ascii=False)
            time.sleep(.005)
        pump()

    original_events = scheduler_module.iter_events

    def observe_events(process):
        for event in original_events(process):
            events.append(event)
            yield event

    scheduler_module.iter_events = observe_events
    scheduler_module.worker_command = lambda: ([str(PYTHON), '-I', '-B', '-X', 'utf8', str(Path(__file__).resolve()),
                                              '--media-worker-fixture', str(evidence)], str(ROOT))
    wave_data = io.BytesIO()
    with wave.open(wave_data, 'wb') as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b'\0\0' * 8000)
    payloads = {
        '/sample.wav': ('audio/wav', wave_data.getvalue()),
        '/paper.pdf': ('application/pdf', b'%PDF-1.7\n1 0 obj\n<</Type/Catalog>>\nendobj\n%%EOF\n'),
        '/captions.vtt': ('text/vtt', b'WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nLocal caption\n')}
    if scenario == 'hls':
        from tests.site_server import hls_files
        for name, body in hls_files(1.2, segment=.4).items():
            payloads['/stream/' + name] = ('application/vnd.apple.mpegurl' if name.endswith('.m3u8')
                                         else 'video/mp2t', body)
            target = evidence / 'source-stream' / name
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(body)
    page = ('<!doctype html><title>local media</title>'
            '<audio src="/sample.wav"></audio><a href="/paper.pdf">paper</a>'
            '<track src="/captions.vtt" kind="subtitles" srclang="en">').encode()
    slow_seen = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            path = urlsplit(self.path).path
            requests.append(path)
            if path == '/slow.html':
                slow_seen.set()
                time.sleep(.7)
            content_type, body = payloads.get(path, ('text/html; charset=utf-8', page))
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    serving = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
    serving.start()
    origin = f'http://127.0.0.1:{server.server_port}'
    _save(evidence / 'fixture-origin.json', dict(origin=origin))
    settings = Settings.load()
    settings.out_dir = str(evidence / 'downloads')
    settings.restore_tasks = settings.check_updates = settings.auto_update_kernel = False
    settings.watch_clipboard = settings.health_probe = settings.minimize_to_tray = False
    settings.health_probe_scope, settings.onboarding_state = 'off', 'done'
    settings.last_seen_version, settings.notified_v027 = __version__, True
    settings.min_free_gb, settings.max_tasks = 0, 1
    settings.limits['sites'] = 1
    settings.audios = settings.documents = True
    window = dialog = None
    result = dict(ok=False, scenario=scenario, scope='actual_main_window_selected_media_local_transfer',
                  saved_files=[], saved_kinds=[], no_auto_admission=False)
    try:
        assert app_dir().resolve().is_relative_to(evidence)
        window = MainWindow(settings)
        window.show()
        window._set_paused(False)
        pump()
        window.cb_audio.setChecked(True)
        window.cb_documents.setChecked(True)
        assert not window.sched.tasks
        QTest.mouseClick(window.media_capture_btn, Qt.LeftButton)
        pump()
        dialog = window._media_capture_dialog
        assert dialog is not None and type(dialog).__name__ == 'MediaCaptureDialog'
        from cozone.gui.media_capture_controller import MediaCaptureController
        assert isinstance(dialog.controller, MediaCaptureController)
        result['via_mainwindow_dialog'] = True
        assert not dialog.model.candidates and not window.sched.tasks
        page_url = origin + ('/stream/index.m3u8' if scenario == 'hls' else '/index.html')
        dialog.url_edit.setFocus()
        QTest.keyClicks(dialog.url_edit, page_url)
        assert dialog.analyze_button.isEnabled()
        QTest.mouseClick(dialog.analyze_button, Qt.LeftButton)
        until(lambda: not dialog.controller.busy and dialog.controller.physical_active == 0
              and bool(dialog.model.candidates))
        phase('real-http-discovery-complete')
        assert not window.sched.tasks and not events
        assert not list((evidence / 'downloads').rglob('*.wav'))
        result['no_auto_admission'] = True
        expected_kinds = {'hls'} if scenario == 'hls' else {'audio', 'document', 'subtitle'}
        selected = tuple(candidate for candidate in dialog.model.visible if candidate.kind in expected_kinds)
        assert {candidate.kind for candidate in selected} == expected_kinds
        for row, candidate in enumerate(dialog.model.visible):
            if candidate in selected:
                assert dialog.model.setData(dialog.model.index(row, 0), Qt.Checked, Qt.CheckStateRole)
        assert len(dialog.model.selected()) == len(selected) and dialog.download_button.isEnabled()

        def confirm(count):
            confirms.append(count)
            return scenario != 'cancel'

        dialog._ask_download = confirm
        QTest.mouseClick(dialog.download_button, Qt.LeftButton)
        pump()
        assert confirms == [len(selected)]
        result['confirmation_required'] = True
        if scenario == 'cancel':
            assert not window.sched.tasks and not events
            result['declined_selection_observed'] = True
            dialog.url_edit.selectAll()
            QTest.keyClicks(dialog.url_edit, origin + '/slow.html')
            assert dialog.analyze_button.isEnabled()
            QTest.mouseClick(dialog.analyze_button, Qt.LeftButton)
            until(slow_seen.is_set)
            QTest.mouseClick(dialog.cancel_button, Qt.LeftButton)
            until(lambda: dialog.controller.physical_active == 0)
            assert not window.sched.tasks and not dialog.model.selected()
            dialog.close()
            pump()
            result['cancelled_request_observed'] = True
        else:
            assert len(window.sched.tasks) == len(selected)
            until(lambda: all(state.status in (scheduler_module.DONE, scheduler_module.FAILED)
                              for state in window.sched.tasks.values()), timeout=25)
            assert all(state.status == scheduler_module.DONE for state in window.sched.tasks.values()), [
                (state.status, state.message) for state in window.sched.tasks.values()]
            assert all(state.spec.platform == 'sites' and state.spec.options.media.get('selected') is True
                       and state.spec.cookies is None for state in window.sched.tasks.values())
            files = [path for path in (evidence / 'downloads' / 'sites' / 'media').iterdir() if path.is_file()]
            assert len(files) == len(selected)
            if scenario == 'files':
                expected = {hashlib.sha256(body).hexdigest() for _mime, body in payloads.values()}
                assert {hashlib.sha256(path.read_bytes()).hexdigest() for path in files} == expected
            else:
                from tests.site_server import ffmpeg_exe

                def frames(path):
                    process = subprocess.run([ffmpeg_exe(), '-v', 'error', '-i', str(path), '-map', '0:v:0',
                                              '-f', 'framemd5', 'pipe:1'], capture_output=True, timeout=12,
                                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                    assert process.returncode == 0, process.stderr[-1000:]
                    return [line.rsplit(b',', 1)[-1].strip().decode('ascii')
                            for line in process.stdout.splitlines() if line and not line.startswith(b'#')]

                original_frames = frames(evidence / 'source-stream' / 'index.m3u8')
                output_frames = frames(files[0])
                assert original_frames and output_frames == original_frames
                result.update(decoded_video_frames=len(original_frames), decoded_video_matches_fixture=True,
                              decoded_video_fixture_hashes=original_frames, decoded_video_output_hashes=output_frames)
            result['saved_files'] = [dict(name=path.name, bytes=path.stat().st_size,
                                         sha256=hashlib.sha256(path.read_bytes()).hexdigest()) for path in files]
            result['saved_kinds'] = sorted(candidate.kind for candidate in selected)
        result['actual_file_events'] = sum(event.get('t') == 'file' and event.get('status') == 'ok'
                                          and not event.get('dry_run') for event in events)
        if scenario != 'cancel':
            until(lambda: len(list(evidence.glob('worker-*.json'))) == len(selected))
            workers = [json.loads(path.read_text('utf-8')) for path in evidence.glob('worker-*.json')]
            assert all(worker['production_cli'] and worker['private_profiles'] and worker['no_native_bt']
                       and not worker['forbidden_attempts'] and worker['exit'] == 0
                       for worker in workers)
        controller = dialog.controller if scenario != 'cancel' else None
        if scenario != 'cancel':
            dialog.close()
            until(lambda: controller.physical_active == 0)
        phase('window-shutdown')
        window._quitting = window._quit_force = True
        window.close()
        pump()
        assert window.sched.stopped
        assert all(process.poll() is not None for process in popens)
        transport_workers = [json.loads(path.read_text('utf-8')) for path in evidence.glob('transport-*.json')]
        assert transport_workers and all(worker['production_protocol'] and worker['private_profiles']
            and worker['no_native_bt'] and not worker['forbidden_attempts'] and worker['exit'] == 0
            for worker in transport_workers)
        assert not forbidden and not qt_errors and gc.isenabled()
        QTimer.singleShot(0, app.quit)
        result.update(ok=True, automatic_gc_enabled=gc.isenabled(), no_native_bt=not forbidden,
                      forbidden_attempts=forbidden, qt_errors=qt_errors,
                      private_profiles=True, no_automatic_tasks=result['no_auto_admission'],
                      actual_worker_transfer=scenario != 'cancel', bytes_verified=scenario != 'cancel',
                      successful_transport_guards_observed=len(transport_workers),
                      all_observed_processes_exited=True, controller_physical_active_final=0,
                      event_loop_exit=app.exec(), real_worker_events=events, transport_observations=transports,
                      http_requests=requests, confirmation_counts=confirms)
        phase('complete')
    except BaseException:
        result['traceback'] = traceback.format_exc()
        raise
    finally:
        result.update(real_worker_events=events, transport_observations=transports, http_requests=requests,
                      confirmation_counts=confirms, qt_errors=qt_errors, forbidden_attempts=forbidden)
        _save(evidence / 'output-byte-manifest.json', result['saved_files'])
        _save(evidence / 'result.json', result)
        if window is not None and not getattr(window, '_exit_saved', False):
            window._quitting = window._quit_force = True
            window.close()
            pump()
        for process in popens:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
        server.shutdown()
        server.server_close()
        serving.join(3)
        assert not serving.is_alive()
    return 0


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--media-worker-fixture':
        raise SystemExit(_worker_fixture(sys.argv[2]))
    if len(sys.argv) == 3 and sys.argv[1] == '--media-transport-fixture':
        raise SystemExit(_transport_fixture(sys.argv[2]))
    if len(sys.argv) == 4 and sys.argv[1] == '--media-gui-fixture':
        raise SystemExit(_gui_fixture(sys.argv[2], sys.argv[3]))
    raise SystemExit('owned media fixture entry required')
