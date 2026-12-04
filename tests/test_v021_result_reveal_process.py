"""Disposable source helper processes: no existing path is ever revealed through real Shell APIs."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from cozone.core.result_reveal import MAX_WIRE_BYTES, RevealRequest, RevealResponse

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / 'cozone/core/result_reveal_worker.py'
BOOT = '''import sys,runpy
root,mode=sys.argv.pop(1),sys.argv.pop(1)
sys.path.insert(0,root)
class Guard:
 def find_spec(self,fullname,path=None,target=None):
  if (fullname.startswith('PySide6') or fullname.startswith('ctypes') and mode!='native'
      or fullname in ('cozone.core.settings','cozone.core.updater')):
   raise RuntimeError('helper crossed bootstrap/Shell boundary: '+fullname)
sys.meta_path.insert(0,Guard())
if mode=='early':
 sys.argv.insert(1,'--result-reveal-helper')
 runpy.run_module('cozone',run_name='__main__')
elif mode=='native':
 sys.argv[1:1]=['--native-probe','reveal']
 runpy.run_module('cozone',run_name='__main__')
elif mode=='fake':
 from cozone.core import result_reveal_worker as worker
 from cozone.core.result_reveal import RevealResponse
 worker.reveal=lambda request: RevealResponse.failure(request,'requested','explorer_request_submitted')
 raise SystemExit(worker.main())
else:
 runpy.run_path(root+'/cozone/core/result_reveal_worker.py',run_name='__main__')
'''


def invoke(tmp, payload, *, entry='guarded', extra=()):
    profile = tmp / 'profile'
    env = dict(os.environ)
    for variable, leaf in [('APPDATA', 'appdata'), ('LOCALAPPDATA', 'local'), ('USERPROFILE', 'home'),
                           ('HOME', 'home'), ('TEMP', 'temp'), ('TMP', 'temp')]:
        path = profile / leaf
        path.mkdir(parents=True, exist_ok=True)
        env[variable] = str(path)
    home = Path(env['USERPROFILE'])
    env['HOMEDRIVE'], env['HOMEPATH'] = home.drive, str(home)[len(home.drive):]
    before = sorted(str(path.relative_to(profile)) for path in profile.rglob('*'))
    command = [sys.executable, '-I', '-B', '-X', 'utf8']
    command += [str(WORKER), *extra] if entry == 'direct' else ['-c', BOOT, str(ROOT), entry, *extra]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    try:
        stdout, stderr = process.communicate(payload, timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=3)
        for pipe in (process.stdin, process.stdout, process.stderr):
            pipe.close()
    assert stderr == b''
    assert sorted(str(path.relative_to(profile)) for path in profile.rglob('*')) == before
    return process.returncode, stdout


@pytest.mark.parametrize('entry', ['direct', 'guarded', 'early'])
@pytest.mark.parametrize('mode', ['unchecked', 'unsupported', 'missing'])
def test_real_source_process_only_uses_non_revealing_branches(og_tmp, entry, mode):
    path = str(og_tmp / 'absent/recorded.exe')
    if mode == 'unsupported':
        path = 'relative-recorded.exe'
    request = RevealRequest('source-reveal', 9, path, 'file', mode != 'unchecked')
    code, output = invoke(og_tmp, request.to_bytes(), entry=entry)
    assert code == 0 and len(output) <= MAX_WIRE_BYTES
    response = RevealResponse.from_bytes(output)
    expected = mode if mode != 'missing' or os.name == 'nt' else 'unsupported'
    assert response.matches(request) and response.state == expected
    assert not (og_tmp / 'absent').exists()


@pytest.mark.parametrize('entry', ['direct', 'guarded', 'early'])
@pytest.mark.parametrize('bad', ['boolean_generation', 'extra_field', 'missing_field', 'oversized',
                                  'duplicate_field', 'extra_argv', 'invalid_utf8'])
def test_source_process_rejects_invalid_input_without_shell_or_application_imports(og_tmp, entry, bad):
    value = json.loads(RevealRequest('invalid-reveal', 1, str(og_tmp / 'unused'), 'file').to_bytes())
    if bad == 'boolean_generation':
        value['generation'] = True
    elif bad == 'extra_field':
        value['open_application'] = True
    elif bad == 'missing_field':
        del value['reveal']
    data = json.dumps(value).encode()
    if bad == 'oversized':
        data = b' ' * (MAX_WIRE_BYTES + 1)
    elif bad == 'duplicate_field':
        data = data.replace(b'"version": 1', b'"version": 1,"version": 1')
    elif bad == 'invalid_utf8':
        data = b'\xff'
    code, output = invoke(og_tmp, data, entry=entry, extra=('--unexpected',) if bad == 'extra_argv' else ())
    assert code == 2 and output == b''


def test_requested_wire_round_trip_only_in_test_launcher_with_injected_fake_function(og_tmp):
    request = RevealRequest('fake-reveal', 4, str(og_tmp / 'does-not-exist.exe'), 'file', True)
    code, output = invoke(og_tmp, request.to_bytes(), entry='fake')
    response = RevealResponse.from_bytes(output)
    assert code == 0 and response.matches(request) and response.state == 'requested'
    assert response.reason == 'explorer_request_submitted'
    assert not (og_tmp / 'does-not-exist.exe').exists()


def test_source_native_probe_binds_exports_only_without_application_or_explorer_action(og_tmp):
    import struct

    code, output = invoke(og_tmp, b'', entry='native')
    assert len(output.splitlines()) == 1
    result = json.loads(output)
    assert result['scope'] == 'bindings_only' and result['action_requested'] is False
    assert result['pointer_bits'] == struct.calcsize('P') * 8 and result['hresult_bits'] == 32
    if os.name == 'nt':
        assert code == 0 and result['ok'] is True
    else:
        assert code != 0 and result['ok'] is False and result['reason'] == 'unsupported_platform'
