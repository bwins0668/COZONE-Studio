"""Actual bounded OPDS metadata semantics; fixtures never fetch an ebook body."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from cozone.core.aggregation_models import CatalogItem
from cozone.core import opds_provider as O

FEED_URL = 'https://catalog.example.test/opds/catalog.xml'
ACQ = 'http://opds-spec.org/acquisition'


def entry(identifier='urn:book:1', title='Fixture Book', links='', extra=''):
    return f'''<entry><id>{identifier}</id><title>{title}</title>
    <author><name>Ada Author</name></author>{extra}{links}</entry>'''


def feed(entries='', links='', extra=''):
    return f'''<feed xmlns="http://www.w3.org/2005/Atom"
    xmlns:dcterms="http://purl.org/dc/terms/" xmlns:opds="http://opds-spec.org/2010/catalog">
    <id>urn:fixture:feed</id><title>Fixture Catalog</title>{extra}{links}{entries}</feed>'''


def acquisition(href='../books/book.epub?signature=fixture', rel=ACQ + '/open-access', mime='application/epub+zip',
                title='Original EPUB', extra=''):
    return f'<link href="{href}" rel="{rel}" type="{mime}" title="{title}">{extra}</link>'


def opds2(publications, **extra):
    return json.dumps({'metadata': {'title': 'Fixture Catalog'}, 'publications': publications, **extra})


def publication(identifier='urn:book:1', title='Fixture Book', links=None, **metadata):
    return {'metadata': {'identifier': identifier, 'title': title, 'author': [{'name': 'Ada Author'}], **metadata},
            'links': links or []}


class Fetcher:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        value = self.responses[url]
        if callable(value):
            return value(url, kwargs)
        return SimpleNamespace(url=url, body=value, content_type='application/atom+xml')


def test_atom_preserves_declared_metadata_real_formats_and_signed_urls():
    links = (acquisition() + acquisition('../books/book.kepub.epub', title='Kobo')
             + acquisition('../books/book.azw3', mime='application/x-mobipocket-ebook', title='Kindle')
             + '<link rel="self" href="book.opds" type="application/atom+xml"/>'
             + '<link rel="alternate" href="book.html" type="text/html"/>'
             + '<link rel="http://opds-spec.org/image/thumbnail" href="cover.jpg" type="image/jpeg"/>')
    body = feed(entry(title='A &amp; B', links=links, extra='''
      <dcterms:language>zh-Hans</dcterms:language><dcterms:issued>2025-02-03</dcterms:issued>
      <summary type="html">&lt;b&gt;Actual&lt;/b&gt; description</summary><rights>CC0 fixture</rights>'''))
    page = O.parse_opds(body, FEED_URL, provider_id='my.opds')
    assert len(page.items) == 1 and not page.truncated and not page.next_cursor
    item = page.items[0]
    assert item.title == 'A & B' and item.creators == ('Ada Author',)
    assert (item.language, item.year, item.description, item.license) == (
        'zh-Hans', '2025', 'Actual description', 'CC0 fixture')
    assert item.formats == ('EPUB', 'KEPUB', 'AZW3')
    assert item.source_url == 'https://catalog.example.test/opds/book.opds'
    assert item.artwork_url.endswith('/opds/cover.jpg')
    choices = O.parse_opds_options(body, FEED_URL, provider_id='my.opds', item_id=item.item_id)
    assert len(choices) == 3 and all(option.downloadable for option in choices)
    assert choices[0].url == 'https://catalog.example.test/books/book.epub?signature=fixture'
    assert choices[0].size_bytes is None and choices[0].quality is None
    assert O.parse_opds_details(body, FEED_URL, provider_id='my.opds') == choices


@pytest.mark.parametrize('relation,state', [
    (ACQ, 'unavailable'), (ACQ + '/open-access', 'public'), (ACQ + '/sample', 'preview'),
    (ACQ + '/borrow', 'needs_auth'), (ACQ + '/buy', 'needs_auth'), (ACQ + '/subscribe', 'needs_auth'),
    ('download', 'public'), ('preview', 'preview'), ('enclosure', 'public'), ('borrow', 'needs_auth'),
])
def test_acquisition_relations_do_not_fake_public_permissions(relation, state):
    body = feed(entry(links=acquisition(rel=relation)))
    option, = O.parse_opds_options(body, FEED_URL)
    assert option.availability == state
    assert option.downloadable is (state == 'public')
    assert bool(option.url) is (state in ('public', 'preview'))


def test_explicit_public_source_policy_only_promotes_generic_acquisition():
    body = feed(entry(links=acquisition(rel=ACQ) + acquisition(rel=ACQ + '/buy', title='Purchase')))
    unknown, commercial = O.parse_opds_options(body, FEED_URL)
    assert unknown.availability == 'unavailable' and commercial.availability == 'needs_auth'
    free, still_commercial = O.parse_opds_options(body, FEED_URL, public_acquisition=True)
    assert free.downloadable and not still_commercial.downloadable


@pytest.mark.parametrize('href,mime,extra,state', [
    ('/login', 'application/epub+zip', '', 'needs_auth'),
    ('/book.html', 'application/epub+zip', '', 'unavailable'),
    ('/book.epub', 'text/html', '', 'unavailable'),
    ('/book', 'application/opds-authentication+json', '', 'needs_auth'),
    ('/license.acsm', 'application/vnd.adobe.adept+xml', '', 'protected'),
    ('/wrapper.zip', 'application/zip', '<opds:indirectAcquisition type="application/epub+zip"/>', 'unavailable'),
    ('/wrapper', 'application/zip', '<opds:indirectAcquisition type="application/zip"><opds:indirectAcquisition '
     'type="application/vnd.readium.lcp.license.v1.0+json"/></opds:indirectAcquisition>', 'protected'),
    ('/book.epub', 'application/epub+zip', '<opds:price currencycode="USD">2.00</opds:price>', 'needs_auth'),
    ('/book.epub', 'application/epub+zip', '<opds:availability status="unavailable"/>', 'unavailable'),
])
def test_wrappers_pages_auth_and_drm_never_become_book_files(href, mime, extra, state):
    option, = O.parse_opds_options(feed(entry(links=acquisition(href, mime=mime, extra=extra))), FEED_URL,
                                   public_acquisition=True)
    assert option.availability == state and not option.url and not option.downloadable
    assert option.drm is (state == 'protected')


def test_json_opds_groups_rel_arrays_size_and_conflicting_permissions():
    body = json.dumps({'metadata': {'title': 'Not a book'}, 'navigation': [
        {'title': 'Category', 'href': 'navigation.html'}], 'groups': [
        {'metadata': {'title': 'Group'}, 'publications': [publication(links=[
            {'href': '/files/book.pdf?token=original', 'type': 'application/pdf', 'length': '1234',
             'rel': ['download', ACQ + '/borrow']},
            {'href': '/files/full.epub', 'type': 'application/epub+zip', 'rel': 'download',
             'properties': {'authenticate': {'href': '/authentication.json'}}},
            {'href': '/files/full.azw3', 'type': 'application/x-mobipocket-ebook', 'rel': 'download', 'length': True},
        ], language=['en', 'fr'], rights='Rights supplied by source', identifier='urn:isbn:9780000000002')]}]})
    page = O.parse_opds(body, FEED_URL)
    assert len(page.items) == 1 and page.items[0].isbn == '9780000000002'
    assert page.items[0].language == 'en, fr'
    borrow, authorized, azw = O.parse_opds_options(body, FEED_URL)
    assert borrow.availability == authorized.availability == 'needs_auth'
    assert borrow.size_bytes == 1234 and not borrow.url
    assert azw.format == 'AZW3' and azw.size_bytes is None and azw.downloadable
    navigation = json.dumps({'metadata': {'title': 'Categories'}, 'navigation': [{'title': 'Nav', 'href': '/nav'}]})
    assert O.parse_opds(navigation, FEED_URL).items == ()


def test_auth_document_is_visible_as_warning_not_a_publication():
    body = json.dumps({'id': 'fixture-auth', 'title': 'Login', 'authentication': [
        {'type': 'http://opds-spec.org/auth/basic'}]})
    page = O.parse_opds(body, FEED_URL)
    assert not page.items and any('认证' in warning for warning in page.warnings)
    assert O.parse_opds_options(body, FEED_URL) == ()
    with pytest.raises(O.OpdsAuthorizationRequired):
        O.validate_opds_source(body, FEED_URL)


@pytest.mark.parametrize('encoding', ['utf-8', 'utf-16'])
@pytest.mark.parametrize('declaration', [
    '<!DOCTYPE feed [<!ENTITY own "expanded">]>',
    '<!DOCTYPE feed SYSTEM "https://forbidden.example.test/external.dtd">',
])
def test_dtd_and_entities_rejected_even_in_utf16(encoding, declaration):
    body = ('<?xml version="1.0" encoding="' + encoding + '"?>' + declaration + feed()).encode(encoding)
    with pytest.raises(O.OpdsError, match='XML'):
        O.parse_opds(body, FEED_URL)


@pytest.mark.parametrize('body', [
    '{"publications":[],"bad":NaN}', '{"publications":[],"bad":1e999}',
    '<html><body>Account page</body></html>', '[]', '{}',
    '<rss><channel><title>Not OPDS</title></channel></rss>',
])
def test_non_opds_and_invalid_json_not_accepted(body):
    with pytest.raises(O.OpdsError):
        O.parse_opds(body, FEED_URL)


def test_depth_nodes_size_unicode_and_display_limits_are_bounded():
    with pytest.raises(O.OpdsError, match='大小'):
        O.parse_opds(b'x' * (O.MAX_METADATA_BYTES + 1), FEED_URL)
    with pytest.raises(O.OpdsError):
        O.parse_opds('<feed xmlns="http://www.w3.org/2005/Atom">' + '<x>' * 40 + '</x>' * 40 + '</feed>', FEED_URL)
    with pytest.raises(O.OpdsError):
        O.parse_opds(json.dumps({'publications': [], 'bad': [[[[0]]]]}).replace('[[[[0]]]]', '[' * 40 + '0' + ']' * 40),
                     FEED_URL)
    body = feed(''.join(entry('urn:book:' + str(index), title='音乐书籍' * 200, links=acquisition())
                        for index in range(30)))
    page = O.parse_opds(body, FEED_URL, limit=5)
    assert len(page.items) == 5 and page.truncated and page.warnings
    assert all(len(row.title.encode('utf-8')) <= 512 for row in page.items)


def test_oversized_json_list_is_rejected_before_allocating_traversal_children(monkeypatch):
    class DoNotTraverse(list):
        def __iter__(self):
            pytest.fail('oversized collection must be rejected before building a traversal stack')
    monkeypatch.setattr(O, 'MAX_NODES', 50)
    monkeypatch.setattr(O.json, 'loads', lambda *_args, **_kwargs: {'large': DoNotTraverse([0] * 51)})
    with pytest.raises(O.OpdsError, match='数组'):
        O._json(b'{}')


@pytest.mark.parametrize('url', [
    'file:///fixture.epub', 'javascript:alert(1)', 'https://user:password@example.test/feed',
    'https://catalog.example.test:0/feed', 'https://catalog.example.test/\nfeed',
    'https://catalog.example.test/\\feed', 'https://catalog.example.test/' + 'x' * 2048,
])
def test_invalid_urls_are_rejected_without_network(url):
    with pytest.raises(O.OpdsError):
        O.validate_opds_url(url)


def test_https_downgrade_and_unsafe_xml_base_do_not_create_options():
    body = feed(entry(links=acquisition('http://catalog.example.test/book.epub')))
    option, = O.parse_opds_options(body, FEED_URL)
    assert option.availability == 'unavailable' and not option.url
    with pytest.raises(O.OpdsError):
        O.parse_opds(feed(extra='<x/>').replace('<id>', '<id xml:base="http://catalog.example.test/">', 1)
                     .replace('<feed ', '<feed xml:base="http://catalog.example.test/" ', 1), FEED_URL)


def test_single_entry_xml_base_is_applied_once_and_metadata_url_keeps_actual_source():
    body = (entry(links=acquisition('book.epub'))
            .replace('<entry>', '<entry xmlns="http://www.w3.org/2005/Atom" xml:base="books/">', 1))
    page = O.parse_opds(body, FEED_URL)
    assert page.items[0].source_url == FEED_URL
    option, = O.parse_opds_options(body, FEED_URL)
    assert option.url == 'https://catalog.example.test/opds/books/book.epub'
    assert option.source_url == FEED_URL


def test_source_preview_rejects_login_but_accepts_valid_navigation_metadata():
    page = O.validate_opds_source(opds2([], navigation=[{'title': 'Categories', 'href': '/categories'}]), FEED_URL)
    assert not page.items
    with pytest.raises(O.OpdsError):
        O.validate_opds_source('<html><title>Login</title></html>', FEED_URL)


def test_option_identity_ignores_rotating_signatures_but_keeps_format_choices():
    first = feed(entry(links=acquisition('/download?format=epub&amp;signature=first')))
    second = feed(entry(links=acquisition('/download?signature=second&amp;format=epub')))
    third = feed(entry(links=acquisition('/download?signature=second&amp;format=pdf', mime='application/pdf')))
    a, = O.parse_opds_options(first, FEED_URL)
    b, = O.parse_opds_options(second, FEED_URL)
    c, = O.parse_opds_options(third, FEED_URL)
    assert a.option_id == b.option_id and a.url != b.url and a.option_id != c.option_id


def test_multiple_publications_require_exact_item_id_for_options():
    body = feed(entry('book-one', links=acquisition())
                + entry('book-two', links=acquisition('/book2.pdf', mime='application/pdf')))
    assert O.parse_opds_options(body, FEED_URL) == ()
    assert O.parse_opds_options(body, FEED_URL, item_id='book-two')[0].format == 'PDF'
    assert O.parse_opds_options(body, FEED_URL, item_id='missing') == ()


def test_provider_is_lazy_and_only_follows_advertised_next_on_explicit_call():
    page2 = 'https://catalog.example.test/opds/next.xml?cursor=actual'
    fetch = Fetcher({FEED_URL: feed(entry(links=acquisition()), links=f'<link rel="next" href="{page2}"/>'),
                     page2: feed(entry('urn:book:2', title='Second Book', links=acquisition('/second.epub')))})
    provider = O.OpdsProvider(fetch, feed_url=FEED_URL)
    assert fetch.calls == []
    page = provider.search('')
    assert len(fetch.calls) == 1 and page.next_cursor == page2
    assert provider.detail(page.items[0])[0].downloadable and len(fetch.calls) == 1
    next_page = provider.search('', cursor=page.next_cursor)
    assert len(fetch.calls) == 2 and next_page.items[0].title == 'Second Book'
    with pytest.raises(O.OpdsError, match='分页'):
        provider.search('', cursor='https://catalog.example.test/opds/invented')


def test_current_page_filter_includes_items_after_display_limit_and_has_scope_warning():
    body = feed(''.join(entry('book-' + str(index), title='Other' if index < 35 else 'Needle Title',
                             links=acquisition()) for index in range(40)))
    fetch = Fetcher({FEED_URL: body})
    page = O.OpdsProvider(fetch, feed_url=FEED_URL).search('needle', limit=3)
    assert len(page.items) == 3 and all(item.title == 'Needle Title' for item in page.items)
    assert page.truncated and any('仅筛选当前页' in warning for warning in page.warnings)
    assert len(fetch.calls) == 1


def test_json_advertised_search_template_encodes_query_without_inventing_pagination():
    target = 'https://catalog.example.test/search?query=A%26B%20%E4%B9%A6'
    initial = opds2([], links=[{'rel': 'search', 'href': '/search{?query}',
                              'type': 'application/opds+json', 'templated': True}])
    result = opds2([publication(links=[{'rel': 'download', 'type': 'application/epub+zip',
                                      'href': '/files/actual.epub'}])])
    fetch = Fetcher({FEED_URL: initial, target: result})
    page = O.OpdsProvider(fetch, feed_url=FEED_URL).search('A&B 书')
    assert len(page.items) == 1 and [url for url, _ in fetch.calls] == [FEED_URL, target]
    assert not page.next_cursor and not any('仅筛选当前页' in row for row in page.warnings)


def test_opensearch_is_metadata_discovery_not_a_book_and_stays_one_page():
    osd = 'https://catalog.example.test/search.xml'
    target = 'https://catalog.example.test/query?q=real%20words&start=1&count=25'
    initial = feed(links='<link rel="search" href="/search.xml" type="application/opensearchdescription+xml"/>')
    definition = '''<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">
      <Url type="application/atom+xml" template="/query?q={searchTerms}&amp;start={startIndex?}&amp;count={count?}"/>
      </OpenSearchDescription>'''
    fetch = Fetcher({FEED_URL: initial, osd: definition, target: feed(entry(links=acquisition()))})
    page = O.OpdsProvider(fetch, feed_url=FEED_URL).search('real words')
    assert page.items and [url for url, _ in fetch.calls] == [FEED_URL, osd, target]


def test_server_search_cursor_does_not_invent_extra_local_filter():
    target = 'https://catalog.example.test/query?q=stemmed'
    next_page = 'https://catalog.example.test/query?q=stemmed&page=2'
    fetch = Fetcher({target: feed(entry(title='Matching Variant', links=acquisition()),
                                 links='<link rel="next" href="?q=stemmed&amp;page=2"/>'),
                     next_page: feed(entry('two', title='Another Variant', links=acquisition()))})
    provider = O.OpdsProvider(fetch, feed_url=FEED_URL, search_template='/query?q={query}')
    first = provider.search('stemmed')
    assert first.items[0].title == 'Matching Variant'
    assert provider.search('stemmed', cursor=first.next_cursor).items[0].title == 'Another Variant'


def test_contact_requirement_is_pre_network_and_no_unsupported_fallback():
    def forbidden(*args, **kwargs):
        pytest.fail('no request may be made without real-contact configuration')
    provider = O.OpdsProvider(forbidden, feed_url='https://www.gutenberg.org/ebooks/search.opds/')
    with pytest.raises(O.OpdsError, match='联系地址'):
        provider.search('')
    fetch = Fetcher({FEED_URL: feed(entry(links=acquisition()))})
    O.OpdsProvider(fetch, feed_url=FEED_URL, contact='https://app.example.test/contact').search('')
    assert fetch.calls[0][1]['user_agent'] == 'COZONE/0.28.0 (+https://app.example.test/contact)'
    assert set(fetch.calls[0][1]) == {'cancel', 'timeout', 'max_bytes', 'proxy', 'user_agent'}


def test_proxy_cancel_deadline_and_final_https_context_are_forwarded():
    fetch = Fetcher({FEED_URL: feed(entry(links=acquisition()))})
    provider = O.OpdsProvider(fetch, feed_url=FEED_URL)
    page = provider.search('', timeout=12, proxy='http://127.0.0.1:7890')
    assert page.items and 0 < fetch.calls[0][1]['timeout'] <= 12
    assert fetch.calls[0][1]['proxy'] == 'http://127.0.0.1:7890'
    with pytest.raises(O.MediaCancelled):
        provider.search('', cancel=lambda: True)
    assert len(fetch.calls) == 1
    downgrade = Fetcher({FEED_URL: lambda *_: SimpleNamespace(url=FEED_URL.replace('https:', 'http:'), body=feed(),
                                                            content_type='application/atom+xml')})
    with pytest.raises(O.OpdsError, match='降级'):
        O.OpdsProvider(downgrade, feed_url=FEED_URL).search('')


def test_old_search_cannot_overwrite_newer_provider_cache():
    provider = None
    nested = False

    def fetch(url, **kwargs):
        nonlocal nested
        if not nested:
            nested = True
            assert provider.search('').items[0].item_id == 'new'
            return SimpleNamespace(url=url, body=feed(entry('old', links=acquisition())),
                                   content_type='application/atom+xml')
        return SimpleNamespace(url=url, body=feed(entry('new', links=acquisition())),
                               content_type='application/atom+xml')

    provider = O.OpdsProvider(fetch, feed_url=FEED_URL)
    with pytest.raises(O.MediaCancelled):
        provider.search('')
    assert list(provider._cache) == ['new']


@pytest.mark.parametrize('kwargs', [{'timeout': True}, {'timeout': float('inf')}, {'timeout': -1},
                                   {'limit': True}, {'limit': 51}, {'query': '\x00'}, {'cursor': 2}])
def test_invalid_request_fields_do_not_make_network_calls(kwargs):
    kwargs = dict(kwargs)
    fetch = Fetcher({})
    provider = O.OpdsProvider(fetch, feed_url=FEED_URL)
    query = kwargs.pop('query', '')
    with pytest.raises(O.OpdsError):
        provider.search(query, **kwargs)
    assert not fetch.calls


def test_detail_mismatch_and_exact_single_publication_metadata_refetch():
    item_url = 'https://catalog.example.test/book.opds'
    body = feed(entry('one', links=acquisition()))
    item = CatalogItem('opds', 'one', 'ebooks', 'One', source_url=item_url)
    fetch = Fetcher({item_url: body})
    provider = O.OpdsProvider(fetch, feed_url=FEED_URL)
    assert provider.detail(item)[0].item_id == 'one' and len(fetch.calls) == 1
    with pytest.raises(O.OpdsError, match='不匹配'):
        provider.detail(CatalogItem('other', 'one', 'ebooks', 'One', source_url=item_url))


def test_cached_book_source_mismatch_and_redacted_items_do_not_start_network():
    fetch = Fetcher({FEED_URL: feed(entry('one', links=acquisition()))})
    provider = O.OpdsProvider(fetch, feed_url=FEED_URL)
    item = provider.search('').items[0]
    changed = CatalogItem(item.provider_id, item.item_id, 'ebooks', item.title,
                          source_url='https://another.example.test/not-from-current-feed')
    with pytest.raises(O.OpdsError, match='快照'):
        provider.detail(changed)
    with pytest.raises(O.OpdsError, match='不匹配'):
        provider.detail(CatalogItem.from_dict(item.to_export_dict()))
    assert len(fetch.calls) == 1


def test_atom_enclosure_format_equivalent_preserves_permission_states():
    # A small synthetic equivalent stays portable; this is not an online payload verdict.
    body = feed(entry('https://books.example.test/author/book', links=(
        '<link rel="enclosure" type="application/epub+zip" href="/books/book.epub"/>'
        '<link rel="enclosure" type="application/x-mobipocket-ebook" href="/books/book.azw3"/>'
        '<link rel="enclosure" type="text/html" href="/books/book.xhtml"/>')))
    options = O.parse_opds_options(body, FEED_URL)
    assert [(row.format, row.availability) for row in options] == [
        ('EPUB', 'public'), ('AZW3', 'public'), ('', 'unavailable')]


@pytest.mark.parametrize('raw', [
    {'feed_url': FEED_URL},
    {'feed_url': FEED_URL, 'contact': 'developer@example.test',
     'search_template': '../query?search={searchTerms}&count={count?}'},
    {'feed_url': 'http://127.0.0.1:8123/opds', 'search_template': '/search{?query}'},
    {'feed_url': 'https://[::1]:8443/feed', 'search_template': '/search?q={query}',
     'public_acquisition': True},
])
def test_source_config_validator_constructor_parity_and_purity(raw):
    before = json.dumps(raw, sort_keys=True)
    canonical = O.validate_opds_source_config(raw)
    assert set(canonical) == {'feed_url', 'contact', 'search_template', 'public_acquisition'}
    assert O.validate_opds_source_config(canonical) == canonical
    assert json.dumps(raw, sort_keys=True) == before

    def forbidden(*args, **kwargs):
        pytest.fail('configuration validation and construction must not make a request')

    provider = O.OpdsProvider(forbidden, **raw)
    assert {name: getattr(provider, name) for name in canonical} == canonical
    if canonical['search_template']:
        assert canonical['search_template'].startswith(('http://', 'https://'))


@pytest.mark.parametrize('raw', [
    None, [], {}, {'feed_url': None},
    {'feed_url': FEED_URL, 'contact': '开发者@example.test'},
    {'feed_url': FEED_URL, 'contact': 'a' * 257 + '@example.test'},
    {'feed_url': FEED_URL, 'contact': 'https://user:password@example.test/contact'},
    {'feed_url': FEED_URL, 'contact': 'http://127.0.0.1/contact'},
    {'feed_url': FEED_URL, 'contact': 'https://localhost/contact'},
    {'feed_url': FEED_URL, 'contact': 'developer@example.test\r\nCookie: secret'},
    {'feed_url': FEED_URL, 'search_template': None},
    {'feed_url': FEED_URL, 'search_template': '/search?q={unsupported}'},
    {'feed_url': FEED_URL, 'search_template': 'http://catalog.example.test/search?q={query}'},
    {'feed_url': FEED_URL, 'public_acquisition': 'false'},
    {'feed_url': FEED_URL, 'public_acquisition': 1},
    {'feed_url': FEED_URL, 'headers': {'Cookie': 'secret'}},
    {'feed_url': FEED_URL, 'allow_private': True},
    {'feed_url': FEED_URL + '#section'},
    {'feed_url': FEED_URL, 'contact': 'https://app.example.test/contact#section'},
    {'feed_url': FEED_URL, 'search_template': '/search#{query}'},
    {'feed_url': 'https://bad_host.example/feed'},
    {'feed_url': 'https://%65xample.test/feed'},
    {'feed_url': 'https://catalog.example.test/white\u00a0space'},
])
def test_source_config_invalid_values_cannot_pass_preview_then_fail_constructor(raw):
    with pytest.raises(O.OpdsError):
        O.validate_opds_source_config(raw)
    if isinstance(raw, dict) and set(raw) <= {'feed_url', 'contact', 'search_template', 'public_acquisition'}:
        if 'feed_url' in raw:
            with pytest.raises(O.OpdsError):
                O.OpdsProvider(lambda *_args, **_kwargs: pytest.fail('no request'), **raw)


@pytest.mark.parametrize('url', [
    'http://127.0.0.1/feed', 'https://192.168.1.2/feed', 'https://[::1]/feed',
    'https://localhost/feed', 'https://host.internal/feed',
])
def test_private_urls_are_inert_configuration_data_not_a_network_permission(url):
    assert O.validate_opds_url(url) == url
    canonical = O.validate_opds_source_config({'feed_url': url})
    assert canonical['feed_url'] == url
    assert set(canonical) == {'feed_url', 'contact', 'search_template', 'public_acquisition'}


def test_default_transport_still_refuses_private_opds_without_fixture_lease():
    # There is no server, injected fetch, lease or allow-private configuration.
    # The real production transport must reject the address before connecting.
    from cozone.core.media_transport import MediaTransportError

    provider = O.OpdsProvider(feed_url='http://127.0.0.1:1/feed')
    with pytest.raises(MediaTransportError, match='非公网|已阻止连接'):
        provider.search('', timeout=5)


@pytest.mark.parametrize('last_label_length,accepted', [(55, True), (56, False)])
def test_source_config_checks_contact_length_after_url_canonicalization(last_label_length, accepted):
    contact = 'https://' + '.'.join(('a' * 63, 'b' * 63, 'c' * 63, 'd' * last_label_length))
    raw = {'feed_url': FEED_URL, 'contact': contact}
    assert len(contact) in (255, 256)
    if not accepted:
        with pytest.raises(O.OpdsError, match='256'):
            O.validate_opds_source_config(raw)
        with pytest.raises(O.OpdsError, match='256'):
            O.OpdsProvider(lambda *_args, **_kwargs: pytest.fail('no request'), **raw)
        return
    canonical = O.validate_opds_source_config(raw)
    assert len(canonical['contact']) == 256 and canonical['contact'].endswith('/')
    assert O.validate_opds_source_config(canonical) == canonical
    provider = O.OpdsProvider(lambda *_args, **_kwargs: pytest.fail('no request'), **canonical)
    assert provider.contact == canonical['contact']


def test_source_config_checks_absolute_template_budget_before_returning_canonical_value():
    base = 'https://catalog.example.test/' + 'x' * 1770 + '/feed'
    template = 'search?q={query}' + '&n={count?}' * 30
    assert len(O.urljoin(base, template)) > O.MAX_URL
    assert len(O.urljoin(base, O._template(template, 'opds-validation'))) <= O.MAX_URL
    with pytest.raises(O.OpdsError, match='模板'):
        O.validate_opds_source_config({'feed_url': base, 'search_template': template})


def test_source_config_query_operator_keeps_current_feed_path_after_canonicalization():
    canonical = O.validate_opds_source_config({'feed_url': FEED_URL, 'search_template': '{?query}'})
    assert canonical['search_template'] == FEED_URL + '{?query}'
    assert O.validate_opds_source_config(canonical) == canonical
    expected = FEED_URL + '?query=needle'
    fetch = Fetcher({expected: feed(entry(title='Needle book', links=acquisition()))})
    provider = O.OpdsProvider(fetch, **canonical)
    assert provider.search('needle').items[0].title == 'Needle book'
    assert [url for url, _ in fetch.calls] == [expected]


def test_source_config_rejects_oversized_search_before_template_processing():
    class DoNotProcess(str):
        def __contains__(self, value):
            pytest.fail('oversized raw templates must be rejected before placeholder scans')

    oversized = DoNotProcess('__opds_query_placeholder__' + '_' * (O.MAX_URL * 2))
    with pytest.raises(O.OpdsError, match='有界'):
        O.validate_opds_source_config({'feed_url': FEED_URL, 'search_template': oversized})
