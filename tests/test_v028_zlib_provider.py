"""Synthetic DOM fixtures for the observed anonymous mx/id metadata boundary.

These test search/detail parsing, not online availability, login or file bytes.
"""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone.core import zlib_provider as Z
from cozone.core.aggregation_models import CatalogItem
from cozone.core.media_transport import MediaCancelled, MediaTransportError


def row(item_id="synthetic-book-123", title="Synthetic Book", *, link=None, authors=True, extra=""):
    href = link or "/book/" + item_id
    creator = '<div class="authors"><a>Example Author</a><a>Second Author</a></div>' if authors else ""
    return f'''<tr class="bookRow" data-book_id="{item_id}">
      <td><div class="itemCoverWrapper" data-isbn="9780000000000">
        <a href="{href}"><img data-src="https://covers.example.org/{item_id}.webp"></a></div></td>
      <td><table><tr><td><h3 itemprop="name"><a href="{href}">{title}</a></h3>{creator}</td></tr>
      <tr><td><div class="bookDetailsBox">
        <div class="bookProperty property_year"><div class="property_label">Year:</div>
          <div class="property_value">2025</div></div>
        <div class="bookProperty property_language"><div class="property_value">English</div></div>
        <div class="bookProperty property__file"><div class="property_value">EPUB</div></div>
      </div>{extra}</td></tr></table></td></tr>'''


def search_html(rows=None, *, next_link="", prefix=""):
    return ('<!doctype html><html><body>' + prefix + '<div id="searchResultBox"><table>'
            + (row() if rows is None else rows) + '</table></div>' + next_link + '</body></html>').encode()


def detail_html(anchors='', *, heading=True, format_="EPUB", protection="", size="1.5 MiB"):
    title = '<h1 itemprop="name">Synthetic Book</h1>' if heading else '<h1>Sign in</h1>'
    return (f'''<!doctype html><html><body>{title}<div class="bookDetailsBox">
      <div class="bookProperty property__file"><div class="property_value">{format_}</div></div>
      <div class="bookProperty property_filesize"><div class="property_value">{size}</div></div>
      <div class="bookProperty property_protection"><div class="property_value">{protection}</div></div>
      </div><div class="details-buttons-container">{anchors}</div></body></html>''').encode()


def book():
    return CatalogItem("zlibrary", "synthetic-book-123", "ebooks", "Synthetic Book",
                       source_url=Z.ORIGIN + "/book/synthetic-book-123")


class Fetch:
    def __init__(self, body, *, final_url=None, content_type="text/html; charset=UTF-8", error=None):
        self.body, self.final_url, self.content_type, self.error = body, final_url, content_type, error
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(url=self.final_url or url, body=self.body, content_type=self.content_type)


def test_constructor_is_inert_and_descriptor_does_not_claim_verified_operator():
    fetch = Fetch(search_html())
    provider = Z.ZLibraryProvider(fetch)
    assert fetch.calls == []
    assert provider.info.id == "zlibrary" and provider.info.kind == "ebooks"
    assert provider.info.homepage == "https://z-lib.mx/"
    assert "未独立确认" in provider.info.description and "z-lib.id" in provider.info.description
    assert provider.info.enabled and provider.info.supports_search


def test_nested_bookrow_keeps_title_authors_properties_and_stable_identity():
    result = Z.ZLibraryProvider(Fetch(search_html())).search("Synthetic Book")
    assert len(result.items) == 1
    item = result.items[0]
    assert item.item_id == "synthetic-book-123" and item.title == "Synthetic Book"
    assert item.creators == ("Example Author", "Second Author")
    assert item.year == "2025" and item.language == "English" and item.isbn == "9780000000000"
    assert item.formats == ("epub",) and item.artwork_url.startswith("https://covers.example.org/")
    assert item.source_url == Z.ORIGIN + "/book/synthetic-book-123"
    assert "source_identity_unverified" in item.evidence
    assert result.warnings and result.next_cursor == ""


def test_query_is_encoded_and_explicit_proxy_cancel_timeout_are_forwarded():
    fetch = Fetch(search_html())
    def cancel():
        return False
    Z.ZLibraryProvider(fetch).search("书 & 作者/ISBN?", cancel=cancel, proxy="http://127.0.0.1:8123", timeout=7)
    url, kwargs = fetch.calls[0]
    assert urlsplit(url).path == "/s" and parse_qs(urlsplit(url).query) == {"q": ["书 & 作者/ISBN?"]}
    assert kwargs == dict(cancel=cancel, timeout=7.0, proxy="http://127.0.0.1:8123",
                          max_bytes=Z.MAX_BODY_BYTES, referer="")


