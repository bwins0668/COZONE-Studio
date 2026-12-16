"""Unit and FFmpeg integration tests for Native DoP v1.1 & DSD Stream Parser/Packer (M02)."""
from __future__ import annotations

import os
from pathlib import Path
import struct
import subprocess
import threading
import time

import pytest

from cozone.core.hifi_dop_packer import (
    BIT_REVERSE_LUT,
    DOP_MARKER_0,
    DOP_MARKER_1,
    DSD_SILENCE_BYTE,
    DsdStreamInfo,
    build_dsd_to_pcm_ffmpeg_args,
    inspect_dsd_source,
    iter_dop_frames_from_file,
    pack_dsd_to_dop24_le,
)


def _make_dsf_bytes(
    *,
    sample_rate: int = 2_822_400,
    channels: int = 2,
    bits_per_sample: int = 1,
    block_size: int = 4096,
    left_data: bytes | None = None,
    right_data: bytes | None = None,
    sample_count: int | None = None,
    trailing_id3: bytes = b"",
) -> bytes:
    """Build a spec-compliant Sony `.dsf` binary buffer."""
    if left_data is None:
        left_data = bytes([0x69] * block_size)
    if channels == 2:
        if right_data is None:
            right_data = bytes([0x69] * len(left_data))
        assert len(left_data) == len(right_data)
        per_ch_len = len(left_data)
    else:
        per_ch_len = len(left_data)

    num_blocks = (per_ch_len + block_size - 1) // block_size
    padded_per_ch = num_blocks * block_size
    pad_tail = padded_per_ch - per_ch_len

    payload = bytearray()
    if channels == 2:
        l_pad = left_data + bytes(pad_tail)
        r_pad = right_data + bytes(pad_tail)
        for idx in range(num_blocks):
            start = idx * block_size
            end = start + block_size
            payload.extend(l_pad[start:end])
            payload.extend(r_pad[start:end])
    else:
        ch_pad = left_data + bytes(pad_tail)
        for idx in range(num_blocks):
            start = idx * block_size
            end = start + block_size
            for _ in range(channels):
                payload.extend(ch_pad[start:end])

    actual_samples = (per_ch_len * 8) if sample_count is None else sample_count
    channel_type = {1: 1, 2: 2, 3: 3, 4: 4, 5: 6, 6: 7}.get(channels, 2)

    data_chunk = b"data" + struct.pack("<Q", 12 + len(payload)) + bytes(payload)
    fmt_chunk = b"fmt " + struct.pack(
        "<QIIIIIIQII",
        52,
        1,
        0,
        channel_type,
        channels,
        sample_rate,
        bits_per_sample,
        actual_samples,
        block_size,
        0,
    )
    meta_offset = (28 + len(fmt_chunk) + len(data_chunk)) if trailing_id3 else 0
    total_size = 28 + len(fmt_chunk) + len(data_chunk) + len(trailing_id3)
    dsd_chunk = b"DSD " + struct.pack("<QQQ", 28, total_size, meta_offset)
    return dsd_chunk + fmt_chunk + data_chunk + trailing_id3


def _make_dff_bytes(
    *,
    sample_rate: int = 2_822_400,
    channels: int = 2,
    compression: bytes | None = b"DSD ",
    left_data: bytes | None = None,
    right_data: bytes | None = None,
    dst_frames: int = 150,
    dst_frame_rate: int = 75,
    include_frte: bool = True,
    dst_payload: bytes = b"\xAA\xBB\xCC\xDD" * 16,
) -> bytes:
    """Build a spec-compliant Philips `.dff` (DSDIFF v1.5) binary buffer."""
    fver = b"FVER" + struct.pack(">QI", 4, 0x01050000)
    fs_ck = b"FS  " + struct.pack(">QI", 4, sample_rate)

    ch_ids = [b"SLFT", b"SRGT", b"C   ", b"LFE ", b"LS  ", b"RS  "][:channels]
    chnl_body = struct.pack(">H", channels) + b"".join(ch_ids)
    chnl_ck = b"CHNL" + struct.pack(">Q", len(chnl_body)) + chnl_body

    prop_parts = [b"SND ", fs_ck, chnl_ck]
    if compression is not None:
        desc = b"not compressed" if compression == b"DSD " else b"DST Encoded"
        cmpr_body = compression + bytes((len(desc),)) + desc
        cmpr_pad = b"\x00" if (len(cmpr_body) & 1) else b""
        prop_parts.append(b"CMPR" + struct.pack(">Q", len(cmpr_body)) + cmpr_body + cmpr_pad)

    prop_body = b"".join(prop_parts)
    prop_pad = b"\x00" if (len(prop_body) & 1) else b""
    prop_ck = b"PROP" + struct.pack(">Q", len(prop_body)) + prop_body + prop_pad

    if compression == b"DST ":
        dst_inner = bytearray()
        if include_frte:
            dst_inner.extend(b"FRTE" + struct.pack(">QIH", 6, dst_frames, dst_frame_rate))
        dstf = b"DSTF" + struct.pack(">Q", len(dst_payload)) + dst_payload
        dst_inner.extend(dstf)
        if len(dst_payload) & 1:
            dst_inner.append(0)
        audio_ck = b"DST " + struct.pack(">Q", len(dst_inner)) + bytes(dst_inner)
    else:
        if left_data is None:
            left_data = bytes([0x69] * 256)
        if channels == 2:
            if right_data is None:
                right_data = bytes([0x69] * len(left_data))
            assert len(left_data) == len(right_data)
            interleaved = bytearray(len(left_data) * 2)
            interleaved[0::2] = left_data
            interleaved[1::2] = right_data
            audio_body = bytes(interleaved)
        else:
            audio_body = left_data * channels
        audio_pad = b"\x00" if (len(audio_body) & 1) else b""
        audio_ck = b"DSD " + struct.pack(">Q", len(audio_body)) + audio_body + audio_pad

    frm8_body = b"DSD " + fver + prop_ck + audio_ck
    return b"FRM8" + struct.pack(">Q", len(frm8_body)) + frm8_body


