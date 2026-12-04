"""Typed content inspection cannot manufacture source admission or credentials."""
from __future__ import annotations

from dataclasses import FrozenInstanceError, asdict, fields
import hashlib
import inspect
import struct
import subprocess
import wave

import pytest

from cozone.core import collection_validation as V, media_transport as T
from cozone.core.audio_quality import AudioQuality, inspect_audio_file
from cozone.core.collection_admission import create_collection_spec
from cozone.core.collection_intent import SUPPORTED_AUDIO_FORMATS, SUPPORTED_BOOK_FORMATS
from cozone.core.errors import TransientError, UnsupportedError
from tests.site_server import ffmpeg_exe
from tests.test_v028_collection_admission import pair
from tests.test_v028_ebook_validation import epub_bytes, pdf_bytes


class UnreadablePath:
    def __fspath__(self):
        pytest.fail("invalid content parameters must be rejected before any file access")


def test_descriptor_is_frozen_slots_and_has_only_four_content_fields():
    value = V.CollectionPayloadDescriptor("ebooks", "pdf")
    assert tuple(field.name for field in fields(value)) == ("kind", "format", "quality", "lossless_only")
    assert not hasattr(value, "__dict__")
    with pytest.raises(FrozenInstanceError):
        value.format = "epub"
    assert tuple(inspect.signature(V.validate_collection_payload).parameters) == (
        "path", "descriptor", "ffmpeg", "cancel")


@pytest.mark.parametrize("field", ["cookie", "credentials", "headers", "authorization", "source_url",
                                  "availability", "drm", "out_dir", "provider_id", "access"])
def test_descriptor_constructor_cannot_receive_access_or_path_fields(field):
    with pytest.raises(TypeError):
        V.CollectionPayloadDescriptor("ebooks", "pdf", **{field: "synthetic"})


@pytest.mark.parametrize("kind,format", [
    ("ebooks", "fb2"), ("ebooks", "rtf"), ("ebooks", ".pdf"),
    ("ebooks", "PDF"), ("ebooks", "application/pdf"), ("ebooks", ""),
    ("music", ".flac"), ("music", "FLAC"), ("music", "application/flac"),
    ("video", "mp4"), ("unknown", "pdf"), ("", "pdf"), (None, "pdf"), (1, "pdf"),
    ("ebooks", None), ("ebooks", 1),
])
def test_descriptor_preserves_the_existing_canonical_format_boundary(kind, format):
    with pytest.raises(ValueError):
        V.CollectionPayloadDescriptor(kind, format)


def test_descriptor_format_boundary_matches_the_existing_supported_sets():
    for format in SUPPORTED_AUDIO_FORMATS:
        assert V.CollectionPayloadDescriptor("music", format).format == format
    for format in SUPPORTED_BOOK_FORMATS:
        assert V.CollectionPayloadDescriptor("ebooks", format).format == format


@pytest.mark.parametrize("quality", [{"lossless": True}, [], True, "flac", object()])
def test_descriptor_requires_exact_audio_quality_instead_of_a_mapping(quality):
    with pytest.raises(ValueError, match="AudioQuality"):
        V.CollectionPayloadDescriptor("music", "flac", quality)


def test_quality_subclasses_are_not_an_additional_data_channel():
    class ExtendedQuality(AudioQuality):
        pass

    with pytest.raises(ValueError, match="AudioQuality"):
        V.CollectionPayloadDescriptor("music", "flac", ExtendedQuality(lossless=True))


@pytest.mark.parametrize("value", [None, 0, 1, "yes", [], {}])
def test_lossless_choice_remains_a_real_boolean(value):
    with pytest.raises(ValueError):
        V.CollectionPayloadDescriptor("music", "flac", AudioQuality(lossless=True), value)


@pytest.mark.parametrize("quality,strict", [(AudioQuality(), False), (AudioQuality(lossless=True), False),
                                          (None, True)])
def test_books_cannot_carry_audio_parameters(quality, strict):
    with pytest.raises(ValueError, match="电子书"):
        V.CollectionPayloadDescriptor("ebooks", "epub", quality, strict)


@pytest.mark.parametrize("quality", [None, AudioQuality(), AudioQuality(codec="mp3", lossless=False)])
def test_lossless_requirement_does_not_default_or_downgrade_an_unknown_source(quality):
    with pytest.raises(ValueError, match="没有声明"):
        V.CollectionPayloadDescriptor("music", "flac", quality, True)


@pytest.mark.parametrize("value", [{"kind": "ebooks", "format": "pdf"}, None, "pdf", AudioQuality()])
def test_payload_entry_does_not_accept_untyped_or_full_source_data(value):
    with pytest.raises(ValueError, match="类型化"):
        V.validate_collection_payload(UnreadablePath(), value)


