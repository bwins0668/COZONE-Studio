"""M12 regression suite: Local/NAS HiFi multi-format scanner & sample-accurate multi-encoding CUE splitter."""
from __future__ import annotations

import math
import os
from pathlib import Path
import struct
import subprocess
import threading
import time

import pytest

from cozone.core import cue_sheet as CS
from cozone.core import music_local_hifi_scanner as MLS

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Pure-Python binary header builders for synthetic HiFi test fixtures
# ---------------------------------------------------------------------------

def _build_flac_bytes(
    *,
    sample_rate: int = 96000,
    channels: int = 2,
    bit_depth: int = 24,
    duration_s: int = 240,
    comments: dict[str, str] | None = None,
) -> bytes:
    total_samples = sample_rate * duration_s
    packed = (
        ((sample_rate & 0xFFFFF) << 44)
        | (((channels - 1) & 0x7) << 41)
        | (((bit_depth - 1) & 0x1F) << 36)
        | (total_samples & 0xFFFFFFFFF)
    )
    streaminfo = struct.pack(">HH", 4096, 4096) + b"\x00" * 6 + packed.to_bytes(8, "big") + b"\x11" * 16
    assert len(streaminfo) == 34

    if not comments:
        blk_hdr = bytes([0x80, 0x00, 0x00, 34])
        return b"fLaC" + blk_hdr + streaminfo + b"\x00" * 64

    blk0 = bytes([0x00, 0x00, 0x00, 34]) + streaminfo
    vendor = b"cozone-test"
    vc_parts = [struct.pack("<I", len(vendor)), vendor, struct.pack("<I", len(comments))]
    for k, v in comments.items():
        raw_kv = f"{k}={v}".encode("utf-8")
        vc_parts.append(struct.pack("<I", len(raw_kv)))
        vc_parts.append(raw_kv)
    vc_body = b"".join(vc_parts)
    vc_len = len(vc_body)
    blk1 = bytes([0x84, (vc_len >> 16) & 0xFF, (vc_len >> 8) & 0xFF, vc_len & 0xFF]) + vc_body
    return b"fLaC" + blk0 + blk1 + b"\x00" * 64


