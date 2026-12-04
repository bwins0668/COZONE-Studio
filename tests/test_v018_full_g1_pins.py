"""Historical pin migrations stay limited to the declared v0.18 fields and actual dry-run driver."""
import copy

from tests import test_v014_pins as P14
from tests import test_v016_pins as P16
from tests.tools.v018_pin_rules import dry_finish, site_subscription_refusal


def test_real_historical_dry_run_rows_have_only_the_declared_hook(og_tmp, child_env):
    old, new = P14.run_pin('ytdl', {'cases': P14.ytdl_cases()}, og_tmp, child_env)
    dry_rows = 0
    for a, b in zip(old, new, strict=True):
        if a['made'][0]['params'].get('skip_download') is not True:
            assert a == b, P16.diff_paths(a, b)
            continue
        dry_rows += 1
        x, y = copy.deepcopy(a), copy.deepcopy(b)
        old_pp, new_pp = x['made'][0].pop('pps'), y['made'][0].pop('pps')
        assert dry_finish({}, a, b), (a['case'], P16.diff_paths(x, y), old_pp, new_pp)
        for field, value in [('trim_file_name', 119), ('simulate', False)]:
            broken = copy.deepcopy(b)
            broken['made'][0]['params'][field] = value
            assert not dry_finish({}, a, broken)
        broken = copy.deepcopy(b)
        broken['made'][0]['pps'][-1][1] = 'pre_process'
        assert not dry_finish({}, a, broken)
    assert dry_rows > 0, 'the real reference probe must exercise dry-run hooks, not only unchanged rows'


def test_actual_unknown_site_refusal_keeps_all_route_fields_frozen(og_tmp, child_env):
    urls = P14.route_links()
    old, new = P14.run_pin('routes', {'links': urls, 'texts': []}, og_tmp, child_env)
    changed = []
    for url in urls:
        a, b = old['links'][url], new['links'][url]
        if (a.get('platform') != 'unknown' or b.get('platform') != 'unknown'
                or a.get('subscribe_problem') == b.get('subscribe_problem')):
            continue
        changed.append(url)
        assert site_subscription_refusal({'url': url}, a, b), (
            url, a['subscribe_problem'], b['subscribe_problem'], P16.diff_paths(a, b))
        for field in ('key', 'legacy_key', 'sub_legacy_key', 'subscribe_problem'):
            broken = copy.deepcopy(b)
            broken[field] += 'changed'
            assert not site_subscription_refusal({'url': url}, a, broken)
    assert changed, 'the real historical corpus must exercise cached site-refusal changes'


def test_archive_declaration_keeps_an_adjacent_live_url_separate():
    from tests.test_contracts_v017_platforms import ref_links
    from tests.test_v018_link_ends import link_ends_declared_v018

    inner = 'https://www.instagram.com/p/AbCdEfGhI/'
    extra = 'https://twitter.com/intent/user?user_id=123'
    archive = 'https://web.archive.org/web/2024/' + inner
    text = archive.removeprefix('https://') + ',' + extra
    old, want = ref_links(text), [archive, extra]
    assert link_ends_declared_v018(old, want, text=text)
    assert not link_ends_declared_v018(old, [archive], text=text)
    assert not link_ends_declared_v018(old, [inner, extra], text=text)
