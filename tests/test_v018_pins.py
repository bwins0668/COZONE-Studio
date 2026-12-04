"""v0.18 independent JSON pins against archived a1f8978, including real one-line mutants.

The three random-model drivers do not execute these route/UI/durable-file paths. Each probe uses
two isolated child interpreters with network/name resolution blocked and fake clocks where needed.
"""
from __future__ import annotations

import copy
import ast
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests import test_v016_pins as P16
from tests.test_contracts_v018_router import TABLE
from tests.tools import v018_pin_rules as RULES
from tests.tools.archive_package import ARCHIVE_PACKAGE, CURRENT_PACKAGE

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / 'tests/tools/v018_pin_probe.py'
BD = P16._gate()


@pytest.fixture(scope='module')
def old_tree():
    return BD.tree_for_ref('a1f8978')


def run_pin(pin, data, scratch, child_env, old_tree, new_tree=ROOT):
    scratch.mkdir(parents=True, exist_ok=True)
    src = scratch / 'input.json'
    src.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    children = {}
    env = child_env()
    env.pop('PYTHONPATH', None)
    manifest = {p.relative_to(new_tree).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted((new_tree / 'cozone').rglob('*.py'))}
    for side, tree in [('old', old_tree), ('new', new_tree)]:
        work = scratch / side / 's'
        work.mkdir(parents=True, exist_ok=True)
        dest = scratch / (side + '.json')
        cmd = [sys.executable, '-I', '-X', 'utf8', str(PROBE), str(tree), pin, str(src), str(dest), str(work)]
        children[side] = subprocess.Popen(cmd, cwd=work, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE), dest
    result = {}
    for side, (process, dest) in children.items():
        try:
            out, err = process.communicate(timeout=300)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
        assert process.returncode == 0, (side, pin, (out + err).decode('utf-8', 'replace')[-4000:])
        result[side] = json.loads(dest.read_text('utf-8'))
        evidence = os.environ.get('OG_V018_PIN_EVIDENCE')
        if evidence:
            folder = Path(evidence)
            folder.mkdir(parents=True, exist_ok=True)
            tag = pin if new_tree == ROOT else pin + '-' + new_tree.name
            tag += '-' + hashlib.sha256(src.read_bytes()).hexdigest()[:10]
            (folder / f'{tag}-{side}.json').write_text(json.dumps(result[side], ensure_ascii=False, indent=1), 'utf-8')
            meta = {'reference': str(old_tree), 'candidate': str(new_tree), 'before': manifest,
                    'after': {p.relative_to(new_tree).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                              for p in sorted((new_tree / 'cozone').rglob('*.py'))},
                    'probe_sha256': hashlib.sha256(PROBE.read_bytes()).hexdigest(),
                    'input_sha256': hashlib.sha256(src.read_bytes()).hexdigest()}
            (folder / f'{tag}-manifest.json').write_text(json.dumps(meta, ensure_ascii=False, indent=1), 'utf-8')
    return result['old'], result['new']


def declared(category_name, old, new, **case):
    case = dict(pin=category_name, **case)
    return BD.CATEGORIES[category_name].test({'case': case, 'rec': old}, {'case': case, 'rec': new})


def pair(pin, data, og_tmp, child_env, old_tree):
    return run_pin(pin, data, og_tmp / pin, child_env, old_tree)


@pytest.mark.parametrize('pin,data', [
    ('gdl_hints', {'lines': P16.hint_lines()}),
    ('gdl_x_tt', {'cases': P16.gdl_cases()}),
    ('ig_429', P16.IG_WALL),
    ('progress', {'cases': P16.progress_cases()}),
    ('notices', {}),
])
def test_unmodified_paths_are_byte_identical(pin, data, og_tmp, child_env, old_tree):
    old, new = pair(pin, data, og_tmp, child_env, old_tree)
    assert new == old, P16.diff_paths(old, new)


def test_registry_fields_and_visual_declarations(og_tmp, child_env, old_tree):
    from tests.tools.studio70_legacy_platforms import legacy_registry_rows
    old, new = pair('registry18', {}, og_tmp, child_env, old_tree)
    assert declared('v018-new-platforms', old['registry'], legacy_registry_rows(new['registry'])), P16.diff_paths(old, new)
    old_b = next(p for p in old['registry'] if p['key'] == 'bluesky')
    new_b = next(p for p in new['registry'] if p['key'] == 'bluesky')
    assert declared('v018-bluesky-colour', old_b['colors'], new_b['colors'])
    keys = ('instagram', 'x', 'threads', 'weibo', 'bilibili', 'douyin', 'tiktok', 'xiaohongshu', 'youtube', 'bt')
    views = []
    for record in (old, new):
        views.append({'semantic': {k: record['semantic'][k] for k in keys},
                      'tokens': {m: {'platform:' + k: colors['platform:' + k] for k in keys}
                                 for m, colors in record['tokens'].items()}})
    assert declared('v018-semantic-colors', *views)


