"""Independent finite witnesses for BT retention plus no-xt HTTP recovery."""
from __future__ import annotations

import pytest

from tests.tools.v026_legacy_links import legacy_retained_bt_and_invalid_http as compose

BT = 'magnet:?xt=urn:btih:' + 'a' * 40 + '&dn=one'
V2 = 'magnet:?xt=urn:btmh:1220{H64}&dn=x'
PHOTO = 'https://files.example/photo.jpg'
OTHER = PHOTO + '/other'
TRACKER = PHOTO + '/tracker'
SEED = PHOTO + '/seed'
OUTER = PHOTO + '?next='
INVALID = 'magnet:?dn=no-hash，'


def test_original_projection_gap_is_not_accepted_by_the_unchanged_single_boundary():
    from tests.test_v018_link_ends import link_ends_declared_v018

    for source in (V2 + ' | ' + INVALID + PHOTO, V2 + ';' + INVALID + PHOTO + ';'):
        assert not link_ends_declared_v018([V2], [V2, PHOTO], text=source)
        assert compose([V2], [V2, PHOTO], text=source)


@pytest.mark.parametrize('magnet', [BT, V2, BT.replace('xt=', 'xt.2=')])
@pytest.mark.parametrize('separator', [' | ', ';', ','])
def test_retained_bt_and_recovered_http_are_the_exact_source_order_union(magnet, separator):
    source = magnet + separator + INVALID + PHOTO + ';'
    assert compose([magnet], [magnet, PHOTO], text=source)
    assert compose([magnet], [PHOTO, magnet], text=INVALID + PHOTO + separator + magnet)


def test_multiple_tokens_and_source_duplicates_keep_unique_first_source_order():
    source = BT + ' ' + INVALID + PHOTO + ' ' + V2 + ' ' + INVALID + OTHER + ' ' + BT
    assert compose([BT, V2], [BT, PHOTO, V2, OTHER], text=source)
    assert compose([BT], [BT, PHOTO], text=BT + ' ' + INVALID + PHOTO + ' ' + INVALID + PHOTO)


@pytest.mark.parametrize('bad', [[], [BT], [PHOTO], [PHOTO, BT], [BT, PHOTO, PHOTO],
                               [BT, PHOTO, OTHER], [BT + 'changed', PHOTO], [BT, PHOTO + '?changed=1']])
def test_lost_changed_invented_reordered_or_duplicate_outputs_are_rejected(bad):
    assert not compose([BT], bad, text=BT + ' | ' + INVALID + PHOTO)


@pytest.mark.parametrize('source', [
    BT + ' | ' + PHOTO,
    INVALID + PHOTO,
    BT + ' | ' + BT.replace('a' * 40, 'bad').split('&dn=')[0] + '，' + PHOTO,
    BT + ' | ' + BT.split('a' * 40)[0].replace('btih', 'ed2k') + 'a' * 32 + '，' + PHOTO,
    BT + ' | ' + INVALID.replace('no-hash，', '') + PHOTO,
    BT + ' | ' + INVALID + PHOTO + ' ' + OTHER,
    BT + ' | ' + OUTER + INVALID + PHOTO,
    OUTER + BT + ' | ' + INVALID + PHOTO,
    BT + ' | prose ' + INVALID + PHOTO,
])
def test_missing_composition_and_query_embedded_or_unexplained_text_are_rejected(source):
    assert not compose([BT], [BT, PHOTO], text=source)


def test_retained_tracker_and_query_urls_are_not_separate_http_recoveries():
    tracked = BT + '&tr=' + TRACKER + '&ws=' + SEED
    source = tracked + ' | ' + INVALID + PHOTO
    assert compose([tracked], [tracked, PHOTO], text=source)
    assert not compose([tracked], [tracked, TRACKER, PHOTO], text=source)
    assert not compose([tracked], [BT, PHOTO], text=source)


def test_old_observation_must_be_complete_source_ordered_bt_tokens():
    source = BT + ' | ' + V2 + ' | ' + INVALID + PHOTO
    assert not compose([V2, BT], [BT, V2, PHOTO], text=source)
    assert not compose([BT, BT], [BT, PHOTO], text=BT + ' | ' + INVALID + PHOTO)
    assert not compose([PHOTO], [PHOTO], text=INVALID + PHOTO)
    assert not compose([BT[:-4]], [BT[:-4], PHOTO], text=BT + ' | ' + INVALID + PHOTO)
    assert not compose([BT, OTHER], [BT, PHOTO, OTHER], text=BT + ' | ' + INVALID + PHOTO)


def test_expected_values_never_call_the_candidate_parser_and_inputs_are_unchanged(monkeypatch):
    from cozone.core import router
    from tests import test_v018_link_ends as legacy

    def forbidden(*args, **kwargs):
        pytest.fail('composition called the candidate extractor')

    monkeypatch.setattr(router, 'extract_urls', forbidden)
    monkeypatch.setattr(router, '_split_glued', forbidden)
    monkeypatch.setattr(legacy, 'extract_urls', forbidden)
    old, new = [V2], [V2, PHOTO]
    assert compose(old, new, text=V2 + ' | ' + INVALID + PHOTO)
    assert old == [V2] and new == [V2, PHOTO]
