"""Provider metadata behavior, using synthetic feeds and never book payloads."""
from dataclasses import replace
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone import __version__
from cozone.core.aggregation_models import CatalogItem
from cozone.core.book_providers import (ArchiveBooksProvider, GutenbergProvider, MAX_BODY, StandardEbooksProvider,
                                        validate_gutenberg_source_config)
from cozone.core.media_transport import MediaCancelled

CONTACT = "https://reader-library.org/contact"
ATOM = "http://www.w3.org/2005/Atom"
ACQUIRE = "http://opds-spec.org/acquisition"


def entry(number="42", *, origin="https://www.gutenberg.org", links="", title="Public Fixture",
          creator="Fixture Writer"):
    return (f'<entry xmlns="{ATOM}"><id>{origin}/ebooks/{number}</id><title>{title}</title>'
            f'<author><name>{creator}</name></author><link rel="alternate" type="text/html" '
            f'href="{origin}/ebooks/{number}"/>{links}</entry>')


def feed(*entries, extra=""):
    return (f'<feed xmlns="{ATOM}"><id>fixture-feed</id><title>Fixture Feed</title>'
            f'{extra}{"".join(entries)}</feed>').encode()


class Fetch:
    def __init__(self, body, *, mime="application/json", response_url=None, after=None):
        self.body, self.mime, self.response_url, self.after = body, mime, response_url, after
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.after:
            self.after()
        body = self.body(url) if callable(self.body) else self.body
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        return SimpleNamespace(body=body, url=self.response_url or url, content_type=self.mime)


def ia_item(identifier="fixture-book"):
    return CatalogItem("archive_books", identifier, "ebooks", "Fixture Book",
                       source_url="https://archive.org/details/" + identifier)


def ia_detail(*files, metadata=None, **extra):
    return dict(metadata=metadata or {}, files=list(files), **extra)


def file(name="fixture.epub", **extra):
    return dict(name=name, source="original", size="123", **extra)


def test_inert_construction_and_gutenberg_invalid_contact_does_not_trigger_fallback_network():
    fetcher = Fetch(b"never")
    pg, se, ia = GutenbergProvider(fetcher), StandardEbooksProvider(fetcher), ArchiveBooksProvider(fetcher)
    assert fetcher.calls == []
    assert pg.info.enabled and se.info.enabled and ia.info.enabled
    pg = GutenbergProvider(fetcher, contact="not-a-contact")
    assert pg.search("fixture").items == ()
    assert "联系" in pg.search("fixture").warnings[0]
    selected = CatalogItem("gutenberg", "42", "ebooks", "Fixture", source_url="https://www.gutenberg.org/ebooks/42")
    result = pg.detail(selected)
    assert not result[0].downloadable and "联系" in result[0].note
    assert fetcher.calls == []


@pytest.mark.parametrize("contact", [None, True, "not-a-contact", "https://example.org/", "fake@example.com",
                                     "fake@site.invalid", "https://127.0.0.1/", "https://user:pass@site.org/",
                                     "https://site.local/", "https://site.org/?token=private",
                                     "https://site.org/\r\nCookie: injected"])
def test_invalid_or_placeholder_contact_does_not_identify_an_app_to_pg(contact):
    fetcher = Fetch(b"never")
    pg = GutenbergProvider(fetcher, contact=contact)
    assert not pg.info.enabled
    pg.search("fixture")
    assert not fetcher.calls


def test_gutenberg_machine_search_single_explicit_page_and_real_contact_ua():
    next_url = "https://www.gutenberg.org/ebooks/search.opds/?start_index=26"
    fetcher = Fetch(feed(entry(), extra=f'<link rel="next" href="{next_url}"/>'), mime="application/atom+xml")
    pg = GutenbergProvider(fetcher, contact=CONTACT)
    page = pg.search('author:fixture "quoted" & EPUB', limit=1, proxy="http://127.0.0.1:7890", timeout=9)
    assert len(page.items) == 1 and page.next_cursor == next_url and len(fetcher.calls) == 1
    requested, kwargs = fetcher.calls[0]
    assert urlsplit(requested).path == "/ebooks/search.opds/"
    assert parse_qs(urlsplit(requested).query)["query"] == ['author:fixture "quoted" & EPUB']
    assert kwargs["user_agent"].startswith(f"COZONE/{__version__} (") and CONTACT in kwargs["user_agent"]
    assert kwargs["proxy"] == "http://127.0.0.1:7890" and kwargs["timeout"] == 9
    assert kwargs["max_bytes"] == MAX_BODY
    pg.search("fixture", cursor=page.next_cursor)
    assert len(fetcher.calls) == 2 and fetcher.calls[-1][0] == next_url


