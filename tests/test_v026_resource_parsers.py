import json
from dataclasses import replace

from cozone.core.resource_rules import load_builtin_catalog
from cozone.core.resource_parsers import parse_detail, parse_page

H = '0123456789abcdef0123456789abcdef01234567'


def source(name):
    return next(s for s in load_builtin_catalog().sources if s.name == name)


def test_real_schema_api_and_safe_fields():
    src = source('CLKD')
    doc = {'code': 200, 'data': {'total': 22, 'list': [
        {'torrentName': '测试视频', 'torrentSize': 2048, 'hashInfo': H, 'createTime': '2026-01-02', 'id': 'x&y'},
        {'torrentName': 'No hash', 'hashInfo': 'invalid'},
    ]}}
    result = parse_page(src, json.dumps(doc), 1, 'https://example.test/')
    assert result.total == 22 and result.has_more and len(result.hits) == 2
    hit = result.hits[0]
    assert hit.info_hash == H and hit.size_bytes == 2048 and hit.date_text == '2026-01-02'
    assert hit.detail_url.endswith('id=x%26y')
    assert not result.hits[1].downloadable and result.warnings
    assert parse_page(src, '{').error
    assert parse_page(src, '{"code":500}').error
    bad = replace(src, api=replace(src.api, list_path='__class__.__mro__'))
    assert parse_page(bad, json.dumps(doc)).error


def test_html_results_detail_and_no_random_hash():
    src = source('1024BT')
    body = f'''<html><script>ignored {H}</script>
    <h2><a href="/detail/1">Example One</a></h2><p>大小: 1.5 GiB 日期: 2026-02-13</p>
    <a href="magnet:?xt=urn:btih:{H}&amp;dn=One">磁力链接</a>
    <h2><a href="/detail/2">Example Two</a></h2><p>unrelated {H}</p>
    <a href="?page=2">下一页</a></html>'''
    result = parse_page(src, body, url='https://example.test/search')
    assert len(result.hits) == 2 and result.has_more
    first, second = result.hits
    assert first.title == 'Example One' and first.info_hash == H
    assert first.detail_url == 'https://example.test/detail/1'
    assert first.size_bytes == int(1.5 * 1024**3) and first.date_text == '2026-02-13'
    assert not second.downloadable and result.warnings
    detail = parse_detail(src, f'<h1>Example Two</h1><p>信息哈希: {H}</p><span>3 MB</span>', 'https://example.test/detail/2')
    assert len(detail) == 1 and detail[0].info_hash == H


def test_partial_and_bounded_responses():
    browser = source('WUQIAN')
    result = parse_page(browser, '<html>not a search result</html>')
    assert not result.hits and any('浏览器' in x for x in result.warnings)
    assert parse_page(source('CLKD'), 'x' * (4 * 1024 * 1024 + 1)).error
    src = source('1024BT')
    result = parse_page(src, '<h2><a href="javascript:bad()">bad</a></h2>')
    assert not result.hits or not result.hits[0].detail_url


def test_detail_distinct_magnets_exclude_related_and_deduplicate():
    src = source('1024BT')
    other = 'abcdef0123456789abcdef0123456789abcdef01'
    advert = 'fedcba9876543210fedcba9876543210fedcba98'
    body = f'''<h1>Release</h1><p>1 GiB 2026-01-01</p>
      <a href="magnet:?xt=urn:btih:{H}">First version</a>
      <a href="magnet:?xt=urn:btih:{H.upper()}&amp;dn=duplicate">磁力链接</a>
      <a href="magnet:?xt=urn:btih:{other}">Second version</a>
      <nav><a href="magnet:?xt=urn:btih:{advert}">nav</a></nav>
      <div class="related"><a href="magnet:?xt=urn:btih:{advert}">related</a></div>
      <div class="ad-banner"><a href="magnet:?xt=urn:btih:{advert}">advert</a></div>'''
    hits = parse_detail(src, body, 'https://example.test/detail')
    assert [h.info_hash for h in hits] == [H, other]
    assert [h.title for h in hits] == ['First version', 'Second version']
    assert all(h.size_bytes is None and not h.date_text for h in hits)
    assert all(h.detail_url == 'https://example.test/detail' for h in hits)


