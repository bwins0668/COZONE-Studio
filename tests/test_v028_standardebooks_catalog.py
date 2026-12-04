"""Public catalogue metadata tests; no book payload, network or user profile.

The compressed constants at the end preserve three exact anonymous public HTML
metadata responses. They are passive fixtures, never executable documents.
"""
import base64
from dataclasses import replace
import hashlib
from types import SimpleNamespace
import zlib

import pytest

from cozone.core.aggregation_models import CatalogItem
from cozone.core.media_transport import MediaCancelled
from cozone.core import standardebooks_catalog as se

ORIGIN = "https://standardebooks.org"
BOOK = ORIGIN + "/ebooks/jane-austen/pride-and-prejudice"


def document(main):
    return ('<!DOCTYPE html><html><head><title>Metadata</title></head><body><main>'
            + main + '</main></body></html>').encode()


def card(number, *, title=None, author="Writer"):
    slug = f"/ebooks/writer/book-{number}"
    return (f'<li typeof="schema:Book" about="{slug}"><p><a property="schema:url" href="{slug}">'
            f'<span property="schema:name">{title or str(number)}</span></a></p>'
            f'<p property="schema:author" class="author"><a><span property="schema:name">{author}</span></a></p></li>')


def catalogue(*cards, query="", next_href=""):
    next_link = f'<nav class="pagination"><a rel="next" href="{next_href}">Next</a></nav>' if next_href else ""
    return document(f'<form action="/ebooks" method="GET" rel="search"><input name="query" value="{query}"/></form>'
                    + '<ol class="ebooks-list">' + ''.join(cards) + '</ol>' + next_link)


def encoding(filename="jane-austen_pride-and-prejudice.epub", mime="application/epub+zip", *, href=None, extra=""):
    href = href if href is not None else f"/ebooks/jane-austen/pride-and-prejudice/downloads/{filename}"
    return (f'<li property="schema:encoding" typeof="schema:MediaObject">'
            f'<meta property="schema:encodingFormat" content="{mime}"/>{extra}'
            f'<p><a property="schema:contentUrl" href="{href}">{filename}</a></p></li>')


def detail(*encodings, categories='<meta property="schema:category" content="nologinrequired"/>', about=None, extra=""):
    return document(f'<article typeof="schema:Book" about="{about or BOOK}">'
                    f'<meta property="schema:url" content="{BOOK}"/>'
                    '<meta property="schema:abstract" content="Actual book abstract."/>'
                    '<section id="read-free">' + categories
                    + '<meta property="schema:license" content="https://creativecommons.org/publicdomain/zero/1.0/"/>'
                    '<p class="us-pd-warning">Public domain in the United States; check local law.</p>'
                    '<section id="download"><ul>' + ''.join(encodings) + '</ul></section></section>'
                    + extra + '</article>')


def selected():
    return CatalogItem("standard_ebooks", BOOK, "ebooks", "Pride and Prejudice", source_url=BOOK)


class Fetch:
    def __init__(self, *bodies, final=None, mime="application/xhtml+xml", after=None):
        self.bodies, self.final, self.mime, self.after = bodies, final, mime, after
        self.calls = []

    def __call__(self, url, **kwargs):
        index = len(self.calls)
        self.calls.append((url, kwargs))
        body = self.bodies[min(index, len(self.bodies) - 1)]
        if self.after:
            self.after()
        return SimpleNamespace(url=self.final or url, body=body, content_type=self.mime)


def test_constructor_is_inert_and_identifies_public_html_distinct_from_private_opds():
    fetch = Fetch(catalogue())
    provider = se.StandardEbooksCatalog(fetch)
    assert fetch.calls == []
    assert provider.info.id == "standard_ebooks"
    assert "OPDS" in provider.info.description


def test_source_and_default_transport_are_shared_guarded_metadata_only():
    from cozone.core.aggregation_http import fetch_document
    assert se.StandardEbooksCatalog()._fetch is fetch_document


