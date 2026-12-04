"""Exact selected GET locators must not merge distinct query-selected files.

The original Manager uses its established QWidget browser double. The paused
Scheduler here is genuine; no worker, profile, account or network is started.
"""
from __future__ import annotations

import json

import pytest

from cozone.core.collection_connection import connection_identity, connection_output_path
from tests.test_v0281_collection_connection_manager import app, manager, offered
from tests.test_v028_main_collections import window


def query_offers(manager, urls):
    initial, dialog, browser = offered(manager)
    manager.discard_selection(initial)
    selected = []
    manager.selection_ready.connect(selected.append)
    for url in urls:
        dialog._links[0] = dict(dialog._links[0], url=url, text="Original owned book", suggestedname="owned.pdf")
        dialog._offer()
    assert len(selected) == len(urls) and not browser.starts
    return selected


def test_different_query_selected_files_have_distinct_identity_and_destination(manager, og_tmp):
    urls = ("https://example.test/download.pdf?file_id=A&token=owned-private-query-one",
            "https://example.test/download.pdf?file_id=B&token=owned-private-query-two")
    first, second = query_offers(manager, urls)
    assert first.item_id == second.item_id
    assert first.option_id != second.option_id
    assert connection_identity(first) != connection_identity(second)
    one, two = (manager.preview_spec(value, str(og_tmp)) for value in (first, second))
    assert connection_output_path(one) != connection_output_path(two)
    serialized = json.dumps([one.to_dict(), two.to_dict()], ensure_ascii=False)
    assert all(url not in serialized for url in urls)
    assert "owned-private-query-one" not in serialized and "owned-private-query-two" not in serialized
    assert list(og_tmp.iterdir()) == []


def test_exact_locator_reselection_is_stable_but_a_different_signature_is_not_guessed(manager):
    exact = "https://example.test/download.pdf?file_id=A&signature=opaque-fixture-one"
    first, again, changed = query_offers(manager, (exact, exact, exact.replace("fixture-one", "fixture-two")))
    assert first.grant_id != again.grant_id and first.spec_id != again.spec_id
    assert connection_identity(first) == connection_identity(again)
    assert connection_identity(first) != connection_identity(changed)
    manager.discard_selection(first)
    assert not manager.is_selection_current(first)
    assert manager.is_selection_current(again) and manager.is_selection_current(changed)


def test_real_paused_scheduler_keeps_two_query_files_and_deduplicates_the_exact_locator(manager, window, og_tmp):
    first, second, repeat = query_offers(manager, (
        "https://example.test/download.pdf?file_id=A",
        "https://example.test/download.pdf?file_id=B",
        "https://example.test/download.pdf?file_id=A",
    ))
    output = og_tmp / "query-downloads"
    specs = [manager.create_spec(value, str(output), selected=True) for value in (first, second, repeat)]
    observations = [window.sched.admit(spec) for spec in specs]
    assert observations[0].created and observations[1].created
    assert not observations[2].created and observations[2].task_id == specs[0].id
    assert len(window.sched.tasks) == 2
    manager.admission_result(specs[2], False)
    assert repeat.grant_id not in manager._offers
    assert first.grant_id in manager._offers and second.grant_id in manager._offers
    # The Main fixture legitimately writes its own isolated appdata next to
    # this output root; admitting a paused download must not create the root.
    assert not manager._jobs and not manager._channels and not output.exists()


@pytest.mark.parametrize("one,two", [
    ("?id=A&part=1", "?part=1&id=A"),
    ("?id=A&id=B", "?id=B&id=A"),
    ("?id=A", "?id=%41"),
    ("?id=A", "?id=A&signature=opaque-fixture"),
])
def test_generic_sources_do_not_guess_equivalent_query_locators(manager, one, two):
    first, second = query_offers(manager, ("https://example.test/download.pdf" + one,
                                          "https://example.test/download.pdf" + two))
    assert connection_identity(first) != connection_identity(second)


def test_the_selected_format_remains_part_of_the_file_identity(manager):
    first, dialog, _browser = offered(manager)
    selections = []
    manager.selection_ready.connect(selections.append)
    manager._offer_link(dialog, dialog._links[0], "epub")
    assert len(selections) == 1
    assert first.item_id == selections[0].item_id
    assert first.option_id != selections[0].option_id
