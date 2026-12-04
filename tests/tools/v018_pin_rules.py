"""Narrow predicates for independent v0.18 pins. They never execute candidate product functions.

Records are {case: {pin, ...}, rec: observed JSON}. A category only sees its documented projection,
so unrelated fields are compared strictly by the caller. Model drivers never enable these predicates.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import re
from urllib.parse import urlsplit, urlunsplit

NEW = ('niconico', 'pinterest', 'twitch', 'tumblr')
FIELDS = ('short_profiles', 'ascii_links', 'case_keys', 'account_id', 'eta', 'auto_update',
          'naming', 'links', 'engine_text')


def new_platforms(case, a, b):
    from tests.test_contracts_v018_platforms import V018_ROWS, V018_SAFE
    help_path = Path(__file__).resolve().parents[1] / 'fixtures/v018/registry-help.json'
    help_fields = json.loads(help_path.read_text('utf-8'))
    old = {p['key']: p for p in a}
    new = {p['key']: p for p in b}
    added = [p for p in NEW if p in new]
    if added != list(case.get('enabled', NEW)):
        return False
    if [p['key'] for p in b] != [p['key'] for p in a[:-1]] + added + ['sites']:
        return False
    for key, p in old.items():
        q = copy.deepcopy(new.get(key, {}))
        if key == 'sites':
            q['order'] = p['order']
        if key == 'bluesky':
            if q.get('colors') != ['#019bc2', '#016883']:
                return False
            q['colors'] = p['colors']
        for field in FIELDS:
            expected = {'short_profiles': key in ('douyin', 'tiktok', 'xiaohongshu', 'bilibili', 'weibo'),
                        'ascii_links': key not in ('weibo', 'youtube', 'bt', 'sites'),
                        'case_keys': key == 'youtube', 'account_id': '',
                        'eta': key in ('youtube', 'bilibili'),
                        'auto_update': key not in ('bluesky', 'sites'),
                        'naming': '', 'links': '', 'engine_text': ''}[field]
            if field in ('naming', 'links', 'engine_text'):
                if q.get(field) != help_fields[key][field]:
                    return False
            elif q.get(field) != expected:
                return False
            q.pop(field, None)
        for rule in q.get('rules', []):
            for field in ('host', 'ident_template', 'section'):
                if rule.pop(field, None) != '':
                    return False
        if q != p:
            return False
    for key in added:
        p = new[key]
        expected = json.loads(json.dumps(dict(V018_ROWS[key], **V018_SAFE)))
        if any(p.get(k) != v for k, v in expected.items()):
            return False
        if any(p.get(k) != v for k, v in help_fields[key].items()):
            return False
    return set(new) == set(old) | set(added)


def _url_key(url):
    s = url.strip()
    try:
        p = urlsplit(s if '://' in s else 'https://' + s)
        if not p.hostname:
            return s
        auth, sep, host = p.netloc.rpartition('@')
        netloc = auth + sep + host.lower() if sep else p.netloc.lower()
        return urlunsplit((p.scheme.lower(), netloc, p.path.rstrip('/'), p.query, ''))
    except ValueError:
        return s


def identity(case, a, b):
    if a.get('platform') not in ('unknown', 'sites') or b.get('platform') != a.get('platform'):
        return False
    want = copy.deepcopy(a)
    keys = set(a) & {'url_key', 'sub_key'}
    if not keys:
        return False
    for key in keys:
        want[key] = _url_key(case['url'])
    return b == want


def dry_finish(case, a, b):
    if not a.get('case') or a.get('case') != b.get('case'):
        return False
    if len(a.get('made', [])) != 1:
        return False
    params = a['made'][0]['params']
    if params.get('skip_download') is not True or ('simulate' in params and params['simulate'] is not True):
        return False
    want = copy.deepcopy(a)
    want['made'][0]['params']['simulate'] = True
    want['made'][0]['pps'].append(['_DryFinish', 'after_video'])
    return b == want


def site_subscription_refusal(case, a, b):
    if (a.get('platform') != 'unknown' or b.get('platform') != 'unknown'
            or a.get('subscribe_problem') != '不是支持的平台链接'):
        return False
    want = copy.deepcopy(a)
    want['subscribe_problem'] = '其他网站的这个链接暂不支持订阅'
    return identity(case, want, b)


def new_hosts(case, a, b):
    from tests.test_contracts_v018_router import TABLE
    row = next((row for row in TABLE if row[0] == case['url']), None)
    if row is None:
        return False
    url, platform, kind, ident, tab, section, canonical = row
    return (a == {'url': url, 'platform': 'unknown', 'kind': 'unknown', 'ident': '', 'tab': '', 'section': ''}
            and b == {'url': canonical or url, 'platform': platform, 'kind': kind, 'ident': ident,
                      'tab': tab, 'section': section})


def link_ends(case, a, b):
    from tests.test_v018_link_ends import link_ends_declared_v018
    return link_ends_declared_v018(a, b, text=case['text'])


def bare_hosts(case, a, b):
    return bool(re.search(r'(?<![\w/@])(?:bsky\.app|nicovideo\.jp|nico\.ms|pin\.it|clips\.twitch\.tv|'
                          r'staff\.tumblr\.com)/', case['text'])) and link_ends(case, a, b)


def archive_wrapper(case, a, b):
    from tests.test_v018_link_ends import archive_wrapper_declared_v018
    return archive_wrapper_declared_v018(a, b, text=case['text']) is True


def short_hops(case, a, b):
    # Inputs contain a literal redirect graph; the endpoint must stay the same while fewer pages are requested.
    edges = dict(case['edges'])
    url, seen, calls = case['url'], set(), []
    while url in edges and url not in seen:
        seen.add(url)
        calls.append(url)
        url = edges[url]
    # These pins use one known short host followed by a content page. The content page must never be requested.
    return (a.get('value') == url and b == {'value': url, 'calls': calls}
            and a.get('calls') == calls + [url])


def wait_hours(case, a, b):
    if not isinstance(a, dict) or set(a) != set(b):
        return False
    want = copy.deepcopy(a)
    for platform, values in want.items():
        for i, line in enumerate(case['lines']):
            match = re.search(r'Waiting for (\d+)h(?: (\d+)min)? .*rate.?limit', line, re.I)
            seconds = int(match[1]) * 3600 + int(match[2] or 0) * 60 if match else None
            if seconds is None and platform != 'instagram':
                match = re.search(r'Waiting for (\d+) seconds \((?:429 )?Too Many Requests\)', line)
                seconds = int(match[1]) if match else None
            if seconds is not None:
                values[i] = min(seconds, 86400 if platform == 'tumblr' else 21600)
    return b == want


def site_cooldown(case, a, b):
    want = copy.deepcopy(a)
    want['site_cooldown'] = {'a.example': 1800000120.0}
    return b == want


def waits_fail_safe(case, a, b):
    return a == {'missing': {}, 'locked': {}, 'none': {}} and b == {
        'missing': {}, 'locked': {'instagram': 1800001800.0}, 'none': {'instagram': 1800001800.0}}


def subs_durable(case, a, b):
    want = copy.deepcopy(a)
    want.update(read_only_unchanged=True, save_result=False, count=2)
    return (len(a.get('rows', [])) == 2 and a.get('count') == 3 and a.get('read_only_unchanged') is False
            and a.get('backup') is False and a.get('save_result') is True
            and b == want)


def bulk_site(case, a, b):
    want = copy.deepcopy(a)
    cols = want.get('schema', {}).get('bulk_items', [])
    if 'site' in cols:
        return False
    cols.append('site')
    want['schema']['bulk_batches'].extend(['invalid_reasons', 'undecided'])
    return b == want


def settings_platforms(case, a, b):
    want = copy.deepcopy(a)
    defaults = {'limits': {p: 1 for p in NEW},
                'sleep': dict(zip(NEW, (3.0, 2.0, 1.0, 2.0), strict=True)),
                'proxy_policy': {p: 'global' for p in NEW}, 'proxy_custom': {p: '' for p in NEW},
                'quality_cap': {p: 0 for p in NEW},
                'cookies': {p: {'mode': 'auto', 'browser': 'firefox', 'file': ''} for p in NEW},
                'bulk_pacing': {p: {'gap_s': gap, 'daily_cap': cap} for p, gap, cap in (
                    ('niconico', [10, 20], 0), ('pinterest', [5, 10], 300),
                    ('twitch', [10, 20], 0), ('tumblr', [5, 10], 200))}}
    for field, values in defaults.items():
        want[field].update(values)
    return b == want


def no_kernel(case, a, b):
    return set(a) == set(b) and all(b[p] is (False if p in ('bluesky', 'sites', *NEW) else a[p]) for p in a)


def bluesky_colour(case, a, b):
    return a == ['#d18ef6', '#872eb8'] and b == ['#019bc2', '#016883']


def semantic_colours(case, a, b):
    # The projection includes only the ten old platforms. Their token colours themselves must not move.
    return (a['tokens'] == b['tokens'] and set(a['semantic']) == set(b['semantic'])
            and b['semantic'] == {p: [b['tokens']['light']['platform:' + p],
                                     b['tokens']['dark']['platform:' + p]] for p in a['semantic']})


def unknown_pages(case, a, b):
    if case['url'] not in ('https://x.com/home', 'https://x.com/explore'):
        return False
    why = '这个页面不能下载（不是主页、作品或合集链接）'
    return ((a == '' and b == why) or
            (a == {'calls': 1, 'error': ''} and b == {'calls': 0, 'error': f'X / Twitter：{why}，未下载任何内容'}))


def short_guard(case, a, b):
    refusal = '这个短链接指向 Instagram 的内容，请直接粘贴展开后的链接：' + case['target']
    return (case['source'] == 'https://v.douyin.com/cross/'
            and case['target'] == 'https://www.instagram.com/p/AbCdEfGhI/'
            and a == {'engine': [['instagram', case['target']]], 'error': ''}
            and b == {'engine': [], 'error': refusal})


def manual_retry(case, a, b):
    want = copy.deepcopy(a)
    for reason in ('', 'other'):
        if a[reason] != {'key': 'deleted', 'label': '已删除', 'retryable': False}:
            return False
        want[reason] = {'key': 'manual', 'label': '需手动处理', 'retryable': False}
    return b == want


def removed_summary(case, a, b):
    want = copy.deepcopy(a)
    for finished, row in want.items():
        if row['total'] != 0 or row['needs'] != 0 or row['new_files'] != 0 or any(row['counts'].values()):
            return False
        row['total'] = 1
        row['counts']['ok' if finished == 'True' else 'waiting'] = 1
        row['new_files'] = 2 if finished == 'True' else 0
    return b == want


def paste_subpages(case, a, b):
    allowed = {('https://x.com/nasa/likes', 'https://x.com/nasa'),
               ('https://www.youtube.com/@nasa/videos', 'https://www.youtube.com/@nasa/shorts'),
               ('https://www.instagram.com/nasa/reels/', 'https://www.instagram.com/nasa/'),
               ('https://www.instagram.com/nasa/tagged/', 'https://www.instagram.com/nasa/')}
    pairs = case['pairs']
    if len(a) != len(b) or len(a) != len(pairs):
        return False
    for pair, old, new in zip(pairs, a, b, strict=True):
        first, second = pair
        if tuple(pair) not in allowed or old['keys'] != new['keys']:
            return False
        if old != {'text': first + '\n', 'first': [1, 0], 'second': [0, 1], 'keys': old['keys']}:
            return False
        if new != {'text': first + '\n' + second + '\n', 'first': [1, 0], 'second': [1, 0], 'keys': old['keys']}:
            return False
    return True


ACCEPTORS = {'v018-new-platforms': new_platforms, 'v018-new-hosts': new_hosts,
             'v018-link-ends': link_ends, 'v018-bare-hosts': bare_hosts,
             'v018-short-hops': short_hops, 'v018-short-guard': short_guard, 'v018-unknown-pages': unknown_pages,
             'v018-site-cooldown': site_cooldown, 'v018-waits-fail-safe': waits_fail_safe,
             'v018-subs-durable': subs_durable, 'v018-bulk-site': bulk_site, 'v018-wait-hours': wait_hours,
             'v018-semantic-colors': semantic_colours, 'v018-bluesky-colour': bluesky_colour,
             'v018-no-kernel-update': no_kernel, 'v018-bulk-site-url-identity': identity}
ACCEPTORS['v018-archive-wrapper'] = archive_wrapper
ACCEPTORS['v018-settings-platforms'] = settings_platforms
ACCEPTORS['v018-manual-permanent-retry'] = manual_retry
ACCEPTORS['v018-summary-retains-removed'] = removed_summary
ACCEPTORS['v018-paste-subpage-identity'] = paste_subpages
ACCEPTORS['v018-dry-run-after-video'] = dry_finish
ACCEPTORS['v018-sites-subscribe-refusal'] = site_subscription_refusal


def accept(name, old, new):
    if old.get('case') != new.get('case') or not old.get('case', {}).get('pin'):
        return False
    return ACCEPTORS[name](old['case'], old['rec'], new['rec'])
