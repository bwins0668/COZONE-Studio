"""Public index and listed mirror behavior; all responses are synthetic metadata."""
from dataclasses import replace
import json
from types import SimpleNamespace
import time

import pytest

from cozone.core import gutenberg_catalog as G
from cozone.core.aggregation_models import CatalogItem
from cozone.core.media_transport import MediaCancelled, MediaTransportError


def selected(number="42"):
    return CatalogItem("gutenberg", number, "ebooks", "Selected", source_url=f"https://www.gutenberg.org/ebooks/{number}")


def book(number=42, title="Selected Book"):
    return dict(id=number, title=title, authors=[{"name": "Fixture Writer"}], languages=["en"], media_type="Text")


def page(*books, next=None):
    return dict(count=len(books), results=list(books), next=next)


def rdf(number="42", *, base="http://www.gutenberg.org/", title="Selected Book", rights="Public domain in the USA."):
    return (f'<rdf:RDF xmlns:rdf="{G._RDF}" xmlns:p="{G._PG}" xmlns:d="{G._DCT}" xml:base="{base}">'
            f'<p:ebook rdf:about="ebooks/{number}"><d:title>{title}</d:title><d:rights>{rights}</d:rights>'
            '</p:ebook></rdf:RDF>').encode()


class Fetch:
    def __init__(self, body, directory=b""):
        self.body, self.directory, self.calls = body, directory, []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        body = self.body(url) if callable(self.body) else self.body
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        if self.directory and not url.endswith(".rdf"):
            body = self.directory
        return SimpleNamespace(url=url, body=body, content_type="application/json")


def test_constructor_inert_public_index_search_and_cached_page_does_not_drop_remainder():
    fetcher = Fetch(page(book(42), book(43), book(44)))
    provider = G.GutenbergCatalog(fetcher)
    assert not fetcher.calls
    first = provider.search("Selected", limit=2, proxy="http://127.0.0.1:7890")
    assert [row.item_id for row in first.items] == ["42", "43"] and first.next_cursor
    second = provider.search("Selected", limit=2, cursor=first.next_cursor)
    assert [row.item_id for row in second.items] == ["44"] and not second.next_cursor
    assert len(fetcher.calls) == 1
    assert fetcher.calls[0][0] == G.INDEX_URL + "?search=Selected"
    assert fetcher.calls[0][1]["max_bytes"] == 4194304
    assert fetcher.calls[0][1]["proxy"] == "http://127.0.0.1:7890"
    assert "Gutendex" in first.warnings[0] and "gutendex:public-metadata-index" in first.items[0].evidence


def test_public_next_page_uses_actual_https_url_and_new_page_snapshot():
    next_url = G.INDEX_URL + "?page=2&search=Selected"
    fetcher = Fetch(lambda url: page(book(43)) if "page=2" in url else page(book(42), next=next_url))
    provider = G.GutenbergCatalog(fetcher)
    first = provider.search("Selected")
    second = provider.search("Selected", cursor=first.next_cursor)
    assert second.items[0].item_id == "43" and [url for url, _ in fetcher.calls][-1] == next_url


def test_cursor_query_binding_and_changed_cached_snapshot_are_not_silent():
    fetcher = Fetch(page(book(42), book(43)))
    provider = G.GutenbergCatalog(fetcher)
    first = provider.search("Selected", limit=1)
    with pytest.raises(ValueError, match="翻页"):
        provider.search("Other", cursor=first.next_cursor)
    provider._cache.clear()
    fetcher.body = page(book(42), book(44))
    with pytest.raises(ValueError, match="已更新"):
        provider.search("Selected", cursor=first.next_cursor)


@pytest.mark.parametrize("next_url", ["http://gutendex.com/books/?page=2&search=Selected",
                                      "https://evil.example/books/?page=2&search=Selected",
                                      "https://gutendex.com/books/?page=2&search=Other",
                                      "https://gutendex.com/books/?page=1&search=Selected", 1, True,
                                      ["https://gutendex.com/books/?page=2&search=Selected"]])
def test_untrusted_or_nonprogress_next_page_is_not_followed(next_url):
    fetcher = Fetch(page(book(), next=next_url))
    result = G.GutenbergCatalog(fetcher).search("Selected")
    assert not result.next_cursor and result.truncated and len(fetcher.calls) == 1


def test_long_valid_encoded_query_can_follow_its_own_cursor():
    query = "+" * 1024
    fetcher = Fetch(page(book(42), book(43)))
    provider = G.GutenbergCatalog(fetcher)
    first = provider.search(query, limit=1)
    assert 4096 < len(first.next_cursor) <= 8192
    second = provider.search(query, cursor=first.next_cursor, limit=1)
    assert second.items[0].item_id == "43" and len(fetcher.calls) == 1


@pytest.mark.parametrize("final", [G.INDEX_URL + "?search=other", G.INDEX_URL + "?search=Selected&page=2",
                                   "https://gutendex.com/other?search=Selected"])
def test_same_host_redirect_cannot_rebind_search_page_or_query(final):
    def fetcher(url, **kwargs):
        return SimpleNamespace(url=final, body=json.dumps(page(book())).encode(), content_type="application/json")

    provider = G.GutenbergCatalog(fetcher)
    with pytest.raises(ValueError):
        provider.search("Selected")
    assert not provider._cache