def test_actual_get_form_query_and_literal_title_author_semantics():
    fetch = Fetch(catalogue(card(1, title="Title", author="Creator"), query="Title &amp; Writer"))
    page = se.StandardEbooksCatalog(fetch).search("Title & Writer", proxy="http://proxy.invalid:8080")
    assert fetch.calls[0][0] == ORIGIN + "/ebooks?query=Title+%26+Writer"
    assert fetch.calls[0][1]["max_bytes"] == 4194304
    assert fetch.calls[0][1]["proxy"] == "http://proxy.invalid:8080"
    assert 0 < fetch.calls[0][1]["timeout"] <= 25
    assert page.items[0].title == "Title"
    assert page.items[0].creators == ("Creator",)
    assert page.items[0].license == "" and page.items[0].formats == ()


def test_small_limit_remainders_are_not_lost_or_prefetched_before_user_next():
    fetch = Fetch(catalogue(*(card(i) for i in range(12)), next_href="/ebooks?page=2"), catalogue(card(12)))
    provider = se.StandardEbooksCatalog(fetch)
    page = provider.search("", limit=2)
    seen = list(page.items)
    for _ in range(5):
        assert len(fetch.calls) == 1 and page.next_cursor
        page = provider.search("", cursor=page.next_cursor, limit=2)
        seen.extend(page.items)
    assert [i.title for i in seen] == [str(i) for i in range(12)]
    assert len(fetch.calls) == 1
    page = provider.search("", cursor=page.next_cursor, limit=2)
    assert [i.title for i in page.items] == ["12"] and not page.next_cursor
    assert len(fetch.calls) == 2 and fetch.calls[1][0] == ORIGIN + "/ebooks?page=2"


def test_exact_query_cursor_binding_and_unknown_cursor_fail_before_network():
    fetch = Fetch(catalogue(card(1), card(2), query="First"))
    provider = se.StandardEbooksCatalog(fetch)
    page = provider.search("First", limit=1)
    with pytest.raises(ValueError, match="搜索词"):
        provider.search("Other", cursor=page.next_cursor)
    with pytest.raises(ValueError, match="游标"):
        provider.search("First", cursor="se_" + "0" * 32)
    assert len(fetch.calls) == 1


def test_cursors_are_bounded_and_expire_without_refetch(monkeypatch):
    current = [100.0]
    monkeypatch.setattr(se.time, "monotonic", lambda: current[0])
    provider = se.StandardEbooksCatalog(Fetch(catalogue(card(1), card(2))))
    first = provider.search("", limit=1).next_cursor
    for _ in range(se.MAX_CURSORS):
        provider.search("", limit=1)
    assert len(provider._pending) == se.MAX_CURSORS and first not in provider._pending
    final = provider.search("", limit=1).next_cursor
    current[0] += se.CURSOR_TTL
    with pytest.raises(ValueError, match="失效"):
        provider.search("", cursor=final)


@pytest.mark.parametrize("href", [
    "http://standardebooks.org/ebooks?page=2", "https://evil.invalid/ebooks?page=2",
    "//evil.invalid/ebooks?page=2", "/feeds/opds", "/ebooks?page=2&query=Other",
    "/ebooks?page=1", "/ebooks?page=3", "/ebooks?page=2&page=2",
    "/ebooks?page=2#fragment", "/ebooks?page=2&sort=popularity", "/ebooks?page=0",
])
def test_next_must_be_observed_same_origin_next_sequential_query_page(href):
    fetch = Fetch(catalogue(card(1), next_href=href.replace("&", "&amp;")))
    with pytest.raises(ValueError):
        se.StandardEbooksCatalog(fetch).search("")
    assert len(fetch.calls) == 1


