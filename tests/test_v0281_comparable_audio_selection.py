"""Prefer a known higher lossy bitrate only within comparable source variants."""
from dataclasses import replace
from itertools import permutations

import pytest

from cozone.core.aggregation_models import DownloadOption, select_best_option
from cozone.core.audio_quality import AudioQuality


def variant(option_id, bitrate, *, codec="aac", **changes):
    quality = AudioQuality(codec=codec, container="m4a", sample_rate=48000,
                           channels=2, bitrate=bitrate, lossless=False)
    option = DownloadOption("public_audio", "song", option_id,
                            url="https://media.example.invalid/audio", format="m4a", mime="audio/mp4",
                            quality=quality, availability="public", recording_id="recording")
    return replace(option, **changes)


@pytest.mark.parametrize("codec", ["aac", "mp3"])
def test_known_higher_comparable_lossy_bitrate_beats_identity_tie(codec):
    low = variant("z-low", 128000, codec=codec)
    high = variant("a-high", 320000, codec=codec)
    assert select_best_option([low, high], lossless_only=False) == high


def test_highest_comparable_bitrate_is_independent_of_input_order():
    choices = [variant("z-low", 128000), variant("m-middle", 192000), variant("a-high", 320000)]
    for ordered in permutations(choices):
        assert select_best_option(ordered, lossless_only=False) == choices[-1]


def test_unknown_bitrate_keeps_existing_tie_instead_of_becoming_zero():
    unknown = variant("z-unknown", None)
    known = variant("a-known", 320000)
    assert select_best_option([unknown, known], lossless_only=False) == unknown
    assert unknown.quality.bitrate is None and not unknown.quality.verified


@pytest.mark.parametrize("quality_change", [{"codec": "mp3"}, {"sample_rate": 44100}, {"channels": 1}])
def test_different_codec_or_audio_layout_has_no_bitrate_comparison(quality_change):
    low = variant("z-low", 128000)
    high = variant("a-high", 320000)
    high = replace(high, quality=replace(high.quality, **quality_change))
    assert select_best_option([low, high], lossless_only=False) == low


@pytest.mark.parametrize("unknown", ["sample_rate", "channels"])
def test_unknown_layout_is_not_assumed_to_match(unknown):
    low = variant("z-low", 128000)
    high = variant("a-high", 320000)
    low = replace(low, quality=replace(low.quality, **{unknown: None}))
    high = replace(high, quality=replace(high.quality, **{unknown: None}))
    assert select_best_option([low, high], lossless_only=False) == low


@pytest.mark.parametrize("codec", ["flac", "alac", "unknown-codec"])
def test_false_lossless_claim_does_not_make_an_unknown_or_lossless_codec_comparable(codec):
    low = variant("z-low", 128000, codec=codec)
    high = variant("a-high", 320000, codec=codec)
    assert select_best_option([low, high], lossless_only=False) == low


def test_equal_bitrate_keeps_identity_tie():
    first = variant("z-same-bitrate", 192000)
    second = variant("a-same-bitrate", 192000)
    assert select_best_option([first, second], lossless_only=False) == first


def test_third_codec_keeps_legacy_tie_after_comparable_variants_are_pruned():
    low = variant("z-low-aac", 128000)
    high = variant("a-high-aac", 320000)
    other = variant("m-mp3", 96000, codec="mp3")
    assert select_best_option([low, high, other], lossless_only=False) == other


def test_empty_codec_is_not_an_assumed_shared_encoder():
    low = variant("z-low", 128000, codec="")
    high = variant("a-high", 320000, codec="")
    assert select_best_option([low, high], lossless_only=False) == low


@pytest.mark.parametrize("priority", ["original", "verified"])
def test_existing_original_and_verification_preferences_are_retained(priority):
    low = variant("z-low", 128000)
    high = variant("a-high", 320000)
    if priority == "original":
        high = replace(high, is_original=False)
    else:
        low = replace(low, quality=replace(low.quality, verified=True))
    assert select_best_option([low, high], lossless_only=False) == low


def test_preview_cannot_remove_a_lower_bitrate_public_file():
    low = variant("z-public", 128000)
    high = variant("a-preview", 320000, availability="preview")
    assert select_best_option([low, high], lossless_only=False, allow_preview=True) == low
    assert not high.downloadable


@pytest.mark.parametrize("change", [
    {"availability": "needs_auth"}, {"availability": "protected"}, {"availability": "unavailable"},
    {"drm": True}, {"redacted": True}, {"mime": "text/html"},
])
def test_ineligible_high_bitrate_does_not_remove_a_public_file(change):
    low = variant("z-public", 128000)
    high = variant("a-ineligible", 320000, **change)
    assert select_best_option([low, high], lossless_only=False) == low


def test_lossless_compression_bitrate_does_not_claim_better_quality():
    base = variant("z-more-compressed", 500000)
    low = replace(base, format="flac", mime="audio/flac", quality=AudioQuality(
        codec="flac", container="flac", bit_depth=24, sample_rate=96000, channels=2,
        bitrate=500000, lossless=True))
    high = replace(low, option_id="a-less-compressed", quality=replace(low.quality, bitrate=2000000))
    assert select_best_option([low, high]) == low
    assert select_best_option([low, high], lossless_only=False) == low


def test_available_lossless_still_precedes_lossy_in_both_modes():
    lossy = variant("z-lossy", 320000)
    lossless = replace(variant("a-lossless", None), format="flac", mime="audio/flac",
                       quality=AudioQuality(codec="flac", lossless=True), is_original=False)
    assert select_best_option([lossy, lossless], lossless_only=False) == lossless
    assert select_best_option([lossy, lossless], lossless_only=True) == lossless
