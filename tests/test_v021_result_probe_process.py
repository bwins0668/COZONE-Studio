"""Owned source CLI helper, with import guards and disposable profiles; no GUI/account/bootstrap allowed."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from cozone.core.result_probe import MAX_WIRE_BYTES, ResultProbeRequest, ResultProbeResponse

ROOT = Path(__file__).resolve().parents[1]
BOOT = '''import sys,runpy
sys.path.insert(0,sys.argv.pop(1))
class Guard:
 def find_spec(self,fullname,path=None,target=None):
  if fullname.startswith('PySide6') or fullname in ('cozone.core.settings','cozone.core.updater'):
   raise RuntimeError('helper crossed bootstrap boundary: '+fullname)
sys.meta_path.insert(0,Guard())
runpy.run_module('cozone',run_name='__main__')
'''


def invoke(tmp, payload, extra=()):
    profile = tmp / 'profile'
    env = dict(os.environ)
    for variable, leaf in [('APPDATA', 'appdata'), ('LOCALAPPDATA', 'local'), ('USERPROFILE', 'home'),
                           ('HOME', 'home'), ('TEMP', 'temp'), ('TMP', 'temp')]:
        path = profile / leaf
        path.mkdir(parents=True, exist_ok=True)
        env[variable] = str(path)
    home = Path(env['USERPROFILE'])
    env['HOMEDRIVE'], env['HOMEPATH'] = home.drive, str(home)[len(home.drive):]
    before = sorted(str(p.relative_to(profile)) for p in profile.rglob('*'))
    process = subprocess.Popen([sys.executable, '-I', '-B', '-X', 'utf8', '-c', BOOT, str(ROOT),
                                '--result-path-helper', *extra], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env=env, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    try:
        stdout, stderr = process.communicate(payload, timeout=3)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=3)
        for pipe in (process.stdin, process.stdout, process.stderr):
            pipe.close()
    assert stderr == b''
    assert sorted(str(p.relative_to(profile)) for p in profile.rglob('*')) == before
    return process.returncode, stdout


@pytest.mark.parametrize('mode', ['unchecked', 'present', 'missing', 'kind_changed'])
def test_source_helper_uses_early_entry_and_reports_only_requested_path(og_tmp, mode):
    path = og_tmp / 'recorded.bin'
    path.write_bytes(b'known-bytes')
    if mode == 'missing':
        path = og_tmp / 'absent/recorded.bin'
    elif mode == 'kind_changed':
        path = og_tmp
    request = ResultProbeRequest('source-cli', 9, str(path), 'file', mode != 'unchecked')
    code, output = invoke(og_tmp, request.to_bytes())
    assert code == 0 and len(output) <= MAX_WIRE_BYTES
    response = ResultProbeResponse.from_bytes(output)
    assert response.matches(request) and response.state == mode
    if mode == 'present':
        assert response.size == len(b'known-bytes') and response.exists is True
    assert not (og_tmp / 'absent').exists()


@pytest.mark.parametrize('bad', ['boolean_generation', 'extra_field', 'oversized', 'extra_argv'])
def test_source_helper_rejects_bad_protocol_without_loading_application(og_tmp, bad):
    value = json.loads(ResultProbeRequest('invalid-cli', 1, str(og_tmp / 'unused'), 'file').to_bytes())
    if bad == 'boolean_generation':
        value['generation'] = True
    elif bad == 'extra_field':
        value['open_application'] = True
    data = b' ' * (MAX_WIRE_BYTES + 1) if bad == 'oversized' else json.dumps(value).encode()
    code, output = invoke(og_tmp, data, ('--unexpected',) if bad == 'extra_argv' else ())
    assert code == 2 and output == b''