def test_routes_old_hosts_are_unchanged_and_new_scout_table_is_exact(og_tmp, child_env, old_tree):
    from tests.tools.studio70_legacy_platforms import declared_route
    from tests.test_contracts_v018_platforms import is_v018_host
    from tests.tools.v019_legacy_links import legacy_invalid_magnet_bare_lines
    from tests.tools.v026_legacy_links import legacy_retained_bt_and_invalid_http
    links, texts = P16.route_inputs()
    links = [u for u in links if not is_v018_host(u)] + [r[0] for r in TABLE]
    old, new = pair('routes18', {'links': links, 'texts': texts}, og_tmp, child_env, old_tree)
    problems = []
    for url, a in old['links'].items():
        b = new['links'][url]
        if a == b:
            continue
        if declared_route(url, a, b):
            continue
        if url in {r[0] for r in TABLE}:
            fields = ('url', 'platform', 'kind', 'ident', 'tab', 'section')
            assert declared('v018-new-hosts', {k: a[k] for k in fields}, {k: b[k] for k in fields}, url=url), url
        elif not declared('v018-bulk-site-url-identity', a, b, url=url):
            problems.append((url, a, b))
    for text, a in old['texts'].items():
        b = new['texts'][text]
        if (a != b and not declared('v018-link-ends', a, b, text=text)
                and not legacy_invalid_magnet_bare_lines(a, b, text=text)
                and not legacy_retained_bt_and_invalid_http(a, b, text=text)):
            problems.append((text, a, b))
    assert not problems, problems[:8]


SHORT_CASES = [
    {'name': 'same', 'url': 'https://v.douyin.com/one/',
     'edges': [('https://v.douyin.com/one/', 'https://www.douyin.com/video/123')]},
    {'name': 'cross', 'url': 'https://v.douyin.com/two/',
     'edges': [('https://v.douyin.com/two/', 'https://www.instagram.com/p/AbCdEfGhI/')]},
    {'name': 'same_multi', 'url': 'https://v.douyin.com/three/',
     'edges': [('https://v.douyin.com/three/', 'https://v.douyin.com/four/'),
               ('https://v.douyin.com/four/', 'https://www.douyin.com/video/123')]},
]


def test_short_resolution_never_requests_the_content_endpoint(og_tmp, child_env, old_tree):
    old, new = pair('short_hops', {'cases': SHORT_CASES}, og_tmp, child_env, old_tree)
    for case in SHORT_CASES:
        assert declared('v018-short-hops', old[case['name']], new[case['name']], **case), (old, new)


WAIT_LINES = ['Waiting for 1h 0min (rate limit)', 'Waiting for 5h 12min (rate limit)',
              'Waiting for 30 seconds (429 Too Many Requests)', 'Waiting for 1.5 hours (rate limit)',
              'Waiting for 9 minutes (rate limit)', 'not a wait']


def test_wait_parser_only_declares_real_formatter_extensions(og_tmp, child_env, old_tree):
    old, new = pair('wait_parser', {'platforms': ['instagram', 'x', 'pinterest'], 'lines': WAIT_LINES},
                    og_tmp, child_env, old_tree)
    assert declared('v018-wait-hours', old, new, lines=WAIT_LINES), (old, new)


def test_scheduler_state_has_only_site_waits_and_fail_safe(og_tmp, child_env, old_tree):
    old, new = pair('state18', {}, og_tmp, child_env, old_tree)
    assert declared('v018-site-cooldown', old['export'], new['export']), (old, new)
    assert declared('v018-waits-fail-safe', {k: v for k, v in old.items() if k != 'export'},
                    {k: v for k, v in new.items() if k != 'export'})