@pytest.mark.parametrize("url", [
    "http://standardebooks.org/ebooks", "https://evil.invalid/ebooks",
    ORIGIN + "/ebooks?page=2", ORIGIN + "/sessions/new", ORIGIN + "/ebooks?query=Other",
])
def test_unrequested_response_redirect_does_not_become_requested_search(url):
    with pytest.raises(ValueError):
        se.StandardEbooksCatalog(Fetch(catalogue(card(1)), final=url)).search("")


def test_duplicate_result_identity_is_deduplicated_and_empty_search_is_valid():
    provider = se.StandardEbooksCatalog(Fetch(catalogue(card(1), card(1)), catalogue()))
    assert len(provider.search("").items) == 1
    assert provider.search("").items == ()


def test_missing_results_container_is_not_silently_an_empty_or_successful_search():
    raw = document('<form action="/ebooks" method="GET" rel="search"><input name="query" value=""/></form><p>Loading...</p>')
    with pytest.raises(ValueError, match="结构"):
        se.StandardEbooksCatalog(Fetch(raw)).search("")


def zero_result(*, about=ORIGIN + "/ebooks?query=NoMatch", extra="", message=None):
    message = message if message is not None else ('No ebooks matched your filters. You can try different filters, or '
                                                  '<a href="/ebooks">browse all of our ebooks</a>.')
    return document('<form action="/ebooks" method="GET" rel="search"><input name="query" value="NoMatch"/></form>'
                    '<p class="no-results">' + message + '</p>' + extra).replace(
                        b'<main>', ('<main class="ebooks" typeof="schema:SearchResultsPage" about="' + about + '">').encode())


def test_observed_explicit_zero_result_state_is_empty_without_followup_or_next():
    fetch = Fetch(zero_result())
    page = se.StandardEbooksCatalog(fetch).search("NoMatch")
    assert page.items == () and not page.next_cursor and not page.truncated
    assert len(fetch.calls) == 1


@pytest.mark.parametrize("extra", [
    '<ol class="ebooks-list"></ol>', card(1), '<a rel="next" href="/ebooks?query=NoMatch&amp;page=2">Next</a>',
    '<p class="no-results">No ebooks matched your filters.</p>',
])
def test_empty_marker_cannot_hide_results_pagination_or_conflicting_structure(extra):
    with pytest.raises(ValueError, match="空结果"):
        se.StandardEbooksCatalog(Fetch(zero_result(extra=extra))).search("NoMatch")


@pytest.mark.parametrize("about", [ORIGIN + "/ebooks?query=Other", ORIGIN + "/ebooks?query=NoMatch&page=2",
                                    "https://evil.invalid/ebooks?query=NoMatch", ORIGIN + "/sessions/new", ""])
def test_empty_state_must_be_bound_to_exact_requested_query_and_page(about):
    with pytest.raises(ValueError):
        se.StandardEbooksCatalog(Fetch(zero_result(about=about.replace('&', '&amp;')))).search("NoMatch")


@pytest.mark.parametrize("message", ["Loading...", "No ebooks matched your filters. Sign in to continue.", ""])
def test_empty_css_class_without_observed_no_results_semantics_is_not_empty_success(message):
    with pytest.raises(ValueError, match="空结果"):
        se.StandardEbooksCatalog(Fetch(zero_result(message=message))).search("NoMatch")


@pytest.mark.parametrize("query", [True, None, "x" * 1025, "control\n", "\x7f"])
def test_invalid_queries_do_not_fetch(query):
    fetch = Fetch(catalogue())
    with pytest.raises(ValueError):
        se.StandardEbooksCatalog(fetch).search(query)
    assert fetch.calls == []


@pytest.mark.parametrize("limit", [True, 0, -1, 51, 1.0])
def test_invalid_page_sizes_do_not_fetch(limit):
    fetch = Fetch(catalogue())
    with pytest.raises(ValueError):
        se.StandardEbooksCatalog(fetch).search("", limit=limit)
    assert fetch.calls == []