def test_payload_entry_rejects_subclasses_and_rechecks_modified_slot_values():
    class Extended(V.CollectionPayloadDescriptor):
        pass

    with pytest.raises(ValueError, match="类型化"):
        V.validate_collection_payload(UnreadablePath(), Extended("ebooks", "pdf"))
    value = V.CollectionPayloadDescriptor("ebooks", "pdf")
    object.__setattr__(value, "format", "fb2")
    with pytest.raises(ValueError, match="格式"):
        V.validate_collection_payload(UnreadablePath(), value)


def test_typed_quality_values_are_rechecked_and_copied_without_dynamic_attributes():
    quality = AudioQuality(codec="flac", lossless=True)
    object.__setattr__(quality, "synthetic_extra", "not content parameters")
    value = V.CollectionPayloadDescriptor("music", "flac", quality, True)
    assert value.quality is not quality and asdict(value.quality) == asdict(quality)
    assert not hasattr(value.quality, "synthetic_extra")
    object.__setattr__(quality, "sample_rate", True)
    with pytest.raises(ValueError):
        V.CollectionPayloadDescriptor("music", "flac", quality, True)


def test_quality_instance_method_cannot_execute_or_hide_invalid_typed_values():
    quality = AudioQuality(codec="flac", lossless=True)
    object.__setattr__(quality, "to_dict", lambda: pytest.fail("instance method must not run"))
    descriptor = V.CollectionPayloadDescriptor("music", "flac", quality, True)
    assert descriptor.quality.lossless is True and descriptor.quality is not quality
    assert "to_dict" not in vars(descriptor.quality)
    object.__setattr__(quality, "sample_rate", True)
    with pytest.raises(ValueError):
        V.CollectionPayloadDescriptor("music", "flac", quality, True)


def test_quality_instance_dataclass_metadata_cannot_hide_real_class_fields():
    quality = AudioQuality(codec="flac", sample_rate=48000, lossless=True)
    partial_fields = {field.name: field for field in fields(AudioQuality) if field.name in ("codec", "lossless")}
    object.__setattr__(quality, "__dataclass_fields__", partial_fields)
    descriptor = V.CollectionPayloadDescriptor("music", "flac", quality, True)
    assert descriptor.quality.sample_rate == 48000
    assert "__dataclass_fields__" not in vars(descriptor.quality)
    object.__setattr__(quality, "sample_rate", True)
    with pytest.raises(ValueError):
        V.CollectionPayloadDescriptor("music", "flac", quality, True)


@pytest.mark.parametrize("format,raw", [("pdf", pdf_bytes()), ("epub", epub_bytes())])
def test_real_owned_book_payload_uses_existing_native_structure_checks_and_preserves_bytes(tmp_path, format, raw):
    path = tmp_path / "owned.part"
    path.write_bytes(raw)
    before = hashlib.sha256(raw).hexdigest()
    assert V.validate_collection_payload(path, V.CollectionPayloadDescriptor("ebooks", format)) is None
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("format,raw", [("pdf", b"%PDF-1.4\nnot complete\n%%EOF\n"),
                                      ("epub", b"PK\x03\x04not a packaged book")])
def test_invalid_book_still_raises_the_original_unsupported_error(tmp_path, format, raw):
    path = tmp_path / "owned.part"
    path.write_bytes(raw)
    with pytest.raises(UnsupportedError):
        V.validate_collection_payload(path, V.CollectionPayloadDescriptor("ebooks", format))
    assert path.read_bytes() == raw


