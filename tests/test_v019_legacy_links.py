"""An old recursive-oracle projection gap; product extraction itself already shipped in v018."""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests.test_v018_link_ends import link_ends_declared_v018
from tests.tools.v019_legacy_links import legacy_invalid_magnet_bare_lines as compose

PHOTO = 'https://files.example/photo.jpg'
BARE = 'www.flickr.com/photos/someone/'
FLICKR = 'https://' + BARE
INVALID = 'magnet:?dn=no-hash，'
TEXT = BARE + '\n' + INVALID + PHOTO + '\n  ' + BARE + '  '
OLD, NEW = [FLICKR], [FLICKR, PHOTO]


def test_original_failure_is_a_frozen_projection_gap():
    assert not link_ends_declared_v018(OLD, NEW, text=TEXT)
    assert compose(OLD, NEW, text=TEXT)


@pytest.mark.parametrize('bare', [BARE, 'm.public-snapshot.net/post/a', 'files-archive.tv/item/9'])
@pytest.mark.parametrize('old_saw_photo', [True, False])
def test_generic_complete_bare_lines_are_preserved_without_a_host_allowlist(bare, old_saw_photo):
    source = bare + '\n' + INVALID + PHOTO + '\n  ' + bare + '  '
    previous = ([PHOTO] if old_saw_photo else []) + ['https://' + bare]
    assert compose(previous, ['https://' + bare, PHOTO], text=source)


@pytest.mark.parametrize('bad', [[], [FLICKR], [PHOTO], [PHOTO, FLICKR], [FLICKR, PHOTO, PHOTO],
                               [FLICKR, PHOTO, 'https://invented.example/x'],
                               [FLICKR + 'changed', PHOTO], [FLICKR, PHOTO + '?mutant=1']])
def test_composition_rejects_loss_invention_reorder_duplicates_and_url_changes(bad):
    assert not compose(OLD, bad, text=TEXT)


@pytest.mark.parametrize('source', [
    '说明 ' + BARE + '\n' + INVALID + PHOTO,
    'https://outer.example/go?next=' + BARE + '\n' + INVALID + PHOTO,
    BARE + '\n' + INVALID + 'https://outer.example/go?next=' + PHOTO,
    BARE + '\n说明 ' + INVALID + PHOTO,
    BARE + '\nmagnet:?xt=urn:btih:' + 'c' * 40 + '，' + PHOTO,
    BARE + '\n' + PHOTO,
])
def test_non_whole_query_embedded_valid_magnet_and_no_recovery_cases_are_outside_scope(source):
    assert not compose(OLD, NEW, text=source)


def test_unexplained_original_valid_magnet_cannot_be_dropped_or_retained_by_this_composition():
    magnet = 'magnet:?xt=urn:btih:' + 'c' * 40
    source = BARE + '\n' + magnet + '\n' + INVALID + PHOTO
    old = [magnet, PHOTO, FLICKR]
    assert not compose(old, [FLICKR, magnet, PHOTO], text=source)
    assert not compose(old, NEW, text=source)


def test_reference_and_source_inputs_are_unchanged_and_product_parser_is_not_an_oracle(monkeypatch):
    from cozone.core import router
    from tests import test_v018_link_ends as legacy
    def forbidden(*args, **kwargs):
        pytest.fail('composition called the product parser')
    monkeypatch.setattr(router, 'extract_urls', forbidden)
    monkeypatch.setattr(router, '_split_glued', forbidden)
    monkeypatch.setattr(legacy, 'extract_urls', forbidden)
    old, new = list(OLD), list(NEW)
    assert compose(old, new, text=TEXT)
    assert old == OLD and new == NEW


def test_frozen_v018_release_and_candidate_have_the_same_extractor_and_observed_output(og_tmp, child_env):
    from tests import test_v016_pins as P16
    from cozone.core.router import extract_urls
    from tests.tools.router_v017_ref import extract_urls as frozen_v017
    root = Path(__file__).resolve().parents[1]
    reference = '15e686db364319b1b6383dc3fe6941a7288007e0'
    tree = P16._gate().tree_for_ref(reference)
    old_source = (tree / 'omnigrab/core/router.py').read_text('utf-8')
    new_source = (root / 'cozone/core/router.py').read_text('utf-8')
    source_hashes = {}
    for name in ('extract_link_occurrences', 'extract_urls'):
        pieces = [ast.get_source_segment(source, next(node for node in ast.parse(source).body
                  if isinstance(node, ast.FunctionDef) and node.name == name)) for source in (old_source, new_source)]
        if name == 'extract_link_occurrences':
            before, after = (ast.parse(piece).body[0] for piece in pieces)
            extension = ast.parse('''for m in SPECIAL_LINK_RE.finditer(text):
    dec = decode_special_link(m.group(0))
    if dec:
        if dec.lower().startswith("magnet:?"):
            dec = _trim_magnet(dec)
            if _MAGNET_HASH.search(dec[7:]):
                found.append((m.start(), dec))
        else:
            found.append((m.start(), _trim_link(dec)))
''').body[0]
            declared = [node for node in after.body if ast.dump(node) == ast.dump(extension)]
            assert len(declared) == 1, 'only the declared encoded-link loop may be added'
            after.body.remove(declared[0])
            assert ast.dump(before) == ast.dump(after)
        else:
            assert pieces[0] == pieces[1]
        source_hashes[name] = hashlib.sha256(pieces[0].encode()).hexdigest()
        source_hashes[name + '_candidate'] = hashlib.sha256(pieces[1].encode()).hexdigest()
    script = ('import json,sys;sys.path.insert(0,sys.argv[1]);'
              'from omnigrab.core.router import extract_urls;'
              'print(json.dumps(extract_urls(sys.argv[2]),ensure_ascii=False))')
    command = [sys.executable, '-B', '-I', '-X', 'utf8', '-c', script, str(tree), TEXT]
    result = subprocess.run(command, cwd=og_tmp, env=child_env(og_tmp / 'profile'), capture_output=True, timeout=20)
    observed = json.loads(result.stdout.decode('utf-8')) if result.returncode == 0 else None
    record = dict(reference=reference, command=command, exit_code=result.returncode,
                  stdout=result.stdout.decode('utf-8', 'replace'), stderr=result.stderr.decode('utf-8', 'replace'),
                  source_hashes=source_hashes, frozen_v017=frozen_v017(TEXT), released=observed,
                  candidate=extract_urls(TEXT), original_declaration=link_ends_declared_v018(OLD, NEW, text=TEXT))
    old_pin_tree = P16._gate().tree_for_ref('a1f8978')
    old_command = [*command[:-2], str(old_pin_tree), TEXT]
    previous = subprocess.run(old_command, cwd=og_tmp, env=child_env(og_tmp / 'old-pin-profile'),
                              capture_output=True, timeout=20)
    record['old_pin'] = dict(reference='a1f8978', command=old_command, exit_code=previous.returncode,
                             stdout=previous.stdout.decode('utf-8', 'replace'),
                             stderr=previous.stderr.decode('utf-8', 'replace'))
    folder = Path(os.environ.get('OG_V019_LEGACY_LINK_EVIDENCE', og_tmp))
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'released-extractor-witness.json').write_text(json.dumps(record, ensure_ascii=False, indent=2), 'utf-8')
    assert result.returncode == 0, record
    assert previous.returncode == 0, record
    assert json.loads(previous.stdout.decode('utf-8')) == OLD
    assert observed == record['candidate'] == NEW