def test_book_identity_and_each_file_option_have_actual_mime_and_public_access():
    provider = se.StandardEbooksCatalog(Fetch(detail(encoding(), encoding("book.pdf", "application/pdf"))))
    options = provider.detail(selected())
    assert [o.format for o in options] == ["epub", "pdf"]
    assert all(o.downloadable and o.source_url == BOOK and o.item_id == BOOK for o in options)
    assert "United States" in options[0].license and "creativecommons.org" in options[0].license
    assert "Actual book abstract" in options[0].note
    assert options[0].size_bytes is None


@pytest.mark.parametrize("filename,mime,format_name,public", [
    ("book.kepub.epub", "application/kepub+zip", "epub", True),
    ("book.azw3", "application/x-mobipocket-ebook", "azw3", True),
    ("book.mobi", "application/x-mobipocket-ebook", "mobi", True),
    ("book.txt", "text/plain", "txt", False),
])
def test_other_real_formats_keep_identity_and_actual_saver_capability(filename, mime, format_name, public):
    option, = se.StandardEbooksCatalog(Fetch(detail(encoding(filename, mime)))).detail(selected())
    assert option.format == format_name and option.mime == mime
    assert option.availability == ("public" if public else "unavailable")
    assert option.downloadable is public
    assert option.url.endswith("?source=download")
    if not public:
        assert "EPUB/PDF" in option.note


@pytest.mark.parametrize("mime", ["application/pdf", "text/html", "application/xhtml+xml", ""])
def test_conflicting_or_missing_mime_cannot_make_epub_public(mime):
    option, = se.StandardEbooksCatalog(Fetch(detail(encoding(mime=mime)))).detail(selected())
    assert option.availability == "unavailable" and not option.downloadable


@pytest.mark.parametrize("categories,expected", [
    ("", "unavailable"),
    ('<meta property="schema:category" content="loginrequired"/>', "needs_auth"),
    ('<meta property="schema:category" content="nologinrequired"/><meta property="schema:category" content="buy"/>', "unavailable"),
])
def test_license_or_visible_download_link_is_not_proof_of_open_access(categories, expected):
    option, = se.StandardEbooksCatalog(Fetch(detail(encoding(), categories=categories))).detail(selected())
    assert option.availability == expected and not option.downloadable


@pytest.mark.parametrize("filename,mime", [("book.acsm", "application/vnd.adobe.adept+xml"),
                                          ("book.lcpl", "application/vnd.readium.lcp.license.v1.0+json")])
def test_protection_license_file_is_never_public(filename, mime):
    option, = se.StandardEbooksCatalog(Fetch(detail(encoding(filename, mime)))).detail(selected())
    assert option.drm and option.availability == "protected" and not option.downloadable


@pytest.mark.parametrize("href", [
    "/ebooks/other-writer/other-book/downloads/book.epub", "/sessions/new",
    "/ebooks/jane-austen/pride-and-prejudice/text/single-page",
    BOOK + "/downloads/subdirectory/book.epub", BOOK + "/downloads/../book.epub",
    BOOK + "/downloads/book.epub?token=123", "http://standardebooks.org/file.epub",
    "https://evil.invalid/book.epub", "javascript:download()",
])
def test_file_must_be_real_selected_work_download_not_login_text_or_foreign(href):
    with pytest.raises(ValueError):
        se.StandardEbooksCatalog(Fetch(detail(encoding(href=href)))).detail(selected())


@pytest.mark.parametrize("item", [
    replace(selected(), item_id="other"), replace(selected(), provider_id="other"),
    replace(selected(), source_url=ORIGIN + "/ebooks/jane-austen"),
    replace(selected(), redacted=True), replace(selected(), kind="music"),
])
def test_invalid_selected_identity_refused_before_fetch(item):
    fetch = Fetch(detail(encoding()))
    with pytest.raises(ValueError):
        se.StandardEbooksCatalog(fetch).detail(item)
    assert fetch.calls == []


