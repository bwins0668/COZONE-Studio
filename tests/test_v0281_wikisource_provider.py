from dataclasses import replace
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone.core.aggregation_models import CatalogItem
from cozone.core.media_transport import MediaCancelled, MetadataResponse
from cozone.core.wikisource_provider import WikisourceProvider, validate_wikisource_config


def page(pageid=221, title="靜夜思", **extra):
    row = dict(pageid=pageid, ns=0, title=title, contentmodel="wikitext", index=1, pageprops={})
    row.update(extra)
    return row


class Fetch:
    def __init__(self, *values):
        self.values = list(values)
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        value = self.values.pop(0)
        if isinstance(value, MetadataResponse):
            return value
        return MetadataResponse(url, json.dumps(value, ensure_ascii=False).encode(), "application/json")


def data(*pages, **extra):
    return dict(query=dict(pages=list(pages)), **extra)


def item(provider):
    return CatalogItem(provider.info.id, "221", "ebooks", "Old name")


def test_constructor_is_inert_and_default_chinese():
    fetch = Fetch()
    provider = WikisourceProvider(fetch)
    assert provider.language == "zh" and provider.info.kind == "ebooks"
    assert provider.info.homepage == "https://zh.wikisource.org" and not fetch.calls


def test_search_chinese_pages_are_ordered_and_only_actual_mainspace_works():
    rows = [page(2, "第二", index=2), page(221), page(4, ns=102), page(5, missing=True),
            page(6, pageprops={"disambiguation": ""}), page(7, contentmodel="css")]
    fetch = Fetch(data(*rows))
    provider = WikisourceProvider(fetch)
    result = provider.search("靜夜思", limit=10)
    assert [row.item_id for row in result.items] == ["221", "2"]
    assert result.items[0].title == "靜夜思" and result.items[0].formats == ("EPUB",)
    assert result.items[0].language == "zh" and "原著" in result.items[0].license
    params = parse_qs(urlsplit(fetch.calls[0][0]).query)
    assert params["gsrnamespace"] == ["0"] and params["gsrsearch"] == ["靜夜思"]
    assert fetch.calls[0][1]["proxy"] is None


def test_advertised_pagination_is_bound_to_query_and_limit():
    fetch = Fetch(data(page(), **{"continue": {"gsroffset": 10}}), data(page(2)))
    provider = WikisourceProvider(fetch)
    first = provider.search("唐詩", limit=10)
    assert first.next_cursor.startswith("10:")
    second = provider.search("唐詩", cursor=first.next_cursor, limit=10)
    assert len(second.items) == 1
    assert parse_qs(urlsplit(fetch.calls[1][0]).query)["gsroffset"] == ["10"]
    with pytest.raises(ValueError):
        provider.search("宋詞", cursor=first.next_cursor, limit=10)
    with pytest.raises(ValueError):
        provider.search("唐詩", cursor=first.next_cursor, limit=25)
    with pytest.raises(ValueError):
        WikisourceProvider(fetch, language="en").search("唐詩", cursor=first.next_cursor, limit=10)
    with pytest.raises(ValueError):
        WikisourceProvider(fetch, provider_id="another").search("唐詩", cursor=first.next_cursor, limit=10)
    assert len(fetch.calls) == 2


def test_detail_refreshes_pageid_and_title_and_uses_official_export_contract():
    fetch = Fetch(data(page(title="靜夜思/新版本")))
    provider = WikisourceProvider(fetch)
    option, = provider.detail(item(provider))
    params = parse_qs(urlsplit(option.url).query)
    assert urlsplit(option.url).netloc == "ws-export.wmcloud.org"
    assert params == {"format": ["epub-3"], "lang": ["zh"], "page": ["靜夜思/新版本"]}
    assert option.downloadable and option.format == "EPUB" and option.option_id == "epub-3"
    assert option.item_id == "221" and "章节完整性" in option.note
    assert parse_qs(urlsplit(fetch.calls[0][0]).query)["pageids"] == ["221"]


@pytest.mark.parametrize("rows", [[], [page(missing=True)], [page(99)], [page(pageprops={"disambiguation": ""})]])
def test_detail_missing_or_changed_identity_cannot_download(rows):
    provider = WikisourceProvider(Fetch(data(*rows)))
    option, = provider.detail(item(provider))
    assert not option.downloadable and option.availability == "unavailable" and option.url == ""


@pytest.mark.parametrize("language", ["ZH", "../zh", "zh.wikisource.org", "www", "beta", "zh:443", "x" * 13, "zh\n"])
def test_language_does_not_escape_fixed_public_origin(language):
    with pytest.raises(ValueError):
        WikisourceProvider(Fetch(), language=language)


@pytest.mark.parametrize("value", ["-1:abc", "10001:0123456789abcdef", "https://example.org/", {}, True])
def test_bad_cursor_never_fetches(value):
    fetch = Fetch()
    with pytest.raises(ValueError):
        WikisourceProvider(fetch).search("诗", cursor=value)
    assert fetch.calls == []


@pytest.mark.parametrize("response", [
    MetadataResponse("https://evil.example/w/api.php", b"{}", "application/json"),
    MetadataResponse("http://zh.wikisource.org/w/api.php", b"{}", "application/json"),
    MetadataResponse("https://zh.wikisource.org/w/api.php", b"login", "text/html"),
    MetadataResponse("https://zh.wikisource.org/w/api.php", b"{}", "application/json", body_truncated=True),
    {"error": {"info": "maxlag"}}, {"query": {"pages": {}}}, [],
])
def test_metadata_failure_never_becomes_public_ebook(response):
    with pytest.raises(ValueError):
        WikisourceProvider(Fetch(response)).search("诗")


def test_cancel_empty_query_and_foreign_item_do_no_network():
    fetch = Fetch()
    provider = WikisourceProvider(fetch)
    assert not provider.search("  ").items
    with pytest.raises(MediaCancelled):
        provider.search("诗", cancel=lambda: True)
    with pytest.raises(ValueError):
        provider.detail(replace(item(provider), provider_id="foreign"))
    with pytest.raises(ValueError):
        provider.detail(replace(item(provider), redacted=True))
    assert not fetch.calls


@pytest.mark.parametrize("offset", [True, -1, 0, "10"])
def test_invalid_continuation_does_not_invent_next_page(offset):
    with pytest.raises(ValueError):
        WikisourceProvider(Fetch(data(page(), **{"continue": {"gsroffset": offset}}))).search("诗")


def test_source_limit_and_closed_config_are_not_silently_expanded():
    with pytest.raises(ValueError):
        WikisourceProvider(Fetch(data(page(), page(2)))).search("诗", limit=1)
    assert validate_wikisource_config({}) == {"language": "zh"}
    assert validate_wikisource_config({"language": "en"}) == {"language": "en"}
    with pytest.raises(ValueError):
        validate_wikisource_config({"endpoint": "https://evil.example/"})
