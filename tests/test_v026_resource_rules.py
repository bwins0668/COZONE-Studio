import copy
import hashlib
import json
from pathlib import Path

import pytest

from cozone.core.resource_rules import (additional_source_ids, build_search_url, load_additional_catalog,
                                         load_builtin_catalog, load_legacy_builtin_catalog, parse_catalog)


def test_real_catalog_and_sanitized_provenance():
    catalog = load_legacy_builtin_catalog()
    assert len(catalog.sources) == 28
    assert sum(s.enabled for s in catalog.sources) == 23
    assert catalog.metadata['version'] == '20260916'
    assert len(json.loads(catalog.metadata['api_rows_json'])) == 1
    assert len(json.loads(catalog.metadata['source_rows_json'])) == 28
    assert 'fn.pc936.com' not in str(catalog.metadata)
    assert catalog.metadata['respool_sha256'] == '997d6bbac4a55e9ac8d45bcb5ccea795a00d660931cbc01779de8abe59ac8d89'
    mapping = next(s for s in catalog.sources if s.name == 'CLKD').api
    assert mapping.list_path == 'data.list' and mapping.hot_field == ''
    browser = [s for s in catalog.sources if s.browser_required]
    assert len(browser) == 4 and all(not s.enabled and s.note == '动态网页资源，需要隔离浏览器；在线可用性未验证' for s in browser)
    assert [s.web2 for s in browser] == ['TRUE/FALSE', 'TRUE/FALSE', 'TRUE/TRUE', 'TRUE/FALSE']
    assert next(s for s in catalog.sources if s.name == '3MAG').fixed_rules is None
    assert next(s for s in catalog.sources if s.name == '1024BT').fixed_rules is True


def test_additional_catalog_retains_original_28_bytes_and_every_dto_field():
    from cozone.core import resource_rules

    legacy, combined, extra = load_legacy_builtin_catalog(), load_builtin_catalog(), load_additional_catalog()
    path = Path(resource_rules.__file__).parent.parent / 'resources' / 'resource-catalog.json'
    assert hashlib.sha256(path.read_bytes()).hexdigest() == '9ec74ac3a7cdab961d78161db21390203fd40c053cdb397cb621e3efaceacc7d'
    raw = json.dumps([source.to_dict() for source in legacy.sources], ensure_ascii=False,
                     sort_keys=True, separators=(',', ':')).encode('utf-8')
    assert hashlib.sha256(raw).hexdigest() == 'cdb81daf0216462c83b6b6e2b0c05ab06e8ef567dac8b7c631dffcf30df4e028'
    assert len(legacy.sources) == 28 and combined.sources[:28] == legacy.sources
    assert len(combined.sources) == 35 and len(extra.sources) == 7
    assert len({source.id for source in combined.sources}) == 35
    assert all(combined.metadata[key] == value for key, value in legacy.metadata.items())
    assert additional_source_ids() == tuple(source.id for source in extra.sources)
    provenance = json.loads(extra.metadata['additional_provenance_json'])
    assert set(provenance) == set(additional_source_ids())
    assert all(provenance[source.id]['availability'] == 'verified' for source in extra.sources if source.enabled)
    assert {source.name for source in extra.sources} == {'Bitsearch API', 'Nyaa', 'LinuxTracker', 'TorrentsCSV', 'APIbay', 'Torlock', 'nekoBT'}


@pytest.mark.parametrize('case', ('duplicate', 'legacy_id', 'unverified_enabled', 'missing_evidence', 'schema_bool'))
def test_additional_catalog_refuses_duplicate_ids_and_unsupported_verification(tmp_path, monkeypatch, case):
    from cozone.core import resource_rules

    original = Path(resource_rules.__file__).parent.parent / 'resources'
    data = json.loads((original / 'resource-catalog-extra.json').read_text(encoding='utf-8'))
    data = copy.deepcopy(data)
    if case == 'duplicate':
        data['sources'].append(data['sources'][0])
    elif case == 'legacy_id':
        before = data['sources'][0]['id']
        ident = load_legacy_builtin_catalog().sources[0].id
        data['sources'][0]['id'] = ident
        data['provenance'][ident] = data['provenance'].pop(before)
    elif case == 'unverified_enabled':
        data['provenance'][data['sources'][0]['id']]['availability'] = 'unverified'
    elif case == 'missing_evidence':
        data['provenance'][data['sources'][0]['id']].pop('response_sha256')
    else:
        data['schema'] = True
    resources = tmp_path / 'cozone' / 'resources'
    resources.mkdir(parents=True)
    (resources / 'resource-catalog.json').write_bytes((original / 'resource-catalog.json').read_bytes())
    (resources / 'resource-catalog-extra.json').write_text(json.dumps(data), encoding='utf-8')
    monkeypatch.setattr(resource_rules, '__file__', str(tmp_path / 'cozone' / 'core' / 'resource_rules.py'))
    with pytest.raises(ValueError):
        load_additional_catalog()