def test_subscriptions_keep_rows_and_refuse_read_only_mutation(og_tmp, child_env, old_tree):
    old, new = pair('subscriptions18', {}, og_tmp, child_env, old_tree)
    assert old['backup'] is new['backup'] is False, (old, new)  # only explicit removals create the dedicated backup
    assert old['save_result'] is True, old
    assert declared('v018-subs-durable', old, new), (old, new)
    changed_row = copy.deepcopy(new['rows'])
    changed_row[0]['name'] = 'unexpected row mutation'
    for field, value in [('backup', True), ('rows', new['rows'][:-1]), ('rows', changed_row),
                         ('count', 3), ('save_result', True), ('read_only_unchanged', False)]:
        bad = copy.deepcopy(new)
        bad[field] = value
        assert not declared('v018-subs-durable', old, bad), (field, bad)
    for field, value in [('backup', True), ('save_result', False)]:
        bad_old = copy.deepcopy(old)
        bad_old[field] = value
        assert not declared('v018-subs-durable', bad_old, new), (field, bad_old)


def test_bulk_existing_builtin_batches_keep_results(og_tmp, child_env, old_tree):
    old, new = pair('bulk_schema', {}, og_tmp, child_env, old_tree)
    assert declared('v018-bulk-site', old, new), P16.diff_paths(old, new)


def test_bulk_database_keeps_claims_pause_and_resume_both_ways(og_tmp, child_env, old_tree):
    old, new = pair('bulk_make', {'batches': P16.BULK_BATCHES}, og_tmp, child_env, old_tree)
    assert old['view'] == new['view'], P16.diff_paths(old['view'], new['view'])
    a, b = pair('bulk_read', {'paths': {'old': old['path'], 'new': new['path']}},
                og_tmp / 'read', child_env, old_tree)
    assert a['old'] == b['old'] == a['new'] == b['new'], P16.diff_paths(a, b)


def test_auto_update_only_old_platforms_keep_their_decision(og_tmp, child_env, old_tree):
    old, new = pair('no_kernel_update', {'platforms': ['instagram', 'x', 'bilibili', 'bluesky', 'sites']},
                    og_tmp, child_env, old_tree)
    assert declared('v018-no-kernel-update', old, new), (old, new)


def test_paste_edit_and_undo_are_identical_on_standing_inputs(og_tmp, child_env, old_tree):
    texts = ['https://www.instagram.com/nasa/', 'hello https://x.com/alice/status/1',
             'https://www.instagram.com/nasa/\nhttps://www.instagram.com/esa/']
    old, new = pair('paste', {'texts': texts}, og_tmp, child_env, old_tree)
    assert new == old, P16.diff_paths(old, new)


def test_bare_host_and_archive_categories_have_real_positive_witnesses(og_tmp, child_env, old_tree):
    bare = '看看 bsky.app/profile/alice.example 分享给你'
    archive = 'web.archive.org/web/2024/https://www.instagram.com/p/AbCdEfGhI/'
    a, b = pair('routes18', {'links': [], 'texts': [bare, archive]}, og_tmp, child_env, old_tree)
    assert declared('v018-bare-hosts', a['texts'][bare], b['texts'][bare], text=bare)
    assert declared('v018-archive-wrapper', a['texts'][archive], b['texts'][archive], text=archive)


def test_review_observations_have_only_the_two_explicit_safety_corrections(og_tmp, child_env, old_tree):
    a, b = pair('observations', {}, og_tmp, child_env, old_tree)
    assert declared('v018-manual-permanent-retry', a['retry'], b['retry'])
    assert declared('v018-summary-retains-removed', a['summary'], b['summary'])


def test_editor_subpage_identity_does_not_change_route_keys(og_tmp, child_env, old_tree):
    pairs = [('https://x.com/nasa/likes', 'https://x.com/nasa'),
             ('https://www.youtube.com/@nasa/videos', 'https://www.youtube.com/@nasa/shorts'),
             ('https://www.instagram.com/nasa/reels/', 'https://www.instagram.com/nasa/'),
             ('https://www.instagram.com/nasa/tagged/', 'https://www.instagram.com/nasa/')]
    a, b = pair('paste_identity', {'pairs': pairs}, og_tmp, child_env, old_tree)
    assert declared('v018-paste-subpage-identity', a, b, pairs=pairs), (a, b)


