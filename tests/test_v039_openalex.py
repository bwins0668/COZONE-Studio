"""OpenAlex 图书源：只暴露经过真实 PDF 前导探测的开放条目。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from cozone.core.aggregation_models import CatalogItem
from cozone.core.openalex_provider import OpenAlexBooksProvider
from cozone.core.aggregation_sources import builtin_sources


def _response(body, url="https://api.openalex.org/works?page=1"):
    return SimpleNamespace(url=url, body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                           content_type="application/json; charset=utf-8", body_truncated=False)


def _work(identifier, title, pdf_url, *, year=2020, license_value="CC BY 4.0"):
    return {
        "id": f"https://openalex.org/{identifier}", "display_name": title,
        "publication_year": year, "language": "en", "doi": f"https://doi.org/10.1/{identifier}",
        "authorships": [{"author": {"display_name": "Ada Lovelace"}},
                        {"author": {"display_name": "Alan Turing"}}],
        "best_oa_location": {"pdf_url": pdf_url, "license": license_value},
        "locations": [{"pdf_url": pdf_url, "license": license_value}],
    }


def _probe(url, **kwargs):
    if url == "https://books.example.org/good.pdf":
        return 65536
    raise OSError("no file")


def test_search_lists_only_verified_pdf_and_detail_uses_same_instance():
    payload = {"meta": {"count": 4}, "results": [
        _work("W1", "A Real Open Book", "https://books.example.org/good.pdf"),
        _work("W2", "Missing File", "https://books.example.org/missing.pdf"),
        _work("W3", "Mobile package.apk", "https://books.example.org/good.pdf"),
    ]}
    provider = OpenAlexBooksProvider(fetch=lambda url, **kwargs: _response(payload), probe=_probe,
                            verify=lambda item, option: True)
    page = provider.search("open book", limit=3, timeout=10)
    assert [item.title for item in page.items] == ["A Real Open Book"]
    assert page.items[0].provider_id == "openalex_books"
    assert page.items[0].creators == ("Ada Lovelace", "Alan Turing")
    assert page.next_cursor == "2"
    options = provider.detail(page.items[0])
    assert len(options) == 1 and options[0].availability == "public"
    assert options[0].format == "pdf" and options[0].mime == "application/pdf"
    assert options[0].size_bytes == 65536
    assert options[0].url.endswith("/good.pdf")


def test_no_verified_pdf_is_not_advertised_as_downloadable():
    payload = {"meta": {"count": 1}, "results": [
        _work("W4", "HTML only", "https://books.example.org/landing"),
    ]}
    provider = OpenAlexBooksProvider(fetch=lambda url, **kwargs: _response(payload), probe=_probe,
                            verify=lambda item, option: True)
    page = provider.search("html", timeout=10)
    assert page.items == ()
    assert "没有可确认的完整 PDF" in page.warnings[-1]


def test_detail_for_unknown_item_is_refused():
    provider = OpenAlexBooksProvider(fetch=lambda url, **kwargs: _response({}), probe=_probe,
                                 verify=lambda item, option: True)
    with pytest.raises(ValueError):
        provider.detail(CatalogItem("other", "W1", "ebooks", "Wrong source"))


def test_openalex_is_a_ready_builtin_ebook_source():
    rows = {row["id"]: row for row in builtin_sources("ebooks")}
    assert rows["openalex_books"]["provider"] == "openalex_books"
    assert rows["openalex_books"]["enabled"] is True
    assert rows["openalex_books"]["status"] == "ready"
