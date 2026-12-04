"""The workspace and admission use one existing canonical format boundary."""
from __future__ import annotations

from dataclasses import replace

import pytest

from cozone.core.collection_admission import create_collection_spec, resolve_collection_format
from cozone.core.collection_intent import (
    SUPPORTED_AUDIO_FORMATS, SUPPORTED_BOOK_FORMATS, supports_collection_format,
)
from cozone.core.errors import UnsupportedError
from tests.test_v028_collection_admission import pair


def test_exposed_formats_are_immutable_and_keep_existing_canonical_boundary():
    assert isinstance(SUPPORTED_AUDIO_FORMATS, frozenset)
    assert SUPPORTED_BOOK_FORMATS == frozenset(("pdf", "epub", "txt", "mobi", "azw3", "djvu"))
    for format in SUPPORTED_AUDIO_FORMATS:
        assert supports_collection_format("music", format)
    for format in SUPPORTED_BOOK_FORMATS:
        assert supports_collection_format("ebooks", format)
    assert supports_collection_format("music", "")  # existing MIME-only path
    assert not supports_collection_format("ebooks", "")
    for kind, format in ((None, "flac"), ([], "flac"), ("music", []), ("video", "mp4"),
                         ("music", "FLAC"), ("music", ".flac"), ("music", "../flac")):
        assert not supports_collection_format(kind, format)


def test_ui_capability_matches_real_admission_for_supported_and_rejected_choices(tmp_path):
    for kind, format in (("music", "flac"), ("music", "weba"), ("ebooks", "epub"),
                         ("ebooks", "mobi"), ("ebooks", "azw3"), ("ebooks", "djvu")):
        assert supports_collection_format(kind, format)
        spec = create_collection_spec(*pair(kind=kind, format=format), str(tmp_path / "unused"), selected=True)
        assert spec.options.media["collection"]["format"] == format
    for kind, format in (("music", "wave"), ("music", "webm"), ("music", "ape"), ("music", "wv"),
                         ("ebooks", "fb2"), ("ebooks", "rtf")):
        assert not supports_collection_format(kind, format)
        with pytest.raises(UnsupportedError, match="不支持"):
            create_collection_spec(*pair(kind=kind, format=format), str(tmp_path / "unused"), selected=True)
    assert not (tmp_path / "unused").exists()


def test_public_option_resolver_matches_admission_precedence_without_expanding_formats(tmp_path):
    item, original = pair()
    for changes, expected in ((dict(format=" .FLAC ", mime=""), "flac"),
                              (dict(format="", mime="audio/webm; codecs=opus"), "weba"),
                              (dict(format="", mime="", url="https://example.invalid/take.wav?signature=one"), "wav"),
                              (dict(format="wave", mime="audio/wav"), "wave")):
        option = replace(original, **changes)
        actual = resolve_collection_format(option)
        assert actual == expected
        if supports_collection_format(item.kind, actual) and option.downloadable:
            spec = create_collection_spec(item, option, str(tmp_path / "unused"), selected=True)
            assert spec.options.media["collection"]["format"] == actual
        else:
            # A URL suffix alone is not a provider's actual file assertion;
            # the DTO's independent downloadable boundary still applies.
            with pytest.raises(UnsupportedError):
                create_collection_spec(item, option, str(tmp_path / "unused"), selected=True)
    assert not (tmp_path / "unused").exists()