def test_folders_preserve_old_identity_and_only_add_top_level_platform_names(og_tmp, child_env, old_tree):
    paths = ['instagram/alice/20260101_ABC123_1.jpg', 'instagram/twitch/20260101_ABC123_1.jpg',
             'youtube/alice/20260101_AbCdEfGhI01_title.mp4', 'sites/a.example/alice/20260101_123_1.jpg',
             'niconico/alice/20260101_sm9_title.mp4', 'pinterest/alice/20260101_123_1.jpg',
             'twitch/alice/20260101_123_title.mp4', 'tumblr/alice/20260101_123_1.jpg']
    old, new = pair('folders', {'paths': paths}, og_tmp, child_env, old_tree)
    for path in paths:
        if path.split('/')[0] not in RULES.NEW:
            assert new[path] == old[path], path
        else:
            expected = copy.deepcopy(old[path])
            expected['top'] = True
            expected['platform'] = path.split('/')[0]
            assert new[path] == expected, (path, old[path], new[path])


def test_settings_roundtrip_only_appends_new_platform_table_keys(og_tmp, child_env, old_tree):
    from tests.tools.v019_settings_rules import legacy_document
    old, new = pair('settings_write', {'old': P16.SETTINGS_OLD, 'new': P16.SETTINGS_NEW},
                    og_tmp, child_env, old_tree)
    a, b = json.loads(old['file']), json.loads(new['file'])
    assert declared('v018-settings-platforms', a, legacy_document(b)), P16.diff_paths(a, b)
    written = b
    a, b = pair('settings_read', {'files': {'old': old['file'], 'new': new['file']}},
                og_tmp / 'read', child_env, old_tree)
    assert b['old']['errors'] == []
    assert b['old']['saved']['onboarding_state'] == b['new']['saved']['onboarding_state'] == ''
    added = set(written['bulk_pacing']) - set(a['old']['saved']['bulk_pacing'])
    assert a['new']['errors'] == [f'bulk_pacing.{p}（未知平台，已忽略）' for p in sorted(added)]
    expected_down = copy.deepcopy(a['old']['saved'])
    for field in P16.PLATFORM_TABLES:
        expected_down[field].update({p: value for p, value in written[field].items() if p not in expected_down[field]})
    if isinstance(expected_down.get('out_dir'), str) and expected_down['out_dir'].endswith('\\Downloads\\OmniGrab'):
        # v0.91 (declared): the fresh default download folder follows the product rename
        # (a migrated user keeps the existing folder); the new document carries the new name.
        expected_down['out_dir'] = expected_down['out_dir'][: -len('OmniGrab')] + 'COZONE'
    assert a['new']['saved'] == expected_down
    old_saved, new_saved = b['old']['saved'], b['new']['saved']
    if isinstance(old_saved.get('out_dir'), str) and old_saved['out_dir'].endswith('\\Downloads\\OmniGrab'):
        # v0.91 (declared): the only out_dir difference between the old-written and the
        # new-written document is the renamed fresh default; loading keeps either folder.
        old_saved = {**old_saved, 'out_dir': old_saved['out_dir'][: -len('OmniGrab')] + 'COZONE'}
    assert old_saved == new_saved


def test_worker_guard_and_explicit_unknown_pages_are_narrow(og_tmp, child_env, old_tree):
    data = {'source': 'https://v.douyin.com/cross/', 'target': 'https://www.instagram.com/p/AbCdEfGhI/'}
    old, new = pair('worker_guard', data, og_tmp, child_env, old_tree)
    assert declared('v018-short-guard', old, new, **data), (old, new)
    links = ['https://x.com/home', 'https://x.com/explore', 'https://x.com/i/communities/123',
             'https://x.com/i/lists/123', 'https://x.com/i/user/123']
    old, new = pair('unknown_pages', {'links': links}, og_tmp, child_env, old_tree)
    for url in links:
        if url in ('https://x.com/home', 'https://x.com/explore'):
            assert declared('v018-unknown-pages', old[url], new[url], url=url)
        else:
            assert old[url] == new[url]
    old, new = pair('x_unknown_engine', {'links': links}, og_tmp, child_env, old_tree)
    for url in links:
        if url in ('https://x.com/home', 'https://x.com/explore'):
            assert declared('v018-unknown-pages', old[url], new[url], url=url)
        else:
            assert old[url] == new[url] == {'calls': 1, 'error': ''}


def test_worker_known_content_events_stay_byte_identical(og_tmp, child_env, old_tree):
    links = ['https://www.instagram.com/nasa/', 'https://x.com/alice/status/123',
             'https://www.tiktok.com/@alice/video/1234567890123456789',
             'https://www.youtube.com/watch?v=dQw4w9WgXcQ', 'https://weibo.com/u/1234567890']
    old, new = pair('worker', {'links': links}, og_tmp, child_env, old_tree)
    assert new == old, P16.diff_paths(old, new)


