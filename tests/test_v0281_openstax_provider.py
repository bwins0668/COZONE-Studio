from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from cozone.core.aggregation_models import CatalogItem
from cozone.core.media_transport import MediaCancelled
from cozone.core.openstax_provider import CATALOG_URL, MAX_BODY, OpenStaxBooksProvider


def book(number=382, title="College Success", **extra):
    return dict(id=number, title=title, slug="books/college-success", book_state="live",
                subjects=["College Success"], subject_categories=["Transition"],
                pdf_url="https://assets.openstax.org/books/college.pdf", **extra)


def catalog(*rows):
    return dict(id=30, meta=dict(type="books.BookIndex"), books=list(rows))


def detail(**changes):
    value = dict(id=382, meta=dict(type="books.Book", html_url="https://openstax.org/details/books/college-success"),
                 title="College Success", book_state="live", pdf_url="https://assets.openstax.org/books/college.pdf",
                 high_resolution_pdf_url="https://assets.openstax.org/books/college.pdf",
                 authors=[dict(value=dict(name="Public Author"))], digital_isbn_13="9780000000001",
                 license_name="Creative Commons Attribution", license_url="https://creativecommons.org/licenses/by/4.0/",
                 require_login_message_text=None)
    value.update(changes)
    return value


class Fetch:
    def __init__(self, index=None, item=None, *, after=None, final=None, mime="application/json"):
        self.index = index if index is not None else catalog(book())
        self.item = item if item is not None else detail()
        self.calls = []
        self.after, self.final, self.mime = after, final, mime

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.after:
            self.after()
        body = self.index if url == CATALOG_URL else self.item
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        return SimpleNamespace(url=self.final or url, body=body, content_type=self.mime, body_truncated=False)


def selected(provider="openstax_books", identifier="382"):
    return CatalogItem(provider, identifier, "ebooks", "College Success", source_url="https://openstax.org/details/books/college-success")


def test_inert_default_and_complete_publisher_search_then_public_pdf():
    fetch = Fetch()
    provider = OpenStaxBooksProvider(fetch)
    assert fetch.calls == [] and provider.info.enabled
    page = provider.search("College Success")
    assert [row.item_id for row in page.items] == ["382"]
    assert page.items[0].source_url == "https://openstax.org/details/books/college-success"
    options = provider.detail(page.items[0])
    assert len(options) == 1 and options[0].downloadable
    assert options[0].format == "pdf" and options[0].mime == "application/pdf"
    assert options[0].url == "https://assets.openstax.org/books/college.pdf"
    assert "Creative Commons" in options[0].license and "Public Author" in options[0].note
    assert fetch.calls[1][0] == "https://openstax.org/apps/cms/api/v2/pages/382/"
    assert all(call[1]["max_bytes"] == MAX_BODY and call[1]["proxy"] is None for call in fetch.calls)


def test_publisher_local_search_cache_and_query_bound_real_pagination():
    physics = book(384, "Physics")
    physics.update(subjects=["Science"], subject_categories=["Physics"])
    fetch = Fetch(catalog(book(382, "College Success"), book(383, "College Success Concise"), physics))
    provider = OpenStaxBooksProvider(fetch)
    first = provider.search("college", limit=1)
    second = provider.search("college", cursor=first.next_cursor, limit=1)
    assert [row.item_id for row in first.items] == ["382"]
    assert [row.item_id for row in second.items] == ["383"] and not second.next_cursor
    assert len(fetch.calls) == 1
    with pytest.raises(ValueError):
        provider.search("Physics", cursor=first.next_cursor, limit=1)
    with pytest.raises(ValueError):
        provider.search("college", cursor=first.next_cursor, limit=2)


def test_subject_match_zero_results_and_retired_entries_not_presented_as_live():
    retired = book(400, "Retired")
    retired["book_state"] = "retired"
    fetch = Fetch(catalog(book(), retired))
    provider = OpenStaxBooksProvider(fetch)
    assert [row.item_id for row in provider.search("Transition").items] == ["382"]
    assert provider.search("Retired").items == ()
    assert provider.search("NoSuchBook").items == ()