def test_detail_final_and_article_identity_must_match_selected_work():
    with pytest.raises(ValueError):
        se.StandardEbooksCatalog(Fetch(detail(encoding()), final=ORIGIN + "/ebooks/writer/another-book")).detail(selected())
    with pytest.raises(ValueError):
        se.StandardEbooksCatalog(Fetch(detail(encoding(), about=ORIGIN + "/ebooks/writer/another-book"))).detail(selected())


def test_nested_author_and_publisher_schema_urls_do_not_rebind_book():
    extra = '<div property="schema:publisher"><meta property="schema:url" content="https://standardebooks.org"/></div>'
    option, = se.StandardEbooksCatalog(Fetch(detail(encoding(), extra=extra))).detail(selected())
    assert option.downloadable


def test_duplicate_encoding_is_deduplicated_without_changing_selected_id():
    options = se.StandardEbooksCatalog(Fetch(detail(encoding(), encoding()))).detail(selected())
    assert len(options) == 1 and options[0].item_id == BOOK


def test_ambiguous_multiple_mime_or_link_declarations_fail_visibly():
    enc = encoding(extra='<meta property="schema:encodingFormat" content="application/pdf"/>')
    with pytest.raises(ValueError, match="多个 MIME"):
        se.StandardEbooksCatalog(Fetch(detail(enc))).detail(selected())
    enc = encoding(extra='<a property="schema:contentUrl" href="/login">Login</a>')
    with pytest.raises(ValueError, match="不明确"):
        se.StandardEbooksCatalog(Fetch(detail(enc))).detail(selected())


def test_inert_templates_hidden_markup_and_read_online_are_not_file_options():
    enc = encoding()
    raw = detail(enc, extra='<template>' + encoding("evil.pdf", "application/pdf") + '</template>')
    options = se.StandardEbooksCatalog(Fetch(raw)).detail(selected())
    assert len(options) == 1 and options[0].format == "epub"
    raw = detail('<div hidden="hidden">' + enc + '</div>')
    assert se.StandardEbooksCatalog(Fetch(raw)).detail(selected()) == ()


@pytest.mark.parametrize("body,mime", [
    (b'x' * (se.MAX_BODY + 1), "text/html"), ("not bytes", "text/html"),
    (b'{}', "application/json"), (b'PKxxx', "application/epub+zip"),
    (b'<html><body>Login</body></html>', "text/html"),
    (b'<!DOCTYPE html [<!ENTITY x "boom">]><html></html>', "text/html"),
    (b'<!DOCTYPE html SYSTEM "file:///private"><html></html>', "text/html"),
    (b'<html><body>\xff</body></html>', "text/html"),
    (b'<html><body>\x00</body></html>', "text/html"),
    (b'<html><main></html>', "text/html"),
])
def test_invalid_masquerading_or_oversize_metadata_fails(body, mime):
    with pytest.raises(ValueError):
        se.StandardEbooksCatalog(Fetch(body, mime=mime)).search("")


@pytest.mark.parametrize("payload", [
    '<div>' * (se.MAX_DEPTH + 1) + '</div>' * (se.MAX_DEPTH + 1),
    '<br/>' * (se.MAX_NODES + 1),
    '<p ' + ' '.join(f'a{i}="x"' for i in range(33)) + '>x</p>',
    '<p data-long="' + 'x' * 16385 + '">x</p>',
    '<p a="1" a="2">duplicate</p>',
])
def test_html_depth_nodes_attributes_and_attribute_lengths_are_bounded(payload):
    with pytest.raises(ValueError):
        se.StandardEbooksCatalog(Fetch(document(payload))).search("")


def test_cancel_before_after_fetch_and_during_parse_propagates():
    fetch = Fetch(catalogue())
    with pytest.raises(MediaCancelled):
        se.StandardEbooksCatalog(fetch).search("", cancel=lambda: True)
    assert fetch.calls == []
    stopped = [False]
    fetch = Fetch(catalogue(), after=lambda: stopped.__setitem__(0, True))
    with pytest.raises(MediaCancelled):
        se.StandardEbooksCatalog(fetch).search("", cancel=lambda: stopped[0])
    checks = [0]
    def cancel():
        checks[0] += 1
        return checks[0] > 15
    with pytest.raises(MediaCancelled):
        se.StandardEbooksCatalog(Fetch(catalogue(*(card(i) for i in range(20))))).search("", cancel=cancel)


