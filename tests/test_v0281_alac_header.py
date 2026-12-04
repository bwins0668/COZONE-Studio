"""ALAC parameter/layout facts, hostile containers and real local encodings."""
from dataclasses import FrozenInstanceError
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import time
import wave

import pytest

from cozone.core import audio_quality as A
from cozone.core import alac_quality as L


def box(kind, payload):
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


def full_table(kind, rows, width):
    return box(kind, b"\0" * 4 + struct.pack(">I", len(rows))
               + b"".join(struct.pack(">" + "I" * width, *row) for row in rows))


def _movie(offset, *, rate=48000, depth=24, channels=2, samples=5000, sizes=(5, 6), co64=False,
           extra_stbl=b"", extra_moov=b"", dref=None, cookie=None, edit=True,
           track_metadata=b"", metadata_first=False, extended_sample_entry=False):
    rounded = (samples * 1000 + rate - 1) // rate
    mvhd = bytearray(100)
    struct.pack_into(">II", mvhd, 12, 1000, rounded)
    tkhd = bytearray(84)
    tkhd[3] = 3
    struct.pack_into(">I", tkhd, 12, 1)
    struct.pack_into(">I", tkhd, 20, rounded)
    mdhd = bytearray(24)
    struct.pack_into(">II", mdhd, 12, rate, samples)
    handler = box(b"hdlr", b"\0" * 8 + b"soun" + b"\0" * 12)
    if cookie is None:
        cookie = struct.pack(">IBBBBBBHIII", 4096, 0, depth, 40, 10, 14, channels, 255, 0, 0, rate)
    audio = (b"\0" * 6 + b"\0\1" + b"\0" * 8 + struct.pack(">HH", channels, depth)
             + b"\0" * 4 + struct.pack(">I", (rate & 65535) << 16) + box(b"alac", b"\0" * 4 + cookie))
    sample_entry = (struct.pack(">I4sQ", 1, b"alac", len(audio) + 16) + audio if extended_sample_entry
                    else box(b"alac", audio))
    stsd = box(b"stsd", b"\0\0\0\0\0\0\0\1" + sample_entry)
    stts = full_table(b"stts", [(1, 4096), (1, samples - 4096)], 2)
    stsc = full_table(b"stsc", [(1, len(sizes), 1)], 3)
    stsz = box(b"stsz", b"\0" * 8 + struct.pack(">I", len(sizes))
               + b"".join(struct.pack(">I", size) for size in sizes))
    offsets = (box(b"co64", b"\0\0\0\0\0\0\0\1" + struct.pack(">Q", offset)) if co64
               else full_table(b"stco", [(offset,)], 1))
    stbl = box(b"stbl", stsd + stts + stsc + stsz + offsets + extra_stbl)
    if dref is None:
        dref = b"\0\0\0\0\0\0\0\1" + box(b"url ", b"\0\0\0\1")
    minf = box(b"minf", box(b"smhd", b"\0" * 8) + box(b"dinf", box(b"dref", dref)) + stbl)
    mdia = box(b"mdia", box(b"mdhd", mdhd) + handler + minf)
    edits = box(b"edts", box(b"elst", b"\0\0\0\0\0\0\0\1"
                            + struct.pack(">IiHH", rounded, 0, 1, 0))) if edit else b""
    controls = box(b"tkhd", tkhd) + edits + mdia
    track = track_metadata + controls if metadata_first else controls + track_metadata
    return box(b"moov", box(b"mvhd", mvhd) + box(b"trak", track) + extra_moov)


def container(*, faststart=False, extended_mdat=False, **kwargs):
    ftyp = box(b"ftyp", b"M4A \0\0\0\0isom")
    payload = b"12345abcdef"
    header = 16 if extended_mdat else 8
    mdat = (struct.pack(">I4sQ", 1, b"mdat", len(payload) + 16) if extended_mdat
            else struct.pack(">I4s", len(payload) + 8, b"mdat")) + payload
    if faststart:
        size = len(_movie(0, **kwargs))
        return ftyp + _movie(len(ftyp) + size + header, **kwargs) + mdat
    return ftyp + mdat + _movie(len(ftyp) + header, **kwargs)


def parse(raw, *, budget=A.MAX_HEADER_BYTES, cancel=None):
    return L.read_alac_header(A._Reader(io.BytesIO(raw), len(raw), budget, cancel))