def _unpack_dop_stream(packed: bytes, *, container_32bit: bool) -> tuple[list[int], list[int], bytes, bytes]:
    """Helper to verify DoP frames: returns (l_markers, r_markers, l_msb_dsd, r_msb_dsd)."""
    stride = 8 if container_32bit else 6
    assert len(packed) % stride == 0
    l_markers: list[int] = []
    r_markers: list[int] = []
    l_dsd = bytearray()
    r_dsd = bytearray()
    for off in range(0, len(packed), stride):
        frame = packed[off : off + stride]
        if container_32bit:
            assert frame[0] == 0x00 and frame[4] == 0x00
            l_lo, l_hi, l_m = frame[1], frame[2], frame[3]
            r_lo, r_hi, r_m = frame[5], frame[6], frame[7]
        else:
            l_lo, l_hi, l_m = frame[0], frame[1], frame[2]
            r_lo, r_hi, r_m = frame[3], frame[4], frame[5]
        l_markers.append(l_m)
        r_markers.append(r_m)
        l_dsd.extend((l_hi, l_lo))
        r_dsd.extend((r_hi, r_lo))
    return l_markers, r_markers, bytes(l_dsd), bytes(r_dsd)


def test_dsd_stream_info_dataclass_and_native_dop_property():
    info = DsdStreamInfo(
        "DSF",
        "DSD64",
        2_822_400,
        176_400,
        2,
        2_822_400,
        1.0,
        True,
        92,
        705_600,
    )
    assert info.block_size_per_channel == 0
    assert info.is_compressed is False
    assert info.supports_native_dop is True

    dst_info = DsdStreamInfo(
        format_name="DFF-DST",
        dsd_rate_label="DSD64",
        bit_rate_hz=2_822_400,
        dop_pcm_rate_hz=176_400,
        channels=2,
        total_samples=2_822_400,
        duration_s=1.0,
        lsb_first=False,
        data_offset=120,
        data_size=300_000,
        block_size_per_channel=0,
        is_compressed=True,
        compression="DST",
    )
    assert dst_info.supports_native_dop is False


def test_bit_reverse_lut_256_entries_and_involution():
    assert len(BIT_REVERSE_LUT) == 256
    assert BIT_REVERSE_LUT[0x00] == 0x00
    assert BIT_REVERSE_LUT[0xFF] == 0xFF
    assert BIT_REVERSE_LUT[0x01] == 0x80
    assert BIT_REVERSE_LUT[0x80] == 0x01
    assert BIT_REVERSE_LUT[0x12] == 0x48
    assert BIT_REVERSE_LUT[0x69] == 0x96
    assert BIT_REVERSE_LUT[0xA5] == 0xA5
    for val in range(256):
        assert BIT_REVERSE_LUT[BIT_REVERSE_LUT[val]] == val


