"""Operational identities, trust states and hostile metadata at the DTO boundary."""
from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
import itertools
import json
import math

import pytest

from cozone.core.aggregation_models import (CatalogItem, DownloadOption, ProviderInfo, SearchPage,
                                              select_best_option)
from cozone.core.audio_quality import AudioQuality


def item(**changes):
    return replace(CatalogItem("fixture", "recording-01", "music", "Fixture recording",
                               source_url="https://example.invalid/work/1", evidence=("fixture source",)), **changes)


def option(**changes):
    return replace(DownloadOption("fixture", "recording-01", "original-flac", title="Fixture recording",
                   url="https://media.example.invalid/file?signature=fixture-secret", format="flac", mime="audio/flac",
                   quality=AudioQuality(codec="flac", sample_rate=48000, bit_depth=24, lossless=True),
                   availability="public", source_url="https://example.invalid/work/1", evidence=("fixture metadata",)),
                   **changes)


def test_roundtrip_keeps_exact_signed_operation_and_frozen_nested_values():
    track = item(creators=["Alice", "Bob"], formats=["flac", "mp3"], duration=123.5)
    variant = option(recording_id="take-1")
    provider = ProviderInfo("fixture", "Fixture source", "music", "https://example.invalid/")
    page = SearchPage("fixture", [track], "opaque-next-token", ["one warning"])
    for value in (provider, track, variant, page):
        decoded = type(value).from_dict(json.loads(json.dumps(value.to_dict())))
        assert decoded == value
        with pytest.raises(FrozenInstanceError):
            decoded.provider_id = "other"
    assert "signature=fixture-secret" in variant.to_dict()["url"]
    assert type(track.creators) is tuple and type(page.items) is tuple


def test_metadata_and_expiring_urls_do_not_change_work_or_variant_identity():
    original = item()
    changed = replace(original, title="Renamed", source_url="https://example.invalid/work/1?signature=new")
    assert original.key == changed.key
    assert original.key != replace(original, kind="ebooks").key
    assert original.key != replace(original, provider_id="other").key
    assert original.key != replace(original, item_id="recording-02").key
    selected = option(recording_id="take-1")
    assert selected.key == replace(selected, url="https://media.example.invalid/file?signature=new",
                                   recording_id="other-description").key
    assert selected.key != replace(selected, option_id="other-file").key


def test_default_export_is_url_safe_and_redacted_roundtrip_is_not_downloadable():
    sensitive = "https://media.example.invalid/private/location?token=fixture-secret#private-fragment"
    track = item(album=sensitive, description=sensitive, license=sensitive, isbn=sensitive[:128],
                 creators=[sensitive], evidence=[sensitive], formats=[sensitive[:128]])
    selected = option(url=sensitive, quality=AudioQuality(codec="flac", label=sensitive, lossless=True),
                      note=sensitive, evidence=[sensitive], recording_id=sensitive)
    for value in (track, selected, SearchPage("fixture", [track], sensitive, [sensitive])):
        exported = value.to_export_dict()
        raw = json.dumps(exported)
        assert "fixture-secret" not in raw and "private/location" not in raw and "private-fragment" not in raw
        assert "fixture-secret" in json.dumps(value.to_dict())
    reloaded = DownloadOption.from_dict(selected.to_export_dict())
    assert reloaded.redacted is True and not reloaded.downloadable
    assert select_best_option([reloaded]) is None
    assert CatalogItem.from_dict(track.to_export_dict()).redacted is True
    assert SearchPage.from_dict(SearchPage("fixture", [track], sensitive).to_export_dict()).next_cursor == ""


@pytest.mark.parametrize("value", ["", " ", "one\nother", "id\tother", "id\r"])
def test_identity_text_is_nonempty_single_line(value):
    with pytest.raises(ValueError):
        item(item_id=value)
    with pytest.raises(ValueError):
        option(option_id=value)


@pytest.mark.parametrize("value", ["Uppercase", "bad:source", "../source", "a" * 65, "", True, None])
def test_source_ids_are_bounded_and_not_path_or_namespace_syntax(value):
    with pytest.raises(ValueError):
        ProviderInfo(value, "Fixture", "music")
    with pytest.raises(ValueError):
        item(provider_id=value)


@pytest.mark.parametrize("value", [True, False, -1, math.inf, -math.inf, math.nan,
                                  pytest.param(10 ** 5000, id="oversized-int"), "123"])
def test_duration_rejects_nonfinite_boolean_and_oversized_values_without_overflow(value):
    with pytest.raises(ValueError):
        item(duration=value)