def test_next_page_is_observed_scoped_and_requested_only_explicitly():
    link = '<a href="/s?q=Synthetic%20Book&amp;page=2" rel="next">Next</a>'
    fetch = Fetch(search_html(next_link=link))
    provider = Z.ZLibraryProvider(fetch)
    result = provider.search("Synthetic Book")
    assert result.next_cursor == "2" and len(fetch.calls) == 1
    provider.search("Synthetic Book", cursor=result.next_cursor)
    assert parse_qs(urlsplit(fetch.calls[-1][0]).query) == {"q": ["Synthetic Book"], "page": ["2"]}


@pytest.mark.parametrize("href", [
    "https://other.example/s?q=Synthetic+Book&page=2", "http://z-lib.id/s?q=Synthetic+Book&page=2",
    "/s?q=Other&page=2", "/s/?q=Synthetic+Book&page=2", "/s?q=Synthetic+Book&page=3",
    "/s?q=Synthetic+Book&page=2&token=hidden", "/s?q=Synthetic+Book&page=2&page=9",
    "javascript:alert(1)", "/login?q=Synthetic+Book&page=2",
])
def test_untrusted_next_links_never_become_a_cursor(href):
    body = search_html(next_link=f'<a href="{href}" rel="next">Next</a>')
    assert Z.ZLibraryProvider(Fetch(body)).search("Synthetic Book").next_cursor == ""


def test_limit_dedupe_and_bad_rows_do_not_invent_pagination_or_titles():
    body = search_html(row() + row() + row("other-2", "Other")
                       + row("bad", "", link="/book/bad") + row("cross", link="https://else.example/book/cross"))
    result = Z.ZLibraryProvider(Fetch(body)).search("xyz", limit=1)
    assert [item.item_id for item in result.items] == ["synthetic-book-123"]
    assert result.truncated and result.next_cursor == ""


@pytest.mark.parametrize("cursor", [
    False, 2, "https://z-lib.id/s?q=x&page=2", "-1", "0", "1001", "2.0", "２", "9" * 5000,
])
def test_bad_cursor_rejected_before_network(cursor):
    fetch = Fetch(search_html())
    with pytest.raises(ValueError):
        Z.ZLibraryProvider(fetch).search("x", cursor=cursor)
    assert not fetch.calls


@pytest.mark.parametrize("limit", [0, 51, True, 2.5, "25"])
def test_bad_limit_rejected_before_network(limit):
    fetch = Fetch(search_html())
    with pytest.raises(ValueError):
        Z.ZLibraryProvider(fetch).search("x", limit=limit)
    assert not fetch.calls


def test_empty_query_is_inert_and_long_query_is_rejected():
    fetch = Fetch(search_html())
    assert Z.ZLibraryProvider(fetch).search("   ").items == ()
    with pytest.raises(ValueError):
        Z.ZLibraryProvider(fetch).search("x" * 257)
    assert not fetch.calls


@pytest.mark.parametrize("query", ["x", "ab", "书", "三体"])
def test_short_query_mirrors_the_site_minimum_without_network(query):
    # Observed: z-lib.id redirects queries shorter than 3 characters to its
    # homepage. The provider must warn with a usable hint, not fetch that page.
    fetch = Fetch(search_html())
    result = Z.ZLibraryProvider(fetch).search(query)
    assert result.items == () and result.warnings and "3" in result.warnings[0]
    assert not fetch.calls


@pytest.mark.parametrize("final_url", ["http://z-lib.id/s?q=x", "https://else.example/s?q=x",
                                       "https://z-lib.id/login", "https://z-lib.id/s?q=other"])
def test_unexpected_final_metadata_origin_or_entry_rejected(final_url):
    fetch = Fetch(search_html(), final_url=final_url)
    with pytest.raises((ValueError, MediaTransportError)):
        Z.ZLibraryProvider(fetch).search("xyz")


@pytest.mark.parametrize("body,content_type", [
    (b'{"items": []}', "application/json"), (b'<html></html>', "application/pdf"),
    (b'{"items": []}', "text/html"), (b'<html>\xff</html>', "text/html"),
    (b'<html>' + b'x' * Z.MAX_BODY_BYTES, "text/html"),
    (b'<!ENTITY x SYSTEM "file:///private"><html></html>', "text/html"),
])
def test_non_html_invalid_encoding_oversize_entities_fail_closed(body, content_type):
    with pytest.raises((ValueError, MediaTransportError)):
        Z.ZLibraryProvider(Fetch(body, content_type=content_type)).search("xyz")