def test_category_rejects_unknown_case_and_a_lost_link():
    for name in RULES.ACCEPTORS:
        assert not BD.CATEGORIES[name].test({'case': {}, 'rec': {}}, {'case': {}, 'rec': {}})
    text = 'https://www.instagram.com/a/?igsh=YWJjZA==https://x.com/alice/status/1'
    old = [text]
    good = ['https://www.instagram.com/a/?igsh=YWJjZA==', 'https://x.com/alice/status/1']
    assert declared('v018-link-ends', old, good, text=text)
    for bad in [[], good[:1], good + ['https://invented.example/a']]:
        assert not declared('v018-link-ends', old, bad, text=text)


def test_legacy_mutant_tables_and_release_references_cannot_drift():
    assert (BD.RELEASE_REF, BD.V015_REF, BD.V013_REF) == ('a1f8978', '6c76890', '64574b0')

    def mutant_table(source):
        node = next(n for n in ast.parse(source).body if isinstance(n, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == 'MUTANTS' for t in n.targets))
        return ast.literal_eval(node.value)

    for name, ref_attr in [('test_v014_pins.py', 'V013_REF'), ('test_v016_pins.py', 'V015_REF')]:
        current = (ROOT / 'tests' / name).read_text('utf-8')
        original = subprocess.check_output(['git', 'show', 'a1f8978:tests/' + name], cwd=ROOT).decode('utf-8')
        archived = mutant_table(original)
        projected = {}
        for key, (relative, before, after) in archived.items():
            assert relative.startswith(f'{ARCHIVE_PACKAGE}/'), relative
            projected[key] = (f'{CURRENT_PACKAGE}/{relative.split("/", 1)[1]}', before, after)
        assert mutant_table(current) == projected, name
        fn = next(n for n in ast.parse(current).body if isinstance(n, ast.FunctionDef) and n.name == '_old_tree')
        calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr == 'tree_for_ref']
        assert len(calls) == 1 and isinstance(calls[0].args[0], ast.Attribute)
        assert calls[0].args[0].attr == ref_attr


def test_verify_watchdog_predicate_cannot_hide_outcome_or_wording_mutants():
    from tests.tools.diff_categories.v018_g2 import VERIFY_LOG, VERIFY_NOTICE
    case = {'inputs': {'kind': 'need_verify', 'end': 'watchdog'}}
    a = {'status': 'queued', 'counts': [0, 0, 0],
         'logs': [['error', '下载进程 30 分钟没有任何输出，结束进程（稍后自动重试）']], 'notices': []}
    b = dict(a, logs=a['logs'] + [VERIFY_LOG], notices=[VERIFY_NOTICE])
    category = BD.CATEGORIES['v018-verify-before-watchdog']
    assert category.test({'case': case, 'rec': a}, {'case': case, 'rec': b})
    for key, val in [('status', 'done'), ('counts', [1, 0, 0]), ('logs', a['logs']), ('notices', [])]:
        bad = dict(b, **{key: val})
        assert not category.test({'case': case, 'rec': a}, {'case': case, 'rec': bad})


