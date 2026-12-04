import base64
import time
import pytest
from cozone.core.resource_models import ResourceHit, SearchOptions
from cozone.core.resource_results import merge_hits, filter_hits, ResourceRegexError, ResourceRegexTimeout, ResourceRegexCancelled


def test_merge_identity_sources_and_unknowns():
    h = '0123456789abcdef0123456789abcdef01234567'
    b32 = base64.b32encode(bytes.fromhex(h)).decode()
    a = ResourceHit('a', 'first', 'magnet:?xt=urn:btih:' + h, source_name='A')
    b = ResourceHit('b', 'other', 'magnet:?xt=urn:btih:' + b32, source_name='B', size_bytes=8)
    v2 = ResourceHit('c', 'v2', 'magnet:?xt=urn:btmh:1220' + 'ab' * 32)
    result = merge_hits((a, b, v2))
    assert len(result) == 2
    assert result[0].sources == ('A', 'B')
    assert result[0].size_bytes == 8 and result[0].date_text == ''
    assert result[0].key == a.key


def test_filters_sort_and_regex_restrictions():
    hits = (ResourceHit('a', 'alpha', size_bytes=None), ResourceHit('b', 'beta', size_bytes=3), ResourceHit('c', 'beta', size_bytes=8))
    assert [h.size_bytes for h in filter_hits(hits, '', SearchOptions(sort_by='size', descending=True))] == [8, 3, None]
    assert len(filter_hits(hits, '', SearchOptions(regex='^beta$', include_unknown_size=False))) == 2
    assert len(filter_hits(hits, '', SearchOptions(regex=r'^(alpha|b[ée]ta)$'))) == 3
    unicode_hits = (ResourceHit('x', '电影 A1'), ResourceHit('y', '其他 B2'))
    assert [h.title for h in filter_hits(unicode_hits, '', SearchOptions(regex=r'^(电影|剧集)\s+[a-z]\d$'))] == ['电影 A1']
    with pytest.raises(ResourceRegexError):
        filter_hits(hits, '', SearchOptions(regex='('))


def test_regex_timeout_and_cancellation_reap_process(monkeypatch):
    from cozone.core import resource_results
    original = resource_results.subprocess.Popen
    processes = []
    def tracked(*args, **kwargs):
        p = original(*args, **kwargs)
        processes.append(p)
        return p
    monkeypatch.setattr(resource_results.subprocess, 'Popen', tracked)
    hits = [ResourceHit('a', 'a' * 5000 + '!')]
    options = SearchOptions(regex=r'(a+)+$')
    with pytest.raises(ResourceRegexTimeout):
        filter_hits(hits, '', options, deadline=time.monotonic() + 0.4)
    assert processes[-1].poll() is not None
    start = time.monotonic()
    with pytest.raises(ResourceRegexCancelled):
        filter_hits(hits, '', options, stop=lambda: time.monotonic() - start > 0.3)
    assert processes[-1].poll() is not None


def test_aliases_preserved_but_never_merge_unrelated_hashes():
    a = ResourceHit('first', 'one', 'magnet:?xt=urn:btih:' + 'ab' * 20,
                    origin_keys=('result:original-first', 'shared-selection'))
    b = ResourceHit('second', 'same torrent', 'magnet:?xt=urn:btih:' + 'ab' * 20,
                    origin_keys=('result:original-second', 'shared-selection'))
    c = ResourceHit('third', 'different torrent', 'magnet:?xt=urn:btih:' + 'cd' * 20,
                    origin_keys=('shared-selection',))
    merged = merge_hits((a, b, c))
    assert len(merged) == 2
    assert merged[0].key == a.key and merged[1].key == c.key
    assert merged[0].origin_keys == ('result:original-first', 'shared-selection', 'result:original-second')
    assert merged[0].sources == ('first', 'second')
    assert merged[1].origin_keys == ('shared-selection',)