@pytest.fixture
def native_music(tmp_path):
    wav = tmp_path / "owned.wav"
    samples = b"".join(struct.pack("<i", (index * 104729) % 16777216 - 8388608)[:3] for index in range(4800))
    assert any(samples[index] for index in range(0, len(samples), 3))
    with wave.open(str(wav), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(3)
        stream.setframerate(48000)
        stream.writeframes(samples)
    flac = tmp_path / "owned.flac"
    binary = ffmpeg_exe()
    process = subprocess.run([binary, "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                              "-f", "wav", "-i", str(wav), "-map", "0:a:0", "-c:a", "flac",
                              "-sample_fmt", "s32", "-f", "flac", str(flac)], capture_output=True, timeout=15,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert process.returncode == 0, process.stderr
    return wav, flac, binary


@pytest.mark.parametrize("index,format", [(0, "wav"), (1, "flac")])
def test_real_pcm_and_flac_follow_the_same_complete_local_decode(native_music, index, format):
    path, binary = native_music[index], native_music[2]
    original = path.read_bytes()
    descriptor = V.CollectionPayloadDescriptor("music", format,
        AudioQuality(container=format, sample_rate=48000, bit_depth=24, channels=1, lossless=True), True)
    observed = V.validate_collection_payload(path, descriptor, ffmpeg=binary)
    assert observed.lossless is observed.verified is True
    assert (observed.sample_rate, observed.bit_depth, observed.channels) == (48000, 24, 1)
    assert "完整本地解码" in observed.label and "母带来源未知" in observed.label
    assert path.read_bytes() == original
    assert not list(path.parent.glob(".ogverify-*"))


def test_selected_source_lossless_flag_still_requires_decode_even_if_switch_is_false(native_music):
    path = native_music[0]
    descriptor = V.CollectionPayloadDescriptor("music", "wav", AudioQuality(lossless=True), False)
    with pytest.raises(UnsupportedError, match="FFmpeg"):
        V.validate_collection_payload(path, descriptor)


def test_source_parameter_mismatch_is_not_hidden_by_the_thin_entry(native_music):
    descriptor = V.CollectionPayloadDescriptor("music", "wav",
        AudioQuality(sample_rate=96000, bit_depth=24, lossless=True), True)
    with pytest.raises(UnsupportedError, match="采样率"):
        V.validate_collection_payload(native_music[0], descriptor, ffmpeg=native_music[2])


@pytest.mark.parametrize("kind,format", [("ebooks", "pdf"), ("music", "wav")])
def test_cancellation_still_precedes_any_payload_read(kind, format):
    with pytest.raises(TransientError, match="取消"):
        V.validate_collection_payload(UnreadablePath(), V.CollectionPayloadDescriptor(kind, format),
                                      cancel=lambda: True)


@pytest.mark.parametrize("field,value", [("availability", "needs_auth"), ("availability", "preview"),
                                        ("availability", "protected"), ("drm", True), ("headers", {}),
                                        ("cookie", "synthetic")])
def test_old_full_intent_is_validated_before_constructing_or_inspecting_payload(tmp_path, monkeypatch, field, value):
    item, option = pair(kind="ebooks", format="pdf")
    spec = create_collection_spec(item, option, str(tmp_path), selected=True)
    intent = dict(spec.options.media["collection"])
    intent[field] = value
    monkeypatch.setattr(V, "validate_collection_payload", lambda *_a, **_kw: pytest.fail("source intent bypassed"))
    with pytest.raises(ValueError):
        V.validate_collection_file(UnreadablePath(), intent)


def test_old_entry_delegates_only_canonical_content_parameters_after_full_admission(tmp_path, monkeypatch):
    item, option = pair(kind="ebooks", format="pdf")
    intent = create_collection_spec(item, option, str(tmp_path), selected=True).options.media["collection"]
    seen = []

    def inspect_owned(path, descriptor, **kwargs):
        assert type(descriptor) is V.CollectionPayloadDescriptor
        seen.append((path, descriptor, kwargs))
        return "observed sentinel"

    monkeypatch.setattr(V, "validate_collection_payload", inspect_owned)
    marker, cancel = object(), lambda: False
    assert V.validate_collection_file(marker, intent, ffmpeg="existing-component", cancel=cancel) == "observed sentinel"
    assert seen == [(marker, V.CollectionPayloadDescriptor("ebooks", "pdf"),
                     {"ffmpeg": "existing-component", "cancel": cancel})]


def test_uncertain_decoder_cleanup_is_not_replaced_by_a_later_cancel(native_music, monkeypatch):
    path = native_music[0]
    owner = object()
    info = path.stat()
    failure = T.MediaCleanupError("synthetic decoder ownership uncertainty", ownership=dict(
        process=owner, temporary=path, temp_identity=(info.st_dev, info.st_ino)))
    cancelled = False

    def decode(*_args, **_kwargs):
        nonlocal cancelled
        cancelled = True
        raise failure

    monkeypatch.setattr(V, "_decode_audio", decode)
    descriptor = V.CollectionPayloadDescriptor("music", "wav", AudioQuality(lossless=True), True)
    with pytest.raises(T.MediaCleanupError) as caught:
        V.validate_collection_payload(path, descriptor, ffmpeg=native_music[2], cancel=lambda: cancelled)
    assert caught.value is failure and caught.value.ownership["process"] is owner
    assert caught.value.cleanup_uncertain is True and path.is_file()


def test_non_strict_music_keeps_the_existing_header_result(tmp_path):
    path = tmp_path / "owned.wav"
    from tests.test_v028_audio_quality import _wave_bytes

    path.write_bytes(_wave_bytes(rate=48000, channels=1, bits=24, frames=8))
    observed = V.validate_collection_payload(path, V.CollectionPayloadDescriptor("music", "wav"))
    assert observed == inspect_audio_file(path)