# These are new mutations owned by this round. The old v014/v016 mutations retain their exact targets and text.
MUTANTS = [
    ('registry', 'cozone/core/platforms.py', '_p(3, "weibo", "微博", "微",',
     '_p(3, "weibo", "微博改", "微",', 'registry18', {}),
    ('link_ends', 'cozone/core/router.py', 'split = parameter.count("=") >= 2',
     'split = parameter.count("=") >= 4', 'routes18', {'links': [], 'texts': [
         'https://www.instagram.com/a/?igsh=YWJjZA==https://x.com/alice/status/1']}),
    ('short_hops', 'cozone/core/router.py', 'if not is_short_url(cur) or cur in seen:',
     'if cur in seen:', 'short_hops', {'cases': SHORT_CASES}),
    ('wait_parser', 'cozone/core/task_state.py', 'float(hours[1]) * 3600',
     'float(hours[1]) * 360', 'wait_parser', {'platforms': ['instagram', 'x'], 'lines': WAIT_LINES}),
    ('site_cooldown', 'cozone/core/scheduler.py', 'SITE_COOLDOWN_KEY = "site_cooldown"',
     'SITE_COOLDOWN_KEY = "site_cooldown_changed"', 'state18', {}),
    ('waits_safe', 'cozone/core/scheduler_gates.py',
     'self._unread_wait_until = max(self._cool_until("instagram"), now + _sched_mod().SOFT_BLOCK_WAITS[0])',
     'self._unread_wait_until = max(self._cool_until("instagram"), now + _sched_mod().SOFT_BLOCK_WAITS[0] + 1)',
     'state18', {}),
    ('subscriptions', 'cozone/core/subscriptions.py', 'if self.read_only or subscribe_problem(url):',
     'if subscribe_problem(url):', 'subscriptions18', {}),
    ('no_kernel', 'cozone/core/scheduler_runner.py',
     'if not (_registry.is_known(platform) and _registry.info(platform).auto_update):',
     'if not _registry.is_known(platform):', 'no_kernel_update', {'platforms': ['instagram', 'bluesky', 'sites']}),
    ('unknown_pages', 'cozone/core/router.py',
     '"x": {"", "home", "explore", "search", "hashtag", "notifications", "messages", "settings", "compose"}',
     '"x": {"", "explore", "search", "hashtag", "notifications", "messages", "settings", "compose"}',
     'unknown_pages', {'links': ['https://x.com/home']}),
    ('short_guard', 'cozone/core/worker.py',
     'raise PermanentError(f"这个短链接指向 {label} 的内容，请直接粘贴展开后的链接：{final}")',
     'raise PermanentError(f"改错提示：{final}")', 'worker_guard',
     {'source': 'https://v.douyin.com/cross/', 'target': 'https://www.instagram.com/p/AbCdEfGhI/'}),
    ('archive', 'cozone/core/router.py', "lambda m: 'https://' + m.group(0), raw, flags=re.I)",
     "lambda m: m.group(0), raw, flags=re.I)", 'routes18', {'links': [], 'texts': [
         'web.archive.org/web/2024/https://www.instagram.com/p/AbCdEfGhI/']}),
    ('semantic', 'cozone/gui/theme.py',
     'SEMANTIC_COLORS.setdefault(_p.key, (TOKENS["light"][f"platform:{_p.key}"],',
     'SEMANTIC_COLORS.setdefault(_p.key, (TOKENS["dark"][f"platform:{_p.key}"],', 'registry18', {}),
]


@pytest.mark.parametrize('mutation', MUTANTS, ids=[m[0] for m in MUTANTS])
def test_real_single_line_mutants_cannot_hide_in_a_declaration(mutation, og_tmp, child_env, old_tree):
    name, rel, before, after, pin, data = mutation
    dest = og_tmp / ('mutant_' + name)
    BD.make_text_mutant(dest, rel, before, after)
    a, b = run_pin(pin, data, og_tmp / 'probe', child_env, old_tree, new_tree=dest)
    if name == 'registry':
        accepted = declared('v018-new-platforms', a['registry'], b['registry'])
    elif name == 'semantic':
        keys = ('instagram', 'x', 'threads', 'weibo', 'bilibili', 'douyin', 'tiktok', 'xiaohongshu', 'youtube', 'bt')
        views = [{'semantic': {k: record['semantic'][k] for k in keys},
                  'tokens': {m: {'platform:' + k: colors['platform:' + k] for k in keys}
                             for m, colors in record['tokens'].items()}} for record in (a, b)]
        accepted = declared('v018-semantic-colors', *views)
    elif name == 'link_ends':
        text = data['texts'][0]
        accepted = declared('v018-link-ends', a['texts'][text], b['texts'][text], text=text)
    elif name == 'short_hops':
        case = SHORT_CASES[0]
        accepted = declared('v018-short-hops', a[case['name']], b[case['name']], **case)
    elif name == 'wait_parser':
        accepted = declared('v018-wait-hours', a, b, lines=WAIT_LINES)
    elif name == 'site_cooldown':
        accepted = declared('v018-site-cooldown', a['export'], b['export'])
    elif name == 'waits_safe':
        accepted = declared('v018-waits-fail-safe', {k: v for k, v in a.items() if k != 'export'},
                            {k: v for k, v in b.items() if k != 'export'})
    elif name == 'subscriptions':
        accepted = declared('v018-subs-durable', a, b)
    elif name == 'no_kernel':
        accepted = declared('v018-no-kernel-update', a, b)
    elif name == 'short_guard':
        accepted = declared('v018-short-guard', a, b, **data)
    elif name == 'archive':
        text = data['texts'][0]
        accepted = declared('v018-archive-wrapper', a['texts'][text], b['texts'][text], text=text)
    else:
        accepted = declared('v018-unknown-pages', a['https://x.com/home'], b['https://x.com/home'],
                            url='https://x.com/home')
    assert not accepted, (name, a, b)