def changed(raw, kind, relative, value):
    raw = bytearray(raw)
    start = raw.index(kind) + 4 + relative
    raw[start:start + len(value)] = value
    return bytes(raw)


@pytest.mark.parametrize("faststart,extended_mdat,co64", [(False, False, False), (True, False, False),
                                                        (False, True, False), (True, True, True)])
def test_complete_layout_uses_integer_sample_timing(faststart, extended_mdat, co64):
    header = parse(container(faststart=faststart, extended_mdat=extended_mdat, co64=co64))
    assert header == L.AlacHeader(48000, 24, 2, 5000, 4096, 2)
    assert header.total_samples != header.packet_count * header.frame_length
    with pytest.raises(FrozenInstanceError):
        header.channels = 1


@pytest.mark.parametrize("depth", [16, 20, 24, 32])
def test_apple_supported_depths_are_header_facts_not_full_decode(depth):
    assert parse(container(depth=depth)).bit_depth == depth


def test_identity_edit_ceil_and_absent_edit_both_keep_complete_samples():
    assert parse(container()).total_samples == parse(container(edit=False)).total_samples == 5000


@pytest.mark.parametrize("max_run", [0, 255])
def test_unused_max_run_accepts_apple_default_and_actual_ffmpeg_value(max_run):
    cookie = struct.pack(">IBBBBBBHIII", 4096, 0, 24, 40, 10, 14, 2, max_run, 0, 0, 48000)
    assert parse(container(cookie=cookie)).total_samples == 5000


def test_legacy_outer_rate_and_depth_do_not_replace_magic_cookie_parameters():
    raw = container(rate=96000)
    raw = changed(raw, b"alac", 18, struct.pack(">H", 16))
    header = parse(raw)
    assert header.sample_rate == 96000 and header.bit_depth == 24


@pytest.mark.parametrize("kind,offset,value", [
    (b"stts", 8, struct.pack(">I", 2)),
    (b"stts", 12, struct.pack(">I", 0)),
    (b"stts", 12, struct.pack(">I", 65537)),
    (b"stsz", 4, struct.pack(">I", 1)),
    (b"stsz", 8, struct.pack(">I", L.MAX_PACKETS + 1)),
    (b"stsz", 12, struct.pack(">I", 0)),
    (b"stsc", 8, struct.pack(">I", 2)),
    (b"stsc", 12, struct.pack(">I", 3)),
    (b"stsc", 16, struct.pack(">I", 2)),
    (b"stco", 8, struct.pack(">I", 0)),
    (b"stco", 8, struct.pack(">I", 2000000000)),
    (b"mdhd", 12, struct.pack(">I", 44100)),
    (b"mdhd", 16, struct.pack(">I", 5001)),
    (b"elst", 12, struct.pack(">i", 1)),
    (b"elst", 16, struct.pack(">HH", 2, 0)),
])
def test_inconsistent_or_external_sample_tables_and_edits_are_rejected(kind, offset, value):
    with pytest.raises(L.AlacFormatError):
        parse(changed(container(), kind, offset, value))


@pytest.mark.parametrize("kind", [b"url ", b"urn ", b"alis"])
def test_external_data_references_are_not_followed(kind):
    dref = b"\0\0\0\0\0\0\0\1" + box(kind, b"\0\0\0\0file:///private/audio")
    with pytest.raises(L.AlacFormatError):
        parse(container(dref=dref))


def test_sample_entry_uses_the_native_demuxers_standard_size_field():
    with pytest.raises(L.AlacFormatError):
        parse(container(extended_sample_entry=True))


def test_data_reference_entry_uses_the_native_demuxers_standard_size_field():
    dref = b"\0\0\0\0\0\0\0\1" + struct.pack(">I4sQ", 1, b"url ", 20) + b"\0\0\0\1"
    with pytest.raises(L.AlacFormatError):
        parse(container(dref=dref))


@pytest.mark.parametrize("extra", [box(b"mvex", b""), box(b"cmov", b""), box(b"trak", b""),
                                  box(b"sinf", b""), box(b"udta", box(b"stts", b"\0" * 8)),
                                  box(b"udta", box(b"meta", b"\0" * 4 + box(b"alac", b"\0" * 28)))])
def test_hidden_control_or_encryption_boxes_are_rejected(extra):
    with pytest.raises(L.AlacFormatError):
        parse(container(extra_moov=extra))