def test_alias_overflow_is_explicit_not_truncated():
    hits = [ResourceHit('a', 'x', origin_keys=tuple(str(i) for i in range(256))),
            ResourceHit('a', 'x', origin_keys=('overflow',))]
    with pytest.raises(ValueError, match='标识过多'):
        merge_hits(hits)


def test_merged_hybrid_does_not_alias_v2_and_stable_unknowns():
    v1, v2 = 'ab' * 20, '1220' + 'cd' * 32
    hybrid = ResourceHit('a', 'A', 'magnet:?xt=urn:btih:' + v1 + '&xt=urn:btmh:' + v2, sources=('first',))
    v1_hit = ResourceHit('b', 'B', 'magnet:?xt=urn:btih:' + v1, sources=('second',), size_bytes=10)
    v2_hit = ResourceHit('c', 'C', 'magnet:?xt=urn:btmh:' + v2)
    unknown = ResourceHit('d', 'D')
    merged = merge_hits([hybrid, v1_hit, v2_hit, unknown])
    assert len(merged) == 3 and set(merged[0].sources) == {'first', 'a', 'second', 'b'}
    for descending in (False, True):
        result = filter_hits(merged, '', SearchOptions(sort_by='size', descending=descending))
        assert [h.title for h in result] == ['A', 'C', 'D']


@pytest.mark.parametrize('rich_first', (False, True))
def test_merge_same_hash_preserves_all_reported_connection_endpoints(rich_first):
    from cozone.core.torrent_meta import parse_magnet

    bare = 'magnet:?xt=urn:btih:' + 'ab' * 20 + '&dn=first&so=1,3'
    rich = ('magnet:?xt=urn:btih:' + 'ab' * 20 + '&dn=second&so=2'
            '&tr=http%3A%2F%2F127.0.0.1%3A48111%2Fannounce'
            '&ws=http%3A%2F%2F127.0.0.1%3A48112%2Fcontent'
            '&x.pe=127.0.0.1%3A48113')
    hits = (ResourceHit('bare', 'first', bare), ResourceHit('rich', 'second', rich))
    if rich_first:
        hits = hits[::-1]
    merged = merge_hits(hits)
    assert len(merged) == 1 and merged[0].sources == tuple(hit.source_id for hit in hits)
    assert merged[0].title == hits[0].title
    parsed = parse_magnet(merged[0].magnet)
    assert parsed.trackers == ['http://127.0.0.1:48111/announce']
    assert parsed.web_seeds == ['http://127.0.0.1:48112/content']
    assert parsed.peers == ['127.0.0.1:48113']
    assert (parsed.name, parsed.select_only) == (('second', [2]) if rich_first else ('first', [1, 3]))


def test_endpoint_merge_preserves_first_uri_and_uses_existing_parser_semantics():
    from cozone.core.torrent_meta import merge_magnet_endpoints, parse_magnet

    original = ('magnet:?xt=urn:btih:' + 'ab' * 20 + '&dn=first%20name&so=1,3&unknown=kept'
                '&tr.1=http%3A%2F%2F127.0.0.1%3A48111%2Fa&x.pe=127.0.0.1%3A48112')
    later = ('magnet:?xt=urn:btih:' + 'AB' * 20 + '&dn=other&so=2'
             '&tr=http://127.0.0.1:48111/a&tr.2=http%3A%2F%2F127.0.0.1%3A48113%2Fb'
             '&ws.1=http%3A%2F%2F127.0.0.1%3A48114%2Fcontent'
             '&x.pe=127.0.0.1:48112&x.pe=127.0.0.1:48115')
    merged = merge_magnet_endpoints(original, later)
    assert merged.startswith(original + '&')
    parsed = parse_magnet(merged)
    assert parsed.btih == 'ab' * 20 and not parsed.btmh
    assert parsed.name == 'first name' and parsed.select_only == [1, 3]
    assert parsed.trackers == ['http://127.0.0.1:48111/a', 'http://127.0.0.1:48113/b']
    assert parsed.web_seeds == ['http://127.0.0.1:48114/content']
    assert parsed.peers == ['127.0.0.1:48112', '127.0.0.1:48115']
    assert merge_magnet_endpoints(merged, later) == merged