@pytest.mark.parametrize("value", [{}, {"contact": ""}, {"contact": "  "}])
def test_public_contact_config_validator_preserves_default_anonymous_index(value):
    validated = validate_gutenberg_source_config(value)
    assert validated == {"contact": ""} and GutenbergProvider(**validated).info.enabled


def test_public_contact_config_validator_and_provider_share_real_contact_normalization():
    validated = validate_gutenberg_source_config({"contact": "  " + CONTACT + "  "})
    provider = GutenbergProvider(**validated)
    assert validated == {"contact": CONTACT} and provider.contact == CONTACT and provider.info.enabled


@pytest.mark.parametrize("contact", [None, True, "reader@example.test", "读者@reader-library.org",
                                     "https://127.0.0.1/contact", "https://reader-library.org/" + "a" * 512,
                                     "https://reader-library.org/contact\n", "\n", " " * 513])
def test_public_contact_config_validator_rejects_what_constructor_disables(contact):
    with pytest.raises(ValueError):
        validate_gutenberg_source_config({"contact": contact})
    assert not GutenbergProvider(contact=contact).info.enabled


@pytest.mark.parametrize("value", [None, [], {"contact": "", "unknown": True}])
def test_public_contact_config_validator_rejects_wrong_container_and_foreign_keys(value):
    with pytest.raises(ValueError):
        validate_gutenberg_source_config(value)


@pytest.mark.parametrize("cursor", ["http://www.gutenberg.org/ebooks/search.opds/?start_index=26",
                                    "https://evil.example/ebooks/search.opds/", "https://www.gutenberg.org/ebooks/42",
                                    "https://user:pass@www.gutenberg.org/ebooks/search.opds/"])
def test_pg_never_follows_untrusted_cursor(cursor):
    fetcher = Fetch(b"never")
    with pytest.raises(ValueError):
        GutenbergProvider(fetcher, contact=CONTACT).search("fixture", cursor=cursor)
    assert not fetcher.calls


def test_pg_detail_uses_observed_public_mirror_files_and_never_forwards_opds_contact():
    source = "https://www.gutenberg.org/ebooks/42"
    item = CatalogItem("gutenberg", source, "ebooks", "Selected", source_url=source)
    from tests.test_v028_gutenberg_catalog import rdf
    directory = b'<a href="pg42.epub">epub</a><a href="pg420.epub">wrong book</a>'
    fetcher = Fetch(lambda url: rdf() if url.endswith(".rdf") else directory, mime="application/octet-stream")
    result = GutenbergProvider(fetcher, contact=CONTACT).detail(item)
    assert fetcher.calls[0][0] == "https://gutenberg.pglaf.org/cache/epub/42/pg42.rdf"
    epub = [option for option in result if option.format == "epub"]
    assert len(epub) == 1 and epub[0].url == "https://gutenberg.pglaf.org/cache/epub/42/pg42.epub"
    assert epub[0].downloadable and "user_agent" not in fetcher.calls[0][1]
    assert all(option.item_id == item.item_id and option.provider_id == "gutenberg" for option in result)
    assert len(result) == 1


def test_pg_detail_does_not_bind_other_work_or_change_selected_id():
    item = CatalogItem("gutenberg", "42", "ebooks", "Selected", source_url="https://www.gutenberg.org/ebooks/42")
    from tests.test_v028_gutenberg_catalog import rdf
    fetcher = Fetch(rdf("99"), mime="application/octet-stream")
    with pytest.raises(ValueError, match="不一致"):
        GutenbergProvider(fetcher, contact=CONTACT).detail(item)
    assert len(fetcher.calls) == 1