def test_inspect_dsf_dsd64_lsb_first_file_and_header_bytes(tmp_path: Path):
    raw = _make_dsf_bytes(sample_rate=2_822_400, bits_per_sample=1, block_size=4096)
    dsf_file = tmp_path / "sample_dsd64.dsf"
    dsf_file.write_bytes(raw)

    for source in (dsf_file, str(dsf_file), raw, raw[:92], bytearray(raw[:92])):
        info = inspect_dsd_source(source)
        assert info is not None
        assert info.format_name == "DSF"
        assert info.dsd_rate_label == "DSD64"
        assert info.bit_rate_hz == 2_822_400
        assert info.dop_pcm_rate_hz == 176_400
        assert info.channels == 2
        assert info.total_samples == 4096 * 8
        assert info.duration_s == pytest.approx((4096 * 8) / 2_822_400)
        assert info.lsb_first is True
        assert info.data_offset == 92
        assert info.data_size == 4096 * 2
        assert info.block_size_per_channel == 4096
        assert info.is_compressed is False


@pytest.mark.parametrize(
    ("bit_rate", "expected_label", "expected_dop_rate", "bits_per_sample", "expected_lsb"),
    [
        (5_644_800, "DSD128", 352_800, 1, True),
        (11_289_600, "DSD256", 705_600, 1, True),
        (22_579_200, "DSD512", 1_411_200, 8, False),
    ],
)
def test_inspect_dsf_high_rates_msb_and_trailing_id3(
    tmp_path: Path,
    bit_rate: int,
    expected_label: str,
    expected_dop_rate: int,
    bits_per_sample: int,
    expected_lsb: bool,
):
    id3_tag = b"ID3\x03\x00\x00\x00\x00\x00\x0a" + b"0123456789"
    raw = _make_dsf_bytes(
        sample_rate=bit_rate,
        bits_per_sample=bits_per_sample,
        block_size=1024,
        left_data=bytes(range(256)) * 4,
        right_data=bytes(range(255, -1, -1)) * 4,
        trailing_id3=id3_tag,
    )
    path = tmp_path / f"{expected_label.lower()}.dsf"
    path.write_bytes(raw)

    info = inspect_dsd_source(path)
    assert info is not None
    assert info.dsd_rate_label == expected_label
    assert info.bit_rate_hz == bit_rate
    assert info.dop_pcm_rate_hz == expected_dop_rate
    assert info.lsb_first is expected_lsb
    assert info.block_size_per_channel == 1024
    assert info.data_size == 2048


@pytest.mark.parametrize(
    ("bit_rate", "expected_label", "expected_dop_rate"),
    [
        (2_822_400, "DSD64", 176_400),
        (5_644_800, "DSD128", 352_800),
    ],
)
def test_inspect_dff_uncompressed_msb_first_file_and_header(
    tmp_path: Path, bit_rate: int, expected_label: str, expected_dop_rate: int
):
    left = bytes(range(128)) * 4  # 512 bytes
    right = bytes(range(128, 256)) * 4
    raw = _make_dff_bytes(sample_rate=bit_rate, compression=b"DSD ", left_data=left, right_data=right)
    dff_file = tmp_path / f"sample_{expected_label.lower()}.dff"
    dff_file.write_bytes(raw)

    # Full file inspection
    info = inspect_dsd_source(dff_file)
    assert info is not None
    assert info.format_name == "DFF"
    assert info.dsd_rate_label == expected_label
    assert info.bit_rate_hz == bit_rate
    assert info.dop_pcm_rate_hz == expected_dop_rate
    assert info.channels == 2
    assert info.lsb_first is False
    assert info.block_size_per_channel == 0
    assert info.data_size == 1024
    assert info.total_samples == 512 * 8
    assert info.duration_s == pytest.approx((512 * 8) / bit_rate)
    assert info.is_compressed is False

    # Header-only buffer inspection (up through the 12-byte DSD chunk header, zero payload)
    header_only = raw[: info.data_offset]
    info_hdr = inspect_dsd_source(header_only)
    assert info_hdr == info


def test_inspect_dff_without_optional_cmpr_chunk_defaults_to_uncompressed():
    raw = _make_dff_bytes(sample_rate=2_822_400, compression=None)
    info = inspect_dsd_source(raw)
    assert info is not None
    assert info.format_name == "DFF"
    assert info.is_compressed is False
    assert info.compression == "DSD"