def test_changed_layout_returns_explicit_empty_warning_not_fabricated_books():
    result = Z.ZLibraryProvider(Fetch(b'<html><h1>Verification required</h1></html>')).search("xyz")
    assert result.items == () and result.warnings


@pytest.mark.parametrize("body", [b'<html>' + b'<div>' * 70,
                                  b'<html>' + b'<br>' * (Z.MAX_NODES + 1)])
def test_html_depth_and_node_limits_are_independent_of_size_limit(body):
    with pytest.raises(ValueError, match="上限"):
        Z.ZLibraryProvider(Fetch(body)).search("xyz")


def test_script_base_and_comments_cannot_inject_book_entries():
    injected = '<script>' + row("evil", "Bad") + '</script><template>' + row("template", "Bad") + '</template>'
    body = search_html(prefix='<base href="https://else.example/">' + injected)
    result = Z.ZLibraryProvider(Fetch(body)).search("xyz")
    assert len(result.items) == 1 and result.items[0].source_url.startswith(Z.ORIGIN + "/book/")


def test_cancel_before_and_after_fetch_and_transport_failure_are_not_hidden():
    fetch = Fetch(search_html())
    with pytest.raises(MediaCancelled):
        Z.ZLibraryProvider(fetch).search("xyz", cancel=lambda: True)
    assert not fetch.calls
    states = iter((False, False, True))
    with pytest.raises(MediaCancelled):
        Z.ZLibraryProvider(fetch).search("xyz", cancel=lambda: next(states))
    assert len(fetch.calls) == 1
    error = MediaTransportError("fixture TLS validation failed")
    with pytest.raises(MediaTransportError, match="TLS"):
        Z.ZLibraryProvider(Fetch(b'', error=error)).search("xyz")


@pytest.mark.parametrize("href,label", [
    ("/login", "Login to Z-lib"), ("/login?next=/files/book.epub", "Download"),
    ("/%6cogin", "Download"), ("/folder/../login", "Download"),
    ("/login;session=fixture", "Download"), ("/opaque-entry", "Sign in to download"),
    ("/opaque-entry", "登录后下载"),
])
def test_detail_login_button_is_needs_auth_with_no_payload_url(href, label):
    html = detail_html(f'<a class="dlButton addDownloadedBook" href="{href}">{label}</a>')
    options = Z.ZLibraryProvider(Fetch(html)).detail(book())
    assert len(options) == 1
    option = options[0]
    assert option.availability == "needs_auth" and option.url == "" and not option.downloadable
    assert option.format == "epub" and option.size_bytes == 1_572_864
    assert option.source_url == book().source_url and "未登录" in option.note


def test_detail_falls_back_to_search_row_format_when_file_block_is_absent():
    # The live anonymous page comments out its file block; the format already
    # observed in the search row must carry into the needs_auth option.
    html = detail_html('<a class="dlButton addDownloadedBook" href="/login">Login to Z-lib</a>', format_="")
    option = Z.ZLibraryProvider(Fetch(html)).detail(replace(book(), formats=("epub",)))[0]
    assert option.availability == "needs_auth" and option.format == "epub"
    assert option.mime == "application/epub+zip"


def test_public_signed_file_keeps_operational_query_and_stable_option_identity_without_cache():
    def body(token):
        return detail_html(f'<a class="dlButton" href="/files/book.epub?signature={token}&amp;expires=1">Download</a>')
    fetch = Fetch(body("one"))
    provider = Z.ZLibraryProvider(fetch)
    first = provider.detail(book())[0]
    fetch.body = body("two")
    second = provider.detail(book())[0]
    assert first.downloadable and first.availability == "public"
    assert first.option_id == second.option_id and first.url != second.url and len(fetch.calls) == 2
    assert "signature=one" in first.url and "signature=two" in second.url
    assert first.size_bytes == 1_572_864 and first.mime == "application/epub+zip"
    assert fetch.calls[0][1]["referer"] == Z.ORIGIN
    assert "anonymous_https_detail_acquisition_anchor" in first.evidence


def test_global_login_navigation_does_not_hide_real_public_acquisition():
    body = detail_html('<a href="/login">Login</a><a class="dlButton" href="/files/book.pdf">PDF</a>', format_="PDF")
    options = Z.ZLibraryProvider(Fetch(body)).detail(book())
    assert len(options) == 1 and options[0].downloadable and options[0].format == "pdf"