@pytest.mark.parametrize("change,availability", [
    ({"require_login_message_text": "<p>Sign in to access this book.</p>"}, "needs_auth"),
    ({"requires_login": True}, "needs_auth"),
    ({"book_state": "retired"}, "unavailable"),
    ({"book_state": "coming_soon"}, "unavailable"),
])
def test_access_facts_override_an_advertised_pdf(change, availability):
    provider = OpenStaxBooksProvider(Fetch(item=detail(**change)))
    option, = provider.detail(selected())
    assert option.availability == availability and not option.url and not option.downloadable
    assert option.source_url.startswith("https://openstax.org/details/")


@pytest.mark.parametrize("url", ["http://assets.openstax.org/x.pdf", "https://evil.invalid/a.pdf", "https://127.0.0.1/a.pdf", "https://u:p@assets.openstax.org/a.pdf", "https://assets.openstax.org/a.pdf#fragment"])
def test_download_host_and_https_policy_does_not_guess_or_admit_foreign_files(url):
    provider = OpenStaxBooksProvider(Fetch(item=detail(pdf_url=url, high_resolution_pdf_url="")))
    option, = provider.detail(selected())
    assert option.availability == "unavailable" and not option.downloadable


def test_distinct_standard_and_high_resolution_files_keep_stable_option_identity():
    provider = OpenStaxBooksProvider(Fetch(item=detail(high_resolution_pdf_url="https://assets.openstax.org/books/college-print.pdf")))
    options = provider.detail(selected())
    assert [row.option_id for row in options] == ["pdf_url", "high_resolution_pdf_url"]
    assert all(row.downloadable for row in options)


@pytest.mark.parametrize("item", [selected("foreign"), selected(identifier="../382"), replace(selected(), kind="music"), replace(selected(), redacted=True)])
def test_foreign_or_redacted_item_fails_before_any_network(item):
    fetch = Fetch()
    provider = OpenStaxBooksProvider(fetch)
    with pytest.raises(ValueError):
        provider.detail(item)
    assert fetch.calls == []


@pytest.mark.parametrize("change", [{"id": 383}, {"meta": {"type": "misc.Page", "html_url": "https://openstax.org/"}}, {"meta": {"type": "books.Book", "html_url": "https://evil.invalid/login"}}])
def test_detail_identity_and_fresh_official_source_page_are_required(change):
    provider = OpenStaxBooksProvider(Fetch(item=detail(**change)))
    with pytest.raises(ValueError):
        provider.detail(selected())


def test_fetch_html_redirect_and_truncated_or_invalid_metadata_not_used_as_catalog():
    for fetch in (Fetch(mime="text/html"), Fetch(final="https://evil.invalid/login"), Fetch(index=b"bad-json"), Fetch(index={"books": []}), Fetch(index=b"x" * (MAX_BODY + 1))):
        with pytest.raises(ValueError):
            OpenStaxBooksProvider(fetch).search("College")


def test_cancel_after_fetch_never_publishes_cache_and_next_request_can_retry():
    state = {"stop": False}
    fetch = Fetch(after=lambda: state.update(stop=True))
    provider = OpenStaxBooksProvider(fetch)
    with pytest.raises(MediaCancelled):
        provider.search("College", cancel=lambda: state["stop"])
    fetch.after = None
    state["stop"] = False
    assert len(provider.search("College").items) == 1
    assert len(fetch.calls) == 2


@pytest.mark.parametrize("kwargs", [{"query": "x\n"}, {"query": True}, {"query": "x", "limit": True}, {"query": "x", "limit": 51}, {"query": "x", "timeout": True}, {"query": "x", "timeout": float("inf")}, {"query": "x", "cursor": "garbage"}])
def test_invalid_query_and_bounds_before_network(kwargs):
    fetch = Fetch()
    with pytest.raises(ValueError):
        OpenStaxBooksProvider(fetch).search(**kwargs)
    assert fetch.calls == []