def test_inspect_dff_dst_compressed_with_and_without_frte(tmp_path: Path):
    raw_frte = _make_dff_bytes(
        sample_rate=5_644_800,
        compression=b"DST ",
        dst_frames=150,
        dst_frame_rate=75,
        include_frte=True,
    )
    dst_file = tmp_path / "compressed_dsd128.dff"
    dst_file.write_bytes(raw_frte)

    info = inspect_dsd_source(dst_file)
    assert info is not None
    assert info.format_name == "DFF-DST"
    assert info.dsd_rate_label == "DSD128"
    assert info.bit_rate_hz == 5_644_800
    assert info.dop_pcm_rate_hz == 352_800
    assert info.lsb_first is False
    assert info.is_compressed is True
    assert info.compression == "DST"
    assert info.supports_native_dop is False
    assert info.duration_s == pytest.approx(2.0)
    assert info.total_samples == 5_644_800 * 2

    raw_no_frte = _make_dff_bytes(
        sample_rate=2_822_400,
        compression=b"DST ",
        include_frte=False,
    )
    info_no_frte = inspect_dsd_source(raw_no_frte)
    assert info_no_frte is not None
    assert info_no_frte.format_name == "DFF-DST"
    assert info_no_frte.is_compressed is True
    assert info_no_frte.total_samples == 0
    assert info_no_frte.duration_s == 0.0


def test_inspect_dsd_rejects_malformed_truncated_and_non_dsd(tmp_path: Path):
    valid_dsf = _make_dsf_bytes(block_size=256)
    valid_dff = _make_dff_bytes()

    # Non-DSD / wrong types / missing paths / directory
    for bad in (
        b"",
        b"fLaC" + b"\x00" * 100,
        b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64,
        b"DSD ",
        b"FRM8" + b"\x00" * 20,
        valid_dsf[:40],
        valid_dsf[:91],
        valid_dff[:30],
        None,
        12345,
        "",
        "nonexistent_file_m02.dsf",
        "bad\x00path.dsf",
        tmp_path,
    ):
        assert inspect_dsd_source(bad) is None  # type: ignore[arg-type]

    # Truncated DSF file on disk (header claims full payload, file stops early)
    trunc_dsf = tmp_path / "trunc.dsf"
    trunc_dsf.write_bytes(valid_dsf[:120])
    assert inspect_dsd_source(trunc_dsf) is None

    # Truncated DFF file on disk
    trunc_dff = tmp_path / "trunc.dff"
    trunc_dff.write_bytes(valid_dff[:-10])
    assert inspect_dsd_source(trunc_dff) is None

    # Bad DSF bits_per_sample (16 is invalid)
    bad_bps = bytearray(valid_dsf)
    struct.pack_into("<I", bad_bps, 28 + 32, 16)
    assert inspect_dsd_source(bytes(bad_bps)) is None

    # Bad DSF sample rate (44100 is PCM, not DSD)
    bad_rate = bytearray(valid_dsf)
    struct.pack_into("<I", bad_rate, 28 + 28, 44_100)
    assert inspect_dsd_source(bytes(bad_rate)) is None

    # Crafted absurd chunk size (OOM protection)
    oom_dsf = bytearray(valid_dsf)
    struct.pack_into("<Q", oom_dsf, 28 + 4, 0xFFFFFFFFFFFFFFFF)
    assert inspect_dsd_source(bytes(oom_dsf)) is None

    oom_dff = b"FRM8" + struct.pack(">Q", 0xFFFFFFFFFFFFFFFF) + b"DSD " + b"\x00" * 64
    assert inspect_dsd_source(oom_dff) is None

    # DFF with unknown compression type
    bad_cmpr_dff = valid_dff.replace(b"CMPR\x00\x00\x00\x00\x00\x00\x00\x13DSD ", b"CMPR\x00\x00\x00\x00\x00\x00\x00\x13MP3 ")
    assert bad_cmpr_dff != valid_dff
    assert inspect_dsd_source(bad_cmpr_dff) is None

    # DFF with mismatched CMPR (DST) vs audio chunk (DSD)
    mismatch_dff = valid_dff.replace(b"CMPR\x00\x00\x00\x00\x00\x00\x00\x13DSD ", b"CMPR\x00\x00\x00\x00\x00\x00\x00\x13DST ")
    assert inspect_dsd_source(mismatch_dff) is None

    # DFF chunk flood (> _MAX_CHUNKS dummy chunks)
    flood_chunks = (b"JUNK" + struct.pack(">Q", 0)) * 300
    flood_body = b"DSD " + flood_chunks
    flood_dff = b"FRM8" + struct.pack(">Q", len(flood_body)) + flood_body
    assert inspect_dsd_source(flood_dff) is None