def _build_wav_bytes(
    *,
    sample_rate: int = 192000,
    channels: int = 2,
    bit_depth: int = 24,
    duration_s: int = 180,
    extensible: bool = False,
    info_tags: dict[bytes, str] | None = None,
) -> bytes:
    block_align = channels * (bit_depth // 8)
    byte_rate = sample_rate * block_align
    data_size = byte_rate * duration_s
    if extensible:
        pcm_guid = bytes.fromhex("0100000000001000800000aa00389b71")
        fmt_body = (
            struct.pack("<HHIIHH", 0xFFFE, channels, sample_rate, byte_rate, block_align, bit_depth)
            + struct.pack("<HHI", 22, bit_depth, 0x3)
            + pcm_guid
        )
    else:
        fmt_body = struct.pack("<HHIIHH", 1, channels, sample_rate, byte_rate, block_align, bit_depth)

    chunks = [b"fmt ", struct.pack("<I", len(fmt_body)), fmt_body]
    if info_tags:
        sub = [b"INFO"]
        for tag_id, val in info_tags.items():
            raw_v = val.encode("utf-8") + b"\x00"
            sub.append(tag_id + struct.pack("<I", len(raw_v)) + raw_v + (b"\x00" if len(raw_v) & 1 else b""))
        list_body = b"".join(sub)
        chunks.extend([b"LIST", struct.pack("<I", len(list_body)), list_body])
    chunks.extend([b"data", struct.pack("<I", data_size), b"\x00" * 64])
    payload = b"".join(chunks)
    return b"RIFF" + struct.pack("<I", 4 + len(payload)) + b"WAVE" + payload


def _build_dsf_bytes(
    *,
    sample_rate: int = 2_822_400,
    channels: int = 2,
    duration_s: int = 210,
    title: str = "",
    artist: str = "",
) -> bytes:
    sample_count = sample_rate * duration_s
    data_chunk = b"data" + struct.pack("<Q", 12 + 32) + b"\x00" * 32
    id3 = b""
    if title or artist:
        frames = b""
        if title:
            tb = b"\x03" + title.encode("utf-8")
            frames += b"TIT2" + struct.pack(">IH", len(tb), 0) + tb
        if artist:
            ab = b"\x03" + artist.encode("utf-8")
            frames += b"TPE1" + struct.pack(">IH", len(ab), 0) + ab
        sz = len(frames)
        sync = bytes([(sz >> 21) & 0x7F, (sz >> 14) & 0x7F, (sz >> 7) & 0x7F, sz & 0x7F])
        id3 = b"ID3\x03\x00\x00" + sync + frames
    meta_offset = (28 + 52 + len(data_chunk)) if id3 else 0
    total_size = 28 + 52 + len(data_chunk) + len(id3)
    dsd_hdr = b"DSD " + struct.pack("<QQQ", 28, total_size, meta_offset)
    fmt_hdr = b"fmt " + struct.pack(
        "<QIIIIIIQII",
        52,
        1,
        0,
        2,
        channels,
        sample_rate,
        1,
        sample_count,
        4096,
        0,
    )
    return dsd_hdr + fmt_hdr + data_chunk + id3


def _build_dff_bytes(
    *,
    sample_rate: int = 11_289_600,
    channels: int = 2,
    duration_s: int = 120,
) -> bytes:
    fs_chunk = b"FS  " + struct.pack(">QI", 4, sample_rate)
    chnl_payload = struct.pack(">H", channels) + b"SLFT" + b"SRGT"
    chnl_chunk = b"CHNL" + struct.pack(">Q", len(chnl_payload)) + chnl_payload
    cmpr_payload = b"DSD " + b"\x0e" + b"not compressed" + b"\x00"
    cmpr_chunk = b"CMPR" + struct.pack(">Q", len(cmpr_payload)) + cmpr_payload
    prop_body = b"SND " + fs_chunk + chnl_chunk + cmpr_chunk
    prop_chunk = b"PROP" + struct.pack(">Q", len(prop_body)) + prop_body
    dsd_data_bytes = (sample_rate * channels * duration_s) // 8
    dsd_chunk = b"DSD " + struct.pack(">Q", dsd_data_bytes) + b"\x00" * 64
    body = b"DSD " + prop_chunk + dsd_chunk
    return b"FRM8" + struct.pack(">Q", len(body)) + body


def _encode_ieee_extended_80(val: float) -> bytes:
    mant, exp = math.frexp(val)
    # 0.5 <= mant < 1.0 -> scale so integer bit is bit 63
    expon = exp - 1 + 16383
    scaled = int(round(mant * (1 << 64)))
    hi = (scaled >> 32) & 0xFFFFFFFF
    lo = scaled & 0xFFFFFFFF
    return struct.pack(">HII", expon, hi, lo)


def _build_aiff_bytes(
    *,
    sample_rate: int = 88200,
    channels: int = 2,
    bit_depth: int = 24,
    duration_s: int = 150,
    name: str = "",
) -> bytes:
    num_frames = sample_rate * duration_s
    comm_body = struct.pack(">hIh", channels, num_frames, bit_depth) + _encode_ieee_extended_80(float(sample_rate))
    chunks = [b"COMM", struct.pack(">I", len(comm_body)), comm_body]
    if name:
        nb = name.encode("utf-8")
        chunks.extend([b"NAME", struct.pack(">I", len(nb)), nb, b"\x00" if len(nb) & 1 else b""])
    chunks.extend([b"SSND", struct.pack(">I", 16), b"\x00" * 16])
    payload = b"AIFF" + b"".join(chunks)
    return b"FORM" + struct.pack(">I", len(payload)) + payload


def _mp4_box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def _build_alac_m4a_bytes(
    *,
    sample_rate: int = 48000,
    channels: int = 2,
    bit_depth: int = 24,
    duration_s: int = 200,
    title: str = "",
    artist: str = "",
) -> bytes:
    ftyp = _mp4_box(b"ftyp", b"M4A " + struct.pack(">I", 0) + b"M4A isom")
    mvhd = _mp4_box(b"mvhd", b"\x00" * 12 + struct.pack(">II", 1000, duration_s * 1000) + b"\x00" * 80)
    mdhd = _mp4_box(b"mdhd", b"\x00" * 12 + struct.pack(">II", sample_rate, sample_rate * duration_s) + b"\x00" * 4)
    cookie = b"\x00\x00\x00\x00" + struct.pack(
        ">IBBBBBBHIII",
        4096,
        0,
        bit_depth,
        40,
        10,
        14,
        channels,
        255,
        16384,
        sample_rate * channels * bit_depth,
        sample_rate,
    )
    alac_inner = _mp4_box(b"alac", cookie)
    alac_entry = _mp4_box(
        b"alac",
        b"\x00" * 6 + struct.pack(">H", 1) + b"\x00" * 8 + struct.pack(">HH", channels, 16) + b"\x00" * 4 + struct.pack(">I", sample_rate << 16) + alac_inner,
    )
    stsd = _mp4_box(b"stsd", b"\x00\x00\x00\x00" + struct.pack(">I", 1) + alac_entry)
    stbl = _mp4_box(b"stbl", stsd)
    minf = _mp4_box(b"minf", stbl)
    mdia = _mp4_box(b"mdia", mdhd + minf)
    trak = _mp4_box(b"trak", mdia)
    extra = b""
    if title or artist:
        items = b""
        if title:
            items += _mp4_box(b"\xa9nam", _mp4_box(b"data", b"\x00\x00\x00\x01\x00\x00\x00\x00" + title.encode("utf-8")))
        if artist:
            items += _mp4_box(b"\xa9ART", _mp4_box(b"data", b"\x00\x00\x00\x01\x00\x00\x00\x00" + artist.encode("utf-8")))
        extra = _mp4_box(b"udta", _mp4_box(b"meta", b"\x00\x00\x00\x00" + _mp4_box(b"ilst", items)))
    moov = _mp4_box(b"moov", mvhd + trak + extra)
    mdat = _mp4_box(b"mdat", b"\x00" * 64)
    return ftyp + moov + mdat


def _build_wavpack_bytes(
    *,
    sample_rate: int = 96000,
    channels: int = 2,
    bit_depth: int = 24,
    duration_s: int = 180,
    hybrid: bool = False,
) -> bytes:
    sr_idx = MLS._WV_SAMPLE_RATES.index(sample_rate)
    bytes_per_sample_code = (bit_depth // 8) - 1
    flags = (bytes_per_sample_code & 0x3) | ((sr_idx & 0xF) << 23)
    if channels == 1:
        flags |= 0x4
    if hybrid:
        flags |= 0x8
    total_samples = sample_rate * duration_s
    hdr = struct.pack(
        "<4sIHBBIIIIII",
        b"wvpk",
        32,
        0x0410,
        0,
        0,
        total_samples,
        0,
        4096,
        flags,
        0,
        0,
    )
    return hdr + b"\x00" * 32


def _build_ape_bytes(
    *,
    sample_rate: int = 44100,
    channels: int = 2,
    bit_depth: int = 16,
    duration_s: int = 300,
) -> bytes:
    blocks_per_frame = 73728
    total_samples = sample_rate * duration_s
    total_frames = (total_samples + blocks_per_frame - 1) // blocks_per_frame
    final_blocks = total_samples - (total_frames - 1) * blocks_per_frame
    desc = struct.pack("<4sHHI", b"MAC ", 3990, 0, 52) + b"\x00" * (52 - 12)
    ape_hdr = struct.pack(
        "<HHIIIHHI",
        2000,
        0,
        blocks_per_frame,
        final_blocks,
        total_frames,
        bit_depth,
        channels,
        sample_rate,
    )
    return desc + ape_hdr + b"\x00" * 32


def _build_tta_bytes(*, sample_rate: int = 96000, channels: int = 2, bit_depth: int = 24, duration_s: int = 100) -> bytes:
    return b"TTA1" + struct.pack("<HHHII", 1, channels, bit_depth, sample_rate, sample_rate * duration_s) + b"\x00" * 16


def _build_tak_bytes(*, sample_rate: int = 48000, channels: int = 2, bit_depth: int = 24, duration_s: int = 90) -> bytes:
    sample_count = sample_rate * duration_s
    bits = (
        (2 & 0x3F)
        | ((1 & 0xF) << 6)
        | ((sample_count & ((1 << 35) - 1)) << 10)
        | (((sample_rate - 6000) & ((1 << 18) - 1)) << 48)
        | (((bit_depth - 8) & 0x1F) << 66)
        | (((channels - 1) & 0x0F) << 71)
    )
    streaminfo = bits.to_bytes(10, "little")
    meta_hdr = bytes([1, len(streaminfo), 0, 0])
    return b"tBaK" + meta_hdr + streaminfo + b"\x00" * 16


def _build_mp3_bytes(*, title: str = "Night Jazz", artist: str = "Trio") -> bytes:
    tb = b"\x03" + title.encode("utf-8")
    ab = b"\x03" + artist.encode("utf-8")
    frames = b"TIT2" + struct.pack(">IH", len(tb), 0) + tb + b"TPE1" + struct.pack(">IH", len(ab), 0) + ab
    sz = len(frames)
    sync = bytes([(sz >> 21) & 0x7F, (sz >> 14) & 0x7F, (sz >> 7) & 0x7F, sz & 0x7F])
    id3 = b"ID3\x03\x00\x00" + sync + frames
    # MPEG1 Layer3, 320kbps (idx 14 -> 0xE0), 44100Hz (idx 0), stereo (0x00)
    mpeg_hdr = bytes([0xFF, 0xFB, 0xE0, 0x00])
    return id3 + mpeg_hdr + b"\x00" * 4096


def _build_opus_bytes(channels: int = 2) -> bytes:
    payload = b"OpusHead" + struct.pack("<BBHIHB", 1, channels, 312, 48000, 0, 0)
    ogg_hdr = b"OggS" + b"\x00" * 22 + bytes([1, len(payload)])
    return ogg_hdr + payload + b"\x00" * 32


def _build_ogg_vorbis_bytes(sample_rate: int = 44100, channels: int = 2) -> bytes:
    payload = b"\x01vorbis" + struct.pack("<IBIiiiBB", 0, channels, sample_rate, 0, 192000, 0, 0, 1)
    ogg_hdr = b"OggS" + b"\x00" * 22 + bytes([1, len(payload)])
    return ogg_hdr + payload + b"\x00" * 32


def _build_aac_adts_bytes() -> bytes:
    # ADTS syncword 0xFFF, MPEG-4, layer 0, protection absent=1 -> 0xFF 0xF1
    # profile=1 (AAC-LC -> 01), sr_idx=3 (48000Hz -> 0011), priv=0, ch=2 (010)
    b2 = (1 << 6) | (3 << 2) | 0
    b3 = (2 << 6)
    return bytes([0xFF, 0xF1, b2, b3, 0x00, 0x1F, 0xFC]) + b"\x00" * 64


# ---------------------------------------------------------------------------
# 1. Multi-Encoding CUE Decoding (UTF-8-SIG / UTF-8 / GB18030 / Big5 / Shift-JIS / CP1252 / UTF-16)
# ---------------------------------------------------------------------------

def test_cue_decoding_utf8_bom_gb18030_big5_shiftjis_cp1252_and_utf16(tmp_path: Path) -> None:
    cases = [
        (
            "utf-8-sig",
            b"\xef\xbb\xbf"
            + (
                'PERFORMER "蔡琴"\n'
                'TITLE "民歌蔡琴母带"\n'
                'FILE "disc.flac" WAVE\n'
                '  TRACK 01 AUDIO\n'
                '    TITLE "被遗忘的时光"\n'
                '    INDEX 01 00:00:00\n'
            ).encode("utf-8"),
            "民歌蔡琴母带",
            "被遗忘的时光",
        ),
        (
            "gb18030",
            (
                'PERFORMER "张学友"\n'
                'TITLE "吻别华语发烧专辑"\n'
                'FILE "disc.flac" WAVE\n'
                '  TRACK 01 AUDIO\n'
                '    TITLE "一路上有你"\n'
                '    INDEX 01 00:00:00\n'
            ).encode("gb18030"),
            "吻别华语发烧专辑",
            "一路上有你",
        ),
        (
            "big5",
            (
                'PERFORMER "蔡琴"\n'
                'TITLE "臺灣發燒原盤典藏專輯"\n'
                'FILE "disc.flac" WAVE\n'
                '  TRACK 01 AUDIO\n'
                '    TITLE "被遺忘的時光"\n'
                '    INDEX 01 00:00:00\n'
            ).encode("big5"),
            "臺灣發燒原盤典藏專輯",
            "被遺忘的時光",
        ),
        (
            "shift_jis",
            (
                'PERFORMER "宇多田ヒカル"\n'
                'TITLE "ファーストラヴ・リマスター"\n'
                'FILE "disc.flac" WAVE\n'
                '  TRACK 01 AUDIO\n'
                '    TITLE "オートマティック"\n'
                '    INDEX 01 00:00:00\n'
            ).encode("shift_jis"),
            "ファーストラヴ・リマスター",
            "オートマティック",
        ),
        (
            "cp1252",
            (
                'PERFORMER "Claude Debussy"\n'
                'TITLE "Préludes – Café Edition"\n'
                'FILE "disc.flac" WAVE\n'
                '  TRACK 01 AUDIO\n'
                '    TITLE "La Cathédrale engloutie"\n'
                '    INDEX 01 00:00:00\n'
            ).encode("cp1252"),
            "Préludes – Café Edition",
            "La Cathédrale engloutie",
        ),
        (
            "utf-16",
            (
                'PERFORMER "坂本龍一"\n'
                'TITLE "戦場のメリークリスマス"\n'
                'FILE "disc.flac" WAVE\n'
                '  TRACK 01 AUDIO\n'
                '    TITLE "Merry Christmas Mr. Lawrence"\n'
                '    INDEX 01 00:00:00\n'
            ).encode("utf-16"),
            "戦場のメリークリスマス",
            "Merry Christmas Mr. Lawrence",
        ),
    ]

    for expected_enc, raw_bytes, expected_album, expected_track in cases:
        decoded_text, detected_enc = CS.decode_cue_bytes_with_encoding(raw_bytes)
        assert detected_enc == expected_enc, f"expected {expected_enc}, got {detected_enc}: {decoded_text!r}"
        assert CS.decode_cue_bytes(raw_bytes) == decoded_text
        cue_p = tmp_path / f"sample_{expected_enc.replace('-', '_')}.cue"
        cue_p.write_bytes(raw_bytes)
        sheet = CS.parse_cue_file(cue_p)
        assert sheet.title == expected_album
        assert len(sheet.tracks) == 1
        assert sheet.tracks[0].title == expected_track


def test_cue_cp1252_embedded_accent_in_ascii_word() -> None:
    # Single accented byte followed by ASCII letter (e.g. 'él' = 0xE9 0x6C) must not be swallowed by GBK/Big5
    raw = (
        'PERFORMER "Björk"\n'
        'TITLE "Préludes"\n'
        'FILE "disc.flac" WAVE\n'
        '  TRACK 01 AUDIO\n'
        '    TITLE "Noël"\n'
        '    INDEX 01 00:00:00\n'
    ).encode("cp1252")
    text, enc = CS.decode_cue_bytes_with_encoding(raw)
    assert enc == "cp1252"
    sheet = CS.parse_cue_text(text)
    assert sheet.performer == "Björk"
    assert sheet.title == "Préludes"
    assert sheet.tracks[0].title == "Noël"


# ---------------------------------------------------------------------------
# 2. CUE Image Matching (.wav -> .flac/.ape/.wv/.tta/.tak/.aiff/.dsf/.dff + fuzzy stem)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("disk_ext", [".flac", ".wav", ".ape", ".wv", ".tta", ".tak", ".aiff", ".dsf", ".dff"])
def test_cue_file_directive_wav_matches_all_lossless_disk_formats(tmp_path: Path, disk_ext: str) -> None:
    album_dir = tmp_path / f"fmt_{disk_ext.lstrip('.')}"
    album_dir.mkdir()
    audio_file = album_dir / f"album{disk_ext}"
    audio_file.write_bytes(b"HEADER" + b"\x00" * 64)
    # Distractor file ensures matching is by stem, not single-file fallback
    (album_dir / "unrelated_bonus.mp3").write_bytes(b"MP3" + b"\x00" * 64)

    cue_file = album_dir / "album.cue"
    cue_file.write_text(
        'TITLE "HiFi Master"\n'
        'FILE "album.wav" WAVE\n'
        '  TRACK 01 AUDIO\n'
        '    TITLE "Opening"\n'
        '    INDEX 01 00:00:00\n',
        encoding="utf-8",
    )
    sheet = CS.parse_cue_file(cue_file)
    assert sheet.audio_path == audio_file.resolve()
    assert sheet.tracks[0].audio_path == audio_file.resolve()


def test_cue_fuzzy_sibling_stem_double_extension_disc_safety_and_traversal_guard(tmp_path: Path) -> None:
    # (a) Separator difference: CUE says "Album_CD1.wav" while disk has "Album - CD1.flac" + "Album - CD2.flac"
    d1 = tmp_path / "fuzzy_sep"
    d1.mkdir()
    cd1 = d1 / "Album - CD1.flac"
    cd2 = d1 / "Album - CD2.flac"
    cd1.write_bytes(_build_flac_bytes())
    cd2.write_bytes(_build_flac_bytes())
    cue1 = d1 / "Album_CD1.cue"
    cue1.write_text('FILE "Album_CD1.wav" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n', encoding="utf-8")
    assert CS.parse_cue_file(cue1).audio_path == cd1.resolve()

    # (b) Bracketed quality tag on disk: "Symphony No. 9.wav" -> "Symphony No. 9 [24bit-96kHz].ape"
    d2 = tmp_path / "fuzzy_tag"
    d2.mkdir()
    sym = d2 / "Symphony No. 9 [24bit-96kHz].ape"
    sym.write_bytes(_build_ape_bytes())
    (d2 / "Other Work.flac").write_bytes(_build_flac_bytes())
    cue2 = d2 / "Symphony No. 9.cue"
    cue2.write_text('FILE "Symphony No. 9.wav" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n', encoding="utf-8")
    assert CS.parse_cue_file(cue2).audio_path == sym.resolve()

    # (c) Double extension cue name: "Concert.flac.cue" with missing directive resolves to "Concert.flac"
    d3 = tmp_path / "double_ext"
    d3.mkdir()
    concert = d3 / "Concert.flac"
    concert.write_bytes(_build_flac_bytes())
    (d3 / "Bonus.flac").write_bytes(_build_flac_bytes())
    cue3 = d3 / "Concert.flac.cue"
    cue3.write_text('FILE "OriginalRip.wav" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n', encoding="utf-8")
    assert CS.parse_cue_file(cue3).audio_path == concert.resolve()

    # (d) Directory traversal attempt outside CUE parent MUST be rejected
    outside = tmp_path / "secret.flac"
    outside.write_bytes(_build_flac_bytes())
    d4 = tmp_path / "traversal_guard"
    d4.mkdir()
    (d4 / "a.flac").write_bytes(_build_flac_bytes())
    (d4 / "b.flac").write_bytes(_build_flac_bytes())
    cue4 = d4 / "evil.cue"
    assert CS.resolve_cue_audio_file(cue4, "../secret.flac") is None


# ---------------------------------------------------------------------------
# 3. Sample-Accurate compute_cue_track_windows
# ---------------------------------------------------------------------------

def test_compute_cue_track_windows_sample_accurate_with_pregap_and_rates() -> None:
    cue_text = (
        'PERFORMER "Test Ensemble"\n'
        'TITLE "Reference SACD"\n'
        'FILE "master.flac" WAVE\n'
        '  TRACK 01 AUDIO\n'
        '    TITLE "Track One"\n'
        '    INDEX 01 00:00:00\n'
        '  TRACK 02 AUDIO\n'
        '    TITLE "Track Two"\n'
        '    INDEX 00 03:20:00\n'
        '    INDEX 01 03:22:30\n'
        '  TRACK 03 AUDIO\n'
        '    TITLE "Track Three"\n'
        '    INDEX 01 06:45:01\n'
    )
    sheet = CS.parse_cue_text(cue_text)

    # 44.1 kHz (Red Book: 1 CD frame = exactly 588 samples)
    w44 = CS.compute_cue_track_windows(sheet.tracks, total_duration_ms=600_000, sample_rate=44100)
    assert len(w44) == 3

    # Track 1: 00:00:00 -> Track 2 INDEX 00 (03:20:00 = 200_000 ms)
    assert w44[0]["start_ms"] == 0
    assert w44[0]["end_ms"] == 200_000
    assert w44[0]["duration_ms"] == 200_000
    assert w44[0]["start_frame"] == 0
    assert w44[0]["end_frame"] == 200 * 44100

    # Track 2: INDEX 01 (03:22:30 = 202_400 ms) -> Track 3 INDEX 01 (06:45:01 = 405*75+1 = 30376 CD frames)
    assert w44[1]["start_ms"] == 202_400
    assert w44[1]["pregap_ms"] == 2_400
    assert w44[1]["end_ms"] == CS.cue_timestamp_to_ms("06:45:01")
    assert w44[1]["start_frame"] == (202 * 75 + 30) * 588
    assert w44[1]["end_frame"] == (405 * 75 + 1) * 588  # exact CD sector boundary (zero ms rounding drift!)

    # Track 3: 06:45:01 -> total_duration_ms (600_000 ms)
    assert w44[2]["start_ms"] == CS.cue_timestamp_to_ms("06:45:01")
    assert w44[2]["end_ms"] == 600_000
    assert w44[2]["start_frame"] == (405 * 75 + 1) * 588
    assert w44[2]["end_frame"] == 600 * 44100

    # 96 kHz Hi-Res (1 CD frame = exactly 1280 samples)
    w96 = CS.compute_cue_track_windows(sheet, total_duration_ms=600_000, sample_rate=96000)
    assert w96[1]["end_frame"] == (405 * 75 + 1) * 1280
    assert w96[2]["start_frame"] == (405 * 75 + 1) * 1280
    assert w96[2]["end_frame"] == 600 * 96000


def test_compute_cue_track_windows_dict_inputs_and_open_ended() -> None:
    dict_tracks = [
        {"index": 1, "title": "Intro", "index_01": "00:00:00"},
        {"index": 2, "title": "Main", "index_00": "01:00:00", "index_01": "01:02:00"},
        {"index": 3, "title": "Finale", "start_ms": 180_000},
    ]
    open_w = CS.compute_cue_track_windows(dict_tracks, total_duration_ms=0, sample_rate=48000)
    assert open_w[0]["start_ms"] == 0 and open_w[0]["end_ms"] == 60_000
    assert open_w[0]["end_frame"] == 60 * 48000
    assert open_w[1]["start_ms"] == 62_000 and open_w[1]["end_ms"] == 180_000
    assert open_w[1]["pregap_ms"] == 2_000
    assert open_w[2]["start_ms"] == 180_000 and open_w[2]["end_ms"] == 0 and open_w[2]["end_frame"] == 0


# ---------------------------------------------------------------------------
# 4. Pure-Python HiFi Binary Header Probes (FLAC, WAV, DSF, DFF, AIFF, ALAC, WV, APE, TTA, TAK, Lossy)
# ---------------------------------------------------------------------------

def test_probe_hifi_header_all_lossless_and_dsd_formats(tmp_path: Path) -> None:
    # FLAC 24/96 + Vorbis comments
    p_flac = tmp_path / "master.flac"
    p_flac.write_bytes(_build_flac_bytes(sample_rate=96000, bit_depth=24, channels=2, duration_s=245, comments={"TITLE": "Moonlight", "ARTIST": "Claudio", "ALBUM": "Sonatas"}))
    f_info = MLS.probe_hifi_header(p_flac)
    assert f_info["codec"] == "flac"
    assert f_info["sample_rate"] == 96000
    assert f_info["bit_depth"] == 24
    assert f_info["channels"] == 2
    assert f_info["duration_ms"] == 245_000
    assert f_info["is_lossless"] is True and f_info["is_hires"] is True and f_info["is_dsd"] is False
    assert f_info["dsd_rate_label"] == ""
    assert "FLAC" in f_info["spec_badge"] and "24bit" in f_info["spec_badge"] and "96kHz" in f_info["spec_badge"]
    assert f_info["tags"]["title"] == "Moonlight" and f_info["tags"]["artist"] == "Claudio"

    # WAV 24/192 WAVE_FORMAT_EXTENSIBLE + LIST INFO
    p_wav = tmp_path / "studio.wav"
    p_wav.write_bytes(_build_wav_bytes(sample_rate=192000, bit_depth=24, channels=2, duration_s=180, extensible=True, info_tags={b"INAM": "Studio Sweep", b"IART": "Lab"}))
    w_info = MLS.probe_hifi_header(p_wav)
    assert w_info["codec"] == "wav" and w_info["sample_rate"] == 192000 and w_info["bit_depth"] == 24
    assert w_info["channels"] == 2 and w_info["duration_ms"] == 180_000
    assert w_info["is_lossless"] is True and w_info["is_hires"] is True
    assert w_info["tags"]["title"] == "Studio Sweep"

    # DSF DSD64 (2.8 MHz) + ID3v2
    p_dsf = tmp_path / "sacd.dsf"
    p_dsf.write_bytes(_build_dsf_bytes(sample_rate=2_822_400, channels=2, duration_s=210, title="Autumn Leaves", artist="Bill Evans"))
    dsf_info = MLS.probe_hifi_header(p_dsf)
    assert dsf_info["codec"] == "dsd" and dsf_info["sample_rate"] == 2_822_400 and dsf_info["bit_depth"] == 1
    assert dsf_info["channels"] == 2 and dsf_info["duration_ms"] == 210_000
    assert dsf_info["is_dsd"] is True and dsf_info["is_lossless"] is True and dsf_info["is_hires"] is True
    assert dsf_info["dsd_rate_label"] == "DSD64"
    assert "DSD64" in dsf_info["spec_badge"]
    assert dsf_info["tags"]["title"] == "Autumn Leaves"

    # DFF DSD256 (11.2 MHz)
    p_dff = tmp_path / "master.dff"
    p_dff.write_bytes(_build_dff_bytes(sample_rate=11_289_600, channels=2, duration_s=120))
    dff_info = MLS.probe_hifi_header(p_dff)
    assert dff_info["codec"] == "dsd" and dff_info["sample_rate"] == 11_289_600 and dff_info["bit_depth"] == 1
    assert dff_info["channels"] == 2 and dff_info["duration_ms"] == 120_000
    assert dff_info["is_dsd"] is True and dff_info["dsd_rate_label"] == "DSD256"

    # AIFF 24/88.2 (80-bit IEEE extended float)
    p_aiff = tmp_path / "symphony.aiff"
    p_aiff.write_bytes(_build_aiff_bytes(sample_rate=88200, bit_depth=24, channels=2, duration_s=150, name="Adagio"))
    aiff_info = MLS.probe_hifi_header(p_aiff)
    assert aiff_info["codec"] == "aiff" and aiff_info["sample_rate"] == 88200 and aiff_info["bit_depth"] == 24
    assert aiff_info["channels"] == 2 and aiff_info["duration_ms"] == 150_000
    assert aiff_info["is_lossless"] is True and aiff_info["is_hires"] is True
    assert aiff_info["tags"]["title"] == "Adagio"

    # ALAC 24/48 inside .m4a
    p_alac = tmp_path / "apple_master.m4a"
    p_alac.write_bytes(_build_alac_m4a_bytes(sample_rate=48000, bit_depth=24, channels=2, duration_s=200, title="Kind of Blue", artist="Miles"))
    alac_info = MLS.probe_hifi_header(p_alac)
    assert alac_info["codec"] == "alac" and alac_info["sample_rate"] == 48000 and alac_info["bit_depth"] == 24
    assert alac_info["channels"] == 2 and alac_info["duration_ms"] == 200_000
    assert alac_info["is_lossless"] is True and alac_info["is_hires"] is True
    assert alac_info["tags"]["title"] == "Kind of Blue"

    # WavPack 24/96 lossless vs hybrid lossy
    p_wv = tmp_path / "pack.wv"
    p_wv.write_bytes(_build_wavpack_bytes(sample_rate=96000, bit_depth=24, channels=2, duration_s=180, hybrid=False))
    wv_info = MLS.probe_hifi_header(p_wv)
    assert wv_info["codec"] == "wv" and wv_info["sample_rate"] == 96000 and wv_info["bit_depth"] == 24
    assert wv_info["duration_ms"] == 180_000 and wv_info["is_lossless"] is True and wv_info["is_hires"] is True

    p_wv_hyb = tmp_path / "hybrid.wv"
    p_wv_hyb.write_bytes(_build_wavpack_bytes(sample_rate=44100, bit_depth=16, channels=2, duration_s=120, hybrid=True))
    assert MLS.probe_hifi_header(p_wv_hyb)["is_lossless"] is False

    # APE, TTA, TAK
    p_ape = tmp_path / "cd.ape"
    p_ape.write_bytes(_build_ape_bytes(sample_rate=44100, bit_depth=16, channels=2, duration_s=300))
    ape_info = MLS.probe_hifi_header(p_ape)
    assert ape_info["codec"] == "ape" and ape_info["sample_rate"] == 44100 and ape_info["bit_depth"] == 16
    assert ape_info["duration_ms"] == 300_000 and ape_info["is_lossless"] is True and ape_info["is_hires"] is False

    p_tta = tmp_path / "true.tta"
    p_tta.write_bytes(_build_tta_bytes(sample_rate=96000, bit_depth=24, channels=2, duration_s=100))
    tta_info = MLS.probe_hifi_header(p_tta)
    assert tta_info["codec"] == "tta" and tta_info["sample_rate"] == 96000 and tta_info["duration_ms"] == 100_000

    p_tak = tmp_path / "tom.tak"
    p_tak.write_bytes(_build_tak_bytes(sample_rate=48000, bit_depth=24, channels=2, duration_s=90))
    tak_info = MLS.probe_hifi_header(p_tak)
    assert tak_info["codec"] == "tak" and tak_info["sample_rate"] == 48000 and tak_info["bit_depth"] == 24 and tak_info["duration_ms"] == 90_000


def test_probe_hifi_header_lossy_formats_not_marked_lossless_or_hires(tmp_path: Path) -> None:
    p_mp3 = tmp_path / "song.mp3"
    p_mp3.write_bytes(_build_mp3_bytes())
    m_info = MLS.probe_hifi_header(p_mp3)
    assert m_info["codec"] == "mp3" and m_info["sample_rate"] == 44100
    assert m_info["is_lossless"] is False and m_info["is_hires"] is False and m_info["is_dsd"] is False
    assert m_info["tags"]["title"] == "Night Jazz"

    p_opus = tmp_path / "track.opus"
    p_opus.write_bytes(_build_opus_bytes())
    o_info = MLS.probe_hifi_header(p_opus)
    assert o_info["codec"] == "opus" and o_info["sample_rate"] == 48000 and o_info["is_lossless"] is False

    p_ogg = tmp_path / "track.ogg"
    p_ogg.write_bytes(_build_ogg_vorbis_bytes())
    v_info = MLS.probe_hifi_header(p_ogg)
    assert v_info["codec"] == "ogg" and v_info["sample_rate"] == 44100 and v_info["is_lossless"] is False

    p_aac = tmp_path / "track.aac"
    p_aac.write_bytes(_build_aac_adts_bytes())
    a_info = MLS.probe_hifi_header(p_aac)
    assert a_info["codec"] == "aac" and a_info["sample_rate"] == 48000 and a_info["is_lossless"] is False


# ---------------------------------------------------------------------------
# 5. scan_hifi_folders: Multi-Format Walking, CUE Deduplication, Resilience & Cancellation
# ---------------------------------------------------------------------------

def test_scan_hifi_folders_multiformat_recursive_and_non_recursive(tmp_path: Path) -> None:
    assert MLS.HIFI_AUDIO_EXTENSIONS == frozenset(
        {".dsf", ".dff", ".flac", ".wav", ".ape", ".wv", ".tta", ".tak", ".aiff", ".aif", ".m4a", ".alac", ".mp3", ".ogg", ".opus", ".aac"}
    )

    root = tmp_path / "NAS_Music"
    sub_dsd = root / "SACD_Collection"
    sub_pcm = root / "HiRes_PCM"
    sub_dsd.mkdir(parents=True)
    sub_pcm.mkdir(parents=True)

    (root / "01 - Miles Davis - So What.flac").write_bytes(_build_flac_bytes(sample_rate=44100, bit_depth=16, duration_s=562))
    (root / "cover.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32)
    (sub_dsd / "01 - Bill Evans - Waltz for Debby.dsf").write_bytes(_build_dsf_bytes(sample_rate=5_644_800, duration_s=418))
    (sub_dsd / "02 - Patricia Barber - Modern Cool.dff").write_bytes(_build_dff_bytes(sample_rate=22_579_200, duration_s=310))
    (sub_pcm / "01 - Reference Tone.wav").write_bytes(_build_wav_bytes(sample_rate=192000, bit_depth=24, duration_s=60))
    (sub_pcm / "02 - Acoustic Live.wv").write_bytes(_build_wavpack_bytes(sample_rate=96000, bit_depth=24, duration_s=240))

    # Non-recursive only sees the top-level FLAC
    top_only = MLS.scan_hifi_folders([root], recursive=False)
    assert len(top_only) == 1
    assert top_only[0].codec == "flac"
    assert top_only[0].artist == "Miles Davis"
    assert top_only[0].title == "So What"
    assert top_only[0].is_lossless is True and top_only[0].is_hires is False

    # Recursive sees all 5 HiFi files with exact telemetry
    all_tracks = MLS.scan_hifi_folders([root], recursive=True)
    assert len(all_tracks) == 5
    by_name = {Path(t.path).name: t for t in all_tracks}

    dsf_t = by_name["01 - Bill Evans - Waltz for Debby.dsf"]
    assert dsf_t.is_dsd is True and dsf_t.dsd_rate_label == "DSD128" and dsf_t.is_hires is True
    assert dsf_t.duration_ms == 418_000 and dsf_t.channels == 2

    dff_t = by_name["02 - Patricia Barber - Modern Cool.dff"]
    assert dff_t.is_dsd is True and dff_t.dsd_rate_label == "DSD512" and dff_t.duration_ms == 310_000

    wav_t = by_name["01 - Reference Tone.wav"]
    assert wav_t.codec == "wav" and wav_t.sample_rate == 192000 and wav_t.bit_depth == 24 and wav_t.is_hires is True

    wv_t = by_name["02 - Acoustic Live.wv"]
    assert wv_t.codec == "wv" and wv_t.sample_rate == 96000 and wv_t.bit_depth == 24 and wv_t.is_hires is True


def test_scan_hifi_folders_pairs_cue_sheets_and_deduplicates_backing_disc_images(tmp_path: Path) -> None:
    album_dir = tmp_path / "SACD_Album"
    album_dir.mkdir()

    # Whole-disc 600s 24-bit/96kHz FLAC image, referenced as "disc_image.wav" inside Shift-JIS CUE
    img_path = album_dir / "disc_image.flac"
    img_path.write_bytes(_build_flac_bytes(sample_rate=96000, bit_depth=24, channels=2, duration_s=600))

    cue_path = album_dir / "disc_image.cue"
    cue_path.write_bytes(
        (
            'PERFORMER "宇多田ヒカル"\n'
            'TITLE "ファーストラヴ"\n'
            'FILE "disc_image.wav" WAVE\n'
            '  TRACK 01 AUDIO\n'
            '    TITLE "オートマティック"\n'
            '    INDEX 01 00:00:00\n'
            '  TRACK 02 AUDIO\n'
            '    TITLE "ムーヴィン・オン"\n'
            '    INDEX 00 03:20:00\n'
            '    INDEX 01 03:22:00\n'
            '  TRACK 03 AUDIO\n'
            '    TITLE "ファーストラヴ"\n'
            '    INDEX 01 06:40:00\n'
        ).encode("shift_jis")
    )

    # Also drop a standalone DSF bonus track in the same folder
    bonus = album_dir / "bonus.dsf"
    bonus.write_bytes(_build_dsf_bytes(sample_rate=2_822_400, duration_s=180))

    tracks = MLS.scan_hifi_folders([tmp_path])
    # Expect exactly 3 CUE chapters + 1 standalone DSF = 4 tracks (raw disc_image.flac MUST NOT be double-listed!)
    assert len(tracks) == 4

    cue_chapters = [t for t in tracks if t.cue_path]
    standalone = [t for t in tracks if not t.cue_path]
    assert len(cue_chapters) == 3
    assert len(standalone) == 1
    assert Path(standalone[0].path).resolve() == bonus.resolve()

    assert [t.cue_track_no for t in cue_chapters] == [1, 2, 3]
    assert [t.title for t in cue_chapters] == ["オートマティック", "ムーヴィン・オン", "ファーストラヴ"]
    assert all(Path(t.path).resolve() == img_path.resolve() for t in cue_chapters)
    assert all(Path(t.cue_path).resolve() == cue_path.resolve() for t in cue_chapters)
    assert all(t.sample_rate == 96000 and t.bit_depth == 24 and t.is_hires is True for t in cue_chapters)

    # Exact pregap & final-track window boundaries
    assert (cue_chapters[0].start_ms, cue_chapters[0].end_ms, cue_chapters[0].duration_ms) == (0, 200_000, 200_000)
    assert (cue_chapters[1].start_ms, cue_chapters[1].end_ms, cue_chapters[1].duration_ms) == (202_000, 400_000, 198_000)
    assert (cue_chapters[2].start_ms, cue_chapters[2].end_ms, cue_chapters[2].duration_ms) == (400_000, 600_000, 200_000)


def test_scan_hifi_folders_deduplicates_cue_backed_ape_and_wv_images(tmp_path: Path) -> None:
    d_ape = tmp_path / "ape_disc"
    d_wv = tmp_path / "wv_disc"
    d_ape.mkdir()
    d_wv.mkdir()

    (d_ape / "cdimage.ape").write_bytes(_build_ape_bytes(sample_rate=44100, bit_depth=16, duration_s=420))
    (d_ape / "cdimage.cue").write_bytes(
        (
            'PERFORMER "蔡琴"\n'
            'TITLE "机遇"\n'
            'FILE "cdimage.wav" WAVE\n'
            '  TRACK 01 AUDIO\n'
            '    TITLE "机遇 I"\n'
            '    INDEX 01 00:00:00\n'
            '  TRACK 02 AUDIO\n'
            '    TITLE "机遇 II"\n'
            '    INDEX 01 03:30:00\n'
        ).encode("gb18030")
    )

    (d_wv / "concert.wv").write_bytes(_build_wavpack_bytes(sample_rate=96000, bit_depth=24, duration_s=500))
    (d_wv / "concert.cue").write_text(
        'TITLE "Live WV"\n'
        'FILE "concert.wv" WAVE\n'
        '  TRACK 01 AUDIO\n'
        '    TITLE "Part 1"\n'
        '    INDEX 01 00:00:00\n'
        '  TRACK 02 AUDIO\n'
        '    TITLE "Part 2"\n'
        '    INDEX 01 04:00:00\n',
        encoding="utf-8",
    )

    tracks = MLS.scan_hifi_folders([tmp_path])
    assert len(tracks) == 4
    assert all(t.cue_path != "" for t in tracks)
    ape_tracks = [t for t in tracks if t.codec == "ape"]
    wv_tracks = [t for t in tracks if t.codec == "wv"]
    assert len(ape_tracks) == 2 and ape_tracks[1].end_ms == 420_000
    assert len(wv_tracks) == 2 and wv_tracks[1].end_ms == 500_000


def test_scan_hifi_folders_symlink_loop_and_broken_symlink_resilience(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "loop_root"
    sub = root / "album"
    sub.mkdir(parents=True)
    good = sub / "good.flac"
    good.write_bytes(_build_flac_bytes(sample_rate=96000, bit_depth=24, duration_s=120))

    # Try real OS symlinks first when environment allows them
    real_symlinks_created = False
    try:
        (sub / "broken.flac").symlink_to(sub / "does_not_exist.flac")
        (sub / "back_to_root").symlink_to(root, target_is_directory=True)
        real_symlinks_created = True
    except OSError:
        real_symlinks_created = False

    if real_symlinks_created:
        tracks = MLS.scan_hifi_folders([root])
        assert len(tracks) == 1
        assert Path(tracks[0].path).resolve() == good.resolve()

    # Deterministic mocked scandir test guaranteeing (st_dev, st_ino) loop & broken-symlink coverage on every OS
    root_st = os.stat(root)
    orig_scandir = os.scandir

    class _FakeEntry:
        def __init__(self, name: str, path: str, st=None, err=None):
            self.name = name
            self.path = path
            self._st = st
            self._err = err

        def stat(self, *, follow_symlinks: bool = True):
            if self._err is not None:
                raise self._err
            return self._st

    class _WrappedScandir:
        def __init__(self, target: Path):
            self._target = Path(target)
            self._cm = orig_scandir(target)

        def __enter__(self):
            entries = list(self._cm.__enter__())
            if self._target.resolve() == sub.resolve():
                # Inject a broken symlink (FileNotFoundError) and a symlink loop back to root's (st_dev, st_ino)
                entries.append(_FakeEntry("dangling.flac", str(sub / "dangling.flac"), err=FileNotFoundError("broken link")))
                entries.append(_FakeEntry("loop_dir", str(sub / "loop_dir"), st=root_st))
            return iter(entries)

        def __exit__(self, *args):
            return self._cm.__exit__(*args)

    monkeypatch.setattr(MLS.os, "scandir", lambda p: _WrappedScandir(p))
    tracks_mocked = MLS.scan_hifi_folders([root])
    assert len(tracks_mocked) == 1
    assert Path(tracks_mocked[0].path).resolve() == good.resolve()


def test_scan_hifi_folders_permission_error_and_corrupt_files_resilience(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "resilience"
    locked = root / "no_access"
    ok_dir = root / "valid"
    locked.mkdir(parents=True)
    ok_dir.mkdir(parents=True)

    valid_flac = ok_dir / "healthy.flac"
    valid_flac.write_bytes(_build_flac_bytes(sample_rate=48000, bit_depth=24, duration_s=100))

    # Corrupt / empty files must never crash the scanner
    (ok_dir / "zero_bytes.flac").write_bytes(b"")
    (ok_dir / "garbage.flac").write_bytes(b"NOT_A_VALID_FLAC_HEADER_1234567890")
    (ok_dir / "truncated.wav").write_bytes(b"RIFF\x10\x00\x00\x00WAVEfmt ")
    (ok_dir / "corrupt.cue").write_bytes(b"\x00\xff\xfe\x00garbage-binary-not-cue")
    (ok_dir / "orphan.cue").write_text('FILE "missing_disc.wav" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n', encoding="utf-8")

    orig_scandir = os.scandir

    def _guarded_scandir(p):
        if Path(p).resolve() == locked.resolve():
            raise PermissionError("access denied")
        return orig_scandir(p)

    monkeypatch.setattr(MLS.os, "scandir", _guarded_scandir)
    tracks = MLS.scan_hifi_folders([root, tmp_path / "nonexistent_dir"])
    by_name = {Path(t.path).name: t for t in tracks}
    assert "zero_bytes.flac" not in by_name
    assert "healthy.flac" in by_name
    assert by_name["healthy.flac"].sample_rate == 48000
    assert by_name["healthy.flac"].bit_depth == 24
    # Corrupt non-empty files degrade gracefully with zeroed header fields (never crash or fake Hi-Res)
    if "garbage.flac" in by_name:
        assert by_name["garbage.flac"].sample_rate == 0
        assert by_name["garbage.flac"].is_hires is False


def test_scan_hifi_folders_cancellation_pre_and_mid_scan(tmp_path: Path) -> None:
    d = tmp_path / "cancel_set"
    d.mkdir()
    sample = _build_flac_bytes(sample_rate=44100, bit_depth=16, duration_s=60)
    for idx in range(80):
        (d / f"track_{idx:03d}.flac").write_bytes(sample)

    # (a) Already-set threading.Event -> immediate empty result
    ev_pre = threading.Event()
    ev_pre.set()
    assert MLS.scan_hifi_folders([d], cancel=ev_pre) == []

    # (b) Callable returning True -> immediate empty result
    assert MLS.scan_hifi_folders([d], cancel=lambda: True) == []

    # (c) Mid-scan cancellation triggered inside progress_cb stops early
    ev_mid = threading.Event()
    seen_calls: list[tuple[int, int]] = []

    def _cb(done: int, total: int) -> None:
        seen_calls.append((done, total))
        if done >= 5:
            ev_mid.set()

    partial = MLS.scan_hifi_folders([d], cancel=ev_mid, progress_cb=_cb, max_workers=2)
    assert seen_calls
    assert len(partial) < 80


def test_scan_hifi_folders_progress_callback_variants(tmp_path: Path) -> None:
    d = tmp_path / "prog"
    d.mkdir()
    for i in range(6):
        (d / f"s{i}.wav").write_bytes(_build_wav_bytes(sample_rate=48000, bit_depth=16, duration_s=30))

    c2: list[tuple[int, int]] = []
    c3: list[tuple[int, int, str]] = []
    c1: list[int] = []
    MLS.scan_hifi_folders([d], progress_cb=lambda done, total: c2.append((done, total)))
    MLS.scan_hifi_folders([d], progress_cb=lambda done, total, path: c3.append((done, total, path)))
    MLS.scan_hifi_folders([d], progress_cb=lambda done: c1.append(done))

    assert len(c2) == 6 and c2[-1] == (6, 6)
    assert len(c3) == 6 and c3[-1][0] == 6 and c3[-1][1] == 6 and c3[-1][2].endswith(".wav")
    assert len(c1) == 6 and c1[-1] == 6


def test_scan_hifi_folders_1000_files_pure_python_zero_ffmpeg_subprocesses(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "bulk_1000"
    payloads = {
        ".flac": _build_flac_bytes(sample_rate=96000, bit_depth=24, duration_s=180),
        ".wav": _build_wav_bytes(sample_rate=48000, bit_depth=24, duration_s=120),
        ".dsf": _build_dsf_bytes(sample_rate=2_822_400, duration_s=200),
        ".dff": _build_dff_bytes(sample_rate=5_644_800, duration_s=150),
        ".wv": _build_wavpack_bytes(sample_rate=96000, bit_depth=24, duration_s=210),
    }
    exts = list(payloads.keys())
    for bucket in range(10):
        bdir = root / f"album_{bucket:02d}"
        bdir.mkdir(parents=True)
        for i in range(100):
            ext = exts[i % len(exts)]
            (bdir / f"t_{i:03d}{ext}").write_bytes(payloads[ext])

    def _forbid_subprocess(*args, **kwargs):
        raise AssertionError(f"Subprocess must NEVER be spawned during HiFi header scan: {args!r}")

    monkeypatch.setattr(subprocess, "Popen", _forbid_subprocess)
    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    t0 = time.perf_counter()
    tracks = MLS.scan_hifi_folders([root])
    elapsed = time.perf_counter() - t0

    assert len(tracks) == 1000
    assert elapsed < 10.0, f"Pure-Python 1000-file scan took too long: {elapsed:.2f}s"
    assert sum(1 for t in tracks if t.is_dsd) == 400
    assert sum(1 for t in tracks if t.is_hires) == 1000


def test_m12_touched_files_utf8_lf_and_privacy_hygiene() -> None:
    from tools import privacy_gate

    touched = [
        REPO_ROOT / "cozone" / "core" / "cue_sheet.py",
        REPO_ROOT / "cozone" / "core" / "music_local_hifi_scanner.py",
        Path(__file__).resolve(),
    ]
    needles = privacy_gate.words()
    for fp in touched:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM found in {fp.name}"
        assert b"\r\n" not in raw, f"CRLF line endings found in {fp.name}"
        raw.decode("utf-8")
        if needles:
            assert not privacy_gate.hit(fp.name.encode("utf-8") + b"\n" + raw, needles), f"Privacy hit in {fp.name}"