@pytest.mark.parametrize("extra", ['class="dlButton preview"', 'class="dlButton" data-preview="true"',
                                   'class="dlButton" data-sample="1"'])
def test_explicit_preview_markers_never_become_full_download(extra):
    html = detail_html(f'<a {extra} href="/files/book.epub">Read preview</a>')
    option = Z.ZLibraryProvider(Fetch(html)).detail(book())[0]
    assert option.availability == "preview" and not option.downloadable


def test_source_protected_acquisition_remains_protected_not_public():
    option = Z.ZLibraryProvider(Fetch(detail_html('<a class="dlButton" href="/files/book.epub">Get</a>',
                                               protection="Adobe DRM"))).detail(book())[0]
    assert option.availability == "protected" and option.drm and not option.downloadable and option.url == ""


@pytest.mark.parametrize("href", ["http://files.example/book.epub", "https://user:secret@files.example/book.epub",
                                  "https://127.0.0.1/book.epub", "https://224.0.0.1/book.epub",
                                  "https://[::1]/book.epub", "file:///book.epub", "javascript:alert(1)",
                                  "/book/other-123", "/s?q=book", "/faq"])
def test_non_file_unsafe_or_page_acquisition_is_not_downloadable(href):
    options = Z.ZLibraryProvider(Fetch(detail_html(f'<a class="dlButton" href="{href}">Get</a>'))).detail(book())
    assert not any(option.downloadable for option in options)


def test_unknown_format_and_explicit_html_mime_are_not_claimed_as_ebooks():
    options = Z.ZLibraryProvider(Fetch(detail_html('<a class="dlButton" href="/download?filename=x.pdf">Get</a>',
                                                 format_=""))).detail(book())
    assert options[0].availability == "unavailable"


@pytest.mark.parametrize("mime", ["application/javascript", "image/svg+xml", "image/png", "text/html"])
def test_non_ebook_mime_does_not_borrow_the_book_metadata_format(mime):
    html = detail_html(f'<a class="dlButton" type="{mime}" href="/download">Get</a>')
    assert Z.ZLibraryProvider(Fetch(html)).detail(book())[0].availability == "unavailable"
    html = detail_html('<a class="dlButton" type="text/html" href="/download">Get</a>')
    options = Z.ZLibraryProvider(Fetch(html)).detail(book())
    assert options[0].availability == "unavailable"


def test_missing_book_heading_and_wrong_book_button_fail_closed():
    options = Z.ZLibraryProvider(Fetch(detail_html('<a class="dlButton" href="/files/other.epub">Get</a>',
                                                 heading=False))).detail(book())
    assert options[0].availability == "unavailable" and not options[0].downloadable
    html = detail_html('<a class="dlButton" data-book_id="other" href="/files/other.epub">Get</a>')
    options = Z.ZLibraryProvider(Fetch(html)).detail(book())
    assert options[0].availability == "unavailable"


def test_detail_item_identity_is_checked_before_any_network():
    fetch = Fetch(detail_html())
    provider = Z.ZLibraryProvider(fetch)
    for item in (replace(book(), provider_id="other"), replace(book(), item_id="../private"),
                 replace(book(), source_url="https://other.example/book/synthetic-book-123"),
                 replace(book(), source_url=Z.ORIGIN + "/book/other-123")):
        with pytest.raises(ValueError):
            provider.detail(item)
    assert not fetch.calls


def test_redacted_catalog_values_cannot_start_resolution():
    fetch = Fetch(detail_html())
    with pytest.raises(ValueError):
        Z.ZLibraryProvider(fetch).detail(replace(book(), source_url="", redacted=True))
    assert not fetch.calls


def test_absurd_or_unknown_size_and_non_ascii_metadata_stay_bounded():
    body = detail_html('<a class="dlButton" href="/files/book.epub">Get</a>', size='9' * 1024 + ' GB')
    assert Z.ZLibraryProvider(Fetch(body)).detail(book())[0].size_bytes is None
    result = Z.ZLibraryProvider(Fetch(search_html(row(title="书" * 2000)))).search("xyz")
    assert len(result.items[0].title.encode()) <= 1024


def test_no_body_or_files_are_downloaded_by_detail_parser():
    fetch = Fetch(detail_html('<a class="dlButton" href="/files/book.epub">Get</a>'))
    Z.ZLibraryProvider(fetch).detail(book())
    assert [url for url, _ in fetch.calls] == [book().source_url]