def test_pack_dsd_to_dop24_le_32bit_container_msb_first_exact_bytes():
    left = bytes([0x12, 0x34, 0x56, 0x78, 0x9A, 0xBC])
    right = bytes([0xAB, 0xCD, 0xEF, 0x01, 0x23, 0x45])

    packed, next_toggle = pack_dsd_to_dop24_le(
        left, right, lsb_first=False, marker_toggle=False, container_32bit=True
    )
    assert next_toggle is True  # 3 frames (odd) flips toggle from False -> True
    assert packed == bytes(
        [
            # Frame 0 (marker = 0x05): [0x00, dsd_lo, dsd_hi, marker]
            0x00, 0x34, 0x12, DOP_MARKER_0,
            0x00, 0xCD, 0xAB, DOP_MARKER_0,
            # Frame 1 (marker = 0xFA)
            0x00, 0x78, 0x56, DOP_MARKER_1,
            0x00, 0x01, 0xEF, DOP_MARKER_1,
            # Frame 2 (marker = 0x05)
            0x00, 0xBC, 0x9A, DOP_MARKER_0,
            0x00, 0x45, 0x23, DOP_MARKER_0,
        ]
    )

    # Continuing with next_toggle=True must start on 0xFA
    packed2, next_toggle2 = pack_dsd_to_dop24_le(
        bytes([0x11, 0x22]),
        bytes([0x33, 0x44]),
        lsb_first=False,
        marker_toggle=next_toggle,
        container_32bit=True,
    )
    assert next_toggle2 is False
    assert packed2 == bytes(
        [
            0x00, 0x22, 0x11, DOP_MARKER_1,
            0x00, 0x44, 0x33, DOP_MARKER_1,
        ]
    )


def test_pack_dsd_to_dop24_le_24bit_packed_layout_exact_bytes():
    left = bytes([0x12, 0x34, 0x56, 0x78])
    right = bytes([0xAB, 0xCD, 0xEF, 0x01])

    packed, next_toggle = pack_dsd_to_dop24_le(
        left, right, lsb_first=False, marker_toggle=True, container_32bit=False
    )
    assert next_toggle is True  # 2 frames (even) preserves toggle True -> True
    assert packed == bytes(
        [
            # Frame 0 (marker_toggle=True -> 0xFA): [dsd_lo, dsd_hi, marker]
            0x34, 0x12, DOP_MARKER_1,
            0xCD, 0xAB, DOP_MARKER_1,
            # Frame 1 (marker = 0x05)
            0x78, 0x56, DOP_MARKER_0,
            0x01, 0xEF, DOP_MARKER_0,
        ]
    )


def test_pack_dsd_to_dop24_le_lsb_first_bit_reversal_per_dop_v11():
    # In LSB-first DSF:
    # byte 0 = 0x01 (bit 0 = earliest DSD bit = 1) -> reversed = 0x80 (bit 7 = MSB) -> dsd_hi
    # byte 1 = 0x80 (bit 7 = last DSD bit = 1)     -> reversed = 0x01 (bit 0 = LSB) -> dsd_lo
    left = bytes([0x01, 0x80, 0x12, 0x34])
    right = bytes([0x03, 0xF0, 0x69, 0xA5])

    packed, next_toggle = pack_dsd_to_dop24_le(
        left, right, lsb_first=True, marker_toggle=False, container_32bit=True
    )
    assert next_toggle is False
    assert packed == bytes(
        [
            # Frame 0 (0x05)
            0x00, BIT_REVERSE_LUT[0x80], BIT_REVERSE_LUT[0x01], DOP_MARKER_0,
            0x00, BIT_REVERSE_LUT[0xF0], BIT_REVERSE_LUT[0x03], DOP_MARKER_0,
            # Frame 1 (0xFA)
            0x00, BIT_REVERSE_LUT[0x34], BIT_REVERSE_LUT[0x12], DOP_MARKER_1,
            0x00, BIT_REVERSE_LUT[0xA5], BIT_REVERSE_LUT[0x69], DOP_MARKER_1,
        ]
    )
    # Verify exact 24-bit integer for Left Frame 0: marker=0x05, hi=0x80, lo=0x01 -> 0x058001
    sample_u32 = struct.unpack_from("<I", packed, 0)[0]
    assert (sample_u32 >> 8) == 0x058001