def test_detail_label_hash_and_challenge_are_not_silent_empty_search():
    src = source('1024BT')
    hits = parse_detail(src, f'<h1>Title</h1><p>Hash: {H}</p><p>Size: 42 MB</p>', 'https://example.test/item')
    assert len(hits) == 1 and hits[0].info_hash == H and hits[0].size_bytes == 42 * 1024**2
    for body in ('<form action="/login"><input type="password"></form>',
                 '<div class="cf-turnstile"></div>'):
        assert parse_page(src, body).error
        assert parse_detail(src, body) == ()


def test_detail_duplicate_hash_keeps_later_reported_connection_endpoints():
    from cozone.core.torrent_meta import parse_magnet

    src = source('1024BT')
    body = f'''<h1>Release</h1>
      <a href="magnet:?xt=urn:btih:{H}&amp;dn=first&amp;so=1">First choice</a>
      <a href="magnet:?xt=urn:btih:{H}&amp;dn=other&amp;so=2&amp;tr=http%3A%2F%2F127.0.0.1%3A48111%2Fannounce&amp;ws=http%3A%2F%2F127.0.0.1%3A48112%2Fcontent&amp;x.pe=127.0.0.1%3A48113">Duplicate</a>'''
    hits = parse_detail(src, body, 'https://example.test/detail')
    assert len(hits) == 1 and hits[0].title == 'First choice'
    parsed = parse_magnet(hits[0].magnet)
    assert parsed.trackers == ['http://127.0.0.1:48111/announce']
    assert parsed.web_seeds == ['http://127.0.0.1:48112/content']
    assert parsed.peers == ['127.0.0.1:48113']
    assert parsed.name == 'first' and parsed.select_only == [1]


def test_explicit_top_level_json_array_mapping_and_zero_hash_sentinel():
    from cozone.core.resource_models import ApiMapping, ResourceSource

    src = ResourceSource('array-fixture', 'Array API', 'https://example.test/search?q={keyword}',
        is_api=True, api=ApiMapping(list_path='[]', title_field='name', hash_field='info_hash',
                                   size_field='size', date_field='added', page_size=100))
    values = [{'id': '1', 'name': 'Synthetic Ubuntu ISO', 'info_hash': H, 'size': '4096', 'added': '1790000000'},
              {'id': '0', 'name': 'No results', 'info_hash': '0' * 40, 'size': '0', 'added': '0'}]
    result = parse_page(src, json.dumps(values))
    assert not result.error and len(result.hits) == 1 and result.hits[0].info_hash == H
    assert result.hits[0].size_bytes == 4096 and not result.has_more and result.total is None
    assert parse_page(src, '[]').hits == () and not parse_page(src, '[]').error
    assert parse_page(src, json.dumps(values[1:])).hits == ()
    assert parse_page(src, '{}').error
    # A normal dictionary list path is not reinterpreted as an array root.
    assert parse_page(replace(src, api=replace(src.api, list_path='data.list')), json.dumps(values)).error


def test_top_level_array_retains_original_size_depth_count_and_cancellation_guards():
    from cozone.core.resource_models import ApiMapping, MAX_PER_SOURCE, ResourceSource

    src = ResourceSource('array-bounds', 'Array API', 'https://example.test/?q={keyword}', is_api=True,
                         api=ApiMapping(list_path='[]', title_field='name', hash_field='hash'))
    row = {'name': 'Synthetic metadata', 'hash': H}
    bounded = parse_page(src, json.dumps([row] * (MAX_PER_SOURCE + 1)))
    assert len(bounded.hits) == MAX_PER_SOURCE and any('超出限制' in value for value in bounded.warnings)
    assert parse_page(src, 'x' * (4 * 1024 * 1024 + 1)).error
    assert parse_page(src, '[' * 300 + ']' * 300).error
    from cozone.core.resource_transport import ResourceCancelled
    import pytest
    with pytest.raises(ResourceCancelled):
        parse_page(src, '[]', stop=lambda: True)
