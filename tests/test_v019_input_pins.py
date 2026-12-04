"""Independent GUI pins against released 15e686d; neither disk nor marker/finish models drive these paths."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from tests import test_v016_pins as P16
from tests.tools import v019_input_pin_rules as R
from tests.tools.archive_package import package_at

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / 'tests/tools/v019_input_pin_probe.py'
REFERENCE = '15e686db364319b1b6383dc3fe6941a7288007e0'


def source_map(tree):
    return {p.relative_to(tree).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted((tree / package_at(tree)).rglob('*.py'))}


def probe(tree, folder, child_env):
    folder.mkdir(parents=True)
    before = source_map(tree)
    dest = folder / 'output.json'
    env = child_env(folder / 'profile')
    env.pop('PYTHONPATH', None)
    cmd = [sys.executable, '-B', '-I', '-X', 'utf8', str(PROBE), str(tree), str(dest), str(folder / 'work')]
    result = subprocess.run(cmd, cwd=folder, env=env, capture_output=True, timeout=35)
    (folder / 'stdout.log').write_bytes(result.stdout)
    (folder / 'stderr.log').write_bytes(result.stderr)
    after = source_map(tree)
    meta = dict(reference=REFERENCE, tree=str(tree), command=cmd, exit_code=result.returncode,
                source_before=before, source_after=after,
                probe_sha256=hashlib.sha256(PROBE.read_bytes()).hexdigest())
    (folder / 'manifest.json').write_text(json.dumps(meta, ensure_ascii=False, indent=1), 'utf-8')
    evidence = os.environ.get('OG_V019_PIN_EVIDENCE')
    if evidence:
        shutil.copytree(folder, Path(evidence) / folder.name, dirs_exist_ok=False)
    assert before == after
    assert result.returncode == 0, (result.returncode, result.stdout.decode('utf-8', 'replace'),
                                    result.stderr.decode('utf-8', 'replace'))
    return json.loads(dest.read_text('utf-8'))


_PAIR = None


@pytest.fixture
def pair(tmp_path_factory, child_env):
    global _PAIR
    if _PAIR is not None:
        return _PAIR
    scratch = tmp_path_factory.mktemp('v019-input-pins')
    old = P16._gate().tree_for_ref(REFERENCE)
    _PAIR = probe(old, scratch / 'released', child_env), probe(ROOT, scratch / 'candidate', child_env)
    return _PAIR


def test_v019_preview_local_only(pair):
    old, new = pair
    assert R.preview_local_only(old['preview'], new['preview']), pair


def test_v019_explicit_input_intent(pair):
    old, new = pair
    assert R.explicit_input_intent(old['explicit'], new['explicit']), pair


def test_v019_input_receipt(pair):
    old, new = pair
    assert R.input_receipt(old['receipt'], new['receipt'], old['late'], new['late']), pair


def test_v019_bt_local_wait_is_separate_from_input_receipt(pair):
    old, new = pair
    assert R.bt_local_wait(old['bt_local_wait'], new['bt_local_wait']), pair


@pytest.mark.parametrize('bad', ['probe_on_gui', 'unexpected_notice', 'cookie', 'lost_task'])
def test_bt_local_wait_declaration_preserves_notice_and_admission(pair, bad):
    old, new = pair
    changed = copy.deepcopy(new['bt_local_wait'])
    if bad == 'probe_on_gui':
        changed['root_probes'] = ['bt-root']
    elif bad == 'unexpected_notice':
        changed['notices'] = ['notice']
    elif bad == 'cookie':
        changed['cookies'] = ['bt']
    else:
        changed['tasks'] = []
    assert not R.bt_local_wait(old['bt_local_wait'], changed)


@pytest.mark.parametrize('bad', ['route', 'cookie', 'lost_problem', 'fake_count', 'fake_id', 'extra_task', 'late_save'])
def test_v019_declarations_reject_undeclared_changes(pair, bad):
    old, actual = pair
    new = copy.deepcopy(actual)
    if bad == 'route':
        new['preview']['routes'][0][1] = 'instagram'
    elif bad == 'cookie':
        new['explicit']['resolved']['cookies'] = ['weibo']
    elif bad == 'lost_problem':
        new['receipt']['common']['input'] = ''
    elif bad == 'fake_count':
        new['receipt']['receipt']['counts']['added'] = 2
    elif bad == 'fake_id':
        new['receipt']['receipt']['actual_ids_match'] = False
    elif bad == 'extra_task':
        new['late']['tasks'] = copy.deepcopy(new['explicit']['started']['tasks'])
    else:
        new['late']['saved'] = 1
    assert not (R.preview_local_only(old['preview'], new['preview'])
                and R.explicit_input_intent(old['explicit'], new['explicit'])
                and R.input_receipt(old['receipt'], new['receipt'], old['late'], new['late']))


@pytest.mark.parametrize('mutation', ['auto_resolve', 'source_cookie', 'missing_receipt_ids', 'bt_gui_probe'])
def test_real_input_mutants_are_killed(pair, mutation, og_tmp, child_env):
    old, _ = pair
    tree = og_tmp / mutation
    shutil.copytree(ROOT / 'cozone', tree / 'cozone', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    path = tree / 'cozone/gui/mw_input.py'
    text = path.read_text('utf-8')
    if mutation == 'auto_resolve':
        needle = '    def _preview_links(self, *a):\n'
        changed = needle + '        self._resolve_preview_shorts()\n'
    elif mutation == 'source_cookie':
        needle = "            if row.decision == 'needs_resolution':\n"
        changed = needle + '                self.s.cookie_spec(item.platform)\n'
    elif mutation == 'missing_receipt_ids':
        needle = '        unique_ids = tuple(dict.fromkeys(task_ids))'
        changed = '        unique_ids = ()'
    else:
        needle = '                            refresh_bt_spec(spec, self.s, probe_root=False)'
        changed = '                            root_available(self.s.bt_root())\n' + needle
    assert text.count(needle) == 1
    path.write_text(text.replace(needle, changed, 1), 'utf-8')
    bad = probe(tree, og_tmp / ('observed-' + mutation), child_env)
    verdicts = dict(auto_resolve=R.preview_local_only(old['preview'], bad['preview']),
                    source_cookie=R.explicit_input_intent(old['explicit'], bad['explicit']),
                    missing_receipt_ids=R.input_receipt(old['receipt'], bad['receipt'], old['late'], bad['late']),
                    bt_gui_probe=R.bt_local_wait(old['bt_local_wait'], bad['bt_local_wait']))
    assert not verdicts[mutation], (mutation, verdicts)