def test_pack_dsd_to_dop24_le_edge_cases_empty_odd_memoryview_and_errors():
    assert pack_dsd_to_dop24_le(b"", b"", lsb_first=True, marker_toggle=True) == (b"", True)

    # Odd length (3 bytes) pads trailing byte with balanced MSB-first DSD silence (0x69)
    packed_odd, toggle = pack_dsd_to_dop24_le(
        bytearray([0x12, 0x34, 0x01]),
        memoryview(b"\xAB\xCD\x80"),
        lsb_first=True,
        marker_toggle=False,
        container_32bit=False,
    )
    assert toggle is False  # 2 frames
    assert packed_odd == bytes(
        [
            BIT_REVERSE_LUT[0x34], BIT_REVERSE_LUT[0x12], DOP_MARKER_0,
            BIT_REVERSE_LUT[0xCD], BIT_REVERSE_LUT[0xAB], DOP_MARKER_0,
            DSD_SILENCE_BYTE, BIT_REVERSE_LUT[0x01], DOP_MARKER_1,
            DSD_SILENCE_BYTE, BIT_REVERSE_LUT[0x80], DOP_MARKER_1,
        ]
    )

    with pytest.raises(ValueError):
        pack_dsd_to_dop24_le(b"\x00\x01", b"\x00", lsb_first=False)
    with pytest.raises(TypeError):
        pack_dsd_to_dop24_le("abcd", b"abcd", lsb_first=False)  # type: ignore[arg-type]


@pytest.mark.parametrize("container_32bit", [True, False])
def test_iter_dop_frames_from_dsf_block_interleaved_and_marker_continuity(
    tmp_path: Path, container_32bit: bool
):
    # 2 full blocks (64 bytes each) + partial 3rd block (22 valid bytes per channel, 42 padded bytes)
    left_src = bytes((i * 7 + 3) & 0xFF for i in range(150))
    right_src = bytes((i * 13 + 5) & 0xFF for i in range(150))
    dsf_bytes = _make_dsf_bytes(
        sample_rate=2_822_400,
        bits_per_sample=1,
        block_size=64,
        left_data=left_src,
        right_data=right_src,
        sample_count=150 * 8,
    )
    dsf_path = tmp_path / "blocks.dsf"
    dsf_path.write_bytes(dsf_bytes)

    # Use ODD chunk_frames=7 to stress marker toggle continuity across chunk boundaries
    chunks = list(iter_dop_frames_from_file(dsf_path, chunk_frames=7, container_32bit=container_32bit))
    assert len(chunks) == (75 + 6) // 7  # 150 bytes / 2 = 75 DoP frames -> 11 chunks
    assert all(info.format_name == "DSF" for _, info in chunks)

    combined = b"".join(chunk for chunk, _ in chunks)
    l_m, r_m, l_dsd, r_dsd = _unpack_dop_stream(combined, container_32bit=container_32bit)
    assert len(l_m) == 75
    expected_markers = [DOP_MARKER_0 if i % 2 == 0 else DOP_MARKER_1 for i in range(75)]
    assert l_m == expected_markers
    assert r_m == expected_markers
    # Unpacked DSD bytes must equal bit-reversed original L/R channels (with zero trailing block padding!)
    assert l_dsd == left_src.translate(BIT_REVERSE_LUT)
    assert r_dsd == right_src.translate(BIT_REVERSE_LUT)


@pytest.mark.parametrize("container_32bit", [True, False])
def test_iter_dop_frames_from_dff_byte_interleaved_and_marker_continuity(
    tmp_path: Path, container_32bit: bool
):
    left_src = bytes((i * 11 + 1) & 0xFF for i in range(200))
    right_src = bytes((i * 17 + 9) & 0xFF for i in range(200))
    dff_bytes = _make_dff_bytes(
        sample_rate=5_644_800,
        compression=b"DSD ",
        left_data=left_src,
        right_data=right_src,
    )
    dff_path = tmp_path / "interleaved_dsd128.dff"
    dff_path.write_bytes(dff_bytes)

    chunks = list(iter_dop_frames_from_file(dff_path, chunk_frames=13, container_32bit=container_32bit))
    assert len(chunks) == (100 + 12) // 13
    assert all(info.dsd_rate_label == "DSD128" for _, info in chunks)

    combined = b"".join(chunk for chunk, _ in chunks)
    l_m, r_m, l_dsd, r_dsd = _unpack_dop_stream(combined, container_32bit=container_32bit)
    assert len(l_m) == 100
    expected_markers = [DOP_MARKER_0 if i % 2 == 0 else DOP_MARKER_1 for i in range(100)]
    assert l_m == expected_markers
    assert r_m == expected_markers
    # DFF is already MSB-first: no bit reversal
    assert l_dsd == left_src
    assert r_dsd == right_src