def test_pg_item_identity_and_source_must_agree_before_network():
    fetcher = Fetch(b"never")
    item = CatalogItem("gutenberg", "42", "ebooks", "Selected 42",
                       source_url="https://www.gutenberg.org/ebooks/99")
    with pytest.raises(ValueError, match="不一致"):
        GutenbergProvider(fetcher, contact=CONTACT).detail(item)
    assert not fetcher.calls


def test_standard_ebooks_public_catalogue_search_then_selected_metadata_not_latest_feed():
    source = "https://standardebooks.org/ebooks/fixture-writer/public-fixture"
    listing = (f'<main><form rel="search" method="GET" action="/ebooks">'
               f'<input name="query" value="Fixture Writer"></form><ol class="ebooks-list">'
               f'<li typeof="schema:Book" about="{source}"><p><a property="schema:url" '
               f'href="{source}">Public Fixture</a></p><p property="schema:author">Fixture Writer</p>'
               f'</li></ol></main>').encode()
    detail = (f'<article typeof="schema:Book" about="{source}"><section id="read-free">'
              f'<meta property="schema:category" content="nologinrequired">'
              f'<meta property="schema:license" content="https://creativecommons.org/publicdomain/zero/1.0/">'
              f'<section id="download"><ul><li property="schema:encoding" typeof="schema:MediaObject">'
              f'<meta property="schema:encodingFormat" content="application/epub+zip">'
              f'<a property="schema:contentUrl" href="{source}/downloads/fixture.epub">EPUB</a>'
              f'</li></ul></section></section></article>').encode()
    fetcher = Fetch(lambda url: listing if urlsplit(url).path == "/ebooks" else detail, mime="text/html")
    provider = StandardEbooksProvider(fetcher)
    page = provider.search("Fixture Writer", limit=2, timeout=9, proxy="http://127.0.0.1:7890")
    assert len(page.items) == 1 and page.items[0].title == "Public Fixture"
    assert fetcher.calls[0][0] == "https://standardebooks.org/ebooks?query=Fixture+Writer"
    assert 0 < fetcher.calls[0][1]["timeout"] <= 9
    assert fetcher.calls[0][1]["proxy"] == "http://127.0.0.1:7890"
    options = provider.detail(page.items[0])
    assert len(options) == 1 and options[0].downloadable and options[0].format == "epub"
    assert options[0].item_id == source and options[0].url == source + "/downloads/fixture.epub?source=download"
    assert [url for url, _ in fetcher.calls] == ["https://standardebooks.org/ebooks?query=Fixture+Writer", source]
    assert all("/feeds/" not in url for url, _ in fetcher.calls)


def test_standard_ebooks_rejects_forged_cursor_and_selected_identity_before_network():
    fetcher = Fetch(b"never")
    provider = StandardEbooksProvider(fetcher)
    with pytest.raises(ValueError):
        provider.search("fixture", cursor="https://standardebooks.org/feeds/opds")
    item = CatalogItem("standard_ebooks", "old-work", "ebooks", "Gone",
                       source_url="https://standardebooks.org/ebooks/fixture-writer/old-work")
    with pytest.raises(ValueError):
        provider.detail(item)
    assert not fetcher.calls


def test_archive_search_literal_query_stable_ids_real_pagination_and_metadata():
    payload = {"response": {"numFound": 10, "docs": [
        {"identifier": "fixture-1", "title": "One", "creator": ["Writer A", "Writer B"], "date": "1920",
         "licenseurl": "https://license.example.org/cc0", "rights": "Source jurisdiction statement"},
        {"identifier": "fixture-1", "title": "Duplicate"},
        {"identifier": " ../../other ", "title": "Invalid"}]}}
    fetcher = Fetch(payload)
    page = ArchiveBooksProvider(fetcher).search('"x" OR mediatype:audio', limit=3)
    assert [row.item_id for row in page.items] == ["fixture-1"] and page.next_cursor == "2"
    assert page.items[0].creators == ("Writer A", "Writer B")
    assert "Source jurisdiction statement" in page.items[0].description
    assert page.items[0].license == "https://license.example.org/cc0"
    params = parse_qs(urlsplit(fetcher.calls[0][0]).query)
    expected = '\\"x\\" OR mediatype:audio'
    assert params["q"][0].startswith('mediatype:texts AND NOT access-restricted-item:true')
    assert all(f'{field}:("{expected}")' in params["q"][0] for field in ("title", "creator", "identifier", "isbn"))
    assert params["rows"] == ["3"] and params["page"] == ["1"] and len(params["fl[]"]) == 8