def test_equivalent_index_query_order_and_default_page_are_accepted():
    def fetcher(url, **kwargs):
        return SimpleNamespace(url=G.INDEX_URL + "?page=1&search=Selected", body=json.dumps(page(book())).encode(),
                               content_type="application/json")

    assert G.GutenbergCatalog(fetcher).search("Selected").items[0].item_id == "42"


def test_same_host_rdf_redirect_cannot_change_selected_book():
    calls = []

    def fetcher(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(url=G.MIRROR + "/cache/epub/99/pg99.rdf", body=rdf(), content_type="application/rdf+xml")

    with pytest.raises(ValueError, match="路径不一致"):
        G.GutenbergCatalog(fetcher).detail(selected())
    assert len(calls) == 1


@pytest.mark.parametrize("stop", ["cancel", "deadline"])
def test_cancel_or_deadline_during_json_parse_is_not_cached_or_reported_success(monkeypatch, stop):
    clock, cancelled = [0], [False]
    original = G._json
    monkeypatch.setattr(G.time, "monotonic", lambda: clock[0])

    def parsing(body):
        value = original(body)
        cancelled[0], clock[0] = stop == "cancel", 2
        return value

    monkeypatch.setattr(G, "_json", parsing)
    provider = G.GutenbergCatalog(Fetch(page(book())))
    error = MediaCancelled if stop == "cancel" else MediaTransportError
    with pytest.raises(error):
        provider.search("Selected", timeout=1, cancel=lambda: cancelled[0])
    assert not provider._cache


def test_index_cache_is_bounded_and_explicit_requests_only():
    fetcher = Fetch(page(book()))
    provider = G.GutenbergCatalog(fetcher)
    for query in ("a", "b", "c", "d", "e"):
        provider.search(query)
    assert len(provider._cache) == 4 and len(fetcher.calls) == 5
    first_key = next(iter(provider._cache))
    cached = provider._cache[first_key]
    provider._cache[first_key] = (time.monotonic() - G.CACHE_TTL - 1, *cached[1:])
    provider.search("b")
    assert len(fetcher.calls) == 6


@pytest.mark.parametrize("body", [b"<html>login</html>", b"{bad", b" " * (4194304 + 1),
                                   json.dumps({"results": [book()] * 101}).encode()])
def test_malformed_and_huge_metadata_are_not_cached(body):
    provider = G.GutenbergCatalog(Fetch(body))
    with pytest.raises(ValueError):
        provider.search("Selected")
    assert not provider._cache


def test_unicode_fields_byte_bounded_and_duplicate_ids_not_duplicate_books():
    first = book(title="論語" * 700)
    first["authors"] = [{"name": "作者" * 300}]
    first["languages"] = ["zh"]
    rows = G.GutenbergCatalog(Fetch(page(first, first))).search("論語").items
    assert len(rows) == 1 and len(rows[0].title.encode()) <= 1024
    assert len(rows[0].creators[0].encode()) <= 512 and rows[0].language == "zh"


def test_cancel_and_global_deadline_before_metadata_do_no_work():
    fetcher = Fetch(page(book()))
    with pytest.raises(MediaCancelled):
        G.GutenbergCatalog(fetcher).search("Selected", cancel=lambda: True)
    with pytest.raises(MediaTransportError):
        G._check(None, time.monotonic() - 1)
    assert not fetcher.calls


def test_real_directory_links_and_rdf_binding_not_guessed_aliases():
    directory = (b'<a href="../">parent</a><a href="pg42-images-3.epub">images</a> 15-Nov-2026 00:00 200\n'
                 b'<a href="pg42.epub">plain</a> 15-Nov-2026 00:00 100\n'
                 b'<a href="pg420.epub">wrong work</a><a href="pg42%2fescape.epub">bad</a>'
                 b'<a href="https://evil.example/pg42.epub">other host</a>')
    fetcher = Fetch(rdf(), directory)
    result = G.GutenbergCatalog(fetcher).detail(selected())
    assert len(result) == 2 and result[0].title == "pg42.epub" and result[0].size_bytes == 100
    assert all(option.downloadable and option.item_id == "42" for option in result)
    assert result[0].url == G.MIRROR + "/cache/epub/42/pg42.epub"
    assert [url for url, _ in fetcher.calls] == [G.MIRROR + "/cache/epub/42/pg42.rdf", G.MIRROR + "/cache/epub/42/"]


@pytest.mark.parametrize("body", [rdf("99"), rdf(base="https://evil.example/"),
                                  b'<!DOCTYPE x [<!ENTITY bad SYSTEM "file:///secret">]><x/>'])
def test_wrong_rdf_work_base_and_entities_never_reach_directory(body):
    fetcher = Fetch(body)
    with pytest.raises(ValueError):
        G.GutenbergCatalog(fetcher).detail(selected())
    assert len(fetcher.calls) == 1


def test_unknown_formats_do_not_invent_epub_from_rdf_alias():
    result = G.GutenbergCatalog(Fetch(rdf(), b'<a href="pg42.txt">text only</a>')).detail(selected())
    assert len(result) == 1 and not result[0].downloadable and not result[0].url


def test_wrong_item_source_identity_is_refused_before_metadata():
    fetcher = Fetch(rdf())
    with pytest.raises(ValueError):
        G.GutenbergCatalog(fetcher).detail(replace(selected(), source_url="https://other.example/42"))
    assert not fetcher.calls