@pytest.mark.parametrize("field,value", [
    ("drm", 0), ("drm", "false"), ("is_original", 1), ("redacted", None),
    ("size_bytes", True), ("size_bytes", -1), ("size_bytes", 1 << 63),
    ("availability", "available"), ("mime", "invalid mime"), ("quality", {}),
    ("url", "file:///C:/fixture.flac"), ("url", "https://user:password@example.invalid/song.flac"),
    ("url", "https://example.invalid:0/song.flac"), ("url", "https://example.invalid/path\nsecret"),
    ("url", "https://example.invalid\\evil/song.flac"), ("evidence", "not a list"),
    ("evidence", ["one"] * 33), ("format", "音" * 44),
])
def test_hostile_or_ambiguous_variant_fields_fail_at_boundary(field, value):
    with pytest.raises(ValueError):
        option(**{field: value})


@pytest.mark.parametrize("value", [None, [], "{}", {"provider_id": "fixture", "password": "do not store"}])
def test_serialization_accepts_only_known_bounded_objects(value):
    for model in (ProviderInfo, CatalogItem, DownloadOption, SearchPage):
        with pytest.raises(ValueError):
            model.from_dict(value)


def test_page_nested_items_have_matching_source_and_unique_stable_works():
    with pytest.raises(ValueError):
        SearchPage("fixture", [item(provider_id="foreign")])
    with pytest.raises(ValueError):
        SearchPage("fixture", [item(), item(title="Metadata changed but same work")])
    with pytest.raises(ValueError):
        SearchPage.from_dict({"provider_id": "fixture", "items": [{}] * 101})
    with pytest.raises(ValueError):
        SearchPage("fixture", [], truncated="false")
    assert item(title="A legitimate\nmultiline title").title.endswith("multiline title")


@pytest.mark.parametrize("changes", [
    {"availability": "preview"}, {"availability": "needs_auth"}, {"availability": "protected"},
    {"availability": "unavailable"}, {"drm": True}, {"redacted": True}, {"url": ""},
    {"url": "https://example.invalid/login"}, {"url": "https://example.invalid/signin?continue=book"},
    {"url": "https://example.invalid/%6cogin"}, {"mime": "text/html"},
    {"mime": "application/xhtml+xml"}, {"format": "html"}, {"format": "", "mime": ""},
])
def test_access_and_page_states_never_become_public_file_candidates(changes):
    selected = option(**changes)
    assert not selected.downloadable
    assert select_best_option([selected]) is None


def test_equal_origin_file_and_source_urls_are_not_automatically_html_pages():
    url = "https://media.example.invalid/song.flac?signature=fixture"
    assert option(url=url, source_url=url).downloadable


def test_highest_lossless_does_not_use_lossy_bitrate_or_silent_preview_fallback():
    high = option(option_id="native-24", quality=AudioQuality(codec="flac", bit_depth=24,
                  sample_rate=96000, bitrate=900000, lossless=True))
    low = option(option_id="native-16", quality=AudioQuality(codec="flac", bit_depth=16,
                 sample_rate=44100, bitrate=1400000, lossless=True))
    lossy = option(option_id="lossy", format="mp3", mime="audio/mpeg",
                   quality=AudioQuality(codec="mp3", bitrate=320000, lossless=False))
    preview = replace(lossy, availability="preview")
    assert select_best_option([low, high, lossy, preview]) == high
    assert select_best_option([lossy]) is None
    assert select_best_option([preview], lossless_only=False) is None
    assert select_best_option([lossy], lossless_only=False) == lossy
    assert select_best_option([preview], lossless_only=False, allow_preview=True) == preview
    assert not preview.downloadable
    assert select_best_option([option(quality=None)]) is None


def test_best_quality_never_drops_other_works_or_other_album_recordings():
    one = option(recording_id="track-1")
    for foreign in (replace(one, provider_id="other"), replace(one, item_id="other"),
                    replace(one, recording_id="track-2"), replace(one, recording_id="")):
        with pytest.raises(ValueError):
            select_best_option([one, foreign])
    assert select_best_option([one, replace(one, option_id="same-track-other-format")]) is not None


def test_selector_bounds_even_an_infinite_iterable_and_requires_real_options():
    with pytest.raises(ValueError):
        select_best_option(itertools.repeat(option()))
    for value in ("string", b"bytes", {}, [option(), {}], None):
        with pytest.raises(ValueError):
            select_best_option(value)
    with pytest.raises(ValueError):
        select_best_option([], lossless_only=1)
    assert select_best_option([]) is None


def test_nonempty_recording_ids_cannot_smuggle_ambiguous_identity_controls():
    for value in (None, True, "track\n2", "x" * 1025):
        with pytest.raises(ValueError):
            option(recording_id=value)