def test_archive_actual_file_formats_original_and_derivative_and_literal_filename_url():
    strange = "folder/书 ?#%25.epub"
    payload = ia_detail(file(strange), {"name": "fixture.azw3", "source": "derivative", "size": "456"},
                        {"name": "metadata.pdf", "source": "metadata"}, file("fixture.torrent"),
                        metadata={"licenseurl": "https://creativecommons.org/publicdomain/zero/1.0/",
                                  "rights": "Public domain in the USA."})
    fetcher = Fetch(payload)
    options = ArchiveBooksProvider(fetcher).detail(ia_item())
    assert len(options) == 2 and {row.format for row in options} == {"epub", "azw3"}
    assert options[0].url.endswith("folder/%E4%B9%A6%20%3F%23%2525.epub")
    assert "?" not in options[0].url and "#" not in options[0].url
    assert options[0].is_original and not options[1].is_original
    assert all(row.downloadable and "USA" in row.note for row in options)
    assert [url for url, _ in fetcher.calls] == ["https://archive.org/metadata/fixture-book"]


@pytest.mark.parametrize("key", ["is_dark", "is_collection", "nodownload"])
@pytest.mark.parametrize("value", [True, "true", "unknown", None])
def test_archive_unavailable_or_unknown_top_level_flags_never_publish(key, value):
    result = ArchiveBooksProvider(Fetch(ia_detail(file(), **{key: value}))).detail(ia_item())
    assert len(result) == 1 and not result[0].downloadable and not result[0].url


@pytest.mark.parametrize("metadata,extra,expected", [
    ({"access-restricted-item": "true"}, {}, "needs_auth"),
    ({"access-restricted-item": "unrecognized"}, {}, "unavailable"),
    ({}, {"private": True}, "needs_auth"),
    ({}, {"private": None}, "unavailable"),
    ({}, {"preview": True}, "preview"),
    ({}, {"preview": "unknown"}, "unavailable"),
    ({}, {"format": "Encrypted PDF"}, "protected"),
])
def test_archive_file_access_facts_are_distinct_from_public_metadata(metadata, extra, expected):
    option = ArchiveBooksProvider(Fetch(ia_detail(file(**extra), metadata=metadata))).detail(ia_item())[0]
    assert option.availability == expected and not option.downloadable
    assert option.drm is (expected == "protected")


def test_archive_empty_license_is_not_claimed_as_public_domain_and_missing_source_is_not_original():
    payload = ia_detail({"name": "fixture.pdf", "size": "N/A"})
    option = ArchiveBooksProvider(Fetch(payload)).detail(ia_item())[0]
    assert option.downloadable and not option.license and not option.is_original and option.size_bytes is None
    assert "空许可字段不代表公版" in option.note


def test_archive_collection_membership_alone_is_not_login_proof():
    payload = ia_detail(file(private=False), metadata={"collection": ["internetarchivebooks", "inlibrary"],
                                                      "access-restricted-item": False})
    option = ArchiveBooksProvider(Fetch(payload)).detail(ia_item())[0]
    assert option.downloadable and option.availability == "public"
    assert "组属" in option.note


@pytest.mark.parametrize("source_format", ["JPEG", "PNG", "Metadata", "MP3", "MPEG4", "EPUB"])
def test_archive_explicit_filename_and_format_conflicts_are_not_public_books(source_format):
    payload = ia_detail(file("fixture.pdf", format=source_format))
    option = ArchiveBooksProvider(Fetch(payload)).detail(ia_item())[0]
    assert option.availability == "unavailable" and not option.downloadable and "格式" in option.note