@pytest.mark.parametrize("extra", [full_table(b"stts", [(2, 2500)], 2), box(b"senc", b""),
                                  full_table(b"co64", [(1, 2)], 2), box(b"ctts", b"\0" * 8)])
def test_duplicate_unknown_or_fragmented_tables_do_not_verify(extra):
    with pytest.raises(L.AlacFormatError):
        parse(container(extra_stbl=extra))


def metadata(*, handler_first=True, extended_handler=False, cover=False):
    payload = b"\0" * 8 + b"mdir" + b"\0" * 12
    handler = (struct.pack(">I4sQ", 1, b"hdlr", len(payload) + 16) + payload if extended_handler
               else box(b"hdlr", payload))
    fake_handler = box(b"hdlr", b"\0" * 8 + b"soun" + b"\0" * 12)
    # Text data is opaque to our metadata tree; a demuxer must not start its
    # control-box walk at a later byte pattern inside this value.
    value = (box(b"data", b"\0\0\0\x0d\0\0\0\0\xff\xd8\xff\xd9") if cover else
             box(b"data", b"\0\0\0\1\0\0\0\0" + fake_handler + box(b"stts", b"\0" * 8)))
    tags = box(b"ilst", box(b"covr" if cover else b"\xa9nam", value))
    return box(b"udta", box(b"meta", b"\0" * 4 + (handler + tags if handler_first else tags + handler)))


def test_metadata_handler_precedes_opaque_values_without_scanning_inside_them():
    assert parse(container(extra_moov=metadata())).total_samples == 5000
    with pytest.raises(L.AlacFormatError):
        parse(container(extra_moov=metadata(handler_first=False)))


def test_metadata_uses_an_unambiguous_standard_handler_header():
    with pytest.raises(L.AlacFormatError):
        parse(container(extra_moov=metadata(extended_handler=True)))


def test_track_metadata_is_after_the_complete_track_control_tree():
    assert parse(container(track_metadata=metadata())).total_samples == 5000
    with pytest.raises(L.AlacFormatError):
        parse(container(track_metadata=metadata(), metadata_first=True))


def test_track_cover_metadata_cannot_create_an_ambiguous_native_stream():
    with pytest.raises(L.AlacFormatError):
        parse(container(track_metadata=metadata(cover=True)))


def test_movie_cover_metadata_remains_outside_the_single_audio_track():
    assert parse(container(extra_moov=metadata(cover=True))).total_samples == 5000


@pytest.mark.parametrize("field,value", [(0, 0), (0, 65537), (4, 1), (5, 8), (6, 0), (9, 0)])
def test_magic_cookie_requires_supported_parameters(field, value):
    cookie = bytearray(struct.pack(">IBBBBBBHIII", 4096, 0, 24, 40, 10, 14, 2, 255, 0, 0, 48000))
    if field == 0:
        struct.pack_into(">I", cookie, 0, value)
    else:
        cookie[field] = value
    with pytest.raises(L.AlacFormatError):
        parse(container(cookie=cookie))


@pytest.mark.parametrize("trim", [1, 7, 8, 30])
def test_truncated_complete_files_do_not_verify(trim):
    with pytest.raises((L.AlacFormatError, ValueError)):
        parse(container()[:-trim])


def test_aac_sample_entry_and_renamed_m4a_are_not_alac():
    with pytest.raises(L.AlacFormatError):
        parse(container().replace(b"alac", b"mp4a", 1))


def test_reader_budget_and_cancellation_propagate_before_unbounded_work():
    with pytest.raises(ValueError):
        parse(container(), budget=32)
    from cozone.core.events import StopRequested
    with pytest.raises(StopRequested):
        parse(container(), cancel=lambda: True)


