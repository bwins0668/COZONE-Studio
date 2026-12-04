"""Synthetic, offline contracts for each bundled resource rule.

These hand-shaped HTML/JSON documents exercise our rule interpreter. They are
not captures of the named sites, proof of online availability, or permission to
download anything. The cases do not fetch URLs, start processes or rely on timing.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from cozone.core.resource_parsers import parse_detail, parse_page
from cozone.core.resource_rules import build_search_url, load_legacy_builtin_catalog


_DATA = json.loads((Path(__file__).parent / "fixtures" / "v026_catalog_matrix"
                    / "synthetic-matrix.json").read_text(encoding="utf-8"))
_CASES = tuple(_DATA["cases"])
_SOURCES = {source.name: source for source in load_legacy_builtin_catalog().sources}
_PARAMS = tuple(pytest.param(case, id=case["source"]) for case in _CASES)


def test_fixture_inventory_covers_the_catalog_without_claiming_online_access():
    assert _DATA["kind"] == "synthetic-offline-rule-contracts"
    assert _DATA["online_availability_verified"] is False
    assert len(_CASES) == 28
    assert len({case["source"] for case in _CASES}) == len(_CASES)
    assert {case["source"] for case in _CASES} == set(_SOURCES)
    assert {case["format"] for case in _CASES} == {"html", "json"}


@pytest.mark.parametrize("case", _PARAMS)
def test_each_rule_builds_the_evidenced_keyword_and_page_contract(case):
    source = _SOURCES[case["source"]]
    assert build_search_url(source, _DATA["keyword"], 1) == case["search_url_page_1"]
    if case["search_url_page_2"] is None:
        # A next-page marker cannot invent a missing URL page placeholder.
        with pytest.raises(ValueError, match="does not support"):
            build_search_url(source, _DATA["keyword"], 2)
    else:
        assert build_search_url(source, _DATA["keyword"], 2) == case["search_url_page_2"]
    if source.is_api:
        assert source.api is not None
        assert source.api.page_size == 20
        assert "size=20" in case["search_url_page_1"]


@pytest.mark.parametrize("case", _PARAMS)
def test_each_rule_retains_result_identity_and_only_evidenced_downloads(case):
    source = _SOURCES[case["source"]]
    page = parse_page(source, case["results"], url=_DATA["base_url"])
    assert not page.error
    assert page.source_id == source.id and page.page == 1
    assert len(page.hits) == 2
    first, second = page.hits
    assert first.title == case["first_title"]
    assert first.info_hash == _DATA["first_hash"]
    assert first.downloadable
    assert first.size_bytes == 1610612736
    assert first.date_text == "2026-11-02"
    assert first.detail_url == case["first_detail_url"]
    assert second.title == case["second_title"]
    assert not second.info_hash and not second.downloadable
    assert second.detail_url == case["second_detail_url"]
    assert any("hash" in warning or "详情" in warning for warning in page.warnings)
    for hit in page.hits:
        assert hit.source_id == source.id
        assert hit.source_name == source.name
        assert hit.sources == (source.name,)


@pytest.mark.parametrize("case", _PARAMS)
def test_each_rule_reports_pagination_without_inventing_a_total(case):
    source = _SOURCES[case["source"]]
    first = parse_page(source, case["results"], url=_DATA["base_url"])
    no_next = parse_page(source, case["without_next"], url=_DATA["base_url"])
    assert first.has_more is case["has_more"]
    assert not no_next.has_more
    assert first.total == case["total"]
    if case["format"] == "json":
        second = parse_page(source, case["results"], 2, _DATA["base_url"])
        last = parse_page(source, case["results"], 3, _DATA["base_url"])
        assert second.page == 2 and second.has_more
        assert last.page == 3 and not last.has_more
    elif case["has_more"]:
        assert any("分页状态未知" in warning for warning in no_next.warnings)
    else:
        assert source.next_page == "只有一页"
        assert not any("分页" in warning for warning in no_next.warnings)


@pytest.mark.parametrize("case", _PARAMS)
def test_each_rule_preserves_empty_or_unknown_results_without_fabrication(case):
    source = _SOURCES[case["source"]]
    empty = parse_page(source, case["empty"], url=_DATA["base_url"])
    assert not empty.error and not empty.hits and not empty.has_more
    if case["format"] == "json":
        assert empty.total == 0
    else:
        assert empty.total is None
        assert any("未知" in warning for warning in empty.warnings)
    assert parse_detail(source, case["empty"], _DATA["detail_url"]) == ()


@pytest.mark.parametrize("case", _PARAMS)
def test_each_rule_rejects_challenges_instead_of_returning_downloads(case):
    source = _SOURCES[case["source"]]
    for body in _DATA["challenge_documents"]:
        blocked = parse_page(source, body, url=_DATA["base_url"])
        assert blocked.error and not blocked.hits and not blocked.has_more
        assert parse_detail(source, body, _DATA["detail_url"]) == ()
    if case["format"] == "json":
        for code in (403, 429):
            failed = parse_page(source, json.dumps({"code": code, "data": {"list": []}}))
            assert failed.error and not failed.hits


@pytest.mark.parametrize("case", _PARAMS)
def test_each_rule_detail_candidates_require_hash_evidence_and_omit_unrelated_links(case):
    source = _SOURCES[case["source"]]
    hits = parse_detail(source, case["detail"], _DATA["detail_url"])
    assert [hit.info_hash for hit in hits] == [_DATA["first_hash"], _DATA["second_hash"]]
    assert [hit.title for hit in hits] == ["First candidate", "Second candidate"]
    assert all(hit.downloadable and hit.source_id == source.id for hit in hits)
    if case["format"] == "html":
        # Common page metadata cannot be assigned to one of two releases.
        assert all(hit.size_bytes is None and not hit.date_text for hit in hits)
        assert all(hit.detail_url == _DATA["detail_url"] for hit in hits)
        title_only = parse_detail(source, _DATA["title_only_detail"], _DATA["detail_url"])
        assert len(title_only) == 1 and not title_only[0].downloadable
        assert not title_only[0].info_hash