@pytest.mark.parametrize("where", ["metadata", "root"])
def test_archive_returned_identifier_must_match_selected_work(where):
    payload = ia_detail(file(), metadata={"identifier": "other-work"})
    if where == "root":
        payload = ia_detail(file(), identifier="other-work")
    with pytest.raises(ValueError, match="不一致"):
        ArchiveBooksProvider(Fetch(payload)).detail(ia_item())


@pytest.mark.parametrize("filename", ["/absolute.pdf", "../escape.epub", "a/../escape.pdf", "a//book.pdf",
                                      "a\\book.epub", "a/./book.pdf", "bad\x00.pdf", "bad\x7f.pdf"])
def test_archive_invalid_filename_never_becomes_an_acquisition(filename):
    option = ArchiveBooksProvider(Fetch(ia_detail(file(filename)))).detail(ia_item())[0]
    assert not option.downloadable and not option.url


@pytest.mark.parametrize("name", ["rights.acsm", "rights.lcpl", "book.lcpdf"])
def test_archive_drm_license_files_are_explicitly_protected(name):
    option = ArchiveBooksProvider(Fetch(ia_detail(file(name)))).detail(ia_item())[0]
    assert option.availability == "protected" and option.drm and not option.downloadable


@pytest.mark.parametrize("payload", [[], {"error": "not found"}, {"metadata": {}, "files": "bad"},
                                     {"metadata": {}, "files": [file()] * 1025}])
def test_archive_malformed_or_oversize_metadata_is_not_silent_success(payload):
    body = json.dumps(payload).encode()
    with pytest.raises(ValueError):
        ArchiveBooksProvider(Fetch(body)).detail(ia_item())


@pytest.mark.parametrize("body,mime", [(b"<html>login</html>", "text/html"), (b"{bad", "application/json"),
                                      (b" " * (MAX_BODY + 1), "application/json")])
def test_html_invalid_json_and_large_bodies_do_not_become_books(body, mime):
    with pytest.raises(ValueError):
        ArchiveBooksProvider(Fetch(body, mime=mime)).search("fixture")


@pytest.mark.parametrize("url", ["http://archive.org/advancedsearch.php", "https://other.example/response",
                                 "https://user:pass@archive.org/response"])
def test_provider_refuses_downgrade_or_wrong_origin_response(url):
    fetcher = Fetch({"response": {"docs": [], "numFound": 0}}, response_url=url)
    with pytest.raises(ValueError):
        ArchiveBooksProvider(fetcher).search("fixture")
    assert len(fetcher.calls) == 1


def test_cancel_before_and_after_metadata_and_network_errors_propagate():
    fetcher = Fetch({"response": {"docs": [], "numFound": 0}})
    with pytest.raises(MediaCancelled):
        ArchiveBooksProvider(fetcher).search("fixture", cancel=lambda: True)
    assert not fetcher.calls
    stopped = [False]
    fetcher.after = lambda: stopped.__setitem__(0, True)
    with pytest.raises(MediaCancelled):
        ArchiveBooksProvider(fetcher).search("fixture", cancel=lambda: stopped[0])
    assert len(fetcher.calls) == 1

    def broken(*_, **__):
        raise RuntimeError("TLS verification failed")
    with pytest.raises(RuntimeError, match="TLS verification failed"):
        ArchiveBooksProvider(broken).search("fixture")


@pytest.mark.parametrize("cursor", ["0", "-1", "1 OR 1", "https://archive.org/private", "10000", True])
def test_archive_cursor_rejects_urls_and_unbounded_pages(cursor):
    fetcher = Fetch(b"never")
    with pytest.raises(ValueError):
        ArchiveBooksProvider(fetcher).search("fixture", cursor=cursor)
    assert not fetcher.calls


def test_detail_rejects_other_provider_and_forged_archive_identifier_before_fetch():
    fetcher = Fetch(b"never")
    provider = ArchiveBooksProvider(fetcher)
    with pytest.raises(ValueError):
        provider.detail(replace(ia_item(), provider_id="other"))
    with pytest.raises(ValueError):
        provider.detail(replace(ia_item(), item_id="../../private"))
    assert not fetcher.calls