def _native(exe, args, root, records, evidence):
    from cozone.core.resource_browser import _OwnedJob
    from cozone.core.resource_parse import _resume
    environment = {key: value for key, value in os.environ.items()
                   if key.upper() not in {"FFREPORT", "IMAGEIO_FFMPEG_EXE"}}
    number = len(records)
    stdout, stderr = evidence / f"ffmpeg-{number}.stdout.raw", evidence / f"ffmpeg-{number}.stderr.raw"
    argv = [str(exe), "-hide_banner", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe", *args]
    row, process, job = {"argv": argv, "timeout": 30}, None, _OwnedJob()
    started = time.monotonic()
    try:
        with stdout.open("xb") as output, stderr.open("xb") as error:
            process = subprocess.Popen(argv, cwd=root, env=environment, stdin=subprocess.DEVNULL,
                                       stdout=output, stderr=error,
                                       creationflags=subprocess.CREATE_NO_WINDOW | 0x4)
            row["pid"] = process.pid
            job.assign(process)
            row["assigned_before_resume"] = True
            _resume(process)
            row["exit"] = process.wait(timeout=30)
    finally:
        try:
            job.drain()
            row["active_final"] = job.active()
        finally:
            job.close()
            row["job_closed"] = True
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
                process._handle.Close()
                row["process_reaped_and_closed"] = True
            row["seconds"] = time.monotonic() - started
            records.append(row)
    assert row["exit"] == 0 and row["active_final"] == 0
    assert stdout.stat().st_size < 65536 and stderr.read_bytes() == b""
    return stdout.read_bytes().decode("ascii").strip()


@pytest.fixture(scope="module")
def actual_alac_files(tmp_path_factory, request):
    import imageio_ffmpeg
    root = tmp_path_factory.mktemp("alac-encoding")
    ledger = request.config.getoption("og_evidence_dir", default=None)
    evidence = Path(ledger).parent / "alac-header" if ledger else root / "evidence"
    evidence.mkdir(exist_ok=False)
    exe = Path(imageio_ffmpeg.__file__).resolve().parent / "binaries/ffmpeg-win-x86_64-v7.1.exe"
    assert exe.is_file() and hashlib.sha256(exe.read_bytes()).hexdigest() == (
        "2ce797a0f88d7f067180338fb227f7b1928ea727bd9a4d7a1d022f7c52af71a3")
    fixtures, records = {}, []
    for rate, bits, channels in ((44100, 16, 2), (96000, 24, 2), (192000, 24, 1)):
        samples = rate // 10 + 13
        raw, decoded = bytearray(), hashlib.sha256()
        for index in range(samples):
            for channel in range(channels):
                number = ((index * 65713 + channel * 315827) % (1 << bits)) - (1 << (bits - 1))
                raw.extend(number.to_bytes(bits // 8, "little", signed=True))
                decoded.update(struct.pack("<i", number << (32 - bits)))
        source, encoded = root / f"input-{rate}-{bits}.wav", evidence / f"owned-{rate}-{bits}.m4a"
        with wave.open(str(source), "wb") as output:
            output.setparams((channels, bits // 8, rate, samples, "NONE", "not compressed"))
            output.writeframes(raw)
        _native(exe, ["-n", "-i", str(source), "-map", "0:a:0", "-c:a", "alac", "-f", "ipod", str(encoded)],
                root, records, evidence)
        expected = "SHA256=" + decoded.hexdigest()
        actual = _native(exe, ["-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0", "-i", str(encoded),
                              "-map", "0:a:0", "-c:a", "pcm_s32le", "-f", "hash", "-hash", "sha256", "pipe:1"],
                         root, records, evidence)
        assert actual == expected
        fixtures[(rate, bits)] = {"path": encoded, "rate": rate, "bits": bits, "channels": channels,
                                  "samples": samples, "pcm_sha256": decoded.hexdigest(),
                                  "bytes": encoded.stat().st_size,
                                  "sha256": hashlib.sha256(encoded.read_bytes()).hexdigest()}
    metadata = {"scope": "Locally encoded known PCM and complete native hash decode; "
                         "not source download or publication",
                "ffmpeg": str(exe), "records": records,
                "files": [{**value, "path": str(value["path"])} for value in fixtures.values()]}
    (evidence / "native-fixtures.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
                                                  encoding="utf-8")
    return fixtures


@pytest.mark.skipif(os.name != "nt", reason="The native fixture requires strict Windows Job containment")
@pytest.mark.parametrize("rate,bits", [(44100, 16), (96000, 24), (192000, 24)])
def test_real_alac_header_matches_known_pcm_and_complete_native_decode(actual_alac_files, rate, bits):
    fixture = actual_alac_files[(rate, bits)]
    with fixture["path"].open("rb") as stream:
        header = L.read_alac_header(A._Reader(stream, fixture["bytes"], A.MAX_HEADER_BYTES, None))
    assert (header.sample_rate, header.bit_depth, header.channels, header.total_samples) == (
        rate, bits, fixture["channels"], fixture["samples"])
    assert hashlib.sha256(fixture["path"].read_bytes()).hexdigest() == fixture["sha256"]
