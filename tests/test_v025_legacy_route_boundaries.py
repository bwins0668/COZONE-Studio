"""Literal-source regression for the two new old-pin corpus combinations; no version exemption."""
import pytest

from cozone.core.router import extract_urls
from tests.tools.v019_legacy_links import legacy_ed2k_then_bt_magnet

ED2K = "magnet:" + "?xt=urn:ed2k:31D6CFE0D16AE931B73C59D7E0C089C0"
BT = "magnet:" + "?xt=urn:btih:xyz&dn=a"


@pytest.mark.parametrize("separator", [",", ";"])
def test_both_real_bulk_vectors_remain_and_recover_only_the_independent_bt_token(separator):
    text = ED2K + separator + BT + (";" if separator == ";" else "")
    # Fixed literals from the actual 633 full-F red reports (v016 routes and v018 corpus[16]).
    # Later tests may change sorted bulk pairings; these two source regressions stay fixed.
    assert extract_urls(text) == [BT]
    assert legacy_ed2k_then_bt_magnet([text.rstrip(",;")], [BT], text=text)


@pytest.mark.parametrize("mutation", ["missing", "changed", "duplicate", "keep_ed2k", "changed_old",
                                      "valid_first", "no_header", "no_separator", "nested_http", "third_link"])
def test_projection_cannot_excuse_lost_invented_duplicated_or_nested_links(mutation):
    text, old, new = ED2K + "," + BT, [ED2K + "," + BT], [BT]
    if mutation == "missing":
        new = []
    elif mutation == "changed":
        new = [BT + "x"]
    elif mutation == "duplicate":
        new = [BT, BT]
    elif mutation == "keep_ed2k":
        new = [ED2K, BT]
    elif mutation == "changed_old":
        old = [ED2K]
    elif mutation == "valid_first":
        text = BT + "," + BT
        old = [text]
    elif mutation == "no_header":
        text = ED2K + "," + ED2K
        old, new = [text], [ED2K]
    elif mutation == "no_separator":
        text = ED2K + BT
        old = [text]
    elif mutation == "nested_http":
        text += "&tr=" + "https:" + "//loopback.invalid/announce"
        old, new = [text], [text[len(ED2K) + 1:]]
    elif mutation == "third_link":
        text += ";" + BT
        old = [text]
    assert not legacy_ed2k_then_bt_magnet(old, new, text=text)