def test_first_batch_only_sources_never_invent_page_or_cursor_queries():
    by_name = {source.name: source for source in load_additional_catalog().sources}
    for name in ('Nyaa', 'TorrentsCSV', 'APIbay', 'nekoBT'):
        assert 'ubuntu' in build_search_url(by_name[name], 'ubuntu', 1)
        with pytest.raises(ValueError, match='does not support'):
            build_search_url(by_name[name], 'ubuntu', 2)


@pytest.mark.parametrize('name', ('Bitsearch API', 'Nyaa', 'LinuxTracker', 'TorrentsCSV', 'APIbay', 'Torlock', 'nekoBT'))
def test_each_additional_source_has_an_offline_search_and_identity_contract(name):
    from cozone.core.resource_parsers import parse_detail, parse_page

    path = Path(__file__).parent / 'fixtures' / 'v026_catalog_matrix' / 'additional-synthetic.json'
    fixture = json.loads(path.read_text(encoding='utf-8'))
    assert fixture['kind'] == 'synthetic-offline-additional-source-contracts'
    assert fixture['online_availability_verified_by_this_fixture'] is False
    sources = {source.name: source for source in load_additional_catalog().sources}
    assert set(sources) == {case['source'] for case in fixture['cases']}
    case = next(case for case in fixture['cases'] if case['source'] == name)
    source = sources[name]
    page = parse_page(source, case['body'], url=build_search_url(source, fixture['keyword'], 1))
    assert not page.error and len(page.hits) == 1
    hit = page.hits[0]
    assert hit.title == 'Synthetic Ubuntu ISO' and hit.source_id == source.id
    assert hit.downloadable is case['downloadable']
    assert not page.has_more  # No synthetic next marker/total justifies another request.
    if case['downloadable']:
        assert hit.info_hash == '0123456789abcdef0123456789abcdef01234567'
    else:
        assert hit.detail_url.startswith(source.navigation_url.rstrip('/'))
        details = parse_detail(source, case['detail'], url=hit.detail_url)
        assert len(details) == 1 and details[0].info_hash == '0123456789abcdef0123456789abcdef01234567'


def test_url_encodings_and_pagination():
    sources = {s.name: s for s in load_builtin_catalog().sources}
    assert 'a%20%E4%B8%AD' in build_search_url(sources['1024BT'], 'a 中', 2)
    assert 'YSs=' in build_search_url(sources['BTFOX'], 'a+', 1)
    assert 'e4b8ad' in build_search_url(sources['CILIKAN'], '中', 1)
    with pytest.raises(ValueError):
        build_search_url(sources['3MAG'], 'test', 2)
    with pytest.raises(ValueError):
        build_search_url(sources['BTFOX'], 'test', 0)


def test_empty_and_extra_columns_are_retained():
    header = 'Name\tREnable\tActing\tPage\tDivision\tNextPage\tWeb2\tEncodeType\tIsApi\tNavigationPage\tFixedRules'
    api_header = 'Name\tListPath\tTitleField\tSizeField\tHashField\tDateField\tTotalField\tCodeField\tSuccessValue\tPageSize\tIdField\tDetailUrlTemplate\tHotField\tExtra'
    text = header + '\nnotes\nX\tTrUe\tfAlSe\thttps://example.test/?q={keyword}\t\t\tTRUE/FALSE\tUrlEncode\tTRUE\t\t\n'
    api = api_header + '\nnotes\nX\tdata.list\ttitle\tsize\thash\tdate\t\t\t\t20\t\t\t\textra\n'
    catalog = parse_catalog(text, api)
    source = catalog.sources[0]
    assert source.enabled and source.browser_required and source.fixed_rules is None
    assert json.loads(catalog.metadata['api_rows_json'])['X'][-1] == 'extra'
    assert json.loads(catalog.metadata['source_rows_json'])['X'][4:6] == ['', '']