def test_endpoint_merge_requires_matching_complete_hash_claims_and_rejects_bridging():
    from cozone.core.torrent_meta import merge_magnet_endpoints, parse_magnet

    first = 'magnet:?xt=urn:btih:' + 'ab' * 20
    endpoint = '&x.pe=127.0.0.1%3A48111'
    hybrid = first + '&xt=urn:btmh:1220' + 'cd' * 32
    conflict = first + '&xt=urn:btmh:1220' + 'ef' * 32 + endpoint
    for other in ('not a magnet', 'magnet:?xt=invalid',
                  'magnet:?xt=urn:btih:' + 'ef' * 20 + endpoint, hybrid + endpoint):
        assert merge_magnet_endpoints(first, other) == first
    assert merge_magnet_endpoints(hybrid, conflict) == hybrid
    assert merge_magnet_endpoints(merge_magnet_endpoints(first, hybrid + endpoint), conflict) == first
    hits = merge_hits([ResourceHit('bare', 'first', first), ResourceHit('x', 'hybrid X', hybrid + endpoint),
                       ResourceHit('y', 'hybrid Y', conflict)])
    assert len(hits) == 1 and hits[0].sources == ('bare', 'x', 'y')
    assert not parse_magnet(hits[0].magnet).peers
    assert merge_magnet_endpoints('invalid', first + endpoint) == 'invalid'


def test_endpoint_merge_keeps_download_length_budget_and_whole_encoded_parameters():
    from urllib.parse import quote
    from cozone.core.resource_models import MAX_DOWNLOAD_MAGNET
    from cozone.core.torrent_meta import merge_magnet_endpoints, parse_magnet

    base = 'magnet:?xt=urn:btih:' + 'ab' * 20
    short = '&x.pe=' + quote('127.0.0.1:48111', safe='')
    original = base + '&unknown=' + 'x' * (MAX_DOWNLOAD_MAGNET - len(base) - len('&unknown=') - len(short))
    later = base + '&tr=' + quote('http://127.0.0.1:48112/' + '测' * 100, safe='') + short
    merged = merge_magnet_endpoints(original, later, max_length=MAX_DOWNLOAD_MAGNET)
    assert merged == original + short and len(merged) == MAX_DOWNLOAD_MAGNET
    assert parse_magnet(merged).peers == ['127.0.0.1:48111']
    assert not parse_magnet(merged).trackers
    assert merge_magnet_endpoints(merged, base + '&x.pe=127.0.0.1:48113',
                                  max_length=MAX_DOWNLOAD_MAGNET) == merged
    oversized = original + 'x' * len(short) + 'extra'
    assert merge_magnet_endpoints(oversized, later, max_length=MAX_DOWNLOAD_MAGNET) == oversized


def test_endpoint_merge_respects_each_existing_endpoint_count_limit():
    from cozone.core.torrent_meta import MAX_LIST, MAX_MAGNET, merge_magnet_endpoints, parse_magnet

    base = 'magnet:?xt=urn:btih:' + 'ab' * 20
    original = base + ''.join('&x.pe=127.0.0.1:' + str(i + 1) for i in range(MAX_LIST))
    later = base + '&x.pe=127.0.0.1:65000&ws=http%3A%2F%2F127.0.0.1%3A48112%2Fcontent'
    merged = merge_magnet_endpoints(original, later, max_length=MAX_MAGNET)
    parsed = parse_magnet(merged)
    assert parsed.peers == parse_magnet(original).peers and len(parsed.peers) == MAX_LIST
    assert parsed.web_seeds == ['http://127.0.0.1:48112/content']