def test_global_deadline_includes_fetch_and_exceptions_are_not_hidden(monkeypatch):
    now = [1.0]
    monkeypatch.setattr(se.time, "monotonic", lambda: now[0])
    fetch = Fetch(catalogue(), after=lambda: now.__setitem__(0, 30.0))
    with pytest.raises(ValueError, match="超时"):
        se.StandardEbooksCatalog(fetch).search("", timeout=2)
    def broken(*args, **kwargs):
        raise RuntimeError("TLS failure evidence")
    with pytest.raises(RuntimeError, match="TLS failure"):
        se.StandardEbooksCatalog(broken).search("")


@pytest.mark.parametrize("timeout", [True, 0, -1, float('nan'), float('inf'), 121])
def test_invalid_timeouts_are_rejected_without_network(timeout):
    fetch = Fetch(catalogue())
    with pytest.raises(ValueError):
        se.StandardEbooksCatalog(fetch).search("", timeout=timeout)
    assert fetch.calls == []


def test_saved_complete_live_html_metadata_regression_and_source_byte_identity():
    raw = {name: zlib.decompress(base64.b64decode(data)) for name, data in _SAVED.items()}
    assert hashlib.sha256(raw['catalogue']).hexdigest() == '5bceb4c3339df0a8ad4f6e8b48cb6fbea9946ae7230a921a6515ac987c565de4'
    assert hashlib.sha256(raw['search']).hexdigest() == '4d30ffd8e666c1f1c46c250a2079b9e4f353aeb30c3e3353ef9285df7244c082'
    assert hashlib.sha256(raw['detail']).hexdigest() == '5f7df250538411c4e5874cf32bd98c88cce84b46fcad82ba624f597c95d3eeb0'
    catalogue_provider = se.StandardEbooksCatalog(Fetch(raw['catalogue']))
    assert len(catalogue_provider.search("").items) == 12
    fetch = Fetch(raw['search'], raw['detail'])
    provider = se.StandardEbooksCatalog(fetch)
    item, = provider.search("Pride and Prejudice").items
    assert item.title == "Pride and Prejudice" and item.creators == ("Jane Austen",) and item.source_url == BOOK
    options = provider.detail(item)
    assert [o.format for o in options] == ["epub", "azw3", "epub", "epub"]
    assert [o.downloadable for o in options] == [True, True, True, True]
    assert all("United States" in o.license for o in options)
    assert options[2].mime == "application/kepub+zip" and options[2].url.endswith("?source=download")
    assert len(fetch.calls) == 2 and fetch.calls[1][0] == BOOK


def test_saved_actual_production_zero_result_html_and_source_byte_identity():
    raw = zlib.decompress(base64.b64decode(_SAVED_ZERO))
    assert hashlib.sha256(raw).hexdigest() == _SAVED_ZERO_SHA256
    fetch = Fetch(raw)
    page = se.StandardEbooksCatalog(fetch).search('omnigrab-verification-no-result-837d2a')
    assert page.items == () and not page.next_cursor and not page.truncated
    assert len(fetch.calls) == 1


# Exact public metadata fixtures are inserted below, with source SHA assertions
# above. Compression preserves original response bytes without fetching assets.
_SAVED = {
    'catalogue': (
        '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'
    ),
    'search': (
        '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'
    ),
    'detail': (
        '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'
    ),
}

# Exact anonymous production zero-results metadata; no payload fetch.
_SAVED_ZERO_SHA256 = '1fc955c0dc1d463f9572097039fccf92a0869eaab3ece83e501dccd50587672d'
_SAVED_ZERO = (
    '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'
)
