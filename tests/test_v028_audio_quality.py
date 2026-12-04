"""Observed encoding, strict quality data and owned integer-PCM equivalence."""
from __future__ import annotations

from dataclasses import FrozenInstanceError
import builtins
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import threading
import time

import pytest

from cozone.core import audio_quality as A
from cozone.core.events import StopRequested


def _wave_bytes(*, rate=44100, bits=16, channels=2, frames=8, tag=1,
                endian="<", fmt_extra=b"", block_align=None, byte_rate=None, data=None):
    align = channels * ((bits + 7) // 8) if block_align is None else block_align
    average = rate * align if byte_rate is None else byte_rate
    fmt = struct.pack(endian + "HHIIHH", tag, channels, rate, average, align, bits) + fmt_extra
    payload = bytes(frames * max(align, 1)) if data is None else data
    body = (b"WAVEfmt " + struct.pack(endian + "I", len(fmt)) + fmt
            + (b"\0" if len(fmt) & 1 else b"")
            + b"data" + struct.pack(endian + "I", len(payload)) + payload
            + (b"\0" if len(payload) & 1 else b""))
    return (b"RIFF" if endian == "<" else b"RIFX") + struct.pack(endian + "I", len(body)) + body


def _write(directory, raw, name="owned-input.bin"):
    path = directory / name
    path.write_bytes(raw)
    return path


def _unknown(quality):
    assert quality.lossless is not True and quality.verified is False
    assert quality.label
    return quality


def test_quality_is_frozen_and_round_trips_exact_fields():
    value = A.AudioQuality(codec="flac", container="flac", sample_rate=96000, bit_depth=24,
                           channels=2, bitrate=2146000, lossless=True, verified=True, label="格式已核实")
    assert set(value.to_dict()) == {
        "codec", "container", "sample_rate", "bit_depth", "channels", "bitrate", "lossless", "verified", "label"}
    assert A.AudioQuality.from_dict(value.to_dict()) == value
    with pytest.raises(FrozenInstanceError):
        value.bit_depth = 32


def test_unknown_quality_and_forward_fields_are_safe():
    assert A.AudioQuality.from_dict(None) == A.AudioQuality()
    assert A.AudioQuality.from_dict({}) == A.AudioQuality()
    assert A.AudioQuality.from_dict({"codec": "flac", "future_field": {"do_not_execute": "x"}}).codec == "flac"
    assert A.quality_rank(None) == A.quality_rank(A.AudioQuality())
    assert "未提供" in A.quality_text(None)


@pytest.mark.parametrize("field,value", [
    ("sample_rate", True), ("sample_rate", "96000"), ("sample_rate", 0),
    ("sample_rate", -1), ("sample_rate", 96000.0), ("sample_rate", float("nan")),
    ("sample_rate", float("inf")), ("sample_rate", 1 << 80),
    ("bit_depth", True), ("bit_depth", "24"), ("bit_depth", 0), ("bit_depth", 1 << 80),
    ("channels", False), ("channels", 0), ("channels", 2.0), ("channels", 1 << 80),
    ("bitrate", True), ("bitrate", "1000000"), ("bitrate", -1), ("bitrate", 1 << 80),
    ("lossless", 1), ("lossless", "true"), ("verified", 1), ("verified", None),
    ("codec", True), ("container", 9), ("label", []), ("label", "x" * 10000),
])
def test_invalid_quality_is_not_coerced_to_valid_data(field, value):
    with pytest.raises(ValueError):
        A.AudioQuality(**{field: value})
    with pytest.raises(ValueError):
        A.AudioQuality.from_dict({field: value})


@pytest.mark.parametrize("value", [[], "flac", 1, True])
def test_non_object_quality_data_is_refused(value):
    with pytest.raises(ValueError):
        A.AudioQuality.from_dict(value)


@pytest.mark.parametrize("codec", ["mp3", "aac", "opus", "pcm_alaw", "pcm_mulaw"])
def test_known_lossy_codecs_cannot_be_asserted_lossless(codec):
    with pytest.raises(ValueError):
        A.AudioQuality(codec=codec, lossless=True)


def test_quality_ranking_is_parameter_preference_not_file_bitrate_or_channel_count():
    lower = A.AudioQuality(codec="flac", sample_rate=192000, bit_depth=16, lossless=True, verified=True)
    higher = A.AudioQuality(codec="flac", sample_rate=96000, bit_depth=24, lossless=True)
    assert A.quality_rank(higher) > A.quality_rank(lower)
    assert A.quality_rank(higher) > A.quality_rank(A.AudioQuality(codec="aac", bitrate=9999999, lossless=False))
    comparable = dict(codec="flac", sample_rate=96000, bit_depth=24, lossless=True, verified=True)
    assert A.quality_rank(A.AudioQuality(**comparable, bitrate=500000, channels=1)) == A.quality_rank(
        A.AudioQuality(**comparable, bitrate=9000000, channels=8))
    assert A.quality_rank(A.AudioQuality(**comparable)) > A.quality_rank(
        A.AudioQuality(**(comparable | {"verified": False})))


def test_quality_text_displays_native_parameters_without_guessing_them():
    text = A.quality_text(A.AudioQuality(codec="flac", sample_rate=96000, bit_depth=24, lossless=True))
    assert "FLAC" in text.upper() and "24" in text and "96" in text
    unknown = A.quality_text(A.AudioQuality(codec="alac"))
    assert "24" not in unknown and "192" not in unknown


@pytest.mark.parametrize("rate,bits,channels,endian,codec", [
    (44100, 16, 2, "<", "pcm_s16le"),
    (96000, 24, 2, "<", "pcm_s24le"),
    (48000, 16, 1, ">", "pcm_s16be"),
])
def test_real_pcm_wave_header_is_verified_by_bytes_without_extension(og_tmp, rate, bits, channels, endian, codec):
    raw = _wave_bytes(rate=rate, bits=bits, channels=channels, endian=endian)
    path = _write(og_tmp, raw)
    quality = A.inspect_audio_file(path)
    assert quality.codec == codec and quality.container == "wav"
    assert (quality.sample_rate, quality.bit_depth, quality.channels) == (rate, bits, channels)
    assert quality.lossless is True and quality.verified is True
    assert path.read_bytes() == raw
    assert "母带" in A.quality_text(quality)


def test_extensible_pcm_valid_bits_do_not_become_container_width(og_tmp):
    pcm_guid = bytes.fromhex("0100000000001000800000aa00389b71")
    extra = struct.pack("<HHI", 22, 24, 3) + pcm_guid
    raw = _wave_bytes(rate=96000, bits=32, tag=0xFFFE, fmt_extra=extra)
    quality = A.inspect_audio_file(_write(og_tmp, raw))
    assert quality.lossless is True and quality.verified is True
    assert quality.bit_depth == 24 and quality.sample_rate == 96000 and quality.channels == 2


@pytest.mark.parametrize("tag,bits", [(6, 8), (7, 8), (2, 4), (17, 4), (3, 32)])
def test_non_linear_or_float_wave_is_not_promoted_to_integer_lossless(og_tmp, tag, bits):
    quality = A.inspect_audio_file(_write(og_tmp, _wave_bytes(tag=tag, bits=bits)))
    assert quality.lossless is not True


@pytest.mark.parametrize("tag,codec", [(6, "pcm_alaw"), (7, "pcm_mulaw")])
def test_companded_wave_requires_a_self_consistent_eight_bit_layout(og_tmp, tag, codec):
    raw = _wave_bytes(rate=8000, bits=8, channels=2, tag=tag)
    quality = A.inspect_audio_file(_write(og_tmp, raw))
    assert quality.codec == codec and quality.container == "wav"
    assert quality.lossless is False and quality.verified is True
    assert quality.sample_rate == 8000 and quality.channels == 2
    assert quality.bitrate == 8000 * 2 * 8


@pytest.mark.parametrize("tag", [6, 7])
@pytest.mark.parametrize("invalid", ["storage", "alignment", "byte_rate", "partial_sample"])
def test_companded_wave_inconsistent_layout_cannot_be_verified(og_tmp, tag, invalid):
    fields = dict(rate=8000, bits=8, channels=2, tag=tag)
    if invalid == "storage":
        fields["bits"] = 16
    elif invalid == "alignment":
        fields["block_align"] = 1
    elif invalid == "byte_rate":
        fields["byte_rate"] = 8000
    else:
        fields["data"] = b"\0" * 7
    _unknown(A.inspect_audio_file(_write(og_tmp, _wave_bytes(**fields))))


@pytest.mark.parametrize("raw", [
    _wave_bytes()[:-1],
    _wave_bytes(block_align=2),
    _wave_bytes(byte_rate=3),
    _wave_bytes(channels=0),
    _wave_bytes(rate=0),
    _wave_bytes(bits=12),
    _wave_bytes(data=b"\0" * 7),
    b"RIFF\xff\xff\xff\xffWAVEfmt " + b"\0" * 24,
    b"RIFF\x04\0\0\0WAVE",
])
def test_inconsistent_or_truncated_wave_does_not_verify(og_tmp, raw):
    _unknown(A.inspect_audio_file(_write(og_tmp, raw)))


@pytest.mark.parametrize("valid_bits", [0, 33])
def test_invalid_extensible_valid_bits_do_not_guess_losslessness(og_tmp, valid_bits):
    extra = struct.pack("<HHI", 22, valid_bits, 3) + bytes.fromhex("0100000000001000800000aa00389b71")
    _unknown(A.inspect_audio_file(_write(og_tmp, _wave_bytes(bits=32, tag=0xFFFE, fmt_extra=extra))))


@pytest.mark.parametrize("suffix,body", [
    (".flac", b"ID3\x04\0\0not a FLAC file"),
    (".m4a", b"\0\0\0\x18ftypM4A \0\0\0\0mp42isom"),
    (".wav", b"not a wave stream"),
    (".aiff", b"FORM\0\0\0\x04AIFF"),
    (".wv", b"wvpk" + b"\0" * 64),
])
def test_suffix_and_ambiguous_containers_are_not_lossless_proof(og_tmp, suffix, body):
    _unknown(A.inspect_audio_file(_write(og_tmp, body, "owned" + suffix)))


def test_header_only_flac_does_not_verify_a_download(og_tmp):
    packed = (44100 << 44) | (1 << 41) | (15 << 36) | 16
    streaminfo = struct.pack(">HH", 4096, 4096) + bytes(6) + packed.to_bytes(8, "big") + bytes(16)
    assert len(streaminfo) == 34
    raw = b"fLaC\x80\0\0\x22" + streaminfo
    _unknown(A.inspect_audio_file(_write(og_tmp, raw, "only-header.flac")))


def test_missing_and_directory_paths_report_unreadable_without_echoing_paths(og_tmp):
    for path in (og_tmp / "private-looking-owned-name.wav", og_tmp):
        quality = _unknown(A.inspect_audio_file(path))
        assert str(path) not in quality.label


@pytest.mark.parametrize("path", [
    r"\\server\share\song.flac",
    r"\\?\UNC\server\share\song.flac",
    r"\\?\unc\server\share\song.flac",
    r"\\.\PhysicalDrive0",
    r"\\?\GLOBALROOT\Device\HarddiskVolumeShadowCopy1\song.flac",
    "//server/share/song.flac",
])
def test_network_and_device_paths_are_rejected_before_filesystem_access(monkeypatch, path):
    calls = []

    def forbidden(*args, **kwargs):
        calls.append(args)
        pytest.fail("Network/device paths must be rejected before any filesystem access")

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", forbidden)
        patch.setattr(os, "open", forbidden)
        patch.setattr(builtins, "open", forbidden)
        patch.setattr(io, "open", forbidden)
        quality = A.inspect_audio_file(path)
    _unknown(quality)
    assert calls == [] and path not in quality.label


@pytest.mark.skipif(os.name != "nt", reason="Windows extended local path syntax")
def test_extended_local_path_still_inspects_only_the_owned_fixture(og_tmp):
    path = _write(og_tmp, _wave_bytes())
    quality = A.inspect_audio_file("\\\\?\\" + str(path.resolve()))
    assert quality.verified is True and quality.lossless is True and quality.container == "wav"


def test_inspection_size_and_header_limits_fail_closed(og_tmp):
    path = _write(og_tmp, _wave_bytes())
    _unknown(A.inspect_audio_file(path, max_header_bytes=8))
    _unknown(A.inspect_audio_file(path, max_file_bytes=8))
    for name in ("max_header_bytes", "max_file_bytes"):
        for invalid in (True, 0, -1, "64"):
            with pytest.raises(ValueError):
                A.inspect_audio_file(path, **{name: invalid})


@pytest.mark.parametrize("cancel", [lambda: True, threading.Event()])
def test_inspection_cancellation_remains_cancellation(og_tmp, cancel):
    if isinstance(cancel, threading.Event):
        cancel.set()
    with pytest.raises(StopRequested):
        A.inspect_audio_file(og_tmp / "not-opened.wav", cancel=cancel)


def _deterministic_pcm(rate, bits):
    raw = bytearray()
    expected = hashlib.sha256()
    width, shift = bits // 8, 32 - bits
    for frame in range(rate * 5):
        for channel in range(2):
            sample = ((frame * (65713 if bits == 24 else 97) + channel * 315827) % (1 << bits)) - (1 << (bits - 1))
            raw.extend(sample.to_bytes(width, "little", signed=True))
            expected.update(struct.pack("<i", sample << shift))
    return bytes(raw), "SHA256=" + expected.hexdigest()


def _owned_ffmpeg(exe, arguments, root, records, evidence=None):
    """Only the trusted installed binary and generated local inputs, finite Job."""
    from cozone.core.resource_browser import _OwnedJob
    from cozone.core.resource_parse import _resume

    number = len(records)
    sinks = evidence if evidence is not None else root
    output, error = sinks / (f"command-{number:02d}.stdout.log"), sinks / (f"command-{number:02d}.stderr.log")
    argv = [exe, "-hide_banner", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe", *arguments]
    job = _OwnedJob()
    process = None
    row = dict(argv=argv, cwd=str(root), timeout_seconds=30, assigned_before_resume=False)
    start = time.monotonic()
    try:
        with output.open("xb") as stdout, error.open("xb") as stderr:
            process = subprocess.Popen(argv, cwd=root, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                       creationflags=subprocess.CREATE_NO_WINDOW | 0x4)
            row["pid"] = process.pid
            job.assign(process)
            row["assigned_before_resume"] = True
            _resume(process)
            row["exit"] = process.wait(timeout=30)
    finally:
        try:
            job.drain()
            row["active_processes_final"] = job.active()
            assert row["active_processes_final"] == 0
        finally:
            try:
                job.close()
                row["job_handle_closed"] = True
            finally:
                if process is not None:
                    try:
                        if process.poll() is None:
                            process.kill()
                        process.wait(timeout=5)
                        row["process_reaped"] = True
                    finally:
                        process._handle.Close()
                        row["process_handle_closed"] = True
                row["seconds"] = time.monotonic() - start
                records.append(row)
                if evidence is not None:
                    with (evidence / f"command-{number:02d}.json").open("x", encoding="utf-8", newline="\n") as stream:
                        json.dump(row, stream, ensure_ascii=False, indent=2)
                        stream.write("\n")
    assert output.stat().st_size <= 65536 and error.stat().st_size <= 65536
    stdout, stderr = output.read_bytes(), error.read_bytes()
    row["stdout"] = stdout.decode("utf-8", "replace")
    row["stderr"] = stderr.decode("utf-8", "replace")
    assert row["exit"] == 0, row
    return stdout.decode("ascii").strip()


@pytest.fixture(scope="module")
def actual_lossless_fixtures(tmp_path_factory, request):
    import imageio_ffmpeg

    root = tmp_path_factory.mktemp("v028-owned-audio")
    evidence = request.config.getoption("og_evidence_dir", default=None)
    folder = Path(evidence).parent / "audio-quality" if evidence is not None else None
    if folder is not None:
        folder.mkdir(exist_ok=True)
        (folder / "test-source.py").write_bytes(Path(__file__).read_bytes())
    binary_root = Path(imageio_ffmpeg.__file__).resolve().parent / "binaries"
    exe = Path(imageio_ffmpeg.get_ffmpeg_exe()).resolve()
    assert exe.is_file() and exe.parent == binary_root.resolve()
    records, fixtures = [], {}
    for rate, bits in ((44100, 16), (96000, 24)):
        pcm, expected = _deterministic_pcm(rate, bits)
        raw = _wave_bytes(rate=rate, bits=bits, frames=rate * 5, data=pcm)
        source = _write(root, raw, f"owned-{rate}-{bits}.wav")
        before = hashlib.sha256(raw).hexdigest()
        assert _owned_ffmpeg(str(exe), ["-i", str(source), "-map", "0:a:0", "-c:a", "pcm_s32le",
                                      "-f", "hash", "-hash", "sha256", "pipe:1"], root, records, folder) == expected
        outputs = []
        for compression in (0, 8):
            target = root / f"owned-{rate}-{bits}-c{compression}.flac"
            _owned_ffmpeg(str(exe), ["-n", "-i", str(source), "-map", "0:a:0", "-c:a", "flac",
                                     "-compression_level", str(compression), "-f", "flac", str(target)], root, records, folder)
            observed = _owned_ffmpeg(str(exe), ["-i", str(target), "-map", "0:a:0", "-c:a", "pcm_s32le",
                                               "-f", "hash", "-hash", "sha256", "pipe:1"], root, records, folder)
            assert observed == expected
            outputs.append(target)
        assert hashlib.sha256(source.read_bytes()).hexdigest() == before
        fixtures[(rate, bits)] = dict(source=source, outputs=outputs, expected_pcm_sha256=expected,
                                      source_file_sha256=before, source_bytes=len(raw))
    if folder is not None:
        metadata = dict(schema="omnigrab.v028.owned-audio-fixtures.v1", module=request.node.nodeid,
                        scope="Generated five-second PCM and local FLAC only; not provider or downloaded-song verification.",
                        ffmpeg_bytes=exe.stat().st_size, ffmpeg_sha256=hashlib.sha256(exe.read_bytes()).hexdigest(),
                        process_records=records, files=[dict(sample_rate=rate, bit_depth=bits,
                            source_bytes=value["source_bytes"], source_file_sha256=value["source_file_sha256"],
                            decoded_pcm_sha256=value["expected_pcm_sha256"],
                            flac_files=[dict(file_name=p.name, file_bytes=p.stat().st_size,
                                            file_sha256=hashlib.sha256(p.read_bytes()).hexdigest()) for p in value["outputs"]])
                            for (rate, bits), value in fixtures.items()])
        with (folder / "fixtures.json").open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(metadata, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    return fixtures


@pytest.mark.skipif(os.name != "nt", reason="The release audio fixture uses strict Windows Job containment")
@pytest.mark.parametrize("rate,bits", [(44100, 16), (96000, 24)])
def test_five_second_real_flac_preserves_pcm_and_native_parameters(actual_lossless_fixtures, rate, bits, og_tmp):
    fixture = actual_lossless_fixtures[(rate, bits)]
    ranks = []
    for index, path in enumerate(fixture["outputs"]):
        raw = path.read_bytes()
        copy = _write(og_tmp, raw, f"unlabelled-{index}.bin")
        quality = A.inspect_audio_file(copy)
        assert quality.codec == "flac" and quality.container == "flac"
        assert quality.lossless is True and quality.verified is True
        assert (quality.sample_rate, quality.bit_depth, quality.channels) == (rate, bits, 2)
        assert copy.read_bytes() == raw and hashlib.sha256(copy.read_bytes()).hexdigest() == hashlib.sha256(raw).hexdigest()
        ranks.append(A.quality_rank(quality))
    assert ranks[0] == ranks[1]


@pytest.mark.skipif(os.name != "nt", reason="The release audio fixture uses strict Windows Job containment")
@pytest.mark.parametrize("change", ["rate_zero", "bits_reserved", "metadata_length", "no_frame", "truncated_block"])
def test_real_flac_malformed_headers_never_verify(actual_lossless_fixtures, og_tmp, change):
    body = bytearray(actual_lossless_fixtures[(96000, 24)]["outputs"][0].read_bytes())
    if change == "rate_zero":
        value = int.from_bytes(body[18:26], "big") & ((1 << 44) - 1)
        body[18:26] = value.to_bytes(8, "big")
    elif change == "bits_reserved":
        value = int.from_bytes(body[18:26], "big") & ~(31 << 36)
        body[18:26] = value.to_bytes(8, "big")
    elif change == "metadata_length":
        body[5:8] = (33).to_bytes(3, "big")
    elif change == "no_frame":
        body = body[:42]
        body[4] |= 0x80
    else:
        body = body[:20]
    _unknown(A.inspect_audio_file(_write(og_tmp, bytes(body), "mutated.flac")))