def test_iter_dop_frames_seek_start_ms_dsf_and_dff(tmp_path: Path):
    # DSD64 -> dop_pcm_rate_hz = 176_400 frames/s -> 10 ms = 1764 frames = 3528 DSD bytes/channel.
    # Use block_size=1024 on DSF so 3528 lands mid-block (block 3, intra-block offset 456)!
    total_per_ch = 8192
    left_src = bytes((i * 3 + 7) & 0xFF for i in range(total_per_ch))
    right_src = bytes((i * 5 + 19) & 0xFF for i in range(total_per_ch))

    dsf_path = tmp_path / "seek.dsf"
    dsf_path.write_bytes(
        _make_dsf_bytes(
            sample_rate=2_822_400,
            bits_per_sample=1,
            block_size=1024,
            left_data=left_src,
            right_data=right_src,
        )
    )
    dff_path = tmp_path / "seek.dff"
    dff_path.write_bytes(
        _make_dff_bytes(
            sample_rate=2_822_400,
            compression=b"DSD ",
            left_data=left_src,
            right_data=right_src,
        )
    )

    seek_byte = ((10 * 176_400) // 1000) * 2  # 3528
    assert seek_byte == 3528

    dsf_seek_bytes = b"".join(c for c, _ in iter_dop_frames_from_file(dsf_path, chunk_frames=512, start_ms=10))
    _, _, l_dsf, r_dsf = _unpack_dop_stream(dsf_seek_bytes, container_32bit=True)
    assert l_dsf == left_src[seek_byte:].translate(BIT_REVERSE_LUT)
    assert r_dsf == right_src[seek_byte:].translate(BIT_REVERSE_LUT)

    dff_seek_bytes = b"".join(c for c, _ in iter_dop_frames_from_file(dff_path, chunk_frames=512, start_ms=10))
    _, _, l_dff, r_dff = _unpack_dop_stream(dff_seek_bytes, container_32bit=True)
    assert l_dff == left_src[seek_byte:]
    assert r_dff == right_src[seek_byte:]

    # Seeking past EOF yields zero chunks cleanly
    assert list(iter_dop_frames_from_file(dsf_path, start_ms=5000)) == []
    assert list(iter_dop_frames_from_file(dff_path, start_ms=5000)) == []


def test_iter_dop_frames_cancellation_event_callable_and_control(tmp_path: Path):
    left_src = bytes([0x55] * 4096)
    right_src = bytes([0xAA] * 4096)
    dsf_path = tmp_path / "cancel.dsf"
    dsf_path.write_bytes(_make_dsf_bytes(block_size=512, left_data=left_src, right_data=right_src))

    # Pre-cancelled Event
    ev_pre = threading.Event()
    ev_pre.set()
    assert list(iter_dop_frames_from_file(dsf_path, chunk_frames=64, cancel=ev_pre)) == []

    # Mid-stream cancellation via Event
    ev_mid = threading.Event()
    got = []
    for chunk, _ in iter_dop_frames_from_file(dsf_path, chunk_frames=64, cancel=ev_mid):
        got.append(chunk)
        ev_mid.set()
    assert len(got) == 1

    # Callable cancellation
    calls = 0

    def _stop_after_two() -> bool:
        nonlocal calls
        calls += 1
        return calls > 2

    got_cb = list(iter_dop_frames_from_file(dsf_path, chunk_frames=64, cancel=_stop_after_two))
    assert len(got_cb) <= 2

    # Control-style `.stopped` attribute
    class _FakeControl:
        stopped = True

    assert list(iter_dop_frames_from_file(dsf_path, chunk_frames=64, cancel=_FakeControl())) == []


def test_iter_dop_frames_rejects_dst_non_stereo_and_invalid(tmp_path: Path):
    dst_path = tmp_path / "dst.dff"
    dst_path.write_bytes(_make_dff_bytes(compression=b"DST "))
    with pytest.raises(ValueError, match="DST"):
        iter_dop_frames_from_file(dst_path)

    mono_path = tmp_path / "mono.dsf"
    mono_path.write_bytes(_make_dsf_bytes(channels=1, block_size=256))
    with pytest.raises(ValueError, match="2 channels"):
        iter_dop_frames_from_file(mono_path)

    bad_path = tmp_path / "not_dsd.bin"
    bad_path.write_bytes(b"hello world" * 20)
    with pytest.raises(ValueError):
        iter_dop_frames_from_file(bad_path)

    valid_path = tmp_path / "ok.dsf"
    valid_path.write_bytes(_make_dsf_bytes(block_size=256))
    with pytest.raises(ValueError):
        iter_dop_frames_from_file(valid_path, chunk_frames=0)


def test_build_dsd_to_pcm_ffmpeg_args_options_and_validation():
    args = build_dsd_to_pcm_ffmpeg_args(
        "ffmpeg.exe",
        Path("album/track01.dsf"),
        target_rate=176_400,
        sample_fmt="pcm_s32le",
        filter_chain="equalizer=f=1000:t=q:w=1.4:g=-2",
        start_ms=2500,
        duration_ms=10_000,
    )
    assert args[0] == "ffmpeg.exe"
    assert "-ss" in args and args[args.index("-ss") + 1] == "2.500000"
    assert args.index("-ss") < args.index("-i")
    assert "-t" in args and args[args.index("-t") + 1] == "10.000000"
    assert args.index("-t") > args.index("-i")
    af = args[args.index("-af") + 1]
    assert "aformat=sample_fmts=dblp" in af
    assert "internal_sample_fmt=dblp" in af
    assert "osr=176400" in af
    assert "dither_method=triangular" in af
    assert af.endswith("equalizer=f=1000:t=q:w=1.4:g=-2")
    assert args[args.index("-c:a") + 1] == "pcm_s32le"
    assert args[args.index("-f") + 1] == "s32le"
    assert args[-1] == "pipe:1"

    # Float output omits integer dither and accepts shorthand sample_fmt
    args_f32 = build_dsd_to_pcm_ffmpeg_args(
        "ffmpeg.exe",
        "track02.dff",
        target_rate=96_000,
        sample_fmt="f32le",
    )
    af_f32 = args_f32[args_f32.index("-af") + 1]
    assert "dither_method" not in af_f32
    assert "osr=96000" in af_f32
    assert args_f32[args_f32.index("-c:a") + 1] == "pcm_f32le"
    assert args_f32[args_f32.index("-f") + 1] == "f32le"
    assert "-ss" not in args_f32 and "-t" not in args_f32

    with pytest.raises(ValueError):
        build_dsd_to_pcm_ffmpeg_args("", "a.dsf")
    with pytest.raises(ValueError):
        build_dsd_to_pcm_ffmpeg_args("ffmpeg", "a.dsf", target_rate=100)
    with pytest.raises(ValueError):
        build_dsd_to_pcm_ffmpeg_args("ffmpeg", "a.dsf", sample_fmt="mp3")
    with pytest.raises(ValueError):
        build_dsd_to_pcm_ffmpeg_args("ffmpeg", "a.dsf", filter_chain="volume=1\nmalicious")
    with pytest.raises(ValueError):
        build_dsd_to_pcm_ffmpeg_args("ffmpeg", "a.dsf", start_ms=-1)


def test_build_dsd_to_pcm_ffmpeg_args_real_ffmpeg_decode_dsf_and_dff(tmp_path: Path):
    imageio_ffmpeg = pytest.importorskip("imageio_ffmpeg")
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    assert os.path.isfile(ffmpeg_exe)

    # 16384 bytes/ch of DSD64 silence (0x69) = 131072 DSD samples = ~46.44 ms
    silence = bytes([0x69] * 16_384)
    dsf_path = tmp_path / "silence.dsf"
    dsf_path.write_bytes(_make_dsf_bytes(sample_rate=2_822_400, block_size=4096, left_data=silence, right_data=silence))
    dff_path = tmp_path / "silence.dff"
    dff_path.write_bytes(_make_dff_bytes(sample_rate=2_822_400, left_data=silence, right_data=silence))

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    for src_path in (dsf_path, dff_path):
        cmd = build_dsd_to_pcm_ffmpeg_args(
            ffmpeg_exe,
            src_path,
            target_rate=176_400,
            sample_fmt="pcm_s32le",
            filter_chain="equalizer=f=1000:t=q:w=1.4:g=-1.5",
            start_ms=10,
            duration_ms=10,
        )
        proc = subprocess.run(cmd, capture_output=True, creationflags=flags, timeout=15)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        # 10 ms at 176400 Hz * 2 channels * 4 bytes (s32le) = 14112 bytes
        assert len(proc.stdout) == 14_112


def test_pack_dsd_to_dop24_le_high_throughput_dsd256():
    # 1 full second of stereo DSD256: 1,411,200 DSD bytes per channel -> 705,600 DoP frames (5.64 MB)
    per_ch = bytes(range(256)) * 5512 + bytes(128)  # 1,411,200 bytes
    assert len(per_ch) == 1_411_200

    t0 = time.perf_counter()
    packed, next_toggle = pack_dsd_to_dop24_le(
        per_ch, per_ch, lsb_first=True, marker_toggle=False, container_32bit=True
    )
    elapsed = time.perf_counter() - t0

    assert len(packed) == 705_600 * 8
    assert next_toggle is False
    # Must easily beat real-time DSD256 (1.0 s audio packed well under 0.5 s in pure Python)
    assert elapsed < 0.5, f"DoP packing too slow: {elapsed:.3f}s for 1s of DSD256"
